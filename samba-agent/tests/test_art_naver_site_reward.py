"""사이트 견적 적립과 실제 네이버 적립을 구분하고 다른 주문으로 전용하지 않는다."""

import pytest
from types import SimpleNamespace

from samba_agent.agents.buyer import cheapest_quotes
from samba_agent.agents.source_detail import actual_cost, with_art_site_reward


def detail():
    return dict(source_order_no='2026120376546', paid=97800, points_used=0,
                reward=0, card='네이버페이 - 현대카드', naver_reward=489,
                payment_verified=True, payment_kind='card')


def handoff():
    return dict(buy_source='ABCmart', source_order_no='2026120376546',
                paid=97800, points_used=0, site_reward=1960)


def test_quote_keeps_site_reward_separate_from_naver_estimate():
    row = cheapest_quotes([dict(method='네이버페이', cost=97800, reward=1960)], None)[0]
    assert row['reward'] == 2938
    assert row['site_reward'] == 1960
    assert row['cost'] == 92221


def test_graph_handoff_preserves_site_quote_after_payer_success_flag():
    from samba_agent.agents.contracts import AgentResult
    from samba_agent.supervisor.assign import _handoff

    state = {'results': {
        'buyer.abc': AgentResult(status='ok', reason='quote', payload={**handoff(), 'reward': 2938}),
        'payer': AgentResult(status='ok', reason='paid', payload={'paid': True, 'source_order_no': '2026120376546'}),
    }}
    out = _handoff(state)
    assert out['site_reward'] == 1960
    assert out['paid'] == 97800
    assert out['source_order_no'] == '2026120376546'


@pytest.mark.parametrize('site', ['ABCmart', 'GrandStage'])
def test_verified_same_order_keeps_site_quote_and_actual_naver_once(site):
    h = {**handoff(), 'buy_source': site}
    result = with_art_site_reward(detail(), h)
    assert result['reward'] == 1960
    assert result['naver_reward'] == 489
    assert actual_cost(result) == 92710
    assert detail()['reward'] == 0


@pytest.mark.parametrize('changes', [
    {'buy_source': 'LOTTEON'}, {'source_order_no': 'other'},
    {'paid': 97000}, {'points_used': 100}, {'site_reward': None},
    {'site_reward': True}, {'site_reward': float('nan')},
    {'site_reward': float('inf')}, {'site_reward': -1},
])
def test_incomplete_or_other_quote_cannot_reduce_actual_cost(changes):
    original = detail()
    assert with_art_site_reward(original, {**handoff(), **changes}) == original
    assert actual_cost(original) == 94670


def test_legacy_combined_reward_is_not_automatically_decomposed():
    h = handoff()
    h.pop('site_reward')
    h['reward'] = 2938
    assert with_art_site_reward(detail(), h)['reward'] == 0


@pytest.mark.parametrize('changes', [
    {'source_order_no': 'other'}, {'payment_verified': False},
    {'paid': 97700}, {'points_used': None}, {'reward': 1234},
    {'card': '현대카드'},
])
def test_actual_site_values_or_identity_uncertainty_are_preserved(changes):
    original = {**detail(), **changes}
    assert with_art_site_reward(original, handoff()) == original


def test_receipt_path_keeps_site_reward_and_naver_reward_distinct():
    original = {**detail(), 'reward': 1960}
    result = with_art_site_reward(original, handoff())
    assert actual_cost(result) == 92710


def test_recorder_preserves_actual_points_before_site_reward_guard():
    from samba_agent.agents.recorder import RecorderAgent

    agent = RecorderAgent.__new__(RecorderAgent)
    agent.script_json = lambda *args, **kwargs: {**detail(), 'points_used': 100}
    agent.step = agent.note = lambda *args: None
    agent._estimate_gap = None
    a = SimpleNamespace(handoff={**handoff(), 'cost': 92221, 'card': '네이버페이'},
                        order=SimpleNamespace(source='ABCmart', product_url='', order_no='test-order', account='test'))
    values = {'real_price': 92221}
    agent._apply_actual_cost(a, values, '2026120376546')
    assert values['real_price'] == 94770


def test_verifier_uses_actual_points_instead_of_quoted_zero():
    from samba_agent.agents.verifier import VerifierAgent

    agent = VerifierAgent.__new__(VerifierAgent)
    agent.script_json = lambda *args, **kwargs: {**detail(), 'points_used': 100}
    agent.step = agent.note = lambda *args: None
    agent._read_samba = lambda a: ({'source_order_no': '2026120376546', 'real_price': 94770}, [])
    agent._identity_check = lambda *args: ([], [])
    a = SimpleNamespace(handoff={**handoff(), 'card': '네이버페이'},
                        expected={'source_order_no': '2026120376546', 'real_price': 94770},
                        order=SimpleNamespace(source='ABCmart', product_url='', order_no='test-order', account='test'), dry_run=False)
    assert agent._verify(a).status == 'ok'


def test_ledger_keeps_both_product_rows_with_same_market_number(tmp_path):
    from samba_agent.ops.crosscheck import Ledger

    ledger = Ledger(tmp_path / 'ledger.sqlite')
    ledger.put('same-market-order', 'source-1', 92710, 2300, wave_id='row-1')
    ledger.put('same-market-order', 'source-2', 92710, 2300, wave_id='row-2')
    rows = ledger.recent()
    assert {r.wave_key for r in rows} == {'row-1', 'row-2'}
    ledger.put('same-market-order', 'source-1', 92710, 2300)
    assert {r.wave_key for r in ledger.recent()} == {'row-1', 'row-2'}
