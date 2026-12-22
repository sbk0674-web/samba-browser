"""주문번호만 Skydive 에게 넘기는 구조의 계약."""

import time
from types import SimpleNamespace as NS

import pytest

from samba_agent.agents import skydive_checkout as checkout
from samba_agent.agents import skydive_enuri as main
from samba_agent.agents import skydive_order as so
from samba_agent.agents.contracts import Assignment, OrderRef
from samba_agent.agents.skydive_exchange import _valid_request
from samba_agent.agents.skydive_sellers import seller_of

RID = 'b' * 32
READY = f'{RID} S READY TOTAL=150,000 PAY=MONEY REWARD=0 TO=CUSTOMER ITEM=1234567 OPTION=블랙 M'
SHEET = 'https://www.musinsa.com/order/order-form'
HOME = {'name': '홍길동', 'address': '서울 마포구 독막로 12', 'address_detail': '101호'}
PAGE = 'URL: x\nPAGE TEXT:홍길동 서울 마포구 독막로 12 101호 블랙 M 결제 금액 150,000원'


def _request(no='21315242348473299'):
    return so.OrderRequest(RID, int(time.time()) + 590, no, 4, {'Musinsa': '규칙'})


@pytest.mark.parametrize('no', ['21315242348473299', '3488917489 2918537958', '2026_12/22-A한글1'])
def test_only_the_order_number_is_sent(no):
    req = _request(no)
    _valid_request(req)
    assert 'Never press the final pay button' in req.instruction()
    assert '결제하기 버튼은 절대 누르지 않는다' in req.page().decode('utf-8')


@pytest.mark.parametrize('bad', ['S READY 100', 'S STOP WHAT', 'S READY TOTAL=1 PAY=MONEY REWARD=1 TO=OFFICE ITEM=123 OPTION=M',
                                 'S READY TOTAL=100 PAY=MONEY REWARD=0 TO=HOME ITEM=123 OPTION=M'])
def test_unknown_answers_are_rejected(bad):
    with pytest.raises(ValueError):
        _request().parse(f'{RID} {bad}')


def _read(tabs, page=PAGE, evidence=None, kind='direct', limit=0):
    order = OrderRef(wave_id='w', order_no='o', qty=1, source='MUSINSA', sku='상품', order_type='direct', seller='t',
                     option='블랙 M', sale_price=200000, revenue=170000, product_url='https://www.musinsa.com/products/1234567')
    agent = NS(spec=NS(name='buyer.musinsa'), office_shipping_blocked=False, _shipping_fn=lambda k, t: HOME,
               _margin=lambda o, c, m: round((o.revenue - c) / o.sale_price * 100, 1))
    view = NS(tabs=lambda: tabs, call=lambda *a, **k: 'ok', tool=lambda *a, **k: {'result': page})
    return so._read_sheet(agent, Assignment(order=order, allowed_tools=(), rules=''), view,
                          evidence or _request().parse(READY)[1], seller_of('MUSINSA'), ('first', 'second'),
                          checkout.PAYS['MUSINSA'], kind, limit, '상품 이름', None, '', {}, ('', 0))


def _tab(**kw):
    return {'id': 'tab-one12', 'kind': 'tab', 'profile': 'second', 'url': SHEET, **kw}


def test_the_sheet_skydive_left_decides_the_account():
    fields, _, bought = _read([_tab(), _tab(id='tab-wave1', url='https://samba-wave.co.kr/samba/orders')])
    assert (fields['account'], fields['paid'], fields['card'], fields['order_tab']) == ('second', 150000, '무신사머니', 'tab-one12')
    assert bought.source == 'MUSINSA'


@pytest.mark.parametrize('tabs,kw,why', [
    ([_tab(), _tab(id='tab-two12')], {}, '2개'),
    ([], {}, '0개'),
    ([_tab(profile='default')], {}, '계정'),
    ([_tab()], {'kind': 'kkadaegi'}, '규칙과 다름'),
    ([_tab()], {'page': PAGE.replace('101호', '102호')}, '동·호'),
    ([_tab()], {'page': PAGE.replace('150,000', '151,000')}, '찾지 못함'),
])
def test_anything_unsure_is_not_paid(tabs, kw, why):
    fields, *_ = _read(tabs, **kw)
    assert isinstance(fields, str) and why in fields


def test_review_never_uses_the_old_comparison_for_a_single_order(monkeypatch):
    monkeypatch.setattr(main, '_review_once', lambda *a, **k: pytest.fail('예전 비교 경로'))
    monkeypatch.setattr(so, 'order_review', lambda buyer, a: 'new')
    assert main.review(NS(), NS(order=NS(source='LOTTEON', wave_key='w', order_no='o')), '') == 'new'


def test_logged_out_samba_wave_shows_the_order_as_it_is():
    req = so.OrderRequest(RID, int(time.time()) + 590, '123456', 2, {'Musinsa': '규칙'}, {'상품': '푸마 <b>', '받는 분': '홍길동'})
    _valid_request(req)
    page = req.page().decode('utf-8')
    assert '홍길동' in page and '푸마 &lt;b&gt;' in page and '홍길동' not in repr(req)
    assert 'Samba Wave' not in req.instruction() and 'Samba Wave tab' in _request().instruction()


def test_lotteon_orders_never_stop_because_lotteon_is_cheaper():
    page = so.OrderRequest(RID, int(time.time()) + 590, '123456', 2, {'LOTTE ON': '규칙', 'SSG': '규칙'}).page().decode('utf-8')
    assert '롯데온이 가장 싸면' not in page and '신세계백화점' in page
    assert '롯데온이 가장 싸면 STOP CHEAPER' in _request().page().decode('utf-8')
