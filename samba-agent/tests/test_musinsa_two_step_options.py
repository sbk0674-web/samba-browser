from samba_agent.agents.buyer import BuyerAgent, matching_options


class _Order:
    option = '블랙/BLK L/XL'


class _Assign:
    order = _Order()


def _agent() -> BuyerAgent:
    agent = object.__new__(BuyerAgent)
    agent._reselected = {}
    agent.evidence = []
    agent.notes = []
    agent.spec = type('S', (), {'name': 'buyer.musinsa'})()
    agent.note = lambda *a, **k: None  # type: ignore[method-assign]
    return agent


def test_2단_옵션은_주문서에_담긴_옵션을_선택지에_더한다():
    # 실기 2026-12-09 21315236097623299: 선택지 ['Black'] · 주문서 'BLK Black · L/XL' · 주문 '블랙/BLK L/XL'
    agent = _agent()
    snap: dict[str, object] = {'options': ['Black'], 'selected': 'BLK Black · L/XL'}
    agent._add_selected_to_options(_Assign(), snap)  # type: ignore[arg-type]
    assert snap['options'] == ['Black', 'BLK Black · L/XL']
    assert matching_options(snap['options'], '블랙/BLK L/XL')  # type: ignore[arg-type]


def test_주문서_옵션이_다른_사이즈면_더하지_않는다():
    agent = _agent()
    snap: dict[str, object] = {'options': ['Black'], 'selected': 'BLK Black · S/M'}
    agent._add_selected_to_options(_Assign(), snap)  # type: ignore[arg-type]
    assert snap['options'] == ['Black']


def test_주문서를_못_읽었으면_더하지_않는다():
    agent = _agent()
    snap: dict[str, object] = {'options': ['Black'], 'selected': '', 'order_form_missing': True}
    agent._add_selected_to_options(_Assign(), snap)  # type: ignore[arg-type]
    assert snap['options'] == ['Black']
