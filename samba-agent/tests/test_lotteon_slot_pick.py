"""롯데온 덮어쓸 배송지 칸 — 줄(라디오) 순번이 아니라 '수정' 버튼 순번으로 넘기고, 연 수정 창이 그 줄인지 이름으로 대조한다.

실기 2026-11-29 3485200516 2914928204: 배송지 목록 창 맨 위 '선택된 배송지'(기본 배송지=사무실) 머리 칸에도 수정 버튼이
있어 수정 버튼은 25개, 줄(라디오)은 24개였다. 라디오 순번 0 을 그대로 넘기자 스크립트의 ed[0] 이 사무실 기본 배송지
수정 창을 열었고, 그 칸의 공동현관 출입번호 검증('공동현관 출입번호를 입력해 주세요')에 막혀 저장이 안 돼
'저장한 배송지 줄 없음'으로 멈췄다. 같은 날 앞 주문(칸 6)은 한 칸 앞의 보호 줄을 덮어썼다.
아래 요소 번호 배열은 그날 진단 레인에서 읽은 구조 그대로다(머리 칸 수정 257 → 라디오 258·수정 260·삭제 261 → …).
"""

import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from samba_agent.agents import buyer as buyer_mod
from samba_agent.agents.base import AgentFailure

SCRIPT = Path(__file__).parents[1] / 'site-scripts' / 'lotteon_set_shipping.js'

PICK_HARNESS = r"""
const input=JSON.parse(process.argv[1]);
const run=new (Object.getPrototypeOf(async function(){}).constructor)('tabs','page','sleep',input.code);
(async()=>{
const lines=input.lines,text=input.text;
const page={
  get:async q=>{
    if(q&&q.query)return{tree:lines.filter(l=>l.includes(q.query)).join('\n')+'\nPAGE TEXT:\n'};
    return{tree:lines.join('\n')+'\nPAGE TEXT:\n'+text};
  },
  click:async()=>{},
};
const out=await run({switch:async()=>'ok'},page,async()=>{});
console.log(out);
})().catch(e=>{console.error(e);process.exit(1)});
"""


def _node() -> str:
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js required for saved browser script test')
    return node


def _pick(lines: list[str], text: str) -> dict[str, object]:
    code = (
        buyer_mod._PICK_LOTTEON_SLOT_JS.replace('__TAB__', '""')
        .replace('__NAMES__', json.dumps(['사무실이름', 'POIZON KR'], ensure_ascii=False))
        .replace('__KEYS__', json.dumps(['사무실길58', '원석로196'], ensure_ascii=False))
    )
    result = subprocess.run(
        [_node(), '-e', PICK_HARNESS, json.dumps({'code': code, 'lines': lines, 'text': text}, ensure_ascii=False)],
        capture_output=True,
        text=True,
        encoding='utf-8',
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


# 머리 칸(선택된 기본 배송지 — 라디오 없음·수정만) + 줄 4개(라디오·수정·삭제)
LINES = [
    '[257] button "수정"',
    '[258] radio "POIZON KR" name=memberDeliveryRadio value="off"',
    '[260] button "수정"',
    '[261] button "삭제"',
    '[262] radio "김고객" name=memberDeliveryRadio value="off"',
    '[264] button "수정"',
    '[265] button "삭제"',
    '[266] radio "사무실이름" name=memberDeliveryRadio value="off"',
    '[268] button "수정"',
    '[269] button "삭제"',
    '[270] radio "이 손님" name=memberDeliveryRadio value="off"',
    '[272] button "수정"',
    '[273] button "삭제"',
    '[274] button "확인"',
]
TEXT = (
    '배송지 선택 Checked 사무실이름 기본배송지 [99999] 경북 가상시 사무실길 58 1층 010-0000-0000 수정 '
    'POIZON KR [22769] 인천 서해구 원석로 196 9층 010-1111-1111 수정 삭제 '
    '김고객 [15620] 경기 안산시 상록구 가상로 12 010-2222-2222 수정 삭제 '
    '사무실이름 [99999] 경북 가상시 사무실길 58 2층 010-0000-0000 수정 삭제 '
    '이 손님 [54321] 전북 익산시 가상길 9 010-3333-3333 수정 삭제'
)


def test_pick_returns_edit_button_index_not_radio_index():
    """첫 자유 줄은 라디오 순번 1 이지만, 머리 칸 수정 버튼이 앞에 하나 있어 수정 버튼 순번은 2 다."""
    out = _pick(LINES, TEXT)
    assert out['ok'] is True
    assert out['rows'] == 'PFPF'
    assert out['target'] == 1
    assert out['edit'] == 2
    assert out['expect'] == '김고객'


def test_pick_strips_spaces_from_expected_name():
    lines = [line for line in LINES if '김고객' not in line and '[264]' not in line and '[265]' not in line]
    out = _pick(lines, TEXT.replace('김고객 [15620] 경기 안산시 상록구 가상로 12 010-2222-2222 수정 삭제 ', ''))
    assert out['target'] == 2
    assert out['edit'] == 3
    assert out['expect'] == '이손님'


def test_pick_gives_no_edit_index_when_button_is_ambiguous():
    """고른 줄과 다음 줄 사이에 수정 버튼이 없으면(번호가 어긋난 화면) 순번을 주지 않는다 — 호출부가 멈춘다."""
    lines = [line for line in LINES if '[264]' not in line]
    out = _pick(lines, TEXT)
    assert out['target'] == 1
    assert out['edit'] == -1


def _fake_buyer(result: dict[str, object]) -> SimpleNamespace:
    notes: list[str] = []
    return SimpleNamespace(
        _ship_tab='t1',
        tool=lambda name, **kw: json.dumps(result, ensure_ascii=False),
        note=lambda title, text: notes.append(text),
        notes=notes,
    )


def _buyer_class() -> type:
    return next(
        cls
        for cls in vars(buyer_mod).values()
        if isinstance(cls, type) and '_pick_lotteon_slot' in vars(cls)
    )


def test_python_side_passes_edit_index_and_expected_name():
    fake = _fake_buyer({'ok': True, 'target': 1, 'edit': 2, 'expect': '김고객', 'rows': 'PFPF', 'count': 4})
    assert _buyer_class()._pick_lotteon_slot(fake) == (2, '김고객')
    assert '수정 버튼 순번 2' in fake.notes[-1]


def test_python_side_stops_when_edit_button_unknown():
    fake = _fake_buyer({'ok': True, 'target': 1, 'edit': -1, 'expect': '', 'rows': 'PFPF', 'count': 4})
    with pytest.raises(AgentFailure) as err:
        _buyer_class()._pick_lotteon_slot(fake)
    assert '수정 버튼' in err.value.reason


def test_python_side_reports_only_protected_rows():
    fake = _fake_buyer({'ok': True, 'target': -1, 'edit': -1, 'expect': '', 'rows': 'PP', 'count': 2})
    assert _buyer_class()._pick_lotteon_slot(fake) == (-1, '')


SCRIPT_HARNESS = r"""
const fs=require('fs');
const source=fs.readFileSync(process.argv[1],'utf8');
const input=JSON.parse(process.argv[2]);
const run=new (Object.getPrototypeOf(async function(){}).constructor)('args','tabs','page','sleep',source);
(async()=>{
let state='sheet',opened=null;const typed=[],clicked=[];
const URL='https://www.lotteon.com/p/order/orderSheet/one/payments';
const names={31:'사무실이름',32:'POIZON KR',33:'김 고객'};
const tree=()=>{
  if(state==='sheet')return['[10] button "변경"'];
  if(state==='list')return['[20] button "새 배송지 추가"','[31] button "수정"','[32] button "수정"','[33] button "수정"'];
  return[`[40] textbox "받는 분을 입력해 주세요." value="${names[opened]}"`,'[41] textbox "하이픈" value="010-0000-0000"','[42] button "우편번호 찾기"'];
};
const page={
  url:async()=>URL,waitFor:async()=>true,
  get:async q=>{const all=tree();const want=q&&q.query;return{tree:(want?all.filter(l=>l.includes(want)):all).join('\n')+'\nPAGE TEXT:\n'}},
  click:async id=>{clicked.push(id);if(id===10)state='list';else if(names[id]){opened=id;state='form'}},
  type:async(id,v)=>{typed.push([id,v])},
};
const tabs={list:async()=>[{id:'t1',url:URL,profile:'p'}],switch:async()=>'ok: now working in tab t1'};
let result=null,threw='';
try{result=await run({...input,tab:'t1',profile:'p'},tabs,page,async()=>{})}catch(e){threw=String(e.message||e)}
console.log(JSON.stringify({result,threw,typed,clicked,chars:source.length}));
})().catch(e=>{console.error(e);process.exit(1)});
"""


def _run_script(args: dict[str, object]) -> dict[str, object]:
    result = subprocess.run(
        [_node(), '-e', SCRIPT_HARNESS, str(SCRIPT), json.dumps(args, ensure_ascii=False)],
        capture_output=True,
        text=True,
        encoding='utf-8',
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_script_stops_without_typing_when_opened_form_is_another_row():
    """수정 창의 받는 분이 고른 줄 이름과 다르면(사무실 칸이 열림) 아무것도 입력하지 않고 'slot' 으로 멈춘다."""
    out = _run_script({'name': '새손님', 'address': '서울 가상구 가상로 1', 'target': 0, 'expect': '김고객'})
    assert out['result']['error'] == 'slot'
    assert out['typed'] == []
    assert out['clicked'] == [10, 31]


def test_script_types_when_opened_form_is_the_expected_row():
    """이름이 같으면(띄어쓰기 무시) 그 칸에 입력을 시작한다 — 가짜 화면엔 주소 검색 칸이 없어 그 뒤 'ai' 로 끝난다."""
    out = _run_script({'name': '새손님', 'address': '서울 가상구 가상로 1', 'target': 2, 'expect': '김고객'})
    assert out['result']['error'] == 'ai'
    assert out['typed'] == [[40, '새손님']]
    assert out['clicked'][:2] == [10, 33]


def test_script_without_expect_keeps_old_behaviour():
    out = _run_script({'name': '새손님', 'address': '서울 가상구 가상로 1', 'target': 1})
    assert out['result']['error'] == 'ai'
    assert out['typed'] == [[40, '새손님']]
    assert out['clicked'][:2] == [10, 32]


def test_script_fits_app_limit():
    assert len(SCRIPT.read_text(encoding='utf-8')) <= 8000
