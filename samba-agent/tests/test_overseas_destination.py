"""받는 곳이 해외 주소(eBay 손님)인 주문은 '항상 직배' 소싱처(무신사·롯데온)여도 사무실로 받는다.

실기 2026-11-30 23-15473-14721(eBay → 무신사): 미국 주소를 무신사 우편번호 찾기에 넣다 '저장 안 됨: 폼 유지'로 멈췄다.
2026-11-29 '항상 직배' 규칙 전의 eBay 주문 3건은 정가 비교로 까대기가 돼 사무실로 받았다.
"""

from samba_agent.agents.buyer import BuyerAgent, overseas_destination
from samba_agent.agents.contracts import OrderRef
from samba_agent.wave.client import WaveError
from samba_agent.agents.contracts import FailReason

US = {'name': 'Jane Doe', 'address': '123 45th St, Apt 6B, Union City, NJ, US', 'postal_code': '07087'}
KR = {'name': '홍길동', 'address': '서울특별시 강남구 테헤란로 123', 'postal_code': '06234'}


def _agent(name: str, shipping: dict[str, object] | None) -> BuyerAgent:
    agent = object.__new__(BuyerAgent)
    agent.spec = type('S', (), {'name': name})()
    agent.evidence = []
    agent._shipping_fn = lambda key, kind: shipping
    return agent


def test_한글_없는_주소만_해외로_본다() -> None:
    assert overseas_destination(US)
    assert not overseas_destination(KR)
    # 영문 건물명이 섞인 국내 주소·라자다 배대지(국내 창고)는 해외가 아니다
    assert not overseas_destination({'address': '인천광역시 서구 원석로 196 LAZADA KR'})
    # 주소가 비었으면 판단하지 않는다(당근 주문 등 — 예전 판정 그대로)
    assert not overseas_destination({'address': ''})
    assert not overseas_destination({'name': 'POIZON KR'})
    assert not overseas_destination(None)


def test_무신사_주문도_해외_주소면_늘_직배가_아니라_까대기다() -> None:
    order = OrderRef(
        order_no='23-1', source='MUSINSA', seller='eBay(kr_style_hub)', sku='Nike Jacket', qty=1,
        sale_price=121660,
    )
    agent = _agent('buyer.musinsa', US)
    assert agent.order_type_of(order, {}) == 'kkadaegi'
    # 근거를 한 번만 남긴다
    assert agent.order_type_of(order, {'normal_price': 90000}) == 'kkadaegi'
    assert [e.label for e in agent.evidence] == ['배송 종류']
    assert '해외 주소' in agent.evidence[0].detail
    # 롯데온 소싱도 같다
    assert _agent('buyer.lotteon', US).order_type_of(order.model_copy(update={'source': 'LOTTEON'}), {}) == 'kkadaegi'


def test_국내_주소_무신사_주문은_그대로_늘_직배다() -> None:
    order = OrderRef(order_no='A1', source='MUSINSA', seller='KT알파쇼핑(441399)', sku='SKU', qty=1)
    agent = _agent('buyer.musinsa', KR)
    assert agent.order_type_of(order, {}) == 'direct'
    assert agent.evidence == []


def test_배송지를_한_번만_읽고_못_읽으면_예전_판정대로_간다() -> None:
    order = OrderRef(order_no='23-2', source='MUSINSA', seller='eBay(kr_style_hub)', sku='SKU', qty=1)
    calls: list[str] = []

    def once(key: str, kind: str) -> dict[str, object]:
        calls.append(key)
        return US

    agent = _agent('buyer.musinsa', None)
    agent._shipping_fn = once
    assert agent._is_overseas(order) and agent._is_overseas(order)
    assert calls == ['23-2']

    def broken(key: str, kind: str) -> dict[str, object]:
        raise WaveError(FailReason.UNKNOWN, '502')

    agent2 = _agent('buyer.musinsa', None)
    agent2._shipping_fn = broken
    assert agent2._is_overseas(order) is False
    assert agent2.order_type_of(order, {}) == 'direct'


def test_규칙이_이미_까대기면_배송지를_읽지_않는다() -> None:
    # ABC마트는 소싱처 규칙으로 늘 까대기 — 까대기는 배송지 공급자를 부르지 않는다(플레이북 §4)
    order = OrderRef(order_no='B1', source='ABCmart', seller='eBay(kr_style_hub)', sku='SKU', qty=1)
    agent = _agent('buyer.abc', None)

    def never(key: str, kind: str) -> dict[str, object]:
        raise AssertionError('까대기 주문에서 배송지를 읽었다')

    agent._shipping_fn = never
    assert agent.order_type_of(order, {}) == 'kkadaegi'
    assert not any('해외 주소' in e.detail for e in agent.evidence)


def test_라자다_판정이_읽은_배송지를_다시_읽지_않는다() -> None:
    # SSG 는 선물 규칙에서 _is_forwarder 가 배송지를 읽는다 — 해외 판정은 그 결과를 쓴다(삼바웨이브 1회)
    order = OrderRef(order_no='S1', source='SSG', seller='eBay(kr_style_hub)', sku='SKU', qty=1)
    calls: list[str] = []

    def once(key: str, kind: str) -> dict[str, object]:
        calls.append(key)
        return US

    agent = _agent('buyer.ssg', None)
    agent._shipping_fn = once
    assert agent.order_type_of(order, {}) == 'kkadaegi'
    assert calls == ['S1']


def test_포이즌_판매건은_해외_판정을_하지_않는다() -> None:
    order = OrderRef(order_no='P1', source='MUSINSA', seller='poison(a@b.c)', sku='SKU', qty=1)
    agent = _agent('buyer.musinsa', US)
    assert agent._is_overseas(order) is False
    assert agent.order_type_of(order, {}) == 'direct'
