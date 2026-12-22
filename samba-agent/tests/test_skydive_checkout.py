"""주문서까지 Skydive 가 만들고 하네스는 읽기만 하는 구조의 계약."""

import json
import time
from types import SimpleNamespace as NS

import pytest

from samba_agent.agents import skydive_checkout as checkout
from samba_agent.agents import skydive_enuri as main
from samba_agent.agents.contracts import OrderRef
from samba_agent.agents.skydive_exchange import _valid_request
from samba_agent.agents.skydive_sellers import seller_of
from samba_agent.bridge.client import BridgeClient

RID = 'a' * 32
PRODUCT = 'https://www.musinsa.com/products/1234567'
SHEET = 'https://www.musinsa.com/order/order-form'
HOME = {'name': '홍길동', 'address': '서울 마포구 독막로 12', 'address_detail': '101호', 'postal_code': '04000'}


def _request(**kw):
    return checkout.CheckoutRequest(RID, int(time.time()) + 300, 'MUSINSA', 'Musinsa', '상품', '블랙 M',
                                    checkout.PAYS['MUSINSA'], HOME, **kw)


def test_customer_data_only_on_the_local_page():
    req = _request()
    _valid_request(req)
    text = req.instruction()
    assert 'Never press the final pay button' in text and 'never enter passwords' in text
    for private in HOME.values():
        assert private not in text and private not in repr(req)
        assert private in req.page().decode('utf-8')


@pytest.mark.parametrize('answer', [
    'S READY TOTAL=100 PAY=KAKAO REWARD=0 OPTION=M',
    'S READY TOTAL=0 PAY=MONEY REWARD=0 OPTION=M',
    'S READY TOTAL=100 PAY=MONEY REWARD=100 OPTION=M',
    'S READY TOTAL=100 PAY=MONEY REWARD=0 TO=OFFICE OPTION=M',
    'S STOP WHATEVER', 'E HOLD', 'S PAID 100',
])
def test_unknown_answers_are_rejected(answer):
    with pytest.raises(ValueError):
        _request().parse(f'{RID} {answer}')


def test_window_survives_copies_and_reaches_the_header():
    client = BridgeClient('http://127.0.0.1:1', 't', allowed=('get_page',)).with_lane('a').with_window(7)
    for copy in (client, client.scoped(('get_page',)), client.with_lane('b')):
        assert copy._headers()['X-Samba-Window'] == '7'
    assert 'X-Samba-Window' not in BridgeClient('http://127.0.0.1:1', 't', allowed=())._headers()


def _run(monkeypatch, answer, page, sheets=1, kind='direct'):
    """이전 옵션·배송지 스크립트를 부르면 바로 실패한다."""
    order = OrderRef(wave_id='w', order_no='o', qty=1, source='MUSINSA', sku='상품', order_type='direct', seller='test',
                     option='블랙 M', sale_price=200000, revenue=170000, product_url=PRODUCT)
    rows = [{'id': 'tab-other', 'kind': 'tab', 'profile': 'second', 'url': PRODUCT, 'active': True}]
    tools = []

    def call(tool, **kw):
        if tool == 'new_tab':
            for r in rows:
                r['active'] = False
            rows.append({'id': 'tab-first1', 'kind': 'tab', 'active': True, **kw})
            return 'ok: tab tab-first1'
        if tool == 'close_tab':
            rows[:] = [r for r in rows if r['id'] != kw['id']]
        return 'ok'

    def tool(name, **kw):
        tools.append(name)
        assert name in ('get_page', 'list_accounts')
        if name == 'list_accounts':
            return {'result': json.dumps([{'label': 'first', 'payments': ['site', 'payco']}])}
        return {'result': page if rows[0]['url'] == SHEET else 'TITLE: 상품 이름 / AB1 | 무신사\nPAGE TEXT:' + '가' * 500}

    view = NS(tabs=lambda: list(rows), call=call, tool=tool, foreground=None)
    agent = NS(spec=NS(name='buyer.musinsa', tools=()), office_shipping_blocked=False, _already_bought=lambda a: None,
               order_type_of=lambda o, s: kind, _shipping_fn=lambda k, t: HOME, _allowed_providers=lambda a: None,
               _margin=lambda o, c, m: round((o.revenue - c) / o.sale_price * 100, 1))
    asked = []

    def exchange_for(open_tab):
        class Ask:
            reports: list = []

            def __call__(self, request):
                asked.append(request)
                receipt, evidence = request.parse(f'{request.request_id} {answer}')
                self.reports = [evidence]
                rows[0]['url'] = SHEET
                rows.extend(dict(rows[0], id=f'tab-more{i}') for i in range(sheets - 1))
                return json.dumps({'kind': 'order_review_v1', 'id': request.request_id, 'submitted': True,
                                   'working_observed': True, 'task_finished': True, 'verified': True,
                                   'process_exited': True, 'receipts': [receipt]})
        return Ask()

    monkeypatch.setattr(checkout.time, 'sleep', lambda _: None)
    made = checkout.prepare(agent, NS(order=order), seller_of('MUSINSA'), 'first', view, order, exchange_for)
    return made, rows, asked, tools


GOOD = 'URL: x\nPAGE TEXT:홍길동 서울 마포구 독막로 12 101호 블랙 M 1개 총 결제 금액 150,000원'


def test_skydive_makes_the_sheet_and_harness_only_reads(monkeypatch):
    made, rows, asked, tools = _run(monkeypatch, 'S READY TOTAL=150,000 PAY=MONEY REWARD=0 OPTION=블랙 M', GOOD)
    assert not made.stopped
    f = made.fields
    assert (f['paid'], f['card'], f['selected'], f['order_tab']) == (150000, '무신사머니', '블랙 M', 'tab-first1')
    assert f['ship_key'] == '독막로12' and f['account'] == 'first' and f['cost'] == 150000
    assert len(rows) == 1 and len(asked) == 1 and 'run_script' not in tools
    assert HOME['name'] not in json.dumps(f, ensure_ascii=False)


@pytest.mark.parametrize('answer,page,sheets,why', [
    ('S READY TOTAL=149000 PAY=MONEY REWARD=0 OPTION=M', GOOD, 1, '찾지 못함'),
    ('S READY TOTAL=150000 PAY=MONEY REWARD=0 OPTION=M', GOOD.replace('독막로 12', '다른로 9'), 1, '도로명'),
    ('S READY TOTAL=150000 PAY=MONEY REWARD=0 OPTION=M', GOOD.replace('101호', '102호'), 1, '동·호'),
    ('S READY TOTAL=150000 PAY=MONEY REWARD=0 OPTION=M', GOOD, 2, '주문서 화면이 2개'),
    ('S STOP DELIVERY', GOOD, 1, '배송지를 넣지 못함'),
])
def test_wrong_sheet_is_never_handed_to_payment(monkeypatch, answer, page, sheets, why):
    made, *_ = _run(monkeypatch, answer, page, sheets)
    assert made.fields is None and why in made.stopped


@pytest.mark.parametrize('keep', [True, False])
def test_window_is_kept_only_for_payment_and_errors_still_surface(monkeypatch, keep):
    """keep 이어도 안에서 난 오류를 삼키지 않는다."""
    posts, windows = [], []

    def request(method, url, headers, json=None, timeout=0):
        path = url.split('47811')[1]
        posts.append(path)
        body = {'ok': True, 'window': 5}
        if path == '/windows' and method == 'POST':
            windows.append({'id': 5, 'name': json['name'], 'primary': False, 'title': 't'})
            body['window'] = windows[0]
        elif path == '/windows':
            body['windows'] = list(windows)
        elif path == '/windows/close':
            windows.clear()
        else:
            body['result'] = '[]'
        return NS(status_code=200, raise_for_status=lambda: None, json=lambda: body)

    client = NS(_url='http://127.0.0.1:47811', supports_lanes=lambda: True, _headers=dict, _client=NS(request=request))
    monkeypatch.setattr(main.skydive_desktop, 'bridge_owner', lambda port: 1)
    monkeypatch.setattr(main.skydive_desktop, 'visible_windows', lambda: {})
    view = NS(keep=False)
    with pytest.raises(RuntimeError), main._comparison_window(client, RID, view=view):
        view.keep = keep
        raise RuntimeError('안에서 난 오류')
    assert ('/windows/close' in posts) is not keep


@pytest.mark.parametrize('landed,ok', [('https://www.lotteon.com/p/display/main', True),
                                       ('https://www.shopback.co.kr/login', False), ('https://notlotteon.com/', False)])
def test_shopback_entry_needs_a_new_tab_that_reached_the_shop(monkeypatch, landed, ok):
    rows = [{'id': 'tab-compare', 'profile': 'first', 'url': 'https://www.lotteon.com/p/product/LE1'}]

    def call(tool, **kw):
        if tool == 'new_tab':
            rows.append({'id': 'tab-entry1', 'profile': kw['profile'], 'url': landed})
        return 'ok: tab tab-entry1'

    monkeypatch.setattr(checkout.time, 'sleep', lambda _: None)
    view = NS(tabs=lambda: rows, call=call)
    assert checkout._pass_entry(view, 'https://www.shopback.co.kr/redirect/alink/8075', 'first', 'lotteon.com') is ok


def test_same_home_with_a_different_name_format_is_the_same_place():
    home = dict(HOME, name='HONG GD')
    page = 'PAGE TEXT:hong gd 서울 마포구 독막로 12 101호'
    assert checkout.shipping_wrong(page, home, '독막로12', False) == ''
    assert checkout.shipping_wrong(page.replace('hong gd', '다른이'), home, '독막로12', False) == ''
    assert checkout.shipping_wrong('PAGE TEXT:다른이 독막로 12', dict(home, address_detail='단독'), '독막로12', False)
