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
