"""롯데온 배송지 스크립트 — 주소 검색 결과에서 도로명+건물번호가 주문 주소와 똑같은 줄을 고르는가.

실기 2026-12-01 20261130118416: 주문 주소 '…○○로 65 (동, 아파트)' 를 검색하니 결과가 다섯 줄 나왔다. 맞는 줄은
'…○○로 65(동, 아파트)' 인데, 스크립트는 줄 속 숫자가 검색어 숫자와 몇 번 겹치는지만 세어 골랐다. 옆 골목 줄
'지번 …동 65-63 · 도로명 …○○로20번길 65-4' 는 지번에도 65 가 있어 두 번 겹쳤고, 그 줄이 이겨 다른 건물 주소가
수정 창에 들어갔다. 되읽기 대조가 '배송지 입력 검증에 실패했다'로 막아 결제는 안 됐지만 주문이 두 번 멈췄다.
(주소는 실제와 모양만 같은 지어낸 값이다.)
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from samba_agent.agents.buyer import shipping_matches

SCRIPT = Path(__file__).parents[1] / 'site-scripts' / 'lotteon_set_shipping.js'

ROAD = '부산광역시 동래구 가나로 65 (다라동, 마바아파트)'
QUERY = '부산광역시 동래구 가나로 65'
EXACT = '[47767] 부산 동래구 다라동 623 마바아파트 도로명 부산 동래구 가나로 65(다라동, 마바아파트)'
ALLEY_4 = '[47780] 부산 동래구 다라동 65-63 도로명 부산 동래구 가나로20번길 65-4'
ALLEY_5 = '[47780] 부산 동래구 다라동 65-21 도로명 부산 동래구 가나로20번길 65-5'
ALLEY_6 = '[47780] 부산 동래구 다라동 65-24 도로명 부산 동래구 가나로20번길 65-6'
OTHER_ALLEY = '[47779] 부산 동래구 다라동 104-1 도로명 부산 동래구 가나로22번길 65'

# 가짜 주문서 화면 — 앱의 나열 규칙을 따른다: query 를 주면 글자가 맞는 요소만, selector 만 주면 문서 순서로 150개까지.
HARNESS = r"""
const fs=require('fs');
const source=fs.readFileSync(process.argv[1],'utf8');
const input=JSON.parse(process.argv[2]);
const run=new (Object.getPrototypeOf(async function(){}).constructor)('args','tabs','page','sleep',source);
(async()=>{
let state='sheet',lines=[],picked=null;const queries=[],typed=[],clicked=[];
const URL='https://www.lotteon.com/p/order/orderSheet/one/payments';
const MAX=150;
const sheet=['[5] button "사용"','[10] button "변경"'];
const rows=[];for(let i=0;i<3;i++){rows.push(`[${100+3*i}] radio "배송지" name=memberDeliveryRadio`,`[${101+3*i}] button "수정"`,`[${102+3*i}] button "삭제"`)}
const list=['[20] button "새 배송지 추가"'].concat(rows);
const form=['[900] textbox "받는 분을 입력해 주세요" value="옛이름"','[901] textbox "휴대폰 번호" value="01000000000"','[902] button "우편번호 찾기"'];
const tree=()=>{
  if(state==='sheet')return sheet;
  if(state==='list')return sheet.concat(list);
  if(state==='form')return sheet.concat(list,form);
  if(state==='search')return sheet.concat(list,form,['[910] textbox "예) 올림픽로 300"','[911] button "검색"'],lines.map((t,i)=>`[${920+i}] link "${t}"`));
  return sheet.concat(list,form,['[910] textbox "예) 올림픽로 300"','[911] button "검색"'],lines.map((t,i)=>`[${920+i}] link "${t}"`),['[990] textbox "상세주소"','[991] button "사용"']);
};
const label=l=>(l.match(/"([^"]*)"/)||['',''])[1];
const page={
  url:async()=>URL,waitFor:async()=>true,
  get:async q=>{const all=tree();const want=q&&q.query;
    const shown=want?all.filter(l=>label(l).includes(want)):(q&&q.selector?all.filter(l=>+l.match(/\d+/)[0]>=20):all).slice(0,MAX);
    return{tree:shown.join('\n')+'\nPAGE TEXT:\n'}},
  click:async id=>{clicked.push(id);
    if(id===10)state='list';else if(id>=100&&id<900&&(id-100)%3===1)state='form';else if(id===902)state='search';
    else if(id===911)lines=input.results[queries[queries.length-1]]||[];
    else if(id>=920&&id<990){picked=lines[id-920];state='picked'}
  },
  type:async(id,v)=>{typed.push([id,v]);if(id===910)queries.push(v)},
};
const tabs={list:async()=>[{id:'t1',url:URL,profile:'p'}],switch:async()=>'ok: now working in tab t1'};
const result=await run({...input.args,tab:'t1',profile:'p'},tabs,page,async()=>{});
console.log(JSON.stringify({result,queries,picked,typed,clicked}));
})().catch(e=>{console.error(e);process.exit(1)});
"""


def run_script(args: dict[str, object], results: dict[str, list[str]]) -> dict:
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js required for saved browser script test')
    payload = json.dumps({'args': args, 'results': results}, ensure_ascii=False)
    done = subprocess.run(
        [node, '-e', HARNESS, str(SCRIPT), payload],
        capture_output=True,
        text=True,
        encoding='utf-8',
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.strip().splitlines()[-1])


ARGS = {'name': '홍길동', 'address': ROAD, 'address_detail': '107동1301호'}


@pytest.mark.parametrize(
    'lines',
    [
        # 실기 순서 그대로 — 맞는 줄이 맨 위인데도 지번에 65 가 든 옆 골목 줄이 골라졌다
        [EXACT, ALLEY_4, ALLEY_5, ALLEY_6, OTHER_ALLEY],
        # 맞는 줄이 어디에 있든 그 줄을 고른다
        [ALLEY_4, ALLEY_5, OTHER_ALLEY, EXACT, ALLEY_6],
    ],
)
def test_picks_line_whose_road_and_building_number_equal_the_order(lines: list[str]):
    out = run_script(ARGS, {QUERY: lines})
    result = out['result']
    assert result.get('error') is None, result
    assert out['picked'] == EXACT
    assert result['zip'] == '47767'
    # 하네스의 되읽기 대조도 통과한다(도로명+건물번호가 같다)
    assert shipping_matches(ARGS, result)


def test_building_number_prefix_is_not_an_exact_match():
    """'가나로 65' 주문에 '가나로 65-1'·'가나로 650' 줄은 똑같은 줄이 아니다 — 맞는 줄이 있으면 그 줄을 고른다."""
    near = [
        '[47766] 부산 동래구 다라동 65-65 도로명 부산 동래구 가나로 65-1',
        '[47765] 부산 동래구 다라동 65-650 도로명 부산 동래구 가나로 650',
        EXACT,
    ]
    out = run_script(ARGS, {QUERY: near})
    assert out['picked'] == EXACT


def test_without_exact_line_keeps_old_choice_and_harness_check_rejects_it():
    """똑같은 줄이 없으면 예전처럼 숫자가 가장 많이 겹치는 줄을 고른다 — 다른 건물이면 하네스 되읽기 대조가 막는다."""
    out = run_script(ARGS, {QUERY: [ALLEY_4, ALLEY_5]})
    result = out['result']
    assert out['picked'] == ALLEY_4
    assert not shipping_matches(ARGS, result)


def test_script_fits_app_limit():
    assert len(SCRIPT.read_text(encoding='utf-8')) <= 8000
