from samba_agent.agents.buyer import BuyerAgent
from samba_agent.agents.order_identity import colors_in, cross_color_conflict


def _agent() -> BuyerAgent:
    agent = object.__new__(BuyerAgent)
    agent._reselected = {}
    agent.evidence = []
    agent.spec = type('S', (), {'name': 'buyer.cm29'})()
    return agent


def test_블랙_페퍼콘스는_브라운이다():
    # 실기 2026-12-08 21315235910273299: 29CM 언더아머 크로스백 로우(색 Brown 하나) ↔ 주문 '블랙 페퍼콘스 MD'
    assert colors_in('블랙 페퍼콘스 MD') == {'brown'}
    assert colors_in('Black Peppercorn M') == {'brown'}
    assert cross_color_conflict('블랙 페퍼콘스 MD', 'Brown-MD') is None
    # 진짜 블랙은 그대로 블랙이다
    assert colors_in('블랙 M') == {'black'}
    assert cross_color_conflict('블랙 M', 'Brown-M') is not None


def test_블랙_페퍼콘스_주문은_브라운_선택지와_맞다():
    agent = _agent()
    opts = ['Brown-SM', 'Brown-MD', 'Brown-LG', 'Brown-XXL']
    assert agent._match_options(opts, '블랙 페퍼콘스 MD') == ['Brown-MD']
    assert agent._selected_matches('Brown-MD', '블랙 페퍼콘스 MD') is True
    assert agent._selected_matches('Brown-LG', '블랙 페퍼콘스 MD') is False
    # 진짜 블랙 주문은 브라운만 있는 상품과 맞지 않는다
    assert agent._match_options(opts, '블랙 MD') == []
