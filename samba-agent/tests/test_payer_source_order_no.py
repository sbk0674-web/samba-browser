"""소싱주문번호는 이번에 산 소싱처·계정의 화면에서만 읽는다(실기 2026-12-16 ABC 20261216J36756).

ABC 결제 성공 화면(주문서 주소)에 번호가 없자 전체 list_tabs 글자를 훑어, 남아 있던 29CM 완료 탭의
order_serial(다른 정상 주문의 번호)을 ABC 소싱주문번호로 가져왔다. 시험은 전부 모의 응답이다.
"""

import json
import re
from datetime import datetime, timedelta

import httpx
import pytest
import respx

from samba_agent.agents import payer as payer_mod
from samba_agent.agents.base import AgentFailure
from samba_agent.agents.contracts import Assignment, OrderRef
from samba_agent.agents.payer import _KST, PayerAgent
from samba_agent.agents.registry import Registry
from samba_agent.bridge.client import BridgeClient
from samba_agent.settings import DEFAULT_ROOT

URL = 'http://127.0.0.1:47811'
ABC_NO = '2026121691194'
CM29_TAB_URL = (
    'https://www.29cm.co.kr/order/confirmed/71523426'
    '?order_serial=ORD20261216-7779970&previous_screen=item_detail'
)
ABC_SHEET_PAGE = 'URL: https://abcmart.a-rt.com/order\nPAGE TEXT:\n결제 완료'
ABC_DONE_PAGE = (
    f'URL: https://abcmart.a-rt.com/order/complete?orderNo={ABC_NO}\nPAGE TEXT:\n결제 완료'
)
PRODUCT = '1010101010'


@pytest.fixture()
def reg():
    return Registry.load(DEFAULT_ROOT)


def page(text: str) -> httpx.Response:
    return httpx.Response(200, json={'ok': True, 'result': text, 'steps': []})


def tab(tab_id: str, url: str, profile: str, **extra: object) -> dict[str, object]:
    return {'id': tab_id, 'kind': 'tab', 'url': url, 'profile': profile, **extra}


def confirm(
    reg,
    *,
    buy_source: str,
    tabs: list[dict[str, object]],
    screen: str,
    account: str = 'buyer02',
    order_source: str | None = None,
    product_url: str | None = None,
    history: str | None = None,
):
    """_confirm_paid 를 모의 브릿지로 돌린다. (결과, switch_tab 모의, run_js 모의)"""
    spec = reg['payer']

    def never(_p, _m):
        raise AssertionError('결제 에이전트는 LLM 판단을 하지 않는다')

    payer = PayerAgent(spec, BridgeClient(URL, 'a' * 64, allowed=spec.tools, busy_wait_s=0.0), never)
    payer._dry_run = False
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    respx.post(f'{URL}/tool/wait').mock(return_value=page('ok'))
    respx.post(f'{URL}/tool/list_tabs').mock(return_value=page(json.dumps(tabs)))
    switch = respx.post(f'{URL}/tool/switch_tab').mock(return_value=page('ok'))
    respx.post(f'{URL}/tool/get_page').mock(return_value=page(screen))
    at = (datetime.now(_KST) - timedelta(minutes=1)).strftime('%Y-%m-%d %H:%M:%S')
    listed = [{'no': history, 'at': at, 'amount': '41,800'}] if history else []
    detail = {
        'found': True,
        'lines': 1,
        'option': '200',
        'qty': 1,
        'product_nos': [PRODUCT],
        'name': '상품',
    }

    def read(req):
        code = json.loads(req.content)['args']['code']
        asked = re.search(r'orderNo=\d+', code)
        return page(json.dumps(detail if asked else {'rows': listed}))

    run_js = respx.post(f'{URL}/tool/run_js').mock(side_effect=read)
    # 결제 2분 전에 찍은 스냅샷 — 아래 tabs 는 전부 그 뒤에 생긴 것으로 본다
    payer._tab_baseline = {}
    payer_mod._PAY_STARTED['A1'] = datetime.now(_KST) - timedelta(minutes=2)
    a = Assignment(
        order=OrderRef(
            order_no='A1',
            source=order_source or buy_source,
            seller='스마트스토어',
            sku='S1',
            qty=1,
            product_url=product_url,
        ),
        options={'card': '네이버페이'},
        allowed_tools=spec.tools,
        rules=reg.rules_text(spec),
        dry_run=False,
        dry_run_digits=0,
        handoff={
            'cost': 41800,
            'paid': 41800,
            'selected': '200',
            'product_no': PRODUCT,
            'buy_source': buy_source,
            'account': account,
        },
    )
    assert a.order.wave_key == 'A1'
    return payer._confirm_paid(a, '네이버페이'), switch, run_js


# ---- 재현: 타 사이트 완료 탭 ----


@pytest.mark.parametrize('cm29_profile', ['buyer01', 'buyer02'])
@pytest.mark.parametrize('product_url', [None, 'https://abcmart.a-rt.com/product/new?prdtNo=1'])
@respx.mock
def test_ABC_결제는_29CM_완료_탭의_번호를_가져오지_않고_주문내역으로_채운다(
    reg, cm29_profile, product_url
):
    tabs = [
        tab('t1', 'https://abcmart.a-rt.com/order', 'buyer02', active=True),
        tab('t9', CM29_TAB_URL, cm29_profile),
    ]
    out, switch, _ = confirm(
        reg,
        buy_source='ABCmart',
        tabs=tabs,
        screen=ABC_SHEET_PAGE,
        product_url=product_url,
        history=ABC_NO,
    )
    assert out.payload['source_order_no'] == ABC_NO
    assert not switch.called


@respx.mock
def test_ABC_번호를_어디서도_못_찾으면_확인_필요로_멈춘다(reg):
    tabs = [tab('t9', CM29_TAB_URL, 'buyer01')]
    with pytest.raises(AgentFailure, match='재결제 금지'):
        confirm(reg, buy_source='ABCmart', tabs=tabs, screen=ABC_SHEET_PAGE)


@respx.mock
def test_성공_화면이_다른_사이트면_그_화면의_번호를_쓰지_않는다(reg):
    screen = f'URL: {CM29_TAB_URL}\nPAGE TEXT:\n결제 완료 주문번호 ORD20261216-7779970'
    out, _, _ = confirm(reg, buy_source='ABCmart', tabs=[], screen=screen, history=ABC_NO)
    assert out.payload['source_order_no'] == ABC_NO


# ---- ABC·그랜드스테이지 완료/상세 주소 ----


@pytest.mark.parametrize(
    'buy_source,url',
    [
        ('ABCmart', f'https://abcmart.a-rt.com/order/complete?orderNo={ABC_NO}'),
        ('ABCmart', f'https://abcmart.a-rt.com/mypage/order/read-order-detail?orderNo={ABC_NO}'),
        (
            'GrandStage',
            f'https://grandstage.a-rt.com/mypage/order/read-order-detail?orderNo={ABC_NO}',
        ),
    ],
)
@respx.mock
def test_ABC_완료_상세_화면_주소의_orderNo_를_읽는다(reg, buy_source, url):
    screen = f'URL: {url}\nPAGE TEXT:\n결제 완료 주문번호 2026010100000'
    tabs = [tab('t9', url, 'buyer02')]
    out, _, run_js = confirm(reg, buy_source=buy_source, tabs=tabs, screen=screen)
    assert out.payload['source_order_no'] == ABC_NO
    assert not run_js.called


@respx.mock
def test_ABC_완료_탭_주소의_orderNo_를_읽는다(reg):
    tabs = [tab('t9', f'https://abcmart.a-rt.com/order/complete?orderNo={ABC_NO}', 'buyer02')]
    out, _, run_js = confirm(reg, buy_source='ABCmart', tabs=tabs, screen=ABC_DONE_PAGE)
    assert out.payload['source_order_no'] == ABC_NO
    assert not run_js.called


# ---- 차단: 타 호스트·타 계정·다른 레인·오래된 상세 탭 ----


@pytest.mark.parametrize(
    'url,profile,extra',
    [
        ('https://abcmart.a-rt.com.evil.com/order/complete?orderNo=2026010100000', 'buyer02', {}),
        ('https://evil-a-rt.com/order/complete?orderNo=2026010100000', 'buyer02', {}),
        (
            'https://evil.com/?u=https://abcmart.a-rt.com/order/complete?orderNo=2026010100000',
            'buyer02',
            {},
        ),
        ('https://abcmart.a-rt.com/order/complete?orderNo=2026010100000', 'buyer01', {}),
        (
            'https://abcmart.a-rt.com/order/complete?orderNo=2026010100000',
            'buyer02',
            {'lane': 'user'},
        ),
        (
            'https://abcmart.a-rt.com/mypage/order/read-order-detail?orderNo=2026010100000',
            'buyer02',
            {},
        ),
    ],
)
@respx.mock
def test_확인되지_않은_탭의_번호는_쓰지_않는다(reg, url, profile, extra):
    with pytest.raises(AgentFailure, match='재결제 금지'):
        confirm(
            reg,
            buy_source='ABCmart',
            tabs=[tab('t9', url, profile, **extra)],
            screen=ABC_SHEET_PAGE,
        )


@respx.mock
def test_같은_계정_완료_탭의_번호가_여럿이면_고르지_않고_주문내역을_본다(reg):
    base = 'https://abcmart.a-rt.com/order/complete?orderNo='
    tabs = [tab('t8', f'{base}2026010100000', 'buyer02'), tab('t9', f'{base}{ABC_NO}', 'buyer02')]
    out, _, run_js = confirm(
        reg, buy_source='ABCmart', tabs=tabs, screen=ABC_SHEET_PAGE, history=ABC_NO
    )
    assert out.payload['source_order_no'] == ABC_NO
    assert run_js.called


@respx.mock
def test_타_계정_완료_탭으로_옮기거나_그_화면을_성공으로_보지_않는다(reg):
    url = 'https://www.musinsa.com/order/result/202612160000000001'
    with pytest.raises(AgentFailure, match='재결제 금지'):
        confirm(
            reg,
            buy_source='MUSINSA',
            tabs=[tab('t9', url, 'buyer01')],
            screen=f'URL: {url}\nPAGE TEXT:\n결제 완료',
        )
    assert not any(c.request.url.path.endswith('/switch_tab') for c in respx.calls)


# ---- 기존 정상 경로 ----


@pytest.mark.parametrize(
    'buy_source,url,expected',
    [
        (
            'MUSINSA',
            'https://www.musinsa.com/order/result/202609241804480002',
            '202609241804480002',
        ),
        ('29CM', CM29_TAB_URL, 'ORD20261216-7779970'),
        (
            'LOTTEON',
            'https://www.lotteon.com/p/order/complete/2026093016657652',
            '2026093016657652',
        ),
        (
            'LOTTEON',
            'https://www.lotteon.com/p/order/claim/orderDetail?odNo=2026111310653999',
            '2026111310653999',
        ),
    ],
)
@respx.mock
def test_산_소싱처_같은_계정의_완료_탭_번호는_그대로_읽는다(reg, buy_source, url, expected):
    out, _, _ = confirm(
        reg, buy_source=buy_source, tabs=[tab('t9', url, 'buyer02')], screen='결제 완료'
    )
    assert out.payload['source_order_no'] == expected


@respx.mock
def test_교차_구매는_산_사이트의_완료_탭으로_옮겨_읽는다(reg):
    out, switch, _ = confirm(
        reg,
        buy_source='29CM',
        order_source='MUSINSA',
        product_url='https://www.musinsa.com/products/1',
        tabs=[tab('t9', CM29_TAB_URL, 'buyer02')],
        screen='결제 완료',
    )
    assert json.loads(switch.calls.last.request.content)['args']['id'] == 't9'
    assert out.payload['source_order_no'] == 'ORD20261216-7779970'


@respx.mock
def test_성공_문구가_없고_주문내역도_없으면_예전처럼_사람에게_넘긴다(reg):
    with pytest.raises(AgentFailure):
        confirm(
            reg,
            buy_source='ABCmart',
            tabs=[tab('t9', CM29_TAB_URL, 'buyer01')],
            screen='URL: https://abcmart.a-rt.com/order\nPAGE TEXT:\n처리 중',
        )
