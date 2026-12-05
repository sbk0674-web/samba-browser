"""실제 남는 이익 기준: 까대기 예상 운임은 한 번만 뺀다."""

import pytest

from samba_agent.agents.buyer import margin_shipping_fee_for, margin_won_of, shipping_fee_for
from samba_agent.agents.contracts import AgentResult, OrderRef
from samba_agent.supervisor.policy import check_buyer


@pytest.mark.parametrize(
    ('kind', 'revenue', 'cost', 'expected', 'allowed'),
    [
        ('direct', 23280, 20850, 2430, True),
        ('direct', 20001, 20000, 1, True),
        ('direct', 20000, 20000, 0, False),
        ('kkadaegi', 22500, 20000, 0, False),
        ('kkadaegi', 22499, 20000, -1, False),
        ('kkadaegi', 22501, 20000, 1, True),
        ('kkadaegi', 24000, 20000, 1500, True),
    ],
)
def test_net_profit_after_expected_shipping(kind, revenue, cost, expected, allowed):
    order = OrderRef(order_no='test', source='MUSINSA', seller='KT알파', sku='파우치',
                     order_type=kind, revenue=revenue, sale_price=30000)
    estimated_fee = margin_shipping_fee_for(order, kind)
    assert estimated_fee == (2500 if kind == 'kkadaegi' else 0)
    profit = margin_won_of(order, cost + estimated_fee)
    assert profit == expected
    result = AgentResult(status='ok', reason='견적', payload={
        'card': '네이버페이', 'margin_pct': round(profit / 30000 * 100, 3), 'margin_won': profit,
    })
    assert (check_buyer(result, order.seller).status == 'ok') is allowed
    assert shipping_fee_for(order, kind) == 0


@pytest.mark.parametrize('seller', ['포이즌', '당근마켓'])
def test_existing_shipping_exceptions_are_preserved(seller):
    order = OrderRef(order_no='test', source='MUSINSA', seller=seller, sku='상품')
    assert margin_shipping_fee_for(order, 'kkadaegi') == 0


def test_verifier_receives_preserved_actual_shipping_instead_of_estimate():
    from samba_agent.supervisor.assign import _expected

    state = {'results': {
        'buyer.abc': AgentResult(status='ok', reason='발주', payload={'cost': 20000, 'shipping_fee': 0}),
        'recorder': AgentResult(status='ok', reason='실제 운임 보존', payload={'values': {'shipping_fee': 3100}}),
    }}
    assert _expected(state)['shipping_fee'] == 3100
