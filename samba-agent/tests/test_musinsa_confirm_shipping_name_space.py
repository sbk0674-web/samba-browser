"""무신사 배송지 확정 스크립트 — 받는 분 이름 끝에 공백이 붙어 온 주문.

실기 2026-11-29 20261129103173493:001(KT알파, 직배): 삼바가 준 이름이 '○○○ '(끝에 공백 1칸)였다. 배송지 저장까지는
됐는데, 확정 스크립트가 방금 저장한 줄을 '이름+공백' 글자 그대로 찾아 목록의 '○○○' 줄을 못 골랐다(줄 선택 안 됨·
'변경하기' 비활성 — 증거 화면). 계정을 바꿔 두 번 모두 '주문서 되읽기 불일치 (이름 없음) (주소 없음)' 으로 멈췄다.
아래 목록 줄 모양은 그날 진단 레인에서 실제 주소록 화면을 읽은 것과 같다(줄 이름표 = 이름, 배지 줄은 배지 글자).
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / 'site-scripts' / 'musinsa_confirm_shipping.js'

# 가짜 화면 — 주문서 탭(t1) + 배송지 목록 팝업(p1, 저장 직후라 폼은 닫혀 있다).
# 줄을 눌러야 '변경하기' 가 먹고, 먹으면 팝업이 닫히며 주문서 배송지가 그 줄로 바뀐다.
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
const sheetText=()=>`주문서 ${sheet.name} 배송지 변경 ${sheet.address} 010-0000-0000 배송 요청사항`;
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

OFFICE = {'id': 10, 'label': '기본 배송지', 'name': '사무실', 'address': '경기 시험시 사무길 12 2층 102호'}
RECENT = {'id': 20, 'label': '최근 사용', 'name': '김아무', 'address': '서울 중구 다른로 9 301호'}
SAVED = {'id': 30, 'label': '홍길동', 'name': '홍길동', 'address': '전남 시험군 시험읍 시험중앙로 37 (시험 아파트) 107동103호'}
SHEET = {'name': '사무실', 'address': OFFICE['address']}


def run_script(args: dict[str, str], rows: list[dict[str, object]]) -> dict:
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js required for saved browser script test')
    payload = json.dumps({'args': args, 'rows': rows, 'sheet': SHEET}, ensure_ascii=False)
    done = subprocess.run(
        [node, '-e', HARNESS, str(SCRIPT), payload],
        capture_output=True,
        text=True,
        encoding='utf-8',
        timeout=120,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_trailing_space_in_name_still_picks_the_saved_row():
    """이름 끝에 공백이 붙어 와도 방금 저장한 줄을 골라 주문서에 반영한다."""
    args = {'name': '홍길동 ', 'address': SAVED['address'] + ' '}
    out = run_script(args, [OFFICE, RECENT, SAVED])
    assert out['selected'] == SAVED['id'], out['result']
    assert out['popup'] is False
    assert out['sheet']['name'] == '홍길동'
    assert out['result']['ok'] is True, out['result']
    assert out['result']['name'].strip() == '홍길동'
    # 검색칸에도 공백 없는 이름을 넣는다
    assert out['search'] == '홍길동'


def test_plain_name_keeps_working():
    """공백 없는 보통 이름은 예전처럼 고른다."""
    out = run_script({'name': '홍길동', 'address': SAVED['address']}, [OFFICE, RECENT, SAVED])
    assert out['selected'] == SAVED['id']
    assert out['result']['ok'] is True, out['result']


def test_script_stays_within_app_code_limit():
    """앱 저장 스크립트는 8,000자까지다(save_script 한도)."""
    assert len(SCRIPT.read_text(encoding='utf-8')) <= 8000
