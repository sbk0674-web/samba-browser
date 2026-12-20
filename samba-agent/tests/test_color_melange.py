"""멜란지는 회색 계열 색이다 — 블랙 주문에 라이트 멜란지 상품을 같은 색으로 받지 않는다.

실기 2026-12-21 21315241420323299: 롯데온 블랙 95 품절 → 교차 비교가 SSG 라이트 멜란지(JWTBW25261LML)를
같은 상품으로 받아 결제창까지 갔다가 '고른 옵션이 후보에 없다' 로 멈췄다.
"""

from samba_agent.agents.order_identity import colors_in, cross_color_conflict


def test_melange_is_grey() -> None:
    assert colors_in('라이트 멜란지/95') == {'grey'}
    assert colors_in('라이트멜란지') == {'grey'}


def test_black_order_vs_light_melange_product_conflicts() -> None:
    clash = cross_color_conflict(
        '코오롱스포츠 남성 니트페이스 집업 티셔츠 JWTBW25261LML [블랙 95 · KR 95] 블랙 95 · KR 95',
        '[코오롱스포츠] 25FW 남성 니트페이스 집업 티셔츠 JWTBW25261LML 라이트 멜란지/95',
    )
    assert clash == ({'black'}, {'grey'})


def test_grey_order_vs_melange_product_ok() -> None:
    assert cross_color_conflict('그레이 95', '라이트 멜란지/95') is None
