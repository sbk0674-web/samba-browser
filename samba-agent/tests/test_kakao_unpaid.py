"""카카오페이 미승인 주문 — 롯데온 주문내역에서 안 산 것이 확실할 때만 잠금을 풀고 다시 요청한다(사장님 2026-12-23)."""

import pytest

from samba_agent.agents.registry import Registry
from samba_agent.queue import pay_guard
from samba_agent.queue.db import JobQueue
from samba_agent.queue.intake import Intake
from samba_agent.queue.kakao_unpaid import decide
from samba_agent.settings import DEFAULT_ROOT
from tests.test_intake import _GetOrderWave, _Slack, wave_order

OLD = '2026122310315504'  # 시도 직전에 결제한 주문
OURS = '2026122310323757'  # 시도 뒤 다른 주문이 결제된 것
UNKNOWN = '2026122310318888'  # 시도 뒤인데 주인을 모르는 주문
ATTEMPT = {'account': 'buyer1', 'at': '2026-12-23T00:03:30+00:00'}
PAID = [
    {'account': 'buyer1', 'source_order_no': OLD, 'resolved_at': '2026-12-22T22:05:00+00:00'},
    {'account': 'buyer1', 'source_order_no': OURS, 'resolved_at': '2026-12-23T01:05:00+00:00'},
]


def page(*numbers: str) -> str:
    return ' '.join(f'2026.12.23 2026년 12월 23일 {n} 전체 취소 상세보기 상품 36,630원 결제완료' for n in numbers)


@pytest.mark.parametrize(
    ('text', 'attempt', 'paid', 'unpaid'),
    [
        (page(OURS, OLD), ATTEMPT, PAID, True),
        (page(OLD), ATTEMPT, PAID, True),
        (page(OURS, UNKNOWN, OLD), ATTEMPT, PAID, False),  # 이 주문이 결제된 것일 수 있다
        (page(OURS, OLD) + f' 주문번호 {UNKNOWN}', ATTEMPT, PAID, False),  # 화면 모양이 바뀐 경우
        (page(OURS), ATTEMPT, PAID, False),  # 시도 전까지 안 보인다
        ('', ATTEMPT, PAID, False),
        ('로그인 아이디 비밀번호', ATTEMPT, PAID, False),
        (page(OURS, OLD), {**ATTEMPT, 'account': 'other'}, PAID, False),  # 다른 계정 화면
        (page(OURS, OLD), ATTEMPT, PAID[1:], False),  # 기준으로 삼을 이전 주문이 없다
        (page(OLD), ATTEMPT, [], False),
    ],
)
def test_안_산_것이_확실할_때만_미결제로_본다(text, attempt, paid, unpaid):
    assert decide(text, attempt, paid)[0] is unpaid


def _stuck(tmp_path, read, *, source='LOTTEON', busy=False):
    order = wave_order('K11', source='LOTTEON')
    q = JobQueue(tmp_path / 'jobs.sqlite')
    slack = _Slack()
    intake = Intake(_GetOrderWave([order], order), q, Registry.load(DEFAULT_ROOT), slack.post_new, slack.post_line,
                    days=7, read_lotteon_orders=read)
    before = pay_guard.record_attempt('P1', 'W1', path=q.path, source='LOTTEON', account='buyer1', require_new=True)
    pay_guard.resolve(before, 'paid', path=q.path, source_order_no=OLD)
    intake.run_once()
    job = q.get('K11')
    pay_guard.record_attempt(job.order_no, job.wave_id, path=q.path, source=source, account='buyer1', require_new=True)
    q.finish(job.id, 'needs_ai', error='kakao_unapproved')
    q._db.execute("UPDATE jobs SET updated_at='2000-01-01T00:00:00+00:00' WHERE id=?", (job.id,))
    if busy:
        other, _ = q.enqueue('B1', 'test', {}, thread_ts=None)
        q._db.execute("UPDATE jobs SET state='running' WHERE id=?", (other.id,))
    return intake, q


def test_안_산_주문은_다시_줄에_서고_큐가_집어_간다(tmp_path):
    asked = []
    intake, q = _stuck(tmp_path, lambda account: asked.append(account) or page(OLD))
    intake.run_once()
    assert asked == ['buyer1']
    assert q.claim().order_no == 'K11'  # 잠금이 남아 있으면 여기서 pay_attempt_unresolved 로 막힌다
    assert pay_guard.list_unresolved(q.path) == []


@pytest.mark.parametrize('text', [page(UNKNOWN, OLD), ''])
def test_모르면_잠근_채로_둔다(tmp_path, text):
    intake, q = _stuck(tmp_path, lambda account: text)
    intake.run_once()
    assert (q.get('K11').state, q.get('K11').error) == ('needs_ai', 'kakao_unapproved')
    assert len(pay_guard.list_unresolved(q.path)) == 1


def test_읽기_오류면_잠근_채로_두고_수집은_계속된다(tmp_path):
    def broken(account):
        raise RuntimeError('브라우저 꺼짐')

    intake, q = _stuck(tmp_path, broken)
    intake.run_once()
    assert q.get('K11').state == 'needs_ai'
    assert len(pay_guard.list_unresolved(q.path)) == 1


@pytest.mark.parametrize('kwargs', [{'busy': True}, {'source': 'MUSINSA'}])
def test_다른_주문이_도는_중이거나_롯데온이_아니면_화면을_열지_않는다(tmp_path, kwargs):
    asked = []
    intake, q = _stuck(tmp_path, lambda account: asked.append(account) or page(OLD), **kwargs)
    intake.run_once()
    assert asked == []
    assert q.get('K11').state == 'needs_ai'
