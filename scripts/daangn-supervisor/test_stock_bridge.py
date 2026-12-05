import importlib.util
import json
from pathlib import Path
import tempfile
import shutil
import subprocess
import unittest
from unittest.mock import patch

spec=importlib.util.spec_from_file_location('stock_bridge',Path(__file__).with_name('stock_bridge.py'))
s=importlib.util.module_from_spec(spec); spec.loader.exec_module(s)
URL='https://www.musinsa.com/products/7304314'

class StockTests(unittest.TestCase):
    def run_generated_snapshots(self,payloads,throw_at=None):
        program='const code='+json.dumps(s.snapshot_code(URL))+';const payloads='+json.dumps(payloads)+';'
        program+='const throwAt='+json.dumps(throw_at)+';'
        program+='''
const calls={reads:0,sleeps:[],opened:[],closed:[],selectors:[]};
const tabs={open:async opts=>{calls.opened.push(opts.url);return 'tab own1';},close:async id=>calls.closed.push(id)};
const page={get:async opts=>{
 calls.reads++;calls.selectors.push(opts.selector);
 if(calls.reads===throwAt)throw new Error('snapshot failed');
 return payloads[Math.min(calls.reads-1,payloads.length-1)];
}};
const fn=new (Object.getPrototypeOf(async function(){}).constructor)('tabs','page','sleep',code);
try{calls.result=JSON.parse(await fn(tabs,page,async ms=>calls.sleeps.push(ms)));}
catch(e){calls.error=e.message;}
process.stdout.write(JSON.stringify(calls));
'''
        output=subprocess.run(['node','--input-type=module'],input=program,capture_output=True,text=True,encoding='utf-8',check=True).stdout
        result=json.loads(output)
        self.assertEqual(result['opened'],[URL])
        self.assertEqual(result['closed'],['own1'])
        return result
    @unittest.skipUnless(shutil.which('node'), 'node required for sandbox stub')
    def test_generated_poll_finds_late_enabled_buy_without_navigation(self):
        empty={'tree':f'URL: {URL}\nTITLE: test'}
        buy={'tree':f'URL: {URL}\n[1] button "구매하기"'}
        result=self.run_generated_snapshots([empty,empty,buy,buy])
        self.assertEqual(result['reads'],4)
        self.assertEqual(result['sleeps'],[2000,1000])
        snapshot=result['result']['snapshot']; snapshot['enabled_snapshot']=result['result']['enabled_snapshot']
        self.assertEqual(s.classify(URL,snapshot),'available')
    @unittest.skipUnless(shutil.which('node'), 'node required for sandbox stub')
    def test_generated_poll_missing_or_disabled_buy_stays_bounded_unknown(self):
        empty={'tree':f'URL: {URL}\nPAGE TEXT:\n추천 판매완료 상품'}
        buy={'tree':f'URL: {URL}\n[1] button "구매하기"'}
        for payloads in ([empty],[buy,empty]*6):
            with self.subTest(disabled=len(payloads)>1):
                result=self.run_generated_snapshots(payloads)
                self.assertEqual(result['reads'],12)
                self.assertEqual(result['sleeps'],[2000]+[1000]*5)
                self.assertLess(len(json.dumps(result['result'])),1500)
                snapshot=result['result']['snapshot']; snapshot['enabled_snapshot']=result['result']['enabled_snapshot']
                self.assertEqual(s.classify(URL,snapshot),'unverified')
    @unittest.skipUnless(shutil.which('node'), 'node required for sandbox stub')
    def test_generated_poll_blocked_stops_immediately(self):
        clean={'tree':f'URL: {URL}'}
        blocked={'tree':f'URL: {URL}\nPAGE TEXT:\nAccess Denied'}
        for payloads,reads in (([blocked],1),([clean,blocked],2)):
            with self.subTest(reads=reads):
                result=self.run_generated_snapshots(payloads)
                self.assertEqual(result['reads'],reads)
                self.assertEqual(result['sleeps'],[2000])
                self.assertTrue(result['result']['enabled_snapshot']['blocked'])
    @unittest.skipUnless(shutil.which('node'), 'node required for sandbox stub')
    def test_generated_poll_exception_still_closes_own_tab(self):
        empty={'tree':f'URL: {URL}'}
        result=self.run_generated_snapshots([empty],throw_at=3)
        self.assertEqual(result['error'],'snapshot failed')
        self.assertEqual(result['reads'],3)
        self.assertEqual(result['sleeps'],[2000,1000])
    @unittest.skipUnless(shutil.which('node'), 'node required for sandbox stub')
    def test_generated_poll_exact_sold_stops_but_redirect_never_verifies(self):
        sold={'tree':f'URL: {URL}\n[1] button "판매완료"'}
        result=self.run_generated_snapshots([sold,sold])
        self.assertEqual(result['reads'],2)
        self.assertEqual(result['sleeps'],[2000])
        self.assertEqual(s.classify(URL,result['result']['snapshot']),'sold_out')
        wrong={'tree':'URL: https://www.musinsa.com/products/1\n[1] button "구매하기"'}
        result=self.run_generated_snapshots([wrong])
        self.assertEqual(result['reads'],1)
        snapshot=result['result']['snapshot']; snapshot['enabled_snapshot']=result['result']['enabled_snapshot']
        self.assertEqual(s.classify(URL,snapshot),'unverified')
    def test_exact_sold_button(self):
        self.assertEqual(s.classify(URL,{'tree':f'URL: {URL}\n[1370] button "판매완료"'}),'sold_out')
    def test_compact_blocked_flag_rejected(self):
        self.assertEqual(s.classify(URL,{'tree':f'URL: {URL}\n[1] button "판매완료"','blocked':True}),'unverified')
    @unittest.skipUnless(shutil.which('node'), 'node required for sandbox stub')
    def test_generated_script_compacts_before_return_and_preserves_block(self):
        payload={'tree':f'URL: {URL}\nTITLE: test\n[1] button "판매완료"\nPAGE TEXT:\nAccess Denied'+'x'*100000,
                 'diff':'x'*100000,'elements':999}
        program='const code='+json.dumps(s.snapshot_code(URL))+';const payload='+json.dumps(payload)+';'
        program+='const fn=new (Object.getPrototypeOf(async function(){}).constructor)("tabs","page","sleep",code);'
        program+='const result=await fn({open:async()=>"tab own1",close:async()=>{}},{get:async()=>payload},async()=>{});process.stdout.write(result);'
        output=subprocess.run(['node','--input-type=module'],input=program,capture_output=True,text=True,encoding='utf-8',check=True).stdout
        parsed=json.loads(output)
        self.assertLess(len(output),1500)
        self.assertTrue(parsed['snapshot']['blocked'])
        self.assertTrue(parsed['enabled_snapshot']['blocked'])
        self.assertIn('[1] button "판매완료"',parsed['snapshot']['tree'])
        self.assertNotIn('diff',output)
        self.assertNotIn('PAGE TEXT:',output)
        self.assertLess(len(s.snapshot_code(URL)),8000)
    def test_source_delays_and_error_backoff(self):
        self.assertEqual(s.source_delay({'blocked':False,'cycle_complete':False},0),5)
        self.assertEqual(s.source_delay({'blocked':False,'cycle_complete':True},0),180)
        self.assertEqual(s.source_delay({'blocked':True},1),180)
        self.assertEqual(s.source_delay({'blocked':True},99),1800)
    def test_loop_stop_prevents_scan(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp); (path/'STOP_SOURCE').touch()
            with patch.object(s,'scan') as scan:
                s.source_loop(path,path,15,tick=0.001)
            scan.assert_not_called()
            self.assertEqual(json.loads((path/'source-service-state.json').read_text(encoding='utf-8'))['phase'],'stopped')
    def test_loop_stop_after_active_batch_does_not_run_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)
            def finished(*args,**kwargs):
                (path/'STOP_SOURCE').touch()
                return {'blocked':False,'cycle_complete':False,'checked':15,'total':146}
            with patch.object(s,'scan',side_effect=finished) as scan:
                s.source_loop(path,path,15,tick=0.001)
            self.assertEqual(scan.call_count,1)
    def test_queue_reload_preserves_consumer_verified_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)
            row={'pid':'7304314','source_url':URL,'mappings':[{'owner':'서병기','serial':'s','daangn_url':'https://www.daangn.com/a'}]}
            key='7304314|서병기|https://www.daangn.com/a'
            s.atomic_json(path/'hide-queue.json',{key:{'status':'hidden_verified'}})
            s.persist_queue(path,row,'sold_out')
            self.assertEqual(json.loads((path/'hide-queue.json').read_text(encoding='utf-8'))[key]['status'],'hidden_verified')
    def test_wrong_url_unknown(self):
        self.assertEqual(s.classify(URL,{'tree':'URL: https://www.musinsa.com/products/1\n[1] button "판매완료"'}),'unverified')
    def test_recommendation_text_not_sold(self):
        self.assertEqual(s.classify(URL,{'tree':f'URL: {URL}\nPAGE TEXT:\n추천 판매완료 상품'}),'unverified')
    def test_conflicting_buy_unknown(self):
        self.assertEqual(s.classify(URL,{'tree':f'URL: {URL}\n[1] button "판매완료"\n[2] button "구매하기"'}),'unverified')
    def test_buy_without_enabled_metadata_unknown(self):
        self.assertEqual(s.classify(URL,{'tree':f'URL: {URL}\n[2] button "구매하기"','elements':1}),'unverified')
    def test_available_requires_current_url_and_enabled_control(self):
        snapshot={'tree':f'URL: {URL}\n[1] button "구매하기"',
                  'enabled_snapshot':{'tree':f'URL: {URL}\n[1] button "구매하기"'}}
        self.assertEqual(s.classify(URL,snapshot),'available')
    def test_enabled_snapshot_redirect_rejected(self):
        snapshot={'tree':f'URL: {URL}\n[1] button "구매하기"',
                  'enabled_snapshot':{'tree':'URL: https://www.musinsa.com/products/9\n[1] button "구매하기"'}}
        self.assertEqual(s.classify(URL,snapshot),'unverified')
    def test_disabled_buy_missing_from_enabled_snapshot(self):
        snapshot={'tree':f'URL: {URL}\n[1] button "구매하기"',
                  'enabled_snapshot':{'tree':f'URL: {URL}\n[2] button "공유"'}}
        self.assertEqual(s.classify(URL,snapshot),'unverified')
    def test_sold_enabled_buy_conflict_rejected(self):
        snapshot={'tree':f'URL: {URL}\n[1] button "판매완료"',
                  'enabled_snapshot':{'tree':f'URL: {URL}\n[1] button "구매하기"'}}
        self.assertEqual(s.classify(URL,snapshot),'unverified')
    def test_enabled_snapshot_blocked_rejected(self):
        snapshot={'tree':f'URL: {URL}\n[1] button "구매하기"',
                  'enabled_snapshot':{'tree':f'URL: {URL}\n[1] button "구매하기"\nAccess Denied'}}
        self.assertEqual(s.classify(URL,snapshot),'unverified')
    def test_blocked_unknown(self):
        self.assertEqual(s.classify(URL,{'tree':f'URL: {URL}\n[1] button "판매완료"\nAccess Denied'}),'unverified')
    def test_queue_protected_and_missing_mapping(self):
        queue={}; row={'pid':'6936295','source_url':URL,'mappings':[{'owner':'서병기','serial':'x','daangn_url':'https://www.daangn.com/a'}]}
        self.assertEqual(s.enqueue(queue,row,'sold_out'),'protected_excluded'); self.assertEqual(queue,{})
        row['pid']='7304314'; row['mappings'][0]['daangn_url']=None
        self.assertEqual(s.enqueue(queue,row,'sold_out'),'needs_link'); self.assertEqual(queue,{})
    def test_sold_queue_keeps_actual_link(self):
        queue={}; row={'pid':'7304314','source_url':URL,'mappings':[{'owner':'서병기','serial':'SERIAL','daangn_url':'https://www.daangn.com/article'}]}
        self.assertEqual(s.enqueue(queue,row,'sold_out'),'queued')
        self.assertEqual(next(iter(queue.values()))['daangn_url'],'https://www.daangn.com/article')
        self.assertEqual(next(iter(queue.values()))['status'],'pending_phone_verification')
    def test_cursor_rotation(self):
        rows=[{'pid':str(n)} for n in (1,2,3,4)]
        self.assertEqual([r['pid'] for r in s.rotate(rows,'3',3)],['4','1','2'])
    def test_scan_persists_hide_queue_before_next_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            output=Path(tmp)
            rows=[{'pid':pid,'source_url':'https://www.musinsa.com/products/'+pid,
                   'mappings':[{'owner':'서병기','serial':'s','daangn_url':'https://www.daangn.com/'+pid}]} for pid in ('7304314','7548702')]
            class FakeBridge:
                calls=0
                def snapshot(self,url):
                    self.calls+=1
                    if self.calls==2:
                        queued=json.loads((output/'hide-queue.json').read_text(encoding='utf-8'))
                        self_seen=any(row['pid']=='7304314' for row in queued.values())
                        if not self_seen: raise AssertionError('first finding not persisted')
                    return {'tree':f'URL: {url}\n[1] button "판매완료"'}
                def close(self): pass
            with patch.object(s,'discover',return_value=(rows,[])), patch.object(s,'Bridge',FakeBridge), patch.object(s.time,'sleep'):
                report=s.scan(output,output,2)
            self.assertEqual(report['checked'],2)
            self.assertTrue(report['cycle_complete'])
            self.assertTrue(report['all_verified'])
            self.assertEqual(report['verified_count'],2)
            self.assertFalse(report['blocked'])
            self.assertEqual(len(json.loads((output/'hide-queue.json').read_text(encoding='utf-8'))),2)
    def test_traversal_complete_is_not_all_verified(self):
        with tempfile.TemporaryDirectory() as tmp:
            output=Path(tmp)
            rows=[{'pid':'7304314','source_url':URL,'mappings':[]}]
            class FakeBridge:
                def snapshot(self,url): return {'tree':f'URL: {url}\n[1] button "공유"'}
                def close(self): pass
            with patch.object(s,'discover',return_value=(rows,[])), patch.object(s,'Bridge',FakeBridge), patch.object(s.time,'sleep'):
                report=s.scan(output,output,1)
            self.assertTrue(report['cycle_complete'])
            self.assertTrue(report['traversal_complete'])
            self.assertFalse(report['all_verified'])
            self.assertEqual(report['verified_count'],0)
    def test_bridge_failure_stops_without_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            output=Path(tmp)
            rows=[{'pid':pid,'source_url':'https://www.musinsa.com/products/'+pid,'mappings':[]} for pid in ('1','2')]
            class FakeBridge:
                def snapshot(self,url): raise OSError('secret-token-private-error')
                def close(self): pass
            with patch.object(s,'discover',return_value=(rows,[])), patch.object(s,'Bridge',FakeBridge), patch.object(s.time,'sleep'):
                report=s.scan(output,output,2)
            self.assertEqual(report['checked'],1)
            self.assertTrue(report['blocked'])
            self.assertNotIn('secret-token',json.dumps(report))
    def test_local_bridge_busy_does_not_mark_a_source_checked_or_advance_cursor(self):
        with tempfile.TemporaryDirectory() as tmp:
            output=Path(tmp)
            rows=[{'pid':'7304314','source_url':URL,'mappings':[]}]
            class FakeBridge:
                def snapshot(self,url): raise s.BridgeBusy()
                def close(self): pass
            with patch.object(s,'discover',return_value=(rows,[])), patch.object(s,'Bridge',FakeBridge):
                report=s.scan(output,output,1)
            self.assertEqual(report['checked'],0)
            self.assertTrue(report['bridge_busy'])
            self.assertFalse(report.get('blocked',False))
            self.assertFalse((output/'stock-cursor.json').exists())
            self.assertFalse((output/'stock-progress.json').exists())
            self.assertEqual(s.source_delay(report,0),15)
    def test_targets_converted_and_source_collision(self):
        with tempfile.TemporaryDirectory() as tmp:
            base=Path(tmp)
            for pid,status,url in [('1','published_converted_verified','https://www.musinsa.com/products/1'),('2','published_verified','https://www.musinsa.com/products/1')]:
                d=base/('musinsa-'+pid); d.mkdir()
                (d/'listing.json').write_text(json.dumps({'pid':'musinsa'+pid,'status':status,'source_url':url,'phone_owner':'서병기','phone_serial':'SERIAL'}))
            targets,warnings=s.discover(base)
            self.assertEqual(len(targets),1); self.assertEqual(targets[0]['pid'],'1')
            self.assertTrue(warnings)

if __name__=='__main__': unittest.main()
