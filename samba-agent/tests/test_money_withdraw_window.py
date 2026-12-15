"""무신사머니 인출 — 끝나면(성공·0원·예외) 전용 창을 닫는다. 정리 중 창을 만들지 않고, 다른 창을 닫지 않는다.

실제 앱·브릿지·금융 요청 없이 가짜 브릿지로만 확인한다.
"""

import json

import httpx
import pytest

from samba_agent.bridge.client import BridgeResult
from samba_agent.ops import money_withdraw as mw


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(mw.time, 'sleep', lambda _s: None)


def _r(v: object) -> BridgeResult:
    return BridgeResult(result=v if isinstance(v, str) else json.dumps(v), steps=())


class FakeBridge:
    """도구 호출과 창 조회·닫기를 순서대로 기록한다. ids 는 owned_window_id 가 차례로 돌려줄 값."""

    def __init__(self, *, available: int = 12000, ids=(7,), open_raises: Exception | None = None):
        self.available = available
        self.ids = list(ids)
        self.open_raises = open_raises
        self.log: list[tuple] = []

    def owned_window_id(self):
        self.log.append(('window_id',))
        return self.ids.pop(0) if len(self.ids) > 1 else (self.ids[0] if self.ids else None)

    def close_owned_window(self, window_id):
        self.log.append(('close_window', window_id))
        return 'closed'

    def call(self, name, /, **args):
        self.log.append(('tool', name))
        if name == 'run_js':
            code = args['code']
            if 'url:await page.url()' in code:
                return _r({'text': '인출이 완료되었습니다', 'url': 'x'})
            if '인출 가능 금액' in code:
                if self.open_raises:
                    raise self.open_raises
                return _r({'ok': True, 'tab': 'T1', 'available': self.available,
                           'bank': '국민은행', 'account_tail': '1234'})
            if "idOf('전액')" in code:
                return _r({'ok': True})
            if 'balance' in code:
                return _r({'ok': True, 'tab': 'T2', 'balance': 0})
        if name == 'list_tabs':
            return _r([{'id': 'P1', 'kind': 'popup', 'openerId': 'T1'}])
        if name == 'find_elements':
            return _r('[5] 가상키패드')
        if name == 'fill_secret':
            return _r('입력 완료')
        return _r('ok')

    def tools(self):
        return [e[1] for e in self.log if e[0] == 'tool']

    def closes(self):
        return [e for e in self.log if e[0] == 'close_window']


def _close_is_last(b: FakeBridge) -> None:
    """창 닫기 뒤에는 어떤 도구 호출도 없다 — X-Samba-Window 도구 호출이 창을 다시 만들 수 있다."""
    idx = next(i for i, e in enumerate(b.log) if e[0] == 'close_window')
    assert all(e[0] != 'tool' for e in b.log[idx + 1:])


def test_success_closes_owned_window_once_after_tabs():
    b = FakeBridge()
    msg = mw.withdraw_all('acct', bridge=b)
    assert msg.startswith('✅')
    assert '12,000원' in msg
    assert b.closes() == [('close_window', 7)]
    assert b.tools().count('close_tab') == 3  # 인출 확인 탭 + 잔액 탭 + 인출 탭
    _close_is_last(b)


def test_zero_available_still_closes_window():
    b = FakeBridge(available=0)
    msg = mw.withdraw_all('acct', bridge=b)
    assert msg.startswith('ℹ️')
    assert 'fill_secret' not in b.tools()  # 0원이면 누르지 않는다(금융 로직 그대로)
    assert b.closes() == [('close_window', 7)]
    _close_is_last(b)


def test_exception_before_id_captured_uses_read_only_lookup_and_closes():
    b = FakeBridge(open_raises=RuntimeError('boom'), ids=(9,))
    msg = mw.withdraw_all('acct', bridge=b)
    assert '출금 중단: RuntimeError' in msg
    assert b.closes() == [('close_window', 9)]
    assert 'close_tab' not in b.tools()  # 탭 번호가 없으니 탭 도구도 안 부른다


def test_exception_with_no_window_closes_nothing():
    b = FakeBridge(open_raises=RuntimeError('boom'), ids=(None,))
    mw.withdraw_all('acct', bridge=b)
    assert b.closes() == []


def test_window_gone_or_replaced_skips_tab_tool_and_close():
    # 처음 7번 창 → 정리 때는 다른 번호(8, 재시작·청소 뒤 같은 별칭 새 창) — 그 창은 닫지 않는다
    for later in (8, None):
        b = FakeBridge(available=0, ids=(7, later))
        mw.withdraw_all('acct', bridge=b)
        assert b.closes() == []
        assert 'close_tab' not in b.tools()  # 별칭 도구 호출이 새 창을 만들지 않게


def test_bridge_without_window_support_keeps_old_behavior():
    class Plain(FakeBridge):
        owned_window_id = None  # type: ignore[assignment]
        close_owned_window = None  # type: ignore[assignment]

    b = Plain(available=0)
    msg = mw.withdraw_all('acct', bridge=b)
    assert msg.startswith('ℹ️')
    assert b.tools().count('close_tab') == 1


def test_close_failure_does_not_change_result():
    class Boom(FakeBridge):
        def close_owned_window(self, window_id):
            raise httpx.ConnectError('down')

    msg = mw.withdraw_all('acct', bridge=Boom(available=0))
    assert msg.startswith('ℹ️')


def test_pick_window_id_never_picks_primary_or_other_alias():
    assert mw._pick_window_id([
        {'id': 1, 'name': 'withdraw', 'primary': True},
        {'id': 2, 'name': 'video', 'primary': False},
        {'id': 3, 'name': 'withdraw', 'primary': False},
    ]) == 3
    assert mw._pick_window_id([{'id': 1, 'name': 'withdraw', 'primary': True}]) is None
    assert mw._pick_window_id([{'id': True, 'name': 'withdraw'}]) is None
    assert mw._pick_window_id({'id': 3}) is None


def test_window_bridge_lookup_is_get_only_and_close_sends_id_and_alias():
    seen: list[tuple[str, str, dict | None]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content) if req.content else None
        seen.append((req.method, req.url.path, body))
        assert req.headers['X-Samba-Token'] == 'tok'
        if req.url.path == '/windows' and req.method == 'GET':
            return httpx.Response(200, json={'ok': True, 'windows': [
                {'id': 1, 'name': None, 'primary': True},
                {'id': 4, 'name': 'withdraw', 'primary': False},
            ]})
        if req.url.path == '/windows/close':
            return httpx.Response(200, json={'ok': True, 'result': 'closed'})
        return httpx.Response(500, json={'error': 'unexpected'})

    c = mw._WindowBridge('http://127.0.0.1:1', 'tok', allowed=mw.TOOLS, lane=mw.LANE,
                         client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert c.owned_window_id() == 4
    assert c.close_owned_window(4) == 'closed'
    assert seen == [
        ('GET', '/windows', None),
        ('POST', '/windows/close', {'id': 4, 'name': 'withdraw'}),
    ]


def test_window_bridge_close_reports_refusal():
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={'ok': False, 'result': 'name_mismatch'})

    c = mw._WindowBridge('http://127.0.0.1:1', 'tok', allowed=mw.TOOLS,
                         client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert c.close_owned_window(4) == 'name_mismatch'
    assert c.owned_window_id() is None
