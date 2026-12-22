"""결제 시도 기록 — 미해결 시도가 있는 주문은 큐가 실행하지 않는다(중복 결제 구조 방지, 사용자 2026-11-29)."""

from pathlib import Path

import pytest

from samba_agent.queue import pay_guard
from samba_agent.queue.db import JobQueue


def _queue(tmp_path: Path) -> JobQueue:
    return JobQueue(tmp_path / 'jobs.sqlite')


def test_live_submission_never_reuses_a_record(tmp_path):
    db = tmp_path / 'jobs.sqlite'
    first = pay_guard.record_attempt('A', 'W', path=db, require_new=True)
    for number, key in [('A', 'W'), ('A', 'W2'), ('B', 'W')]:
        with pytest.raises(RuntimeError):
            pay_guard.record_attempt(number, key, path=db, require_new=True)
    pay_guard.resolve(first, 'paid', path=db, source_order_no='S1')
    with pytest.raises(RuntimeError):
        pay_guard.record_attempt('A', 'W', path=db, require_new=True)


def test_paid_requires_unused_merchant_number_and_matching_attempt(tmp_path):
    db = tmp_path / 'jobs.sqlite'
    first = pay_guard.record_attempt('A', 'W1', path=db, source='MUSINSA', require_new=True)
    second = pay_guard.record_attempt('B', 'W2', path=db, source='musinsa', require_new=True)
    for invalid in [None, '', '   ', True, 42]:
        with pytest.raises(ValueError):
            pay_guard.resolve(first, 'paid', path=db, source_order_no=invalid)
    with pytest.raises(RuntimeError):
        pay_guard.resolve(first, 'paid', path=db, source_order_no='S1', expected_order=('A', 'W2'))
    pay_guard.resolve(first, 'paid', path=db, source_order_no='S1', expected_order=('A', 'W1'))
    for attempt in (first, second):
        with pytest.raises(RuntimeError):
            pay_guard.resolve(attempt, 'paid', path=db, source_order_no=' S1 ')
    assert [r['id'] for r in pay_guard.list_unresolved(db)] == [second]
    assert pay_guard.unresolved('B', path=db)['source_order_no'] is None


def test_strict_attempt_survives_worker_crash_and_auto_resolution(tmp_path):
    import subprocess
    import sys

    db = tmp_path / 'jobs.sqlite'
    code = """
import os, sys
sys.path.insert(0, sys.argv[1])
from samba_agent.queue import pay_guard
pay_guard.record_attempt('A', 'W', path=sys.argv[2], source='MUSINSA', require_new=True)
os._exit(41)
"""
    src = str(Path(pay_guard.__file__).resolve().parents[2])
    child = subprocess.run([sys.executable, '-I', '-B', '-c', code, src, str(db)], check=False, timeout=20)
    assert child.returncode == 41
    row = pay_guard.unresolved('A', 'W', path=db)
    assert row['note'] == pay_guard.RECEIPT_REQUIRED
    for verdict, number in [('paid', 'S1'), ('unpaid_confirmed', None)]:
        with pytest.raises(RuntimeError):
            pay_guard.resolve(row['id'], verdict, path=db, source_order_no=number, automatic=True)
    with pytest.raises(RuntimeError):
        pay_guard.resolve(row['id'], 'unpaid_confirmed', path=db, note='로그인 팝업')
    with pytest.raises(RuntimeError):
        pay_guard.record_attempt('A', 'W', path=db, require_new=True)
    pay_guard.resolve(row['id'], 'unpaid_confirmed', path=db, note='직접 미결제 확인',
                      confirmed_unpaid=True, expected_order=('A', 'W'))
    assert pay_guard.record_attempt('A', 'W', path=db, require_new=True) != row['id']


def test_strict_attempt_supervisor_does_not_probe_or_unlock(tmp_path):
    import subprocess
    import sys

    db = tmp_path / 'jobs.sqlite'
    pay_guard.record_attempt('A', 'W', path=db, source='MUSINSA', require_new=True)
    script = Path(__file__).resolve().parents[1] / 'supervisor' / 'pay_attempts.py'
    code = """
import runpy, sys
from pathlib import Path
m = runpy.run_path(sys.argv[1])
guard = m['pay_guard']
guard.DEFAULT_DB = Path(sys.argv[2])
class Wave:
    def get_order(self, *args):
        raise SystemExit(11)
verdict, _ = m['resolve_one'](guard.list_unresolved()[0], Wave())
sys.exit(0 if verdict == 'unknown' else 12)
"""
    subprocess.run([sys.executable, '-I', '-B', '-c', code, str(script), str(db)], check=True, timeout=20)
    assert pay_guard.unresolved('A', path=db)['state'] == 'attempted'


@pytest.mark.parametrize('scenario', ['same_order', 'same_wave', 'same_receipt'])
def test_separate_processes_cannot_both_claim_order_or_receipt(tmp_path, scenario):
    import subprocess
    import sys
    import time
    from contextlib import ExitStack

    db = tmp_path / 'jobs.sqlite'
    jobs = [('A', 'W1'), ('B', 'W2')]
    if scenario == 'same_receipt':
        for no, wave in jobs:
            pay_guard.record_attempt(no, wave, source='MUSINSA', path=db, require_new=True)
    elif scenario == 'same_order':
        jobs[1] = ('A', 'W2')
    else:
        jobs[1] = ('B', 'W1')
    code = """
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from samba_agent.queue import pay_guard
folder, mode, i, no, wave = sys.argv[2:]
root = Path(folder)
db = root / 'jobs.sqlite'
(root / ('ready-' + i)).touch()
end = time.monotonic() + 10
while not (root / 'go').exists():
    if time.monotonic() > end:
        sys.exit(12)
    time.sleep(0.01)
try:
    if mode == 'same_receipt':
        attempt = pay_guard.unresolved(no, wave, path=db)['id']
        pay_guard.resolve(attempt, 'paid', source_order_no='MERCHANT-1', expected_order=(no, wave), path=db)
    else:
        pay_guard.record_attempt(no, wave, source='MUSINSA', path=db, require_new=True)
except RuntimeError:
    sys.exit(10)
"""
    src = str(Path(pay_guard.__file__).resolve().parents[2])
    with ExitStack() as stack:
        children = [
            stack.enter_context(subprocess.Popen([
                sys.executable, '-I', '-B', '-c', code, src, str(tmp_path), scenario, str(i), no, wave,
            ]))
            for i, (no, wave) in enumerate(jobs)
        ]
        end = time.monotonic() + 15
        while len(list(tmp_path.glob('ready-*'))) < 2:
            assert time.monotonic() < end and all(p.poll() is None for p in children)
            time.sleep(0.01)
        (tmp_path / 'go').touch()
        assert sorted(p.wait(timeout=20) for p in children) == [0, 10]
    assert len(pay_guard.list_unresolved(db)) == 1
    if scenario == 'same_receipt':
        with pay_guard.connect(db) as conn:
            assert conn.execute(
                "SELECT count(*) FROM pay_attempts WHERE state='paid' AND source_order_no='MERCHANT-1'"
            ).fetchone()[0] == 1


@pytest.mark.parametrize('failure', ['login', 'missing_number', 'db_failure'])
def test_real_payer_guard_stops_on_uncertainty(tmp_path, monkeypatch, failure):
    from types import SimpleNamespace
    from samba_agent.agents.base import AgentFailure
    from samba_agent.agents.payer import PayerAgent
    from samba_agent.failures import FailReason

    db = tmp_path / 'jobs.sqlite'
    monkeypatch.setattr(pay_guard, 'DEFAULT_DB', db if failure != 'db_failure' else tmp_path)
    payer = object.__new__(PayerAgent)
    a = SimpleNamespace(dry_run=False, handoff={}, order=SimpleNamespace(
        order_no='A', wave_id='W', source='MUSINSA', sku='ITEM', option='S'))
    submitted = []

    def payment(assignment):
        payer._record_pay_attempt(assignment)
        submitted.append(True)
        if failure == 'login':
            raise AgentFailure('needs_ai', '결제창이 로그인 화면이다', FailReason.UNKNOWN)
        return SimpleNamespace(status='ok', payload={'paid': True})

    payer._pay_unguarded = payment
    with pytest.raises(AgentFailure):
        payer._pay(a)
    with pytest.raises(AgentFailure):
        payer._pay(a)
    if failure == 'db_failure':
        assert not submitted
    else:
        assert submitted == [True] and len(pay_guard.list_unresolved(db)) == 1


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


def test_결제_비밀번호를_넣지_않은_결제앱_로그인_실패는_미결제로_푼다():
    """네이버 결제창이 로그인 화면에서 멈추고 비밀번호를 넣지 않았다면 돈이 나가지 않았다 — 잠금을 남기면 재시도가 막힌다."""
    from samba_agent.agents.payer import PayerAgent

    reason = (
        '결제창이 로그인 화면이다(nid.naver.com) — 프로필 rbf15 에서 결제 앱(네이버 등)에 먼저 로그인해야 한다. '
        '결제 비밀번호는 넣지 않았다(결제 안 됨)'
    )
    assert any(w in reason for w in PayerAgent._UNPAID_REASON_WORDS)
    # 불확실한 사유(주문내역을 먼저 봐야 하는 경우)는 여전히 잠근다
    uncertain = '카카오페이 결제창이 안 떠 폰으로 결제요청을 못 보냈다 — 결제 안 됨(재결제 전 주문내역 확인)'
    assert not any(w in uncertain for w in PayerAgent._UNPAID_REASON_WORDS)


def test_다른_레인의_주문완료_탭으로_이미_결제됨을_오판하지_않는다():
    """사람·진단 레인이 열어 둔 지난 주문 완료 탭 때문에 결제 전 화면을 '이미 결제됨'으로 멈추지 않는다(2026-11-29 스트럭처)."""
    import json

    from samba_agent.agents.payer import looks_already_paid

    other_lane = json.dumps([
        {'id': 'a', 'url': 'https://www.lotteon.com/p/order/complete/1', 'lane': 'claude-diag-lotteon'},
        {'id': 'b', 'url': 'https://online-payment.kakaopay.com/bridge/pc/pg/one-time/payment/x'},
    ])
    assert looks_already_paid(other_lane, 'QR결제 카톡결제', 'lotteon.com') is False
    own = json.dumps([{'id': 'a', 'url': 'https://www.lotteon.com/p/order/complete/1'}])
    assert looks_already_paid(own, '', 'lotteon.com') is True
