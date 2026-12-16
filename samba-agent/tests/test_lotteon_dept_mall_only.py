# 롯데온 — '롯데백화점몰 전용 상품'은 롯데ON 몰 주소에서 구매 버튼을 눌러도 알림만 뜨고 주문서가 안 열린다
# 실기 2026-12-01 20261130086059 나이키 394053-005 245: "롯데백화점몰 전용 상품입니다. 롯데백화점몰 이동 후 구매 가능합니다."
# 알림 뒤 스냅샷이 no-sheet 로 끝났는데 그대로 배송지 단계로 넘어가 'order-tab-mismatch' 로 두 번 멈췄다.
# 같은 상품을 ?mall_no=2(롯데백화점몰) 주소로 열면 주문서(89,380원)까지 간다
from samba_agent.agents.buyer import BuyerAgent, lotteon_dept_mall_url
from samba_agent.agents.contracts import Assignment, OrderRef
from samba_agent.agents.registry import Registry
from samba_agent.bridge.client import BridgeClient
from samba_agent.settings import DEFAULT_ROOT

URL = 'http://127.0.0.1:47811'
PLAIN = 'https://www.lotteon.com/p/product/LE1222441209'
MALL = PLAIN + '?mall_no=2'
NAME = '매장정품 나이키 394053 005 이니시에이터 여성 키즈운동화 아기운동화 LE1222441209 [245]'

# 구매 버튼은 눌렀는데 주문서 탭이 안 생겼다(선택지·판매자는 읽음)
NO_SHEET = {
    'options': ['240 89,380', '240', '245 89,380', '245'],
    'selected': None,
    'coupons': {},
    'methods': [],
    'cost': None,
    'seller': '롯데백화점',
    'error': 'no-sheet',
    'note': None,
}
SHEET = {
    'options': ['240 89,380', '240', '245 89,380', '245'],
    'selected': '245',
    'coupons': {'edelvise06': 0},
    'methods': ['카카오페이', '네이버페이'],
    'cost': 89380,
    'qty': 1,
    'seller': '롯데백화점',
    'order_tab': 't9',
}


def test_주문서가_안_열린_롯데온_상품은_롯데백화점몰_주소를_준다():
    assert lotteon_dept_mall_url('lotteon', NO_SHEET, PLAIN) == MALL
    # 주소에 다른 값(단품 번호·롯데ON 몰 번호)이 붙어 있어도 상품번호만 살려 롯데백화점몰 주소로 만든다
    assert (
        lotteon_dept_mall_url('lotteon', NO_SHEET, PLAIN + '?sitmNo=LE1222441209_1&mall_no=1')
        == MALL
    )
    # 인자가 주소가 아니면(상품명 검색) 스냅샷이 도착한 상품 주소로 만든다
    assert (
        lotteon_dept_mall_url('lotteon', {**NO_SHEET, 'product_url': PLAIN}, '나이키 394053')
        == MALL
    )
    # 이미 롯데백화점몰 주소면 다시 열 곳이 없다(되풀이 금지)
    assert lotteon_dept_mall_url('lotteon', NO_SHEET, MALL) is None
    assert lotteon_dept_mall_url('lotteon', NO_SHEET, PLAIN + '?sitmNo=1&mall_no=2') is None
    # 주문서가 열렸거나 다른 이유로 멈춘 결과는 건드리지 않는다
    assert lotteon_dept_mall_url('lotteon', SHEET, PLAIN) is None
    assert (
        lotteon_dept_mall_url('lotteon', {**NO_SHEET, 'error': 'seller-not-allowed'}, PLAIN) is None
    )
    assert (
        lotteon_dept_mall_url('lotteon', {**NO_SHEET, 'error': None, 'note': 'no buy btn'}, PLAIN)
        is None
    )
    # 다른 소싱처·상품번호를 못 읽는 주소는 None
    assert lotteon_dept_mall_url('ssg', NO_SHEET, PLAIN) is None
    assert (
        lotteon_dept_mall_url('lotteon', NO_SHEET, 'https://www.lotteon.com/p/display/main/lotteon')
        is None
    )
    assert lotteon_dept_mall_url('lotteon', NO_SHEET, '나이키 394053') is None


def lotteon_buyer(monkeypatch, pages: dict[str, dict[str, object]], order_type: str = 'direct'):
    """롯데온 구매 에이전트 — 스냅샷 스크립트만 주소별 가짜 결과로 바꾼다(주소는 몰 번호까지 구분한다)."""
    reg = Registry.load(DEFAULT_ROOT)
    spec = reg['buyer.lotteon']
    b = BuyerAgent(
        spec, BridgeClient(URL, 'a' * 64, allowed=spec.tools, busy_wait_s=0.0), lambda *_: None
    )
    opened: list[str] = []
    notes: list[str] = []
    closed: list[str] = []

    def script_json(script, args, **_kwargs):
        sku = str(args['sku'])
        opened.append(sku)
        return {**pages[sku], 'product_url': sku}

    monkeypatch.setattr(b, 'script_json', script_json)
    monkeypatch.setattr(b, 'step', lambda *_: None)
    monkeypatch.setattr(b, 'note', lambda _title, text='': notes.append(str(text)))
    monkeypatch.setattr(b, '_close_order_tabs', lambda _account: None)
    monkeypatch.setattr(b, '_visit_lotteon_entry', lambda *_: False)
    monkeypatch.setattr(b, '_close_product_tabs', lambda _account, url: closed.append(url))
    monkeypatch.setattr(b, '_apply_normal_price', lambda *_: None)
    monkeypatch.setattr(b, 'order_type_of', lambda *_: order_type)
    monkeypatch.setattr(b, '_shipping_fn', None)
    order = OrderRef(
        order_no='20261130086059',
        source='LOTTEON',
        seller='현대H몰(MANOL06)',
        sku=NAME,
        qty=1,
        option='245',
        product_url=PLAIN,
        account='edelvise06',
        sale_price=118800,
        revenue=93960,
    )
    a = Assignment(order=order, allowed_tools=spec.tools, rules=reg.rules_text(spec), dry_run=True)
    b.opened, b.notes, b.closed = opened, notes, closed  # type: ignore[attr-defined]
    return b, a


def test_바로구매가_주문서를_못_열면_롯데백화점몰_주소로_다시_열어_주문서를_만든다(monkeypatch):
    b, a = lotteon_buyer(monkeypatch, {PLAIN: NO_SHEET, MALL: SHEET})
    entry = {'route': 'shopback', 'entry_url': 'https://www.shopback.co.kr/x'}

    snap = b._snapshot_once(a, 'edelvise06', entry)

    assert b.opened == [PLAIN, MALL]
    assert snap['cost'] == 89380 and snap['selected'] == '245' and snap['order_tab'] == 't9'
    assert not snap.get('error')
    # 알림만 뜬 롯데ON 몰 상품 탭은 닫고, 왜 주소를 바꿨는지 근거를 남긴다
    assert b.closed == [PLAIN]
    assert any('롯데백화점몰' in n and 'mall_no=2' in n for n in b.notes)
    # 주문의 상품 주소(삼바 기록·대조용)는 바꾸지 않는다
    assert a.order.product_url == PLAIN


def test_같은_상품을_다시_열_때는_처음부터_롯데백화점몰_주소로_연다(monkeypatch):
    b, a = lotteon_buyer(monkeypatch, {PLAIN: NO_SHEET, MALL: SHEET})
    b._snapshot_once(a, 'edelvise06')
    b.opened.clear()

    snap = b._snapshot_once(a, 'edelvise06')

    # 옵션 다시 고르기·결제수단 바꿔 다시 열기 때 알림 화면을 또 거치지 않는다
    assert b.opened == [MALL]
    assert snap['cost'] == 89380


def test_롯데백화점몰_주소에서도_주문서가_안_열리면_한_번만_다시_열고_그_결과를_돌려준다(
    monkeypatch,
):
    b, a = lotteon_buyer(monkeypatch, {PLAIN: NO_SHEET, MALL: NO_SHEET})

    snap = b._snapshot_once(a, 'edelvise06')

    assert b.opened == [PLAIN, MALL]
    assert snap['error'] == 'no-sheet' and snap['cost'] is None
    # 못 연 상품은 '롯데백화점몰 전용'으로 기억하지 않는다 — 다음에도 원래 주소부터 연다
    b.opened.clear()
    b._snapshot_once(a, 'edelvise06')
    assert b.opened == [PLAIN, MALL]


def test_주문서가_열리면_주소를_바꾸지_않는다(monkeypatch):
    b, a = lotteon_buyer(monkeypatch, {PLAIN: SHEET})

    snap = b._snapshot_once(a, 'edelvise06')

    assert b.opened == [PLAIN]
    assert snap['cost'] == 89380 and b.closed == []


def test_선물_주문은_처음부터_롯데백화점몰_주소라_되풀이하지_않는다(monkeypatch):
    b, a = lotteon_buyer(monkeypatch, {MALL: NO_SHEET}, order_type='gift')

    snap = b._snapshot_once(a, 'edelvise06')

    assert b.opened == [MALL]
    assert snap['error'] == 'no-sheet'
