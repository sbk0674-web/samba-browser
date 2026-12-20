"""29CM 배송지 스크립트 — 건물번호가 길·로에 붙고 끝에 쉼표가 있는 주소('…6길59,')를 받아들이는가.

실기 2026-12-20 202612208A5A66: 주소가 '○○로6길59,' 로 와서 스크립트가 '건물번호 없음' 으로 멈췄다.
건물번호를 앞 공백 + 끝 숫자로만 찾았기 때문이다. (주소는 실제와 모양만 같은 지어낸 값이다.)
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / 'site-scripts' / 'cm29_set_shipping.js'

HARNESS = r"""
const fs=require('fs');
const source=fs.readFileSync(process.argv[1],'utf8');
const input=JSON.parse(process.argv[2]);
const run=new (Object.getPrototypeOf(async function(){}).constructor)('args','tabs','page','sleep',source);
(async()=>{
let state='sheet';const typed=[];let zip='',a1='',det='',rcv='';
const tree=()=>{
  const sheet=['[10] button "배송지 변경"'];
  if(state==='sheet')return sheet;
  if(state==='list')return sheet.concat(['[11] button "배송지 추가"']);
  const form=['[20] textbox "최대 10자"','[21] textbox "수령인을 입력해주세요"','[22] textbox "휴대폰1"','[23] textbox "휴대폰2"','[24] textbox "휴대폰3"',
    `[25] textbox "우편번호" value="${zip}"`,'[30] button "주소 검색"',`[31] textbox "기본주소" value="${a1}"`,`[32] textbox "상세 주소" value="${det}"`];
  const out=sheet.concat(form);
  if(state==='search'||state==='results')out.push('[100001] textbox "주소" name=region_name','[100002] button "검색"');
  if(state==='results')input.results.forEach((t,i)=>out.push(`[${100010+i}] button "${t}"`));
  return out;
};
const page={
  get:async()=>({tree:tree().join('\n')+'\nPAGE TEXT:\n 총 결제금액 1원'}),
  waitFor:async()=>true,
  click:async id=>{
    if(id===10)state='list';else if(id===11)state='form';else if(id===30)state='search';
    else if(id===100002)state='results';
    else if(id>=100010){state='picked';zip='12345';a1=input.results[id-100010]}
  },
  type:async(id,text)=>{typed.push([id,text]);if(id===32)det=text;if(id===21)rcv=text},
};
const tabs={list:async()=>[{id:'1',url:'https://www.29cm.co.kr/order/checkout'}],switch:async()=>true};
try{
  const r=await run(input.args,tabs,page,ms=>new Promise(r=>setTimeout(r,1)));
  console.log(JSON.stringify({ok:true,typed,r}));
}catch(e){console.log(JSON.stringify({ok:false,err:String(e.message||e),typed}))}
})();
"""

ADDR = '경기도 화성시 가나로6길59,'
DETAIL = '101동701호 (다라동, 마바 아파트)'
RESULT = '경기도 화성시 가나로6길 59 (다라동)'


def _run(address: str, detail: str, results: list[str]) -> dict:
    node = shutil.which('node')
    if not node:
        pytest.skip('node 없음')
    args = {'name': '홍길동', 'address': address, 'address_detail': detail}
    out = subprocess.run(
        [node, '-e', HARNESS, str(SCRIPT), json.dumps({'args': args, 'results': results}, ensure_ascii=False)],
        capture_output=True, text=True, encoding='utf-8', timeout=60, check=True,
    ).stdout
    return json.loads(out.strip().splitlines()[-1])


def test_attached_number_with_trailing_comma():
    r = _run(ADDR, DETAIL, [RESULT])
    assert r['ok'], r
    queries = [t for i, t in r['typed'] if i == 100001]
    assert queries == ['경기도 화성시 가나로6길 59']
    assert r['r']['zip'] == '12345'
    assert r['r']['address_detail'] == DETAIL


def test_spaced_number_still_works():
    r = _run('경기도 화성시 가나로6길 59', '101동701호', [RESULT])
    assert r['ok'], r
    assert [t for i, t in r['typed'] if i == 100001] == ['경기도 화성시 가나로6길 59']


def test_attached_number_after_ro():
    r = _run('경기도 화성시 가나로59', '101동', ['경기도 화성시 가나로 59 (다라동)'])
    assert r['ok'], r
    assert [t for i, t in r['typed'] if i == 100001] == ['경기도 화성시 가나로 59']
