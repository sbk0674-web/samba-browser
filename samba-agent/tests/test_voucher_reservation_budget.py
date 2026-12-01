"""상품권 결제 예약 장부 — 원자적 예약·한도·중복 거절·재시작 유지·동시 호출."""

import os
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from samba_agent.ops import voucher_reservation_budget as m

MAX_SLOTS = m.CAP_KRW // m.UNIT_KRW  # 57 칸 = 3,990,000원


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / 'voucher_ledger.sqlite'


@pytest.fixture
def ledger(db_path: Path) -> m.VoucherReservationLedger:
    return m.VoucherReservationLedger(db_path)


def _fill(ledger: m.VoucherReservationLedger, slots: int, prefix: str = 'fill') -> list[m.Reservation]:
    return [ledger.reserve(f'{prefix}-{i:04d}-attempt') for i in range(slots)]


def test_constants_fixed():
    assert m.CAP_KRW == 4_000_000
    assert m.UNIT_KRW == 70_000
    assert MAX_SLOTS == 57


def test_reserve_returns_pending_with_stable_id(ledger):
    att = m.new_attempt_id()
    r = ledger.reserve(att)
    assert r.status == m.STATUS_PENDING
    assert r.amount_krw == m.UNIT_KRW
    assert r.reservation_id == m.reservation_id_for(att)
    # 같은 attempt_id 는 언제 계산해도 같은 reservation_id
    assert m.reservation_id_for(att) == m.reservation_id_for(att)
    assert ledger.get(r.reservation_id) == r
    assert ledger.counted_total() == m.UNIT_KRW


def test_new_attempt_ids_are_unique():
    ids = {m.new_attempt_id() for _ in range(200)}
    assert len(ids) == 200


@pytest.mark.parametrize('amount', [0, -70_000, 69_999, 70_001, 100_000, True, 70_000.0])
def test_reject_bad_amount(ledger, amount):
    with pytest.raises(m.InvalidAmountError):
        ledger.reserve('attempt-bad-amount', amount)
    assert ledger.list_reservations() == []


@pytest.mark.parametrize('attempt_id', ['', 'short', ' leading-space', 'has space inside', 'x' * 200])
def test_reject_bad_attempt_id(ledger, attempt_id):
    with pytest.raises(m.InvalidAttemptIdError):
        ledger.reserve(attempt_id)
    assert ledger.list_reservations() == []


def test_multi_unit_amount_allowed(ledger):
    r = ledger.reserve('attempt-multi-unit', 3 * m.UNIT_KRW)
    assert r.amount_krw == 210_000
    assert ledger.remaining() == m.CAP_KRW - 210_000


def test_duplicate_attempt_rejected_and_original_untouched(ledger):
    r = ledger.reserve('attempt-dup-0001')
    with pytest.raises(m.DuplicateAttemptError):
        ledger.reserve('attempt-dup-0001')
    with pytest.raises(m.DuplicateAttemptError):
        ledger.reserve('attempt-dup-0001', 2 * m.UNIT_KRW)
    assert ledger.list_reservations() == [r]
    assert ledger.counted_total() == m.UNIT_KRW


def test_duplicate_attempt_rejected_even_after_void(ledger):
    r = ledger.reserve('attempt-dup-void')
    ledger.void(r.reservation_id, '주문내역에 결제 없음 확인')
    with pytest.raises(m.DuplicateAttemptError):
        ledger.reserve('attempt-dup-void')


def test_cap_allows_exactly_max_slots_then_refuses(ledger):
    _fill(ledger, MAX_SLOTS)
    assert ledger.counted_total() == MAX_SLOTS * m.UNIT_KRW == 3_990_000
    assert ledger.remaining() == 10_000
    with pytest.raises(m.CapExceededError):
        ledger.reserve('attempt-over-cap')


def test_multi_unit_request_refused_when_partial_room(ledger):
    _fill(ledger, MAX_SLOTS - 1)  # 70,000원 한 칸만 남음
    with pytest.raises(m.CapExceededError):
        ledger.reserve('attempt-two-units', 2 * m.UNIT_KRW)
    # 거절된 큰 요청이 자리를 먹지 않았으니 한 칸짜리는 들어간다
    ledger.reserve('attempt-one-unit')
    assert ledger.counted_total() == MAX_SLOTS * m.UNIT_KRW


def test_refusal_rolls_back_and_releases_lock(ledger, db_path):
    _fill(ledger, MAX_SLOTS)
    before = ledger.list_reservations()
    refused_id = 'attempt-refused-0001'
    with pytest.raises(m.CapExceededError):
        ledger.reserve(refused_id)

    # 장부에 아무 흔적도 없다
    assert ledger.list_reservations() == before
    with pytest.raises(m.UnknownReservationError):
        ledger.get(m.reservation_id_for(refused_id))
    conn = sqlite3.connect(db_path)
    try:
        n = conn.execute(
            'SELECT COUNT(*) FROM voucher_reservations WHERE attempt_id = ?', (refused_id,)
        ).fetchone()[0]
        assert n == 0
        # 쓰기 잠금이 풀려 있어 기다림 없이 바로 잡힌다
        conn.execute('PRAGMA busy_timeout = 0')
        conn.isolation_level = None
        conn.execute('BEGIN IMMEDIATE')
        conn.execute('ROLLBACK')
    finally:
        conn.close()

    # 거절된 attempt_id 는 남은 게 없으니, 사람이 자리를 비운 뒤 다시 예약할 수 있다
    ledger.void(before[0].reservation_id, '결제 안 됨 수동 확인')
    r = ledger.reserve(refused_id)
    assert r.status == m.STATUS_PENDING


def test_pending_and_unknown_and_charged_all_counted(ledger):
    a = ledger.reserve('attempt-state-a')
    b = ledger.reserve('attempt-state-b')
    c = ledger.reserve('attempt-state-c')
    ledger.mark_unknown(b.reservation_id)
    ledger.mark_charged(c.reservation_id)
    assert ledger.get(a.reservation_id).status == m.STATUS_PENDING
    assert ledger.get(b.reservation_id).status == m.STATUS_UNKNOWN
    assert ledger.get(c.reservation_id).status == m.STATUS_CHARGED
    assert ledger.counted_total() == 3 * m.UNIT_KRW


def test_only_explicit_void_releases(ledger):
    r = ledger.reserve('attempt-void-0001')
    ledger.mark_unknown(r.reservation_id)
    with pytest.raises(ValueError):
        ledger.void(r.reservation_id, '   ')
    assert ledger.counted_total() == m.UNIT_KRW
    v = ledger.void(r.reservation_id, '카드사 승인 내역 없음 확인')
    assert v.status == m.STATUS_VOIDED
    assert v.void_reason == '카드사 승인 내역 없음 확인'
    assert ledger.counted_total() == 0


@pytest.mark.parametrize(
    ('setup', 'target'),
    [
        ('charged', 'unknown'),
        ('charged', 'voided'),
        ('charged', 'charged'),
        ('voided', 'charged'),
        ('voided', 'unknown'),
        ('unknown', 'unknown'),
    ],
)
def test_invalid_transitions(ledger, setup, target):
    r = ledger.reserve('attempt-transition')
    if setup == 'charged':
        ledger.mark_charged(r.reservation_id)
    elif setup == 'voided':
        ledger.void(r.reservation_id, '수동 확인')
    else:
        ledger.mark_unknown(r.reservation_id)
    with pytest.raises(m.InvalidTransitionError):
        if target == 'unknown':
            ledger.mark_unknown(r.reservation_id)
        elif target == 'charged':
            ledger.mark_charged(r.reservation_id)
        else:
            ledger.void(r.reservation_id, '수동 확인')
    assert ledger.get(r.reservation_id).status == setup


def test_unknown_reservation_id(ledger):
    with pytest.raises(m.UnknownReservationError):
        ledger.mark_charged('rsv_missing')
    with pytest.raises(m.UnknownReservationError):
        ledger.get('rsv_missing')


def test_no_auto_release_on_reopen_in_process(db_path):
    first = m.VoucherReservationLedger(db_path)
    p = first.reserve('attempt-reopen-pending')
    u = first.reserve('attempt-reopen-unknown')
    first.mark_unknown(u.reservation_id)
    del first

    reopened = m.VoucherReservationLedger(db_path)
    assert reopened.get(p.reservation_id).status == m.STATUS_PENDING
    assert reopened.get(u.reservation_id).status == m.STATUS_UNKNOWN
    assert reopened.counted_total() == 2 * m.UNIT_KRW
    with pytest.raises(m.DuplicateAttemptError):
        reopened.reserve('attempt-reopen-pending')


_CHILD_SCRIPT = r"""
import os, sys
from samba_agent.ops import voucher_reservation_budget as m
ledger = m.VoucherReservationLedger(sys.argv[1])
ledger.reserve('child-attempt-pending')
u = ledger.reserve('child-attempt-unknown', 2 * m.UNIT_KRW)
ledger.mark_unknown(u.reservation_id)
sys.stdout.flush()
# 결제 도중 죽은 것처럼 정리 없이 즉시 종료
os._exit(0)
"""


def test_pending_survives_process_restart(db_path):
    # 자식 프로세스가 같은 소스의 모듈을 읽도록 src 경로를 넘긴다(설치 없이)
    src_dir = str(Path(m.__file__).resolve().parents[2])
    env = dict(os.environ)
    env['PYTHONPATH'] = src_dir + (os.pathsep + env['PYTHONPATH'] if env.get('PYTHONPATH') else '')
    proc = subprocess.run(
        [sys.executable, '-c', _CHILD_SCRIPT, str(db_path)],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr

    # 새 프로세스(이 테스트)에서 다시 열어도 pending·unknown 이 그대로 잡혀 있다
    ledger = m.VoucherReservationLedger(db_path)
    rows = {r.attempt_id: r for r in ledger.list_reservations()}
    assert rows['child-attempt-pending'].status == m.STATUS_PENDING
    assert rows['child-attempt-unknown'].status == m.STATUS_UNKNOWN
    assert rows['child-attempt-pending'].reservation_id == m.reservation_id_for('child-attempt-pending')
    assert ledger.counted_total() == 3 * m.UNIT_KRW
    with pytest.raises(m.DuplicateAttemptError):
        ledger.reserve('child-attempt-pending')

    # 남은 칸 수도 재시작 전 예약을 빼고 계산된다
    _fill(ledger, MAX_SLOTS - 3, prefix='after-restart')
    with pytest.raises(m.CapExceededError):
        ledger.reserve('after-restart-overflow')


def test_simultaneous_callers_at_last_slot(db_path):
    base = m.VoucherReservationLedger(db_path)
    _fill(base, MAX_SLOTS - 1)  # 마지막 한 칸만 남김

    callers = 12
    barrier = threading.Barrier(callers)
    results: list[str] = []
    lock = threading.Lock()

    def worker(i: int) -> None:
        # 호출자마다 따로 장부 객체(=따로 연결)를 쓴다
        own = m.VoucherReservationLedger(db_path)
        barrier.wait()
        try:
            own.reserve(f'race-attempt-{i:03d}')
            outcome = 'ok'
        except m.CapExceededError:
            outcome = 'cap'
        except Exception as exc:  # 예상 밖 오류도 결과로 모아 실패로 드러낸다
            outcome = f'error:{type(exc).__name__}:{exc}'
        with lock:
            results.append(outcome)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(callers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)

    assert len(results) == callers
    assert results.count('ok') == 1, results
    assert results.count('cap') == callers - 1, results
    assert base.counted_total() == MAX_SLOTS * m.UNIT_KRW
    assert len(base.list_reservations()) == MAX_SLOTS


def test_simultaneous_duplicate_attempt_only_one_wins(db_path):
    m.VoucherReservationLedger(db_path)
    callers = 8
    barrier = threading.Barrier(callers)
    results: list[str] = []
    lock = threading.Lock()

    def worker() -> None:
        own = m.VoucherReservationLedger(db_path)
        barrier.wait()
        try:
            own.reserve('same-attempt-race')
            outcome = 'ok'
        except m.DuplicateAttemptError:
            outcome = 'dup'
        except Exception as exc:
            outcome = f'error:{type(exc).__name__}:{exc}'
        with lock:
            results.append(outcome)

    threads = [threading.Thread(target=worker) for _ in range(callers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)

    assert results.count('ok') == 1, results
    assert results.count('dup') == callers - 1, results
    assert m.VoucherReservationLedger(db_path).counted_total() == m.UNIT_KRW
