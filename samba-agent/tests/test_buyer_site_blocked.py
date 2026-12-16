# ruff: noqa: F811 — 픽스처 reg 를 인자로 다시 받는다
"""소싱처 웹방화벽이 이 PC 접속을 막은 화면 — 로그인 실패로 오판해 계정마다 두드리지 않는다.

실기 2026-12-17 20261216J40987:1145340590: a-rt.com 이 'Web firewall … blocked' 화면만 주는데 앱 login 은
'fields not found' 라 6계정 × 3번씩 다시 열고 '로그인 실패' 로 남겼다.
"""

import pytest
from test_buyer import assignment, notice_agent, reg  # noqa: F401 — reg 는 픽스처

from samba_agent.agents import buyer
from samba_agent.agents.base import AgentFailure
from samba_agent.failures import FailReason

FAIL = 'fields not found: navigate to the login page first'
BLOCK_PAGE = (
    'URL: https://www.a-rt.com/login\nTITLE: \n\nPAGE TEXT:\n'
    'The request / response that are contrary to the Web firewall security policies have been blocked. '
    'Detect time Detect client IP Detect URL'
)


class App:
    """앱 도구 흉내 — get_page 가 주는 화면과 login 답만 정한다."""

    def __init__(self, page: str, logins: list[str]) -> None:
        self.page = page
        self.logins = list(logins)
        self.calls: list[str] = []

    def tool(self, name, **kwargs):
        self.calls.append(name)
        if name == 'new_tab':
            return 'ok: tab aaaaaaaa-0001'
        if name == 'list_tabs':
            return '[]'
        if name == 'get_page':
            return self.page
        if name == 'login':
            return self.logins.pop(0)
        if name in ('wait', 'close_tab'):
            return 'ok'
        raise AssertionError(f'예상치 못한 도구: {name}')


@pytest.fixture(autouse=True)
def fresh_blocks(monkeypatch):
    monkeypatch.setattr(buyer, '_SITE_BLOCKED', {})


def test_방화벽_차단_화면이면_다시_시도하지_않고_차단_사유로_멈춘다(reg, monkeypatch):
    app = App(BLOCK_PAGE, [FAIL, FAIL, FAIL])
    b, _ = notice_agent(reg, monkeypatch, app, key='buyer.abc')

    with pytest.raises(buyer.SiteBlocked) as e:
        b._login_as('edelvise06')

    assert e.value.status == 'needs_ai'
    assert e.value.fail_reason is FailReason.PERMISSION_DENIED
    assert '웹방화벽 차단' in e.value.reason
    assert app.calls.count('login') == 1
    assert 'close_tab' in app.calls


def test_차단을_본_직후_다른_계정은_사이트를_열지_않는다(reg, monkeypatch):
    app = App(BLOCK_PAGE, [FAIL])
    b, _ = notice_agent(reg, monkeypatch, app, key='buyer.abc')
    with pytest.raises(buyer.SiteBlocked):
        b._login_as('edelvise06')
    before = len(app.calls)

    with pytest.raises(buyer.SiteBlocked):
        b._login_as('cannonfort')

    assert app.calls[before:] == []


def test_차단_표시는_시간이_지나면_풀려_다시_확인한다(reg, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(buyer.time, 'monotonic', lambda: now[0])
    app = App(BLOCK_PAGE, [FAIL, 'already signed in (로그아웃)'])
    b, _ = notice_agent(reg, monkeypatch, app, key='buyer.abc')
    with pytest.raises(buyer.SiteBlocked):
        b._login_as('edelvise06')
    now[0] += buyer._SITE_BLOCKED_COOLDOWN_S + 1
    app.page = 'URL: https://abcmart.a-rt.com/\nPAGE TEXT:\n로그아웃'

    b._login_as('edelvise06')

    assert app.calls.count('login') == 2


def test_계정_비교는_차단이면_계정_실패로_넘기지_않고_멈춘다(reg, monkeypatch):
    app = App(BLOCK_PAGE, [FAIL])
    b, _ = notice_agent(reg, monkeypatch, app, key='buyer.abc')
    b._quote_errors = []

    with pytest.raises(buyer.SiteBlocked):
        b._quote(assignment(reg), 'edelvise06')

    assert b._quote_errors == []


def test_평범한_로그인_칸_없음은_기존처럼_다시_시도한다(reg, monkeypatch):
    app = App('URL: https://www.a-rt.com/\nPAGE TEXT:\n로그인', [FAIL, FAIL, FAIL])
    b, _ = notice_agent(reg, monkeypatch, app, key='buyer.abc')

    with pytest.raises(AgentFailure) as e:
        b._login_as('edelvise06')

    assert not isinstance(e.value, buyer.SiteBlocked)
    assert app.calls.count('login') == 3
