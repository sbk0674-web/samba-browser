"""폰 관제탑(tools/phone_arbiter/arbiter.py) — 열쇠 순서·양보·빼앗기·사람 쉼을 가짜 시계로 시험한다."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    'phone_arbiter', Path(__file__).resolve().parents[1] / 'tools' / 'phone_arbiter' / 'arbiter.py'
)
assert _SPEC and _SPEC.loader
arb = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(arb)

S = 'R5CR30LFATY'


class Clock:
    def __init__(self) -> None:
        self.t = 1_000_000.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def board(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(arb, 'log', lambda msg: None)
    clock = Clock()
    b = arb.Board(now=clock)
    b.clock = clock  # type: ignore[attr-defined]
    return b


def grab(b, owner: str, prio: str, wait: float = 0.0) -> bool:
    return b.acquire(S, owner, arb.PRIORITY[prio], 'test', 10, wait)['granted']


def test_free_phone_is_granted_and_same_owner_extends(board):
    assert grab(board, 'gift-1', 'gift')
    assert grab(board, 'gift-1', 'gift')  # 같은 주인은 연장
    assert not grab(board, 'batch-1', 'batch')  # 덜 급한 다른 주인은 기다린다


def test_equal_priority_waits_no_yield(board):
    assert grab(board, 'batch-1', 'batch')
    assert not grab(board, 'batch-2', 'batch')
    assert board.heartbeat(S, 'batch-1', 10)['yield'] is False


def test_running_turn_is_never_interrupted_even_by_pay(board):
    # 사장님 2026-12-01: 한 턴 작업은 끝날 때까지 다른 작업이 끼어들지 못한다 — 결제 승인도 기다린다
    assert grab(board, 'batch-1', 'batch')
    assert not grab(board, 'pay-1', 'pay')
    hb = board.heartbeat(S, 'batch-1', 10)
    assert hb['ok'] and hb['yield'] is False
    board.clock.t += arb.GRACE_S + 60
    assert not grab(board, 'pay-1', 'pay')  # 시간이 지나도 빼앗지 않는다
    assert board.heartbeat(S, 'batch-1', 10)['ok'] is True


def test_pay_goes_first_when_the_turn_ends(board):
    assert grab(board, 'gift-1', 'gift')
    assert not grab(board, 'pay-1', 'pay')
    board.release(S, 'gift-1')
    assert grab(board, 'pay-1', 'pay')


def test_lower_priority_never_preempts_higher(board):
    assert grab(board, 'pay-1', 'pay')
    assert not grab(board, 'batch-1', 'batch')
    board.clock.t += 300
    assert board.heartbeat(S, 'pay-1', 10)['yield'] is False
    assert not grab(board, 'batch-1', 'batch')


def test_waiting_topup_gets_phone_before_next_order(board):
    owner = 'money-topup-fill:123:0'
    assert grab(board, 'order-1', 'pay')
    assert not grab(board, owner, 'pay')
    board.release(S, 'order-1')
    board.waiters[S] = {owner: arb.PRIORITY['topup']}
    assert not grab(board, 'order-2', 'pay')
    assert grab(board, owner, 'pay')
    assert board.leases[S]['priority'] == arb.PRIORITY['topup']


def test_human_blocks_automation_but_not_pay(board):
    board.human(S, 10, 'touch')
    assert not grab(board, 'gift-1', 'gift')
    assert not grab(board, 'batch-1', 'batch')
    assert grab(board, 'pay-1', 'pay')  # 결제 승인은 몇 분 안에 끝내야 해서 받는다


def test_human_touch_asks_current_automation_to_yield(board):
    assert grab(board, 'batch-1', 'batch')
    board.human(S, 10, 'touch')
    assert board.heartbeat(S, 'batch-1', 10)['yield'] is True


def test_human_pause_ends_after_minutes_and_resume(board):
    board.human(S, 10, 'slack')
    assert not grab(board, 'gift-1', 'gift')
    board.clock.t += 10 * 60 + 1
    assert grab(board, 'gift-1', 'gift')
    board.release(S, 'gift-1')
    board.human(S, 10, 'slack')
    board.resume(S, 'slack')
    assert grab(board, 'gift-1', 'gift')


def test_lease_expires_when_not_extended(board):
    assert grab(board, 'batch-1', 'batch')
    board.clock.t += 10 * 60 + 1
    assert grab(board, 'gift-1', 'gift')


def test_waiting_higher_priority_goes_first(board):
    board.waiters[S] = {'pay-1': arb.PRIORITY['pay']}
    assert not grab(board, 'batch-1', 'batch')  # 결제가 줄 서 있으면 조회는 못 받는다


def test_status_shows_holder_and_human(board):
    assert grab(board, 'gift-1', 'gift')
    board.human(S, 5, 'touch')
    view = next(p for p in board.status()['phones'] if p['serial'] == S)
    assert view['holder']['owner'] == 'gift-1'
    assert view['holder']['priority'] == 'gift'
    assert view['human']['by'] == 'touch'


def test_touch_regex_matches_real_finger_and_keys_only():
    assert arb.TOUCH_RE.search('/dev/input/event6: EV_KEY       BTN_TOUCH            DOWN')
    assert arb.TOUCH_RE.search('/dev/input/event0: EV_KEY       KEY_POWER            DOWN')
    assert not arb.TOUCH_RE.search('/dev/input/event6: EV_KEY       BTN_TOUCH            UP')
    assert not arb.TOUCH_RE.search('/dev/input/event6: EV_ABS       ABS_MT_POSITION_X    0000013a')


def test_same_process_nested_locks_share_lease(board):
    # 바깥 공용 잠금(선물 수락 대기열) 안에서 하네스 잠금을 또 잡아도 스스로를 기다리지 않는다
    assert grab(board, 'ssg-gift-followup:4242:7', 'gift')
    assert grab(board, 'harness-phone:4242:9', 'batch')
    assert board.heartbeat(S, 'harness-phone:4242:9', 10)['ok'] is True
    board.release(S, 'harness-phone:4242:9')  # 안쪽 놓기는 바깥 열쇠를 건드리지 않는다
    assert board.view(S)['holder']['owner'] == 'ssg-gift-followup:4242:7'
    assert not grab(board, 'harness-phone:5555:9', 'batch')  # 다른 프로세스는 기다린다


def test_same_holder_rules():
    assert arb.same_holder('a', 'a')
    assert arb.same_holder('x:12:1', 'y:12:2')
    assert not arb.same_holder('x:12:1', 'y:13:1')
    assert not arb.same_holder('andrew', 'andrew2')
