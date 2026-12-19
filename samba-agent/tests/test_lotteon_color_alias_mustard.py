"""롯데온 색상 표기 차이 '머스터드'(주문) ↔ '머스타드'(롯데온 선택지)를 같은 색으로 본다.

실기 2026-12-19 21315240741043299 블랙야크 앵클 부츠: 주문 옵션 'EU 머스터드 EU 36 · KR 230' 인데
롯데온 색상 칸은 베이지·블랙·머스타드 라서 스냅샷이 'option not matched: 색상' 으로 멈췄다.
"""

from samba_agent.agents.buyer import BuyerAgent, lotteon_color_alias, option_color_filter

ORDER = 'EU 머스터드 EU 36 · KR 230'


def test_머스터드_주문은_스냅샷에_머스타드를_덧붙여_넘긴다():
    out = lotteon_color_alias(ORDER)
    assert '머스터드' in out and '머스타드' in out
    # 이미 롯데온 표기면 그대로 둔다
    assert lotteon_color_alias('EU 머스타드 KR 230') == 'EU 머스타드 KR 230'


def test_머스터드_주문에_머스타드_색이_담기면_같은_옵션이다():
    agent = object.__new__(BuyerAgent)
    agent._reselected = {}
    assert agent._selected_matches('머스타드 230', ORDER) is True
    # 다른 색·다른 사이즈는 여전히 다르다
    assert agent._selected_matches('블랙 230', ORDER) is False
    assert agent._selected_matches('머스타드 240', ORDER) is False


def test_머스터드_주문은_머스타드_선택지를_다른_색으로_버리지_않는다():
    assert option_color_filter(ORDER, ['머스타드 230'], ['머스타드 230']) == ['머스타드 230']
    assert option_color_filter(ORDER, ['블랙 230'], ['블랙 230']) == []
