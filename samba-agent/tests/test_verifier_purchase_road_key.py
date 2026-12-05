"""결제 뒤 주소 대조 — 고객 주소가 지번이고 사이트 주문내역이 도로명이면, 구매 때 사이트 주소 검색 줄(지번↔도로명 짝)로
확정해 넘긴 도로명 열쇠(handoff ship_key)로 같은 곳인지 본다(실기 2026-12-05 761393649074217: 망포동 683 ↔ 태장로 45).
"""

from types import SimpleNamespace

import pytest

from samba_agent.agents.contracts import Assignment, OrderRef
from samba_agent.agents.verifier import VerifierAgent

EXPECTED = {
    'name': '시험수취인',
    'address': '경기도 수원시 영통구 망포동 683 망포마을현대2차아이파크',
    'address_detail': '205동 102호',
}
HANDOFF = {'ship_key': '태장로45', 'ship_districts': ['수원시', '영통구']}
ROAD = '경기 수원시 영통구 태장로 45(망포동, 망포마을현대2차아이파크)'


def check(address, detail='205동 102호', *, handoff=HANDOFF, name='시험수취인'):
    agent = object.__new__(VerifierAgent)
    agent._wave = SimpleNamespace(
        get_order=lambda *a, **k: SimpleNamespace(
            order_type='direct', shipping=SimpleNamespace(to_script_args=lambda: dict(EXPECTED))
        )
    )
    assignment = Assignment(
        order=OrderRef(
            order_no='ROAD-KEY-TEST', source='LOTTEON', seller='t', sku='t', option='FREE'
        ),
        allowed_tools=(),
        rules='',
        dry_run=False,
        handoff=dict(handoff),
    )
    source = {
        'selected': 'FREE',
        'qty': 1,
        'shipping': {'name': name, 'address': address, 'address_detail': detail},
    }
    return agent._identity_check(assignment, source)


def test_road_address_confirmed_at_purchase_matches_lot_address():
    assert check(ROAD) == ([], [])


def test_without_purchase_road_key_still_blocks():
    """구매 때 확정한 열쇠가 없으면 예전처럼 막는다(사람 확인)."""
    mismatch, _ = check(ROAD, handoff={})
    assert 'address' in mismatch


@pytest.mark.parametrize(
    ('address', 'detail'),
    [
        ('경기 수원시 영통구 태장로 47(망포동)', '205동 102호'),  # 같은 지번의 다른 건물(태장로 47)
        ('경기 수원시 장안구 태장로 45', '205동 102호'),  # 다른 구의 같은 도로명
        (ROAD, '205동 1102호'),  # 다른 호수
        (ROAD, '206동 102호'),  # 다른 동
    ],
)
def test_other_building_district_or_room_still_blocks(address, detail):
    mismatch, missing = check(address, detail)
    assert mismatch or missing


def test_lot_style_ship_key_is_not_used_as_road_proof():
    """열쇠가 도로명(…로/길+번호)이 아니면(지번 열쇠) 도로명 증거로 쓰지 않는다."""
    mismatch, _ = check(
        ROAD, handoff={'ship_key': '망포동683', 'ship_districts': ['수원시', '영통구']}
    )
    assert 'address' in mismatch


def test_recipient_is_still_checked():
    mismatch, missing = check(ROAD, name='다른수취인')
    assert 'recipient' in mismatch + missing
