# 카카오페이 결제요청 전 폰 카카오톡 깨우기 — 강제 종료(stopped) 상태면 결제요청 알림이 폰에 안 울린다
# (실기 2026-11-30 20261130103259271:001: 선물 송장 읽기가 카카오톡을 force-stop 해 둔 저녁, 요청 5번 전부 미승인)
import httpx
import respx

from samba_agent.agents.contracts import AgentResult
from samba_agent.ops import kakao_wake
from samba_agent.ops.kakao_wake import (
    KAKAO,
    kakaotalk_stopped,
    make_kakao_wake,
    needs_wake,
    wake_kakaotalk,
)
from tests.test_payer import ENTER_OK, URL, agent, assignment, list_tabs_page, page, reg  # noqa: F401

# 실기에서 읽은 `dumpsys package com.kakao.talk` 모양 — 앞쪽에 다른 'User 0:' 줄(Preferred Activities)이 먼저 나온다
DUMP = """Preferred Activities User 0:
  Non-Data Actions:
Packages:
  Package [com.kakao.talk] (1a2b3c):
    userId=10321
    User 0: ceDataInode=1177000 installed=true hidden=false suspended=false distractionFlags=0 stopped={stopped} notLaunched=false enabled=0 instant=false virtual=false
      gids=[3003]
"""


class FakePhone:
    """adb 대신 — 부른 명령을 적고, 카카오톡을 열면(launch) 멈춤 표시가 풀린다."""

    def __init__(self, stopped: str = 'true', pid: str = '', dump: str | None = None, wakes: bool = True):
        self.stopped = stopped
        self.pid = pid
        self.dump = dump
        self.wakes = wakes
        self.calls: list[tuple[str, ...]] = []

    def _run(self, *args: str, timeout: float = 20) -> str:
        self.calls.append(args)
        if args[:3] == ('shell', 'dumpsys', 'package'):
            return self.dump if self.dump is not None else DUMP.format(stopped=self.stopped)
        if args[:2] == ('shell', 'pidof'):
            return self.pid
        return ''

    def launch(self, package: str) -> None:
        self.calls.append(('launch', package))
        if self.wakes:
            self.stopped, self.pid = 'false', '4321'

    def top_package(self) -> str:
        return KAKAO

    def key(self, code: str) -> None:
        self.calls.append(('key', code))


def test_멈춤_표시를_사용자_줄에서_읽는다():
    assert kakaotalk_stopped(DUMP.format(stopped='true')) is True
    assert kakaotalk_stopped(DUMP.format(stopped='false')) is False
    # 'Preferred Activities User 0:' 줄만 있고 패키지 줄이 없으면 모른다
    assert kakaotalk_stopped('Preferred Activities User 0:\n  Non-Data Actions:\n') is None
    assert kakaotalk_stopped('') is None


def test_강제_종료_상태면_깨워야_한다():
    assert needs_wake(FakePhone(stopped='true')) is True
    assert needs_wake(FakePhone(stopped='false')) is False
    # 멈춤 표시를 못 읽으면 프로세스 유무로 본다
    assert needs_wake(FakePhone(dump='?', pid='')) is True
    assert needs_wake(FakePhone(dump='?', pid='777\n')) is False


def test_깨우기는_카카오톡을_열었다가_홈으로_보낸다():
    phone = FakePhone(stopped='true')
    assert wake_kakaotalk(phone, sleep=lambda _s: None) == 'woken'
    acts = [c for c in phone.calls if c[0] in ('launch', 'key')]
    assert acts == [('launch', KAKAO), ('key', '3')]  # 열기 → 홈. 그 밖의 화면 조작(누르기·입력)은 없다
    assert not any(c[:3] == ('shell', 'input', 'tap') for c in phone.calls)


def test_열어도_멈춤이_안_풀리면_그대로_알린다():
    phone = FakePhone(stopped='true', wakes=False)
    assert wake_kakaotalk(phone, sleep=lambda _s: None) == 'still-stopped'


class FakeLock:
    def __init__(self, ok: bool = True):
        self.ok = ok
        self.log: list[object] = []

    def priority(self, level: str, purpose: str = ''):
        from contextlib import nullcontext

        self.log.append(('priority', level))
        return nullcontext()

    def acquire(self, timeout: float | None = None) -> bool:
        self.log.append(('acquire', timeout))
        return self.ok

    def release(self) -> None:
        self.log.append('release')


def _wire(monkeypatch, phone, lock, serial='R5CR30LFATY'):
    monkeypatch.setattr(kakao_wake, 'find_phone_serial', lambda _adb, _want: serial)
    monkeypatch.setattr(kakao_wake, 'Phone', lambda _adb, _serial: phone)
    monkeypatch.setattr(kakao_wake, 'PHONE_BUSY', lock)


def test_카카오톡이_살아_있으면_열쇠도_화면도_건드리지_않는다(monkeypatch):
    phone, lock = FakePhone(stopped='false'), FakeLock()
    _wire(monkeypatch, phone, lock)
    assert make_kakao_wake(sleep=lambda _s: None)() == 'alive'
    assert lock.log == []
    assert not any(c[0] in ('launch', 'key') for c in phone.calls)


def test_강제_종료_상태면_결제_등급_열쇠를_받아_깨우고_놓는다(monkeypatch):
    phone, lock = FakePhone(stopped='true'), FakeLock()
    _wire(monkeypatch, phone, lock)
    assert make_kakao_wake(sleep=lambda _s: None)() == 'woken'
    assert lock.log[0] == ('priority', 'pay')
    assert lock.log[-1] == 'release'
    assert ('launch', KAKAO) in phone.calls


def test_열쇠를_못_받으면_깨우지_않는다(monkeypatch):
    phone, lock = FakePhone(stopped='true'), FakeLock(ok=False)
    _wire(monkeypatch, phone, lock)
    assert make_kakao_wake(sleep=lambda _s: None)() == 'busy'
    assert 'release' not in lock.log
    assert not any(c[0] in ('launch', 'key') for c in phone.calls)


def test_폰이_없으면_아무것도_하지_않는다(monkeypatch):
    phone, lock = FakePhone(stopped='true'), FakeLock()
    _wire(monkeypatch, phone, lock, serial=None)
    assert make_kakao_wake(sleep=lambda _s: None)() == 'no-phone'
    assert phone.calls == [] and lock.log == []


# --- 결제 에이전트 연결 ------------------------------------------------------


def test_깨우기_함수가_없으면_건너뛴다(reg):  # noqa: F811
    payer = agent(reg)
    assert payer.kakao_wake is None
    payer._ensure_kakaotalk_reachable()  # 브릿지 호출 없이 조용히 끝난다


@respx.mock
def test_깨우기가_터져도_결제_흐름을_막지_않고_근거만_남긴다(reg):  # noqa: F811
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    payer = agent(reg)

    def boom() -> str:
        raise RuntimeError('adb 끊김')

    payer.kakao_wake = boom
    notes: list[tuple[str, str]] = []
    payer.note = lambda title, text: notes.append((title, text))
    payer._ensure_kakaotalk_reachable()
    assert notes == [('카카오페이', '폰 카카오톡 알림 수신: 확인 실패(RuntimeError)')]


@respx.mock
def test_카톡결제_요청을_보내기_전에_카카오톡을_깨운다(reg, monkeypatch):  # noqa: F811
    # 카카오페이 요청은 평일 9~18시만(2026-12-20) — 언제 돌려도 같게 요청 가능 시간으로 고정한다
    import samba_agent.agents.payer as payer_mod

    monkeypatch.setattr(payer_mod, 'kakao_request_allowed', lambda now=None: True)
    respx.post(f'{URL}/tool/run_script').mock(
        return_value=page('{"ok": true, "method": "카카오페이", "popup_url": null}')
    )
    respx.post(f'{URL}/tool/list_tabs').mock(
        return_value=list_tabs_page('https://online-payment.kakaopay.com/bridge/pc/pg/one-time/payment/x')
    )
    respx.post(f'{URL}/tool/find_elements').mock(return_value=page(''))
    respx.post(f'{URL}/tool/get_page').mock(return_value=page('주문서'))
    respx.post(f'{URL}/tool/progress').mock(return_value=page('ok'))
    respx.post(f'{URL}/tool/wait').mock(return_value=page('ok'))
    respx.post(f'{URL}/tool/list_accounts').mock(return_value=page('[]'))
    approve = respx.post(f'{URL}/tool/phone_approve_payment').mock(
        return_value=httpx.Response(200, json={'ok': True, 'result': 'approved', 'steps': []})
    )
    payer = agent(reg)
    order: list[str] = []
    payer.kakao_wake = lambda: (order.append('wake'), 'woken')[1]
    payer._kakao_talk_request = lambda a: (order.append('request'), None)[1]
    payer._wait_human_kakao = lambda a, card, why: (
        order.append('wait'),
        AgentResult(status='ok', reason='사람 승인', payload={'paid': True}),
    )[1]
    out = payer(assignment(reg, dry_run=False, card='카카오페이'))
    assert order == ['wake', 'request', 'wait']  # 깨우기 → 결제요청 → 사람 승인 대기
    assert out.payload == {'paid': True}
    assert not approve.called  # 카카오페이는 폰 자동 승인을 시도하지 않는다
