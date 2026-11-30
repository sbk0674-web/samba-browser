"""롯데온 배송지 스크립트 — 상세주소 자르기(20자)가 어떤 괄호 모양에서도 끝나는가.

실기 2026-11-30 20261129061786: 상세주소가 '…101호 ((○○동 123-4))' 처럼 겹괄호로 끝나는 28자였다.
20자를 넘고 ')' 로 끝나면 끝 괄호 묶음을 떼는 반복문이 겹괄호는 떼지 못해 끝없이 돌았고, 저장 스크립트는
앱 본체에서 돌기 때문에 삼바 브라우저 전체가 CPU 100% 로 멈췄다(10:43·12:44 두 번, 사람이 앱을 꺼야 풀렸다).
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from samba_agent.agents.buyer import shipping_matches

SCRIPT = Path(__file__).parents[1] / 'site-scripts' / 'lotteon_set_shipping.js'

ROAD = '경기도 성남시 분당구 판교로12번길 34'
ROAD_LINE = '[13487] 경기 성남시 분당구 삼평동 600 도로명 경기 성남시 분당구 판교로12번길 34'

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
console.log(JSON.stringify({result,queries,picked,typed}));
})().catch(e=>{console.error(e);process.exit(1)});
"""


def run_script(args: dict[str, str], results: dict[str, list[str]]) -> dict:
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js required for saved browser script test')
    payload = json.dumps({'args': args, 'results': results}, ensure_ascii=False)
    # 시간 제한 — 스크립트가 끝나지 않으면(무한 반복) 시험이 멈추지 않고 실패로 끝난다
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


@pytest.mark.parametrize(
    ('detail', 'typed'),
    [
        # 실기 모양: 겹괄호로 끝나는 28자 — 예전 판은 여기서 끝나지 않았다
        ('한빛마을아파트단지 101호 ((가나동 123-4))', '한빛마을아파트단지 101호'),
        ('한빛마을아파트단지 101동 1203호 (((가나동)))', '한빛마을아파트단지 101동 1203호'),
        # 닫는 괄호만 있거나 괄호 안에 괄호가 있어도 끝난다(뗄 수 있는 데까지 떼고 20자에서 자른다)
        ('한빛마을아파트단지 101동 1203호 가나동)', '한빛마을아파트단지 101동 1203호'),
        ('한빛마을아파트단지 101동 1203호 (가나동 (상가))', '한빛마을아파트단지 101동 1203호'),
        # 예전부터 되던 모양은 그대로다
        ('한빛마을아파트단지 101동 1203호 (가나동) (공동현관)', '한빛마을아파트단지 101동 1203호'),
        ('101동 1203호 ((가나동))', '101동 1203호 ((가나동))'),
        ('101동 1203호', '101동 1203호'),
    ],
)
def test_detail_trim_always_ends(detail: str, typed: str):
    """상세주소가 20자를 넘고 괄호가 겹치거나 짝이 안 맞아도 스크립트가 끝나고, 끝 괄호를 뗀 값을 넣는다."""
    args = {'name': '홍길동', 'address': ROAD, 'address_detail': detail}
    out = run_script(args, {ROAD: [ROAD_LINE]})
    result = out['result']
    assert result.get('error') is None, result
    assert out['picked'] == ROAD_LINE
    assert [90, typed] in out['typed']
    # 되읽기에는 자르기 전 상세주소를 그대로 알린다(하네스 대조용)
    assert result['address_detail'] == detail
    assert shipping_matches(args, result)


def test_script_stays_within_app_code_limit():
    """앱 저장 스크립트는 8,000자까지다(save_script 한도)."""
    assert len(SCRIPT.read_text(encoding='utf-8')) <= 8000


# ---- 판매처가 가려 보낸 이름('홍길*') ----


def test_masked_name_keeps_star_for_the_script():
    """이름 정리는 괄호·기호만 빼고 가린 글자 '*' 는 남긴다 — 빼면 두 글자만 들어가 되읽기가 어긋난다.

    실기 2026-11-30 20261129061786: 현대H몰이 받는 분 끝 글자를 '*' 로 가려 보냈고, 11-29 에 넣은 이름 정리가
    '*' 까지 지워 '배송지 입력 검증에 실패'로 멈췄다.
    """
    from samba_agent.agents.buyer import _same_name, lotteon_recipient_name

    assert lotteon_recipient_name('홍길*') == '홍길*'
    assert lotteon_recipient_name('홍*동') == '홍*동'
    # 괄호·기호는 예전처럼 뺀다(실기 2026-11-29 '천서O(이영희)')
    assert lotteon_recipient_name('천서O(이영희)') == '천서O이영희'
    assert lotteon_recipient_name(' 홍길동 ') == '홍길동'
    assert _same_name('홍길*', lotteon_recipient_name('홍길*'))


def test_masked_name_is_typed_with_o_and_read_back_matches():
    """스크립트는 '*' 를 'O' 로 바꿔 넣고, 되읽기에는 넘겨받은 이름을 돌려줘 하네스 대조가 맞는다."""
    from samba_agent.agents.buyer import lotteon_recipient_name

    order = {'name': '홍길*', 'address': ROAD, 'address_detail': '101동 1203호'}
    out = run_script({**order, 'name': lotteon_recipient_name(order['name'])}, {ROAD: [ROAD_LINE]})
    result = out['result']
    assert result.get('error') is None, result
    assert [40, '홍길O'] in out['typed']
    assert result['name'] == '홍길*'
    assert shipping_matches(order, result)
