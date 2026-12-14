"""주소가 기본·상세 칸에 나뉘어도 건물·호수·수취인을 모두 대조한다."""

from types import SimpleNamespace

import pytest

from samba_agent.agents.contracts import Assignment, OrderRef
from samba_agent.agents.verifier import VerifierAgent


def check(address, *, structured, name='시험수취인', qty=1, repeat_prefix=False):
    expected = {
        'name': '시험수취인', 'address': '인천광역시 서구 원창동',
        'address_detail': '488 로지스허브 703호',
    }
    if repeat_prefix:
        expected['address_detail'] = expected['address'] + ' ' + expected['address_detail']
    agent = object.__new__(VerifierAgent)
    agent._wave = SimpleNamespace(get_order=lambda *a, **k: SimpleNamespace(
        order_type='direct', shipping=SimpleNamespace(to_script_args=lambda: expected)))
    assignment = Assignment(
        order=OrderRef(order_no='SPLIT-TEST', source='MUSINSA', seller='test', sku='test', option='L'),
        allowed_tools=(), rules='', dry_run=False,
    )
    source = {'selected': 'L', 'qty': qty}
    if structured:
        source['shipping'] = {'name': name, 'address': address, 'address_detail': ''}
    else:
        source['shipping_text'] = f'{name} {address}'
    return agent._identity_check(assignment, source)


@pytest.mark.parametrize('structured', [False, True])
@pytest.mark.parametrize('repeat_prefix', [False, True])
@pytest.mark.parametrize('address', [
    '인천광역시 서구 원창동 488 로지스허브 703호',
    '인천 서해구 원석로 196 703호',
])
def test_split_known_lot_and_road_address_match(structured, repeat_prefix, address):
    assert check(address, structured=structured, repeat_prefix=repeat_prefix) == ([], [])


@pytest.mark.parametrize('structured', [False, True])
@pytest.mark.parametrize('address', [
    '인천 서해구 원창동 488-1 로지스허브 703호',
    '인천 서해구 원석로 196 1703호',
    '서울 서구 원석로 196 703호',
])
def test_wrong_building_room_or_city_still_blocks(structured, address):
    mismatch, missing = check(address, structured=structured)
    assert mismatch or missing


@pytest.mark.parametrize('structured', [False, True])
def test_full_address_does_not_skip_recipient_or_quantity(structured):
    address = '인천 서해구 원석로 196 703호'
    mismatch, missing = check(address, structured=structured, name='다른수취인')
    assert 'recipient' in mismatch + missing
    mismatch, missing = check(address, structured=structured, qty=2)
    assert 'qty' in mismatch


@pytest.mark.parametrize('shown, ok', [
    ('POIZONKR', True),
    ('POIZON KR', True),
    ('POIZONKRX', False),
    ('POIZON', False),
])
def test_text_detail_matches_name_saved_without_spaces(shown, ok):
    """SSG 는 받는 분 'POIZON KR' 를 'POIZONKR' 로 저장한다(실측 2026-12-14 21315238518413299)."""
    expected = {'name': 'POIZON KR', 'address': '인천광역시 서구 원창동', 'address_detail': '488 로지스허브 703호'}
    agent = object.__new__(VerifierAgent)
    agent._wave = SimpleNamespace(get_order=lambda *a, **k: SimpleNamespace(
        order_type='direct', shipping=SimpleNamespace(to_script_args=lambda: expected)))
    assignment = Assignment(
        order=OrderRef(order_no='NOSPACE-TEST', source='SSG', seller='test', sku='test', option='285'),
        allowed_tools=(), rules='', dry_run=False,
    )
    text = f'받으시는 분 성함 {shown} 받으시는 주소 인천광역시 서해구 원석로196, 로지스허브 703호 (원창동)'
    mismatch, missing = agent._identity_check(assignment, {'selected': '285', 'qty': 1, 'shipping_text': text})
    assert mismatch == []
    assert missing == ([] if ok else ['recipient'])
