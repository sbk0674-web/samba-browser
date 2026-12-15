from samba_agent.agents.buyer import BuyerAgent
from samba_agent.agents.order_identity import cross_color_conflict, option_color_filter

OPTIONS = ['Green-LG', 'Green-MD', 'Green-XXL', 'Green-SM', 'Green-XL', 'Green-3XL']


def _agent() -> BuyerAgent:
    agent = object.__new__(BuyerAgent)
    agent._reselected = {}
    agent.evidence = []
    agent.spec = type('S', (), {'name': 'buyer.cm29'})()
    return agent


def test_색이_Green_하나뿐인_상품은_민트_주문과_맞다():
    # 실기 2026-12-15 29CM 언더아머 쇼츠 21315238978413299: 주문 '민트색 LG' ↔ 선택지 'Green-LG' (대표 사진이 민트색)
    agent = _agent()
    assert agent._match_options(OPTIONS, '민트색 LG') == ['Green-LG']
    assert agent._selected_matches('Green-LG', '민트색 LG') is True
    assert cross_color_conflict('민트색 LG', 'Green-LG') is None


def test_민트_선택지가_따로_있으면_그린은_버린다():
    assert option_color_filter('민트색 LG', ['Mint-LG', 'Green-LG'], ['Mint-LG', 'Green-LG']) == ['Mint-LG']


def test_다른_색_사이즈는_여전히_막는다():
    agent = _agent()
    assert agent._selected_matches('Black-LG', '민트색 LG') is False
    assert agent._selected_matches('Green-MD', '민트색 LG') is False
    # 그린 주문에 민트 상품은 되지 않는다
    assert cross_color_conflict('그린 LG', 'Mint-LG') is not None
