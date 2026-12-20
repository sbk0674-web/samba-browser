"""롯데온 배송지 저장 확인 — 주문할인혜택 창이 안 닫혀 글자가 앞에 붙어도 저장한 줄을 찾는가.

실기 2026-12-20 20261220104653310:002: 배송지 창 글자 앞에 할인혜택 창 글자가 붙어 '배송지 선택 Checked' 머리말이
글자 앞 60자 안에 없었다. 머리 줄(기본 배송지)이 줄로 읽혀 줄과 라디오가 한 칸씩 어긋났고 '저장한 배송지 줄 없음'으로 멈췄다.
이름이 하나뿐인 줄을 쓰는 대체 경로도 찾은 줄 수를 올리지 않아 같은 오류로 끝났다.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / 'site-scripts' / 'lotteon_save_edited.js'
ROAD = '경기 성남시 중원구 광명로110번길 4 유한빌리지 401호'

HARNESS = r"""
const fs=require('fs');
const source=fs.readFileSync(process.argv[1],'utf8');
const input=JSON.parse(process.argv[2]);
const run=new (Object.getPrototypeOf(async function(){}).constructor)('args','tabs','page','sleep',source);
(async()=>{
const clicked=[];let state='form';
const names=input.names;
const radios=names.map((n,i)=>`[${338+4*i}] radio "${n}" name=memberDeliveryRadio value="${i===0?'on':'off'}"`);
const rowsTxt=names.map((n,i)=>`${n} [${10000+i}] ${i===0?input.addr:'서울 어딘가 '+i+'길 '+i}  010-9694-0674 문 앞에 놓아주세요 수정삭제`).join(' ');
const lead=input.lead?'임성희님만을 위한 주문할인혜택을 적용해 보세요! 1개만 선택해주세요. 조건에 따라 결제수단이 제한될 수 있습니다. 카드즉시할인 선택하시면 주문서에서 결제수단이 제한됩니다. ':'';
const text=lead+'배송지 선택 Checked 임성희 기본배송지 [38069] 경북 경주시 광중3길 58 1층 102호 010-9694-0674 문 앞에 놓아주세요 수정 '+rowsTxt;
const btns=['[300] button "저장"','[301] button "선택완료"'];
const page={
  url:async()=>'https://www.lotteon.com/p/order/orderSheet/one/payments',
  waitFor:async()=>true,
  get:async q=>{q=q||{};
    if(q.query==='저장')return{tree:'[300] button "저장"\nPAGE TEXT:\n'};
    if(q.query==='수취인정보')return{tree:'PAGE TEXT:\n'};
    if(q.query==='선택완료')return{tree:'[301] button "선택완료"\nPAGE TEXT:\n'};
    if(q.query==='확인')return{tree:'PAGE TEXT:\n'};
    if(q.query==='배송지')return{tree:(q.interactive?radios.join('\n'):'')+'\nPAGE TEXT:\n'};
    if(q.selector==='[role=dialog]')return{tree:(q.interactive?radios.join('\n'):'')+'\nPAGE TEXT:\n'+(q.interactive?'':text)};
    return{tree:'PAGE TEXT:\n배송지 '+'[13362] '+input.addr+' 변경 '};},
  click:async id=>{clicked.push(id)}
};
const result=await run(input.args,{switch:async()=>{}},page,async()=>{});
console.log(JSON.stringify({result,clicked}));
})().catch(e=>{console.error(e);process.exit(1)});
"""


def run_script(lead: bool, names: list[str]) -> dict:
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js required for saved browser script test')
    payload = json.dumps(
        {'args': {'name': '박혜리', 'address': ROAD}, 'lead': lead, 'names': names, 'addr': ROAD},
        ensure_ascii=False,
    )
    done = subprocess.run(
        [node, '-e', HARNESS, str(SCRIPT), payload],
        capture_output=True, text=True, encoding='utf-8', timeout=60, check=False,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.strip().splitlines()[-1])


NAMES = ['박혜리', 'POIZON KR', '이경진', '박진솔', '서부경', '이학준']


@pytest.mark.parametrize('lead', [False, True])
def test_saved_row_found_with_or_without_discount_dialog_text(lead: bool):
    """할인혜택 창 글자가 배송지 창 글자 앞에 붙어도 저장한 줄(박혜리)을 골라 선택한다."""
    out = run_script(lead, NAMES)
    note = out['result'].get('note') or ''
    assert '저장한 배송지 줄 없음' not in note, out['result']
    assert 338 in out['clicked'], out
