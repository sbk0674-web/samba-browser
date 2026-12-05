"""롯데온 배송지 스크립트 — 행정구역 개편(인천 서구 → 서해구·검단구)으로 옛 구 이름 검색이 0건일 때의 주소 검색.

실기 2026-11-29 21315232129563299(포이즌 수령지 '인천광역시 서구 원창동 488'): 롯데온 주소 검색은
'인천광역시 서구 원창동 488'·'서구 원창동 488' 에 0건, '원창동 488' 에 12건(첫 줄 '[22769] 인천 서해구 원창동 488
도로명 인천 서해구 원석로 196')을 준다. 스크립트가 동+번지로 다시 찾고 '서해구' 줄을 '서구' 주문의 줄로 받아야 한다.
아래 결과 줄은 그날 진단 레인에서 실제로 읽은 글자 그대로다.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from samba_agent.agents.buyer import join_jibun, shipping_matches

SCRIPT = Path(__file__).parents[1] / 'site-scripts' / 'lotteon_set_shipping.js'

WONCHANG = [
    '[22769] 인천 서해구 원창동 488 도로명 인천 서해구 원석로 196',
    '[22769] 인천 서해구 원창동 488-11 도로명 인천 서해구 북항로32번길 73',
    '[22769] 인천 서해구 원창동 488-10 도로명 인천 서해구 북항로32번길 77',
    '[22769] 인천 서해구 원창동 488-2 도로명 인천 서해구 북항로32번길 81',
    '[22769] 인천 서해구 원창동 488-5 도로명 인천 서해구 원석로 196',
]

# 가짜 주문서 화면 — 변경 → 목록(수정 3개) → 셋째 줄 수정 폼 → 우편번호 찾기 → 주소 검색 → 결과 줄 고르기 → 상세주소
HARNESS = r"""
const fs=require('fs');
const source=fs.readFileSync(process.argv[1],'utf8');
const input=JSON.parse(process.argv[2]);
const run=new (Object.getPrototypeOf(async function(){}).constructor)('args','tabs','page','sleep',source);
(async()=>{
let state='sheet',lines=[],picked=null;const queries=[],typed=[];
const URL='https://www.lotteon.com/p/order/orderSheet/one/payments';
const form=['[40] textbox "받는 분을 입력해 주세요" value="옛이름"','[41] textbox "휴대폰 번호" value="01000000000"','[42] button "우편번호 찾기"'];
const tree=()=>{
  if(state==='sheet')return['[10] button "변경"'];
  if(state==='list')return['[20] button "새 배송지 추가"','[31] button "수정"','[32] button "수정"','[33] button "수정"'];
  if(state==='form')return form;
  if(state==='search')return form.concat(['[50] textbox "예) 올림픽로 300"','[51] button "검색"'],lines.map((t,i)=>`[${60+i}] link "${t}"`));
  return form.concat(['[90] textbox "상세주소"','[91] button "사용"']);
};
const page={
  url:async()=>URL,waitFor:async()=>true,
  get:async q=>{const all=tree();const want=q&&q.query;return{tree:(want?all.filter(l=>l.includes(want)):all).join('\n')+'\nPAGE TEXT:\n'}},
  click:async id=>{
    if(id===10)state='list';else if(id===33)state='form';else if(id===42)state='search';
    else if(id===51)lines=input.results[queries[queries.length-1]]||[];
    else if(id>=60&&id<90){picked=lines[id-60];state='picked'}
  },
  type:async(id,v)=>{typed.push([id,v]);if(id===50)queries.push(v)},
};
const tabs={list:async()=>[{id:'t1',url:URL,profile:'p'}],switch:async()=>'ok: now working in tab t1'};
const result=await run({...input.args,tab:'t1',profile:'p'},tabs,page,async()=>{});
console.log(JSON.stringify({result,queries,picked,typed,chars:source.length}));
})().catch(e=>{console.error(e);process.exit(1)});
"""


def run_script(args: dict[str, str], results: dict[str, list[str]]) -> dict:
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js required for saved browser script test')
    payload = json.dumps({'args': args, 'results': results}, ensure_ascii=False)
    done = subprocess.run(
        [node, '-e', HARNESS, str(SCRIPT), payload], capture_output=True, text=True, encoding='utf-8'
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.strip().splitlines()[-1])


POIZON = {'name': 'POIZONKR', 'address': '인천광역시 서구 원창동 488', 'address_detail': '로지스허브 9층910호'}


def test_old_district_name_falls_back_to_dong_and_lot_search():
    """옛 구 이름('서구') 검색이 0건이면 동+번지('원창동 488')로 다시 찾아 서해구의 그 번지 줄을 고른다."""
    out = run_script(POIZON, {'원창동 488': WONCHANG})
    result = out['result']
    assert result.get('error') is None, result
    assert out['queries'][0] == '인천광역시 서구 원창동 488'
    assert out['queries'][-1] == '원창동 488'
    assert out['picked'] == WONCHANG[0]
    assert result['address'] == '인천 서해구 원창동 488'
    assert result['zip'] == '22769'
    assert result['phone_field_id'] == 41
    assert [90, '로지스허브 9층910호'] in out['typed']
    # 하네스 대조(이름·시군구·번지)가 이 되읽기를 같은 곳으로 본다 — 삼바가 주는 모양 그대로(주소에 동, 상세에 주소+번지)
    wave = {
        'name': 'POIZONKR',
        'address': '인천광역시 서구 원창동',
        'address_detail': '인천광역시 서구 원창동  488 로지스허브 9층910호',
        'postal_code': '',
    }
    assert join_jibun(wave)['address'] == POIZON['address']
    assert shipping_matches(join_jibun(wave), result)


def test_exact_lot_line_wins_even_when_listed_later():
    """같은 번지로 시작하는 부번 줄(488-11…)이 먼저 나와도 번지가 정확히 같은 줄을 고른다."""
    shuffled = [WONCHANG[1], WONCHANG[4], WONCHANG[0], WONCHANG[2]]
    out = run_script(POIZON, {'원창동 488': shuffled})
    assert out['picked'] == WONCHANG[0]
    assert out['result']['address'] == '인천 서해구 원창동 488'


def test_new_district_name_order_still_matches():
    """주문이 새 구 이름('서해구')으로 와도 첫 검색에서 그 줄을 고른다."""
    args = {**POIZON, 'address': '인천광역시 서해구 원창동 488'}
    out = run_script(args, {'인천광역시 서해구 원창동 488': WONCHANG})
    assert out['queries'] == ['인천광역시 서해구 원창동 488']
    assert out['picked'] == WONCHANG[0]


def test_dong_lot_search_never_takes_another_city():
    """동+번지 재검색은 다른 도시의 같은 동·번지를 고르지 않는다(실기 2026-10-23 부산 남산동 → 여수 오배송)."""
    args = {'name': '홍길동', 'address': '부산광역시 금정구 남산동 262-4', 'address_detail': '2층'}
    yeosu = '[59714] 전남 여수시 남산동 262-4 도로명 전남 여수시 남산로 12'
    busan = '[46231] 부산 금정구 남산동 262-4 도로명 부산 금정구 금샘로 12'
    both = run_script(args, {'남산동 262-4': [yeosu, busan]})
    assert both['picked'] == busan
    only_other = run_script(args, {'남산동 262-4': [yeosu]})
    assert only_other['picked'] is None
    assert only_other['result']['error'] == 'res-nf'


def test_script_stays_within_app_code_limit():
    """앱 저장 스크립트는 8,000자까지다(save_script 한도)."""
    assert len(SCRIPT.read_text(encoding='utf-8')) <= 8000
