"""무신사 밖 소싱처(롯데온·ABC마트)를 Skydive 로 결제까지 넘기는 규칙."""

import re
import time
from contextlib import contextmanager
from types import SimpleNamespace as NS

import pytest

from samba_agent.agents import skydive_enuri as main
from samba_agent.agents.base import AgentFailure
from samba_agent.agents.skydive_enuri import ScreenRequest
from samba_agent.agents.skydive_exchange import _valid_request
from samba_agent.agents.skydive_result_tab import parse_review
from samba_agent.agents.skydive_sellers import page_model, seller_of, without_listing_no

RID = 'a' * 32
LOTTE = 'https://www.lotteon.com/p/product/LE1222665644'
CM29 = 'https://www.29cm.co.kr/products/4072912'
ABC = 'https://abcmart.a-rt.com/product/new?prdtNo=1010130798'
SIGNED = {'LOTTEON': '[5] button "로그아웃"', 'ABCmart': '[27] button "LOGOUT"',
          '29CM': '[11] button "로그아웃"'}
GUEST = {'LOTTEON': '[4] link "로그인/회원가입" href=x', 'ABCmart': '[9] link "LOGIN" href=x',
         '29CM': '[9] button "로그인/회원가입"'}


def _page(url, element, body='상품'):
    return f'URL: {url}\nTITLE: t\n\nINTERACTIVE ELEMENTS:\n{element}\nPAGE TEXT:\n{body}'


def test_product_sheet_and_number_rules():
    lotte, abc = seller_of('LOTTEON'), seller_of('ABCmart')
    assert seller_of('GrandStage') is abc and seller_of('GSShop') is None and seller_of(None) is None
    assert lotte.product(LOTTE) == 'LE1222665644' and lotte.same_product(LOTTE + '?mall_no=2', LOTTE)
    assert not lotte.same_product('https://www.lotteon.com/p/product/LE1222665645', LOTTE)
    assert not lotte.product('https://www.lotteon.com.example.org/p/product/LE1222665644')
    # www.a-rt.com 주소는 열리면서 grandstage·abcmart 로 옮겨 간다(실기 2026-12-22)
    assert abc.same_product('https://grandstage.a-rt.com/product/new?prdtNo=1020126694&page=1',
                            'https://www.a-rt.com/product?prdtNo=1020126694')
    assert not abc.same_product(ABC, 'https://www.a-rt.com/product?prdtNo=1020126694')
    assert not abc.product('https://abcmart.a-rt.com/product/new?prdtNo=1010130798&prdtNo=1')
    assert lotte.is_sheet('https://www.lotteon.com/p/order/orderSheet?x=1') and not lotte.is_sheet(LOTTE)
    assert abc.is_sheet('https://grandstage.a-rt.com/order') and not abc.is_sheet('https://abcmart.a-rt.com/order/complete?orderNo=1')
    assert lotte.is_number('2026122210246406') and abc.is_number('2026122231379')
    assert not lotte.is_number('2026122231379') and not abc.is_number(None)


def test_ssg_rules():
    ssg = seller_of('SSG')
    dept = 'https://department.ssg.com/item/itemView.ssg?itemId=1000769358762&siteNo=6009&salestrNo=1004'
    # 백화점 화면에는 로그인 표시가 없어 같은 상품을 www 로 연다(실기 2026-12-22)
    assert ssg.view(dept) == 'https://www.ssg.com/item/itemView.ssg?itemId=1000769358762&siteNo=6009'
    assert ssg.same_product(ssg.view(dept) + '&ckwhere=cps_linkmine1', dept)
    assert ssg.view('https://www.ssg.com/item/itemView.ssg?itemId=1000808792708').endswith('itemId=1000808792708')
    assert not ssg.same_product('https://www.ssg.com/item/itemView.ssg?itemId=1000769358763', dept)
    for bad in ('https://emart.ssg.com/item/itemView.ssg?itemId=1000769358762',
                'https://www.ssg.com.example.org/item/itemView.ssg?itemId=1000769358762',
                'https://www.ssg.com/item/itemView.ssg?itemId=1000769358762&itemId=1000769358763'):
        assert not ssg.product(bad)
    assert ssg.is_sheet('https://pay.ssg.com/order/ordPage.ssg?x=1')
    assert not ssg.is_sheet('https://pay.ssg.com/order/orderComplete.ssg') and not ssg.is_sheet('https://pay.ssg.com/cart/giftInfoDiv.ssg')
    assert ssg.is_number('20261126995BCC') and not ssg.is_number('20261126-995BCC')
    assert ssg.login_state('[21] link "로그인" href=#\nPAGE TEXT:\n') is False
    assert ssg.login_state('[23] link "로그아웃" href=#\nPAGE TEXT:\n') is True
    assert ssg.login_state('[12] button "MY SSG 메뉴보기"\nPAGE TEXT:\n') is None
    head = 'URL: x\nTITLE: 집업 래쉬가드 3PCS 세트 수영복(A6BL1PS01)(A6FL1PS01)NVY - {}\nPAGE TEXT:\n모델번호 : A6BL1PS01NVYDSS'
    assert page_model('SSG', head.format('SSG.COM')) == page_model('SSG', head.format('신세계백화점')) == 'A6BL1PS01'
    assert page_model('SSG', 'URL: x\nTITLE: 실크 타이 - SSG.COM\nPAGE TEXT:\n추천 KI9843') == ''


def test_gift_needs_no_address_key_only_at_ssg():
    ssg, lotte = seller_of('SSG'), seller_of('LOTTEON')
    gift = dict(order_type='gift', shipping_set=True)
    assert ssg.shipping_ready(gift) and not lotte.shipping_ready(gift)
    assert not lotte.shipping_ready(dict(gift, ship_key='테스트로1'))
    assert not ssg.shipping_ready(dict(gift, shipping_set=False))
    for seller in (ssg, lotte):
        assert not seller.shipping_ready(dict(order_type='direct', shipping_set=True))
        assert seller.shipping_ready(dict(order_type='direct', shipping_set=True, ship_key='테스트로1'))


def test_model_comes_from_the_product_not_the_listing_number():
    assert without_listing_no('팬츠 BLK NP6NQ57A LE1217491749').split() == ['팬츠', 'BLK', 'NP6NQ57A']
    title = 'URL: x\nTITLE: [푸마]퓨처 8 얼티메이트 108359-04 LE1221786633 : 롯데ON\nPAGE TEXT:\n추천 KI9843'
    assert page_model('LOTTEON', title) == '108359-04'
    assert page_model('LOTTEON', 'URL: x\nTITLE: [푸마]퓨처 : 롯데ON\nPAGE TEXT:\n추천 KI9843') == ''
    body = 'URL: x\nPAGE TEXT:\n상품코드 : 1010130798 스타일코드 : IQ5698 색상코드 : 700 99,000원'
    assert page_model('ABCmart', body) == 'IQ5698-700'


@pytest.mark.parametrize(('option', 'text'), [
    ('03(240)', '03-240'), ('BLK(BLACK) 84 NP6NQ57A', 'BLK-BLACK-84'), ('네이비(898) / 110', 'NAVY-898-110'),
    ('블랙(Z1) FREE', 'BLACK-Z1-FREE'), ('단일사이즈', 'ONE-SIZE'), ('대표단품 FREE', 'SINGLE-FREE'), ('옵션:NVY/90', 'NVY-90'), ('LIGHT BLUE_140', 'LIGHT-BLUE-140'),
    ('블랙 프리 사이즈 미국 버전 포장 미포함', 'BLACK-FREE-SIZE'), ('블루-무광 실버', 'BLUE-MATTE-SILVER'), ('240_250', None), ('S/M', 'S-M'), ('BLK S/M', None), ('BLK JX9999 95', None), ('240 250', None),
])
def test_plain_english_options(option, text):
    request = ScreenRequest(RID, int(time.time()) + 120, 'NP6NQ57A', option, profiles=1, source='LOTTEON')
    if text is None:
        with pytest.raises(ValueError):
            _valid_request(request)
    else:
        _valid_request(request)
        assert f'NP6NQ57A {text} compare' in request.instruction()
        assert request.size == option


@pytest.mark.parametrize(('source', 'count', 'shop'), [('LOTTEON', 1, 'LOTTE ON tab M1'), ('ABCmart', 5, 'ABC Mart tabs M1 to M5')])
def test_other_sellers_use_signed_tabs_without_29cm(source, count, shop):
    request = ScreenRequest(RID, int(time.time()) + 120, 'A' * 28, 'B' * 15, profiles=count, source=source)
    _valid_request(request)
    assert re.fullmatch('[A-Za-z0-9 .,\\-]{1,850}', request.instruction())
    assert shop in request.instruction() and '29CM' not in request.instruction()
    slots = ' '.join(f'M{i}=70000' for i in range(1, count + 1))
    receipt, evidence = parse_review(f'{RID} E BRAND 70000 M1 BEST {slots} ENURI=72000', request)
    assert receipt == f'{RID} E BRAND 70000 M1' and evidence['selected'] == 'M1'
    for tail in (' 29CM=80000', ' SKIP29CM=80000', ' SOURCE=70000', ' LOTTE=60000'):
        with pytest.raises(ValueError):
            parse_review(f'{RID} E BRAND 70000 M1 BEST {slots} ENURI=72000{tail}', request)


def _browser(rows, page_of):
    def call(tool, **kw):
        if tool == 'new_tab':
            for row in rows:
                row['active'] = False
            rows.append({'id': f'tab-{call.n:05}', 'active': True, 'url': kw['url'], 'profile': kw['profile']})
            call.n += 1
            return 'ok: tab ' + rows[-1]['id']
        if tool == 'switch_tab':
            for row in rows:
                row['active'] = row['id'] == kw['id']
        elif tool == 'close_tab':
            rows[:] = [t for t in rows if t['id'] != kw['id']]
        elif tool == 'get_page':
            row = next(t for t in rows if t['active'])
            return page_of(row)
        else:
            pytest.fail(tool)

    call.n = 0
    return call


@pytest.mark.parametrize(('source', 'product'), [('LOTTEON', LOTTE), ('ABCmart', ABC), ('29CM', CM29)])
def test_only_signed_accounts_are_compared(monkeypatch, source, product):
    from samba_agent.agents.skydive_login import signed_accounts

    monkeypatch.setattr(main.time, 'sleep', lambda _: None)
    rows, keep = [], {}
    call = _browser(rows, lambda row: _page(row['url'], (GUEST if row['profile'] == 'second' else SIGNED)[source]))
    signed, page = signed_accounts(call, lambda: rows, product, seller_of(source), ('first', 'second', 'third'), keep)
    assert signed == ('first', 'third') and 'PAGE TEXT' in page
    assert list(keep.values()) == ['first', 'third'] and [r['profile'] for r in rows] == ['first', 'third']
    # 사람 확인 화면은 풀지 않고 멈춘다
    with pytest.raises(ValueError):
        signed_accounts(_browser([], lambda row: _page(row['url'], SIGNED[source], '사람인지 확인하십시오')),
                        lambda: rows, product, seller_of(source), ('first',))


def test_comparison_window_opens_signed_seller_tab_and_enuri_only(monkeypatch):
    monkeypatch.setattr(main.time, 'sleep', lambda _: None)
    rows = []
    call = _browser(rows, lambda row: _page(row['url'], SIGNED['LOTTEON']))

    @contextmanager
    def window(*args, **kw):
        yield call, lambda: rows, (lambda tool, **kw: {'result': call(tool, **kw)}), set(), None

    monkeypatch.setattr(main, '_comparison_window', window)
    with main._search_window(None, RID, ('first',), LOTTE, source='LOTTEON', model='N244UDW110') as ctx:
        checked, _, _, profiles, ref = ctx
        assert profiles == ('first',) and ref is None
        assert [(t['profile'], t['url']) for t in rows] == [('first', LOTTE), ('default', 'https://www.enuri.com/')]
        main._check_affiliates(checked(), ref, {}, {rows[0]['id']})
        with pytest.raises(ValueError):
            main._check_affiliates(checked(), ref, {}, ())
        rows[0]['url'] = 'https://www.lotteon.com/p/product/LE1222665645'
        with pytest.raises(ValueError):
            checked()


def test_ssg_account_tab_may_use_its_own_profile_but_other_ssg_tabs_may_not(monkeypatch):
    monkeypatch.setattr(main.time, 'sleep', lambda _: None)
    rows, dept = [], 'https://department.ssg.com/item/itemView.ssg?itemId=1000769358762&siteNo=6009'
    call = _browser(rows, lambda row: _page(row['url'], '[23] link "로그아웃" href=#'))

    @contextmanager
    def window(*args, **kw):
        yield call, lambda: rows, (lambda tool, **kw: {'result': call(tool, **kw)}), set(), None

    monkeypatch.setattr(main, '_comparison_window', window)
    with main._search_window(None, RID, ('first',), dept, source='SSG', model='A6BL1PS01') as (checked, _, _, _, ref):
        assert [t['url'] for t in rows] == [seller_of('SSG').view(dept), 'https://www.enuri.com/']
        main._check_affiliates(checked(), ref, {}, {rows[0]['id']})
        rows.append({'id': 'tab-other', 'active': False, 'url': dept, 'profile': 'first'})
        with pytest.raises(ValueError):
            checked()


def test_ssg_gift_waiting_for_acceptance_is_a_valid_receipt():
    from samba_agent.agents.skydive_receipt import check_detail

    detail = {'source_order_no': '20261126995BCC', 'status': '선물 수락 대기', 'paid': 168200, 'points_used': 0}
    verifier = NS(_identity_check=lambda *_: ([], []))
    check_detail(NS(handoff={'paid': 168200, 'buy_source': 'SSG'}), verifier, detail, '20261126995BCC', lambda *_: None)
    with pytest.raises(AgentFailure):
        check_detail(NS(handoff={'paid': 168200, 'buy_source': 'LOTTEON'}), verifier, detail, '20261126995BCC', lambda *_: None)


def test_logged_out_account_is_signed_in_once_or_left_out(monkeypatch):
    from samba_agent import sources
    from samba_agent.agents import skydive_login
    from samba_agent.failures import FailReason

    state = {'first'}
    monkeypatch.setattr(main, '_profile_tabs', lambda _: _null())
    monkeypatch.setattr(sources, 'default_sources', lambda: NS(by_id=lambda _: NS(buy_accounts=['first', 'second', 'third'])))
    monkeypatch.setattr(skydive_login, 'signed_accounts',
                        lambda call, tabs, product, seller, labels: (tuple(x for x in labels if x in state), 'page'))
    logins = []

    def login(label):
        logins.append(label)
        if label == 'third':
            raise AgentFailure('needs_ai', '사람 확인', FailReason.PERMISSION_DENIED)
        state.add(label)

    buyer = NS(bridge=None, _login_as=login, note=lambda *_: None)
    order = NS(source='ABCmart', product_url=ABC)
    assert skydive_login.ready_accounts(buyer, order, seller_of('ABCmart')) == (('first', 'second'), 'page')
    assert logins == ['second', 'third']


@contextmanager
def _null():
    yield None, None


@pytest.mark.parametrize('fault', ['', 'number', 'status', 'amount', 'product', 'identity', 'unread', 'no_status'])
def test_other_seller_receipt_stops_on_any_difference(fault):
    from samba_agent.agents.skydive_receipt import check_detail

    detail = {'source_order_no': '2026122231379', 'status': '결제완료', 'paid': 2272, 'points_used': 61800,
              'product_no': '1010130798'}
    detail.update({'number': {'source_order_no': '2026122231370'}, 'status': {'status': '취소완료'},
                   'amount': {'paid': 5000}, 'product': {'product_no': '1'}, 'no_status': {'status': ''}}.get(fault, {}))
    result = (['address'] if fault == 'identity' else [], ['recipient'] if fault == 'unread' else [])
    a = NS(handoff={'paid': 2272, 'points_used': 61800, 'product_no': '1010130798'})
    notes = []
    args = (a, NS(_identity_check=lambda *_: result), detail, '2026122231379', lambda *x: notes.append(x))
    if fault in ('', 'unread', 'no_status'):
        check_detail(*args)
        assert bool(notes) is (fault != '')  # 가려서 못 읽은 칸은 남기고 기록한다
    else:
        with pytest.raises(AgentFailure):
            check_detail(*args)


@pytest.mark.parametrize(('total', 'cost', 'seen', 'blocked'), [
    (86680, 81600, 86680, False), (88680, 81600, 86680, False), (88680, 87000, 86680, True),
    (88680, None, 86680, True), (88680, 0, 86680, True), (88680, float('nan'), 86680, True),
])
def test_sheet_may_exceed_seen_price_only_when_real_cost_does_not(total, cost, seen, blocked):
    """실기 8948: 화면 할인가의 2,000원은 페이코 전용 — 무신사머니 실제 원가는 81,600원이었다."""
    assert main._sheet_too_high(total, cost, seen) is blocked


def test_small_payment_only_gap_passes_only_while_still_cheapest():
    seen = {'quotes': {'M1': 167640, 'M4': 169400, '29CM': '최저가 이상으로 건너뜀', 'ENURI': 172600},
            'skipped_list_prices': {'29CM': 200000}}
    assert main._still_cheapest(169640, 167640, seen)  # 실기 8956
    assert not main._still_cheapest(172601, 167640, seen)  # 다른 가게가 더 싸다
    assert not main._still_cheapest(172700, 167640, {**seen, 'quotes': {'ENURI': 900000}})  # 3% 넘게 비싸다
    assert not main._still_cheapest(169640, 167640, {'quotes': {'M1': 167640, 'ENURI': '검색 결과 없음'}, 'skipped_list_prices': {}})


def test_glitches_before_payment_are_retried_but_answers_are_not(monkeypatch, tmp_path):
    from types import SimpleNamespace as NS

    monkeypatch.setattr(main.pay_guard, 'DEFAULT_DB', tmp_path / 'jobs.sqlite')
    monkeypatch.setattr(main.time, 'sleep', lambda s: None)
    once = tmp_path / '.skydive-once'
    once.mkdir()
    key = main.hashlib.sha256(b'w1').hexdigest()
    runs = []

    def fake(buyer, assignment, model, *, trigger=None):
        assert not (once / key).exists()  # 다시 할 때는 지난 예약표가 치워져 있다
        (once / key).write_text('r')
        runs.append(1)
        buyer.skydive_glitch = len(runs) < glitches
        return len(runs)

    monkeypatch.setattr(main, '_review_once', fake)
    a = NS(order=NS(wave_key='w1', order_no='o1', source='REXMONDE'))
    glitches = 2
    assert main.review(NS(skydive_retries=2), a, 'M') == 2  # 한 번 삐끗, 두 번째 성공
    (once / key).unlink(); runs.clear(); glitches = 9
    assert main.review(NS(skydive_retries=2), a, 'M') == 3  # 많아야 세 번
    (once / key).unlink(); runs.clear(); glitches = 0
    assert main.review(NS(skydive_retries=2), a, 'M') == 1  # Skydive 답이 나온 것은 되풀이하지 않는다


def test_non_department_landing_is_excluded_not_fatal():
    from samba_agent.agents.skydive_login import NotDepartment, check_landing

    url = 'https://emart.ssg.com/item/itemView.ssg?itemId=1234&ckwhere=s_enuri'
    row = {'id': 'm', 'url': url, 'profile': 'default', 'lane': 'sky-view-t', 'active': True, 'kind': 'tab'}

    def tool(name, **kw):
        raise AssertionError('비밀번호·화면 읽기 전에 끝나야 한다')

    with pytest.raises(NotDepartment):
        check_landing(lambda: [row], tool, 'SSG', allow_login=True)
    req = main.ScreenRequest('a' * 32, 0, 'IU7230-010', '235', profiles=1, resumed=True, source='LOTTEON',
                             signed_lotte=True, excluded=('SSG',))
    text = req.instruction()
    assert 'cheaper LOTTE ON listings' in text and 'SSG or' not in text and len(text) <= 850
    assert 'Open no Enuri listings' in main.replace(req, excluded=('SSG', 'LOTTE')).instruction()


def test_narrow_window_hides_29cm_logout_but_account_was_just_checked(monkeypatch):
    from samba_agent.agents import skydive_login

    monkeypatch.setattr(skydive_login.time, 'sleep', lambda s: None)

    def run(head, **kw):
        rows = []
        call = _browser(rows, lambda row: _page(row['url'], head, '상품 설명 ' * 300))
        return skydive_login.signed_accounts(call, lambda: rows, CM29, seller_of('29CM'), ('first',), **kw)[0]

    assert run('', known=True) == ('first',)
    assert run('[1] button "로그인/회원가입"', known=True) == ()  # 풀린 것이 보이면 쓰지 않는다
    with pytest.raises(ValueError):
        run('')


def test_poison_region_note_is_not_an_option():
    from samba_agent.agents.order_identity import paid_option_matches

    assert paid_option_matches('블랙 LXL 미국 버전', 'LXL')
    assert not paid_option_matches('블랙 LXL 미국 버전', 'SM')


def test_29cm_digit_only_code_after_slash():
    page = 'TITLE: 닥터마틴(DR.MARTENS) 8065 로데오 메리제인 - 브라운 / 43619200 - 모든 취향 곁에, 29CM\nPAGE TEXT'
    assert page_model('29CM', page) == '43619200'


def test_result_tab_explains_signed_price_label():
    import inspect

    from samba_agent.agents import skydive_result_tab

    assert 'never answer COUPON' in inspect.getsource(skydive_result_tab._review_page)
    assert [seller_of(x).benefit for x in ('MUSINSA', 'LOTTEON', 'ABCmart', '29CM')] == [
        '나의 할인가', '나의 혜택가', '최대 혜택가', '나의 구매 가능 가격']


def test_rexmonde_rules():
    rex = seller_of('REXMONDE')
    url = 'https://www.rexmonde.com/products/view?no=852120'
    assert rex.product(url) == '852120' and not rex.product(url + '&no=1') and not rex.product('https://www.rexmonde.com/baskets/order_view?no=852120')
    assert rex.is_sheet('https://www.rexmonde.com/baskets/order_view') and not rex.is_sheet('https://www.rexmonde.com/baskets/basket_view')
    assert rex.is_number('1342090623') and not rex.is_number('') and not rex.is_number(1342090623)
    # 실기 2026-12-22 로그인·비로그인 화면
    assert rex.login_state(_page(url, '[1] link "LOGOUT" href=/members/ajax/logout')) is True
    assert rex.login_state(_page(url, '[3] link "LOGIN" href=javascript:show_login(true);')) is False
    for title, model in (('[J.LINDEBERG]Tilo Beanie (BUAC15661-U144)', 'BUAC15661-U144'), ('[Arc`teryx]로 넥 게이터 롱 (AEQFU07228/BLK)', 'AEQFU07228-BLK'),
                         ('[Rab]텍톤 후디 우먼 (Dark Fig Green) (QFG-90-DFG)', 'QFG-90-DFG'), ('[ECCO]GRUUV W', ''), ('[A]비니 (남녀공용)', '')):
        assert page_model('REXMONDE', f'URL: {url}\nTITLE: {title} | 렉스몬드\n\nPAGE TEXT:\n추천 (IQ5698-700)') == model


def test_29cm_rules():
    """실기 2026-12-22 auto-pc 화면에서 확인한 주소·주문번호·제목."""
    cm = seller_of('29CM')
    assert cm.product(CM29) == '4072912' and cm.same_product(CM29 + '?source=x', CM29)
    assert not cm.product('https://www.29cm.co.kr/store/search?keyword=AR0456')
    assert cm.is_sheet('https://www.29cm.co.kr/order/checkout?x=1')
    assert not cm.is_sheet('https://www.29cm.co.kr/order/confirmed/1')
    assert cm.is_number('ORD20261221-0862653') and not cm.is_number('20261221-0862653')
    request = ScreenRequest(RID, int(time.time()) + 120, 'NN2PS07J', '블랙', profiles=3, source='29CM')
    _valid_request(request)
    assert request.reference is None and '29CM tabs M1 to M3 left to right' in request.instruction()


@pytest.mark.parametrize(('title', 'model'), [
    ('노스페이스(THE NORTH FACE) NN2PS07J 린덴 토트백 BLACK', 'NN2PS07J'),
    ('오니츠카 타이거(ONITSUKA TIGER) 오니츠카 타이거 EDR 78 1183B411_250', '1183B411-250'),
    ('써코니(SAUCONY) (공용) 그리드 레거시 - 블랙:블랙 / S101836-1001', 'S101836-1001'),
    ('크록스(CROCS) 클래식 블리첸 IV 클로그 - 콰츠 / 210846-6UR', '210846-6UR'),
    ('언더아머(UNDERARMOUR) 남성 UA 아이콘 헤비웨이트 코튼 탱크1390241-100', '1390241-100'),
    ('이름만 있는 가방 2026', ''),
])
def test_29cm_model_from_title_only(title, model):
    assert page_model('29CM', f'URL: x\nTITLE: {title} - 모든 취향 곁에, 29CM\nPAGE TEXT:\n추천 KI9843') == model


@pytest.mark.parametrize(('option', 'text'), [
    ('EU 37.5 · KR 240', 'KR-240'), ('EU 블랙 화이트 EU 43⅓ · KR 275', 'BLACK-WHITE-KR-275'),
    ('EU 핑크 EU 39-40 · KR 260', 'PINK-KR-260'), ('화이트 XL · KR 105', 'WHITE-XL-KR-105'),
])
def test_poison_size_keeps_korean_size_only(option, text):
    request = ScreenRequest(RID, int(time.time()) + 120, 'KI6935', option.upper(), profiles=1, source='29CM')
    assert f'KI6935 {text} compare' in request.instruction() and request.size == option.upper()


def test_guest_mark_must_stay_before_account_is_dropped(monkeypatch):
    """로그인 표시는 화면이 뜨고 조금 뒤 바뀐다 — 처음 한 번 '로그인/회원가입'이 보여도 빼지 않는다."""
    from samba_agent.agents.skydive_login import signed_accounts

    monkeypatch.setattr(main.time, 'sleep', lambda _: None)
    seen, rows = [], []

    def page_of(row):
        seen.append(1)
        return _page(row['url'], (GUEST if len(seen) == 1 else SIGNED)['29CM'])

    assert signed_accounts(_browser(rows, page_of), lambda: rows, CM29, seller_of('29CM'), ('first',))[0] == ('first',)


def test_accounts_come_from_the_vault_in_payment_order(monkeypatch):
    import json

    from samba_agent.agents import skydive_login

    listed = json.dumps([{'label': 'third', 'priority': 3}, {'label': 'none'}, {'label': 'first', 'priority': 1}])
    monkeypatch.setattr(skydive_login.time, 'sleep', lambda _: None)

    @contextmanager
    def tabs(_):
        yield (lambda tool, **kw: {'new_tab': 'ok: tab abcdefgh1', 'switch_tab': 'ok', 'list_accounts': listed}[tool]), None

    monkeypatch.setattr(main, '_profile_tabs', tabs)
    spec = NS(home='https://www.29cm.co.kr/', login_host='29cm.co.kr')
    assert skydive_login._vault_accounts(None, spec) == ('first', 'third', 'none')
    listed = json.dumps({'vaultLocked': True, 'accounts': [{'label': 'first'}]})
    with pytest.raises(ValueError):
        skydive_login._vault_accounts(None, spec)


def test_order_sheet_tab_is_used_only_when_it_is_the_single_one():
    sheet = {'id': 's1', 'kind': 'tab', 'profile': 'first', 'url': 'https://www.29cm.co.kr/order/checkout?x=1'}
    other = {'id': 'p1', 'kind': 'tab', 'profile': 'first', 'url': CM29}
    cm = seller_of('29CM')
    assert main._single_sheet([sheet, other], cm, 'first@example.com') == 's1'
    assert main._single_sheet([sheet, dict(sheet, id='s2')], cm, 'first') == ''
    assert main._single_sheet([dict(sheet, profile='second')], cm, 'first') == ''
    assert main._single_sheet([other], cm, 'first') == ''


def test_short_wave_outage_is_waited_out_but_other_errors_stop(monkeypatch):
    from samba_agent.failures import FailReason
    from samba_agent.wave.client import WaveError

    waits = []
    monkeypatch.setattr(main.time, 'sleep', waits.append)
    answers = [WaveError(FailReason.BRIDGE_DOWN, '502'), WaveError(FailReason.UNKNOWN, '530', 530), 'order']

    def ask():
        got = answers.pop(0)
        if isinstance(got, Exception):
            raise got
        return got

    assert main._patient(ask) == 'order' and waits == [5, 10]
    answers[:] = [WaveError(FailReason.UNKNOWN, '404')]
    with pytest.raises(WaveError):
        main._patient(ask)
    answers[:] = [WaveError(FailReason.BRIDGE_DOWN, '502')] * 9
    with pytest.raises(WaveError):
        main._patient(ask)
    assert len(answers) == 1


def test_롯데온_사라진_묶음번호_대신_상품명의_판매번호를_쓴다():
    from samba_agent.wave.client import _lotteon_live_url as live

    pd = 'https://www.lotteon.com/p/product/PD65800234'
    le = 'https://www.lotteon.com/p/product/LE1221978017'
    assert live('LOTTEON', pd, '나이키 이니시에이터 LE1221978017') == le
    assert live('LOTTEON', le, '나이키 LE1222492950') == le  # 이미 판매번호면 그대로
    assert live('LOTTEON', pd, '나이키 이니시에이터') == pd  # 번호가 없으면 그대로
    assert live('LOTTEON', pd, 'LE1221978017 LE1222492950') == pd  # 둘이면 고르지 않는다
    assert live('MUSINSA', pd, 'LE1221978017') == pd
    assert live('LOTTEON', None, 'LE1221978017') is None


def test_비교용_로그인이_안_되면_그_판매처만_빼고_다시_두드리지_않는다(monkeypatch):
    from samba_agent.agents import skydive_login

    monkeypatch.setattr(skydive_login, 'LOGIN_FAILED', set())
    url = 'https://department.ssg.com/item/itemView.ssg?itemId=1234&ckwhere=s_enuri'
    row = {'id': 'm', 'url': url, 'profile': 'default', 'lane': 'sky-view-t', 'active': True, 'kind': 'tab'}
    calls = []

    def tool(name, **kw):
        calls.append(name)
        if name == 'get_page':
            return {'result': f'URL {url}\n[1] link "로그인"\nPAGE TEXT\n신세계백화점 에누리'}
        if name == 'list_accounts':
            return {'result': 'x'}
        return {'result': 'failed: WRONG_PASSWORD'}

    monkeypatch.setattr('samba_agent.agents.buyer.parse_account_labels', lambda text: (['a'], False))
    with pytest.raises(skydive_login.NotDepartment):
        skydive_login.check_landing(lambda: [row], tool, 'SSG', allow_login=True)
    assert skydive_login.LOGIN_FAILED == {'SSG'} and calls.count('login') == 1


@pytest.mark.parametrize('comes_back', [True, False])
def test_로그인_뒤_다른_화면이면_원래_상품으로_한_번만_돌아간다(monkeypatch, comes_back):
    from samba_agent.agents import skydive_login

    monkeypatch.setattr(skydive_login, 'LOGIN_FAILED', set())
    monkeypatch.setattr(skydive_login.time, 'sleep', lambda s: None)
    monkeypatch.setattr('samba_agent.agents.buyer.parse_account_labels', lambda text: (['a'], False))
    url = 'https://department.ssg.com/item/itemView.ssg?itemId=1234&ckwhere=s_enuri'
    row = {'id': 'm', 'url': url, 'profile': 'default', 'lane': 'sky-view-t', 'active': True, 'kind': 'tab'}
    state = {'in': False}
    moves = []

    def tool(name, **kw):
        if name == 'get_page':
            sign = '로그아웃' if state['in'] else '로그인'
            return {'result': f'URL {row["url"]}\n[1] link "{sign}"\nPAGE TEXT\n신세계백화점 에누리'}
        if name == 'login':
            state['in'] = True
            row['url'] = 'https://www.ssg.com/'
            return {'result': 'submitted: check', 'steps': [{'ok': True, 'label': '로그인: member.ssg.com (a)'}]}
        if name == 'navigate':
            moves.append(kw['url'])
            row['url'] = url if comes_back else 'https://www.ssg.com/'
        return {'result': 'ok'}

    if comes_back:
        assert skydive_login.check_landing(lambda: [row], tool, 'SSG', allow_login=True)[0] == 'm'
        assert not skydive_login.LOGIN_FAILED
    else:
        with pytest.raises(skydive_login.NotDepartment):
            skydive_login.check_landing(lambda: [row], tool, 'SSG', allow_login=True)
        assert skydive_login.LOGIN_FAILED == {'SSG'}
    assert moves == [url]


def test_옵션_없는_상품도_비교_지시문을_만든다():
    text = main.ScreenRequest('a' * 32, 0, 'NN2PR55K', '단일사이즈', profiles=1, source='LOTTEON').instruction()
    assert 'NN2PR55K ONE-SIZE' in text


def test_최저가_답의_덧붙은_글자와_로그인_전_백화점_선택():
    from dataclasses import replace

    from samba_agent.agents.skydive_result_tab import parse_review

    req = main.ScreenRequest('a' * 32, 0, 'NN2PR55K', '단일사이즈', profiles=1, source='LOTTEON')
    pre = req.request_id + ' '
    got, evidence = parse_review(pre + 'E BRAND 48650 M1 BEST PRICE M1=48650 ENURI=48000', req)
    assert got == pre + 'E BRAND 48650 M1' and evidence['selected'] == 'M1'
    _, evidence = parse_review(pre + 'E BRAND 94200 M1 BEST M1=94200 ENURI=95200 SKIP=LOTTEON:95200', req)
    assert evidence['skipped_list_prices'] == {'LOTTEON': 95200}
    dept = pre + 'E DEPT 33433 SSG BEST PRICE M1=34000 ENURI=33000 SSG=33433 SKIPLOTTE=35000'
    assert parse_review(dept, req) == (pre + 'E LOGIN SSG', None)  # 로그인 전 값으로는 고르지 않는다
    signed = replace(req, resumed=True, signed_ssg=True)
    assert parse_review(dept, signed)[0] == pre + 'E DEPT 33433 SSG'
    with pytest.raises(ValueError):
        parse_review(dept, replace(req, resumed=True, excluded=('SSG',)))
    with pytest.raises(ValueError):  # 더 싼 값이 있는데 최저라고 하면 여전히 거절
        parse_review(pre + 'E BRAND 48650 M1 BEST PRICE M1=48650 ENURI=1 SKIPSSG=40000', req)


SSG_WWW = 'https://www.ssg.com/item/itemView.ssg?itemId=1000871676389&siteNo=6009'


def test_ssg_login_is_read_on_the_www_page_when_department_page_has_no_mark(monkeypatch):
    from urllib.parse import parse_qs, urlsplit

    from samba_agent.agents import skydive_login

    monkeypatch.setattr(skydive_login.time, 'sleep', lambda s: None)
    url = 'https://department.ssg.com/item/itemView.ssg?itemId=1000871676389&ckwhere=s_enuri'

    def run(mark):
        row = {'id': 'm', 'url': url, 'profile': 'default', 'lane': 'sky-view-t', 'active': True, 'kind': 'tab'}
        moves = []

        def tool(name, **kw):
            if name == 'navigate':
                moves.append(kw['url'])
                row['url'] = kw['url']
                return {'result': 'ok'}
            assert name == 'get_page'
            head = mark if 'www.' in row['url'] else ''
            return {'result': f'URL {row["url"]}\n{head}\nPAGE TEXT\n신세계백화점 상품'}

        return skydive_login.check_landing(lambda: [row], tool, 'SSG', allow_login=False), moves

    binding, moves = run('[1] link "로그아웃"')
    assert binding[3] == ('ssg.com', '1000871676389') and len(moves) == 1
    q = parse_qs(urlsplit(moves[0]).query)
    assert q['siteNo'] == ['6009'] and q['ckwhere'] == ['s_enuri']
    for guest in ('[1] link "로그인"', ''):  # 로그인 안 됐거나 표시를 못 읽으면 사지 않는다
        with pytest.raises(ValueError):
            run(guest)


def test_presigned_ssg_is_priced_without_a_login_round():
    from samba_agent.agents.skydive_result_tab import parse_review

    req = main.ScreenRequest('a' * 32, 0, 'IU7230-010', '235', profiles=1, source='LOTTEON', signed_ssg=True)
    assert 'SSG' in req.instruction()  # 첫 비교부터 로그인된 상태로 볼 수 있다
    value, report = parse_review('a' * 32 + ' E DEPT 33433 SSG BEST M1=36000 SSG=33433 ENURI=33433', req)
    assert value.endswith('E DEPT 33433 SSG') and report['selected'] == 'SSG'
    with pytest.raises(ValueError):
        parse_review('a' * 32 + ' E LOGIN SSG', req)


def test_cross_task_changes_only_where_to_buy():
    from types import SimpleNamespace as NS

    from samba_agent.agents.contracts import Assignment, OrderRef

    order = OrderRef(order_no='A', wave_id='row', source='LOTTEON', seller='s', sku='노스페이스 NN2 LE1222665644', qty=1,
                     option='블랙 100', order_type='direct', product_url=LOTTE, account='x', sale_price=50000, revenue=45000)
    agent = NS(reset_repairs=lambda: None, spec=NS(tools=('list_tabs',)), _exclude_pay={'old'})
    task = main._cross_task(agent, Assignment(order=order, allowed_tools=(), rules='', dry_run=False), 'SSG', '1000871676389')
    assert task.order.product_url == SSG_WWW and task.order.source == 'SSG' and task.order.account is None
    same = {'product_url', 'source', 'account'}
    assert task.order.model_dump(exclude=same) == order.model_dump(exclude=same)
    assert order.source == 'LOTTEON' and agent._exclude_pay == set()
    with pytest.raises(ValueError):
        main._cross_task(agent, Assignment(order=order, allowed_tools=(), rules='', dry_run=False), 'GMARKET', '1000871676389')


@pytest.mark.parametrize('sku,option,title,info,same', [
    # 실기 2026-12-22 8988 — 같은 A5566 이지만 색 번호가 다르다
    ("리바이스 여성 로우 루즈 진 A5566 0002 LE122", '다크 인디고 / 27', '여성 로우 루즈 진 A55660027 (A5566-0027)', '색상 블랙 치수', False),
    ("리바이스 여성 로우 루즈 진 A5566 0002 LE122", '다크 인디고 / 27', '여성 로우 루즈 진 A55660002 (A5566-0002)', '색상 인디고 치수', True),
    ("리바이스 여성 로우 루즈 진 A5566 0002 LE122", '다크 인디고 / 27', '여성 로우 루즈 진 A5566', '', False),
    ('노스페이스 힙색 A5566', '블랙 100', '노스페이스 A5566 힙색', '색상 화이트 치수', False),
    ('노스페이스 힙색 A5566', '블랙 100', '노스페이스 A5566 힙색', '색상 BLACK 치수', True),
    ('노스페이스 힙색 A5566 100', '100', '노스페이스 A5566 힙색', '', True),
])
def test_other_colour_of_the_same_model_is_not_bought(sku, option, title, info, same):
    from types import SimpleNamespace as NS

    page = f'URL: x\nTITLE: {title} - SSG.COM\nPAGE TEXT\n상품필수정보 제품소재 면 {info} 61'
    assert (main._other_variant(NS(sku=sku, option=option), 'A5566', page) == '') is same


def test_lotteon_model_with_color_after_underscore():
    from samba_agent.agents.skydive_sellers import page_model

    page = 'TITLE: [노스페이스]중기장 경량 패딩 여성 슈퍼 플렉스 RDS다운 코트 NJ1DQ31A_BLK : 롯데ON\nPAGE TEXT x'
    assert page_model('LOTTEON', page) == 'NJ1DQ31A'
