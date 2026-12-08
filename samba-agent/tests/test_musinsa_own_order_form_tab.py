"""무신사 주문서 정돈 — 이 계정의 하네스 주문서 탭만 쓴다(사람 탭·다른 계정 탭 제외)."""

import json

from samba_agent.agents.buyer import BuyerAgent


def _buyer_with_tabs(tabs: list[dict[str, object]]) -> BuyerAgent:
    b = object.__new__(BuyerAgent)
    b.tool = lambda name, **kw: json.dumps(tabs)  # type: ignore[method-assign]
    return b


FORM = 'https://www.musinsa.com/order/order-form'


def test_사람_탭만_있으면_없음() -> None:
    b = _buyer_with_tabs(
        [
            {'id': 'u1', 'url': FORM, 'profile': 'hwangnol06', 'lane': 'user', 'active': False},
            {'id': 'u2', 'url': FORM, 'profile': 'roasterydg', 'lane': 'user', 'active': True},
        ]
    )
    assert b._own_order_form_tab('hwangnol06') is None
    assert b._own_order_form_tab('edelvise06') is None


def test_하네스_탭이_있으면_그_탭() -> None:
    b = _buyer_with_tabs(
        [
            {'id': 'u1', 'url': FORM, 'profile': 'hwangnol06', 'lane': 'user', 'active': True},
            {'id': 'h1', 'url': FORM, 'profile': 'hwangnol06', 'active': False},
            {'id': 'x1', 'url': FORM, 'profile': 'cannonfort', 'active': True},
        ]
    )
    assert b._own_order_form_tab('hwangnol06') == 'h1'


def test_상품_페이지는_주문서가_아니다() -> None:
    b = _buyer_with_tabs(
        [{'id': 'p1', 'url': 'https://www.musinsa.com/products/6788300', 'profile': 'hwangnol06'}]
    )
    assert b._own_order_form_tab('hwangnol06') is None


def test_탭_목록을_못_읽으면_판단_보류() -> None:
    b = object.__new__(BuyerAgent)

    def boom(name: str, **kw: object) -> str:
        raise RuntimeError('bridge down')

    b.tool = boom  # type: ignore[method-assign]
    assert b._own_order_form_tab('hwangnol06') is False


def test_상품_탭을_먼저_열어_작업_탭으로_못_박는다() -> None:
    b = object.__new__(BuyerAgent)
    calls: list[tuple[str, dict[str, object]]] = []
    b.tool = lambda name, **kw: calls.append((name, kw)) or 'ok'  # type: ignore[method-assign]
    b._pin_musinsa_product_tab('hwangnol06', 'https://www.musinsa.com/products/6788300?x=1')
    assert calls == [
        ('new_tab', {'url': 'https://www.musinsa.com/products/6788300', 'profile': 'hwangnol06'})
    ]
    calls.clear()
    b._pin_musinsa_product_tab('hwangnol06', '6788300')
    assert calls[0][1]['url'] == 'https://www.musinsa.com/products/6788300'
    calls.clear()
    b._pin_musinsa_product_tab('hwangnol06', 'not-a-product')
    assert calls == []
