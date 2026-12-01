# 실행기 — 1건 처리 / 승인 대기 / 재개 / 거부 / 중복 요청 / 브릿지 죽음
import threading

import pytest
from langgraph.checkpoint.memory import MemorySaver

from samba_agent.agents.contracts import AgentResult, OrderRef
from samba_agent.agents.registry import Registry
from samba_agent.failures import FailReason
from samba_agent.ops.events import EventLog
from samba_agent.ops.gate import _observe_ok
from samba_agent.queue.db import JobQueue
from samba_agent.queue.worker import Worker, WorkerDeps
from samba_agent.settings import DEFAULT_ROOT
from samba_agent.supervisor.graph import build_supervisor


def order_of(job) -> OrderRef:
    return OrderRef(order_no=job.order_no, source='무신사', seller='포이즌', sku='S1', qty=1)


def agents(log, fail_at=None):
    def mk(name, **payload):
        def fn(_a):
            log.append(name)
            if fail_at == name:
                return AgentResult(
                    status='fail', reason='브릿지 끊김', fail_reason=FailReason.BRIDGE_DOWN
                )
            return AgentResult(status='ok', reason=f'{name} 정상', payload=payload)

        return fn

    return {
        'buyer.musinsa': mk('buy', account='a***@x.com', card='현대', cost=89000, margin_pct=12.5),
        'payer': mk('pay', paid=True),
        'recorder': mk('record', saved=True),
        'verifier': mk('verify'),
    }


@pytest.fixture()
def setup(tmp_path):
    reg = Registry.load(DEFAULT_ROOT)
    q = JobQueue(tmp_path / 'jobs.sqlite')
    log: list[str] = []
    sent: list[str] = []

    def make(gate: bool, fail_at=None) -> Worker:
        graph = build_supervisor(reg, agents(log, fail_at), checkpointer=MemorySaver(), gate=gate)
        return Worker(
            WorkerDeps(
                queue=q,
                graph=graph,
                version='vtest',
                report=lambda job, line: sent.append(line),
                parse_order=order_of,
            )
        )

    return q, log, sent, make


def test_게이트_없이_한_건을_끝까지_돌린다(setup):
    q, log, sent, make = setup
    q.enqueue('A1', 'U1', {}, 'ts1')
    job = make(gate=False).tick()
    assert job.state == 'done'
    assert log == ['buy', 'pay', 'record', 'verify']
    assert q.get('A1').state == 'done'
    assert q.get('A1').harness_version == 'vtest'
    assert any('vtest' in s for s in sent)
    assert any('done' in s or '완료' in s for s in sent)


def test_승인_대기에서_멈추고_요약을_보고한다(setup):
    q, log, sent, make = setup
    q.enqueue('A1', 'U1', {}, 'ts1')
    job = make(gate=True).tick()
    assert job.state == 'needs_ai'
    assert '승인 대기' in q.get('A1').step
    assert any('승인 요청' in s for s in sent)
    assert log == ['buy']


def test_승인하면_이어서_끝난다(setup):
    q, log, _sent, make = setup
    q.enqueue('A1', 'U1', {}, 'ts1')
    w = make(gate=True)
    w.tick()
    job = w.resume('A1', approved=True, by='U9')  # 결제 승인 하나로 끝까지 간다
    assert job.state == 'done'
    assert log == ['buy', 'pay', 'record', 'verify']


def test_거부하면_사람에게_남는다(setup):
    q, log, _sent, make = setup
    q.enqueue('A1', 'U1', {}, 'ts1')
    w = make(gate=True)
    w.tick()
    job = w.resume('A1', approved=False, by='U9')
    assert job.state == 'needs_ai'
    assert log == ['buy']


def test_끝난_주문의_재개는_무시한다(setup):
    q, _log, _sent, make = setup
    q.enqueue('A1', 'U1', {}, 'ts1')
    w = make(gate=False)
    w.tick()
    assert w.resume('A1', approved=True, by='U9') is None


def test_같은_주문을_두_번_넣어도_한_번만_돈다(setup):
    q, log, _sent, make = setup
    q.enqueue('A1', 'U1', {}, 'ts1')
    q.enqueue('A1', 'U2', {}, 'ts2')  # 중복 — 새 행이 생기지 않는다
    w = make(gate=False)
    assert w.tick() is not None
    assert w.tick() is None
    assert log.count('buy') == 1


def test_브릿지가_죽으면_사람에게_넘기고_사유를_남긴다(setup):
    q, _log, _sent, make = setup
    q.enqueue('A1', 'U1', {}, 'ts1')
    job = make(gate=False, fail_at='buy').tick()
    assert job.state == 'needs_ai'
    assert 'bridge_down' in q.get('A1').error


def test_그래프가_예외를_던지면_needs_ai으로_마감하고_사유를_가린다(setup):
    q, _log, sent, make = setup
    q.enqueue('A1', 'U1', {}, 'ts1')
    w = make(gate=False)

    def boom(*_a, **_k):
        raise RuntimeError('디비 연결 실패: hong@example.com')

    w.d.graph.invoke = boom  # type: ignore[method-assign]
    job = w.tick()

    assert job is not None
    assert job.state == 'needs_ai'  # running 으로 남지 않는다
    assert q.get('A1').error == 'unknown'
    assert any('***' in s and 'hong@example.com' not in s for s in sent)


@pytest.mark.parametrize('card,memo_fails', [('카카오페이', False), ('카카오페이', True), ('네이버페이', False)])
def test_exception_after_pay_start_is_guarded_and_kakao_note_appended(setup, card, memo_fails):
    q, _log, _sent, make = setup
    q.enqueue('A1', 'U1', {}, 'ts1')
    w = make(gate=False)
    w.d.dry_run = False
    memos = ['existing note']

    def append(_key, line):
        if memo_fails:
            raise RuntimeError('memo unavailable')
        memos.append(line)
        return True

    w.d.add_memo = append

    def boom(*_a, **_k):
        w.mark_stage({'job_id': q.get('A1').id, 'results': {
            'buyer.musinsa': AgentResult(status='ok', reason='selected', payload={'card': card, 'cost': 54000})
        }}, 'pay')
        raise RuntimeError('payment interrupted hong@example.com')

    w.d.graph.invoke = boom
    job = w.tick()
    assert job.state == 'needs_ai'
    assert job.error == 'pay_interrupted'
    assert memos[0] == 'existing note'
    if card == '카카오페이' and not memo_fails:
        assert len(memos) == 2 and '재결제 금지' in memos[1]
        assert 'hong@example.com' not in memos[1]
    else:
        assert len(memos) == 1


def test_run_forever는_tick_예외에도_계속_돈다(setup):
    q, _log, _sent, make = setup
    q.enqueue('A1', 'U1', {}, 'ts1')
    w = make(gate=False)

    calls = {'n': 0}

    def tick_boom():
        calls['n'] += 1
        raise RuntimeError('예상 못한 오류')

    w.tick = tick_boom  # type: ignore[method-assign]
    ticks = iter([False, False, True])
    w.run_forever(stop=lambda: next(ticks), interval_s=0)

    assert calls['n'] == 2  # 프로세스가 살아서 다음 주기로 계속 돈다


def test_동시에_두번_resume해도_그래프는_한번만_불린다(setup):
    # 리뷰 지적 — Important 3: 읽기→running 전환을 트랜잭션으로 원자화했는지 확인
    q, _log, _sent, make = setup
    q.enqueue('A1', 'U1', {}, 'ts1')
    w = make(gate=True)
    w.tick()
    assert q.get('A1').step == '승인 대기: pay'

    lock = threading.Lock()
    invoke_calls: list[int] = []
    real_invoke = w.d.graph.invoke

    def counting_invoke(state, config):
        with lock:
            invoke_calls.append(1)
        return real_invoke(state, config)

    w.d.graph.invoke = counting_invoke  # type: ignore[method-assign]

    barrier = threading.Barrier(2)
    results: list[object] = []
    results_lock = threading.Lock()

    def call_resume() -> None:
        barrier.wait()
        r = w.resume('A1', approved=True, by='U9', stage='pay')
        with results_lock:
            results.append(r)

    threads = [threading.Thread(target=call_resume) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(invoke_calls) == 1
    assert sum(1 for r in results if r is not None) == 1


def test_version이_콜러블이면_tick마다_다시_불러_새_버전을_기록한다(setup):
    # 리뷰 지적 — Important 1: 규칙 파일을 PUT 으로 고쳐 harness_version 이 바뀌면
    # 다음 tick 은 옛 버전이 아니라 새 버전을 큐에 남겨야 한다.
    q, _log, sent, _make = setup
    q.enqueue('A1', 'U1', {}, 'ts1')
    q.enqueue('A2', 'U1', {}, 'ts2')
    reg = Registry.load(DEFAULT_ROOT)
    graph = build_supervisor(reg, agents([]), checkpointer=MemorySaver(), gate=False)
    versions = iter(['v1', 'v2'])
    w = Worker(
        WorkerDeps(
            queue=q,
            graph=graph,
            version=lambda: next(versions),
            report=lambda job, line: sent.append(line),
            parse_order=order_of,
        )
    )
    w.tick()
    w.tick()
    assert q.get('A1').harness_version == 'v1'
    assert q.get('A2').harness_version == 'v2'


def test_dry_run_False로_주입하면_state에_반영된다(setup):
    q, _log, _sent, make = setup
    q.enqueue('A1', 'U1', {}, 'ts1')
    w = make(gate=False)
    seen = {}
    real_invoke = w.d.graph.invoke

    def spy(state, config):
        seen['dry_run'] = state.get('dry_run') if isinstance(state, dict) else None
        return real_invoke(state, config)

    w.d.graph.invoke = spy  # type: ignore[method-assign]
    w.d.dry_run = False
    w.tick()

    assert seen['dry_run'] is False


def test_승인_요청은_approval_report로_나간다(setup):
    # 리뷰 지적 — Critical 1: 승인 대기는 평문이 아니라 버튼을 달 수 있는 콜백으로 나간다
    q, _log, sent, make = setup
    q.enqueue('A1', 'U1', {}, 'ts1')
    w = make(gate=True)
    asked: list[tuple[str, str, str]] = []
    w.d.approval_report = lambda job, order_no, stage, summary: asked.append(
        (order_no, stage, summary)
    )
    w.tick()
    assert len(asked) == 1
    order_no, stage, summary = asked[0]
    assert (order_no, stage) == ('A1', 'pay')
    assert '승인 요청' in summary
    # 평문 보고로 중복해서 나가지 않는다
    assert not any('승인 요청' in s for s in sent)


def test_approval_report가_없으면_평문_보고로_떨어진다(setup):
    q, _log, sent, make = setup
    q.enqueue('A1', 'U1', {}, 'ts1')
    make(gate=True).tick()
    assert any('승인 요청' in s for s in sent)


def test_결제_중_죽어도_재시작_뒤_결제를_다시_하지_않는다(tmp_path):
    # 리뷰 지적 — Critical 2: 폰 승인이 나간 뒤 프로세스가 죽어도 재결제 경로가 없어야 한다
    reg = Registry.load(DEFAULT_ROOT)
    path = tmp_path / 'jobs.sqlite'
    q = JobQueue(path)
    q.enqueue('A1', 'U1', {}, 'ts1')
    paid = {'n': 0}

    def dying_payer(_a):
        paid['n'] += 1
        raise KeyboardInterrupt('폰 승인 직후 프로세스 급사')

    log: list[str] = []
    w = Worker(
        WorkerDeps(
            queue=q, graph=None, version='vtest', report=lambda j, s: None, parse_order=order_of
        )
    )
    graph = build_supervisor(
        reg,
        agents(log) | {'payer': dying_payer},
        checkpointer=MemorySaver(),
        gate=False,
        on_stage_start=w.mark_stage,  # 결제 진입을 큐에 적는 배선
    )
    w.d.graph = graph
    with pytest.raises(KeyboardInterrupt):
        w.tick()

    restarted = JobQueue(path)  # 프로세스 재시작
    assert restarted.get('A1').state == 'needs_ai'
    w2 = Worker(
        WorkerDeps(
            queue=restarted,
            graph=graph,
            version='vtest',
            report=lambda j, s: None,
            parse_order=order_of,
        )
    )
    assert w2.tick() is None  # 집을 게 없다 — payer 가 다시 불리지 않는다
    assert paid['n'] == 1


def test_실행마다_추적_이벤트를_남긴다(tmp_path):
    # 리뷰 지적 — I3: Observe 가 실행 경로에 배선돼 있어야 gate 의 observe 조건이 선다
    reg = Registry.load(DEFAULT_ROOT)
    q = JobQueue(tmp_path / 'jobs.sqlite')
    q.enqueue('A1', 'U1', {}, 'ts1')
    events = EventLog(tmp_path / 'events.sqlite')
    graph = build_supervisor(reg, agents([]), checkpointer=MemorySaver(), gate=False)
    w = Worker(
        WorkerDeps(
            queue=q,
            graph=graph,
            version='vtest',
            report=lambda j, s: None,
            parse_order=order_of,
            events=events,
            env='dev',
            prompt_commit='c0ffee',
        )
    )
    job = w.tick()
    rows = events.of_job(job.id)
    assert rows, '실행 경로에서 이벤트가 하나도 남지 않았다'
    assert _observe_ok(rows, version='vtest')


def test_이벤트_정리를_기동_시_1회와_주기마다_부른다(setup):
    # 리뷰 지적 — Minor: EventLog.prune() 을 아무도 부르지 않았다
    _q, _log, _sent, make = setup
    w = make(gate=False)
    calls = {'n': 0}

    def prune() -> int:
        calls['n'] += 1
        return 0

    w.d.prune = prune
    w.d.prune_interval_s = 0.0  # 매 주기 확인
    ticks = iter([False, False, True])
    w.run_forever(stop=lambda: next(ticks), interval_s=0)
    assert calls['n'] == 3  # 기동 1회 + 주기 2회


def test_이벤트_정리_주기가_안_됐으면_다시_부르지_않는다(setup):
    _q, _log, _sent, make = setup
    w = make(gate=False)
    calls = {'n': 0}
    w.d.prune = lambda: calls.__setitem__('n', calls['n'] + 1) or 0
    w.d.prune_interval_s = 3600.0
    ticks = iter([False, False, True])
    w.run_forever(stop=lambda: next(ticks), interval_s=0)
    assert calls['n'] == 1  # 기동 시 1회뿐


def test_이벤트_정리가_실패해도_고리는_계속_돈다(setup):
    _q, _log, _sent, make = setup
    w = make(gate=False)

    def boom() -> int:
        raise RuntimeError('디스크 오류')

    w.d.prune = boom
    ticks = iter([False, True])
    w.run_forever(stop=lambda: next(ticks), interval_s=0)  # 예외가 새지 않는다


def test_주문_조회가_실패하면_running으로_남기지_않고_사람에게_넘긴다(setup):
    q, _log, sent, make = setup
    q.enqueue('A1', 'U1', {}, 'ts1')
    w = make(gate=False)

    def bad_lookup(_job):
        raise ValueError('허용 목록 밖 도구: run_script (hong@example.com)')

    w.d.parse_order = bad_lookup  # type: ignore[method-assign]
    job = w.tick()

    assert job is not None
    assert job.state == 'needs_ai'
    assert '주문 조회 실패' in (q.get('A1').error or '')
    assert all('hong@example.com' not in s for s in sent)


def test_같은_주문을_다시_접수하면_끝난_스레드를_지우고_새로_돈다(setup):
    q, _log, _sent, make = setup
    w = make(gate=False)
    wiped: list[str] = []
    w.d.reset_thread = wiped.append
    q.enqueue('A1', 'U1', {}, 'ts1')
    assert w.tick().state == 'done'
    # 끝난 주문을 다시 접수하면 같은 행(id) 이 되살아난다 — 스레드도 같다
    job, fresh = q.enqueue('A1', 'U1', {}, 'ts2')
    assert fresh and job.id == 1
    assert w.tick().state == 'done'
    assert wiped == ['job:1', 'job:1']


def test_승인_대기로_멈춘_스레드는_지우지_않는다(setup):
    q, _log, _sent, make = setup
    w = make(gate=True)
    wiped: list[str] = []
    w.d.reset_thread = wiped.append
    q.enqueue('A1', 'U1', {}, 'ts1')
    assert w.tick().state == 'needs_ai'
    assert '승인 대기' in q.get('A1').step
    wiped.clear()
    w._reset_finished_thread(1)  # 다음 노드(승인 뒤 결제)가 남아 있다
    assert wiped == []


class _FakeTabs:
    """열린 탭 집합을 흉내 낸다. 작업 중 새 탭이 생겼다고 치고, 닫힌 것을 기록한다."""

    def __init__(self) -> None:
        self.open = {'t-samba'}
        self.closed: list[str] = []

    def snapshot(self):
        return frozenset(self.open)

    def close_new(self, before):
        new = [t for t in self.open if t not in before]
        self.closed.extend(new)
        self.open -= set(new)
        return len(new)


def test_작업이_끝나면_그_작업이_연_탭을_닫는다(setup):
    q, _log, _sent, make = setup
    w = make(gate=False)
    tabs = _FakeTabs()
    w.d.tabs = tabs
    orig = w.d.graph.invoke

    def invoke_and_open_tab(*a, **k):
        tabs.open.add('t-order')  # 구매 에이전트가 주문서 탭을 열었다
        return orig(*a, **k)

    w.d.graph.invoke = invoke_and_open_tab  # type: ignore[method-assign]
    q.enqueue('A1', 'U1', {}, 'ts1')
    assert w.tick().state == 'done'
    assert tabs.closed == ['t-order'] and 't-samba' in tabs.open


def test_결제_단계에서_실패로_끝난_작업도_탭을_닫는다(tmp_path):
    """실기 2026-10-06 토스: 폰 승인 도중 하네스가 bridge_down 으로 접고 결제창 탭을 닫아, 폰에서는 승인됐는데
    PC 쪽 주문이 마무리되지 않았다. 결제 단계에 들어간 뒤 done 이 아니면 탭을 남긴다(다음 작업 시작 때 정리)."""
    reg = Registry.load(DEFAULT_ROOT)
    q = JobQueue(tmp_path / 'jobs.sqlite')
    tabs = _FakeTabs()
    w = Worker(
        WorkerDeps(
            queue=q, graph=None, version='vtest', report=lambda j, s: None, parse_order=order_of
        )
    )
    w.d.tabs = tabs

    def payer_cut(_a):
        tabs.open.add('t-pay-popup')  # 결제창이 떠 있는 채로
        return AgentResult(
            status='needs_ai', reason='브릿지 끊김', fail_reason=FailReason.BRIDGE_DOWN
        )

    log: list[str] = []
    w.d.graph = build_supervisor(
        reg,
        agents(log) | {'payer': payer_cut},
        checkpointer=MemorySaver(),
        gate=False,
        on_stage_start=w.mark_stage,
    )
    q.enqueue('A1', 'U1', {}, 'ts1')
    assert w.tick().state == 'needs_ai'
    assert tabs.closed == ['t-pay-popup'] and 't-pay-popup' not in tabs.open

    # 결제 전(구매 단계)에서 실패한 작업은 예전처럼 바로 닫는다
    tabs2 = _FakeTabs()
    w.d.tabs = tabs2
    w.d.graph = build_supervisor(
        reg,
        agents(log, fail_at='buy'),
        checkpointer=MemorySaver(),
        gate=False,
        on_stage_start=w.mark_stage,
    )
    orig = w.d.graph.invoke

    def invoke_and_open_tab(*a, **k):
        tabs2.open.add('t-order')
        return orig(*a, **k)

    w.d.graph.invoke = invoke_and_open_tab  # type: ignore[method-assign]
    q.enqueue('A2', 'U1', {}, 'ts2')
    assert w.tick().state in ('needs_ai', 'failed', 'fail')
    assert tabs2.closed == ['t-order']


def test_승인_대기_중에는_탭을_닫지_않고_재개_뒤에_닫는다(setup):
    q, _log, _sent, make = setup
    w = make(gate=True)
    tabs = _FakeTabs()
    w.d.tabs = tabs
    orig = w.d.graph.invoke

    def invoke_and_open_tab(*a, **k):
        tabs.open.add('t-order')
        return orig(*a, **k)

    w.d.graph.invoke = invoke_and_open_tab  # type: ignore[method-assign]
    q.enqueue('A1', 'U1', {}, 'ts1')
    job = w.tick()
    assert '승인 대기' in (job.step or '') and tabs.closed == []
    done = w.resume('A1', True, 'U1', stage='pay')
    assert done is not None and done.state == 'done'
    assert tabs.closed == ['t-order']


def test_브릿지가_바쁘면_큐를_집지_않는다(setup):
    q, log, _sent, make = setup
    w = make(gate=False)
    ready = {'v': False}
    w.d.ready = lambda: ready['v']
    q.enqueue('A1', 'U1', {}, 'ts1')
    assert w.tick() is None and q.get('A1').state == 'queued' and log == []
    ready['v'] = True
    assert w.tick().state == 'done'


def test_소싱처가_범위_밖으로_바뀐_주문은_돌리지_않는다(tmp_path):
    """무신사로 접수됐다가 삼바웨이브에서 롯데온으로 바뀐 주문 — 시작 직전에 건너뛴다(실기 2026-09-25)."""
    reg = Registry.load(DEFAULT_ROOT)
    q = JobQueue(tmp_path / 'jobs.sqlite')
    log: list[str] = []
    sent: list[str] = []
    graph = build_supervisor(reg, agents(log, None), checkpointer=MemorySaver(), gate=False)
    w = Worker(
        WorkerDeps(
            queue=q,
            graph=graph,
            version='vtest',
            report=lambda job, line: sent.append(line),
            parse_order=lambda job: OrderRef(
                order_no=job.order_no, source='LOTTEON', seller='포이즌', sku='티셔츠', qty=1
            ),
            sources=frozenset({'MUSINSA', '29CM'}),
        )
    )
    q.enqueue('L1', 'U1', {}, 'ts1')
    job = w.tick()
    assert job.state == 'needs_ai'
    assert log == []
    assert '범위 밖' in (job.error or '')


def test_마진_미달로_멈춰도_가격X_표시를_부르지_않는다(setup):
    """마진 미달은 쿠폰·적립 빠진 견적일 수 있다 — 자동 가격X·취소요청 금지(실기 2026-09-28)."""
    q, log, sent, _make = setup
    reg = Registry.load(DEFAULT_ROOT)
    marked: list[tuple[str, str | None]] = []
    graph = build_supervisor(reg, agents(log, None), checkpointer=MemorySaver(), gate=False)
    w = Worker(
        WorkerDeps(
            queue=q,
            graph=graph,
            version='vtest',
            report=lambda job, line: sent.append(line),
            parse_order=order_of,
            dry_run=False,
            flag_order=lambda no, err: marked.append((no, err)) or '가격X 표시함',
        )
    )
    job, _ = q.enqueue('A1', 'U1', {}, 'ts1')
    w._apply(job, {'outcome': 'needs_ai', 'fail_reason': 'margin'})
    assert marked == []
    assert any('가격X 보류' in s for s in sent)


@pytest.mark.parametrize(
    ('reason', 'flagged'),
    [
        ('확정 품절: buyer01 — buyer01: 주문 옵션 품절 표시 [...]', False),
        ('판매 종료 및 중지된 상품', False),
        ("모든 계정에서 살 수 없다(품절·실패): a — a: 옵션 불일치 ['65838704']", False),
        ('모든 계정에서 살 수 없다(품절·실패): a — a: 원가 못 읽음(None)', False),
    ],
)
def test_품절_실패는_자동으로_재고X_를_붙이지_않는다(setup, reason, flagged):
    """품절로 보여도 워커가 재고X·취소요청을 자동으로 찍지 않는다 — 검수자가 페이지 근거를 보고 적는다(2026-09-28)."""
    q, log, sent, _make = setup
    reg = Registry.load(DEFAULT_ROOT)
    marked: list[tuple[str, str | None]] = []
    graph = build_supervisor(reg, agents(log, None), checkpointer=MemorySaver(), gate=False)
    w = Worker(
        WorkerDeps(
            queue=q,
            graph=graph,
            version='vtest',
            report=lambda job, line: sent.append(line),
            parse_order=order_of,
            dry_run=False,
            flag_order=lambda no, err: marked.append((no, err)) or '재고X 표시함',
        )
    )
    job, _ = q.enqueue('S1', 'U1', {}, 'ts1')
    result = AgentResult(status='fail', reason=reason, fail_reason=FailReason.OUT_OF_STOCK)
    w._apply(
        job,
        {
            'outcome': 'needs_ai',
            'fail_reason': 'out_of_stock',
            'results': {'buyer.musinsa': result},
        },
    )
    assert (marked == [('S1', 'out_of_stock')]) is flagged
    if not flagged:
        assert any('재고X 보류' in s for s in sent)


def _auto_worker(setup, marked):
    q, log, sent, _make = setup
    reg = Registry.load(DEFAULT_ROOT)
    graph = build_supervisor(reg, agents(log, None), checkpointer=MemorySaver(), gate=False)
    w = Worker(
        WorkerDeps(
            queue=q,
            graph=graph,
            version='vtest',
            report=lambda job, line: sent.append(line),
            parse_order=order_of,
            dry_run=False,
            flag_order=lambda no, err, ev=None: marked.append((no, err, ev)) or '표시함',
        )
    )
    return q, sent, w


def _ref(seller: str) -> OrderRef:
    return OrderRef(
        order_no='X1',
        source='MUSINSA',
        seller=seller,
        sku='상품',
        revenue=43600,
        product_url='https://www.musinsa.com/products/1',
    )


def test_확정_품절은_근거를_적고_자동으로_취소중(setup):
    """사용자 2026-09-29: 페이지에서 확인한 품절은 사람 검수 없이 취소중 — 근거(사유 글자)를 메모에 싣는다."""
    marked: list = []
    q, sent, w = _auto_worker(setup, marked)
    job, _ = q.enqueue('X1', 'U1', {}, 'ts1')
    result = AgentResult(
        status='fail',
        reason='확정 품절: a — a: 주문 옵션 품절 표시 [95 품절]',
        fail_reason=FailReason.OUT_OF_STOCK,
    )
    w._apply(
        job,
        {
            'outcome': 'needs_ai',
            'fail_reason': 'out_of_stock',
            'order': _ref('KT알파쇼핑'),
            'results': {'buyer.musinsa': result},
        },
    )
    assert len(marked) == 1 and marked[0][1] == 'out_of_stock'
    assert '품절 확인' in marked[0][2] and '95 품절' in marked[0][2]
    assert any('자동 취소중' in s for s in sent)


def test_포이즌_품절도_자동으로_취소중(setup):
    """패널티 금액 확인은 보류 — 포이즌도 근거가 있으면 바로 취소중(사용자 2026-09-30)."""
    marked: list = []
    q, sent, w = _auto_worker(setup, marked)
    job, _ = q.enqueue('X1', 'U1', {}, 'ts1')
    result = AgentResult(
        status='fail', reason='확정 품절: a — a: 품절', fail_reason=FailReason.OUT_OF_STOCK
    )
    w._apply(
        job,
        {
            'outcome': 'needs_ai',
            'fail_reason': 'out_of_stock',
            'order': _ref('poison(x)'),
            'results': {'buyer.musinsa': result},
        },
    )
    assert len(marked) == 1
    assert any('자동 취소중' in s for s in sent)


def test_마진_미달은_주문서_원가가_있으면_자동으로_취소중(setup):
    marked: list = []
    q, sent, w = _auto_worker(setup, marked)
    job, _ = q.enqueue('X1', 'U1', {}, 'ts1')
    buy = AgentResult(
        status='ok',
        reason='ok',
        payload={'cost': 48480, 'margin_pct': -9.0, 'account': 'buyer01', 'card': '무신사페이'},
    )
    w._apply(
        job,
        {
            'outcome': 'needs_ai',
            'fail_reason': 'margin',
            'order': _ref('KT알파쇼핑'),
            'results': {'buyer.musinsa': buy},
        },
    )
    assert len(marked) == 1 and marked[0][1] == 'margin'
    assert '48,480' in marked[0][2] and '43,600' in marked[0][2]


@pytest.mark.parametrize('confirmed', [True, False])
def test_verified_cancellation_is_terminal_but_unverified_stays_needs_ai(setup, confirmed):
    q, sent, w = _auto_worker(setup, [])
    w.d.cancel_confirmed = lambda key, error: confirmed
    job, _ = q.enqueue('X1', 'U1', {}, 'ts1')
    buy = AgentResult(status='ok', reason='ok', payload={'cost': 48480, 'margin_pct': -9.0})
    w._apply(job, {'outcome': 'needs_ai', 'fail_reason': 'margin',
                  'order': _ref('KT알파쇼핑'), 'results': {'buyer.musinsa': buy}})
    assert q.get_by_id(job.id).state == ('cancelled' if confirmed else 'needs_ai')


@pytest.mark.parametrize(
    ('export_status', 'expect_alert'),
    [
        ('conflict', True),
        ('error', True),
        ('done', False),
        ('pending', False),
        ('skipped', False),
    ],
)
def test_외부_기입_conflict_error는_보고에_남는다(setup, export_status, expect_alert):
    # 리뷰 지적 — I1: conflict·error 는 report 만으로 완료 문구에 묻혀 운영자에게 안 보였다
    q, _log, sent, _make = setup
    reg = Registry.load(DEFAULT_ROOT)
    graph = build_supervisor(reg, agents([], None), checkpointer=MemorySaver(), gate=False)
    w = Worker(
        WorkerDeps(
            queue=q,
            graph=graph,
            version='vtest',
            report=lambda job, line: sent.append(line),
            parse_order=order_of,
        )
    )
    job, _ = q.enqueue('A1', 'U1', {}, 'ts1')
    exporter_result = AgentResult(
        status='ok', reason=f'외부 기입 {export_status} 사유', payload={'export': export_status}
    )
    w._apply(job, {'outcome': 'done', 'results': {'exporter': exporter_result}})
    alerts = [s for s in sent if '외부 기입' in s and export_status in s]
    assert (len(alerts) == 1) is expect_alert


def test_검증_전_결제수단은_자동_승인하지_않는다(tmp_path):
    """페이코처럼 실결제 검증 전 수단이 뽑히면 사람 승인을 기다린다(2026-09-25)."""
    reg = Registry.load(DEFAULT_ROOT)
    q = JobQueue(tmp_path / 'jobs.sqlite')
    log: list[str] = []
    sent: list[str] = []
    graph = build_supervisor(reg, agents(log, None), checkpointer=MemorySaver(), gate=True)
    w = Worker(
        WorkerDeps(
            queue=q,
            graph=graph,
            version='vtest',
            report=lambda job, line: sent.append(line),
            parse_order=order_of,
            auto_approve=True,
            manual_approve_methods=('현대',),
        )
    )
    q.enqueue('A1', 'U1', {}, 'ts1')
    job = w.tick()
    assert job.state == 'needs_ai'
    assert 'pay' not in log
    assert any('수동 승인 필요' in s for s in sent)


@pytest.mark.parametrize('reason,override', [
    ('카카오페이 폰 비밀번호를 기다렸지만 결제 완료 화면이 안 떴다(재결제 금지 — 주문내역 확인) [카카오페이 54,000원]', False),
    ('phone_approve_payment 거절: refused: no-phone', False),
    ('phone_approve_payment 거절: refused: no-phone', True),
])
def test_카카오페이_비밀번호_미입력이면_다른_수단으로_사지_않고_메모만_남긴다(tmp_path, reason, override):
    """사용자 2026-10-01: 카카오페이 최저가면 결제 시도·알림 뒤 안 되면 네이버페이로 사지 말고 메모만 — 사람이 산다."""
    reg = Registry.load(DEFAULT_ROOT)
    q = JobQueue(tmp_path / 'jobs.sqlite')
    acts = agents([])
    acts['buyer.musinsa'] = lambda _a: AgentResult(status='ok', reason='카카오페이 선택',
                                                  payload={'account': 'a', 'card': '카카오페이', 'cost': 54000, 'margin_pct': 12.5})
    acts['payer'] = lambda _a: AgentResult(
        status='needs_ai',
        reason=reason,
        fail_reason=FailReason.PAY_INTERRUPTED,
    )
    memos: list[tuple[str, str]] = []
    graph = build_supervisor(reg, acts, checkpointer=MemorySaver(), gate=False)
    w = Worker(
        WorkerDeps(
            queue=q,
            graph=graph,
            version='vtest',
            report=lambda j, l: None,
            parse_order=order_of,
            dry_run=False,
            add_memo=lambda no, line: memos.append((no, line)) or True,
        )
    )
    q.enqueue('A1', 'U1', {'card': '카카오페이'} if override else {}, 'ts1')
    w.tick()
    job = q.get('A1')
    assert job.state == 'needs_ai'
    assert job.options.get('card') in (None, '카카오페이')
    assert memos and memos[0][0] == 'A1' and '재결제 금지' in memos[0][1]
    if '54,000원' in reason:
        assert '54,000원' in memos[0][1]


def test_failed_kakao_result_appends_note_without_requeue(setup):
    q, _, _, make = setup
    w = make(gate=False)
    w.d.dry_run = False
    notes = ['existing note']
    w.d.add_memo = lambda no, line: notes.append(line) or True
    q.enqueue('A1', 'U1', {}, 'ts1')
    job = q.claim()
    out = {
        'outcome': 'failed',
        'fail_reason': FailReason.PAY_INTERRUPTED,
        'results': {
            'buyer.musinsa': AgentResult(status='ok', reason='selected',
                                        payload={'card': '카카오페이', 'cost': 54000}),
            'payer': AgentResult(status='fail', reason='payment connection lost',
                                 fail_reason=FailReason.PAY_INTERRUPTED),
        },
    }
    result = w._apply(job, out)
    assert result.state == 'failed'
    assert notes[0] == 'existing note'
    assert len(notes) == 2
    assert '재결제 금지' in notes[1]
    assert q.claim() is None
    assert q.get('A1').id == job.id


def test_끝난_작업은_뒤처리를_부르고_결과를_보고한다(setup):
    q, log, sent, make = setup
    w = make(gate=False)
    w.d.dry_run = False
    calls: list[str] = []
    w.d.after_done = lambda job, out: calls.append(job.order_no) or 'SSG 선물 받기 완료'
    q.enqueue('A1', 'U1', {}, 'ts1')
    assert w.tick().state == 'done'
    assert calls == ['A1']
    assert any('SSG 선물 받기 완료' in s for s in sent)


@pytest.mark.parametrize('memo_fails', [False, True])
def test_paid_ssg_gift_failure_is_memoed_without_repurchase(setup, memo_fails):
    q, log, sent, make = setup
    w = make(gate=False)
    w.d.dry_run = False
    w.d.after_done = lambda job, out: 'SSG 선물 수락 실패 — 알리페이 화면 보호 중'
    memos = []

    def add_memo(key, text):
        memos.append((key, text))
        if memo_fails:
            raise RuntimeError('memo unavailable')

    w.d.add_memo = add_memo
    q.enqueue('A1', 'U1', {}, 'ts1')
    assert w.tick().state == 'done'
    assert len(memos) == 1
    assert '재결제 금지' in memos[0][1]
    assert not any(j.state == 'queued' for j in q.live())


def test_폰_구매_소싱처는_그래프_없이_처리기로_끝낸다(setup):
    """중국 크림(SHIHUO) 주문 — 得物 앱 처리기(사용자 2026-10-01)."""
    q, log, sent, make = setup
    w = make(gate=False)
    w.d.dry_run = False
    w.d.parse_order = lambda job: OrderRef(
        order_no=job.order_no, source='SHIHUO', seller='크림', sku='S1', qty=1
    )
    w.d.phone_sources = {'SHIHUO': lambda job, order: ('done', None, '得物 110 원가 117,439원')}
    q.enqueue('A1', 'U1', {}, 'ts1')
    assert w.tick().state == 'done'
    assert log == []  # 브라우저 그래프(구매·결제·기록)는 돌지 않았다
    assert any('得物 110' in s for s in sent)


@pytest.mark.parametrize('fail', ['unknown', 'pay_interrupted', 'verify_mismatch'])
def test_폰_구매_실패는_기록하고_결제전만_AI에_넘긴다(setup, tmp_path, fail):
    q, log, sent, make = setup
    w = make(gate=False)
    w.d.dry_run = False
    w.d.parse_order = lambda job: OrderRef(
        order_no=job.order_no, source='SHIHUO', seller='크림', sku='S1', qty=1
    )
    w.d.phone_sources = {'SHIHUO': lambda job, order: ('needs_ai', fail, '상품 화면을 못 읽음')}
    w.d.events = EventLog(tmp_path / 'phone-events.sqlite')
    calls = []
    w.d.operator = lambda job, code, reason: calls.append((code, reason))
    job, _ = q.enqueue('A1', 'U1', {}, 'ts1')
    assert w.tick().state == 'needs_ai'
    assert len(calls) == (1 if fail == 'unknown' else 0)
    assert w.d.events.of_job(job.id)[0]['payload']['fail_reason'] == fail


def test_네이버페이_창_계정_불일치면_그_계정만_빼고_한_번_다시_산다(tmp_path):
    """실기 2026-10-01: ABC cannonfort 프로필의 네이버가 키마스터 연결 계정(edelvise06)이 아닌 계정으로 로그인돼
    결제 비밀번호를 넣지 않고 멈췄다 — 결제는 안 됐으니 그 계정을 빼고 다시 산다(두 번은 하지 않는다)."""
    from samba_agent.agents.payer import NAVERPAY_MISMATCH_MARK, naverpay_mismatch
    from samba_agent.queue.worker import ACCOUNT_RETRY_KEY

    raw = (
        'fill_secret 거절: refused: NAVERPAY_ACCOUNT_MISMATCH — the Naver Pay window is signed in as cannonfort, '
        'but the KeyMaster account to pay with is edelvise06. Sign out inside the Naver Pay window'
    )
    assert naverpay_mismatch(raw) == ('cannonfort', 'edelvise06')
    assert naverpay_mismatch('ok: the app entered the payment password') is None

    reg = Registry.load(DEFAULT_ROOT)
    q = JobQueue(tmp_path / 'jobs.sqlite')
    acts = agents([])
    acts['payer'] = lambda _a: AgentResult(
        status='needs_ai',
        reason=f'{NAVERPAY_MISMATCH_MARK}: 프로필 cannonfort 의 네이버페이 창은 cannonfort 로 로그인돼 있고 키마스터 연결 '
        '계정은 edelvise06 다 — 결제 비밀번호는 넣지 않았다(결제 안 됨)',
        fail_reason=FailReason.PERMISSION_DENIED,
    )
    sent: list[str] = []
    graph = build_supervisor(reg, acts, checkpointer=MemorySaver(), gate=False)
    w = Worker(
        WorkerDeps(
            queue=q,
            graph=graph,
            version='vtest',
            report=lambda j, l: sent.append(l),
            parse_order=order_of,
            dry_run=False,
        )
    )
    q.enqueue('A1', 'U1', {}, 'ts1')
    w.tick()
    job = q.get('A1')
    assert job.state == 'queued'  # 다시 큐에 들어갔다
    assert job.options.get('skip_accounts') == 'cannonfort' and job.options.get(ACCOUNT_RETRY_KEY)
    assert any('cannonfort 계정을 빼고' in s for s in sent)
    # 두 번째도 같은 사유면 더 돌리지 않고 사람에게 남긴다
    w.tick()
    assert q.get('A1').state == 'needs_ai'


def test_결제창_로그인_화면으로_멈춘_계정을_알아낸다():
    from samba_agent.queue.worker import _mismatch_profile

    reason = (
        '결제창이 로그인 화면이다(id.payco.com) — 프로필 rbf15 에서 결제 앱(네이버 등)에 '
        '먼저 로그인해야 한다. 결제 비밀번호는 넣지 않았다(결제 안 됨)'
    )
    assert _mismatch_profile(reason) == 'rbf15'
    # 계정을 모르면 뺄 계정도 없다
    assert _mismatch_profile(reason.replace('rbf15', '-')) == ''
    assert _mismatch_profile('옵션 불일치') == ''


# ==================== 같은 상품주문번호 두 행 ====================


def test_같은_주문번호_두_행을_각각_끝까지_돌린다(setup):
    """실기 20261005DFA7D9 — 230·210 이 각각 작업이다. 승인 버튼 값은 행 id 라 서로 섞이지 않는다."""
    q, log, _sent, make = setup
    q.enqueue('X', 'intake', {}, 'ts1', wave_id='ord_A')
    q.enqueue('X', 'intake', {}, 'ts2', wave_id='ord_B')
    w = make(gate=True)
    asked: list[tuple[str, str]] = []
    w.d.approval_report = lambda job, key, stage, summary: asked.append((key, stage))

    first = w.tick()
    assert first.wave_id == 'ord_A' and first.state == 'needs_ai'
    second = w.tick()
    assert second.wave_id == 'ord_B' and second.state == 'needs_ai'
    assert asked == [('ord_A', 'pay'), ('ord_B', 'pay')]

    # 둘째 행만 승인 — 첫 행은 그대로 대기
    done = w.resume('ord_B', approved=True, by='U9', stage='pay')
    assert done.wave_id == 'ord_B' and done.state == 'done'
    assert q.get('ord_A').state == 'needs_ai'
    assert log == ['buy', 'buy', 'pay', 'record', 'verify']
    done_a = w.resume('ord_A', approved=True, by='U9', stage='pay')
    assert done_a.state == 'done'
    assert all(j.state == 'done' for j in (q.get('ord_A'), q.get('ord_B')))


def test_표시_취소와_메모는_행_id_로_부른다(tmp_path):
    reg = Registry.load(DEFAULT_ROOT)
    q = JobQueue(tmp_path / 'jobs.sqlite')
    log: list[str] = []
    sent: list[str] = []
    marked: list[tuple[str, str]] = []
    graph = build_supervisor(reg, agents(log, None), checkpointer=MemorySaver(), gate=False)
    w = Worker(
        WorkerDeps(
            queue=q,
            graph=graph,
            version='vtest',
            report=lambda job, line: sent.append(line),
            parse_order=order_of,
            dry_run=False,
            flag_order=lambda key, err: marked.append((key, err)) or '표시함',
        )
    )
    job, _ = q.enqueue('X', 'intake', {}, 'ts1', wave_id='ord_B')
    w._apply(job, {'outcome': 'failed', 'fail_reason': 'bridge_down'})
    assert marked == [('ord_B', 'bridge_down')]
    assert any(s.startswith('X ') for s in sent)  # 보고는 사람이 아는 주문번호로


def test_주문_조회가_행이_여럿이라_실패하면_사람에게_넘긴다(setup):
    from samba_agent.queue.orders import AmbiguousOrder

    q, _log, sent, make = setup
    q.enqueue('X', 'U1', {}, 'ts1')  # 슬랙 수동 접수 — 행 id 없음
    w = make(gate=False)

    def ambiguous(_job):
        raise AmbiguousOrder('행이 여럿인 주문 — 행 id 로 접수: ord_A(230), ord_B(210)')

    w.d.parse_order = ambiguous
    job = w.tick()
    assert job.state == 'needs_ai'
    assert 'ord_A' in job.error and 'ord_B' in job.error
    assert any('행 id 로 접수' in s for s in sent)


def test_결제_전_일시_오류는_하네스가_다시_하고_결제_가능성이_있으면_하지_않는다():
    from samba_agent.queue.worker import is_transient_prepay

    assert is_transient_prepay('得物 검색 버튼(搜索)을 못 찾았다')
    assert is_transient_prepay('SSG 선물 진입 실패: 선물 정보 화면이 안 뜸')
    assert is_transient_prepay('알리페이 결제창이 안 떴다(결제 전)')
    # 결제가 됐을 수 있는 사유는 자동으로 다시 사지 않는다(중복 결제)
    assert not is_transient_prepay('알리페이 결제 승인 실패: refused: verify-failed')
    assert not is_transient_prepay(
        '결제됐는지 화면에서 확인되지 않는다 — 사람이 봐야 한다(재결제 금지)'
    )
    assert not is_transient_prepay('결제 비밀번호 키패드가 뜨지 않았다(10회 확인)')
    assert not is_transient_prepay('주문서가 이 주문과 다르다 — 결제하지 않음')
    assert not is_transient_prepay('')


def test_수단_라디오_대응_실패_재시도는_29cm_비교를_끈다(setup):
    # 실기 2026-10-15 무신사 모자 2306: 29CM 가 더 싸 같은 라디오 실패로 10분씩 3번 멈췄다
    q, _log, _sent, make = setup
    w = make(gate=False)
    job, _ = q.enqueue('X', 'intake', {}, 'ts1')
    retried = w._retry_transient(job, '결제창을 열지 못했다: 수단 라디오 대응 실패')
    assert retried is not None
    assert retried.options.get('no_cross') is True
    job2, _ = q.enqueue('Y', 'intake', {}, 'ts2')
    other = w._retry_transient(job2, '得物 검색 버튼(搜索)을 못 찾았다')
    assert other is not None
    assert 'no_cross' not in other.options


def test_집은_뒤에_보류가_걸리면_무신사_주문은_비켜_둔다(setup, tmp_path, monkeypatch):
    # 작업을 집은 순간과 채우기 시작이 겹치면(집기 전엔 보류 없음 → 주문 조회 뒤 보류) 무신사 주문은 사지 않는다
    from samba_agent.ops import musinsa_hold

    q, log, sent, make = setup
    states = iter([None, '무신사머니 상품권 채우기'])
    monkeypatch.setattr(musinsa_hold, 'active', lambda path=None: next(states, '무신사머니 상품권 채우기'))
    q.enqueue('A1', 'U1', {}, 'ts1')
    job = make(gate=False).tick()
    assert job.state == 'needs_ai'
    assert job.error == musinsa_hold.HOLD_ERROR
    assert log == []  # 구매 단계에 들어가지 않았다
    assert any('보류' in s for s in sent)


def test_상품권_채우기_중에도_무신사_아닌_주문은_산다(setup, tmp_path, monkeypatch):
    # 사장님 2026-12-01: 하네스 전체가 아니라 폰 쓰는 일과 무신사 주문만 쉰다
    from samba_agent.agents.contracts import OrderRef
    from samba_agent.ops import musinsa_hold

    q, _log, _sent, make = setup
    hold_file = tmp_path / 'hold2.json'
    monkeypatch.setattr(musinsa_hold, 'HOLD_FILE', hold_file)
    q.enqueue('B1', 'U1', {}, 'ts1')
    w = make(gate=False)
    w.d.parse_order = lambda job: OrderRef(order_no=job.order_no, source='LOTTEON', seller='x', sku='S1', qty=1)
    with musinsa_hold.hold('무신사머니 상품권 채우기', hold_file):
        job = w.tick()
    assert job is not None and job.error != musinsa_hold.HOLD_ERROR
