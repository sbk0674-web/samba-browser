# 로그인 확인 페이지가 평문(http)으로 열렸을 때 — 앱 login 도구의 'insecure page' 거절을 하네스가 어떻게 받는가
#
# 실기 2026-12-01 759904620806210(SSG): https://pay.ssg.com/myssg/orderInfo.ssg 를 열었는데 사이트가 4분 동안
# 네 번 모두 http://pay.ssg.com/… 로 돌려보냈다. 앱은 평문 페이지에 비밀번호를 채우지 않아 거절했고(그게 맞다),
# 하네스는 다시 열어 보지도 않고 5초 만에 멈췄다.
import json

import pytest

from samba_agent.agents.base import AgentFailure
from samba_agent.agents.buyer import BuyerAgent
from samba_agent.agents.registry import Registry
from samba_agent.bridge.client import BridgeClient
from samba_agent.failures import FailReason
from samba_agent.settings import DEFAULT_ROOT

URL = 'http://127.0.0.1:47811'
INSECURE = 'login 거절: refused: insecure page (https required)'
HTTPS_HOME = 'https://pay.ssg.com/myssg/orderInfo.ssg?viewType=Ssg'
HTTP_HOME = 'http://pay.ssg.com/myssg/orderInfo.ssg?viewType=Ssg'


class FakeApp:
    """앱 도구 흉내 — login 응답을 차례로 돌려주고(예외면 던지고) 부른 순서를 적는다."""

    def __init__(self, logins: list[object]) -> None:
        self.logins = list(logins)
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.opened: list[str] = []
        self.closed: list[str] = []

    def tool(self, name: str, **kwargs: object) -> str:
        self.calls.append((name, kwargs))
        if name == 'new_tab':
            tab_id = f'aaaaaaaa-{len(self.opened) + 1:04d}'
            self.opened.append(tab_id)
            return f'ok: tab {tab_id}'
        if name == 'list_tabs':
            return json.dumps(
                [{'id': t, 'kind': 'tab', 'url': HTTP_HOME, 'title': 'SSG'} for t in self.opened]
            )
        if name == 'close_tab':
            self.closed.append(str(kwargs.get('id')))
            return 'ok'
        if name == 'login':
            out = self.logins.pop(0)
            if isinstance(out, Exception):
                raise out
            return str(out)
        return 'ok'

    def count(self, name: str) -> int:
        return sum(1 for n, _ in self.calls if n == name)


def insecure() -> AgentFailure:
    """base.tool 이 앱의 'refused: insecure page' 응답을 바꿔 던지는 실패와 같은 모양."""
    return AgentFailure('fail', INSECURE, FailReason.PERMISSION_DENIED)


@pytest.fixture()
def ssg(monkeypatch):
    reg = Registry.load(DEFAULT_ROOT)
    spec = reg['buyer.ssg']
    b = BuyerAgent(spec, BridgeClient(URL, 'a' * 64, allowed=spec.tools), lambda *_: None)
    notes: list[str] = []
    monkeypatch.setattr(b, 'step', lambda *_: None)
    monkeypatch.setattr(b, 'note', lambda label, detail: notes.append(f'[{label}] {detail}'))
    return b, notes


def wire(b: BuyerAgent, monkeypatch, logins: list[object]) -> FakeApp:
    app = FakeApp(logins)
    monkeypatch.setattr(b, 'tool', app.tool)
    return app


def test_평문으로_열리면_https_홈을_다시_열어_로그인을_확인한다(ssg, monkeypatch):
    b, notes = ssg
    app = wire(b, monkeypatch, [insecure(), 'already signed in (logout link)'])

    b._login_as('edelvise06')

    opens = [kw for n, kw in app.calls if n == 'new_tab']
    assert [o['url'] for o in opens] == [HTTPS_HOME, HTTPS_HOME]  # 다시 열 때도 https 주소다
    assert all(o['profile'] == 'edelvise06' for o in opens)
    assert app.count('login') == 2
    assert sorted(app.closed) == sorted(app.opened)  # 확인에 쓴 탭은 둘 다 닫는다
    assert any('평문' in n and 'http://pay.ssg.com/myssg/orderInfo.ssg' in n for n in notes)
    assert not any('viewType' in n for n in notes)  # 근거에는 주소의 ? 뒤를 남기지 않는다


def test_두_번_다시_열어도_평문이면_사유를_분명히_남기고_멈춘다(ssg, monkeypatch):
    b, _ = ssg
    app = wire(b, monkeypatch, [insecure(), insecure(), insecure()])

    with pytest.raises(AgentFailure) as e:
        b._login_as('edelvise06')

    assert e.value.status == 'needs_ai'
    assert e.value.fail_reason is FailReason.PERMISSION_DENIED
    assert '평문(http)' in e.value.reason
    assert 'http://pay.ssg.com/myssg/orderInfo.ssg' in e.value.reason
    assert app.count('login') == 3  # 처음 + 다시 2번
    assert app.count('new_tab') == 3
    assert sorted(app.closed) == sorted(app.opened)


def test_로그인_제출_뒤_평문으로_돌아와도_https_홈에서_다시_확인한다(ssg, monkeypatch):
    b, _ = ssg
    app = wire(b, monkeypatch, ['submitted', insecure(), 'already signed in (logout link)'])

    b._login_as('edelvise06')

    assert app.count('login') == 3
    assert app.count('new_tab') == 2


def test_다른_거절은_다시_열지_않고_그대로_넘긴다(ssg, monkeypatch):
    b, _ = ssg
    refusal = AgentFailure(
        'fail', 'login 거절: refused: keymaster access policy', FailReason.PERMISSION_DENIED
    )
    app = wire(b, monkeypatch, [refusal])

    with pytest.raises(AgentFailure) as e:
        b._login_as('edelvise06')

    assert e.value is refusal
    assert app.count('login') == 1
    assert app.count('new_tab') == 1
