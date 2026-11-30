"""롯데온 배송지 스크립트 — 주소 검색 결과를 고른 뒤 '사용' 버튼을 주소록 길이와 상관없이 누르는가.

실기 2026-11-30 20261130103243287:001: 주소록이 25줄이라 배송지 창 안 요소가 150개를 넘었다. 스크립트는 '사용' 버튼을
창 전체 목록(`selector:[role=dialog]`, 앱이 150개까지만 나열)에서 찾았는데, 문서 순서로 150개째가 검색 결과 줄이라
그 뒤의 '사용' 버튼이 목록에서 빠졌다. 버튼을 못 눌러 주소 검색 창이 열린 채 이름만 바뀌고 옛 주소(다른 도시)가
그대로 저장됐고, 저장 확인이 '배송지 저장 확인 실패: 검색창1 결과4 사용0' 으로 멈췄다.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / 'site-scripts' / 'lotteon_set_shipping.js'

ROAD = '울산광역시 북구 가나1길 7-11'
ROAD_LINE = '[44254] 울산 북구 다라동 894-4 도로명 울산 북구 가나1길 7-11(다라동)'

# 가짜 주문서 화면 — 앱의 나열 규칙을 따른다: query 를 주면 글자가 맞는 요소만, selector 만 주면 문서 순서로 150개까지.
# 배송지 창(주소록 줄마다 라디오·수정·삭제)은 수정 폼·주소 검색이 열려도 그대로 남아 있다(실제 화면과 같다).
HARNESS = r"""
const fs=require('fs');
const source=fs.readFileSync(process.argv[1],'utf8');
const input=JSON.parse(process.argv[2]);
const run=new (Object.getPrototypeOf(async function(){}).constructor)('args','tabs','page','sleep',source);
(async()=>{
let state='sheet',lines=[],picked=null;const queries=[],typed=[],clicked=[];
const URL='https://www.lotteon.com/p/order/orderSheet/one/payments';
const MAX=150;
// 주문서 본문에도 '사용' 버튼(포인트)이 있다 — 주소 검색 창의 '사용' 과 헷갈리면 안 된다
const sheet=['[5] button "사용"','[10] button "변경"'];
const rows=[];for(let i=0;i<input.rows;i++){rows.push(`[${100+3*i}] radio "배송지" name=memberDeliveryRadio`,`[${101+3*i}] button "수정"`,`[${102+3*i}] button "삭제"`)}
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


def run_script(args: dict[str, object], results: dict[str, list[str]], rows: int) -> dict:
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js required for saved browser script test')
    payload = json.dumps({'args': args, 'results': results, 'rows': rows}, ensure_ascii=False)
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


@pytest.mark.parametrize('rows', [3, 25, 60])
def test_use_button_is_clicked_whatever_the_address_book_length(rows: int):
    """주소록이 길어 창 안 요소가 150개를 넘어도 검색 결과 줄 뒤의 '사용' 버튼을 찾아 누른다."""
    args = {'name': '홍길동', 'address': ROAD, 'address_detail': '302호', 'postal_code': '44254'}
    out = run_script(args, {ROAD: [ROAD_LINE]}, rows)
    result = out['result']
    assert result.get('error') is None, result
    assert out['picked'] == ROAD_LINE
    assert [990, '302호'] in out['typed']
    # 결과 줄(920)을 고른 뒤 주소 검색 창의 '사용'(991)을 누른다 — 주문서 본문의 '사용'(5)은 누르지 않는다
    assert 991 in out['clicked'], out['clicked']
    assert out['clicked'].index(991) > out['clicked'].index(920)
    assert 5 not in out['clicked']
