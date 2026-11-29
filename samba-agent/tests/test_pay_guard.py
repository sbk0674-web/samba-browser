"""결제 시도 기록 — 미해결 시도가 있는 주문은 큐가 실행하지 않는다(중복 결제 구조 방지, 사용자 2026-11-29)."""

from pathlib import Path

from samba_agent.queue import pay_guard
from samba_agent.queue.db import JobQueue


def _queue(tmp_path: Path) -> JobQueue:
    return JobQueue(tmp_path / 'jobs.sqlite')


def test_미해결_결제_시도가_있으면_큐가_집지_않고_needs_ai로_옮긴다(tmp_path):
    q = _queue(tmp_path)
    job, _ = q.enqueue('ORD-1', 'test', {}, None, wave_id='W-1')
    pay_guard.record_attempt('ORD-1', 'W-1', account='a', source='29CM', amount=1000, path=tmp_path / 'jobs.sqlite')
    assert q.claim() is None
    row = q._db.execute('select state, error from jobs where id=?', (job.id,)).fetchone()
    assert row[0] == 'needs_ai' and row[1] == 'pay_attempt_unresolved'


def test_해결되면_다시_집을_수_있다(tmp_path):
    q = _queue(tmp_path)
    path = tmp_path / 'jobs.sqlite'
    job, _ = q.enqueue('ORD-2', 'test', {}, None, wave_id='W-2')
    attempt = pay_guard.record_attempt('ORD-2', 'W-2', path=path)
    pay_guard.resolve(attempt, 'unpaid_confirmed', note='주문내역에 없음', path=path)
    # needs_ai 로 옮겨졌다면 사람이 다시 큐에 넣는 경로(requeue_safe)가 필요하다 — 여기서는 처음부터 해결된 경우만
    assert q.claim() is not None


def test_같은_주문에_미해결을_두_줄_만들지_않는다(tmp_path):
    path = tmp_path / 'jobs.sqlite'
    _queue(tmp_path)
    a = pay_guard.record_attempt('ORD-3', 'W-3', path=path)
    b = pay_guard.record_attempt('ORD-3', 'W-3', path=path)
    assert a == b and len(pay_guard.list_unresolved(path)) == 1


def test_다른_주문은_막지_않는다(tmp_path):
    q = _queue(tmp_path)
    path = tmp_path / 'jobs.sqlite'
    q.enqueue('ORD-4', 'test', {}, None, wave_id='W-4')
    pay_guard.record_attempt('ORD-OTHER', 'W-OTHER', path=path)
    assert q.claim() is not None
