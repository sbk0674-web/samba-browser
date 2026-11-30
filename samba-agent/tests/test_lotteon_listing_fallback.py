# 롯데온 — 삼바에 저장된 묶음 주소(PD…)가 죽었으면 상품명에 적힌 상품번호(LE…) 주소로 한 번 다시 연다
# 실기 2026-11-26·11-30 나이키 FJ6040: PD69539211 은 '상품정보가 없습니다', LE1222588138 은 롯데백화점이 팔고 있었다
import pytest

from samba_agent.agents.base import AgentFailure
from samba_agent.agents.buyer import BuyerAgent, lotteon_listing_url
from samba_agent.agents.contracts import Assignment, OrderRef
from samba_agent.agents.registry import Registry
from samba_agent.bridge.client import BridgeClient
from samba_agent.settings import DEFAULT_ROOT

URL = 'http://127.0.0.1:47811'
DEAD = 'https://www.lotteon.com/p/product/PD69539211'
LIVE = 'https://www.lotteon.com/p/product/LE1222588138'
NAME = '매장정품 나이키 FJ6040 001 버로우 데일리운동화 캐주얼화 LE1222588138 [270]'

SEEN_FAIL = {'options': [], 'coupons': {}, 'methods': [], 'cost': None, 'error': 'seller-read-failed', 'note': None}
SHEET = {
    'options': ['260', '270'],
    'selected': '270',
    'coupons': {'edelvise06': 0},
    'methods': ['카카오페이'],
    'cost': 42350,
    'qty': 1,
    'seller': '롯데백화점',
    'order_tab': 't9',
    'product_name': '[나이키]버로우 FJ6040-001',
}


def test_상품명에_적힌_상품번호_주소를_만든다():
    assert lotteon_listing_url(DEAD, NAME) == LIVE
    # 이미 그 번호 주소면 다시 열 곳이 없다(몰 표시가 붙어도 같은 상품이다)
    assert lotteon_listing_url(LIVE, NAME) is None
    assert lotteon_listing_url(LIVE + '?mall_no=2', NAME) is None
    # 상품명에 번호가 없거나 잘렸으면(LE + 9자리 이하) 짐작하지 않는다
    assert lotteon_listing_url(DEAD, '나이키 버로우 FJ6040 001 [270]') is None
    assert lotteon_listing_url(DEAD, '나이키 버로우 여자로퍼 LE122077228') is None
    # 번호가 둘이면 어느 상품인지 모른다
    assert lotteon_listing_url(DEAD, '나이키 LE1222588138 LE1222588139 [270]') is None
    # 같은 번호가 두 번 적힌 것은 한 상품이다
    assert lotteon_listing_url(DEAD, '나이키 LE1222588138 버로우 LE1222588138') == LIVE
    # 롯데온 상품 주소가 아니면 건드리지 않는다
    assert lotteon_listing_url('https://www.ssg.com/item/itemView.ssg?itemId=1000618616029', NAME) is None
    assert lotteon_listing_url(None, NAME) is None


def lotteon_buyer(monkeypatch, pages: dict[str, dict[str, object]], name: str = NAME):
    """롯데온 구매 에이전트 — 스냅샷 스크립트만 주소별 가짜 결과로 바꾼다. (에이전트, 주문, 연 주소 목록, 근거 목록)"""
    reg = Registry.load(DEFAULT_ROOT)
    spec = reg['buyer.lotteon']
    b = BuyerAgent(spec, BridgeClient(URL, 'a' * 64, allowed=spec.tools, busy_wait_s=0.0), lambda *_: None)
    opened: list[str] = []
    notes: list[str] = []
    closed: list[str] = []

    def script_json(script, args, **_kwargs):
        sku = str(args['sku'])
        opened.append(sku)
        return {**pages[sku.split('?')[0]], 'product_url': sku}

    monkeypatch.setattr(b, 'script_json', script_json)
    monkeypatch.setattr(b, 'step', lambda *_: None)
    monkeypatch.setattr(b, 'note', lambda _title, text='': notes.append(str(text)))
    monkeypatch.setattr(b, '_close_order_tabs', lambda _account: None)
    monkeypatch.setattr(b, '_close_product_tabs', lambda _account, url: closed.append(url))
    monkeypatch.setattr(b, '_apply_normal_price', lambda *_: None)
    monkeypatch.setattr(b, 'order_type_of', lambda *_: 'kkadaegi')
    order = OrderRef(
        order_no='3485364073 2915079836',
        source='LOTTEON',
        seller='GS이숍(캐논)',
        sku=name,
        qty=1,
        option='270',
        product_url=DEAD,
        account='edelvise06',
        sale_price=58300,
        revenue=50721,
    )
    a = Assignment(order=order, allowed_tools=spec.tools, rules=reg.rules_text(spec), dry_run=True)
    b.opened, b.notes, b.closed = opened, notes, closed  # type: ignore[attr-defined]
    return b, a


def test_죽은_묶음_주소면_상품명_상품번호_주소로_다시_열어_주문서를_만든다(monkeypatch):
    b, a = lotteon_buyer(monkeypatch, {DEAD: SEEN_FAIL, LIVE: SHEET})

    snap = b._snapshot_once(a, 'edelvise06', {'route': 'shopback', 'entry_url': 'https://www.shopback.co.kr/x'})

    assert b.opened == [DEAD, LIVE]
    assert snap['cost'] == 42350 and snap['seller'] == '롯데백화점' and snap['product_url'] == LIVE
    # 뒤 단계(정가 읽기·옵션 다시 고르기·몰 주소 재시도)도 살아 있는 주소를 쓴다
    assert a.order.product_url == LIVE
    # 죽은 주소의 상품 탭은 닫고, 왜 주소를 바꿨는지 근거를 남긴다
    assert b.closed == [DEAD]
    assert any('PD69539211' in n and 'LE1222588138' in n for n in b.notes)


def test_상품번호_주소에서도_판매자를_못_읽으면_사지_않는다(monkeypatch):
    b, a = lotteon_buyer(monkeypatch, {DEAD: SEEN_FAIL, LIVE: SEEN_FAIL})

    with pytest.raises(AgentFailure) as e:
        b._snapshot_once(a, 'edelvise06')

    # 한 번만 다시 연다 — 같은 주소를 되풀이해 열지 않는다
    assert b.opened == [DEAD, LIVE]
    assert '판매자를 읽지 못했다' in e.value.reason
    assert 'LE1222588138' in e.value.reason


def test_다시_연_상품의_판매자가_롯데백화점이_아니면_사지_않는다(monkeypatch):
    other = {**SEEN_FAIL, 'error': 'seller-not-allowed', 'seller': '다른판매자', 'note': '다른판매자'}
    b, a = lotteon_buyer(monkeypatch, {DEAD: SEEN_FAIL, LIVE: other})

    with pytest.raises(AgentFailure) as e:
        b._snapshot_once(a, 'edelvise06')

    assert b.opened == [DEAD, LIVE]
    assert '롯데백화점' in e.value.reason and '사지 않는다' in e.value.reason


def test_상품명에_상품번호가_없으면_다른_주소를_짐작하지_않는다(monkeypatch):
    b, a = lotteon_buyer(monkeypatch, {DEAD: SEEN_FAIL}, name='나이키 버로우 FJ6040 001 [270]')

    with pytest.raises(AgentFailure) as e:
        b._snapshot_once(a, 'edelvise06')

    assert b.opened == [DEAD]
    assert a.order.product_url == DEAD
    assert '판매자를 읽지 못했다' in e.value.reason
