# 구매 에이전트 — 정상 / 품절 / 중복 / 배송지 / 카드 없음 / 캡차 / 결제창은 건드리지 않는다
import json

import httpx
import pytest
import respx

from samba_agent.agents.base import AgentFailure
from samba_agent.agents.buyer import (
    OFFICE_SHIPPING,
    BuyerAgent,
    address_districts,
    purchase_limit_suspected,
    road_key,
    shipping_matches,
    snapshot_args,
)
from samba_agent.agents.contracts import Assignment, OrderRef
from samba_agent.agents.order_identity import option_color_filter
from samba_agent.agents.registry import Registry
from samba_agent.bridge.client import BridgeClient
from samba_agent.failures import FailReason
from samba_agent.ops.masking import find_leaks
from samba_agent.settings import DEFAULT_ROOT

URL = 'http://127.0.0.1:47811'
ORDER = OrderRef(order_no='A1', source='무신사', seller='쿠팡', sku='SKU-260', qty=1)


@pytest.fixture
def generic_musinsa(monkeypatch):
    """계정 비교 로직 시험용 — 무신사의 플레이북 고정 계정(buy_accounts)을 잠시 비워 일반 비교 경로를 탄다."""
    from samba_agent.agents import buyer as buyer_mod

    real = buyer_mod.source_of

    def patched(name):
        src = real(name)
        return src.model_copy(update={'buy_accounts': [], 'fallback_account': None})

    monkeypatch.setattr(buyer_mod, 'source_of', patched)
    return patched


# 배송지 표본 — 테스트에서만 쓰는 가짜 개인정보. 어디에도 원문으로 남으면 안 된다
SHIPPING = {'name': '홍길동', 'phone': '010-1234-5678', 'address': '서울특별시 강남구 테헤란로 1'}

# 배송지 스크립트의 반영 확인 응답 — 이름·주소를 메아리치고 비워 둔 전화 칸 번호를 알려 준다
SHIPPING_ECHO = {'name': SHIPPING['name'], 'address': SHIPPING['address'], 'phone_field_id': 42}

SNAPSHOT_OK = {
    'options': ['260', '265'],
    'coupons': {'a***@x.com': 5000},
    'methods': ['현대', '삼성'],
    'cost': 89000,
    'margin_pct': 12.5,
    'shipping': SHIPPING,
}


@pytest.fixture()
def reg():
    return Registry.load(DEFAULT_ROOT)


def assignment(reg, *, dry_run: bool = True) -> Assignment:
    spec = reg['buyer.musinsa']
    return Assignment(
        order=ORDER,
        options={'card': '현대'},
        allowed_tools=spec.tools,
        rules=reg.rules_text(spec),
        dry_run=dry_run,
    )


def agent(reg, decide) -> BuyerAgent:
    spec = reg['buyer.musinsa']
    return BuyerAgent(
        spec, BridgeClient(URL, 'a' * 64, allowed=spec.tools, busy_wait_s=0.0), decide
    )


@pytest.mark.parametrize('signed_in', [True, False])
def test_lotteon_login_does_not_submit_password(reg, monkeypatch, signed_in):
    spec = reg['buyer.lotteon']
    b = BuyerAgent(spec, BridgeClient(URL, 'a' * 64, allowed=spec.tools), lambda *_: None)
    monkeypatch.setattr(b, 'step', lambda *_: None)
    monkeypatch.setattr(b, 'note', lambda *_: None)
    calls = []

    def tool(name, **kwargs):
        calls.append(name)
        if name == 'run_js':
            assert kwargs['safety'] == 'no_pay'
            return json.dumps({'signed_in': signed_in})
        return 'already signed in'

    monkeypatch.setattr(b, 'tool', tool)
    if signed_in:
        b._login_as('test-profile')
    else:
        with pytest.raises(AgentFailure):
            b._login_as('test-profile')
    assert calls == (['run_js'] if signed_in else ['run_js', 'wait', 'run_js', 'wait', 'run_js'])


# ---- 롯데온: 로그아웃이 확실할 때만 키마스터 로그인 1회(실제 브라우저·로그인·주문 없음, 전부 mock) ----
LOTTE_ACCOUNT = 'buyer01'  # sources.yaml 롯데온 buy_accounts 의 검증된 주문 프로필
LOTTE_TAB = '0123abcd-0000-4000-8000-000000000001'


def lotte_agent(reg, monkeypatch, *, states, login='submitted: check the page for success or captcha/2FA',
                steps=None, tab=None, probe_error=False):
    """롯데온 구매 에이전트와 가짜 도구. states 는 상태 확인(run_js) 응답을 차례로 준다."""
    spec = reg['buyer.lotteon']
    b = BuyerAgent(spec, BridgeClient(URL, 'a' * 64, allowed=spec.tools), lambda *_: None)
    monkeypatch.setattr(b, 'step', lambda *_: None)
    monkeypatch.setattr(b, 'note', lambda *_: None)
    calls: list[tuple[str, dict]] = []
    pending = list(states)
    tab_row = tab if tab is not None else {
        'id': LOTTE_TAB, 'kind': 'tab', 'url': 'https://www.lotteon.com/p/display/main/lotteon',
        'active': True, 'profile': LOTTE_ACCOUNT,
    }
    login_steps = steps if steps is not None else ((f'로그인: www.lotteon.com ({LOTTE_ACCOUNT})', True),)

    def tool(name, **kwargs):
        calls.append((name, kwargs))
        if name == 'run_js':
            assert kwargs['safety'] == 'no_pay'
            if probe_error:
                raise AgentFailure('fail', 'error: page did not respond', FailReason.BRIDGE_DOWN)
            return json.dumps(pending.pop(0))
        if name == 'new_tab':
            assert kwargs == {'url': 'https://www.lotteon.com/', 'profile': LOTTE_ACCOUNT}
            return f'ok: tab {LOTTE_TAB}'
        if name == 'list_tabs':
            return json.dumps([tab_row])
        if name == 'login':
            assert kwargs == {'accountLabel': LOTTE_ACCOUNT}  # 라벨만 넘긴다 — 비밀번호는 앱이 키마스터에서
            if isinstance(login, Exception):
                raise login
            b.last_steps = login_steps
            return login
        if name in ('wait', 'close_tab'):
            return 'ok'
        raise AssertionError(f'예상치 못한 도구: {name}')

    monkeypatch.setattr(b, 'tool', tool)
    return b, calls


SIGNED_OUT = {'signed_in': False, 'state': 'signed_out'}
SIGNED_IN = {'signed_in': True, 'state': 'signed_in'}


def names(calls):
    return [n for n, _ in calls]


def test_lotteon_signed_out_logs_in_once_and_verifies(reg, monkeypatch):
    b, calls = lotte_agent(reg, monkeypatch, states=[SIGNED_OUT, SIGNED_IN])
    b._login_as(LOTTE_ACCOUNT)
    assert names(calls).count('login') == 1
    assert names(calls) == ['run_js', 'new_tab', 'wait', 'list_tabs', 'login', 'wait', 'run_js', 'close_tab']
    # 어떤 호출 인자에도 비밀번호·쿠키가 없다
    assert all('password' not in json.dumps(kw, ensure_ascii=False).lower() for _, kw in calls)


@pytest.mark.parametrize(
    'state',
    [
        {'signed_in': False},  # 옛 응답·탭 못 엶 = 불명
        {'signed_in': False, 'state': 'unknown'},
        {'signed_in': None, 'state': 'signed_out'},  # 모양이 어긋나면 불명
        {'state': 'signed_out'},
    ],
)
def test_lotteon_unknown_state_never_submits(reg, monkeypatch, state):
    b, calls = lotte_agent(reg, monkeypatch, states=[state] * 3)
    with pytest.raises(AgentFailure) as e:
        b._login_as(LOTTE_ACCOUNT)
    assert e.value.status == 'needs_ai'
    assert '비밀번호 재입력 안 함' in e.value.reason
    # 불명이면 기다렸다 두 번 더 본다 — 그래도 불명이면 멈춘다(로그인 호출 없음)
    assert names(calls) == ['run_js', 'wait', 'run_js', 'wait', 'run_js']


def test_lotteon_unknown_then_signed_in_reuses_session(reg, monkeypatch):
    # 앱이 바빠 첫 확인이 불명이어도 다음 확인에서 로그인이 보이면 그 세션을 쓴다(실기 2026-12-16)
    b, calls = lotte_agent(reg, monkeypatch, states=[{'signed_in': False, 'state': 'unknown'}, SIGNED_IN])
    b._login_as(LOTTE_ACCOUNT)
    assert names(calls) == ['run_js', 'wait', 'run_js']
    assert 'login' not in names(calls)


def test_lotteon_unknown_then_signed_out_logs_in_once(reg, monkeypatch):
    b, calls = lotte_agent(
        reg, monkeypatch, states=[{'signed_in': False, 'state': 'unknown'}, SIGNED_OUT, SIGNED_IN]
    )
    b._login_as(LOTTE_ACCOUNT)
    assert names(calls).count('login') == 1


def test_lotteon_probe_failure_never_submits(reg, monkeypatch):
    b, calls = lotte_agent(reg, monkeypatch, states=[], probe_error=True)
    with pytest.raises(AgentFailure) as e:
        b._login_as(LOTTE_ACCOUNT)
    assert e.value.status == 'needs_ai'
    assert '기존 로그인 미확인' in e.value.reason
    assert 'login' not in names(calls)


def test_lotteon_unverified_profile_never_submits(reg, monkeypatch):
    b, calls = lotte_agent(reg, monkeypatch, states=[SIGNED_OUT])
    with pytest.raises(AgentFailure) as e:
        b._login_as('someone-else')
    assert '검증된 주문 프로필이 아니' in e.value.reason
    assert names(calls) == ['run_js']


@pytest.mark.parametrize(
    'tab',
    [
        {'id': LOTTE_TAB, 'url': 'http://www.lotteon.com/', 'active': True, 'profile': LOTTE_ACCOUNT},
        {'id': LOTTE_TAB, 'url': 'https://www.lotteon.com.evil.example/', 'active': True, 'profile': LOTTE_ACCOUNT},
        {'id': LOTTE_TAB, 'url': 'https://www.lotteon.com/', 'active': True, 'profile': 'default'},
        {'id': LOTTE_TAB, 'url': 'https://www.lotteon.com/', 'active': False, 'profile': LOTTE_ACCOUNT},
        {'id': 'other-tab-id-0000', 'url': 'https://www.lotteon.com/', 'active': True, 'profile': LOTTE_ACCOUNT},
    ],
)
def test_lotteon_untrusted_tab_never_submits(reg, monkeypatch, tab):
    b, calls = lotte_agent(reg, monkeypatch, states=[SIGNED_OUT], tab=tab)
    with pytest.raises(AgentFailure) as e:
        b._login_as(LOTTE_ACCOUNT)
    assert e.value.status == 'needs_ai'
    assert 'login' not in names(calls)
    assert ('close_tab', {'id': LOTTE_TAB}) in calls  # 연 탭은 닫는다


@pytest.mark.parametrize(
    'login',
    [
        'failed: WRONG_PASSWORD — www.lotteon.com says the id or password does not match. Do NOT retry',
        'page dialog: "로그인 5회 실패로 계정이 잠금 처리되었습니다"\nsubmitted: check the page for success or captcha/2FA',
        'page dialog: "본인인증이 필요합니다"\nsubmitted: check the page for success or captcha/2FA',
        'account not found: use list_accounts',
        'not found: no login password saved for this account',
        'fields not found: navigate to the login page first',
        'filled: submit is disabled by setting; ask the user to press login',
    ],
)
def test_lotteon_login_refusal_lockout_mfa_no_retry(reg, monkeypatch, login):
    b, calls = lotte_agent(reg, monkeypatch, states=[SIGNED_OUT, SIGNED_OUT], login=login)
    with pytest.raises(AgentFailure) as e:
        b._login_as(LOTTE_ACCOUNT)
    assert e.value.status == 'needs_ai'
    assert '재시도 안 함' in e.value.reason
    assert names(calls).count('login') == 1
    # 같은 실행에서 다시 불려도 두 번째 비밀번호 입력은 없다
    with pytest.raises(AgentFailure) as again:
        b._login_as(LOTTE_ACCOUNT)
    assert '이미 한 번' in again.value.reason
    assert names(calls).count('login') == 1


@pytest.mark.parametrize(
    'error',
    [
        AgentFailure('fail', 'login 거절: refused: KeyMaster access policy is Never', FailReason.PERMISSION_DENIED),
        AgentFailure('fail', 'login 거절: refused: insecure page (https required)', FailReason.PERMISSION_DENIED),
        AgentFailure('needs_ai', '사람 확인 필요: login', FailReason.CAPTCHA),
    ],
)
def test_lotteon_login_tool_refused_no_retry(reg, monkeypatch, error):
    b, calls = lotte_agent(reg, monkeypatch, states=[SIGNED_OUT], login=error)
    with pytest.raises(AgentFailure) as e:
        b._login_as(LOTTE_ACCOUNT)
    assert e.value.status == 'needs_ai'  # 'fail' 로 두면 감독자가 다시 돌릴 수 있다
    assert '재시도 안 함' in e.value.reason
    assert names(calls).count('login') == 1
    if error.fail_reason == FailReason.CAPTCHA:
        assert e.value.fail_reason == FailReason.CAPTCHA


@pytest.mark.parametrize(
    'steps',
    [
        (),  # 단계 기록 없음 → 대조 불가
        (('로그인: www.lotteon.com (buyer01x)', True),),  # 다른 키마스터 계정
        (('로그인: members.example.com (buyer01)', True),),  # 다른 사이트
        (('로그인: www.lotteon.com.evil.example (buyer01)', True),),
    ],
)
def test_lotteon_login_account_binding_mismatch_stops(reg, monkeypatch, steps):
    b, calls = lotte_agent(reg, monkeypatch, states=[SIGNED_OUT, SIGNED_IN], steps=steps)
    with pytest.raises(AgentFailure) as e:
        b._login_as(LOTTE_ACCOUNT)
    assert '계정·사이트 대조 불가' in e.value.reason
    assert names(calls).count('login') == 1


def test_lotteon_login_not_confirmed_after_submit_stops(reg, monkeypatch):
    b, calls = lotte_agent(reg, monkeypatch, states=[SIGNED_OUT, SIGNED_OUT, SIGNED_OUT])
    with pytest.raises(AgentFailure) as e:
        b._login_as(LOTTE_ACCOUNT)
    assert '로그인 뒤 주문 프로필 로그인 미확인' in e.value.reason
    assert names(calls).count('login') == 1
    with pytest.raises(AgentFailure):
        b._login_as(LOTTE_ACCOUNT)
    assert names(calls).count('login') == 1


def test_lotteon_already_signed_in_answer_still_reverified(reg, monkeypatch):
    b, calls = lotte_agent(
        reg, monkeypatch, states=[SIGNED_OUT, {'signed_in': False, 'state': 'unknown'}],
        login='already signed in (로그아웃)',
    )
    with pytest.raises(AgentFailure) as e:
        b._login_as(LOTTE_ACCOUNT)
    assert '로그인 미확인' in e.value.reason


def page(text: str) -> httpx.Response:
    return httpx.Response(200, json={'ok': True, 'result': text, 'steps': []})


def mock_fill_secret(result: str = 'ok: filled identity.phone'):
    """앱 fill_secret — 번호는 앱이 키마스터에서 채우고 우리에게는 결과 문구만 온다."""
    return respx.post(f'{URL}/tool/fill_secret').mock(return_value=page(result))


def route_run_script(responses: dict[str, object]) -> object:
    """저장 스크립트 이름(run_script 의 args.name)별로 다른 JSON 을 돌려주는 respx 핸들러.

    respx 는 URL 로만 매칭해서 같은 /tool/run_script 로 스냅샷·배송지 호출이 모두 들어온다 —
    본문의 스크립트 이름으로 직접 분기한다.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        name = body.get('args', {}).get('name')
        if name not in responses and str(name).endswith('_confirm_shipping'):
            # 확정 스크립트는 표본에 없어도 받은 인자를 되읽기로 메아리친다
            args = json.loads(body['args'].get('args') or '{}')
            return page(json.dumps({'ok': True, **args}, ensure_ascii=False))
        if name not in responses and str(name).endswith('_payment_quotes'):
            # 결제수단 견적은 표본에 없으면 "견적 없음" — 스냅샷 원가로 진행한다
            return page('{"quotes": []}')
        if name not in responses and str(name).endswith('_normal_price'):
            return page('{"normal_price": 150000}')  # 정가 표본
        if name not in responses and str(name).endswith('_select_shipping'):
            return page('{"ok": false, "found": false, "note": "목록에 맞는 배송지 없음"}')
        if name not in responses and str(name).endswith('_order_prep'):
            return page('{"ok": true, "points_balance": 220, "points_used": 0, "prepay": true}')
        if name not in responses:
            raise AssertionError(f'예상치 못한 run_script 호출: {name}')
        return page(json.dumps(responses[name], ensure_ascii=False))

    return handler


def mock_accounts(*labels: str, locked: bool = False, login: str = 'already signed in (logout)'):
    """주문 계정이 없는 주문의 계정 경로 — 기본 탭 열기·계정 목록·계정별 로그인을 mock 한다.

    list_accounts 는 앱처럼 풀린 금고면 배열을, 잠겼으면 {vaultLocked, accounts} 를 돌려준다.
    """
    accounts = [
        {
            'label': x,
            'username': 'a***',
            'types': ['login'],
            'payments': ['site', 'musinsapay', 'naver'],
            'tags': [],
        }
        for x in labels or ('acc1',)
    ]
    body = {'vaultLocked': True, 'accounts': accounts} if locked else accounts
    respx.post(f'{URL}/tool/new_tab').mock(return_value=page('ok: tab t9'))
    respx.post(f'{URL}/tool/wait').mock(return_value=page('ok'))
    respx.post(f'{URL}/tool/login').mock(return_value=page(login))
    return respx.post(f'{URL}/tool/list_accounts').mock(
        return_value=page(json.dumps(body, ensure_ascii=False))
    )


@respx.mock
def test_정상이면_계정_카드_원가_배송지를_돌려준다(reg):
    respx.post(f'{URL}/tool/run_script').mock(
        side_effect=route_run_script(
            {
                'musinsa_product_snapshot': SNAPSHOT_OK,
                'musinsa_set_shipping': SHIPPING_ECHO,  # 그대로 반영됐다고 메아리쳐 준다
            }
        )
    )
    respx.post(f'{URL}/tool/get_page').mock(return_value=page('결제수단 선택'))
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    mock_accounts()
    mock_fill_secret()
    out = agent(reg, lambda p, m: m(choice='260', reason='주문 사이즈와 일치'))(assignment(reg))
    assert out.status == 'ok'
    assert out.payload['card'] == '현대'
    assert out.payload['cost'] == 89000
    assert out.payload['shipping_set'] is True
    assert out.reason  # 근거가 반드시 있다
    assert [e.label for e in out.evidence]


@respx.mock
def test_배송지_원문은_결과_어디에도_남지_않는다(reg):
    respx.post(f'{URL}/tool/run_script').mock(
        side_effect=route_run_script(
            {'musinsa_product_snapshot': SNAPSHOT_OK, 'musinsa_set_shipping': SHIPPING_ECHO}
        )
    )
    respx.post(f'{URL}/tool/get_page').mock(return_value=page('결제수단 선택'))
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    mock_accounts()
    mock_fill_secret()
    out = agent(reg, lambda p, m: m(choice='260', reason='주문 사이즈와 일치'))(assignment(reg))
    dumped = json.dumps(out.model_dump(mode='json'), ensure_ascii=False)
    assert find_leaks(dumped) == []
    assert SHIPPING['name'] not in dumped
    assert SHIPPING['phone'].replace('-', '') not in dumped.replace('-', '')


@respx.mock
def test_옵션을_못_읽었으면_품절이_아니라_확인으로_넘긴다(reg):
    """선택지가 비었고 품절 표시도 없으면 스크립트가 못 읽은 것 — 재고X 로 자르지 않는다(실기 2026-09-28)."""
    respx.post(f'{URL}/tool/run_script').mock(
        return_value=page('{"options":[],"coupons":{},"methods":["현대"],"cost":0,"margin_pct":0}')
    )
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    mock_accounts()
    out = agent(reg, lambda p, m: m(choice='260', reason='x'))(assignment(reg))
    assert (out.status, out.fail_reason) == ('needs_ai', FailReason.UNKNOWN)
    assert '품절 미확인' in out.reason


@respx.mock
def test_상품_전체_품절_표시면_확정_품절이다(reg):
    respx.post(f'{URL}/tool/run_script').mock(
        return_value=page(
            '{"options":[],"sold_out":true,"coupons":{},"methods":["현대"],"cost":0,"margin_pct":0}'
        )
    )
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    mock_accounts()
    out = agent(reg, lambda p, m: m(choice='260', reason='x'))(assignment(reg))
    assert (out.status, out.fail_reason) == ('fail', FailReason.OUT_OF_STOCK)
    assert '확정 품절' in out.reason


@respx.mock
def test_이미_구매한_흔적이_있으면_중복으로_거절한다(reg):
    dup = {**SNAPSHOT_OK, 'already_ordered': True}
    respx.post(f'{URL}/tool/run_script').mock(
        return_value=page(json.dumps(dup, ensure_ascii=False))
    )
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    mock_accounts()
    out = agent(reg, lambda p, m: m(choice='260', reason='x'))(assignment(reg))
    assert (out.status, out.fail_reason) == ('fail', FailReason.DUPLICATE)


@respx.mock
def test_중복_흔적의_소싱번호가_이미_다른_삼바_주문에_기입돼_있으면_중복이_아니다(reg):
    """실기 2026-10-04 ABC 반스 265: 아침에 다른 고객 주문으로 산 기록을 보고 새 주문을 중복으로 멈췄다."""
    dup = {**SNAPSHOT_OK, 'already_ordered': True, 'existing_order_no': '2026100483623'}
    respx.post(f'{URL}/tool/run_script').mock(
        side_effect=route_run_script(
            {'musinsa_product_snapshot': dup, 'musinsa_set_shipping': SHIPPING_ECHO}
        )
    )
    respx.post(f'{URL}/tool/get_page').mock(return_value=page('결제수단 선택'))
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    mock_accounts()
    mock_fill_secret()
    mus = agent(reg, lambda p, m: m(choice='260', reason='x'))
    mus.known_sourcing_numbers = lambda: {'2026100483623'}
    out = mus(assignment(reg))
    assert out.status == 'ok', out.reason
    assert any(e.label == '중복 확인' for e in out.evidence)
    # 모르는 번호면 전처럼 중복으로 거절한다
    mus2 = agent(reg, lambda p, m: m(choice='260', reason='x'))
    mus2.known_sourcing_numbers = lambda: {'다른번호'}
    out2 = mus2(assignment(reg))
    assert (out2.status, out2.fail_reason) == ('fail', FailReason.DUPLICATE)


@pytest.mark.parametrize('locked', [True, False])
@respx.mock
def test_금고가_잠겼거나_계정이_없으면_사람에게_넘긴다(generic_musinsa, reg, locked):
    snap = respx.post(f'{URL}/tool/run_script')
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    if locked:
        mock_accounts('A', 'B', locked=True)
    else:
        mock_accounts()
        respx.post(f'{URL}/tool/list_accounts').mock(return_value=page('[]'))
        respx.post(f'{URL}/tool/list_tabs').mock(return_value=page('[]'))
    out = agent(reg, lambda p, m: m(choice='260', reason='x'))(assignment(reg))
    assert (out.status, out.fail_reason) == ('needs_ai', FailReason.PERMISSION_DENIED)
    assert '소싱처 계정 없음/금고 잠김: MUSINSA' in out.reason
    assert not snap.called


@respx.mock
def test_계정_목록이_한_번_비어_와도_탭을_앞에_세우고_다시_읽는다(reg):
    """실기 2026-12-15 21315238989113299: 새 탭이 덜 떠 list_accounts 가 한 번 비어 오면 '계정 없음'으로 멈췄다."""
    good = json.dumps([{'label': 'acc1', 'payments': ['site']}], ensure_ascii=False)
    mismatch = json.dumps({'accounts': [], 'note': 'host unknown'})
    route = respx.post(f'{URL}/tool/list_accounts').mock(
        side_effect=[page(mismatch), page(good)]
    )
    respx.post(f'{URL}/tool/wait').mock(return_value=page('ok'))
    respx.post(f'{URL}/tool/list_tabs').mock(
        return_value=page(json.dumps([{'id': 't1', 'url': 'https://www.musinsa.com/'}]))
    )
    switch = respx.post(f'{URL}/tool/switch_tab').mock(return_value=page('ok'))
    mus = agent(reg, lambda p, m: m(choice='260', reason='x'))
    raw = mus._list_accounts_retry('www.musinsa.com')
    assert route.call_count == 2
    assert switch.called
    assert 'acc1' in raw
    # 금고 잠김은 일시 오류가 아니라 다시 묻지 않는다
    before = route.call_count
    route.mock(return_value=page(json.dumps({'vaultLocked': True, 'accounts': []})))
    mus._list_accounts_retry('www.musinsa.com')
    assert route.call_count == before + 1


@respx.mock
def test_배송지를_못_받으면_사람에게_넘긴다(reg):
    no_shipping = {**SNAPSHOT_OK, 'shipping': {}}
    respx.post(f'{URL}/tool/run_script').mock(
        side_effect=route_run_script(
            {'musinsa_product_snapshot': no_shipping, 'samba_order_shipping': {}}
        )
    )
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    mock_accounts()
    out = agent(reg, lambda p, m: m(choice='260', reason='x'))(assignment(reg))
    assert (out.status, out.fail_reason) == ('needs_ai', FailReason.UNKNOWN)
    assert '홍길동' not in out.reason
    assert find_leaks(out.reason) == []


@respx.mock
def test_배송지_입력_검증이_어긋나면_사람에게_넘긴다(reg):
    # 반영 확인 응답이 요청과 다르다(주소가 빠졌다) — 마스킹 비교에서 어긋난다
    bad_echo = {**SHIPPING_ECHO, 'address': ''}
    respx.post(f'{URL}/tool/run_script').mock(
        side_effect=route_run_script(
            {'musinsa_product_snapshot': SNAPSHOT_OK, 'musinsa_set_shipping': bad_echo}
        )
    )
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    mock_accounts()
    out = agent(reg, lambda p, m: m(choice='260', reason='x'))(assignment(reg))
    assert (out.status, out.fail_reason) == ('needs_ai', FailReason.UNKNOWN)


@respx.mock
def test_지시받은_카드가_없으면_거절한다(reg):
    no_card = {**SNAPSHOT_OK, 'methods': ['신한']}
    respx.post(f'{URL}/tool/run_script').mock(
        side_effect=route_run_script(
            {'musinsa_product_snapshot': no_card, 'musinsa_set_shipping': SHIPPING_ECHO}
        )
    )
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    mock_accounts()
    mock_fill_secret()
    out = agent(reg, lambda p, m: m(choice='260', reason='x'))(assignment(reg))
    assert (out.status, out.fail_reason) == ('fail', FailReason.CARD_MISSING)


@respx.mock
def test_캡차가_뜨면_사람에게_넘긴다(reg):
    respx.post(f'{URL}/tool/run_script').mock(return_value=page('needs_user: 캡차 확인 필요'))
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    mock_accounts()
    out = agent(reg, lambda p, m: m(choice='260', reason='x'))(assignment(reg))
    assert (out.status, out.fail_reason) == ('needs_ai', FailReason.CAPTCHA)


@respx.mock
def test_결제_도구는_부르지도_못한다(reg):
    route = respx.post(f'{URL}/tool/phone_approve_payment')
    respx.post(f'{URL}/tool/run_script').mock(
        side_effect=route_run_script(
            {'musinsa_product_snapshot': SNAPSHOT_OK, 'musinsa_set_shipping': SHIPPING_ECHO}
        )
    )
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    mock_accounts()
    mock_fill_secret()
    agent(reg, lambda p, m: m(choice='260', reason='x'))(assignment(reg))
    assert not route.called


@respx.mock
def test_dry_run이면_부수효과_도구를_아예_부르지_않는다(reg):
    route = respx.post(f'{URL}/tool/phone_tap')
    b = agent(reg, lambda p, m: m(choice='260', reason='x'))
    b._dry_run = True
    with pytest.raises(AgentFailure) as e:
        b.tool('phone_tap', x=1, y=1)
    assert (e.value.status, e.value.fail_reason) == ('fail', FailReason.PERMISSION_DENIED)
    assert not route.called


@respx.mock
def test_dry_run이_아니면_부수효과_도구_호출은_막지_않는다(reg):
    route = respx.post(f'{URL}/tool/save_script').mock(return_value=page('ok'))
    b = agent(reg, lambda p, m: m(choice='260', reason='x'))
    b._dry_run = False
    b.tool('save_script', name='x', args='{}')
    assert route.called


def _login_mocks(*login_results: str):
    """로그인 확인 경로의 도구 3개를 mock 한다. login 은 호출 순서대로 답한다."""
    respx.post(f'{URL}/tool/new_tab').mock(return_value=page('ok: tab t9'))
    respx.post(f'{URL}/tool/wait').mock(return_value=page('ok'))
    results = list(login_results)
    return respx.post(f'{URL}/tool/login').mock(
        side_effect=lambda _req: page(results.pop(0) if len(results) > 1 else results[0])
    )


ORDER_WITH_ACCOUNT = ORDER.model_copy(update={'account': 'buyer01'})


def assignment_with_account(reg) -> Assignment:
    # 계정 하나로 사는 것은 작업 옵션(account)으로 사람이 정했을 때뿐이다 — 주문계정만으로는 고르지 않는다
    base = assignment(reg)
    return base.model_copy(
        update={'order': ORDER_WITH_ACCOUNT, 'options': {**base.options, 'account': 'buyer01'}}
    )


@respx.mock
def test_소싱_계정이_있으면_스냅샷_전에_로그인한다(generic_musinsa, reg):
    login = _login_mocks(
        'submitted: check the page for success or captcha/2FA', 'already signed in (logout)'
    )
    respx.post(f'{URL}/tool/run_script').mock(
        side_effect=route_run_script(
            {'musinsa_product_snapshot': SNAPSHOT_OK, 'musinsa_set_shipping': SHIPPING_ECHO}
        )
    )
    respx.post(f'{URL}/tool/get_page').mock(return_value=page('결제수단 선택'))
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    mock_fill_secret()
    out = agent(reg, lambda p, m: m(choice='260', reason='일치'))(assignment_with_account(reg))
    assert out.status == 'ok'
    assert login.call_count == 2  # 제출 뒤 한 번 더 불러 로그인됐는지 확인한다
    assert json.loads(login.calls[0].request.content)['args'] == {'accountLabel': 'buyer01'}
    # 계정 이름의 프로필로 탭을 열었다
    new_tab = next(c for c in respx.calls if c.request.url.path.endswith('/new_tab'))
    assert json.loads(new_tab.request.content)['args']['profile'] == 'buyer01'
    assert any('로그인 완료' in e.detail for e in out.evidence)


@respx.mock
def test_이미_로그인돼_있으면_바로_진행한다(generic_musinsa, reg):
    login = _login_mocks('already signed in (logout)')
    respx.post(f'{URL}/tool/run_script').mock(
        side_effect=route_run_script(
            {'musinsa_product_snapshot': SNAPSHOT_OK, 'musinsa_set_shipping': SHIPPING_ECHO}
        )
    )
    respx.post(f'{URL}/tool/get_page').mock(return_value=page('결제수단 선택'))
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    mock_fill_secret()
    out = agent(reg, lambda p, m: m(choice='260', reason='일치'))(assignment_with_account(reg))
    assert out.status == 'ok'
    assert login.call_count == 1


@respx.mock
def test_저장된_계정이_없으면_사람에게_넘긴다(generic_musinsa, reg):
    _login_mocks('account not found: use list_accounts')
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    out = agent(reg, lambda p, m: m(choice='260', reason='일치'))(assignment_with_account(reg))
    assert out.status == 'needs_ai'
    assert out.fail_reason is FailReason.PERMISSION_DENIED
    assert '로그인 실패' in out.reason


@respx.mock
def test_스냅샷의_계정이_주문_계정과_다르면_사람에게_넘긴다(generic_musinsa, reg):
    _login_mocks('already signed in (logout)')
    other = {**SNAPSHOT_OK, 'account': 'buyer02'}
    respx.post(f'{URL}/tool/run_script').mock(
        side_effect=route_run_script({'musinsa_product_snapshot': other})
    )
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    out = agent(reg, lambda p, m: m(choice='260', reason='일치'))(assignment_with_account(reg))
    assert out.status == 'needs_ai'
    assert out.fail_reason is FailReason.PERMISSION_DENIED
    assert 'buyer02' in out.reason


@respx.mock
def test_실패해도_그때까지의_근거는_결과에_남는다(reg):
    # 실기: 실패 사유만 남고 옵션 목록 등 근거가 비어 진단이 막혔다
    respx.post(f'{URL}/tool/run_script').mock(
        side_effect=route_run_script(
            {
                'musinsa_product_snapshot': {**SNAPSHOT_OK, 'methods': ['신한']},
                'musinsa_set_shipping': SHIPPING_ECHO,
            }
        )
    )
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    mock_accounts()
    mock_fill_secret()
    out = agent(reg, lambda p, m: m(choice='260', reason='일치'))(assignment(reg))
    assert out.status == 'fail'
    labels = [e.label for e in out.evidence]
    assert {'계정 선택', '옵션 목록', '옵션 선택', '배송지'} <= set(labels)


def test_스냅샷_인자는_상품_ID와_사이즈를_우선한다():
    """실기: 판매 상품명을 ABC마트 검색어로 써서 검색 결과 페이지에서 '품절'로 오판했다."""
    abc = OrderRef(
        order_no='A1',
        source='ABC마트',
        seller='신세계몰',
        sku='매장정품 코르테즈 [265]',
        qty=1,
        option='265',
        product_url='https://abcmart.a-rt.com/product/new?prdtNo=1010118346',
    )
    assert json.loads(snapshot_args('buyer.abc', abc)) == {
        'sku': '1010118346',
        'qty': 1,
        'size': '265',
    }
    # ID 규칙이 없는 소싱처는 URL 그대로, URL 도 없으면 판매 상품명
    musinsa = abc.model_copy(update={'product_url': 'https://www.musinsa.com/products/1'})
    assert (
        json.loads(snapshot_args('buyer.musinsa', musinsa))['sku']
        == 'https://www.musinsa.com/products/1'
    )
    plain = abc.model_copy(update={'product_url': None, 'option': None})
    assert json.loads(snapshot_args('buyer.abc', plain)) == {
        'sku': '매장정품 코르테즈 [265]',
        'qty': 1,
    }
    with_account = abc.model_copy(update={'account': 'buyer01'})
    with_acc = json.loads(snapshot_args('buyer.abc', with_account))
    assert with_acc['account'] == 'buyer01' and with_acc['profile'] == 'buyer01'


def test_스냅샷_인자는_따옴표가_있어도_JSON_이다():
    order = OrderRef(order_no='A1', source='무신사', seller='포이즌', sku='SKU "A"', qty=2)
    assert json.loads(snapshot_args('buyer.musinsa', order)) == {'sku': 'SKU "A"', 'qty': 2}


# ---- 삼바웨이브 배송지 공급자 · 표시 이름 계정(Task C) · 전화는 신원정보(P2) ----

WAVE_BASE = 'https://wave.test'
WAVE_API = f'{WAVE_BASE}/api/v1/internal/harness'
# 삼바웨이브 상세 응답 — 고객 전화번호가 실려 와도 하네스는 버린다
CUSTOMER = {
    'name': '홍길동',
    'phone': '010-1234-5678',
    'address': '서울특별시 강남구 테헤란로 1',
    'address_detail': '2층',
    'postal_code': '06234',
}


def wave_client():
    from samba_agent.wave.client import WaveClient

    return WaveClient(WAVE_BASE, 'test-token', 'tenant-1')


def shipping_provider():
    from samba_agent.agents.factory import _shipping_provider

    return _shipping_provider(wave_client())


def buyer_with_wave(reg, decide):
    a = agent(reg, decide)
    a.set_shipping_provider(shipping_provider())
    return a


def _recording_handler(snapshot_name, applied, echo_extra=None, snapshot=None):
    """스냅샷은 표본을, 배송지 스크립트는 받은 인자(+전화 칸 번호)를 메아리친다."""
    extra = {'phone_field_id': 42} if echo_extra is None else echo_extra

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body['args']['name'] == snapshot_name:
            snap = dict(snapshot or SNAPSHOT_OK)
            if snapshot_name.startswith('abc_'):
                # ABC마트·그랜드스테이지는 네이버페이로만 결제한다(sources.yaml pay_provider)
                snap['methods'] = [*snap.get('methods', []), '네이버페이']
            return page(json.dumps(snap, ensure_ascii=False))
        if body['args']['name'].endswith('_payment_quotes'):
            return page('{"quotes": []}')  # 견적 없음 — 스냅샷 원가로 진행
        if body['args']['name'].endswith('_normal_price'):
            return page('{"normal_price": 150000}')
        if body['args']['name'].endswith('_select_shipping'):
            return page('{"ok": false, "found": false, "note": "목록에 맞는 배송지 없음"}')
        if body['args']['name'].endswith('_order_prep'):
            return page('{"ok": true, "points_balance": 220, "points_used": 0, "prepay": true}')
        args = json.loads(body['args']['args'])
        if body['args']['name'].endswith('_confirm_shipping'):
            # 확정 스크립트 — 폼을 저장한 뒤 주문서에서 되읽은 값을 그대로 메아리친다
            return page(json.dumps({'ok': True, **args}, ensure_ascii=False))
        applied.update(args)
        return page(json.dumps({**applied, **extra}, ensure_ascii=False))

    return handler


def _wave_direct():
    return respx.get(f'{WAVE_API}/orders/A1').mock(
        return_value=httpx.Response(
            200, json={'order_number': 'A1', 'order_type': 'direct', 'shipping': CUSTOMER}
        )
    )


@respx.mock
def test_삼바웨이브가_있으면_배송지는_거기서_받는다(reg):
    """직배 — 스냅샷에 실린 값보다 삼바웨이브 상세의 고객 이름·주소가 우선한다."""
    _wave_direct()
    applied: dict[str, object] = {}
    respx.post(f'{URL}/tool/run_script').mock(
        side_effect=_recording_handler('musinsa_product_snapshot', applied)
    )
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    mock_accounts()
    mock_fill_secret()
    out = buyer_with_wave(reg, lambda p, m: m(choice='260', reason='일치'))(assignment(reg))
    assert out.status == 'ok'
    assert applied['address'] == CUSTOMER['address']
    assert applied['postal_code'] == '06234' and applied['address_detail'] == '2층'
    dumped = json.dumps(out.model_dump(mode='json'), ensure_ascii=False)
    assert find_leaks(dumped) == []
    assert CUSTOMER['address'] not in dumped


@respx.mock
def test_삼바웨이브_배송지_조회가_실패하면_그_사유로_실패한다(reg):
    respx.get(f'{WAVE_API}/orders/A1').mock(return_value=httpx.Response(403, json={'detail': 'x'}))
    respx.post(f'{URL}/tool/run_script').mock(
        side_effect=route_run_script({'musinsa_product_snapshot': SNAPSHOT_OK})
    )
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    mock_accounts()
    out = buyer_with_wave(reg, lambda p, m: m(choice='260', reason='일치'))(assignment(reg))
    assert (out.status, out.fail_reason) == ('fail', FailReason.PERMISSION_DENIED)


@respx.mock
def test_스냅샷이_표시_이름을_돌려주면_대조를_건너뛴다(generic_musinsa, reg):
    """실기: 사이트가 로그인 아이디 대신 한글 별명(김사무1)을 돌려준다 — 불일치로 보지 않는다."""
    snap = {**SNAPSHOT_OK, 'account': '김사무1'}
    respx.post(f'{URL}/tool/run_script').mock(
        side_effect=route_run_script(
            {'musinsa_product_snapshot': snap, 'musinsa_set_shipping': SHIPPING_ECHO}
        )
    )
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    mock_fill_secret()
    respx.post(f'{URL}/tool/new_tab').mock(return_value=page('ok'))
    respx.post(f'{URL}/tool/wait').mock(return_value=page('ok'))
    respx.post(f'{URL}/tool/login').mock(return_value=page('already signed in'))
    a = assignment_with_account(reg)
    out = agent(reg, lambda p, m: m(choice='260', reason='일치'))(a)
    assert out.status == 'ok'
    assert any('표시 이름이라 대조 불가' in e.detail for e in out.evidence)


@respx.mock
def test_스냅샷이_다른_아이디를_돌려주면_사람에게_넘긴다(generic_musinsa, reg):
    snap = {**SNAPSHOT_OK, 'account': 'someone_else'}
    respx.post(f'{URL}/tool/run_script').mock(
        side_effect=route_run_script({'musinsa_product_snapshot': snap})
    )
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    respx.post(f'{URL}/tool/new_tab').mock(return_value=page('ok'))
    respx.post(f'{URL}/tool/wait').mock(return_value=page('ok'))
    respx.post(f'{URL}/tool/login').mock(return_value=page('already signed in'))
    a = assignment_with_account(reg)
    out = agent(reg, lambda p, m: m(choice='260', reason='일치'))(a)
    assert (out.status, out.fail_reason) == ('needs_ai', FailReason.PERMISSION_DENIED)


@respx.mock
def test_고객_전화번호는_어디에도_입력하지_않는다(reg):
    # 사용자 결정(2026-09-23): 전화 칸은 앱이 키마스터 신원정보로 채운다 — 하네스는 번호를 보지 않는다
    _wave_direct()
    applied: dict[str, object] = {}
    respx.post(f'{URL}/tool/run_script').mock(
        side_effect=_recording_handler(
            'musinsa_product_snapshot', applied, echo_extra={'phone_field_id': 7}
        )
    )
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    mock_accounts()
    fill = mock_fill_secret()
    out = buyer_with_wave(reg, lambda p, m: m(choice='260', reason='일치'))(assignment(reg))
    assert out.status == 'ok'
    assert 'phone' not in applied  # 스크립트 인자에 phone 키 자체가 없다
    assert applied['name'] == CUSTOMER['name']
    assert json.loads(fill.calls[0].request.content)['args'] == {
        'elementId': 7,
        'itemType': 'identity',
        'field': 'identity.phone',
    }
    # 어떤 도구 호출에도 고객 번호가 실리지 않았다
    for call in respx.calls:
        if call.request.content:
            assert '5678' not in call.request.content.decode('utf-8')
    assert any(e.label == '배송 연락처' for e in out.evidence)


@respx.mock
def test_스크립트가_알린_전화_형식대로_채운다(reg):
    # 슈마커: 010 은 고르는 칸, 나머지 8자리가 한 칸 — 스크립트가 phone_formats 로 알린다(2026-09-26)
    _wave_direct()
    applied: dict[str, object] = {}
    respx.post(f'{URL}/tool/run_script').mock(
        side_effect=_recording_handler(
            'musinsa_product_snapshot',
            applied,
            echo_extra={'phone_field_ids': [9], 'phone_formats': ['phone-rest']},
        )
    )
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    mock_accounts()
    fill = mock_fill_secret()
    out = buyer_with_wave(reg, lambda p, m: m(choice='260', reason='일치'))(assignment(reg))
    assert out.status == 'ok'
    assert json.loads(fill.calls[0].request.content)['args'] == {
        'elementId': 9,
        'itemType': 'identity',
        'field': 'identity.phone',
        'format': 'phone-rest',
    }


@respx.mock
def test_모르는_전화_형식은_무시하고_기본대로_채운다(reg):
    _wave_direct()
    applied: dict[str, object] = {}
    respx.post(f'{URL}/tool/run_script').mock(
        side_effect=_recording_handler(
            'musinsa_product_snapshot',
            applied,
            echo_extra={'phone_field_ids': [9], 'phone_formats': ['whatever']},
        )
    )
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    mock_accounts()
    fill = mock_fill_secret()
    out = buyer_with_wave(reg, lambda p, m: m(choice='260', reason='일치'))(assignment(reg))
    assert out.status == 'ok'
    assert 'format' not in json.loads(fill.calls[0].request.content)['args']


@respx.mock
def test_스냅샷에_실린_전화번호도_배송지_스크립트에_넘기지_않는다(reg):
    applied: dict[str, object] = {}
    respx.post(f'{URL}/tool/run_script').mock(
        side_effect=_recording_handler('musinsa_product_snapshot', applied)
    )
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    mock_accounts()
    mock_fill_secret()
    out = agent(reg, lambda p, m: m(choice='260', reason='일치'))(assignment(reg))
    assert out.status == 'ok'
    assert 'phone' not in applied and applied['name'] == SHIPPING['name']


@pytest.mark.parametrize(
    ('echo_extra', 'fill_result', 'want'),
    [
        ({}, None, '전화 칸을 찾지 못함'),
        ({'phone_field_id': 42}, 'not found: identity.phone', '배송 연락처 입력 실패'),
        ({'phone_field_id': 42}, 'refused: vault-locked', '배송 연락처 입력 실패'),
    ],
)
@respx.mock
def test_전화_칸을_채우지_못하면_사람에게_넘긴다(reg, echo_extra, fill_result, want):
    applied: dict[str, object] = {}
    respx.post(f'{URL}/tool/run_script').mock(
        side_effect=_recording_handler('musinsa_product_snapshot', applied, echo_extra=echo_extra)
    )
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    mock_accounts()
    fill = mock_fill_secret(fill_result or 'ok')
    out = agent(reg, lambda p, m: m(choice='260', reason='일치'))(assignment(reg))
    assert out.status == 'needs_ai'
    assert want in out.reason
    assert fill.called is (fill_result is not None)


@respx.mock
def test_dry_run에서도_배송_연락처_입력은_막지_않는다(reg):
    b = agent(reg, lambda p, m: m(choice='260', reason='x'))
    b._dry_run = True
    route = mock_fill_secret()
    b.tool('fill_secret', elementId=1, itemType='identity', field='identity.phone')
    assert route.called


@respx.mock
def test_이메일형_계정의_배송_연락처는_키마스터_라벨을_지정해_채운다(reg):
    # 29CM 계정 라벨은 'id@도메인' 인데 탭 프로필은 아이디만(profile_of)이라, 라벨 없이 부르면 앱이 계정을 못 골랐다
    # (실기 2026-12-14 20261213104172346: 'account not found: use list_accounts')
    b = agent(reg, lambda p, m: m(choice='260', reason='x'))
    fill = mock_fill_secret()
    b._fill_phone({'phone_field_ids': [1, 2, 3]}, 'buyer@example.com')
    sent = [json.loads(c.request.content)['args'] for c in fill.calls]
    assert [x.get('accountLabel') for x in sent] == ['buyer@example.com'] * 3


@respx.mock
def test_아이디형_계정의_배송_연락처는_라벨을_넘기지_않는다(reg):
    b = agent(reg, lambda p, m: m(choice='260', reason='x'))
    fill = mock_fill_secret()
    b._fill_phone({'phone_field_id': 1}, 'buyer01')
    assert 'accountLabel' not in json.loads(fill.calls[0].request.content)['args']


def _abc_agent(reg):
    spec = reg['buyer.abc']
    abc = BuyerAgent(
        spec,
        BridgeClient(URL, 'a' * 64, allowed=spec.tools, busy_wait_s=0.0),
        lambda p, m: m(choice='260', reason='일치'),
    )
    abc.set_shipping_provider(shipping_provider())
    return abc, spec


def _abc_assignment(reg, spec):
    order = ORDER.model_copy(update={'source': 'ABCmart', 'order_type': 'direct'})
    return assignment(reg).model_copy(update={'order': order, 'allowed_tools': spec.tools})


@respx.mock
def test_ABC마트는_항상_까대기로_기본_배송지를_유지한다(reg):
    # 플레이북 §4: 까대기면 계정 기본 배송지(사무실)를 유지하고 수정하지 않는다
    wave = respx.get(f'{WAVE_API}/orders/A1')
    abc, spec = _abc_agent(reg)
    applied: dict[str, object] = {}
    respx.post(f'{URL}/tool/run_script').mock(
        side_effect=_recording_handler(
            'abc_product_snapshot',
            applied,
            # 까대기 계정의 기본 배송지 = 경주 사무실
            snapshot={
                **SNAPSHOT_OK,
                'shipping': {
                    **SHIPPING,
                    'name': '김사무',
                    'address': '경북 가상시 사무실길 58, 1층 102호',
                },
            },
        )
    )
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    mock_accounts()
    fill = respx.post(f'{URL}/tool/fill_secret')
    out = abc(_abc_assignment(reg, spec))
    assert out.status == 'ok'
    assert applied == {}  # 배송지 스크립트를 부르지 않았다
    assert not wave.called and not fill.called
    assert any(e.detail == '사무실 수령(기본 배송지 유지)' for e in out.evidence)
    # 까대기는 사무실 도로명이 결제 직전 대조 열쇠다(기본 배송지 유지 경로도 열쇠를 만든다)
    assert out.payload.get('ship_key') == road_key(OFFICE_SHIPPING['address'])
    assert out.payload.get('ship_districts') == sorted(address_districts(OFFICE_SHIPPING['address']))


@respx.mock
def test_까대기_주문서에_기본_배송지가_없으면_사무실_주소를_넣는다(reg):
    # poizon-sourcing 스킬: 사무실 주소가 등록돼 있지 않을 때만 사무실 주소를 주문 배송지로 쓴다(기본 배송지는 안 바꿈)
    abc, spec = _abc_agent(reg)
    snap = {
        **SNAPSHOT_OK,
        'methods': [*SNAPSHOT_OK['methods'], '네이버페이'],  # ABC마트는 네이버페이로만 결제
        'shipping': {'name': '', 'address': ''},
    }
    applied: dict[str, object] = {}
    respx.post(f'{URL}/tool/run_script').mock(
        side_effect=_recording_handler('abc_product_snapshot', applied, snapshot=snap)
    )
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    mock_accounts()
    mock_fill_secret()
    out = abc(_abc_assignment(reg, spec))
    assert out.status == 'ok', out.reason
    assert applied['name'] == '김사무' and '사무실길 58' in str(applied['address'])
    assert any('사무실 주소를 새로 넣는다' in e.detail for e in out.evidence)


@pytest.mark.parametrize(
    ('page_text', 'keeps_default'),
    [
        ('배송지 받는 분 김사무 경북 가상시 사무실길 58 1층 102호', True),
        # 주소는 사무실이어도 수령인이 다르면 사무실 배송지가 아니다(실기: 김가명)
        ('배송지 받는 분 김가명 경북 가상시 사무실길 58 1층 102호', False),
        # 호수가 다르면 사무실이 아니다(실기 29CM: 김가명 1층 101호) — 다른 곳의 김사무와 합쳐 보지 않는다
        ('주문자 김사무 배송지 김가명 / 김가명 경북 가상시 사무실길 58 1층 101호', False),
        ('배송지 등록된 배송지가 없습니다 배송지를 추가해 주세요', False),
        ('결제수단 선택', False),
    ],
)
@respx.mock
def test_스냅샷에_배송지가_없으면_주문서_화면으로_확인한다(reg, page_text, keeps_default):
    """화면의 기본 배송지가 사무실이면 그대로, 아니면(없음 포함) 사무실 주소를 넣는다."""
    abc, spec = _abc_agent(reg)
    snap = {k: v for k, v in SNAPSHOT_OK.items() if k != 'shipping'}
    applied: dict[str, object] = {}
    respx.post(f'{URL}/tool/run_script').mock(
        side_effect=_recording_handler('abc_product_snapshot', applied, snapshot=snap)
    )
    respx.post(f'{URL}/tool/get_page').mock(return_value=page(page_text))
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    mock_accounts()
    mock_fill_secret()
    out = abc(_abc_assignment(reg, spec))
    assert out.status == 'ok', out.reason
    assert (applied == {}) is keeps_default


@respx.mock
def test_공급자는_까대기를_요청했는데_고객_주소가_오면_멈춘다():
    _wave_direct()
    with pytest.raises(AgentFailure) as e:
        shipping_provider()('A1', 'kkadaegi')
    assert e.value.status == 'needs_ai' and '사무실 배송지' in e.value.reason


@respx.mock
def test_공급자가_주는_배송지에는_전화번호가_없다():
    _wave_direct()
    got = shipping_provider()('A1', 'direct')
    assert 'phone' not in got
    assert got['name'] == CUSTOMER['name'] and got['postal_code'] == '06234'


@respx.mock
def test_스냅샷에_마진이_없으면_판매가로_계산한다(reg):
    # 실기: 소싱처 스냅샷은 margin_pct 를 모른다(null) → 감독자가 마진 미달로 거부했다
    snap = {**SNAPSHOT_OK, 'margin_pct': None, 'cost': 80000}
    respx.post(f'{URL}/tool/run_script').mock(
        side_effect=route_run_script(
            {'musinsa_product_snapshot': snap, 'musinsa_set_shipping': SHIPPING_ECHO}
        )
    )
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    mock_accounts()
    mock_fill_secret()
    order = ORDER.model_copy(update={'sale_price': 100000})
    out = agent(reg, lambda p, m: m(choice='260', reason='일치'))(
        assignment(reg).model_copy(update={'order': order})
    )
    assert out.status == 'ok'
    assert out.payload['margin_pct'] == 20.0
    assert any(e.label == '마진 계산' for e in out.evidence)
    assert any('정산금 미확인 근사' in e.detail for e in out.evidence)


@respx.mock
def test_정산금이_있으면_정산금_기준으로_마진을_계산한다(reg):
    # 플레이북 §3: 마진율 = (정산금 − 원가) ÷ 매출 × 100 — 스냅샷 값보다 우선한다
    snap = {**SNAPSHOT_OK, 'margin_pct': 30, 'cost': 80000, 'pay_amount': 81000}
    respx.post(f'{URL}/tool/run_script').mock(
        side_effect=route_run_script(
            {'musinsa_product_snapshot': snap, 'musinsa_set_shipping': SHIPPING_ECHO}
        )
    )
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    mock_accounts()
    mock_fill_secret()
    order = ORDER.model_copy(update={'sale_price': 100000, 'revenue': 90000})
    out = agent(reg, lambda p, m: m(choice='260', reason='일치'))(
        assignment(reg).model_copy(update={'order': order})
    )
    assert out.status == 'ok'
    assert out.payload['margin_pct'] == 10.0
    assert out.payload['paid'] == 81000
    assert not any('근사' in e.detail for e in out.evidence)


def test_포이즌_외_까대기_마진은_예상배송비만_넣고_본다(reg):
    # 실기 2026-09-26 174·181: 배송비를 빼고 +1.3~1.6% 로 보고 결제했는데 실제 −0.5% 적자
    from samba_agent.agents.buyer import margin_shipping_fee_for, shipping_fee_for

    buyer = agent(reg, lambda p, m: m(choice='260', reason='일치'))
    order = ORDER.model_copy(
        update={'sale_price': 100000, 'revenue': 81825, 'order_type': 'kkadaegi'}
    )
    fee = margin_shipping_fee_for(order, 'kkadaegi')
    assert fee == 2500
    # (81,825 − 80,114 − 2,500) ÷ 100,000 = −0.8%
    assert buyer._margin(order, 80114 + fee, 0) == -0.8
    poison = order.model_copy(update={'seller': 'poison(x)'})
    assert shipping_fee_for(poison, 'kkadaegi') == 0


def test_주문_옵션과_맞는_후보만_남긴다():
    from samba_agent.agents.buyer import matching_options

    # 실기: 230 주문에 후보가 220~270(230 없음)인데 모델이 '가장 가까운 220' 을 골랐다
    assert matching_options(['220', '225', '240', '250'], '230') == []
    assert matching_options(['220', '230', '240'], '230') == ['230']
    assert matching_options(['230(mm)', '240'], '옵션:230'.replace('옵션:', '')) == ['230(mm)']
    assert matching_options(['BLACK / 270', 'WHITE / 270'], 'BLACK / 270') == ['BLACK / 270']
    assert matching_options(['70(S)', '75(M)'], 'S') == ['70(S)']
    assert matching_options(['75(M) (품절)', '80(L)'], '75(M)') == []
    assert matching_options(['260', '265'], None) == ['260', '265']


@respx.mock
def test_주문_옵션에_맞는_후보가_없으면_모델에게_묻지_않고_품절이다(reg):
    snap = {**SNAPSHOT_OK, 'options': ['220', '240']}
    respx.post(f'{URL}/tool/run_script').mock(
        side_effect=route_run_script({'musinsa_product_snapshot': snap})
    )
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    mock_accounts()
    asked = []

    def decide(p, m):
        asked.append(p)
        return m(choice='220', reason='가장 가까움')

    order = ORDER.model_copy(update={'option': '230'})
    out = agent(reg, decide)(assignment(reg).model_copy(update={'order': order}))
    # 목록에 없는 옵션은 품절 확증이 아니다 — 재고X 로 자르지 않고 확인으로 넘긴다(실기 2026-09-28)
    assert (out.status, out.fail_reason) == ('needs_ai', FailReason.UNKNOWN)
    assert asked == []


@respx.mock
def test_주문_옵션이_품절_표시로_떠_있으면_확정_품절이다(reg):
    snap = {**SNAPSHOT_OK, 'options': ['220', '230 (품절)', '240']}
    respx.post(f'{URL}/tool/run_script').mock(
        side_effect=route_run_script({'musinsa_product_snapshot': snap})
    )
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    mock_accounts()
    order = ORDER.model_copy(update={'option': '230'})
    out = agent(reg, lambda p, m: m(choice='230', reason='x'))(
        assignment(reg).model_copy(update={'order': order})
    )
    assert (out.status, out.fail_reason) == ('fail', FailReason.OUT_OF_STOCK)
    assert '확정 품절' in out.reason


# ---- 계정 비교(사용자 지시 2026-09-23: 계정별로 싸게 살 수 있는 걸 비교하고 구매 계정을 고른다) ----


def _per_account_snapshots(by_account: dict[str, object], calls: list[str]):
    """스냅샷 스크립트는 args.account 별로 다른 견적을, 배송지 스크립트는 메아리를 준다.

    값이 문자열이면 그대로(예: 캡차 표시) 돌려준다. 스냅샷을 부른 계정 순서를 calls 에 남긴다.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        name = body['args']['name']
        args = json.loads(body['args']['args'])
        if name == 'musinsa_product_snapshot':
            calls.append(f'snapshot:{args.get("account")}')
            got = by_account[args['account']]
            return page(got if isinstance(got, str) else json.dumps(got, ensure_ascii=False))
        if name.endswith('_confirm_shipping'):
            # 확정은 calls 에 남기지 않는다(배송지 순서 단언은 set_shipping 기준)
            return page(json.dumps({'ok': True, **args}, ensure_ascii=False))
        if name.endswith('_payment_quotes'):
            # 결제수단 견적도 calls 에 남기지 않는다 — "견적 없음"이면 스냅샷 원가로 간다
            return page('{"quotes": []}')
        if name.endswith('_normal_price'):
            return page('{"normal_price": 150000}')  # 정가도 calls 에 남기지 않는다
        if name.endswith('_select_shipping'):
            return page('{"ok": false, "found": false, "note": "목록에 맞는 배송지 없음"}')
        if name.endswith('_order_prep'):
            return page('{"ok": true, "points_balance": 220, "points_used": 0, "prepay": true}')
        calls.append(f'{name}:{args.get("profile")}')
        return page(json.dumps(SHIPPING_ECHO, ensure_ascii=False))

    return handler


def _login_accounts(login_route) -> list[str]:
    return [json.loads(c.request.content)['args']['accountLabel'] for c in login_route.calls]


@respx.mock
def test_주문_계정이_지정되면_비교하지_않고_그_계정으로_산다(generic_musinsa, reg):
    listed = respx.post(f'{URL}/tool/list_accounts')
    _login_mocks('already signed in (logout)')
    calls: list[str] = []
    respx.post(f'{URL}/tool/run_script').mock(
        side_effect=_per_account_snapshots({'buyer01': SNAPSHOT_OK}, calls)
    )
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    mock_fill_secret()
    out = agent(reg, lambda p, m: m(choice='260', reason='일치'))(assignment_with_account(reg))
    assert out.status == 'ok'
    assert not listed.called
    assert calls == ['snapshot:buyer01', 'musinsa_set_shipping:buyer01']
    assert out.payload['account'] == 'buyer01'
    assert out.payload['accounts_compared'] == 1


@respx.mock
def test_두_계정이면_원가가_낮은_계정으로_산다(generic_musinsa, reg):
    listed = mock_accounts('A', 'B')
    login = respx.post(f'{URL}/tool/login').mock(return_value=page('already signed in'))
    calls: list[str] = []
    respx.post(f'{URL}/tool/run_script').mock(
        side_effect=_per_account_snapshots(
            {'A': {**SNAPSHOT_OK, 'cost': 90000}, 'B': {**SNAPSHOT_OK, 'cost': 80000}}, calls
        )
    )
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    mock_fill_secret()
    out = agent(reg, lambda p, m: m(choice='260', reason='일치'))(assignment(reg))
    assert out.status == 'ok'
    # 계정 목록은 소싱처 호스트로 묻는다(앱은 현재 탭 호스트만 답한다)
    assert json.loads(listed.calls[0].request.content)['args'] == {'host': 'musinsa.com'}
    # B 가 마지막 견적이라 다시 만들 필요 없이 그 주문서로 이어 간다
    assert _login_accounts(login) == ['A', 'B']
    assert calls == ['snapshot:A', 'snapshot:B', 'musinsa_set_shipping:B']
    assert out.payload['account'] == 'B'
    assert out.payload['accounts_compared'] == 2
    assert out.payload['cost'] == 80000
    details = [e.detail for e in out.evidence if e.label == '계정 견적']
    assert details == ['A: 원가 90,000원', 'B: 원가 80,000원']
    assert any(
        e.label == '계정 선택' and '원가 최저 80,000원 (비교 2계정)' in e.detail
        for e in out.evidence
    )


@respx.mock
def test_싼_계정이_먼저면_그_계정으로_다시_로그인해_주문서를_최신으로_만든다(generic_musinsa, reg):
    mock_accounts('A', 'B')
    login = respx.post(f'{URL}/tool/login').mock(return_value=page('already signed in'))
    calls: list[str] = []
    respx.post(f'{URL}/tool/run_script').mock(
        side_effect=_per_account_snapshots(
            {'A': {**SNAPSHOT_OK, 'cost': 80000}, 'B': {**SNAPSHOT_OK, 'cost': 90000}}, calls
        )
    )
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    mock_fill_secret()
    out = agent(reg, lambda p, m: m(choice='260', reason='일치'))(assignment(reg))
    assert out.status == 'ok'
    assert _login_accounts(login) == ['A', 'B', 'A']
    assert calls == ['snapshot:A', 'snapshot:B', 'snapshot:A', 'musinsa_set_shipping:A']
    assert out.payload['account'] == 'A'


@respx.mock
def test_한_계정이_품절이면_다른_계정으로_산다(generic_musinsa, reg):
    mock_accounts('A', 'B')
    calls: list[str] = []
    order = ORDER.model_copy(update={'option': '260'})
    respx.post(f'{URL}/tool/run_script').mock(
        side_effect=_per_account_snapshots(
            {
                'A': {**SNAPSHOT_OK, 'options': ['260 (품절)', '265'], 'cost': 70000},
                'B': {**SNAPSHOT_OK, 'cost': 85000, 'selected': '260'},
            },
            calls,
        )
    )
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    mock_fill_secret()
    out = agent(reg, lambda p, m: m(choice='260', reason='일치'))(
        assignment(reg).model_copy(update={'order': order})
    )
    assert out.status == 'ok'
    assert out.payload['account'] == 'B'
    assert any(e.detail == 'A: 불가(주문 옵션 품절)' for e in out.evidence)


@respx.mock
def test_로그인에_실패한_계정은_빼고_비교한다(generic_musinsa, reg):
    mock_accounts('A', 'B')
    respx.post(f'{URL}/tool/login').mock(
        side_effect=lambda req: page(
            'account not found: use list_accounts'
            if json.loads(req.content)['args']['accountLabel'] == 'A'
            else 'already signed in'
        )
    )
    calls: list[str] = []
    respx.post(f'{URL}/tool/run_script').mock(
        side_effect=_per_account_snapshots({'B': SNAPSHOT_OK}, calls)
    )
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    mock_fill_secret()
    out = agent(reg, lambda p, m: m(choice='260', reason='일치'))(assignment(reg))
    assert out.status == 'ok'
    assert out.payload['account'] == 'B'
    assert calls == ['snapshot:B', 'musinsa_set_shipping:B']


@respx.mock
def test_모든_계정이_품절이면_품절로_거절한다(generic_musinsa, reg):
    mock_accounts('A', 'B')
    calls: list[str] = []
    respx.post(f'{URL}/tool/run_script').mock(
        side_effect=_per_account_snapshots(
            {'A': {**SNAPSHOT_OK, 'options': []}, 'B': {**SNAPSHOT_OK, 'cost': 0}}, calls
        )
    )
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    out = agent(reg, lambda p, m: m(choice='260', reason='일치'))(assignment(reg))
    # 옵션 목록이 비거나 원가를 못 읽은 것은 품절 확증이 아니다 — 확인으로 넘긴다(실기 2026-09-28)
    assert (out.status, out.fail_reason) == ('needs_ai', FailReason.UNKNOWN)
    assert 'A' in out.reason and 'B' in out.reason
    assert calls == ['snapshot:A', 'snapshot:B']  # 배송지까지 가지 않았다


@respx.mock
def test_모든_계정이_로그인에_실패하면_품절이_아니라_사람에게_넘긴다(reg):
    mock_accounts('A', 'B', login='account not found: use list_accounts')
    snap = respx.post(f'{URL}/tool/run_script')
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    out = agent(reg, lambda p, m: m(choice='260', reason='일치'))(assignment(reg))
    assert (out.status, out.fail_reason) == ('needs_ai', FailReason.PERMISSION_DENIED)
    assert not snap.called


@respx.mock
def test_한_계정에서_이미_산_흔적이_보이면_비교를_멈추고_중복이다(generic_musinsa, reg):
    mock_accounts('A', 'B')
    calls: list[str] = []
    respx.post(f'{URL}/tool/run_script').mock(
        side_effect=_per_account_snapshots(
            {'A': {**SNAPSHOT_OK, 'already_ordered': True}, 'B': SNAPSHOT_OK}, calls
        )
    )
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    out = agent(reg, lambda p, m: m(choice='260', reason='일치'))(assignment(reg))
    assert (out.status, out.fail_reason) == ('fail', FailReason.DUPLICATE)
    assert calls == ['snapshot:A']


@respx.mock
def test_비교_계정_수는_상한까지만(generic_musinsa, reg):
    mock_accounts('A', 'B', 'C', 'D')
    login = respx.post(f'{URL}/tool/login').mock(return_value=page('already signed in'))
    calls: list[str] = []
    respx.post(f'{URL}/tool/run_script').mock(
        side_effect=_per_account_snapshots(
            {
                'A': {**SNAPSHOT_OK, 'cost': 90000},
                'B': {**SNAPSHOT_OK, 'cost': 80000},
                'C': {**SNAPSHOT_OK, 'cost': 50000},
                'D': {**SNAPSHOT_OK, 'cost': 10000},
            },
            calls,
        )
    )
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    mock_fill_secret()
    b = agent(reg, lambda p, m: m(choice='260', reason='일치'))
    b.compare_accounts_max = 2
    out = b(assignment(reg))
    assert out.status == 'ok'
    assert _login_accounts(login) == ['A', 'B']  # 원래 순서의 앞 2개만
    assert out.payload['account'] == 'B'
    assert out.payload['accounts_compared'] == 2
    assert any(e.label == '계정 후보' and '4개 중 앞 2개' in e.detail for e in out.evidence)


def test_계정_목록_결과를_읽는다():
    from samba_agent.agents.buyer import parse_account_labels

    unlocked = json.dumps([{'label': 'A'}, {'label': 'B'}, {'label': 'A'}, {'label': ''}])
    assert parse_account_labels(unlocked) == (['A', 'B'], False)
    assert parse_account_labels('{"vaultLocked": true, "accounts": [{"label": "A"}]}') == (
        ['A'],
        True,
    )
    assert parse_account_labels('{"accounts": [], "note": "host unknown"}') == ([], False)
    assert parse_account_labels('not set up: ask the user') == ([], False)


def test_계정_비교_상한_설정은_기본_5이고_1_이상이다(monkeypatch):
    from pydantic import ValidationError

    from samba_agent.settings import load_settings

    monkeypatch.setenv('SAMBA_BRIDGE_TOKEN', 'x' * 64)
    monkeypatch.delenv('SAMBA_COMPARE_ACCOUNTS_MAX', raising=False)
    assert load_settings(env_file=None).compare_accounts_max == 5
    monkeypatch.setenv('SAMBA_COMPARE_ACCOUNTS_MAX', '3')
    assert load_settings(env_file=None).compare_accounts_max == 3
    monkeypatch.setenv('SAMBA_COMPARE_ACCOUNTS_MAX', '0')
    with pytest.raises(ValidationError):
        load_settings(env_file=None)


def test_배송지_비교는_사이트_표기_차이를_허용한다():
    exp = {'name': '홍길동', 'address': '서울특별시 중구 세종대로 110'}
    assert shipping_matches(
        exp, {'name': '홍길동', 'address': '서울 중구 세종대로 110 (서울특별시청)'}
    )
    assert shipping_matches(exp, {'name': '홍 길동', 'address': '04524 서울 중구 세종대로 110'})
    # 이름이 다르거나 번지가 다르면 다른 곳이다
    assert not shipping_matches(exp, {'name': '김철수', 'address': '서울 중구 세종대로 110'})
    assert not shipping_matches(exp, {'name': '홍길동', 'address': '서울 중구 세종대로 111'})
    assert not shipping_matches(exp, {'name': '홍길동', 'address': ''})
    # 우편번호가 같으면 표기가 달라도(지번 ↔ 도로명) 같은 곳 — 실기: 롯데온
    zip_exp = {
        'name': '홍길동',
        'address': '경기 수원시 영통구 이의동 41-11',
        'postal_code': '16514',
    }
    assert shipping_matches(
        zip_exp, {'name': '홍길동', 'address': '경기 수원시 영통구 법조로14번길 11', 'zip': '16514'}
    )
    assert not shipping_matches(
        zip_exp, {'name': '홍길동', 'address': '경기 수원시 영통구 법조로14번길 11', 'zip': '16515'}
    )
    assert not shipping_matches(zip_exp, {'name': '홍길동', 'address': '', 'zip': '16514'})


def test_되읽은_배송지가_다른_시군구면_번지가_같아도_같은_곳이_아니다():
    # 2026-10-23: '부산 금정구 남산동 262-4' 가 '여수시 남산동 262-4' 로 저장돼 여수로 배송됐다
    exp = {
        'name': '이영란',
        'address': '부산광역시 금정구 남산동 262-4 수민아파트',
        'address_detail': '502호',
        'postal_code': '46215',
    }
    assert not shipping_matches(
        exp, {'name': '이영란', 'address': '전라남도 여수시 남산동 262-4', 'zip': '59700'}
    )
    assert shipping_matches(
        exp, {'name': '이영란', 'address': '부산 금정구 남산동 262-4 수민아파트', 'zip': '46215'}
    )
    # 되읽은 주소에 시군구가 없으면(동·번지만) 예전처럼 번지로 본다
    assert shipping_matches(exp, {'name': '이영란', 'address': '남산동 262-4 수민아파트 502호'})
    # 행정구역 개편 이름(서해구↔서구)은 같은 곳
    assert address_districts('인천광역시 서해구 원창동') == {'서구'}
    assert address_districts('부산광역시 금정구 남산동 262-4') == {'금정구'}
    # 인천 서구 → 서해구(2026-07 개편) — 주문은 옛 이름, 사이트 주소검색은 새 이름으로 되읽는다(실기 2026-09-27 29CM)
    old = {
        'name': '홍길동',
        'address': '인천광역시 서구 원창동',
        'address_detail': '인천광역시 서구 원창동 488 로지스허브 9층910호',
    }
    assert shipping_matches(
        old, {'name': '홍길동', 'address': '인천 서해구 원창동 488 로지스허브 9층910호'}
    )
    assert not shipping_matches(
        old, {'name': '홍길동', 'address': '인천 서해구 원창동 488 로지스허브 9층911호'}
    )
    comma = {
        'name': '김*영',
        'address': '서울 강동구 천중로35가길 6, 401호 (천호동 55-2, 그린캐슬)',
    }
    assert shipping_matches(comma, {'name': '김*영', 'address': '서울 강동구 천중로35가길 6 401호'})


def test_matching_options_품절임박은_품절이_아니고_토큰_하나로도_맞춘다():
    from samba_agent.agents.buyer import matching_options

    # 실기: 롯데온 — 주문 옵션 "카키 085(L) NP6KP12C", 사이즈 단계 후보에 재고 표기가 붙는다
    opts = [
        '[품절] 080(M) 35,100 품절',
        '085(L) 35,100 2개 남음 (품절임박)',
        '[품절] 090(XL) 35,100 품절',
    ]
    assert matching_options(opts, '카키 085(L) NP6KP12C') == ['085(L) 35,100 2개 남음 (품절임박)']
    assert matching_options(opts, '카키 080(M) NP6KP12C') == []
    # 한 글자 토큰(M·L)만으로는 고르지 않는다
    assert matching_options(['S 재고있음', 'M 재고있음'], '레드 M') == []


def test_matching_options_한_글자_사이즈는_선택지_전체와_같을_때만():
    from samba_agent.agents.buyer import matching_options, sold_out_option_matches

    # 실기 2026-09-29 무신사 지오다노: 주문 '01올리브/L' ↔ 사이즈 단계 ['M (품절)', 'L (품절)', 'XL'] 를 옵션 불일치로 멈췄다
    opts = ['M (품절)', 'L (품절)', 'XL']
    assert matching_options(opts, '01올리브/L') == []
    assert sold_out_option_matches(opts, '01올리브/L') == ['L (품절)']
    assert matching_options(['M', 'L', 'XL'], '01올리브/L') == ['L']
    assert matching_options(['M', 'L', 'XL'], '블랙 XL') == ['XL']
    # 선택지 글자가 사이즈 하나와 똑같지 않으면 고르지 않는다
    assert matching_options(['L 재고있음', 'XL 재고있음'], '블랙/L') == []


def test_matching_options_모든_선택지에_든_색상_조각은_가르지_않는다():
    from samba_agent.agents.buyer import matching_options

    # 실기 2026-09-29 패션플러스: 품절 사이즈는 목록에서 빠진다 — 'YEL 270' 은 후보가 없어야 한다
    opts = ['YEL 230', 'YEL 260', 'YEL 265', 'YEL 275']
    assert matching_options(opts, 'YEL 270') == []
    assert matching_options(opts, 'YEL 265') == ['YEL 265']
    # 선택지가 하나뿐이면 그 조각으로 맞춘다
    assert matching_options(['YEL 270'], 'YEL 270') == ['YEL 270']


def test_cheapest_quotes_결제_가능한_수단만_싼_순으로():
    from samba_agent.agents.buyer import cheapest_quotes, parse_account_payments, quote_provider

    quotes = [
        {'method': '무신사머니', 'card': None, 'cost': 29000},
        {'method': '신용카드', 'card': '현대카드', 'cost': 27500},
        {'method': '토스페이', 'card': None, 'cost': 28000},
        {'method': '휴대폰결제', 'card': None, 'cost': 26000},
        {'method': '카카오페이', 'card': None, 'cost': 0},
    ]
    # 거르지 않으면 원가순(0 원은 뺀다). 현대카드 줄·토스페이(현대카드) 줄은 청구할인 ×0.973 이 반영된다
    assert [q['cost'] for q in cheapest_quotes(quotes, None)] == [26000, 26758, 27244, 29000]
    # 키마스터에 무신사머니(site)·토스만 있으면 그 둘만, 휴대폰결제는 제공자를 몰라 뺀다
    got = cheapest_quotes(quotes, None, {'site', 'toss'})
    assert [(q['method'], q['cost']) for q in got] == [('토스페이', 27244), ('무신사머니', 29000)]
    # 카드 직접 결제는 후보가 아니다 — 카드는 토스페이·네이버페이 창 안에서 고른다
    assert cheapest_quotes(quotes, None, {'site', 'toss', 'card'})[0]['method'] == '토스페이'
    assert quote_provider('무신사페이') == 'musinsapay'
    assert quote_provider('신용/체크카드', '롯데카드') is None
    assert quote_provider('휴대폰결제') is None
    raw = '[{"label":"buyer05","types":["login","password","card"],"payments":["site","toss"]}]'
    assert parse_account_payments(raw, 'buyer05') == {'site', 'toss'}
    assert parse_account_payments(raw, 'other') is None
    assert parse_account_payments('vault locked', 'buyer05') is None


def test_결제_가능한_수단이_없으면_사람에게_넘긴다(monkeypatch):
    """키마스터 결제 항목이 비어 있으면 견적이 있어도 모델에게 고르게 하지 않는다."""
    from samba_agent.agents import buyer as buyer_mod
    from samba_agent.agents.base import AgentFailure

    agent = buyer_mod.BuyerAgent.__new__(buyer_mod.BuyerAgent)
    agent.evidence = []
    agent.spec = type('S', (), {'name': 'buyer.musinsa'})()
    agent.step = lambda *_: None
    agent.note = lambda *_: None
    agent.json_tool = lambda *_, **__: {
        'quotes': [{'method': '무신사머니', 'card': None, 'cost': 29000}],
        'base_cost': 29000,
    }
    snap = {'cost': 29000, 'methods': ['무신사머니', '카드', '토스페이']}
    a = type('A', (), {'options': {}})()
    # 결제 항목이 하나도 없으면 견적을 돌리지 않고 그대로 간다(승인 근거에 남긴다)
    agent._payable_providers = lambda _account: set()
    agent._apply_payment_quotes(a, 'buyer05', snap)
    assert 'pay_method' not in snap
    # 결제 항목은 있는데(토스) 견적에 그 수단이 없으면 사람에게
    agent._payable_providers = lambda _account: {'toss'}
    try:
        agent._apply_payment_quotes(a, 'buyer05', snap)
    except AgentFailure as e:
        assert e.status == 'needs_ai'
        assert '결제 가능한 수단이 없다' in e.reason
    else:
        raise AssertionError('needs_ai 이어야 한다')
    # 결제 항목이 있으면 그 수단으로 원가를 바꾼다
    agent._payable_providers = lambda _account: {'site'}
    agent._apply_payment_quotes(a, 'buyer05', snap)
    assert snap['pay_method'] == '무신사머니' and snap['cost'] == 29000.0


def _cm29_kakao_quote_agent(spec_name: str):
    """29CM·무신사 공용: 카카오페이 즉시할인(-20,000)이 보이는 견적 입력을 돌려주는 가짜 에이전트."""
    from samba_agent.agents import buyer as buyer_mod

    agent = buyer_mod.BuyerAgent.__new__(buyer_mod.BuyerAgent)
    agent.evidence = []
    agent.spec = type('S', (), {'name': spec_name})()
    agent.step = lambda *_: None
    agent.note = lambda *_: None
    agent.tool = lambda *_, **__: {}
    agent.script_json = lambda *_, **__: {
        'base_cost': 278290,
        'quotes': [
            {'method': '카카오페이', 'card': None, 'cost': 258290},
            {'method': '페이코', 'card': None, 'cost': 276290},
            {'method': '무신사머니', 'card': None, 'cost': 278290},
        ],
    }
    agent._pay_card_quote = lambda *_, **__: []
    agent._payable_providers = lambda _account: {'kakao', 'payco', 'site'}
    agent._allowed_providers = lambda _account=None: {'kakao', 'payco', 'site'}
    return agent


def test_29cm_카카오페이_즉시할인은_견적에서_기본_결제액_아래로_잡지_않는다():
    """실기 2026-12-10 29CM: 주문서 카카오페이 즉시할인 -20,000 은 실제 결제에 붙지 않았다(278,290)."""
    agent = _cm29_kakao_quote_agent('buyer.cm29')
    snap = {'cost': 278290, 'points_used': 4000, 'methods': ['카카오페이', '페이코', '무신사머니']}
    a = type('A', (), {'options': {}})()
    agent._apply_payment_quotes(a, 'buyer05', snap)
    # 카카오페이 줄이 258,290 으로 최저가가 되면 안 된다 — 278,290 으로 올라가 페이코(현대카드 ×0.973)가 최저가
    assert snap['pay_method'] == '페이코'
    assert snap['pay_amount'] == 278290.0
    assert snap['cost'] == round(278290 * 0.973 + 4000, 0) or abs(snap['cost'] - (278290 * 0.973 + 4000)) < 1
    assert snap['cost'] > 258290 + 4000  # 할인된 값(262,290)보다 실제 원가 쪽


def test_무신사_카카오페이_줄은_그대로_견적한다():
    """29CM 만의 보정이다 — 무신사에서는 카카오페이 줄이 읽은 값(258,290) 그대로 최저가가 된다."""
    agent = _cm29_kakao_quote_agent('buyer.musinsa')
    snap = {'cost': 278290, 'points_used': 4000, 'methods': ['카카오페이', '페이코', '무신사머니']}
    a = type('A', (), {'options': {}})()
    agent._apply_payment_quotes(a, 'buyer05', snap)
    assert snap['pay_method'] == '카카오페이'
    assert snap['pay_amount'] == 258290.0
    assert snap['cost'] == 258290.0 + 4000


def test_직배_까대기_판정_규칙():
    from samba_agent.agents.buyer import decide_order_type, shipping_fee_for
    from samba_agent.agents.contracts import OrderRef

    def order(seller, sale_price=50000, order_type='direct'):
        return OrderRef(
            order_no='X',
            source='무신사',
            seller=seller,
            sku='S',
            sale_price=sale_price,
            order_type=order_type,
        )

    # 포이즌은 전부 까대기, 배송비 0
    assert decide_order_type(order('포이즌'), 79000)[0] == 'kkadaegi'
    assert shipping_fee_for(order('포이즌'), 'kkadaegi') == 0
    # 소싱처 강제
    assert decide_order_type(order('쿠팡'), None, 'kkadaegi')[0] == 'kkadaegi'
    # 그 외 마켓: 정가 vs 고객 결제액
    assert decide_order_type(order('쿠팡', 50000), 79000)[0] == 'direct'
    assert decide_order_type(order('쿠팡', 50000), 39000)[0] == 'kkadaegi'
    assert shipping_fee_for(order('쿠팡', 50000), 'kkadaegi') == 2300
    assert shipping_fee_for(order('쿠팡', 50000), 'direct') == 0
    # 정가 모르면 판정 불가, 고객 결제액을 모르면 태그를 따른다
    assert decide_order_type(order('쿠팡', 50000), None)[0] == ''
    assert decide_order_type(order('쿠팡', 0), 79000)[0] == 'direct'
    # 선물 태그는 그대로
    assert decide_order_type(order('쿠팡', 50000, 'gift'), 79000)[0] == 'gift'


def test_cheapest_quotes_카드_직접_결제는_후보가_아니다():
    from samba_agent.agents.buyer import cheapest_quotes

    quotes = [
        {'method': '카드', 'card': 'KB카드', 'cost': 27000},
        {'method': '카드', 'card': '현대카드', 'cost': 28000},
        {'method': '무신사머니', 'card': None, 'cost': 29000},
    ]
    got = cheapest_quotes(quotes, None, {'site'})
    assert [(q['method'], q['cost']) for q in got] == [('무신사머니', 29000)]


def test_matching_options_토큰_경계_일치가_우선():
    from samba_agent.agents.buyer import matching_options

    opts = ['Black-XS (품절)', 'Black-XL', 'Black-XLT (품절)', 'Black-XXL', 'Black-3XL']
    assert matching_options(opts, '블랙 XL') == ['Black-XL']
    assert matching_options(opts, '블랙 3XL') == ['Black-3XL']


def test_payable_methods_는_결제_가능한_수단_이름만_남긴다():
    from samba_agent.agents.buyer import payable_methods

    methods = ['무신사머니', '무신사페이', '카드', '카카오페이', '토스페이', '페이코', '휴대폰결제']
    assert payable_methods(methods, {'site', 'toss'}) == ['무신사머니', '토스페이']
    assert payable_methods(methods, {'card', 'kakao'}) == [
        '카카오페이'
    ]  # '카드'는 절대 안 들어간다
    assert payable_methods(methods, set()) == []


@respx.mock
def test_까대기_사무실_배송지가_목록에_있으면_골라서_쓴다(reg):
    """신규 입력(set_shipping) 없이 `<key>_select_shipping` 으로 기존 사무실 항목을 고른다."""
    abc, spec = _abc_agent(reg)
    snap = {
        **SNAPSHOT_OK,
        'methods': [*SNAPSHOT_OK['methods'], '네이버페이'],  # ABC마트는 네이버페이로만 결제
        'shipping': {'name': '', 'address': ''},
    }
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        name = body['args']['name']
        calls.append(name)
        if name == 'abc_product_snapshot':
            return page(json.dumps(snap, ensure_ascii=False))
        if name.endswith('_select_shipping'):
            args = json.loads(body['args']['args'])
            return page(json.dumps({'ok': True, 'found': True, **args}, ensure_ascii=False))
        if name.endswith('_payment_quotes'):
            return page('{"quotes": []}')
        if name.endswith('_normal_price'):
            return page('{"normal_price": 150000}')
        if name == 'abc_order_prep':
            # ABC 도 결제 전 쿠폰 적용 단계를 거친다(2026-09-25)
            return page(
                '{"ok": true, "coupon": 0, "cart_coupon": 0, "total": 89000, "points_used": 0}'
            )
        raise AssertionError(f'예상치 못한 run_script 호출: {name}')

    respx.post(f'{URL}/tool/run_script').mock(side_effect=handler)
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    mock_accounts()
    out = abc(_abc_assignment(reg, spec))
    assert out.status == 'ok', out.reason
    assert out.payload.get('ship_key') == road_key(OFFICE_SHIPPING['address'])
    assert out.payload.get('ship_districts') == sorted(address_districts(OFFICE_SHIPPING['address']))
    assert 'abc_order_prep' in calls
    assert 'abc_select_shipping' in calls and 'abc_set_shipping' not in calls
    assert any('목록의 기존 배송지' in e.detail for e in out.evidence)


def test_cheapest_quotes_는_낼_수_없는_수단을_뺀다():
    from samba_agent.agents.buyer import cheapest_quotes

    quotes = [
        {
            'method': '무신사머니',
            'card': None,
            'cost': 39200,
            'available': False,
            'note': '연결 계좌 없음',
        },
        {'method': '토스페이', 'card': None, 'cost': 39200},
    ]
    assert [q['method'] for q in cheapest_quotes(quotes, None, {'site', 'toss'})] == ['토스페이']


def test_원가는_적립과_청구할인을_반영한다():
    from samba_agent.agents.buyer import effective_cost

    # 39,200 결제, 무신사머니 적립 3,120 → 원가 36,080(사용자 예시 2026-09-24)
    assert effective_cost({'cost': 39200, 'reward': 3120}) == 36080
    # PAYCO×현대카드: 결제액 ×0.973, 적립 1,170
    assert effective_cost({'cost': 39200, 'card': '현대카드', 'reward': 1170}) == round(
        39200 * 0.973 - 1170
    )
    # 기존 적립금 사용액은 원가에 다시 더한다
    assert effective_cost({'cost': 30000, 'reward': 0, 'points_used': 2000}) == 32000


def test_무신사는_4계정을_지정_순서로_비교한다():
    from samba_agent.sources import default_sources

    src = default_sources().by_id('MUSINSA')
    # 동률이면 앞 계정(buyer01 → buyer02 순)이 이긴다(사용자 2026-09-24)
    assert src.buy_accounts[:2] == ['buyer01', 'buyer02']
    assert set(src.buy_accounts) == {'buyer01', 'buyer02', 'buyer03', 'buyer05'}


def test_결제_우선순위를_읽는다():
    from samba_agent.agents.buyer import parse_account_priorities

    raw = '[{"label":"buyer01","priority":1},{"label":"buyer02","priority":2},{"label":"x","priority":null}]'
    assert parse_account_priorities(raw) == {'buyer01': 1, 'buyer02': 2}
    assert parse_account_priorities('vault locked') == {}


def test_29cm_무신사페이는_무신사머니_창구다():
    """29CM 는 무신사머니가 무신사페이 안에 있다 — buyer02(무신사머니만)도 29CM 주문서에서 결제 수단을 찾는다
    (실기 2026-09-25: '주문서 결제수단 중 결제 가능한 것 없음(가능 [site])' 로 비교에서 빠졌다)."""
    from samba_agent.agents.buyer import method_providers, payable_methods, source_of

    methods = ['무신사페이', '카드', '토스페이']
    assert payable_methods(methods, {'site'}, money_in_pay=True) == ['무신사페이']
    assert payable_methods(methods, {'site'}) == []  # 무신사: 무신사머니는 따로 있는 수단이다
    assert method_providers('무신사페이', money_in_pay=True) == {'musinsapay', 'site'}
    assert method_providers('카드', money_in_pay=True) == set()
    assert source_of('buyer.cm29').money_in_pay is True
    assert source_of('buyer.musinsa').money_in_pay is False


def test_페이코_견적은_현대카드_청구할인_2_7퍼센트():
    """특별할인 없는 페이코도 현대카드 청구할인 ×0.973 로 원가를 낸다(사용자 2026-09-25)."""
    from samba_agent.agents.buyer import cheapest_quotes

    rows = cheapest_quotes(
        [
            {'method': '무신사머니', 'cost': 100000, 'reward': 2000},
            {'method': '페이코', 'cost': 100000, 'reward': 0},
        ],
        None,
        {'site', 'payco'},
    )
    payco = next(r for r in rows if r['method'] == '페이코')
    assert payco['card'] == '현대카드'
    assert payco['cost'] == 97300
    assert rows[0]['method'] == '페이코'  # 97,300 < 98,000


def test_무신사페이_등록_카드가_없으면_수리하지_않는다():
    """buyer05 처럼 무신사페이 카드가 없는 계정은 실제로 그렇다 — 실패로 보지 않는다(2026-09-25)."""
    from samba_agent.agents.buyer import pay_card_quote_problem

    assert pay_card_quote_problem({'ok': False, 'quotes': [], 'note': 'no registered card'}) is None
    assert pay_card_quote_problem({'ok': True, 'quotes': [], 'cards': []}) is None
    assert pay_card_quote_problem({'ok': False, 'quotes': [], 'note': '화면 못 읽음'}) is not None


def test_네이버페이_견적은_사이트_적립과_네이버페이_1퍼센트를_모두_뺀다():
    """ABC 원가 = 결제액 × 현대카드 청구할인 − A-RT 적립 − 네이버페이 적립(1%) + 사용 포인트.

    네이버페이는 등록한 현대카드로 결제된다 — 청구할인 2.7%(사용자 2026-10-02)."""
    from samba_agent.agents.buyer import cheapest_quotes

    rows = cheapest_quotes(
        [{'method': '네이버페이', 'cost': 64600, 'reward': 1300, 'points_used': 0}], None, {'naver'}
    )
    assert rows[0]['cost'] == round(64600 * 0.973 - 1300 - 646)


def test_같은_원가면_페이코보다_무신사페이가_먼저다():
    from samba_agent.agents.buyer import cheapest_quotes

    raw = [
        {'method': '페이코', 'card': '현대카드', 'cost': 100000},
        {'method': '무신사페이', 'card': '현대카드', 'cost': 100000},
    ]
    rows = cheapest_quotes(raw, None)
    assert rows[0]['method'] == '무신사페이'


def test_페이코_줄의_카드칸에_무신사페이_문구가_섞여도_페이코로_분류한다():
    from samba_agent.agents.buyer import cheapest_quotes, clean_card, quote_provider

    card = '적립 무신사페이 혜택 관리 현대카드'
    assert quote_provider('페이코', card) == 'payco'
    assert clean_card(card) == '현대카드'
    rows = cheapest_quotes([{'method': '페이코', 'card': card, 'cost': 119710}], None, {'payco'})
    assert rows and rows[0]['card'] == '현대카드'


def test_같은_원가면_폰_승인_수단보다_PC_수단이_먼저다():
    """사용자 2026-10-07: 같은 원가면 무조건 PC 결제수단 — 폰이 끊기면 토스·카카오 건은 보류되기 때문."""
    from samba_agent.agents.buyer import cheapest_quotes

    rows = cheapest_quotes(
        [
            {'method': '토스페이', 'card': '현대카드', 'cost': 39600},
            {'method': '페이코', 'card': '현대카드', 'cost': 39600},
            {'method': '무신사페이', 'card': '현대카드', 'cost': 39600},
            {'method': '카카오페이', 'card': '현대카드', 'cost': 39600},
        ],
        None,
        {'toss', 'payco', 'musinsapay', 'kakao'},
    )
    # 무신사페이(PC·간편) → 페이코(PC 결제창) → 토스·카카오(폰 승인)
    assert [r['method'] for r in rows] == ['무신사페이', '페이코', '토스페이', '카카오페이']
    # 폰 승인 수단이 더 싸면 그대로 먼저다 — 동률일 때만 뒤로 간다
    rows = cheapest_quotes(
        [
            {'method': '토스페이', 'card': '현대카드', 'cost': 39000},
            {'method': '페이코', 'card': '현대카드', 'cost': 39600},
        ],
        None,
        {'toss', 'payco'},
    )
    assert rows[0]['method'] == '토스페이'


def test_롯데온_충전결제는_견적_후보에서_뺀다():
    from samba_agent.agents.buyer import cheapest_quotes

    rows = cheapest_quotes([{'method': '충전결제', 'card': None, 'cost': 30000}], None, {'site'})
    assert rows == []


def test_슈마커_간편결제는_등록_현대카드로_보고_청구할인을_반영한다():
    from samba_agent.agents.buyer import cheapest_quotes

    rows = cheapest_quotes(
        [{'method': '간편결제', 'card': None, 'cost': 69300}], None, {'site'}, '현대카드'
    )
    assert rows[0]['card'] == '현대카드'
    assert rows[0]['cost'] == round(69300 * 0.973)


@respx.mock
def test_교차_비교_견적은_제_레인에서_해_이_사이트_주문서를_닫지_않는다(reg, monkeypatch):
    """실기 2026-09-26 job 207: 29CM 1계정 견적의 '주문서 탭 닫기'가 레인 밖에서 돌아 무신사 주문서를 닫았다.

    무신사가 더 싸 무신사로 살 때 배송지 스크립트가 주문서를 못 찾아 '배송지 입력 검증에 실패' 로 멈췄다.
    """
    mus = agent(reg, lambda p, m: m(choice='250', reason='일치'))
    cm_spec = reg['buyer.cm29']
    sib = BuyerAgent(
        cm_spec,
        BridgeClient(URL, 'a' * 64, allowed=cm_spec.tools, busy_wait_s=0.0),
        lambda p, m: m(choice='250', reason='일치'),
    )
    mus.sibling = sib
    mus.evidence = []
    lanes: list[str | None] = []
    closed_lanes: list[str | None] = []

    def fake_find(self, a):
        lanes.append(self.bridge._lane)
        return {
            'found': True,
            'product_url': 'https://www.29cm.co.kr/products/4014966',
            'name': '같은 상품',
        }

    def fake_pick(self, a, accounts):
        lanes.append(self.bridge._lane)
        return 'buyer01@naver.com', {'cost': 141541}

    monkeypatch.setattr(BuyerAgent, '_find_same_product', fake_find)
    monkeypatch.setattr(BuyerAgent, '_pick_cheapest', fake_pick)
    monkeypatch.setattr(BuyerAgent, '_candidate_accounts', lambda self, a: ['buyer01@naver.com'])
    monkeypatch.setattr(BuyerAgent, '_apply_payment_quotes', lambda self, a, acc, snap: None)

    def on_js(request):
        closed_lanes.append(request.headers.get('X-Samba-Lane'))
        return page('ok')

    respx.post(f'{URL}/tool/run_js').mock(side_effect=on_js)
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    a = assignment(reg).model_copy(
        update={
            'order': ORDER.model_copy(
                update={'product_url': 'https://www.musinsa.com/products/5111643'}
            )
        }
    )
    out = mus._cross_compare(a, 'buyer01', {'cost': 81900})
    assert out is None  # 무신사가 더 싸다 — 이 사이트로 산다
    # 다른 사이트 상품 찾기·견적은 레인 안에서만
    assert lanes and all(x == 'cm29-cross' for x in lanes)
    # 끝나면 그 레인 탭만 닫는다(레인 밖 '모든 탭 닫기'가 아니다)
    assert closed_lanes == ['cm29-cross']
    # 실제 구매에 쓰는 29CM 에이전트의 브리지는 그대로(레인 밖)
    assert sib.bridge._lane is None


def test_라자다_배대지_주문은_까대기다(reg):
    # 사용자 2026-09-27: 받는 곳이 LAZADA 배대지면 정가와 무관하게 까대기(사무실), 포이즌 외라 배송비 2,300
    from samba_agent.agents.buyer import decide_order_type, shipping_fee_for
    from samba_agent.agents.contracts import OrderRef

    o = OrderRef(order_no='L1', source='무신사', seller='신세계몰(x)', sku='S', sale_price=38800)
    assert decide_order_type(o, 99000, None, forwarder=True)[0] == 'kkadaegi'
    assert shipping_fee_for(o, 'kkadaegi') == 2300

    a = agent(reg, lambda _p, _m: '{}')
    a.set_shipping_provider(
        lambda no, _t: (
            {'name': '(G2L)0000', 'address': '인천 어딘가', 'address_detail': ' LAZADA(0000)'}
            if no == 'L1'
            else {'name': '홍길동', 'address': '서울', 'address_detail': '101호'}
        )
    )
    assert a.order_type_of(o, {'normal_price': 99000}) == 'kkadaegi'
    other = o.model_copy(update={'order_no': 'D1'})
    assert a.order_type_of(other, {'normal_price': 99000}) == 'direct'


def test_주문_옵션의_품번_숫자는_사이즈로_보지_않는다():
    # 실기 2026-09-27: '블랙 M 2406433303' 의 품번 때문에 선택지 'M' 을 못 골라 품절로 멈췄다
    from samba_agent.agents.buyer import size_letter_options, size_numbers

    assert size_numbers('블랙 M 2406433303') == set()
    assert size_numbers('카키 085(L) 230') == {'085', '230'}
    assert size_letter_options(['S (품절)', 'M', 'L (품절)', 'XL'], '블랙 M 2406433303') == ['M']


def test_롯데온은_포이즌_외_전부_선물하기_포이즌은_까대기다(reg):
    # 사용자 2026-09-27: 롯데온 = 롯데백화점 판매자만·샵백 경유, 포이즌 외 전부 선물하기, 포이즌은 바로구매(까대기)
    from samba_agent.agents.buyer import source_of
    from samba_agent.agents.contracts import OrderRef

    source = source_of('buyer.lotteon')
    assert source.gift_unless_poison and source.required_seller == '롯데백화점'
    assert source.entry_route == 'shopback' and source.entry_script == 'lotteon_shopback_entry'
    assert source.shipping_confirm and source.buy_accounts == ['buyer01']

    spec = reg['buyer.lotteon']
    a = BuyerAgent(
        spec, BridgeClient(URL, 'a' * 64, allowed=spec.tools, busy_wait_s=0.0), lambda _p, _m: '{}'
    )
    other = OrderRef(
        order_no='G1',
        source='롯데온',
        seller='KT알파',
        sku='S',
        sale_price=50000,
        order_type='direct',
    )
    # 정가를 몰라도(스냅샷 없음) 선물로 정해진다
    assert a.order_type_of(other, None) == 'gift'
    poison = other.model_copy(update={'order_no': 'P1', 'seller': '포이즌'})
    assert a.order_type_of(poison, None) == 'kkadaegi'


def test_matching_options_letter_number_size_uses_product_code() -> None:
    """'S-3'(라코스테 숫자 사이즈)은 선택지의 세 자리 코드 003 에 맞춘다 — 글자로 95·100 을 짐작하지 않는다."""
    from samba_agent.agents.buyer import matching_options

    options = [
        '003(95) 143,400 3개 남음 (품절임박)',
        '004(100) 143,400 4개 남음 (품절임박)',
        '005(105) 143,400 4개 남음 (품절임박)',
    ]
    assert matching_options(options, '블랙/031 S-3') == [options[0]]
    assert matching_options(options, '블랙/031 XL-6') == []


def test_주문_옵션에_한국_치수가_있으면_그_치수로_맞춘다():
    from samba_agent.agents.buyer import matching_options

    wanted = 'EU 화이트 EU 42 · KR 270'
    assert matching_options(['230', '240', '250', '260', '270', '280'], wanted) == ['270']
    # 외국 치수 숫자(42)가 든 선택지에 걸리지 않는다
    assert matching_options(['42', '43', '270', '280'], wanted) == ['270']
    # 선택지에도 한국 치수가 적혀 있으면 그것끼리 맞춘다
    options = ['KR 265 / EU 42', 'KR 270 / EU 42.5', 'KR 275 / EU 43']
    assert matching_options(options, wanted) == ['KR 270 / EU 42.5']


def test_한국_치수가_없는_외국_치수_주문은_짐작하지_않는다():
    from samba_agent.agents.buyer import matching_options

    options = ['230', '240', '250', '260', '270', '280']
    assert matching_options(options, 'EU 미디엄 다크 카키 EU 43/44') == []


def test_한국_치수_선택지가_품절이면_다른_치수로_바꾸지_않는다():
    from samba_agent.agents.buyer import matching_options

    assert matching_options(['260', '270 (품절)', '280'], 'EU 42 · KR 270') == []


def test_주문서_수량이_주문_수량과_다르면_사지_않는다():
    from samba_agent.agents.buyer import order_qty_problem

    # 실기 2026-09-30 무신사 노스페이스 모자: 2개 주문에 1개 결제
    assert order_qty_problem(2, {'order_tab': 't', 'qty': 1}) is not None
    assert order_qty_problem(2, {'order_tab': 't'}) is not None  # 수량을 못 읽었으면 사지 않는다
    assert order_qty_problem(2, {'order_tab': 't', 'qty': 2}) is None
    assert order_qty_problem(1, {'order_tab': 't'}) is None
    assert order_qty_problem(2, {'error': 'sold_out'}) is None  # 주문서가 없으면 다른 사유가 가른다


def test_matching_options_XL_은_2XL_에_맞추지_않는다():
    from samba_agent.agents.buyer import matching_options, sold_out_option_matches

    # 실기 2026-09-30 그랜드스테이지: 선택지 ['M','L','2XL','S 품절','XL 품절'], 주문 XL
    opts = ['M', 'L', '2XL', 'S 품절', 'XL 품절']
    assert matching_options(opts, 'XL') == []
    assert sold_out_option_matches(opts, 'XL') == ['XL 품절']
    assert matching_options(['XL', 'XXL'], 'XL') == ['XL']


def test_선택란_없는_단일_상품은_프리사이즈_색상이_맞으면_진행():
    from samba_agent.agents.buyer import single_item_ok

    snap = {'order_tab': 't', 'cost': 33630, 'product_name': '[노스페이스]린덴 힙색 NN2PS26J_BLK'}
    assert single_item_ok('BLK(BLACK) FREE', snap)
    assert not single_item_ok('WHT(WHITE) FREE', snap)  # 색이 다르면 아니다
    assert not single_item_ok('BLK 270', snap)  # 프리사이즈가 아니면 아니다
    assert not single_item_ok('BLK FREE', {'cost': 1000})  # 주문서가 없으면 아니다
    # 상품명에 색 글자가 없으면(품번뿐) 선택란 없는 단일 상품으로 본다 — 실기 2026-10-01 롯데온 라코스테 쇼퍼백
    plain = {
        'order_tab': 't',
        'cost': 100080,
        'product_name': '[라코스테]2025 NEW L.12.12 스몰 사이즈 쇼퍼백 KP NF2037P55G000',
    }
    assert single_item_ok('블랙 FREE', plain)
    assert not single_item_ok('블랙 250', plain)  # 프리사이즈가 아니면 여전히 아니다
    assert not single_item_ok('NF9999 FREE', plain)  # 색이 아닌 낯선 글자는 이름에 있어야 한다
    # 이름에 다른 색이 적혀 있으면 막는다
    assert not single_item_ok(
        '블랙 FREE', {**plain, 'product_name': '[라코스테] 쇼퍼백 화이트 NF2037'}
    )


def test_선물하기가_막힌_지역_주소():
    from samba_agent.agents.buyer import gift_blocked_address

    # 롯데온 '선물하기 주문은 제주/도서산간 지역은 배송이 불가'(실기 2026-09-30)
    assert gift_blocked_address('제주특별자치도 제주시 봉개북3길 1')
    assert gift_blocked_address('경상북도 울릉군 울릉읍 도동리 1')
    assert not gift_blocked_address('서울특별시 강남구 테헤란로 1')


def test_margin_pct_rounded_keeps_tiny_positive():
    from samba_agent.agents.buyer import margin_pct_rounded

    # 정산금 272,161 - 원가 272,052 = +109원 → 0.035% — 0.0 으로 줄면 '0% 초과' 검사에 걸린다
    assert margin_pct_rounded((272161 - 272052) / 307700 * 100) > 0
    assert margin_pct_rounded(-0.03) < 0
    assert margin_pct_rounded(7.5896) == 7.6
    assert margin_pct_rounded(0.0) == 0.0


def test_shipping_matches_when_site_reads_back_detail_in_address():
    from samba_agent.agents.buyer import shipping_matches

    expected = {
        'name': '홍길동',
        'address': '경기 성남시 분당구 판교역로 12 (백현동,판교푸르지오)',
        'address_detail': '101동 1203호',
    }
    applied = {'name': '홍길동', 'address': '경기 성남시 분당구 판교역로 12 101동 1203호'}
    assert shipping_matches(expected, applied)
    other_road = {'name': '홍길동', 'address': '경기 성남시 분당구 대왕판교로 99 101동 1203호'}
    assert not shipping_matches(expected, other_road)


def test_xxl_matches_2xl_by_size_letters():
    from samba_agent.agents.buyer import size_letter_options, size_letters

    assert size_letters('그레이 XXL') == size_letters('2XL') == {'2XL'}
    assert size_letter_options(['S (품절)', 'M (품절)', 'L', 'XL', '2XL'], '그레이 XXL') == ['2XL']


def test_상품_도메인이_홈과_다르면_그_도메인에서_로그인한다():
    """실기 2026-10-01 SSG: pay.ssg.com 은 로그인돼 있는데 신세계몰 상품의 바로구매가 로그인 팝업을 띄웠다."""
    from samba_agent.agents import buyer as buyer_mod

    agent = buyer_mod.BuyerAgent.__new__(buyer_mod.BuyerAgent)
    agent.spec = type('S', (), {'name': 'buyer.ssg'})()
    agent.note = lambda *_: None
    calls: list[tuple[str, dict[str, object]]] = []
    answers = iter([buyer_mod.LOGIN_SUBMITTED, buyer_mod.ALREADY_SIGNED_IN + ' (로그아웃)'])

    def tool(name: str, /, **args: object) -> str:
        calls.append((name, args))
        if name == 'new_tab':
            return 'ok: tab 0aba7b25-ae69-4d40-ab06-c0aa4d0cfa47'
        if name == 'login':
            return next(answers)
        return 'ok'

    agent.tool = tool
    url = 'https://shinsegaemall.ssg.com/item/itemView.ssg?itemId=1'
    assert agent._login_product_host('edelvise06', url) is True
    assert ('new_tab', {'url': 'https://shinsegaemall.ssg.com/', 'profile': 'edelvise06'}) in calls
    assert calls[-1] == ('close_tab', {'id': '0aba7b25-ae69-4d40-ab06-c0aa4d0cfa47'})
    # 홈과 같은 도메인이면 다시 로그인하지 않는다
    calls.clear()
    assert agent._login_product_host('edelvise06', 'https://pay.ssg.com/myssg/x') is False
    assert calls == []


def test_나의_할인가보다_주문서가_크게_비싸면_결제하지_않는다():
    """실기 2026-10-01 노스페이스 비니: 나의 할인가 27,590 · 주문서 쿠폰 0원 37,440 으로 결제됐다."""
    from samba_agent.agents.buyer import coupon_gap_failure

    with pytest.raises(AgentFailure) as e:
        coupon_gap_failure(27590, 37440, 'edelvise06')
    assert e.value.status == 'needs_ai' and '쿠폰 미적용' in e.value.reason
    assert e.value.fail_reason is not FailReason.MARGIN  # 자동 취소로 가면 안 된다
    coupon_gap_failure(36350, 37850, 'edelvise06')  # 1,500원 — 적립금·등급 차이 범위, 통과
    coupon_gap_failure(None, 37440, 'edelvise06')  # 빠른 비교 없음 — 검사 안 함


def test_롯데홈쇼핑_나이키_아디다스는_직배():
    """사용자 2026-10-01: 롯데홈쇼핑 나이키·아디다스 주문은 정가와 상관없이 직배."""
    from samba_agent.agents.buyer import decide_order_type

    def order(sku: str, seller: str = '롯데홈쇼핑(037800LT)') -> OrderRef:
        return OrderRef(
            order_no='1',
            source='MUSINSA',
            seller=seller,
            sku=sku,
            qty=1,
            sale_price=50000,
            order_type='direct',
        )

    assert (
        decide_order_type(order('매장정품 나이키 에어포스'), 40000)[0] == 'direct'
    )  # 정가 ≤ 결제액이어도
    assert decide_order_type(order('ADIDAS 삼바 OG'), 40000)[0] == 'direct'
    assert (
        decide_order_type(order('뉴발란스 530'), 40000)[0] == 'kkadaegi'
    )  # 다른 브랜드는 정가 비교 그대로
    assert (
        decide_order_type(order('나이키 에어포스', seller='쿠팡(unclehg)'), 40000)[0] == 'kkadaegi'
    )


def test_주소에_건물번호가_없고_상세가_번호로_시작하는_주문도_같은_곳으로_본다():
    """실기 2026-10-01 패션플러스: 주문 주소 '…로', 상세 '29, 5층' → 사이트는 '…로 29' + '5층' 으로 되읽는다."""
    from samba_agent.agents.buyer import shipping_matches

    want = {'name': '홍길동', 'address': '경기 용인시 처인구 가나다로', 'address_detail': '29, 5층'}
    got = {
        'name': '홍길동',
        'address': '경기 용인시 처인구 가나다로 29',
        'address_detail': '5층',
        'zip': '16827',
    }
    assert shipping_matches(want, got)
    # 건물번호가 다르면 다른 곳이다
    assert not shipping_matches(want, {**got, 'address': '경기 용인시 처인구 가나다로 31'})
    # 도로명이 다르면 다른 곳이다
    assert not shipping_matches(want, {**got, 'address': '경기 용인시 처인구 라마바로 29'})


def test_빠른_비교는_싼_계정부터_한_계정씩_주문서를_만든다():
    """계정마다 다른 건 쿠폰뿐이라 화면가가 싼 계정 하나만 주문서를 만든다(사용자 2026-11-03)."""
    from samba_agent.agents.buyer import quick_batches

    scores = {
        'edelvise06': 34460.0,
        'cannonfort': 34460.0,
        'hwangnol06': 27590.0,
        'roasterydg': 28320.0,
    }
    ranked = ['hwangnol06', 'roasterydg', 'edelvise06', 'cannonfort', 'unread']
    assert quick_batches(ranked, scores) == [[account] for account in ranked]
    assert quick_batches([], {}) == []


def test_단일_상품_색_표기가_달라도_같은_색이면_진행한다():
    """실기 2026-10-02 롯데온 선캡: 주문 옵션 'BLACK ONE', 상품명 'NE3CS11A_BLK' — 선택란 없는 단일 상품."""
    from samba_agent.agents.buyer import single_item_ok

    snap = {
        'order_tab': 't1',
        'cost': 36580,
        'product_name': '우먼 유브이 라이트 선캡 NE3CS11A_BLK',
    }
    assert single_item_ok('BLACK ONE', snap)
    # 이름에 다른 색이 적혀 있으면 막는다
    assert not single_item_ok(
        'BLACK ONE', {**snap, 'product_name': '우먼 유브이 라이트 선캡 NE3CS11A_WHT'}
    )


def test_네이버페이는_확인된_카드만_청구할인을_반영한다():
    from samba_agent.agents.buyer import effective_cost

    assert effective_cost(
        {'method': '네이버페이', 'card': None, 'cost': 97670, 'reward': 977}
    ) == 97670 - 977
    assert effective_cost({'card': '네이버페이 - 현대카드', 'cost': 100000}) == 97300
    assert (
        effective_cost({'card': '네이버페이', 'cost': 100000}) == 100000
    )  # 주문 상세의 결제수단 글자
    assert effective_cost({'card': '네이버페이 - 롯데카드', 'cost': 100000}) == 98000
    # 토스페이도 현대카드(청구할인 2.7%) — 사용자 2026-10-06
    assert effective_cost({'method': '토스페이', 'card': None, 'cost': 100000}) == 97300


def test_목록에_없는_배송지는_스크립트_고장이_아니다():
    from samba_agent.agents.buyer import shipping_not_listed

    assert shipping_not_listed(
        {'ok': False, 'note': '목록에 같은 배송지 없음(이름 라벨 0개, 이름 글자 0곳)'}
    )
    assert shipping_not_listed({'ok': False, 'note': '목록에 없음'})
    # 창을 못 열었거나 다른 사유는 고장일 수 있다 — 수리로 넘긴다
    assert not shipping_not_listed({'ok': False, 'note': '배송지 변경 버튼 없음'})
    assert not shipping_not_listed({'ok': True, 'note': None})


def test_같은_값이면_보유_적립금_많은_계정으로_바꾼다(reg, monkeypatch):
    """사용자 2026-10-03: 동일 조건이면 무신사 적립금 많은 계정 — 같은 값 계정들을 마저 견적해 잔액이 가장 큰 쪽."""
    mus = agent(reg, lambda _p, _m: '{}')
    mus.evidence = []
    mus._quick_scores = {
        'buyer01': 50000.0,
        'buyer02': 50000.0,
        'buyer03': 50000.0,
        'buyer04': 52000.0,
    }
    batches: list[list[str]] = []

    def fake_batch(self, a, accounts):
        batches.append(list(accounts))
        return [
            ('buyer02', {'cost': 50000, 'points_balance': 120000, 'points_used': 20000}),
            ('buyer03', {'cost': 50000, 'points_balance': 300000, 'points_used': 20000}),
        ]

    monkeypatch.setattr(BuyerAgent, '_quote_batch', fake_batch)
    monkeypatch.setattr(BuyerAgent, '_audit_quotes', lambda self, a, q: q)
    monkeypatch.setattr(BuyerAgent, '_payable_only', lambda self, q: q)
    a = assignment(reg)
    quotes = [('buyer01', {'cost': 50000, 'points_balance': 80000, 'points_used': 20000})]
    out = mus._prefer_points_user(
        a, quotes, ['buyer01', 'buyer02', 'buyer03', 'buyer04'], ['buyer01']
    )
    assert batches == [['buyer02', 'buyer03']]  # buyer04 는 값이 달라 안 본다
    assert out == [('buyer03', {'cost': 50000, 'points_balance': 300000, 'points_used': 20000})]

    # 이긴 계정 잔액이 가장 많으면 그대로
    mus.evidence = []
    quotes = [('buyer01', {'cost': 50000, 'points_balance': 500000, 'points_used': 20000})]
    out = mus._prefer_points_user(a, quotes, ['buyer01', 'buyer02', 'buyer03'], ['buyer01'])
    assert out == quotes


@respx.mock
def test_주문서까지_못_간_스냅샷은_고른_선택지로_다시_연다(reg):
    """실기 2026-10-04 롯데온 선물 주문: 주문 옵션 글자로는 스크립트가 못 골라 options 만 돌아왔고(selected·methods 없음),
    모델이 고른 뒤 그대로 진행해 결제수단이 없다며 card_missing 으로 끝났다 — 고른 글자(size)로 다시 열어야 한다."""
    calls: list[dict[str, object]] = []

    def snapshot(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        name = body.get('args', {}).get('name')
        if name == 'musinsa_product_snapshot':
            args = json.loads(body['args'].get('args') or '{}')
            calls.append(args)
            if args.get('size') == '260 ONE':
                return page(
                    json.dumps(
                        {**SNAPSHOT_OK, 'options': ['260 ONE', '265 ONE'], 'selected': '260 ONE'}
                    )
                )
            # 주문 옵션 글자로는 못 골랐다 — 선택지만, 주문서 없음
            return page(
                json.dumps(
                    {
                        'options': ['260 ONE', '265 ONE'],
                        'methods': [],
                        'cost': None,
                        'note': 'option not matched',
                    }
                )
            )
        return route_run_script({'musinsa_set_shipping': SHIPPING_ECHO})(request)

    respx.post(f'{URL}/tool/run_script').mock(side_effect=snapshot)
    respx.post(f'{URL}/tool/get_page').mock(return_value=page('결제수단 선택'))
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    mock_accounts()
    mock_fill_secret()
    a = assignment(reg).model_copy(
        update={'order': ORDER.model_copy(update={'option': '260 FREE'})}
    )
    out = agent(reg, lambda p, m: m(choice='260 ONE', reason='주문 사이즈 260 과 일치'))(a)
    assert out.status == 'ok', out.reason
    assert out.payload['cost'] == 89000
    # 첫 스냅샷은 주문 옵션 글자, 두 번째는 고른 선택지 글자로 열었다
    assert [c.get('size') for c in calls][-1] == '260 ONE'
    assert any('옵션 재선택' == e.label for e in out.evidence)


def test_한_자리_사이즈는_세_자리_코드_선택지와_맞춘다():
    """실기 2026-10-05 롯데온: 주문 'SKB/초콜릿향 3' ↔ 선택지 '003(95) 137,400 1개 남음 (품절임박)'."""
    from samba_agent.agents.buyer import single_digit_code_options

    opts = [
        '003(95) 137,400 1개 남음 (품절임박)',
        '004(100) 137,400 4개 남음',
        '005(105) 137,400',
        '006(110) 137,400',
    ]
    assert single_digit_code_options(opts, 'SKB/초콜릿향 3') == [
        '003(95) 137,400 1개 남음 (품절임박)'
    ]
    assert single_digit_code_options(opts, 'SKB/초콜릿향 4') == ['004(100) 137,400 4개 남음']
    assert single_digit_code_options(opts, 'SKB 7') == []
    # 두 자리 이상 사이즈(95·260)나 소수(7.5)는 이 규칙 밖
    assert single_digit_code_options(opts, '블랙 95') == []
    assert single_digit_code_options(opts, '7.5') == []


def test_롯데온이_거절한_선물_불가_지역은_기억해_다음부터_직배로_본다(tmp_path, monkeypatch):
    """실기 2026-10-07 경북 문경시 동로면 — 제주·도서가 아닌 산간 읍면도 '선물 보내기 불가'로 거절된다."""
    from samba_agent.agents import buyer as b

    monkeypatch.setattr(b, 'GIFT_BLOCKED_FILE', tmp_path / 'gift_blocked_regions.json')
    addr = '경상북도 문경시 동로면 노은리 155-2 동로초등학교 행정실'
    assert not b.gift_blocked_address(addr)
    assert b.region_key(addr) == '문경시 동로면'
    assert b.learn_gift_blocked(addr) == '문경시 동로면'
    assert b.gift_blocked_address(addr)
    assert b.gift_blocked_address('경북 문경시 동로면 노은2길 4')  # 표기가 달라도 같은 지역
    assert not b.gift_blocked_address('경북 문경시 문경읍 새재로 1')  # 다른 읍면은 그대로
    assert b.learn_gift_blocked(addr) == '문경시 동로면'  # 두 번 넣어도 한 줄
    assert len(b._learned_gift_blocked()) == 1
    assert b.gift_blocked_address('제주특별자치도 제주시 1')  # 기존 규칙도 그대로


def test_롯데온_배송_불가_지역은_학습해_다음에_건너뛴다(tmp_path, monkeypatch):
    """실기 2026-10-07 경북 문경시 동로면 — 받는 곳을 골라도 계속하기가 안 넘어간다(성남 주소로 바꾸면 넘어간다)."""
    from samba_agent.agents import buyer as b

    monkeypatch.setattr(b, 'UNDELIVERABLE_FILE', tmp_path / 'lotteon_undeliverable_regions.json')
    addr = '경상북도 문경시 동로면 노은리 155-2 동로초등학교'
    assert not b.lotteon_undeliverable(addr)
    assert b.learn_undeliverable(addr) == '문경시 동로면'
    assert b.lotteon_undeliverable('경북 문경시 동로면 노은2길 4(동로면, 동로초등학교)')
    assert not b.lotteon_undeliverable('경기 성남시 수정구 성남대로 1254')


def test_기존_배송지를_골라_통과해도_결제_직전_주소_대조_열쇠가_만들어진다(reg, monkeypatch):
    """오배송 구멍(2026-10-08): 기존 항목 선택 경로가 열쇠를 안 만들어 엉뚱한 줄이 골라져도 대조 없이 결제됐다."""
    a = agent(reg, lambda p, m: m(choice='260', reason='일치'))
    shipping = {
        'name': '홍길동',
        'address': '인천광역시 서구 연희로28번길 9-12',
        'address_detail': '303호',
    }
    monkeypatch.setattr(a, 'order_type_of', lambda order, snap=None: 'gift')
    monkeypatch.setattr(a, '_fetch_shipping', lambda asg, snap: shipping)
    monkeypatch.setattr(a, '_select_existing_shipping', lambda ship, account: True)
    a._ship_key = '지난주문의열쇠99'  # 앞 주문 것이 남아 있어도
    a._set_shipping(assignment(reg), {}, 'acct')
    assert a._ship_key == road_key(shipping['address']) and a._ship_key != '지난주문의열쇠99'


def test_번지가_상세주소에_있는_포이즌_주문도_주소_대조_열쇠가_만들어진다(reg, monkeypatch):
    """실기 2026-12-22 8921: 주소 칸은 동까지, 상세주소 칸에 주소 전체 — 열쇠가 비어 Skydive 주문서 대조에서 멈췄다."""
    a = agent(reg, lambda p, m: m(choice='260', reason='일치'))
    shipping = {'name': 'POIZON KR', 'address': '인천광역시 서구 원창동',
                'address_detail': '인천광역시 서구 원창동 488 로지스허브 9층910호'}
    monkeypatch.setattr(a, 'order_type_of', lambda order, snap=None: 'gift')
    monkeypatch.setattr(a, '_fetch_shipping', lambda asg, snap: shipping)
    monkeypatch.setattr(a, '_select_existing_shipping', lambda ship, account: True)
    a._set_shipping(assignment(reg), {}, 'acct')
    assert a._ship_key == '원창동488'


def test_스케쳐스는_고정_까대기가_아니고_정가로_정한다(reg):
    """사용자 2026-11-05: 무조건 까대기는 르무통·데상트뿐. 스케쳐스는 정가 ≤ 결제액이면 까대기, 정가 > 결제액이면 직배."""
    from samba_agent.agents.buyer import is_fixed_kkadaegi

    skx = OrderRef(
        order_no='S1',
        source='MUSINSA',
        seller='쿠팡',
        sku='매장정품 스케쳐스USA 여성 브리드 이지 슬립인스 SC0WFCFX011 BBK / 240',
        qty=1,
        sale_price=104800,
    )
    assert not is_fixed_kkadaegi(skx)
    a = agent(reg, lambda p, m: m(choice='260', reason='일치'))
    assert a.order_type_of(skx, {'normal_price': 90300}) == 'kkadaegi'
    assert a.order_type_of(skx.model_copy(update={'sale_price': 80000}), {'normal_price': 90300}) == 'direct'


@pytest.mark.parametrize('source', ['MUSINSA', 'LOTTEON', 'SSG'])
@pytest.mark.parametrize('sku', [
    '르무통 메이트 블랙', 'LEMOUTON MATE BLACK', 'lemouton mate', '데상트 운동화', 'DESCENTE shoes',
    '매장정품 노스페이스 THE NORTH FACE NJ5JR66B 남성 무브프리 자켓', '노스 페이스 눕시', 'THE NORTH FACE NUPTSE',
    '코오롱스포츠 경량 패딩', 'KOLON SPORT 자켓', '뉴발란스 993', 'NEW BALANCE 530', '뉴 발란스 운동화',
])
def test_지정_브랜드는_항상_까대기다(reg, source, sku):
    from samba_agent.agents.buyer import is_fixed_kkadaegi

    order = OrderRef(order_no='LM1', source=source, seller='쿠팡', sku=sku, qty=1)
    assert is_fixed_kkadaegi(order)
    a = agent(reg, lambda p, m: m(choice='260', reason='일치'))
    assert a.order_type_of(order, {'normal_price': 0}) == 'kkadaegi'


@pytest.mark.parametrize('sku', ['나이키 에어포스', '아디다스 운동화', 'FILAMENT shirt'])
def test_다른_브랜드는_고정_까대기로_오인하지_않는다(sku):
    from samba_agent.agents.buyer import is_fixed_kkadaegi

    assert not is_fixed_kkadaegi(
        OrderRef(order_no='OTHER', source='MUSINSA', seller='쿠팡', sku=sku, qty=1)
    )


def test_나이키_옛_품번은_공백으로_띄어_써도_모델코드로_읽는다():
    from samba_agent.agents.buyer import model_code_of

    assert (
        model_code_of('매장정품 나이키 여성 MD 러너 2 749869 018 1000772401752 [240]')
        == '749869-018'
    )
    assert model_code_of('나이키 덩크 로우 HF5441-100') == 'HF5441-100'
    assert model_code_of('상품 1000772401752') != '1000772401-752'


def test_숫자_조각은_숫자_경계로만_맞춘다_EU44_는_44_5_가_아니다():
    """실기 2026-10-09 롯데온 라코스테: 주문 'EU 화이트-407 EU 44' 에 '290(44.5/UK10)' 을 골랐다."""
    from samba_agent.agents.buyer import matching_options

    opts = ['250(39.5/UK6) 98,100', '280(43/UK9) 98,100', '290(44.5/UK10) 98,100']
    assert matching_options(opts, 'EU 화이트-407 EU 44') == []
    with_44 = opts + ['285(44/UK9.5) 98,100']
    assert matching_options(with_44, 'EU 화이트-407 EU 44') == ['285(44/UK9.5) 98,100']


def test_롯데온_선물은_소싱처_상품명_줄의_고정_브랜드로도_까대기다(reg):
    """판매 상품명에 브랜드가 없어도 롯데온 정가 스크립트가 읽은 상품명 줄에 데상트가 있으면 까대기(2026-11-05)."""
    order = OrderRef(order_no='D9', source='LOTTEON', seller='쿠팡', sku='남성 경량 패딩 / 100', qty=1, sale_price=50000)
    a = agent(reg, lambda p, m: m(choice='260', reason='일치'))
    a.spec = a.spec.model_copy(update={'name': 'buyer.lotteon'}) if hasattr(a.spec, 'model_copy') else a.spec
    from samba_agent.agents.buyer import KKADAEGI_BRANDS

    assert KKADAEGI_BRANDS.search('롯데백화점 데상트 남성 경량 패딩')


def test_옵션_없는_주문은_주문서가_열렸으면_단일_상품이다():
    # 실기 2026-10-16 SSG 나이키 선글라스(주문 옵션 없음) — 옵션 목록을 못 읽었다며 멈췄다
    from samba_agent.agents.buyer import single_item_ok

    assert single_item_ok(None, {'order_tab': 't1', 'cost': 9000})
    assert single_item_ok('', {'order_tab': 't1', 'cost': 9000})
    assert not single_item_ok(None, {'cost': 9000})  # 주문서가 안 열렸으면 아니다
    assert not single_item_ok(None, {'order_tab': 't1', 'cost': 0})  # 원가를 못 읽었으면 아니다


def test_결제_항목_조회가_나중에_실패해도_비교_때_읽은_값을_쓴다():
    """계정 비교 때 읽은 결제 제공자를 기억해 최종 단계 조회 실패로 무신사머니가 빠지지 않게 한다."""
    from samba_agent.agents import buyer as buyer_mod
    from samba_agent.agents.base import AgentFailure

    agent = buyer_mod.BuyerAgent.__new__(buyer_mod.BuyerAgent)
    agent.spec = type('S', (), {'name': 'buyer.musinsa'})()
    agent._home = lambda: 'https://www.musinsa.com'
    state = {'fail': False}

    def tool(_name, **_kw):
        if state['fail']:
            raise AgentFailure('needs_ai', 'bridge hiccup', None)
        return '[]'

    agent.tool = tool
    import samba_agent.agents.buyer as bm

    orig = bm.parse_account_payments
    bm.parse_account_payments = lambda _raw, _acc: {'site', 'toss'}
    try:
        assert agent._payable_providers('acc1') == {'site', 'toss'}
        state['fail'] = True
        assert agent._payable_providers('acc1') == {'site', 'toss'}
        assert agent._payable_providers('other') is None
    finally:
        bm.parse_account_payments = orig


def test_색에만_붙은_첫_사이즈_후보로_다른_사이즈를_고르지_않는다():
    """2단 옵션 목록이 ['02블랙 S', 'M'] 처럼 첫 사이즈만 색에 붙어도 M 주문에 S 를 고르면 안 된다(실기 2026-10-18)."""
    from samba_agent.agents.buyer import matching_options

    assert matching_options(['02블랙 S', 'M'], '02블랙 / M') == ['M']
    assert matching_options(['02블랙 S', 'M'], '02블랙 / S') == ['02블랙 S']
    assert matching_options(['02블랙 S', '02블랙 M'], '02블랙 / M') == ['02블랙 M']
    # M 이 품절이면 S 로 대신하지 않는다
    assert matching_options(['02블랙 S', 'M (품절)'], '02블랙 / M') == []


def test_키마스터_조회가_탭_불일치로_거절되면_그_사이트_탭을_잡고_다시_묻는다() -> None:
    """교차 비교(SSG)가 앞에 있어 list_accounts 가 거절되면 L.PAY(site)가 빠져 롯데카드가 후보에서 사라졌다(실기 2026-10-22)."""
    import json as _json

    from samba_agent.agents import buyer as buyer_mod

    agent = buyer_mod.BuyerAgent.__new__(buyer_mod.BuyerAgent)
    agent.spec = type('S', (), {'name': 'buyer.lotteon'})()
    agent._home = lambda: 'https://www.lotteon.com/'
    calls: list[tuple[str, dict[str, object]]] = []
    state = {'focused': False}

    def tool(name: str, **kw: object) -> str:
        calls.append((name, kw))
        if name == 'list_tabs':
            return _json.dumps(
                [
                    {'id': 't1', 'kind': 'tab', 'url': 'https://department.ssg.com/x'},
                    {'id': 't2', 'kind': 'tab', 'url': 'https://www.lotteon.com/p/order/orderSheet/one/payments'},
                ]
            )
        if name == 'switch_tab':
            state['focused'] = kw.get('id') == 't2'
            return 'ok'
        if name == 'list_accounts':
            if not state['focused']:
                return _json.dumps({'accounts': [], 'note': 'refused: host must match the current tab'})
            return _json.dumps([{'label': 'edelvise06', 'payments': ['site', 'naver', 'kakao']}])
        raise AssertionError(name)

    agent.tool = tool
    assert agent._payable_providers('edelvise06') == {'site', 'naver', 'kakao'}
    assert ('switch_tab', {'id': 't2'}) in calls


@pytest.mark.parametrize('source', ['LOTTEON', 'SSG'])
def test_롯데온_SSG_스케쳐스는_정가_이하로_팔면_까대기_비싸게_사면_선물(reg, source):
    """실기 2026-11-09 3481883950 엣지라이더: 정가 63,360 ≤ 결제 88,700 인데 선물로 샀다(11-08 수정이 정가 비교까지 지움)."""
    skx = OrderRef(
        order_no='S2',
        source=source,
        seller='GS샵',
        sku='매장정품 스케쳐스 SKECHERS 여성 엣지라이더 SL0WPCFY353 여성운동화',
        qty=1,
        sale_price=88700,
    )
    spec = reg[f'buyer.{source.lower()}']
    a = BuyerAgent(
        spec, BridgeClient(URL, 'a' * 64, allowed=spec.tools, busy_wait_s=0.0), lambda _p, _m: '{}'
    )
    assert a.order_type_of(skx, {'normal_price': 63360}) == 'kkadaegi'
    assert a.order_type_of(skx.model_copy(update={'sale_price': 60000}), {'normal_price': 63360}) == 'gift'
    # 브랜드 글자 없이 품번만 있어도 스케쳐스다
    bare = skx.model_copy(update={'sku': '여성 엣지라이더 SL0WPCFY353'})
    assert a.order_type_of(bare, {'normal_price': 63360}) == 'kkadaegi'
    # 아디다스는 정가 비교 안 함 — 무조건 선물(11-08 프레데터)
    adi = skx.model_copy(update={'sku': '아디다스 프레데터 축구화', 'sale_price': 91900})
    assert a.order_type_of(adi, {'normal_price': 87200}) == 'gift'


def test_무신사_한글_색은_영문_선택지_표기로_넘긴다():
    """실기 2026-11-09 4730: 'EU 코코아 EU 36 · KR 230' 이 COCOA 선택지를 못 골랐다."""
    from samba_agent.agents.buyer import musinsa_color_en, snapshot_args

    assert musinsa_color_en('EU 코코아 EU 36 · KR 230') == 'EU 코코아 COCOA EU 36 · KR 230'
    assert musinsa_color_en('03브라운 / S') == '03브라운 BROWN / S'
    assert musinsa_color_en('블랙 270') == '블랙 270'
    # 락피쉬 앵클 부츠: 주문 '초콜렛' 은 무신사 영문 선택지 CHOCO (실기 2026-12-16)
    assert musinsa_color_en('EU 초콜렛 EU 38 · KR 240') == 'EU 초콜렛 CHOCO EU 38 · KR 240'
    assert musinsa_color_en('초콜릿 230') == '초콜릿 CHOCO 230'
    order = OrderRef(order_no='C1', source='MUSINSA', seller='쿠팡', sku='클로그', option='코코아 230', qty=1)
    assert json.loads(snapshot_args('buyer.musinsa', order))['size'] == '코코아 COCOA 230'
    assert json.loads(snapshot_args('buyer.lotteon', order))['size'] == '코코아 230'


def test_무신사_옵션_선택안함은_없음으로_넘긴다():
    """실기 2026-11-10 20261109C14534: '옵션:선택안함' 을 키링 옵션 중에서 고르려다 멈췄다."""
    from samba_agent.agents.buyer import snapshot_args

    order = OrderRef(order_no='N1', source='MUSINSA', seller='롯데홈쇼핑', sku='백팩', option='옵션:선택안함', qty=1)
    assert json.loads(snapshot_args('buyer.musinsa', order))['size'] == '없음'
    assert json.loads(snapshot_args('buyer.musinsa', order.model_copy(update={'option': '선택안함'})))['size'] == '없음'
    assert json.loads(snapshot_args('buyer.musinsa', order.model_copy(update={'option': '블랙 270'})))['size'] == '블랙 270'


def test_롯데온_상품명_줄은_공유하기_뒤_제목만_본다():
    """실기 2026-11-10: 스케쳐스 상품 화면 앞 메뉴의 '뉴발란스' 가 잡혀 5개 브랜드로 오판될 뻔했다."""
    from samba_agent.agents.buyer import KKADAEGI_BRANDS, lotteon_title_of_head

    head = ('뉴발란스 아식스 브랜드관 카테고리 경로 정보 홈여성패션신발운동화 찜해제 공유하기 롯데백화점 '
            '스케쳐스USA [패세라]스케쳐스 여성 메모리폼 스니커즈 우노코트')
    title = lotteon_title_of_head(head)
    assert '우노코트' in title and not KKADAEGI_BRANDS.search(title)
    assert KKADAEGI_BRANDS.search(lotteon_title_of_head('메뉴 공유하기 롯데백화점 노스페이스 눕시'))
    assert lotteon_title_of_head('메뉴만 있는 글 뉴발란스') == ''


def test_사이트가_가린_받는분_이름도_같은_사람으로_본다():
    """실기 2026-11-10 롯데온 선물: 되읽은 이름 '장순O'."""
    from samba_agent.agents.buyer import _same_name

    assert _same_name('장순희', '장순O')
    assert _same_name('장순희', '장*희')
    assert not _same_name('장순희', '김순O')
    assert not _same_name('장순희', 'OOO')
    assert not _same_name('장순희', '장순')


def test_롯데온은_받는분_이름_띄어쓰기를_뺀다():
    """실기 2026-11-10: 영문 이름 'Mike Jackson' 이 저장 확인에서 끝 단어만 읽혀 멈췄다."""
    from samba_agent.agents.buyer import shipping_for_source

    s = {'name': 'Mike Jackson', 'address': 'x'}
    assert shipping_for_source(s, 'lotteon')['name'] == 'MikeJackson'
    assert shipping_for_source({'name': '홍길동'}, 'lotteon')['name'] == '홍길동'
    assert shipping_for_source(s, 'musinsa')['name'] == 'Mike Jackson'


def test_상세주소가_비면_도로명_건물번호_뒤를_상세로_옮긴다():
    """실기 2026-11-10 롯데온 20261110101712810:001: 동·호수가 붙은 주소로 검색해 결과 없음."""
    from samba_agent.agents.buyer import split_road_detail

    s = split_road_detail({'address': '부산광역시 해운대구 우동 해운대해변로 298 101동 1203호(우동)', 'address_detail': ''})
    assert s['address'] == '부산광역시 해운대구 우동 해운대해변로 298'
    assert s['address_detail'] == '101동 1203호'
    keep = {'address': '서울 중구 세종대로 110', 'address_detail': '3층'}
    assert split_road_detail(keep) == keep
    only = {'address': '서울 중구 세종대로 110', 'address_detail': ''}
    assert split_road_detail(only) == only


def test_지번_주소도_번지_뒤를_상세로_옮긴다():
    from samba_agent.agents.buyer import split_road_detail

    s = split_road_detail({'address': '서울특별시 영등포구 영등포동7가 237 101동 1203호(영등포동7가)', 'address_detail': ''})
    assert s['address'] == '서울특별시 영등포구 영등포동7가 237'
    assert s['address_detail'] == '101동 1203호'


def test_무신사_옵션_이름표를_떼고_넘긴다():
    from samba_agent.agents.buyer import snapshot_args

    order = OrderRef(order_no='N2', source='MUSINSA', seller='롯데홈쇼핑', sku='가방', option='옵션:14 Inch', qty=1)
    assert json.loads(snapshot_args('buyer.musinsa', order))['size'] == '14 Inch'


def test_남성_상품의_글자_사이즈_주문은_남성_표의_숫자_옵션과_맞춘다():
    from samba_agent.agents.buyer import men_size_table_options

    opts = [
        '[품절] 95 95,400 품절',
        '[품절] 100 95,400 품절',
        '105 95,400 1개 남음 (품절임박)',
        '110 95,400 1개 남음 (품절임박)',
        '[품절] 115 95,400 품절',
    ]
    name = '컨버스 자켓 남성용 아웃도어 멀티포켓 카라 검정 재킷'
    # 2XL → 110
    assert men_size_table_options(opts, '블랙 2XL', name) == ['110 95,400 1개 남음 (품절임박)']
    # XL → 105
    assert men_size_table_options(opts, '블랙 XL', name) == ['105 95,400 1개 남음 (품절임박)']
    # 여성 상품·성별 표기 없는 상품·숫자가 든 주문 옵션은 이 규칙을 쓰지 않는다
    assert men_size_table_options(opts, '블랙 2XL', '여성 패딩 자켓') == []
    assert men_size_table_options(opts, '블랙 2XL', '컨버스 자켓') == []
    assert men_size_table_options(opts, '블랙 2XL 110', name) == []
    # 표의 숫자가 품절이면 고르지 않는다
    assert men_size_table_options(opts, '블랙 3XL', name) == []


def test_purchase_limit_suspected_only_when_order_form_never_opened() -> None:
    # 옵션 칸이 없는 상품: 구매하기가 주문서로 안 넘어가고 '1인당 최대 N개' 안내만 있으면 구매 한도(실기 2026-11-23 6302)
    assert purchase_limit_suspected({'options': [], 'selected': '', 'cost': None, 'lim': True})
    # 주문서가 열려 원가·옵션을 읽었으면 한도가 아니다(안내 문구는 정상 상품에도 있다)
    assert not purchase_limit_suspected(
        {'options': ['NE3CS51B'], 'selected': 'ONE', 'cost': 28860, 'lim': True}
    )
    assert not purchase_limit_suspected({'options': [], 'selected': '', 'cost': 28860, 'lim': True})
    # 한도 안내가 없으면 옵션 못 읽음은 다른 사유다
    assert not purchase_limit_suspected({'options': [], 'selected': '', 'cost': None, 'lim': False})


def test_selected_color_conflict_blocks_even_after_bare_size_reselect():
    # 실기 2026-11-23 6276: AI 가 'ONE' 만 골라 다시 열면 재선택 글자 포함 검사가 색을 안 봐서 크림이 통과했다
    agent = object.__new__(BuyerAgent)
    agent._reselected = {'BLACK ONE': 'ONE'}
    assert agent._selected_matches('CRE(CREAM) ONE', 'BLACK ONE') is False


def test_color_filter_rejects_bare_size_when_listed_colors_miss_the_ordered_color():
    # 실기 2026-11-23 6276: 목록 'CRE(CREAM) ONE, CRE(CREAM), ONE, ONE' 에 BLACK 이 없는데 'ONE' 만 골라 크림이 결제됐다
    opts = ['CRE(CREAM) ONE', 'CRE(CREAM)', 'ONE', 'ONE']
    assert option_color_filter('BLACK ONE', opts, ['ONE']) == []
    assert option_color_filter('BLACK ONE', opts, ['CRE(CREAM) ONE']) == []


def test_color_filter_keeps_same_color_and_single_color_products():
    assert option_color_filter('BLACK ONE', ['BLK(BLACK) ONE', 'CRE(CREAM) ONE'], ['BLK(BLACK) ONE']) == ['BLK(BLACK) ONE']
    # 목록에 색이 전혀 없는 상품(색이 하나뿐)은 사이즈만 맞으면 통과한다
    assert option_color_filter('블랙 ONE', ['ONE'], ['ONE']) == ['ONE']
    # 주문에 색이 없으면 건드리지 않는다
    assert option_color_filter('270', ['CRE(CREAM) 270'], ['CRE(CREAM) 270']) == ['CRE(CREAM) 270']
    # 넓힌 색 이름(올리브·라일락)도 대조한다
    assert option_color_filter('올리브 M', ['LILAC M'], ['LILAC M']) == []


def test_무신사_주문서의_앞_0_붙은_세_자리_사이즈는_주문_사이즈와_같다():
    # 실기 2026-12-11 무신사 노스페이스 다운 자켓 21315237006813299: '그레이 M · KR 95' 주문에 맞게 담긴 '095(M)' 을 불일치로 멈췄다
    agent = object.__new__(BuyerAgent)
    agent._reselected = {}
    assert agent._selected_matches('095(M)', '그레이 M · KR 95') is True
    # 다른 사이즈는 여전히 다르다
    assert agent._selected_matches('100(L)', '그레이 M · KR 95') is False
    assert agent._selected_matches('090(S)', '그레이 M · KR 95') is False


def test_29cm_주문서의_LG는_L_사이즈다():
    # 실기 2026-11-25 29CM 21315230448703299: '화이트 L' 주문이 주문서 '화이트-LG' 라서 불일치로 멈췄다
    agent = object.__new__(BuyerAgent)
    agent._reselected = {}
    assert agent._selected_matches('화이트-LG', '화이트 L') is True
    # 다른 사이즈·다른 색은 여전히 다르다
    assert agent._selected_matches('화이트-MD', '화이트 L') is False
    assert agent._selected_matches('블랙-LG', '화이트 L') is False


def test_당근_주문은_손님_주소가_없으면_까대기로_본다():
    # 실기 2026-11-25 FMIB261125061555PGJD7P: 태그가 비어 직배로 읽혀 '배송지를 받지 못했다' 로 멈췄다
    agent = object.__new__(BuyerAgent)
    agent.spec = type('S', (), {'name': 'buyer.musinsa'})()
    agent._shipping_fn = lambda key, kind: {'name': '', 'address': ''}
    agent._order_type_noted = None
    agent.evidence = []
    order = OrderRef(order_no='FMIB1', source='무신사', seller='당근마켓', sku='티셔츠 100', qty=1)
    assert agent._daangn_without_address(order) is True
    assert agent.order_type_of(order, {}) == 'kkadaegi'
    # 주소가 있으면 예전 판정 그대로
    agent._shipping_fn = lambda key, kind: {'name': '김', 'address': '서울'}
    assert agent._daangn_without_address(order) is False
    # 당근이 아니면 건드리지 않는다
    other = OrderRef(order_no='A2', source='무신사', seller='쿠팡', sku='SKU', qty=1)
    agent._shipping_fn = lambda key, kind: {'name': '', 'address': ''}
    assert agent._daangn_without_address(other) is False


def test_번개장터_주문은_주소_없이_사무실_까대기다():
    # 실기 2026-12-07 105502467: 무신사 항상 직배 규칙에 걸려 '배송지를 받지 못했다' 로 멈췄다(사장님 12-08)
    from samba_agent.agents.buyer import is_bunjang_seller, margin_shipping_fee_for

    agent = object.__new__(BuyerAgent)
    agent.spec = type('S', (), {'name': 'buyer.musinsa'})()
    agent._shipping_fn = lambda key, kind: {'name': '', 'address': ''}
    agent._order_type_noted = None
    agent.evidence = []
    order = OrderRef(order_no='105502467', source='무신사', seller='번개장터', sku='SKU 100', qty=1)
    assert is_bunjang_seller('번개장터') is True
    assert is_bunjang_seller('쿠팡') is False
    assert agent.order_type_of(order, {}) == 'kkadaegi'
    # 마진 예상 배송비: 번개장터 2,300원, 당근 0원, 그 밖 까대기 2,500원
    assert margin_shipping_fee_for(order, 'kkadaegi') == 2300.0
    daangn = OrderRef(order_no='FMIB2', source='무신사', seller='당근마켓', sku='SKU', qty=1)
    assert margin_shipping_fee_for(daangn, 'kkadaegi') == 0.0
    other = OrderRef(order_no='A3', source='무신사', seller='쿠팡', sku='SKU', qty=1)
    assert margin_shipping_fee_for(other, 'kkadaegi') == 2500.0


@pytest.mark.parametrize('seller', ['번개장터', 'Bunjang', '당근마켓', 'daangn'])
@pytest.mark.parametrize('spec_name', ['buyer.musinsa', 'buyer.lotteon'])
@pytest.mark.parametrize('address', ['', '서울시 강남구 1-1'])
def test_번개장터_당근_주문은_소싱처와_주소에_상관없이_까대기다(seller, spec_name, address):
    # 사장님 2026-12-08: 번개장터·당근마켓 판매는 손님 배송지와 상관없이 전부 사무실 배송
    from samba_agent.agents.buyer import ships_to_office_always

    agent = object.__new__(BuyerAgent)
    agent.spec = type('S', (), {'name': spec_name})()
    agent._shipping_fn = lambda key, kind: {'name': '김', 'address': address}
    agent._order_type_noted = None
    agent.evidence = []
    order = OrderRef(order_no='X1', source='소싱', seller=seller, sku='SKU 100', qty=1, order_type='direct')
    assert ships_to_office_always(seller) is True
    assert agent.order_type_of(order, {}) == 'kkadaegi'


def test_ships_to_office_always_그_밖_판매처는_아니다():
    from samba_agent.agents.buyer import ships_to_office_always

    assert ships_to_office_always('쿠팡') is False
    assert ships_to_office_always('') is False
    assert ships_to_office_always(None) is False


def test_번개장터_당근_까대기_마진_배송비():
    from samba_agent.agents.buyer import margin_shipping_fee_for

    bunjang = OrderRef(order_no='B1', source='롯데온', seller='번개장터', sku='SKU', qty=1)
    daangn = OrderRef(order_no='D1', source='롯데온', seller='당근마켓', sku='SKU', qty=1)
    assert margin_shipping_fee_for(bunjang, 'kkadaegi') == 2300.0
    assert margin_shipping_fee_for(daangn, 'kkadaegi') == 0.0


def test_마린_블루_주문은_네이비_주문서와_같은_색이다():
    # 실기 2026-11-25 21315230657793299: 무신사 리복 패딩(네이비 단색)에 '마린 블루 S' 주문이 색 불일치로 멈췄다
    agent = object.__new__(BuyerAgent)
    agent._reselected = {}
    agent.evidence = []
    agent.spec = type('S', (), {'name': 'buyer.musinsa'})()
    assert agent._selected_matches('네이비 S', '마린 블루 S') is True
    # 진짜 다른 색·사이즈는 여전히 막는다
    assert agent._selected_matches('블랙 S', '마린 블루 S') is False
    assert agent._selected_matches('네이비 M', '마린 블루 S') is False


def test_SSG_대표단품은_선택란_없는_단일상품으로_본다():
    # 실기 2026-11-26 SSG 엠포리오아르마니 타이 — 주문 옵션 '대표단품 FREE'
    from samba_agent.agents.buyer import single_item_ok

    snap = {'order_tab': True, 'cost': 178200, 'product_name': '매장정품 엠포리오아르마니 남성 도트 패턴 실크 타이'}
    assert single_item_ok('대표단품 FREE', snap)
    assert not single_item_ok('대표단품 FREE', {**snap, 'order_tab': False})


def test_SSG_선물포장_쇼핑백_신청_칸은_옵션_후보가_아니다():
    # 실기 2026-11-26 SSG 엠포리오아르마니 타이 — 옵션 후보로 잡혀 '대표단품 FREE' 주문에 골라졌다
    from samba_agent.agents.buyer import _ADDON_OPTION_RE

    assert _ADDON_OPTION_RE.search('신세계백화점 엠포리오아르마니 남성 도트 패턴 실크 타이/A516151007 선물포장 & 쇼핑백 신청')
    assert not _ADDON_OPTION_RE.search('BLACK 270')


def test_number_letter_size_matches_zero_padded_option() -> None:
    """주문 '슬레이트 85/XS' ↔ 선택지 '085' — 숫자/글자 사이즈를 앞에 0 붙은 숫자와 맞춘다(2026-11-28 노스페이스)."""
    from samba_agent.agents.buyer import number_letter_size_options

    opts = ['085', '090', '095', '100', '105', '110']
    assert number_letter_size_options(opts, '슬레이트 85/XS') == ['085']
    assert number_letter_size_options(opts, '95/M') == ['095']
    # 품절 표시가 붙은 후보는 고르지 않는다
    assert number_letter_size_options(['085 품절', '090'], '85/XS') == []
    # 숫자만 있는 주문 옵션이나 글자만 있는 옵션은 이 규칙이 아니다
    assert number_letter_size_options(opts, '85') == []
    assert number_letter_size_options(opts, 'XS') == []
    # 같은 숫자가 여러 후보에 걸리면 고르지 않는다
    assert number_letter_size_options(['085', '85'], '85/XS') == []
    # 다른 숫자에 걸리지 않는다(185 ≠ 85)
    assert number_letter_size_options(['185', '090'], '85/XS') == []


def test_롯데온_무신사_포이즌은_늘_직배다() -> None:
    """사용자 2026-11-29: 사무실 까대기·롯데온 선물하기 없이 해당 주소지로 직접 보낸다."""
    from samba_agent.agents.buyer import ships_direct_always

    assert ships_direct_always('lotteon', '쿠팡')
    assert ships_direct_always('musinsa', 'KT알파쇼핑(441399)')
    assert ships_direct_always('lotteon', 'poison(enclehhg@naver.com)')
    assert ships_direct_always('ssg', 'poison(enclehhg@naver.com)')  # 포이즌 판매건은 소싱처와 무관
    assert ships_direct_always('abcmart', '포이즌')
    # 그 밖의 소싱처·판매자는 기존 규칙(정가 비교·브랜드·선물)을 그대로 따른다
    assert not ships_direct_always('ssg', '쿠팡')
    assert not ships_direct_always('abcmart', 'KT알파쇼핑(441399)')
    assert ships_direct_always('lotteon', None)  # 롯데온은 판매자가 비어도 직배


@pytest.fixture(autouse=True)
def _legacy_order_type_rules(request, monkeypatch):
    """까대기·선물·정가 비교 규칙 시험은 '항상 직배' 규칙(2026-11-29)이 걸리지 않는 소싱처 기준으로 남겨 둔다.

    롯데온·무신사 소싱 주문과 포이즌 판매 주문은 이제 늘 직배라 이 시험들의 대상이 아니다(SSG·ABC마트 등은 그대로).
    새 규칙 시험(이름에 '늘_직배')만 규칙을 켠 채로 돈다.
    """
    if '늘_직배' in request.node.name:
        return
    import samba_agent.agents.buyer as buyer_mod

    monkeypatch.setattr(buyer_mod, 'ships_direct_always', lambda source_key, seller: False)


def test_포이즌_수령지_옛지번과_새도로명은_같은_곳이다():
    """인천 서구 원창동 488 로지스허브 = 서해구 원석로 196(행정구역 개편, 사용자 2026-11-29) — 대조에서 걸리지 않는다."""
    from samba_agent.agents.buyer import key_in_text, road_key, road_key_variants, shipping_matches

    old = {
        'name': 'POIZON KR',
        'address': '인천광역시 서구 원창동 488',
        'address_detail': '로지스허브 9층910호',
    }
    new = {'name': 'POIZON KR', 'address': '인천 서해구 원석로 196', 'address_detail': '9층910호'}
    assert shipping_matches(old, new)
    assert shipping_matches(new, old)
    assert road_key_variants(road_key(old['address'])) == {'원창동488', '원석로196'}
    assert key_in_text('원창동488', '배송정보인천서해구원석로1969층910호')
    assert key_in_text('원석로196', '배송정보인천서구원창동488')
    # 다른 건물은 여전히 다르다
    other = {'name': 'POIZON KR', 'address': '인천 서해구 원석로 197', 'address_detail': '9층910호'}
    assert not shipping_matches(old, other)
    assert not key_in_text('원창동488', '배송정보인천서해구원석로197')


def test_SSG_포이즌_수령지는_새_도로명으로_넣는다():
    """SSG 주소검색은 옛 지번(서구 원창동 488)이 0건이다 — 새 도로명(서해구 원석로 196)으로 바꿔 넣는다.

    실기 2026-12-14 21315238518413299: '주소 검색 결과 없음' 으로 배송지 입력 실패.
    """
    from samba_agent.agents.buyer import shipping_for_source, shipping_matches

    raw = {
        'name': 'POIZON KR',
        'address': '인천광역시 서구 원창동',
        'address_detail': '인천광역시 서구 원창동 488 로지스허브 9층910호',
    }
    got = shipping_for_source(raw, 'ssg')
    assert got['address'] == '인천광역시 서해구 원석로 196'
    assert got['address_detail'] == '로지스허브 9층910호'
    assert got['name'] == 'POIZON KR'
    # SSG 폼이 되읽어 준 모양(실측 2026-12-14)과 대조가 통과해야 한다
    applied = {
        'name': 'POIZON KR',
        'address': '인천광역시 서해구 원석로196, ',
        'address_detail': '로지스허브 9층910호 (원창동)',
        'postal_code': '22769',
    }
    assert shipping_matches(got, applied)
    # 번지가 상세주소로 갈라지지 않고 주소 칸에 온 경우도 같다
    joined = {'name': 'POIZON KR', 'address': '인천 서구 원창동 488', 'address_detail': '9층910호'}
    assert shipping_for_source(joined, 'ssg')['address'] == '인천광역시 서해구 원석로 196'
    # 다른 번지·다른 소싱처는 그대로 둔다
    other = {'name': '홍길동', 'address': '인천 서구 원창동 488-3', 'address_detail': '1호'}
    assert shipping_for_source(other, 'ssg') == other
    assert shipping_for_source(raw, 'musinsa') == raw


def test_포이즌_수령지는_기존_주소록_칸을_고른다():
    """POIZON KR·원창동 488·원석로 196 은 포이즌 수령지다 — 롯데온 주소록 2번 칸을 입력 없이 고른다(사용자 2026-11-29)."""
    from samba_agent.agents.buyer import is_poizon_destination

    assert is_poizon_destination({'name': 'POIZON KR', 'address': '아무 주소'})
    assert is_poizon_destination({'name': 'POIZONKR', 'address': '인천광역시 서구 원창동 488'})
    assert is_poizon_destination({'name': '홍길동', 'address': '인천 서해구 원석로 196'})
    assert not is_poizon_destination({'name': '홍길동', 'address': '서울 중구 세종대로 110'})
    assert not is_poizon_destination({'name': '', 'address': ''})


def test_검증기는_포이즌_옛지번과_새도로명을_같은_주소로_본다():
    """삼바는 '서구 원창동 488 · 로지스허브 9층910호', 롯데온 주문 상세는 '서해구 원석로 196 9층910호' — 같은 곳이다(2026-11-29)."""
    from samba_agent.agents.verifier import _detail_found, _identity_address_key as key

    actual = key('인천 서해구 원석로 196 9층910호')
    assert _detail_found(actual, key('인천광역시 서구 원창동 488'), 'direct')
    assert _detail_found(actual, key('로지스허브 9층910호'), 'direct')
    other = key('인천 서해구 원석로 197 9층910호')
    assert not _detail_found(other, key('인천광역시 서구 원창동 488'), 'direct')


def test_바지_허리_기장_표기는_허리_숫자_후보로_좁힌다():
    """29CM 배럴 팬츠 '블루 28/30' — 선택지 24~30(허리 인치)에서 28 과 30 이 둘 다 후보라 needs_ai 로 멈췄다(2026-12-04)."""
    from samba_agent.agents.buyer import waist_length_options

    opts = ['24', '25', '26', '27', '28', '29', '30']
    name = '아디다스 오리지널스 빈티지 블루 색상 여성 데님 팬츠 [블루 28/30]'
    assert waist_length_options(['28', '30'], '블루 28/30', name) == ['28']
    # 허리가 선택지에 없으면 기장 숫자로 대신하지 않는다
    assert waist_length_options(['30'], '블루 28/30', name) == []
    # 바지가 아닌 상품·허리/기장 표기가 아닌 옵션은 건드리지 않는다
    assert waist_length_options(opts, '블루 28/30', '아디다스 운동화') == []
    assert waist_length_options(opts, '블루 28', name) == []
    assert waist_length_options(opts, '블루 30/30', name) == []


# ---- 비밀번호 변경 안내 화면(패션플러스 /auth/update-password, 실기 2026-12-09) — 전부 mock, 실제 로그인·결제 없음 ----
FP_HOME = 'https://www.fashionplus.co.kr/'
FP_NOTICE = 'https://www.fashionplus.co.kr/auth/update-password?redirect_to=https%3A%2F%2Fwww.fashionplus.co.kr%2F'
FP_TAB = 'aaaaaaaa-0001'
FP_NOTICE_TITLE = '비밀번호 변경 - 패션플러스'


class NoticeApp:
    """앱 도구 흉내 — 확인 탭 주소를 들고 있다가 run_js 의 '다음에 변경' 클릭이 오면 홈으로 옮긴다."""

    def __init__(self, url, logins, *, click_moves=True, click_result=None, title='패션플러스'):
        self.url = url
        self.title = title
        self.logins = list(logins)
        self.click_moves = click_moves
        self.click_result = click_result if click_result is not None else {'clicked': True}
        self.calls: list[tuple[str, dict]] = []
        self.codes: list[str] = []
        self.opened: list[str] = []

    def tool(self, name, **kwargs):
        self.calls.append((name, kwargs))
        if name == 'new_tab':
            tab_id = f'aaaaaaaa-{len(self.opened) + 1:04d}'
            self.opened.append(tab_id)
            return f'ok: tab {tab_id}'
        if name == 'list_tabs':
            return json.dumps(
                [{'id': t, 'kind': 'tab', 'url': self.url, 'title': self.title} for t in self.opened]
            )
        if name == 'run_js':
            assert kwargs['safety'] == 'no_pay'
            self.codes.append(str(kwargs['code']))
            if self.click_moves and self.click_result.get('clicked') is True:
                self.url = FP_HOME
            return json.dumps(self.click_result)
        if name == 'login':
            assert kwargs == {'accountLabel': 'edelvise06'}  # 라벨만 — 비밀번호는 앱이 키마스터에서
            out = self.logins.pop(0)
            if isinstance(out, Exception):
                raise out
            return str(out)
        if name == 'get_page':
            return f'URL: {self.url}\n'  # 접속 차단 화면인지 보는 호출
        if name in ('wait', 'close_tab'):
            return 'ok'
        raise AssertionError(f'예상치 못한 도구: {name}')

    def names(self):
        return [n for n, _ in self.calls]


def notice_agent(reg, monkeypatch, app, key='buyer.fashionplus'):
    spec = reg[key]
    b = BuyerAgent(spec, BridgeClient(URL, 'a' * 64, allowed=spec.tools), lambda *_: None)
    notes: list[str] = []
    monkeypatch.setattr(b, 'step', lambda *_: None)
    monkeypatch.setattr(b, 'note', lambda label, detail: notes.append(f'[{label}] {detail}'))
    monkeypatch.setattr(b, 'tool', app.tool)
    return b, notes


def test_패션플러스_비밀번호_변경_안내면_다음에_변경만_누르고_로그인한다(reg, monkeypatch):
    app = NoticeApp(FP_NOTICE, ['already signed in (로그아웃)'], title=FP_NOTICE_TITLE)
    b, notes = notice_agent(reg, monkeypatch, app)

    b._login_as('edelvise06')

    assert app.names().count('run_js') == 1
    assert app.names().count('login') == 1
    # login 은 안내 화면을 넘긴 뒤에만 불린다
    assert app.names().index('run_js') < app.names().index('login')
    code = app.codes[0]
    assert "page.idOf('다음에 변경')" in code
    assert code.count('page.click(') == 1
    assert '변경하기' not in code  # 변경하기는 누르지 않는다
    assert 'page.type' not in code and 'fill' not in code.lower()  # 입력칸에 값을 넣지 않는다
    assert 'tabs.close' not in code  # 탭은 닫지 않는다(확인 탭은 _login_as 가 닫는다)
    assert json.dumps(FP_TAB) in code  # 방금 연 확인 탭으로 옮겨 누른다
    assert any('다음에 변경 1회' in n for n in notes)
    assert not any('redirect_to' in n for n in notes)  # 근거에는 주소의 ? 뒤를 남기지 않는다
    assert ('close_tab', {'id': FP_TAB}) in app.calls


def test_다음에_변경_뒤에도_안내_화면이면_login_없이_멈춘다(reg, monkeypatch):
    app = NoticeApp(FP_NOTICE, [], click_moves=False, title=FP_NOTICE_TITLE)
    b, _ = notice_agent(reg, monkeypatch, app)

    with pytest.raises(AgentFailure) as e:
        b._login_as('edelvise06')

    assert e.value.status == 'needs_ai'
    assert e.value.fail_reason is FailReason.PERMISSION_DENIED
    assert '비밀번호 변경 안내' in e.value.reason
    assert '비밀번호 입력 안 함' in e.value.reason
    assert 'redirect_to' not in e.value.reason
    assert 'login' not in app.names()
    assert app.names().count('run_js') == 1
    assert ('close_tab', {'id': FP_TAB}) in app.calls


def test_다음에_변경_버튼을_못_찾으면_login_없이_멈춘다(reg, monkeypatch):
    app = NoticeApp(FP_NOTICE, [], click_result={'clicked': False, 'reason': '다음에 변경 버튼 없음'})
    b, _ = notice_agent(reg, monkeypatch, app)

    with pytest.raises(AgentFailure) as e:
        b._login_as('edelvise06')

    assert e.value.status == 'needs_ai'
    assert '비밀번호 변경 안내' in e.value.reason
    assert '버튼 없음' in e.value.reason
    assert 'login' not in app.names()


def test_다음에_변경은_계정당_한_번만_누른다(reg, monkeypatch):
    app = NoticeApp(FP_NOTICE, ['already signed in (로그아웃)'])
    b, _ = notice_agent(reg, monkeypatch, app)
    b._login_as('edelvise06')
    assert app.names().count('run_js') == 1

    app.url = FP_NOTICE  # 같은 실행에서 안내 화면이 또 떴다
    with pytest.raises(AgentFailure) as e:
        b._login_as('edelvise06')

    assert '이미 한 번' in e.value.reason
    assert app.names().count('run_js') == 1
    assert app.names().count('login') == 1


@pytest.mark.parametrize(
    'url',
    [
        'https://www.musinsa.com/auth/update-password?redirect_to=%2F',
        'https://www.musinsa.com/member/change-password',
        'https://www.musinsa.com/mypage/password/change',
    ],
)
def test_다른_사이트의_비밀번호_변경_화면은_클릭_없이_바로_멈춘다(reg, monkeypatch, url):
    app = NoticeApp(url, [], title='비밀번호 변경')
    b, _ = notice_agent(reg, monkeypatch, app, key='buyer.musinsa')

    with pytest.raises(AgentFailure) as e:
        b._login_as('edelvise06')

    assert e.value.status == 'needs_ai'
    assert e.value.fail_reason is FailReason.PERMISSION_DENIED
    assert '비밀번호 변경 안내' in e.value.reason
    assert '?' not in e.value.reason  # 가린 주소 — ? 뒤는 남기지 않는다
    assert 'run_js' not in app.names()
    assert 'login' not in app.names()


@pytest.mark.parametrize(
    'busy',
    [
        'error: unexpected page result for __samba.findLoginFields()',
        'ok: page navigated',
    ],
)
def test_앱이_리다이렉트_중이라_돌려준_오류는_덜_뜬_것으로_보고_다시_본다(reg, monkeypatch, busy):
    app = NoticeApp(FP_HOME, [busy, 'already signed in (로그아웃)'])
    b, _ = notice_agent(reg, monkeypatch, app)

    b._login_as('edelvise06')

    assert app.names().count('login') == 2
    assert app.names().count('new_tab') == 2  # 홈을 다시 열어 본다
    assert 'run_js' not in app.names()
    # 재시도 직전에도 안내 화면 검사(list_tabs)가 login 앞에 다시 돈다
    first = app.names().index('login')
    second = app.names().index('login', first + 1)
    assert 'list_tabs' in app.names()[first + 1 : second]


def test_재시도_직전에_안내_화면으로_넘어갔으면_그때도_login을_부르지_않는다(reg, monkeypatch):
    app = NoticeApp(FP_HOME, ['ok: page navigated'], click_moves=False)
    b, _ = notice_agent(reg, monkeypatch, app)
    real_tool = app.tool

    def tool(name, **kwargs):
        out = real_tool(name, **kwargs)
        if name == 'login':
            app.url = FP_NOTICE  # 첫 login 도중 사이트가 안내 화면으로 넘겼다
        return out

    monkeypatch.setattr(b, 'tool', tool)

    with pytest.raises(AgentFailure) as e:
        b._login_as('edelvise06')

    assert '비밀번호 변경 안내' in e.value.reason
    assert app.names().count('login') == 1  # 안내 화면에서는 두 번째 login 이 없다


def test_최종_로그인_실패_사유에_확인_탭이_내려선_주소가_붙는다(reg, monkeypatch):
    fail = 'fields not found: navigate to the login page first'
    app = NoticeApp('https://www.fashionplus.co.kr/main/index?x=1', [fail, fail, fail])
    b, _ = notice_agent(reg, monkeypatch, app)

    with pytest.raises(AgentFailure) as e:
        b._login_as('edelvise06')

    assert e.value.status == 'needs_ai'
    assert e.value.fail_reason is FailReason.PERMISSION_DENIED
    assert e.value.reason.startswith('로그인 실패(edelvise06): fields not found')
    assert e.value.reason.endswith(' — 확인 탭: https://www.fashionplus.co.kr/main/index "패션플러스"')
    assert 'x=1' not in e.value.reason


@pytest.mark.parametrize(
    'key,home', [('buyer.fashionplus', FP_HOME), ('buyer.musinsa', 'https://www.musinsa.com/')]
)
def test_정상_홈에서는_run_js_없이_login만_부른다(reg, monkeypatch, key, home):
    app = NoticeApp(home, ['already signed in (로그아웃)'])
    b, _ = notice_agent(reg, monkeypatch, app, key=key)

    b._login_as('edelvise06')

    assert 'run_js' not in app.names()
    # 안내 검사용 list_tabs·wait 를 빼면 기존과 같은 순서: 홈 열기 → login → 확인 탭 닫기
    assert [n for n in app.names() if n not in ('list_tabs', 'wait')] == ['new_tab', 'login', 'close_tab']
    assert app.names().count('login') == 1


def test_size_letter_options_collapses_selected_duplicate() -> None:
    """선택지 '00S' 와 주문서에 담긴 'BROWN · 00S' 는 같은 옵션 — 후보 하나로 본다(실기 2026-12-10 던스트 21315236585423299)."""
    from samba_agent.agents.buyer import size_letter_options

    assert size_letter_options(['00S', '00M', '00L', 'BROWN · 00S'], '브라운 S') == ['00S']
    # 서로 다른 색 두 줄은 합치지 않는다
    assert size_letter_options(['BROWN · 00S', 'BLACK · 00S'], '브라운 S') == []


def test_사이트가_쿠폰_불가라고_알린_계정은_AI_지적으로_다시_견적하지_않는다(reg):
    # 실기 2026-12-13 3487558548 ABC: '쿠폰 제한 할인율을 초과' 로 전 계정 쿠폰 0원 → AI 가 전부 이상하다 해 6분 낭비
    class Flag:
        choice = 'a, b'
        reason = '쿠폰을 받았는데 적용 0원'

    buyer = agent(reg, lambda *_a, **_k: Flag())
    buyer.decide_once = lambda *_a, **_k: Flag()
    quote = {
        'selected': '260',
        'coupons_issued': ['10%'],
        'coupon_applied': 0,
        'cost': 55541,
        'coupon_blocked': True,
    }
    assert buyer._quote_flags(assignment(reg), [('a', dict(quote)), ('b', dict(quote))]) == {}
    # 다른 계정보다 확 비싼 계정은 쿠폰 불가 알림이 있어도 다시 본다
    pricey = {**quote, 'cost': 70000}
    flags = buyer._quote_flags(assignment(reg), [('a', pricey), ('b', dict(quote))])
    assert list(flags) == ['a']


@pytest.mark.parametrize(('left', 'rechecked'), [(100.0, []), (900.0, ['a', 'b']), (None, ['a', 'b'])])
def test_남은_시간이_모자라면_견적을_다시_확인하지_않는다(reg, monkeypatch, left, rechecked):
    # 실기 2026-12-14 20261214104243919: ABC 6계정이 모두 '쿠폰 받았는데 0원'으로 지적돼 6번 다시 견적하다
    # 작업 시간 상한(20분)을 넘겼다 — 다시 확인은 덤이라 남은 시간이 모자라면 첫 견적으로 산다
    buyer = agent(reg, lambda *_a, **_k: None)
    calls = []
    quotes = [('a', {'cost': 44600}), ('b', {'cost': 44600})]
    monkeypatch.setattr('samba_agent.agents.buyer.job_time_left', lambda: left)
    monkeypatch.setattr(buyer, '_quote_flags', lambda *_a, **k: {} if k else {'a': 'AI', 'b': 'AI'})
    monkeypatch.setattr(buyer, '_quote', lambda _a, acc: calls.append(acc) or {'cost': 39900})
    monkeypatch.setattr(buyer, 'note', lambda *_: None)
    out = buyer._audit_quotes(assignment(reg), quotes)
    assert calls == rechecked
    assert [acc for acc, _ in out] == ['a', 'b']


@respx.mock
def test_결제수단_후보가_하나면_모델에게_묻지_않는다(reg):
    """렉스몬드처럼 견적 없이 후보가 하나만 남으면 그 수단으로 산다 — 모델 '판단 불가' 정지(실기 2026-12-14) 방지."""
    respx.post(f'{URL}/tool/run_script').mock(
        side_effect=route_run_script(
            {
                'musinsa_product_snapshot': {**SNAPSHOT_OK, 'methods': ['현대']},
                'musinsa_set_shipping': SHIPPING_ECHO,
            }
        )
    )
    respx.post(f'{URL}/tool/get_page').mock(return_value=page('결제수단 선택'))
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    mock_accounts()
    mock_fill_secret()

    def decide(prompt, model):
        if '결제수단 후보' in prompt:
            return model(choice='판단 불가', reason='견적 없음')
        return model(choice='260', reason='주문 사이즈와 일치')

    a = assignment(reg).model_copy(update={'options': {}})
    out = agent(reg, decide)(a)
    assert out.status == 'ok', out.reason
    assert out.payload['card'] == '현대'


def _prep_agent(spec_name: str, output: dict[str, object]):
    """주문서 정돈 시험용 가짜 에이전트 — 정돈 스크립트가 output 을 그대로 돌려준다(수리 실패와 같은 경로)."""
    from samba_agent.agents import buyer as buyer_mod

    agent = buyer_mod.BuyerAgent.__new__(buyer_mod.BuyerAgent)
    agent.evidence = []
    agent.spec = type('S', (), {'name': spec_name})()
    agent.step = lambda *_: None
    agent.note = lambda *_: None
    agent.script_json = lambda *_, **__: dict(output)
    return agent


@pytest.mark.parametrize('total', [None, '', '못 읽음', '0', False])
def test_prep_problem_총액을_못_읽으면_포인트_전액으로_보지_않는다(total):
    """실기 2026-12-15 29CM: total 없이 적립금 5,450 만 읽힌 결과가 '포인트 전액 결제'로 통과했다."""
    out = {'ok': True, 'total': total, 'points_used': 5450}
    problem = _prep_agent('buyer.cm29', out)._prep_problem('buyer05', out)
    assert problem and '포인트 전액 결제로 보지 않는다' in problem


def test_order_prep_총액을_못_읽으면_원가를_만들지_않고_멈춘다():
    """검사에 걸려도 수리를 못 하면 원래 결과가 돌아온다 — 정돈 단계에서도 멈춰야 한다."""
    agent = _prep_agent('buyer.cm29', {'ok': True, 'total': None, 'points_used': 5450})
    snap: dict[str, object] = {'cost': 87000}
    with pytest.raises(AgentFailure) as caught:
        agent._order_prep('buyer05', snap)
    assert '포인트 전액 결제로 보지 않는다' in caught.value.reason
    assert 'points_only' not in snap and snap['cost'] == 87000


@pytest.mark.parametrize('total', [0, 0.0])
def test_order_prep_총액_숫자_0_은_여전히_포인트_전액(total):
    """ABC·패션플러스의 진짜 포인트 전액 결제(total 숫자 0)는 그대로다."""
    out = {'ok': True, 'total': total, 'points_used': 30000, 'reward': 100}
    agent = _prep_agent('buyer.abc', out)
    assert agent._prep_problem('buyer01', out) is None
    snap: dict[str, object] = {}
    agent._order_prep('buyer01', snap)
    assert snap['points_only'] is True
    assert snap['cost'] == 29900.0 and snap['pay_amount'] == 0.0


def test_model_code_prefers_style_code_over_digit_brand_name():
    """실기 2026-12-22 8926: '에잇세컨즈 8SECONDS 35668OAMAD' 에서 브랜드(8SECONDS)를 품번으로 골랐다."""
    from samba_agent.agents.buyer import model_code_of

    assert model_code_of('매장정품 에잇세컨즈 8SECONDS 35668OAMAD 25mm 호피 패턴 벨트') == '35668OAMAD'
    assert model_code_of('8SECONDS 벨트') == '8SECONDS'
    assert model_code_of('아디다스 KR9552 푸퍼') == 'KR9552'
