"""성공 판정·소싱주문번호는 '이번 결제'의 근거만 쓴다(2026-12-16 ABC 번호 오염의 후속).

지난 완료 탭, 상품·옵션·금액이 다른 주문내역, 주문서의 '결제 완료' 글자는 근거가 아니다.
결제 전후가 달라지는 가짜 브라우저로 __call__ 전체 경로를 돌린다. 전부 모의 응답이다.
"""

import json
import re
from datetime import datetime, timedelta

import httpx
import pytest
import respx

from samba_agent.agents import payer as payer_mod
from samba_agent.agents.contracts import Assignment, OrderRef
from samba_agent.agents.payer import _KST, NO_KEYPAD_PAID, PayerAgent
from samba_agent.agents.registry import Registry
from samba_agent.bridge.client import BridgeClient
from samba_agent.settings import DEFAULT_ROOT

URL = 'http://127.0.0.1:47811'
ME = 'buyer02'
MU_SHEET = 'https://www.musinsa.com/order/order-form'
MU_OLD = 'https://www.musinsa.com/order/result/202612160000000001'
MU_NEW = 'https://www.musinsa.com/order/result/202612160000000002'
ABC_SHEET = 'https://abcmart.a-rt.com/order'
PRODUCT = '1010101010'


@pytest.fixture()
def reg():
    return Registry.load(DEFAULT_ROOT)


def page(text: str) -> httpx.Response:
    return httpx.Response(200, json={'ok': True, 'result': text, 'steps': []})


def tab(tab_id: str, url: str, profile: str = ME, **extra: object) -> dict[str, object]:
    return {'id': tab_id, 'kind': 'tab', 'url': url, 'profile': profile, **extra}


def order(no: str, **change: object) -> dict[str, object]:
    """주문내역 한 건 — 기본값은 이번 주문과 모두 일치한다."""
    base: dict[str, object] = {
        'no': no,
        'minutes_ago': 0,
        'amount': '41,800',
        'option': '200',
        'qty': 1,
        'product_no': PRODUCT,
        'found': True,
    }
    return {**base, **change}


def fake_browser(before, after, *, history=(), entered='{"ok": true, "points_only": true}'):
    """결제 진입 스크립트를 부른 뒤부터 after 탭을 보여 주는 브라우저."""
    state = {'paid': False, 'active': ''}

    def rows():
        return after if state['paid'] else before

    def list_tabs(_req):
        return page('not json' if before is None and not state['paid'] else json.dumps(rows()))

    def run_script(_req):
        state['paid'] = True
        return page(entered)

    def switch(req):
        state['active'] = json.loads(req.content)['args']['id']
        return page('ok')

    def get_page(_req):
        shown = next((t for t in rows() or [] if t['id'] == state['active']), None)
        shown = shown or next((t for t in rows() or [] if t.get('active')), None)
        url = shown['url'] if shown else ABC_SHEET
        # 완료 주소와 ABC 주문서(실기: 안내 문구에 '결제 완료')만 완료 글자가 있다
        done = payer_mod._is_done_url(url) or 'a-rt.com' in url
        return page(f'URL: {url}\nPAGE TEXT:\n{"결제 완료" if done else "주문서"}')

    def listed_row(item):
        at = datetime.now(_KST) - timedelta(minutes=item['minutes_ago'])
        return {'no': item['no'], 'at': at.strftime('%Y-%m-%d %H:%M:%S'), 'amount': item['amount']}

    def run_js(req):
        code = json.loads(req.content)['args']['code']
        if 'claim-order-main' in code:
            listed = [listed_row(i) for i in history]
            # 예전 스크립트는 첫 주문 하나만 돌려줬다 — 최상위에도 같이 싣는다
            return page(json.dumps({'rows': listed, **(listed[0] if listed else {})}))
        no = re.search(r'orderNo=(\d+)', code).group(1)
        item = next(i for i in history if i['no'] == no)
        return page(
            json.dumps(
                {
                    'found': item['found'],
                    'lines': 1,
                    'option': item['option'],
                    'qty': item['qty'],
                    'product_nos': [item['product_no']],
                    'name': '상품',
                }
            )
        )

    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    respx.post(f'{URL}/tool/wait').mock(return_value=page('ok'))
    respx.post(f'{URL}/tool/list_tabs').mock(side_effect=list_tabs)
    respx.post(f'{URL}/tool/switch_tab').mock(side_effect=switch)
    respx.post(f'{URL}/tool/get_page').mock(side_effect=get_page)
    respx.post(f'{URL}/tool/run_js').mock(side_effect=run_js)
    return respx.post(f'{URL}/tool/run_script').mock(side_effect=run_script)


def make_payer(reg) -> PayerAgent:
    spec = reg['payer']

    def never(_p, _m):
        raise AssertionError('결제 에이전트는 LLM 판단을 하지 않는다')

    payer = PayerAgent(spec, BridgeClient(URL, 'a' * 64, allowed=spec.tools, busy_wait_s=0.0), never)
    payer._check_order_form = lambda a: None
    payer._record_pay_attempt = lambda a: None
    payer.failure_shot = lambda a: None
    return payer


def assignment(reg, buy_source: str, *, order_no: str = 'A1', **handoff: object) -> Assignment:
    spec = reg['payer']
    base: dict[str, object] = {
        'cost': 41800,
        'paid': 41800,
        'points_used': 0,
        'buy_source': buy_source,
        'account': ME,
        'selected': '200',
        'product_no': PRODUCT,
    }
    return Assignment(
        order=OrderRef(order_no=order_no, source=buy_source, seller='스마트스토어', sku='S1', qty=1),
        options={'card': '네이버페이'},
        allowed_tools=spec.tools,
        rules=reg.rules_text(spec),
        dry_run=False,
        dry_run_digits=0,
        handoff={k: v for k, v in {**base, **handoff}.items() if v is not None},
    )


def number_of(result) -> str | None:
    return result.payload.get('source_order_no')


# ---- 1. 지난 완료 탭 ----


@respx.mock
def test_결제_전부터_있던_같은_계정_완료_탭은_성공_근거가_아니다(reg):
    tabs = [tab('buy', MU_SHEET, active=True), tab('old', MU_OLD)]
    fake_browser(tabs, tabs)
    out = make_payer(reg)(assignment(reg, 'MUSINSA'))
    assert out.status == 'needs_ai'
    assert number_of(out) is None


@respx.mock
def test_지난_탭이_있어도_구매_탭이_바뀐_완료_번호를_읽는다(reg):
    before = [tab('old', MU_OLD), tab('buy', MU_SHEET, active=True)]
    fake_browser(before, [tab('old', MU_OLD), tab('buy', MU_NEW, active=True)])
    out = make_payer(reg)(assignment(reg, 'MUSINSA', order_tab='buy'))
    assert (out.status, number_of(out)) == ('ok', '202612160000000002')


@respx.mock
def test_새로_열린_완료_탭의_번호를_읽는다(reg):
    before = [tab('buy', MU_SHEET, active=True)]
    fake_browser(before, [*before, tab('new', MU_NEW)])
    out = make_payer(reg)(assignment(reg, 'MUSINSA'))
    assert (out.status, number_of(out)) == ('ok', '202612160000000002')


@respx.mock
def test_지난_완료_주소를_새_탭으로_다시_열어도_쓰지_않는다(reg):
    before = [tab('buy', MU_SHEET, active=True), tab('old', MU_OLD)]
    fake_browser(before, [*before, tab('again', MU_OLD)])
    out = make_payer(reg)(assignment(reg, 'MUSINSA'))
    assert out.status == 'needs_ai'


@respx.mock
def test_구매_탭을_알면_다른_탭이_완료로_바뀐_것은_쓰지_않는다(reg):
    before = [tab('buy', MU_SHEET, active=True), tab('other', 'https://www.musinsa.com/mypage')]
    fake_browser(before, [before[0], tab('other', MU_OLD)])
    out = make_payer(reg)(assignment(reg, 'MUSINSA', order_tab='buy'))
    assert out.status == 'needs_ai'


@respx.mock
def test_구매_계정을_모르면_완료_탭을_쓰지_않는다(reg):
    before = [tab('buy', MU_SHEET, active=True)]
    fake_browser(before, [*before, tab('new', MU_NEW)])
    out = make_payer(reg)(assignment(reg, 'MUSINSA', account=None))
    assert number_of(out) is None


@respx.mock
def test_구매_탭이_결제_전에_이미_완료면_결제하지_않는다(reg):
    tabs = [tab('buy', MU_OLD, active=True)]
    run = fake_browser(tabs, tabs)
    out = make_payer(reg)(assignment(reg, 'MUSINSA', order_tab='buy'))
    assert out.status == 'needs_ai' and '재결제 금지' in out.reason
    assert not run.called


@respx.mock
def test_결제_전_탭_목록을_못_읽으면_결제하지_않는다(reg):
    run = fake_browser(None, [])
    out = make_payer(reg)(assignment(reg, 'MUSINSA'))
    assert out.status == 'needs_ai'
    assert not run.called


@respx.mock
def test_에이전트를_다시_써도_앞_주문의_완료_탭을_쓰지_않는다(reg):
    payer = make_payer(reg)
    before = [tab('buy', MU_SHEET, active=True)]
    done = [*before, tab('new', MU_NEW)]
    fake_browser(before, done)
    assert number_of(payer(assignment(reg, 'MUSINSA'))) == '202612160000000002'
    respx.reset()
    fake_browser(done, done)
    out = payer(assignment(reg, 'MUSINSA', order_no='A2'))
    assert out.status == 'needs_ai'
    assert number_of(out) is None


@respx.mock
def test_결제창_시간초과_뒤_지난_완료_탭을_결제_완료로_보지_않는다(reg):
    tabs = [tab('buy', MU_SHEET, active=True), tab('old', MU_OLD)]
    fake_browser(tabs, tabs, entered='{"ok": false, "note": "timed out"}')
    out = make_payer(reg)(assignment(reg, 'MUSINSA'))
    assert out.status == 'needs_ai' and '시간 초과' in out.reason


@respx.mock
def test_키패드_경로도_결제_전부터_있던_완료_탭을_결제로_보지_않는다(reg):
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    respx.post(f'{URL}/tool/wait').mock(return_value=page('ok'))
    respx.post(f'{URL}/tool/list_tabs').mock(
        return_value=page(json.dumps([tab('old', MU_OLD, active=True)]))
    )
    respx.post(f'{URL}/tool/find_elements').mock(return_value=page('[3] button "1"'))
    fill = respx.post(f'{URL}/tool/fill_secret').mock(return_value=page('ok: entered'))
    payer = make_payer(reg)
    payer._dry_run = False
    payer._tab_baseline = {'old': MU_OLD}
    out = payer._press_keypad(assignment(reg, 'MUSINSA'), 'musinsapay', ME)
    assert out != NO_KEYPAD_PAID
    assert fill.called


# ---- 2. ABC 주문내역은 이번 주문과 맞는 하나만 ----


def run_abc(reg, history, **handoff: object):
    tabs = [tab('buy', ABC_SHEET, active=True)]
    fake_browser(tabs, tabs, history=history)
    return make_payer(reg)(assignment(reg, 'ABCmart', order_tab='buy', **handoff))


@pytest.mark.parametrize(
    'change',
    [
        {'product_no': '2020202020'},
        {'option': '270'},
        {'amount': '89,000'},
        {'qty': 2},
        {'minutes_ago': 3},
    ],
    ids=['다른상품', '다른옵션', '다른금액', '다른수량', '결제전주문'],
)
@respx.mock
def test_첫_주문이_이번_것이_아니면_맞는_주문을_고른다(reg, change):
    out = run_abc(reg, [order('2026121600000', **change), order('2026121691194')])
    assert (out.status, number_of(out)) == ('ok', '2026121691194')


@pytest.mark.parametrize(
    'change',
    [
        {'product_no': '2020202020'},
        {'option': '270'},
        {'amount': '89,000'},
        {'qty': 2},
        {'minutes_ago': 3},
        {'found': False},
    ],
    ids=['다른상품', '다른옵션', '다른금액', '다른수량', '결제전주문', '상세못읽음'],
)
@respx.mock
def test_맞는_주문이_없으면_번호_없이_확인_필요(reg, change):
    out = run_abc(reg, [order('2026121600000', **change)])
    assert out.status == 'needs_ai' and '재결제 금지' in out.reason
    assert number_of(out) is None


@respx.mock
def test_맞는_주문이_둘이면_고르지_않는다(reg):
    out = run_abc(reg, [order('2026121600000'), order('2026121691194')])
    assert out.status == 'needs_ai'
    assert number_of(out) is None


@pytest.mark.parametrize('missing', ['paid', 'selected', 'product_no'])
@respx.mock
def test_대조할_정보가_없으면_주문내역_번호를_쓰지_않는다(reg, missing):
    out = run_abc(reg, [order('2026121691194')], **{missing: None})
    assert out.status == 'needs_ai'
    assert number_of(out) is None


@respx.mock
def test_총액은_결제액과_사용_포인트의_합이다(reg):
    out = run_abc(reg, [order('2026121691194')], paid=40000, points_used=1800)
    assert (out.status, number_of(out)) == ('ok', '2026121691194')


@respx.mock
def test_결제_시작_기록이_없으면_주문내역_번호를_고르지_않는다(reg):
    fake_browser([], [], history=[order('2026121691194')])
    a = assignment(reg, 'ABCmart', order_no='NEVER-PAID')
    assert payer_mod.recent_art_order(make_payer(reg), a) is None


# ---- 3. ABC 주문서의 '결제 완료' 글자는 성공이 아니다 ----


@respx.mock
def test_ABC_주문서_문구만으로는_성공이_아니다(reg):
    out = run_abc(reg, [])
    assert out.status == 'needs_ai' and '재결제 금지' in out.reason


@respx.mock
def test_ABC_구매_탭이_완료_주소로_바뀌면_성공이다(reg):
    done = 'https://abcmart.a-rt.com/order/complete?orderNo=2026121691194'
    fake_browser([tab('buy', ABC_SHEET, active=True)], [tab('buy', done, active=True)])
    out = make_payer(reg)(assignment(reg, 'ABCmart', order_tab='buy'))
    assert (out.status, number_of(out)) == ('ok', '2026121691194')
