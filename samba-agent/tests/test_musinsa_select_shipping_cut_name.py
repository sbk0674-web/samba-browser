"""무신사 기존 배송지 고르기 — 주문서가 긴 받는 분 이름을 잘라 보여 줄 때.

실기 2026-12-01(edelvise06 시험 주문서): 'POIZON KR' 줄을 골랐는데 주문서가 'POIZON K...' 로 보여 줘
'주문서 되읽기 불일치' 로 끝났다 → 하네스가 새 배송지를 또 저장해 주소록에 POIZON 줄이 18개 쌓였다.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from samba_agent.agents.buyer import _same_name, shipping_matches

SCRIPT = Path(__file__).parents[1] / 'site-scripts' / 'musinsa_select_shipping.js'

HARNESS = r"""
const fs=require('fs');
const source=fs.readFileSync(process.argv[1],'utf8');
const input=JSON.parse(process.argv[2]);
const run=new (Object.getPrototypeOf(async function(){}).constructor)('args','tabs','page','sleep',source);
(async()=>{
const rows=input.rows;                    // [{id,label,name,address}]
let cur='t1',popup=true,search='',selected=null,sheet=input.sheet,clicks=[];
const shown=()=>rows.filter(r=>!search.trim()||r.name.includes(search.trim()));
const popupLines=()=>[
  `[5] textbox "배송지 이름, 주소, 연락처 검색하기" value="${search}"`,
  '[6] button "검색하기 버튼"','[7] link "배송지 추가하기"',
  ...shown().flatMap(r=>[`[${r.id}] clickable "${r.label}"`,`[${r.id+1}] button "수정"`,`[${r.id+2}] button "삭제"`]),
  '[90] button "변경하기"'];
const popupText=()=>'배송지 정보 배송지 추가하기 '+shown().map(r=>`${r.name} ${r.address} 010-0000-0000 수정 삭제`).join(' ');
const cutName=n=>n.length>8?n.slice(0,8)+'...':n;
const sheetText=()=>`주문서 ${cutName(sheet.name)} 배송지 변경 ${sheet.address} 010-0000-0000 배송 요청사항`;
const press=async id=>{
  clicks.push(id);
  if(cur!=='p1'||!popup)return 'ok';
  const r=shown().find(x=>x.id===id);
  if(r){selected=r;return 'ok';}
  if(id===90&&selected){sheet={name:selected.name,address:selected.address};popup=false;cur='t1';}
  return 'ok';
};
const page={
  waitFor:async()=>true,
  get:async o=>{
    o=o||{};
    const onPopup=cur==='p1'&&popup;
    const all=onPopup?popupLines():['[1] button "배송지 변경"'];
    // 앱의 query 는 앞뒤 공백을 떼고 소문자로 맞춘다(page-core buildSnapshot)
    const want=typeof o.query==='string'?o.query.trim().toLowerCase():'';
    const lines=want?all.filter(l=>l.toLowerCase().includes(want)):all;
    return{tree:'INTERACTIVE ELEMENTS:\n'+lines.join('\n')+'\n\nPAGE TEXT:\n'+(o.interactive?'':(onPopup?popupText():sheetText()))};
  },
  type:async(id,v)=>{if(cur==='p1'&&id===5)search=String(v);return 'ok'},
  click:press,clickNative:press,
};
const tabs={
  list:async()=>[{id:'t1',kind:'tab',url:'https://www.musinsa.com/order/order-form',profile:'p'},
    ...(popup?[{id:'p1',kind:'popup',url:'https://www.musinsa.com/order-service/my/addresses/order?selectedAddressId=1',openerId:'t1',profile:'p'}]:[])],
  switch:async id=>{cur=id;return 'ok'},
};
const result=await run({...input.args,tab:'t1',profile:'p'},tabs,page,async()=>{});
console.log(JSON.stringify({result,selected:selected&&selected.id,popup,search,sheet,clicks,chars:source.length}));
})().catch(e=>{console.error(e);process.exit(1)});
"""

OFFICE = {
    'id': 10,
    'label': '임성희',
    'name': '임성희',
    'address': '경북 경주시 광중3길 58 1층 102호',
}
POIZON = {
    'id': 30,
    'label': 'POIZON KR',
    'name': 'POIZON KR',
    'address': '인천광역시 서구 원창동 488 로지스허브 9층910호',
}
OTHER = {
    'id': 40,
    'label': 'POIZON KOREA',
    'name': 'POIZON KOREA',
    'address': '서울 중구 다른로 9 301호',
}
SHEET = {'name': '임성희', 'address': OFFICE['address']}
ARGS = {
    'name': 'POIZON KR',
    'address': '인천광역시 서구 원창동',
    'address_detail': '488 로지스허브 9층910호',
}


def run_script(args, rows):
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js required for saved browser script test')
    payload = json.dumps({'args': args, 'rows': rows, 'sheet': SHEET}, ensure_ascii=False)
    done = subprocess.run(
        [node, '-e', HARNESS, str(SCRIPT), payload],
        capture_output=True,
        check=False,
        text=True,
        encoding='utf-8',
        timeout=120,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_truncated_name_on_order_form_is_still_the_picked_row():
    out = run_script(ARGS, [OFFICE, POIZON])
    assert out['selected'] == POIZON['id']
    assert out['result']['name'] == 'POIZON K...'
    assert out['result']['ok'] is True, out['result']
    # 하네스 대조도 통과해야 새 배송지를 만들지 않는다
    assert shipping_matches(ARGS, out['result'])


def test_python_name_compare_accepts_cut_name_only_when_prefix_matches():
    assert _same_name('POIZON KR', 'POIZON K...')
    assert _same_name('POIZON KR', 'POIZON K…')
    assert not _same_name('POIZON KR', 'POIZOX K...')
    # 잘린 앞부분이 너무 짧으면(4자 이하) 같은 사람인지 알 수 없다
    assert not _same_name('POIZON KR', 'POIZ...')
    assert not _same_name('홍길동', '홍길...')


def test_script_stays_within_app_code_limit():
    assert len(SCRIPT.read_text(encoding='utf-8')) <= 8000
