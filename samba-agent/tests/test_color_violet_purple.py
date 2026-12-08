from samba_agent.agents.buyer import BuyerAgent
from samba_agent.agents.order_identity import colors_in, cross_color_conflict


def _agent() -> BuyerAgent:
    agent = object.__new__(BuyerAgent)
    agent._reselected = {}
    agent.evidence = []
    agent.spec = type('S', (), {'name': 'buyer.musinsa'})()
    return agent


def test_퍼플과_바이올렛은_같은_색이다():
    # 실기 2026-12-08 21315235880523299: 마켓 '퍼플 프리 사이즈' ↔ 무신사 'VIOLET' 옵션 '바이올렛 · FREE'
    assert colors_in('퍼플 프리 사이즈') == colors_in('바이올렛 · FREE') == {'purple'}
    assert cross_color_conflict('퍼플 프리 사이즈', '바이올렛 · FREE') is None
    assert cross_color_conflict('퍼플 M', 'VIOLET · M') is None


def test_바이올렛_주문서는_퍼플_프리_주문과_맞다():
    agent = _agent()
    assert agent._selected_matches('바이올렛 · FREE', '퍼플 프리 사이즈') is True
    # 다른 색·다른 사이즈는 여전히 막는다
    assert agent._selected_matches('블랙 · FREE', '퍼플 프리 사이즈') is False
    assert agent._selected_matches('바이올렛 · M', '퍼플 L') is False
