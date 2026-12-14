"""롯데온 배송지 스크립트 — 수정 창의 받는 분 이름이 늦게 채워져도 '다른 줄'(slot)로 오판하지 않는가.

실기 2026-12-14 764675717201949: 수정 창이 뜬 지 1초에는 이름 칸이 비어 있고 2~3초 뒤에 그 줄의 이름이 채워졌다.
스크립트가 빈 값을 고른 줄 이름과 견줘 'slot' 으로 멈췄다(같은 날 17:02 다른 주문도 같은 모양).
"""

import pytest

import test_lotteon_set_shipping_use_button as base

FILLED = '\'[900] textbox "받는 분을 입력해 주세요" value="옛이름"\''
# 창을 연 뒤 이름 칸을 input.empty 번 읽을 때까지는 빈 값으로 보인다
SLOW_HARNESS = base.HARNESS.replace(
    "return{tree:shown.join('\\n')+'\\nPAGE TEXT:\\n'}},",
    "let body=shown.join('\\n');"
    "if(want==='받는 분을 입력'&&state==='form'&&(input.empty||0)>0){input.empty--;"
    "body=body.replace('value=\"옛이름\"','value=\"\"')}"
    "return{tree:body+'\\nPAGE TEXT:\\n'}},",
)

ARGS = {
    'name': '홍길동',
    'address': base.ROAD,
    'address_detail': '302호',
    'postal_code': '44254',
    'target': 1,
}


def run_slow(monkeypatch: pytest.MonkeyPatch, empty: int, expect: str) -> dict:
    assert SLOW_HARNESS != base.HARNESS
    harness = SLOW_HARNESS.replace(
        'const run=', f'input.empty={empty};\nconst run=', 1
    )
    monkeypatch.setattr(base, 'HARNESS', harness)
    return base.run_script({**ARGS, 'expect': expect}, {base.ROAD: [base.ROAD_LINE]}, 3)


@pytest.mark.parametrize('empty', [1, 3, 6])
def test_name_filled_late_is_not_a_wrong_row(monkeypatch: pytest.MonkeyPatch, empty: int):
    """이름이 늦게 채워지면 기다렸다가 견준다 — 같은 줄이면 그대로 입력한다."""
    out = run_slow(monkeypatch, empty, '옛이름')
    assert out['result'].get('error') is None, out['result']
    assert [900, '홍길동'] in out['typed']


def test_other_row_still_stops_before_typing(monkeypatch: pytest.MonkeyPatch):
    """늦게 채워진 이름이 고른 줄과 다르면 아무것도 입력하지 않고 멈춘다."""
    out = run_slow(monkeypatch, 2, '다른사람')
    assert out['result']['error'] == 'slot'
    assert out['typed'] == []


def test_name_never_filled_stops_before_typing(monkeypatch: pytest.MonkeyPatch):
    """끝까지 비어 있으면 어느 줄인지 알 수 없어 입력하지 않는다."""
    out = run_slow(monkeypatch, 999, '옛이름')
    assert out['result']['error'] == 'slot'
    assert out['typed'] == []
