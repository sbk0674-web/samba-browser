"""동·호수 뒤에 건물명을 다시 적은 주문 — 주문 상세 주소에 그 건물명이 이미 보이면 상세주소는 동·호수로 대조한다.

실기 2026-12-13 764317045374984: 삼바 상세주소 '…동…호 ○○테크노벨리 ○○○○○ ( ○○○○○ ○○테크노밸리 )',
롯데온 주문 상세는 '도로명 주소(○○면, 건물명) …동…호 배송방법 …' 한 칸이라 맞게 배송됐는데 address_detail 불일치로 멈췄다.
"""

from types import SimpleNamespace

import pytest

from samba_agent.agents.contracts import Assignment, OrderRef
from samba_agent.agents.verifier import VerifierAgent

DETAIL = '105동804호 예시테크노벨리 고운예시마을 ( 고운예시마을 예시테크노밸리 )'
ROAD = '충청남도 예시시 예시면 예시3로 57-30'
SHOWN = '충남 예시시 예시면 예시3로 57-30(예시면, 고운예시마을예시테크노밸리)'


def check(shown_address: str, detail: str = DETAIL) -> list[str]:
    ship = {'name': '시험수취인', 'address': ROAD, 'address_detail': detail}
    agent = object.__new__(VerifierAgent)
    agent._wave = SimpleNamespace(get_order=lambda *a, **k: SimpleNamespace(
        order_type='direct', shipping=SimpleNamespace(to_script_args=lambda: ship)))
    assignment = Assignment(order=OrderRef(order_no='ADDR-TEST', source='LOTTEON', seller='test',
        sku='item', option='블랙 ONE'), allowed_tools=(), rules='', dry_run=False)
    source = {'selected': '블랙 / ONE', 'qty': 1,
              'shipping': {'name': '시험수취인', 'address': shown_address, 'address_detail': ''}}
    mismatch, missing = agent._identity_check(assignment, source)
    assert not missing
    return mismatch


def test_repeated_building_name_shown_in_address_is_not_a_mismatch():
    assert check(f'{SHOWN} 105동804호 배송방법 문 앞에 놓아주세요') == []


@pytest.mark.parametrize('shown', [
    # 호수가 다르면 그대로 불일치
    f'{SHOWN} 105동805호 배송방법 문 앞에 놓아주세요',
    f'{SHOWN} 배송방법 문 앞에 놓아주세요',
    # 건물명이 주문 상세 주소에 보이지 않으면 뒤쪽 낱말을 버리지 않는다
    '충남 예시시 예시면 예시3로 57-30 105동804호 배송방법 문 앞에 놓아주세요',
])
def test_room_or_building_difference_still_blocks(shown: str):
    assert 'address_detail' in check(shown)


def test_trailing_delivery_location_missing_from_address_is_kept():
    detail = '105동804호 지하주차장입구'
    assert check(f'{SHOWN} 105동804호', detail) == ['address_detail']
