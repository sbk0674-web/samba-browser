"""Serial MUSINSA API stock checks; preserve verified Daangn mappings and locks."""
import argparse
import json
import os
from pathlib import Path
import re
import sys
import time
import threading
from urllib.parse import urlparse

HERE=Path(__file__).resolve().parent
REPO=HERE.parent.parent
sys.path.insert(0,str(HERE))
from supervisor import ProcessLock, AlreadyRunning, atomic_json, stamp, protect_runtime
from stock_api import ApiClient, classify as classify_api

PROTECTED={'6936295','7046744'}
OWNERS={'서병기','임귀태','김귀옥'}
SOURCE=re.compile(r'^https://www\.musinsa\.com/products/(\d+)/?$')
PUBLIC=re.compile(r'^published_(?:converted_)?verified(?:$|_)')
BLOCK=re.compile(r'Access Denied|Too Many Requests|captcha|접근이 제한|비정상적인 접근|보안문자|인증이 필요',re.I)
BUTTON=re.compile(r'^\s*\[(\d+)\]\s+button\s+"(판매완료|판매 완료|품절|구매하기)"\s*$',re.M)


def load_json(path, default):
    try: return json.loads(path.read_text(encoding='utf-8-sig'))
    except FileNotFoundError: return default


def valid_tree(expected_url,snapshot):
    if not isinstance(snapshot,dict): return None
    tree=str(snapshot.get('tree',''))
    urls=re.findall(r'^URL:\s*(\S+)\s*$',tree,re.M)
    expected=SOURCE.fullmatch(expected_url)
    if not expected or len(urls)!=1 or not SOURCE.fullmatch(urls[0]): return None
    if SOURCE.fullmatch(urls[0]).group(1)!=expected.group(1): return None
    if BLOCK.search(tree) or snapshot.get('error') or snapshot.get('blocked'): return None
    return tree.split('PAGE TEXT:',1)[0]


def classify(expected_url,snapshot):
    if isinstance(snapshot,dict) and snapshot.get('source')=='musinsa_api':
        return classify_api(expected_url,snapshot)
    controls=valid_tree(expected_url,snapshot)
    if controls is None: return 'unverified'
    matches=BUTTON.findall(controls)
    sold=any(text in ('판매완료','판매 완료','품절') for _,text in matches)
    buy=any(text=='구매하기' for _,text in matches)
    enabled_buy=False
    enabled_sold=False
    if 'enabled_snapshot' in snapshot:
        enabled_controls=valid_tree(expected_url,snapshot['enabled_snapshot'])
        if enabled_controls is None: return 'unverified'
        enabled_matches=BUTTON.findall(enabled_controls)
        enabled_buy=any(text=='구매하기' for _,text in enabled_matches)
        enabled_sold=any(text in ('판매완료','판매 완료','품절') for _,text in enabled_matches)
    if (sold and (buy or enabled_buy)) or (buy and enabled_sold): return 'unverified'
    if sold: return 'sold_out'
    # CSS selection reads enabled DOM controls; neither snapshot clicks the button.
    if buy and enabled_buy: return 'available'
    return 'unverified'


def discover(root, owner=None):
    grouped={}; warnings=[]
    for path in sorted(root.glob('musinsa-*/listing.json')):
        try: item=load_json(path,{})
        except (ValueError,OSError): warnings.append({'directory':path.parent.name,'reason':'invalid_manifest'}); continue
        if not PUBLIC.match(str(item.get('status',''))): continue
        if item.get('phone_owner') not in OWNERS: continue
        if owner is not None and item.get('phone_owner') != owner: continue
        source=SOURCE.fullmatch(str(item.get('source_url','')))
        manifest_pid=re.fullmatch(r'(?:musinsa)?(\d+)',str(item.get('pid','')))
        directory_pid=path.parent.name.removeprefix('musinsa-')
        if not source or not manifest_pid or source.group(1)!=manifest_pid.group(1) or source.group(1)!=directory_pid:
            warnings.append({'directory':path.parent.name,'reason':'canonical_source_collision'}); continue
        pid=source.group(1)
        row=grouped.setdefault(pid,{'pid':pid,'source_url':'https://www.musinsa.com/products/'+pid,'mappings':[]})
        row['mappings'].append({'owner':item['phone_owner'],'serial':item.get('phone_serial'),
                                'daangn_url':item.get('daangn_url'),'manifest':str(path),
                                'protected_transaction':bool(item.get('paid') or item.get('pickup_reserved') or item.get('reserved') or item.get('transaction_completed'))})
    return sorted(grouped.values(),key=lambda r:int(r['pid'])),warnings


def rotate(rows,cursor,count):
    if not rows: return []
    start=next((i+1 for i,row in enumerate(rows) if row['pid']==cursor),0)%len(rows)
    return (rows[start:]+rows[:start])[:min(count,len(rows))]


def enqueue(queue,row,state):
    if state!='sold_out': return 'not_sold'
    if row['pid'] in PROTECTED: return 'protected_excluded'
    result='needs_link'
    for mapping in row['mappings']:
        if mapping.get('protected_transaction'): result='protected_excluded'; continue
        link=mapping.get('daangn_url')
        parsed=urlparse(link or '')
        if parsed.scheme!='https' or parsed.hostname not in ('www.daangn.com','daangn.com') or not mapping.get('serial'): continue
        key=row['pid']+'|'+mapping['owner']+'|'+link
        previous=queue.get(key,{})
        if previous.get('status') in ('hidden_verified','protected_excluded'): continue
        queue[key]={**mapping,'pid':row['pid'],'source_url':row['source_url'],
                    'status':'pending_phone_verification','source_checked_at_kst':stamp(),
                    'requirements':'현재 계정·글·거래보호를 폰 UI로 다시 확인한 뒤 숨김, 반영 재확인 필수'}
        result='queued'
    return result


def persist_queue(output,row,state):
    # Consumers MUST take this same advisory lock and reread before changing status.
    with ProcessLock(output/'hide-queue.lock'):
        queue=load_json(output/'hide-queue.json',{})
        action=enqueue(queue,row,state)
        atomic_json(output/'hide-queue.json',queue)
        return action


def snapshot_code(url):
    # Compact inside the app sandbox BEFORE bridge serialization/output caps.
    # Full tree is checked for blocking first; diff/text/recommendations never leave it.
    compact = r"""
const compact=s=>{
 const full=String(s&&s.tree||'');
 const blocked=/Access Denied|Too Many Requests|captcha|접근이 제한|비정상적인 접근|보안문자|인증이 필요/i.test(full);
 const controls=full.split('PAGE TEXT:')[0];
 const lines=controls.split(/\r?\n/).filter(line=>/^(?:URL:|TITLE:)/.test(line)||/^\s*\[\d+\]\s+button\s+"(?:판매완료|판매 완료|품절|구매하기)"\s*$/.test(line));
 return {tree:lines.join('\n'),blocked};
};
"""
    return (compact + "const opened=String(await tabs.open({url:"+json.dumps(url)+"}));"
            "const id=(opened.match(/tab (\\S+)/)||[])[1];if(!id)throw new Error('tab_open_failed');"
            "const expected="+json.dumps(url.rstrip('/'))+";"
            r"""
const sameSource=s=>{
 const urls=[...s.tree.matchAll(/^URL:\s*(\S+)\s*$/gm)];
 return urls.length===1&&urls[0][1].replace(/\/$/,'')===expected;
};
const has=(s,label)=>new RegExp('^\\s*\\[\\d+\\]\\s+button\\s+"(?:'+label+')"\\s*$','m').test(s.tree);
const ready=(s,e)=>{
 const sold=has(s,'판매완료|판매 완료|품절'),buy=has(s,'구매하기');
 const enabledSold=has(e,'판매완료|판매 완료|품절'),enabledBuy=has(e,'구매하기');
 return (sold&&!buy&&!enabledBuy)||(buy&&enabledBuy&&!sold&&!enabledSold);
};
try{
 const deadline=Date.now()+10000;
 await sleep(2000);
 let snapshot,enabled_snapshot;
 for(let attempt=0;attempt<6;attempt++){
  snapshot=compact(await page.get({selector:'button'}));
  if(snapshot.blocked){enabled_snapshot={tree:'',blocked:true};break;}
  if(!sameSource(snapshot)){enabled_snapshot={tree:'',blocked:false};break;}
  enabled_snapshot=compact(await page.get({selector:'button:not(:disabled):not([aria-disabled="true"])',interactive:true}));
  if(enabled_snapshot.blocked||!sameSource(enabled_snapshot)||ready(snapshot,enabled_snapshot))break;
  const remaining=deadline-Date.now();
  if(attempt===5||remaining<=0)break;
  await sleep(Math.min(1000,remaining));
 }
 return JSON.stringify({snapshot,enabled_snapshot});
}finally{await tabs.close(id);}
""")


class BridgeBusy(Exception):
    """The local app is occupied; no source page has been observed."""


class Bridge(ApiClient):
    """Historical import name retained; production now uses only the API client."""


def scan(root,output,count,pids=None,stop_path=None, owner=None):
    output.mkdir(parents=True,exist_ok=True)
    with ProcessLock(output/'stock-scan.lock'):
        targets,warnings=discover(root, owner)
        if pids:
            lookup={row['pid']:row for row in targets}
            selected=[lookup[pid] for pid in pids if pid in lookup][:count]
            for pid in pids:
                if pid not in lookup: warnings.append({'pid':pid,'reason':'no_verified_public_mapping'})
        else:
            selected=rotate(targets,load_json(output/'stock-cursor.json',{}).get('last_pid'),count)
        known=load_json(output/'stock-known.json',{})
        progress=load_json(output/'stock-progress.json',{})
        seen=set(progress.get('seen_pids',[])) if not progress.get('cycle_complete') else set()
        seen.intersection_update({row['pid'] for row in targets})
        cycle_states=dict(progress.get('states',{})) if not progress.get('cycle_complete') else {}
        cycle_states={pid:state for pid,state in cycle_states.items() if pid in seen}
        rows=[]; blocked=False; client=None
        report={'total':len(targets),'checked':0,'cycle_complete':False,'rows':rows,'warnings':warnings,'checked_at_kst':stamp()}
        try:
            client=Bridge()
            report['source_mode']=getattr(client,'source_name','legacy_dom')
            for item in selected:
                if stop_path is not None and stop_path.exists(): break
                try:
                    snapshot=client.snapshot(item['source_url'])
                    state=classify(item['source_url'],snapshot)
                    blocked=bool(snapshot.get('blocked')) or bool(snapshot.get('enabled_snapshot',{}).get('blocked')) or bool(BLOCK.search(str(snapshot.get('tree','')))) or bool(BLOCK.search(str(snapshot.get('enabled_snapshot',{}).get('tree',''))))
                    if snapshot.get('source')=='musinsa_api':
                        blocked=bool(snapshot.get('blocked') or snapshot.get('error_type')
                                     or snapshot.get('http_status')!=200 or snapshot.get('result')!='SUCCESS')
                        evidence=dict(snapshot)
                    else:
                        evidence={'tree':snapshot.get('tree',''),'enabled_tree':snapshot.get('enabled_snapshot',{}).get('tree',''),'blocked':blocked}
                except BridgeBusy:
                    report['bridge_busy']=True
                    break  # Do not consume this source or mislabel app contention as site blocking.
                except Exception as exc:
                    state='unverified'; blocked=True
                    evidence={'error_type':type(exc).__name__}  # Never leak token/HTTP headers.
                    response=getattr(exc,'response',None)
                    if response is not None: evidence['http_status']=response.status_code
                row={'pid':item['pid'],'source_url':item['source_url'],'state':state,'checked_at_kst':stamp(),'evidence':evidence}
                row['queue_action']=persist_queue(output,item,state)
                rows.append(row)
                if not pids:
                    seen.add(item['pid'])
                    cycle_states[item['pid']]=state
                # Persist fresh sold findings before moving to the next source.
                if state!='unverified': known[item['pid']]={'state':state,'checked_at_kst':row['checked_at_kst'],
                                                          'source_mode':report['source_mode']}
                atomic_json(output/'stock-known.json',known)
                if not pids: atomic_json(output/'stock-cursor.json',{'last_pid':item['pid'],'updated_at_kst':stamp()})
                cycle_complete=not pids and len(seen)==len(targets)
                if not pids: atomic_json(output/'stock-progress.json',{'seen_pids':sorted(seen),'states':cycle_states,'cycle_complete':cycle_complete,'updated_at_kst':stamp()})
                report.update(checked=len(rows),cycle_checked=len(seen),cycle_complete=cycle_complete,blocked=blocked)
                atomic_json(output/'stock-latest.json',report)
                if blocked: break
                time.sleep(getattr(client,'request_interval',2))
        except Exception as exc:
            report['error_type']=type(exc).__name__; report['blocked']=True
        finally:
            if client: client.close()
            verified_count=sum(state in ('sold_out','available') for state in cycle_states.values())
            report.update(checked=len(rows),cycle_checked=len(seen),cycle_complete=not pids and bool(targets) and len(seen)==len(targets),
                          traversal_complete=not pids and bool(targets) and len(seen)==len(targets),verified_count=verified_count,
                          all_verified=not pids and bool(targets) and verified_count==len(targets),finished_at_kst=stamp())
            atomic_json(output/'stock-latest.json',report)
        return report


def source_delay(report,failures):
    if report.get('bridge_busy'): return 15
    if report.get('blocked') or report.get('error_type'):
        return min(1800,180 * 2**min(max(0,failures-1),4))
    return 180 if report.get('cycle_complete') else 5


def source_loop(root,output,count,tick=5):
    with ProcessLock(output/'source-service.lock'):
        stop=output/'STOP_SOURCE'
        state_path=output/'source-service-state.json'
        state={'pid':os.getpid(),'phase':'starting','started_at_kst':stamp(),'source_mode':'musinsa_api'}
        mutex=threading.Lock()
        done=threading.Event()
        def update(**values):
            with mutex:
                state.update(values)
                state['heartbeat_kst']=stamp()
                atomic_json(state_path,state)
        def heartbeats():
            while not done.wait(tick):
                try: update(stop_requested=stop.exists())
                except OSError: pass  # Main writes still fail visibly to its private task state.
        update()
        thread=threading.Thread(target=heartbeats,daemon=True)
        thread.start()
        failures=0
        try:
            while not stop.exists():
                update(phase='scanning',batch_started_at_kst=stamp(),stop_requested=False)
                try:
                    report=scan(root,output,count,stop_path=stop, owner='서병기')
                except Exception as exc:
                    report={'blocked':True,'error_type':type(exc).__name__}
                failed=bool(report.get('blocked') or report.get('error_type'))
                failures=failures+1 if failed else 0
                delay=source_delay(report,failures)
                update(phase='backoff' if failed else 'waiting',failures=failures,
                       next_delay_seconds=delay,last_batch={key:report.get(key) for key in
                           ('checked','total','cycle_checked','verified_count','cycle_complete','all_verified','blocked','error_type','source_mode')})
                deadline=time.monotonic()+delay
                while not stop.exists() and time.monotonic()<deadline:
                    done.wait(min(tick,max(0,deadline-time.monotonic())))
            update(phase='stopped',stop_requested=True)
        except BaseException as exc:
            update(phase='service_failed',error_type=type(exc).__name__)
            raise
        finally:
            done.set(); thread.join(timeout=tick+1)
    return 0


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    mode=parser.add_mutually_exclusive_group()
    mode.add_argument('--once',action='store_true',help='One bounded source batch')
    mode.add_argument('--loop',action='store_true',help='Continuous serial read-only source service')
    mode.add_argument('--stop-source',action='store_true',help='Request graceful source service stop')
    parser.add_argument('--count',type=int,default=15)
    parser.add_argument('--pid',action='append',help='Explicit existing canonical public PID; repeat for multiple')
    args=parser.parse_args()
    if args.loop and args.pid: parser.error('--pid is only supported for one batch')
    if not 1<=args.count<=15: parser.error('count must be 1..15')
    if args.pid and any(not re.fullmatch(r'\d+',pid) for pid in args.pid): parser.error('pid must be digits')
    output=Path(os.environ.get('LOCALAPPDATA',str(Path.home())))/'SAMBA'/'daangn-supervisor'
    protect_runtime(output)
    if args.stop_source:
        (output/'STOP_SOURCE').touch()
        return 0
    try:
        if args.loop: return source_loop(REPO/'.codex-remote-attachments',output,args.count)
        with ProcessLock(output/'source-service.lock'):
            report=scan(REPO/'.codex-remote-attachments',output,args.count,args.pid)
    except AlreadyRunning:
        print(json.dumps({'status':'already_running'})); return 2
    print(json.dumps({'total':report['total'],'checked':report['checked'],'cycle_complete':report['cycle_complete'],
                      'verified_count':report['verified_count'],'all_verified':report['all_verified'],
                      'sold_out':sum(r['state']=='sold_out' for r in report['rows']),
                      'unverified':sum(r['state']=='unverified' for r in report['rows']),
                      'blocked':report.get('blocked',False)},ensure_ascii=False))
    return 1 if report.get('blocked') else 0


if __name__=='__main__': sys.exit(main())
