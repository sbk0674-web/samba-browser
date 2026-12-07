from types import SimpleNamespace

import pytest

from samba_agent.supervisor.assign import _expected, _handoff


@pytest.mark.parametrize('kind', ['direct', 'kkadaegi', 'gift'])
def test_verifier_receives_the_same_shipping_kind_as_the_recorder(kind):
    state = {
        'order': SimpleNamespace(order_type='direct'),
        'results': {
            'buyer.musinsa': SimpleNamespace(payload={'order_type': kind}),
            'payer': SimpleNamespace(payload={'source_order_no': 'paid-order'}),
        },
    }
    assert _expected(state)['order_type'] == kind
    assert _handoff(state)['order_type'] == kind


def test_missing_shipping_kind_is_not_invented():
    state = {'results': {'buyer.musinsa': SimpleNamespace(payload={})}}
    assert 'order_type' not in _handoff(state)


def _ship_state():
    return {
        'results': {
            'buyer.lotteon': SimpleNamespace(
                payload={'order_type': 'direct', 'ship_key': '신주로35-1', 'ship_districts': ['양산시']}
            ),
        },
    }


def test_verifier_receives_purchase_road_key():
    """구매가 확정한 도로명 열쇠는 검증기에 넘어가야 결제 뒤 도로명 주문내역을 지번 주소와 같은 곳으로 본다.

    실기 2026-12-07 762033167171603: 열쇠가 인계 목록에 없어 검증기가 늘 빈 값을 받았고,
    맞게 결제된 롯데온 지번 주문이 address 불일치(verify_mismatch)로 멈췄다.
    """
    out = _handoff(_ship_state(), 'verifier')
    assert out['ship_key'] == '신주로35-1'
    assert out['ship_districts'] == ['양산시']


def test_payer_does_not_receive_road_key():
    """결제 단계는 주문서와 지번 열쇠를 맞대 잘못 멈출 수 있어 기존대로 열쇠를 받지 않는다."""
    out = _handoff(_ship_state(), 'payer')
    assert 'ship_key' not in out
    assert 'ship_districts' not in out
    assert 'ship_key' not in _handoff(_ship_state())
