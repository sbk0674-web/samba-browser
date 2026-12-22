"""실행기 — 큐에서 1건 집어 감독자 그래프를 돌리고, 결과를 큐와 슬랙에 쓴다.

손발(앱)이 하나라 한 번에 1건이다. 승인 대기(interrupt)에서 멈추면 큐 상태를
needs_ai 으로 두고 사람이 슬랙에서 승인할 때까지 기다린다(스펙 §10-1).
"""

import logging
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from samba_agent.agents.base import JOB_DEADLINE
from samba_agent.agents.contracts import OrderRef
from samba_agent.failures import FailReason
from samba_agent.ops.events import EventLog
from samba_agent.ops.masking import mask_text
from samba_agent.ops.tracing import run_metadata, traced
from samba_agent.queue.db import PAY_STARTED_STEP, Job, JobQueue
from samba_agent.queue.tabs import TabJanitor
from samba_agent.supervisor.approval import resume_command
from samba_agent.wave.flags import auto_cancel_evidence

THREAD_PREFIX = 'job:'
# 카카오페이 비밀번호를 사람이 끝내 안 넣어 멈춘 결제(payer 문구) — 다른 수단으로 사지 않고 메모만 남긴다
KAKAO_FALLBACK_MARK = '카카오페이 폰 비밀번호를 기다렸지만'

_log = logging.getLogger(__name__)


@dataclass
class WorkerDeps:
    """실행기가 쓰는 것들. 테스트는 여기에 가짜를 넣는다.

    ``version`` 은 tick 마다 다시 불러야 한다 — 규칙 파일을 PUT 으로 고치면
    harness_version 이 바뀌는데, 기동 시점 문자열로 고정하면 워커가 옛 버전을
    계속 기록한다(리뷰 지적 — Important 1). 기존 테스트 호환을 위해 문자열이
    오면 ``__post_init__`` 에서 상수를 돌려주는 콜러블로 감싼다.
    """

    queue: JobQueue
    graph: object  # CompiledGraph
    version: Callable[[], str] | str
    report: Callable[[Job, str], None]
    parse_order: Callable[[Job], OrderRef]
    # 승인 요청 전용 통로 — 슬랙 버튼을 달아 보낸다(리뷰 지적 — Critical 1).
    # 주입하지 않으면 평문 보고(report)로 떨어진다.
    approval_report: Callable[[Job, str, str, str], None] | None = None
    # settings.dry_run 이 아직 여기까지 안 들어와서 당장은 기본값 True 로 주입한다.
    dry_run: bool = True
    # dry-run 에서 결제 비밀번호를 몇 자리만 눌러 보고 취소할지(0 이면 결제창까지만)
    dry_run_digits: int = 0
    # 관측(스펙 §4.5 1단계) — 주입하면 실행 1건이 LangSmith span + 로컬 이벤트로 남는다.
    # 없으면 추적 없이 그냥 돈다(테스트·오프라인)
    events: EventLog | None = None
    env: str = 'dev'
    prompt_commit: str = '-'
    # 이행하지 못한 주문 표시(가격X·재고X) — (작업 키(행 id), 실패 사유) → 결과 한 줄(붙일 게 없으면 None).
    # dry-run 에서는 부르지 않는다
    flag_order: Callable[..., str | None] | None = None
    cancel_confirmed: Callable[[str, str], bool] | None = None
    # 주문 메모 한 줄 덧붙이기(작업 키(행 id), 글) — 카카오페이 최저가인데 비밀번호를 못 받은 주문에 쓴다. 없으면 보고만 한다
    add_memo: Callable[[str, str], bool] | None = None
    # 끝난(done) 작업 뒤처리 — (작업, 그래프 결과) → 보고할 한 줄(할 일 없으면 None). SSG 선물 수락(폰)에 쓴다
    after_done: Callable[[Job, dict], str | None] | None = None
    # AI 대행 — 결제 전에 막힌 작업의 판단을 맡긴다. (작업, 오류 코드, 사유) → 맡았으면 True
    operator: Callable[[Job, str | None, str], bool] | None = None
    # 바빠서 판단을 못 받은 needs_ai 를 한 건씩 AI 대행에 다시 맡긴다(큐가 한가할 때 tick 이 부른다)
    operator_drain: Callable[[], bool] | None = None
    # 브라우저 그래프 대신 폰으로 사는 소싱처(대문자 id → 처리기). 처리기는 (작업, 주문) → (결과, 오류 코드, 보고)
    # 중국 크림(SHIHUO) 주문 — 得物 앱 구매(사용자 2026-10-01)
    phone_sources: dict[str, Callable[[Job, OrderRef], tuple[str, str | None, str]]] = field(
        default_factory=dict
    )
    # 처리할 소싱처 범위(대문자 id). 비어 있으면 거르지 않는다. 접수 뒤 삼바웨이브에서 소싱처가 바뀐 주문을
    # 시작 직전에 한 번 더 거른다(실기 2026-09-25: 무신사로 접수된 주문이 롯데온으로 바뀌어 돌았다)
    sources: frozenset[str] = frozenset()
    # 자동 승인에서 빼는 결제수단 표시 이름(승인 요약의 '카드:' 에 들어 있으면 사람 승인을 기다린다)
    manual_approve_methods: tuple[str, ...] = ()
    # 보관 기간 지난 이벤트 정리(EventLog.prune). 기동 시 1회 + 주기마다 부른다(리뷰 지적 — Minor)
    prune: Callable[[], int] | None = None
    prune_interval_s: float = 6 * 60 * 60
    # 끝난 실행의 체크포인트 스레드를 지운다(체크포인터의 delete_thread). 같은 job id 로 다시 접수될 때
    # 지난 실행의 attempts·results 가 새 실행에 섞이지 않게 한다. 없으면 지우지 않는다(테스트)
    reset_thread: Callable[[str], None] | None = None
    # 작업이 연 브라우저 탭을 끝날 때 닫는다(실기: 옛 주문서 탭을 다음 작업이 읽어 원가 오독).
    # 없으면 닫지 않는다(테스트)
    tabs: TabJanitor | None = None
    # True 면 작업이 끝나도 탭을 바로 닫지 않고 **다음 작업이 시작할 때** 닫는다 — 사용자가 결과 화면(주문서·
    # 실패 화면)을 눈으로 확인할 수 있어야 한다(사용자 지시 2026-09-24). 옛 주문서 오독은 다음 작업 시작 전 정리로 막는다
    keep_tabs: bool = False
    # 한 작업의 시간 상한(초). 넘기면 결제 전 단계의 다음 도구 호출에서 needs_ai(timeout) 으로 끝난다.
    # 0 이면 상한 없음. 실기 2026-10-26: 한 작업이 75분을 먹어 큐 6건이 멈췄다
    job_max_s: float = 20 * 60
    # True 면 결제 승인 요청을 즉시 승인한다(SAMBA_AUTO_APPROVE — 사용자가 자동 이행을 켠 경우)
    auto_approve: bool = False
    # 브릿지가 지금 일을 받을 수 있는가(앱 채팅이 도는 동안은 409 busy). 거짓이면 큐를 집지 않고
    # 다음 주기를 기다린다 — 실기: 사용자가 앱에서 채팅을 돌리는 동안 5건이 전부 bridge_down 으로 사람에게 넘어갔다
    ready: Callable[[], bool] | None = None
    # 큐를 집기 직전(작업 사이)에 부르는 가벼운 일 — 롯데온 로그인 세션 유지(ops/lotteon_keepalive.py).
    # 워커 스레드에서 돌아 구매 작업과 겹치지 않는다. 때가 아니면 바로 돌아와야 한다(2초마다 불린다)
    between_jobs: Callable[[], None] | None = None

    def __post_init__(self) -> None:
        if isinstance(self.version, str):
            fixed = self.version
            self.version = lambda: fixed


class Worker:
    """큐 ↔ 감독자 그래프."""

    def __init__(self, deps: WorkerDeps) -> None:
        self.d = deps
        self._last_prune: float | None = None
        # 작업 id → 시작 시점 탭 목록. 승인 대기로 멈춘 작업은 재개 뒤 닫으려고 남겨 둔다
        self._tab_marks: dict[int, frozenset[str]] = {}
        # keep_tabs 일 때 아직 안 닫은 지난 작업의 시작 시점 탭 목록(가장 오래된 것 하나면 충분하다)
        self._deferred_mark: frozenset[str] | None = None
        # 결제 단계에 들어간 작업 id — 결제가 시작된 뒤 끝나지 못한(done 아닌) 작업은 결제창 탭을 닫지 않는다
        self._pay_started: set[int] = set()
        self._pay_cards: dict[int, str] = {}

    def _start_gift_drain(self, drain: Callable[[], object]) -> None:
        """선물 별도 재검증(폰)을 백그라운드 스레드 하나로 돌린다. 이미 돌고 있으면 새로 시작하지 않는다."""
        thread = getattr(self, '_gift_drain_thread', None)
        if thread is not None and thread.is_alive():
            return

        def _run() -> None:
            try:
                drain()
            except Exception:  # noqa: BLE001 — 구매 큐를 다시 실행하지 않는다
                _log.exception('선물 별도 재검증 실패 — 대기 유지')

        self._gift_drain_thread = threading.Thread(target=_run, name='gift-drain', daemon=True)
        self._gift_drain_thread.start()

    def tick(self) -> Job | None:
        """queued 1건을 집어 끝까지(또는 승인 대기까지) 돌린다. 없으면 None."""
        if self.d.ready is not None and not self.d.ready():
            return None
        # 무신사머니 상품권 채우기 중에는 폰을 쓰는 일(SSG 선물 수락 정리)만 쉰다 — 구매 큐는 그대로 돈다
        # (사장님 2026-12-01 "하네스 전체가 아니라 폰 컨트롤 부분만"). 무신사·29CM 주문만 아래에서 따로 비켜 둔다
        from samba_agent.ops import musinsa_hold

        # 다른 폰으로 채우는 중이면 이 폰(선물 수락 폰)의 일은 그대로 돈다 — 폰별(2026-12-01)
        phone_held = musinsa_hold.phone_busy()
        # SSG 선물 업무폰 수락은 구매 큐가 비었을 때만 돌아 하루 종일 밀렸다(사용자 2026-11-04 컴플레인) —
        # 구매를 집기 전에 기한이 된 수락 1건을 먼저 처리한다
        drain = getattr(self.d.after_done, 'drain', None)
        if not self.d.dry_run and callable(drain) and not phone_held:
            # 폰 화면 조작(adb)은 한 번에 5분 넘게 걸린다 — 같은 스레드에서 돌리면 그동안 구매 큐가 통째로 멈춘다
            # (실기 2026-11-29 16:07~: 대기 7건이 폰 선물 수락 재확인 뒤에 줄을 섰다, 사용자 "언제 주문처리할래").
            # 별도 스레드 하나에서 돌리고 구매는 바로 이어 간다. 폰이 이미 쓰이는 중이면 이번 회차는 건너뛴다
            self._start_gift_drain(drain)
        if self.d.between_jobs is not None:
            try:
                self.d.between_jobs()
            except Exception:  # noqa: BLE001 — 곁다리 일이 실패해도 구매 큐는 돈다
                _log.exception('작업 사이 처리 실패 — 구매는 계속한다')
        job = self.d.queue.claim()
        if job is None:
            if self.d.operator_drain is not None:
                try:
                    self.d.operator_drain()
                except Exception:  # noqa: BLE001 — AI 대행 재시도 실패가 큐 순환을 멈추면 안 된다
                    _log.exception('AI 대행 재시도 실패')
            return None
        version = self.d.version()
        self.d.queue.set_version(job.id, version)
        self.d.report(job, f'접수: {job.order_no} 처리 시작(하네스 {version})')
        # 주문 조회(브릿지)도 예외가 날 수 있다 — running 으로 남기지 않고 사람에게 넘긴다
        try:
            order = self.d.parse_order(job)
        except Exception as e:  # noqa: BLE001 — 조회 실패 사유는 다양하다(브릿지·JSON·누락 필드)
            msg = mask_text(str(e))[:300]
            self.d.queue.finish(job.id, 'needs_ai', error=f'주문 조회 실패: {msg}')
            self.d.report(job, f'주문 조회 실패 — AI 직접 확인 필요: {msg}')
            return self.d.queue.get_by_id(job.id)
        if not self.d.dry_run and order.wave_status in {'cancel_requested', 'cancelling', 'cancelled'}:
            # 대기 중 취소된 주문은 하네스 작업만 끝낸다. 마켓·삼바 상태는 건드리지 않는다.
            self.d.queue.finish(job.id, 'cancelled', error=order.wave_status)
            self.d.report(job, f'{job.order_no} 삼바 {order.wave_status} — 견적·결제 생략')
            return self.d.queue.get_by_id(job.id)
        if self.d.sources and order.source.upper() not in self.d.sources:
            why = f'처리 범위 밖 소싱처: {order.source or "(없음)"} — 범위 {sorted(self.d.sources)}'
            self.d.queue.finish(job.id, 'needs_ai', error=why)
            self.d.report(job, f'{job.order_no} 건너뜀 — {why}')
            return self.d.queue.get_by_id(job.id)
        # 무신사머니 상품권 채우기 중에는 무신사·29CM 주문을 사지 않고 비켜 둔다(사장님 2026-12-01).
        # 보류가 풀리면 접수기가 다시 큐에 넣는다(시도 횟수 안 늘림) — ops/musinsa_hold.py
        from samba_agent.ops import musinsa_hold

        held = musinsa_hold.blocks(order.source)
        if held:
            self.d.queue.finish(job.id, 'needs_ai', error=musinsa_hold.HOLD_ERROR)
            self.d.report(job, f'{job.order_no} 잠시 보류 — {held} 중이라 끝나면 자동으로 다시 산다')
            return self.d.queue.get_by_id(job.id)
        handler = self.d.phone_sources.get(order.source.upper())
        if handler is not None:
            if self.d.tabs is not None:
                self._close_leftovers(job)
                self._tab_marks[job.id] = self.d.tabs.snapshot()
            return self._cleanup_tabs(self._run_phone_order(job, order, handler))
        self._reset_finished_thread(job.id)
        if self.d.tabs is not None:
            self._close_deferred(job)
            self._close_leftovers(job.order_no)
            self._tab_marks[job.id] = self.d.tabs.snapshot()
        state = {
            'order': order,
            'options': {str(k): str(v) for k, v in job.options.items()},
            'job_id': job.id,
            'dry_run': self.d.dry_run,
            'dry_run_digits': self.d.dry_run_digits,
        }
        return self._cleanup_tabs(self._invoke(job, state))

    def _run_phone_order(
        self,
        job: Job,
        order: OrderRef,
        handler: Callable[[Job, OrderRef], tuple[str, str | None, str]],
    ) -> Job | None:
        """폰으로 사는 소싱처 — 그래프 없이 처리기 하나로 끝낸다. dry-run 이면 사지 않고 사람에게 넘긴다."""
        if self.d.dry_run:
            self.d.queue.finish(job.id, 'needs_ai', error='dry_run')
            self.d.report(
                job, f'{job.order_no} 폰 구매 소싱처({order.source}) — dry-run 이라 사지 않음'
            )
            return self.d.queue.get_by_id(job.id)
        self.d.queue.progress(job.id, agent=f'phone.{order.source.lower()}', step='폰 구매')
        try:
            outcome, fail, line = handler(job, order)
        except Exception as exc:  # noqa: BLE001 — 처리기 예외는 사람에게 넘긴다(결제 여부는 보고 줄로 확인)
            outcome, fail, line = (
                'needs_ai',
                'pay_interrupted',
                f'폰 구매 오류: {mask_text(str(exc))[:200]}',
            )
        self.d.queue.progress(job.id, agent=None, step=None)
        self.d.queue.finish(job.id, outcome, error=fail)
        if self.d.events is not None:
            self.d.events.write(
                job_id=job.id,
                version=self.d.version(),
                env=self.d.env,
                agent=f'phone.{order.source.lower()}',
                kind='agent',
                payload={
                    'step': '폰 구매',
                    'ok': outcome == 'done',
                    'status': outcome,
                    'fail_reason': fail,
                    'order_no': job.order_no,
                    'reason': mask_text(line)[:600],
                },
            )
        # 슬랙 보고와 별개로 로그에도 남긴다 — 폰 구매는 그래프 이벤트가 없어 실패 사유를 로그에서 못 찾았다(실기 10/3)
        _log.info('[폰 구매] %s', mask_text(f'{job.order_no} {outcome} — {line}')[:300])
        self.d.report(job, mask_text(f'{job.order_no} {outcome} — {line}')[:300])
        if outcome == 'needs_ai' and str(fail or 'unknown') == 'unknown':
            retried = self._retry_transient(job, line)
            if retried is not None:
                return retried
            if self.d.operator is not None:
                self.d.operator(job, fail, line)
        return self.d.queue.get_by_id(job.id)

    def _retry_transient(self, job: Job, reason: str) -> Job | None:
        """결제 전 일시 오류로 멈춘 작업을 스스로 다시 넣는다(최대 TRANSIENT_RETRY_MAX 번). 다시 넣었으면 그 작업, 아니면 None."""
        tries = int(job.options.get(TRANSIENT_RETRY_KEY) or 0)
        if tries >= TRANSIENT_RETRY_MAX or not is_transient_prepay(reason):
            return None
        self.d.queue.finish(job.id, 'failed', error='unknown')
        extra: dict[str, object] = {}
        if RADIO_MISMATCH_MARK in (reason or ''):
            # 29CM 주문서의 수단 라디오 대응 실패는 다시 해도 같은 화면이라 또 실패한다 — 다시 넣을 때는 29CM 비교를 끄고
            # 원래 소싱처로 산다(실기 2026-10-15 무신사 모자 2306: 29CM 가 더 싸 3번 10분씩 같은 곳에서 멈췄다)
            extra['no_cross'] = True
        self.d.queue.enqueue(
            job.order_no,
            job.requester,
            {**job.options, **extra, TRANSIENT_RETRY_KEY: tries + 1},
            job.thread_ts,
            wave_id=job.wave_id,
        )
        self.d.report(
            job,
            f'{job.order_no} 결제 전 일시 오류 — 하네스가 다시 한다({tries + 1}/{TRANSIENT_RETRY_MAX}): '
            f'{mask_text(reason)[:120]}',
        )
        return self.d.queue.get_by_id(job.id)

    def _retry_designated_source(self, job: Job, out: dict) -> Job | None:
        """29CM 결제창 진입 전 실패만 원래 무신사로 한 번 복구한다."""
        buy = _buy_payload(out) or {}
        results = out.get('results') or {}
        payer = results.get('payer')
        payload = (
            payer.get('payload', {}) if isinstance(payer, dict) else getattr(payer, 'payload', {})
        )
        original = str(getattr(out.get('order'), 'source', '')).upper()
        if (
            out.get('outcome') != 'needs_ai'
            or str(out.get('fail_reason')) != 'unknown'
            or _failed_reason(out) != '결제창을 열지 못했다: 수단 라디오 대응 실패'
            or original not in ('MUSINSA', '무신사')
            or str(buy.get('buy_source', '')).upper() != '29CM'
            or job.options.get('no_cross')
            or buy.get('already_ordered')
            or buy.get('existing_order_no')
            or payload.get('paid')
            or payload.get('source_order_no')
            or self.d.dry_run
        ):
            return None
        self.d.queue.finish(job.id, 'failed', error='unknown')
        self.d.queue.enqueue(
            job.order_no,
            job.requester,
            {**job.options, 'no_cross': True},
            job.thread_ts,
            wave_id=job.wave_id,
        )
        self._pay_started.discard(job.id)
        self._pay_cards.pop(job.id, None)
        self.d.report(job, f'{job.order_no} 29CM 결제창 진입 전 실패 — 지정 무신사 경로로 복구')
        return self.d.queue.get_by_id(job.id)

    def _close_leftovers(self, label: str) -> None:
        """작업 시작 직전 — 지난 작업(죽은 하네스·시간 초과)이 남긴 탭을 닫는다. 화면을 남기는 설정이면 건너뛴다."""
        if self.d.tabs is None or self.d.keep_tabs:
            return
        if self._tab_marks:
            return  # 승인 대기로 멈춘 작업의 주문서가 살아 있어야 한다
        try:
            closed = self.d.tabs.close_leftovers()
        except Exception:  # noqa: BLE001 — 정리 실패가 새 작업을 막으면 안 된다
            _log.exception('남은 탭 정리 실패 — 그대로 둔다: %s', label)
            return
        if closed:
            _log.info('%s 시작 전 남은 탭 %d개 닫음', label, closed)

    def _close_deferred(self, job: Job) -> None:
        """keep_tabs 로 남겨 둔 지난 작업의 탭을 새 작업 시작 직전에 닫는다(옛 주문서 오독 방지)."""
        if self._deferred_mark is None or self.d.tabs is None:
            return
        mark, self._deferred_mark = self._deferred_mark, None
        try:
            closed = self.d.tabs.close_new(mark)
        except Exception:  # noqa: BLE001 — 정리 실패가 새 작업을 막으면 안 된다
            _log.exception('지난 작업 탭 정리 실패 — 그대로 둔다: %s', job.order_no)
            return
        if closed:
            _log.info('%s 시작 전 지난 작업 탭 %d개 닫음', job.order_no, closed)

    def _cleanup_tabs(self, job: Job | None) -> Job | None:
        """작업이 끝났으면(승인 대기가 아니면) 그 작업이 연 탭을 닫는다."""
        if job is None or self.d.tabs is None:
            return job
        if (job.step or '').startswith('승인 대기'):
            return job  # 결제 직전 주문서가 살아 있어야 한다
        before = self._tab_marks.pop(job.id, None)
        paid = job.id in self._pay_started
        self._pay_started.discard(job.id)
        self._pay_cards.pop(job.id, None)
        if before is None:
            return job
        if paid and job.state in ('running', 'queued'):
            # 결제가 시작된 뒤 끝내지 못했다(폰 승인 대기 중 끊김·검증 실패 등) — PC 결제창이 폰 승인 결과를 받아
            # 주문을 마무리해야 하므로 절대 닫지 않는다(실기 2026-10-06 토스: 90초 만에 접고 결제창을 닫아
            # 폰에서는 승인됐는데 무신사 주문이 생기지 않았다). 다음 작업 시작 때 정리된다
            if self._deferred_mark is None:
                self._deferred_mark = before
            _log.info('%s 결제 시작 뒤 끝나지 못함 — 결제창 탭을 남겨 둔다', job.order_no)
            return job
        if self.d.keep_tabs:
            # 화면을 남긴다 — 다음 작업 시작 때 닫는다(가장 오래된 표식을 유지해야 그 뒤 탭이 전부 닫힌다)
            if self._deferred_mark is None:
                self._deferred_mark = before
            _log.info('%s 작업이 연 탭을 남겨 둔다(다음 작업 시작 때 정리)', job.order_no)
            return job
        try:
            closed = self.d.tabs.close_new(before)
        except Exception:  # noqa: BLE001 — 정리 실패가 결과를 바꾸면 안 된다
            _log.exception('탭 정리 실패 — 그대로 둔다: %s', job.order_no)
            return job
        if closed:
            _log.info('%s 작업이 연 탭 %d개 닫음', job.order_no, closed)
        return job

    def resume(self, key: str, approved: bool, by: str, stage: str | None = None) -> Job | None:
        """슬랙 승인 버튼 → 멈춘 그래프를 깨운다.

        ``key`` 는 작업 키(삼바웨이브 행 id 또는 상품주문번호 — Job.key). 승인 버튼 value 에 실려 돌아온다.
        끝난 주문이거나(중복 클릭 등) 이미 다른 단계로 넘어갔으면 None.
        ``stage`` 를 주면 지금 큐가 그 단계(``승인 대기: {stage}``)에 멈춰 있을 때만 재개한다 —
        같은 버튼을 두 번 눌러도 두 번째는 여기서 걸린다(스펙 리뷰 지적 — Critical 2).
        읽기→running 전환은 JobQueue 트랜잭션으로 원자화돼 있어 동시 호출도 하나만 통과한다.
        """
        job = self.d.queue.try_start_resume(key, stage=stage)
        if job is None:
            return None
        return self._cleanup_tabs(self._invoke(job, resume_command(approved, by)))

    def run_forever(self, stop: Callable[[], bool], interval_s: float = 2.0) -> None:
        """봇과 함께 도는 고리. stop() 이 참이 될 때까지 큐를 본다."""
        self._maybe_prune()  # 기동 시 1회
        while not stop():
            self._maybe_prune()
            try:
                caught_none = self.tick() is None
            except Exception:  # noqa: BLE001 — 고리는 개별 tick 예외로 멈추지 않는다
                _log.exception('tick 처리 중 예외 — 다음 주기로 계속한다')
                caught_none = True
            if caught_none:
                time.sleep(interval_s)

    def _maybe_prune(self) -> None:
        """보관 기간이 지난 이벤트를 치운다. 정리 실패가 실행 고리를 멈추지는 않는다."""
        if self.d.prune is None:
            return
        now = time.monotonic()
        if self._last_prune is not None and now - self._last_prune < self.d.prune_interval_s:
            return
        self._last_prune = now
        try:
            removed = self.d.prune()
        except Exception:  # noqa: BLE001 — 정리 실패는 로그만 남기고 계속 돈다
            _log.exception('이벤트 정리 실패 — 계속 돈다')
            return
        if removed:
            _log.info('오래된 이벤트 %d줄 정리', removed)

    def mark_stage(self, state: object, stage: str) -> None:
        """감독자가 단계에 들어갈 때 부른다 — 결제 진입만 큐에 적는다.

        이 표시가 남은 채로 프로세스가 죽으면 큐가 그 행을 다시 집지 않고 사람에게 넘긴다
        (리뷰 지적 — Critical 2 ①②). 결제 이외 단계는 부수효과가 없어 적지 않는다.
        """
        if stage != 'pay' or not isinstance(state, dict):
            return
        job_id = state.get('job_id')
        if job_id is None:
            return
        self._pay_started.add(int(job_id))
        buy = _buy_payload(state) or {}
        self._pay_cards[int(job_id)] = str(buy.get('card') or buy.get('provider') or '')
        self.d.queue.progress(int(job_id), agent='payer', step=PAY_STARTED_STEP)

    def _reset_finished_thread(self, job_id: int) -> None:
        """이 job 의 스레드에 끝난(다음 노드가 없는) 체크포인트만 남아 있으면 지운다.

        중단(승인 대기·비정상 종료)으로 다음 노드가 남아 있으면 건드리지 않는다 — 그 경우는
        _ResumeSafeGraph 가 입력을 무시하고 이어서 돌린다.
        """
        if self.d.reset_thread is None:
            return
        thread_id = f'{THREAD_PREFIX}{job_id}'
        get_state = getattr(self.d.graph, 'get_state', None)
        if callable(get_state):
            try:
                if get_state(self._config(job_id)).next:
                    return
            except Exception:  # noqa: BLE001 — 상태를 못 읽으면 지우지 않는 쪽이 안전하다
                _log.debug('체크포인트 상태를 읽지 못해 스레드를 지우지 않는다: %s', thread_id)
                return
        try:
            self.d.reset_thread(thread_id)
        except Exception:  # noqa: BLE001 — 정리 실패가 실행을 막지는 않는다
            _log.exception('끝난 스레드 정리 실패 — 그대로 진행한다: %s', thread_id)

    def _config(self, job_id: int) -> dict[str, object]:
        return {'configurable': {'thread_id': f'{THREAD_PREFIX}{job_id}'}}

    def _source_of(self, job: Job, arg: object) -> str:
        """추적 메타데이터용 소싱처. 새 실행은 입력 state 에, 재개는 체크포인트에 있다."""
        if isinstance(arg, dict):
            order = arg.get('order')
            if order is not None:
                return str(getattr(order, 'source', '-'))
        get_state = getattr(self.d.graph, 'get_state', None)
        if callable(get_state):
            try:
                values = get_state(self._config(job.id)).values
                return str(getattr(values.get('order'), 'source', '-'))
            except Exception:  # noqa: BLE001 — 추적 메타데이터 때문에 실행을 막지 않는다
                _log.debug('체크포인트에서 소싱처를 읽지 못했다', exc_info=True)
        return '-'

    def _runner(self, job: Job, arg: object) -> Callable[..., object]:
        """그래프 호출을 추적으로 감싼다(리뷰 지적 — I3). events 가 없으면 그대로 부른다."""
        if self.d.events is None:
            return self.d.graph.invoke
        metadata = run_metadata(
            job_id=job.id,
            order_no=job.order_no,
            source=self._source_of(job, arg),
            requester=job.requester,
            agent='supervisor',
            version=self.d.version(),
            env=self.d.env,
            prompt_commit=self.d.prompt_commit,
        )
        return traced('supervisor.run', metadata=metadata, events=self.d.events)(
            self.d.graph.invoke
        )

    def _invoke(self, job: Job, arg: object) -> Job:
        """그래프를 부르고, 예외가 나면 사람에게 넘긴다(스펙 리뷰 지적 — Important 1)."""
        token = JOB_DEADLINE.set(
            time.monotonic() + self.d.job_max_s if self.d.job_max_s > 0 else None
        )
        try:
            out = self._runner(job, arg)(arg, self._config(job.id))
        except Exception as exc:  # noqa: BLE001 — 그래프 내부 예외는 감독자가 아니라 여기서 받는다
            return self._on_exception(job, exc)
        finally:
            JOB_DEADLINE.reset(token)
        return self._apply(job, out)

    def _on_exception(self, job: Job, exc: Exception) -> Job:
        """그래프가 예외를 던지면 큐를 needs_ai 으로 마감하고 사유를 남긴다."""
        masked = mask_text(str(exc))
        _log.exception('그래프 실행 중 예외 — %s', job.order_no)
        pay_started = job.id in self._pay_started and not self.d.dry_run
        error = FailReason.PAY_INTERRUPTED if pay_started else FailReason.UNKNOWN
        self.d.queue.progress(job.id, agent=None, step=None)
        self.d.queue.finish(job.id, 'needs_ai', error=str(error))
        card = self._pay_cards.get(job.id, '')
        if pay_started and ('카카오' in card or 'kakao' in card.lower()) and self.d.add_memo:
            try:
                self.d.add_memo(
                    job.key,
                    f'카카오페이 결제 중 오류 — {masked[:200]}. '
                    '결제 완료 여부 미확인. 소싱처 주문내역 확인 전 재결제 금지',
                )
            except Exception:
                _log.exception('카카오페이 결제 오류 메모 추가 실패 — %s', job.order_no)
        self.d.report(job, f'{job.order_no} 처리 중 오류로 사람에게 넘긴다 — {masked}')
        return self.d.queue.get_by_id(job.id)  # type: ignore[return-value]

    def _apply(self, job: Job, out: dict) -> Job:
        """그래프 결과를 큐와 슬랙에 옮긴다."""
        interrupts = out.get('__interrupt__') or []
        if interrupts:
            req = interrupts[0].value
            stage = str(req['stage'])
            summary = str(req['summary'])
            order_no = str(req.get('order_no') or job.order_no)
            self.d.queue.progress(job.id, agent=f'approval.{stage}', step=f'승인 대기: {stage}')
            self.d.queue.finish(job.id, 'needs_ai')
            if self.d.approval_report is not None:
                # 버튼 value 에는 작업 키(행 id)를 싣는다 — 같은 상품주문번호의 다른 행 승인과 섞이지 않게
                self.d.approval_report(job, job.key, stage, summary)
            else:
                # 버튼을 달 통로가 없을 때의 폴백 — 사람이 `@삼바` 명령으로 이어가야 한다
                self.d.report(job, f'승인 요청\n{summary}')
            manual = next(
                (m for m in self.d.manual_approve_methods if m and m.lower() in summary.lower()),
                None,
            )
            if manual and stage == 'pay':
                self.d.report(job, f'수동 승인 필요: {order_no} — 검증 전 결제수단({manual})')
            if self.d.auto_approve and not (manual and stage == 'pay'):
                # 사용자가 자동 이행을 켰다 — 요약을 남긴 채 곧바로 승인해 이어 간다
                self.d.report(job, f'자동 승인: {order_no} {stage}')
                resumed = self.resume(job.key, True, 'auto-approve', stage)
                return resumed if resumed is not None else self.d.queue.get_by_id(job.id)  # type: ignore[return-value]
            return self.d.queue.get_by_id(job.id)  # type: ignore[return-value]
        outcome = out['outcome']
        fail = out.get('fail_reason')
        prepare = getattr(self.d.after_done, 'prepare', None)
        followup = prepare(job, out) if outcome in ('done', 'needs_ai') and not self.d.dry_run and callable(prepare) else None
        if followup is not None and outcome != 'done' and not followup.get('source_order_no'):
            # 결제했다는 SSG 주문번호가 없으면(결제 여부 불명) 선물을 받지 않는다
            followup = None
        # 결제 뒤 검증 등에서 멈춰도 SSG 선물은 이미 결제됐다 — 선물확인은 따로 계속 돈다
        # (실기 2026-11-05 2026110556DC7E: 검증 미확인으로 needs_ai 가 되자 선물확인이 아예 안 잡혔다)
        if followup is not None:
            self.d.queue.finish(job.id, outcome, error=str(fail) if fail else None, gift_followup=followup)
        else:
            self.d.queue.finish(job.id, outcome, error=str(fail) if fail else None)
        self.d.queue.progress(job.id, agent=None, step=None)
        self.d.report(
            job,
            f'{job.order_no} {outcome}' + (f' — 사유 {fail}' if fail else ' — 완료'),
        )
        if outcome == 'done' and not self.d.dry_run and self.d.after_done is not None:
            try:
                line = self.d.after_done(job, out)
            except Exception as exc:  # noqa: BLE001 — 뒤처리 실패가 끝난 주문을 되돌리지 않는다
                line = f'뒤처리 실패: {mask_text(str(exc))[:120]}'
            if line:
                self.d.report(job, f'{job.order_no} {line}')
                if 'SSG' in line and ('실패' in line or '못 함' in line) and self.d.add_memo:
                    try:
                        self.d.add_memo(
                            job.wave_id or job.order_no,
                            f'[선물 수락 보류] {mask_text(line)[:200]} · 결제 완료 주문이므로 재결제 금지',
                        )
                    except Exception as exc:
                        self.d.report(
                            job,
                            f'{job.order_no} 선물 수락 보류 메모 실패: {mask_text(str(exc))[:100]}',
                        )
                elif 'SSG' in line and '완료' in line and self.d.add_memo:
                    # 수락에 성공해도 로그 한 줄뿐이라 주문 기록에서 수락했는지 알 수 없었다(사용자 2026-10-16 지적)
                    try:
                        self.d.add_memo(
                            job.wave_id or job.order_no,
                            f'[선물 수락 완료] {mask_text(line)[:200]}',
                        )
                    except Exception as exc:
                        self.d.report(
                            job,
                            f'{job.order_no} 선물 수락 완료 메모 실패: {mask_text(str(exc))[:100]}',
                        )
        # 새 배송지 저장이 목록에 안 보여 멈춘 건('저장 뒤 목록에 없음')은 자동으로 다시 사지 않고 사람에게 넘긴다.
        # 예전엔 한 번 다시 돌려 기존 항목 선택으로 통과시켰는데, 그 재시도가 엉뚱한 배송지를 골라 5건이 오배송됐다(2026-10-08)
        if outcome == 'needs_ai' and not self.d.dry_run and str(fail or 'unknown') == 'unknown':
            recovered = self._retry_designated_source(job, out)
            if recovered is not None:
                return recovered
            retried = self._retry_transient(job, _failed_reason(out))
            if retried is not None:
                return retried
            if self.d.operator is not None:
                self.d.operator(job, fail and str(fail), _failed_reason(out))
        tries = int(job.options.get(ACCOUNT_RETRY_KEY) or 0)
        if outcome == 'needs_ai' and not self.d.dry_run and tries < ACCOUNT_RETRY_MAX:
            reason = _failed_reason(out)
            skipped = _mismatch_profile(reason)
            already = {x for x in str(job.options.get('skip_accounts') or '').split(',') if x}
            if skipped and skipped not in already:
                # 그 계정 프로필의 결제 앱(네이버·페이코)이 로그아웃이거나 다른 계정이라 결제 비밀번호를 넣지 않았다
                # (결제 안 됨). 그 계정을 빼고 다시 산다 — 뺀 계정은 쌓고, 남은 계정이 있는 한 몇 번 더 돈다
                # (실기 2026-10-03: 29CM 계정 3개 중 2개의 페이코가 로그아웃 — 한 번만 재시도하니 셋째 계정까지 못 갔다)
                skip_all = ','.join(sorted(already | {skipped}))
                self.d.queue.finish(job.id, 'failed', error=str(fail) if fail else None)
                self.d.queue.enqueue(
                    job.order_no,
                    job.requester,
                    {**job.options, 'skip_accounts': skip_all, ACCOUNT_RETRY_KEY: tries + 1},
                    job.thread_ts,
                    wave_id=job.wave_id,
                )
                self.d.report(
                    job,
                    mask_text(f'{job.order_no} {reason}')[:200]
                    + f' — {skipped} 계정을 빼고 다시 산다',
                )
                return self.d.queue.get_by_id(job.id)  # type: ignore[return-value]
        if outcome in ('needs_ai', 'failed') and not self.d.dry_run:
            reason = _failed_reason(out)
            buy = _buy_payload(out) or {}
            payer = (out.get('results') or {}).get('payer')
            payer_status = (
                payer.get('status') if isinstance(payer, dict) else getattr(payer, 'status', None)
            )
            kakao = (
                '카카오페이' in str(buy.get('card') or '')
                or 'kakao' in str(buy.get('provider') or '').lower()
            )
            if KAKAO_FALLBACK_MARK in reason or (kakao and payer_status in ('fail', 'needs_ai')):
                # 카카오페이가 최저가라 결제를 시도하고 PC 알림을 줬지만 폰 비밀번호를 끝내 못 받았다 — 다른 수단으로
                # 사지 않고 삼바 메모만 남긴다. 사람이 카카오페이로 산다(사용자 2026-10-01 "네이버페이 사지 말고 메모만")
                paid = re.search(r'\[카카오페이 ([^\]]+)\]', reason)
                memo = (
                    f'카카오페이 결제 미완료 — {mask_text(reason)[:200]}. '
                    '결제 완료 여부 미확인. 소싱처 주문내역 확인 전 재결제 금지'
                )
                if paid:
                    memo += f' · 결제예정 {paid.group(1)}'
                note = '메모 도구 없음'
                if self.d.add_memo is not None:
                    try:
                        changed = self.d.add_memo(job.key, memo)
                        note = '메모 남김' if changed else '메모 추가 없음(기존 메모 확인 필요)'
                    except Exception as exc:  # noqa: BLE001 — 메모 실패가 작업 결과를 바꾸지 않는다
                        note = f'메모 실패: {mask_text(str(exc))[:80]}'
                self.d.report(job, f'{job.order_no} 카카오페이 결제 미완료 — {note}')
                return self.d.queue.get_by_id(job.id)  # type: ignore[return-value]
        export_alert = _export_alert(out)
        if export_alert is not None:
            self.d.report(job, mask_text(f'{job.order_no} 외부 기입 {export_alert}')[:200])
        if fail and outcome != 'done' and self.d.flag_order is not None and not self.d.dry_run:
            reason = _failed_reason(out)
            if str(fail) in (str(FailReason.OUT_OF_STOCK), str(FailReason.MARGIN)):
                # 품절·마진 미달: 페이지에서 확인한 근거(확정 품절 문구, 주문서 원가·마진)가 있으면 그 근거를 메모에 적고
                # 바로 취소중으로 돌린다(사용자 2026-09-29 "멈춘 주문 자동 처리"). 근거가 없거나 포이즌이면 예전처럼
                # 사람이 본다(사용자 2026-09-28: 근거 없는 취소 금지)
                kind = '재고X' if str(fail) == str(FailReason.OUT_OF_STOCK) else '가격X'
                evidence = auto_cancel_evidence(
                    out.get('order'),
                    str(fail),
                    reason,
                    _buy_payload(out),
                    time.strftime('%m/%d %H:%M'),
                )
                if evidence:
                    # 표시·취소는 그 행(사이즈)만 — 키는 행 id
                    flagged = self.d.flag_order(job.key, str(fail), evidence)
                    if flagged and self.d.cancel_confirmed is not None:
                        try:
                            if self.d.cancel_confirmed(job.key, str(fail)):
                                self.d.queue.finish(job.id, 'cancelled')
                        except Exception:
                            _log.exception('취소중 DB 확인 실패 — 수리 상태 유지: %s', job.id)
                    self.d.report(
                        job, f'{job.order_no} {kind} 자동 취소중 — {flagged or "결과 없음"}'
                    )
                else:
                    self.d.report(
                        job, f'{job.order_no} {kind} 보류 — 검수 필요({mask_text(reason)[:80]})'
                    )
            else:
                flagged = self.d.flag_order(job.key, str(fail))
                if flagged:
                    self.d.report(job, f'{job.order_no} {flagged}')
        return self.d.queue.get_by_id(job.id)  # type: ignore[return-value]


def _export_alert(out: dict) -> str | None:
    """exporter 결과가 conflict·error 면 '{상태}: {사유}', 아니면 None.

    ``out['results']`` 는 ``AgentResult`` 객체지만 체크포인트를 거치면 dict 로 올 수도
    있다(``_failed_reason`` 과 같은 이유) — 둘 다 받는다.
    """
    result = (out.get('results') or {}).get('exporter')
    if result is None:
        return None
    if isinstance(result, dict):
        payload = result.get('payload') or {}
        reason = result.get('reason')
    else:
        payload = result.payload
        reason = result.reason
    status = payload.get('export')
    if status not in ('conflict', 'error'):
        return None
    return f'{status}: {reason or ""}'


def _buy_payload(out: dict) -> dict[str, object] | None:
    """구매 에이전트 결과의 payload(원가·마진·계정·수단). 없으면 None."""
    for name, r in (out.get('results') or {}).items():
        if not str(name).startswith('buyer'):
            continue
        payload = getattr(r, 'payload', None) if not isinstance(r, dict) else r.get('payload')
        if isinstance(payload, dict) and payload.get('cost') is not None:
            return payload
    return None


# 네이버페이 창 계정 불일치(payer.NAVERPAY_MISMATCH_MARK) 사유에서 문제 계정(프로필) 이름을 뽑는다
# 결제 전 일시 오류(화면이 늦게 뜸·창이 안 뜸·폰 화면 가림)로 멈춘 건 — 돈이 안 나갔으니 사람이 이어서 하라고 하기 전에
# 하네스가 두 번까지 스스로 다시 한다(2026-10-08 사용자: "매번 내가 지시해야지만 하냐")
TRANSIENT_RETRY_KEY = '_transient_retry'
RADIO_MISMATCH_MARK = '수단 라디오 대응 실패'
TRANSIENT_RETRY_MAX = 2
TRANSIENT_MARKS = (
    '검색 버튼',
    '검색창을 못 찾',
    '결제창이 안 떴다(결제 전)',
    '결제창을 열지 못했다: 수단 라디오',
    '선물 정보 화면이 안 뜸',
    'timed out',
    '폰 명령 오류',
    '폰 구매 오류',
    '연결돼 있지 않다',
    '구매창 가격을 못 읽었다',
    '立即购买 를 못 찾',
    '브릿지가 계속 busy',
    'not-on-order-form',
    '배송지 입력 검증에 실패했다: 주문서 없음',
)
# 결제가 됐을 수 있는 사유 — 절대 자동으로 다시 사지 않는다(중복 결제)
PAID_RISK_MARKS = (
    '결제 비밀번호',
    'verify-failed',
    '결제됐는지',
    '승인 실패',
    '결제는 됐는데',
    '결제 완료',
)


def is_transient_prepay(reason: str) -> bool:
    """결제 전 일시 오류로 멈춘 사유인가 — 결제가 됐을 수 있는 말이 하나라도 있으면 아니다."""
    text = reason or ''
    if any(m in text for m in PAID_RISK_MARKS):
        return False
    return any(m in text for m in TRANSIENT_MARKS)


ACCOUNT_RETRY_KEY = '_account_retry'
# 결제 앱 계정 문제로 계정을 빼고 다시 사는 횟수 상한(계정 수보다 하나 적게)
ACCOUNT_RETRY_MAX = 3
_MISMATCH_PROFILE_RE = re.compile(r'네이버페이 창 계정 불일치: 프로필 (\S+) 의')
# 결제창이 결제 앱(페이코·네이버·카카오) 로그인 화면이고 앱 로그인으로도 못 넘어갔다 — 그 프로필은 결제 앱에 로그인돼
# 있지 않다. 결제는 안 됐으니 그 계정만 빼고 다시 산다(실기 2026-10-03: 29CM 최저 계정의 페이코가 로그아웃이라 주문이
# 하루 가까이 멈췄다 — 다른 세 계정은 페이코 로그인 상태였다)
_LOGIN_POPUP_PROFILE_RE = re.compile(r'결제창이 로그인 화면이다\([^)]*\) — 프로필 (\S+) 에서')


def _mismatch_profile(reason: str) -> str:
    """결제 앱 계정 문제(네이버페이 창 계정 불일치·결제창 로그인 화면)로 멈춘 사유면 그 계정 이름, 아니면 빈 문자열."""
    m = _MISMATCH_PROFILE_RE.search(reason) or _LOGIN_POPUP_PROFILE_RE.search(reason)
    name = m.group(1) if m else ''
    return '' if name == '-' else name


def _failed_reason(out: dict) -> str:
    """그래프 결과에서 실패한 에이전트의 사유 글자(없으면 빈 문자열)."""
    for r in (out.get('results') or {}).values():
        status = getattr(r, 'status', None) if not isinstance(r, dict) else r.get('status')
        if status and status != 'ok':
            reason = getattr(r, 'reason', None) if not isinstance(r, dict) else r.get('reason')
            return str(reason or '')
    return ''
