"""`python -m samba_agent` — 실행 진입점. 배선만 한다(새 로직 없음, 스펙 §10-2).

순서: 설정 로딩 → 추적 설정 → 큐·등록부·브릿지·에이전트·그래프(gate=True) → 봇 → API.
`Worker.run_forever` 와 API 서버는 데몬 스레드로, `SambaBot.start()` 는 주 스레드에서 돈다.
"""

import functools
import json
import logging
import os
import signal
import sqlite3
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from langgraph.checkpoint.sqlite import SqliteSaver
from slack_bolt import App

from samba_agent.agents.buyer import _CLOSE_LANE_TABS_JS, OFFICE_ADDRESS_HINT, BuyerAgent
from samba_agent.agents.factory import build_agents
from samba_agent.agents.payer import PayerAgent
from samba_agent.agents.recorder import RecorderAgent
from samba_agent.agents.registry import Registry
from samba_agent.agents.verifier import VerifierAgent
from samba_agent.api.server import build_app, serve
from samba_agent.bridge.client import BridgeClient, BridgeError
from samba_agent.export.notify import ExportNotifier
from samba_agent.export.routing import ExportRouting
from samba_agent.export.stage import (
    ExportFn,
    make_cancel_exporter,
    make_exporter,
    make_lookup_requester,
)
from samba_agent.export.store import ExportQueue
from samba_agent.gateway.slack_bot import SambaBot
from samba_agent.llm.decide import make_decide
from samba_agent.ops.crosscheck import CrossChecker, LedgerRow
from samba_agent.ops.crosscheck import configure as configure_crosscheck
from samba_agent.ops.diagnose import diagnose
from samba_agent.ops.events import EventLog
from samba_agent.ops.lotteon_gift_tracking import start_lotteon_gift_tracking_loop
from samba_agent.ops.masking import mask_text
from samba_agent.ops.money_alerts import MoneyBalanceAlerts
from samba_agent.ops.releases import ReleaseStore
from samba_agent.ops.site_scripts import install_missing
from samba_agent.ops.slack_post import SlackChannelPoster
from samba_agent.ops.source_audit import (
    DETAIL_JS,
    LIST_JS,
    SourceAudit,
    SourceDetail,
    parse_detail,
    personal_source_orders,
    run_js_json,
)
from samba_agent.ops.ssg_gift_accept import make_after_done
from samba_agent.ops.ssg_gift_followup import (
    GiftFollowup,
    detail_reader,
    make_phone_session,
    make_verify_only,
    source_of_followup,
)
from samba_agent.ops.ssg_gift_repair import GiftScreenRepairer
from samba_agent.ops.tracing import configure_tracing
from samba_agent.queue.db import Job, JobQueue
from samba_agent.queue.intake import Intake
from samba_agent.queue.kakao_unpaid import make_order_list_reader
from samba_agent.queue.orders import LOOKUP_TOOLS, parse_order_fn
from samba_agent.queue.tabs import TAB_TOOLS, TabJanitor
from samba_agent.queue.worker import Worker, WorkerDeps
from samba_agent.repair import (
    FileScriptSource,
    ScriptHistory,
    ScriptRepairer,
    app_supports_pay_guard,
)
from samba_agent.settings import Settings, load_settings
from samba_agent.supervisor.graph import build_supervisor
from samba_agent.version import harness_version
from samba_agent.wave.client import WaveClient, WaveError
from samba_agent.wave.flags import RETRY_WAITS_S, FlagMarker

log = logging.getLogger(__name__)

# 하네스가 결과를 기다리지 않는 외부 프로그램 — 사람이 PC 를 쓰지 않을 때만 만진다
EXPORT_DEFERRED = ('emp',)

ReportFn = Callable[[Job, str], None]
ApprovalReportFn = Callable[[Job, str, str, str], None]


def make_reporters(get_bot: 'Callable[[], SambaBot]') -> tuple[ReportFn, ApprovalReportFn]:
    """실행기가 쓸 보고 통로 두 개(진행 보고 · 승인 요청)를 만든다.

    승인 요청은 반드시 버튼이 달린 경로로 나가야 한다 — 버튼이 없으면 사람이 승인할 방법이
    없어 결제·기록 단계가 영구 정지한다(리뷰 지적 — Critical 1). 봇은 나중에 만들어지므로
    콜러블로 받아 호출 시점에 푼다.
    """

    # 슬랙 전송 오류(네트워크 끊김 등)가 작업을 죽이면 안 된다 — 2026-10-01 DNS 끊김 때
    # 작업을 running 으로 잡은 직후 보고가 터져 그 작업이 고아로 남고 큐가 멈췄다
    def report(job: Job, line: str) -> None:
        try:
            posted = get_bot().post(job.thread_ts, line)
        except Exception as e:  # noqa: BLE001 — 보고 실패는 기록만 하고 넘긴다
            log.warning('슬랙 보고 실패(%s) — 로그로만 남긴다', type(e).__name__)
            posted = False
        if not posted:
            log.info('%s', mask_text(line))

    def approval_report(job: Job, order_no: str, stage: str, summary: str) -> None:
        try:
            posted = get_bot().post_approval(job.thread_ts, order_no, stage, summary)
        except Exception as e:  # noqa: BLE001
            log.warning('슬랙 승인 요청 실패(%s) — 로그로만 남긴다', type(e).__name__)
            posted = False
        if not posted:
            log.info('승인 요청(슬랙 없음) %s %s\n%s', order_no, stage, mask_text(summary))

    return report, approval_report


def make_wave(settings: 'Settings') -> WaveClient | None:
    """삼바웨이브 내부 API 클라이언트. 토큰·테넌트가 둘 다 있어야 만든다(값은 로그에 남기지 않는다)."""
    if not (settings.wave_internal_token and settings.wave_tenant_id):
        return None
    return WaveClient(
        settings.wave_url,
        settings.wave_internal_token.get_secret_value(),
        settings.wave_tenant_id,
    )


def make_export(settings: 'Settings') -> tuple[ExportQueue, ExportFn] | None:
    """외부 기입 큐와 export 단계 함수. 꺼져 있으면 None — 그래프에 export 노드가 붙지 않는다."""
    if not settings.export_enabled:
        return None
    queue = ExportQueue(settings.export_db_path)
    routing = ExportRouting.load(settings.export_routing_file)
    return queue, make_exporter(
        queue, routing, wait_s=settings.export_wait_s, deferred=EXPORT_DEFERRED
    )


def make_cancel_export(
    settings: 'Settings', wave: WaveClient
) -> Callable[[str], str | None] | None:
    """취소중으로 바꾼 주문을 샵마인·EMP 에도 알리는 함수. 외부 기입이 꺼져 있으면 None."""
    if not settings.export_enabled:
        return None
    queue = ExportQueue(settings.export_db_path)
    routing = ExportRouting.load(settings.export_routing_file)
    return make_cancel_exporter(
        queue,
        routing,
        lambda order_no: wave.get_order(order_no).seller,
        wait_s=0.0,
        deferred=EXPORT_DEFERRED,
    )


def make_lookup(settings: 'Settings') -> Callable[[str, str | None], str | None] | None:
    """소싱처 미등록 주문의 판매자상품코드 읽기를 큐에 넣는 함수. 꺼져 있으면 None."""
    if not (settings.export_enabled and settings.link_by_seller_code):
        return None
    queue = ExportQueue(settings.export_db_path)
    return make_lookup_requester(queue, ExportRouting.load(settings.export_routing_file))


def make_linker(wave: WaveClient) -> Callable[[str, str], str]:
    """읽어 온 수집상품 번호로 주문을 잇고 결과 한 줄을 돌려준다. 이어지면 다음 수집 때 주문이 들어온다."""

    def link(order_no: str, collected_product_id: str) -> str:
        out = wave.link_collected(order_no, collected_product_id)
        return (
            f'{order_no} 소싱처 미등록 → 수집상품 {collected_product_id} 에 연결'
            f'({out.get("source_url") or "주소 없음"}) — 다음 수집 때 처리한다'
        )

    return link


def _bridge_ready(bridge: BridgeClient) -> bool:
    """브릿지 /health 가 200 이면 참. busy(409)·연결 실패는 거짓 — 작업을 실패시키지 말고 기다린다."""
    try:
        bridge.health()
    except BridgeError as e:
        log.info('브릿지 대기: %s', e)
        return False
    return True


def main() -> None:
    settings = load_settings()
    from samba_agent.queue.singleton import acquire_harness_lock

    _process_lock = acquire_harness_lock(settings.root)
    if _process_lock is None:
        log.warning('같은 주문 큐의 하네스가 이미 실행 중 — 중복 실행하지 않는다')
        return
    # 시각을 붙인다 — 도구 호출 사이 간격으로 어느 단계가 느린지 잰다(2026-09-26 주문 1건 수 분 문제)
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s.%(msecs)03d %(levelname)s:%(name)s:%(message)s',
        datefmt='%H:%M:%S',
    )
    configure_tracing(settings)

    reg = Registry.load(settings.root)
    queue = JobQueue(settings.db_path)
    from samba_agent.queue.office_scope import load_office_scope

    queue.allowed_job_ids = load_office_scope(
        settings.db_path, settings.root / 'office-safe-scope.json'
    )
    office_scoped = queue.allowed_job_ids is not None
    # 한 작업만 처리하는 시험 실행(2026-12-22 Skydive 실기) — 다른 queued 작업은 건드리지 않고 그대로 둔다
    _target_job = os.environ.get('SAMBA_TARGET_JOB_ID', '')
    if _target_job:
        if not _target_job.isdecimal():
            raise RuntimeError('SAMBA_TARGET_JOB_ID 는 작업 번호(숫자)만')
        queue.target_job_id = int(_target_job)
        log.warning('지정 작업만 처리: %s', _target_job)
    if office_scoped:
        os.environ['SAMBA_NO_AUTO_CANCEL'] = '1'
        log.warning(
            '사무실 안전 범위: 신규 선물 %s건만 허용, 사무실 배송·기존 보류 재실행 금지',
            len(queue.allowed_job_ids),
        )
    releases = ReleaseStore(settings.root / 'releases.sqlite')
    events = EventLog(settings.root / 'events.sqlite')
    crosscheck_ledger = configure_crosscheck(settings.root / 'ledger.sqlite')

    bridge = BridgeClient(
        settings.bridge_url,
        settings.bridge_token.get_secret_value(),
        allowed=(),  # 최상위 클라이언트는 도구를 직접 부르지 않는다 — 에이전트마다 scoped() 로 좁힌다
        # 앱 채팅이 도는 동안(409 busy) 작업 중간에 실패하지 않도록 최대 10분 기다린다(실기: 3초 만에 bridge_down)
        busy_retries=120,
        busy_wait_s=5.0,
    )
    # 주문 조회 = 삼바웨이브 탭 앞에 두기(list_tabs·switch_tab·new_tab·wait) + 저장 스크립트 1회
    lookup_bridge = bridge.scoped(list(LOOKUP_TOOLS))

    # 저장소의 스크립트 묶음 중 앱에 없는 것을 넣는다 — 앱이 아직 안 떴으면 건너뛰고 다음 시작 때 다시 본다
    def _install_scripts() -> None:
        try:
            added = install_missing(settings.bridge_token.get_secret_value(), settings.bridge_url)
        except Exception as e:  # noqa: BLE001 — 스크립트 설치 실패가 하네스 시작을 막으면 안 된다
            log.warning('사이트 스크립트 자동 설치를 건너뛴다: %s', e)
            return
        if added:
            log.info('사이트 스크립트 %d개를 앱에 넣었다(저장소 묶음)', added)

    threading.Thread(target=_install_scripts, name='site-scripts', daemon=True).start()

    # 삼바웨이브 내부 API — 토큰·테넌트가 둘 다 있을 때만 만든다. 없으면 앱 저장 스크립트로 돈다
    wave = make_wave(settings)
    if wave is None:
        log.warning('삼바웨이브 내부 API 설정이 없다 — 조회·기록·검증은 앱 저장 스크립트로 돈다')

    # 모델명은 settings 에 없다 — llm.decide 의 상수(claude-sonnet-5) 를 그대로 쓴다
    decide = make_decide()

    # 기존 실패 코드와 Skydive의 HOLD/NONE은 취소 확정 근거가 아니다.
    # 별도 확정 계약이 생기기 전에는 실행기·대행·접수에서 자동 취소 콜백을 등록하지 않는다.
    flagger: FlagMarker | None = None

    # 조회 통로: 삼바웨이브 API 우선, 실패하면 앱 저장 스크립트
    _parse_order = parse_order_fn(wave, lookup_bridge)
    # 작업을 시작할 때의 조회만 삼바웨이브 일시 장애(502·504·연결 실패)를 기다렸다 다시 본다(모두 110초).
    # 바로 넘어가면 장애 동안 대기 작업이 전부 '주문 조회 실패'로 멈춘다(실기 2026-11-30 09:46 9건)
    _parse_order_patient = parse_order_fn(wave, lookup_bridge, retry_waits_s=RETRY_WAITS_S)

    def _source_sku_of(job: Job) -> tuple[str, str]:
        order = _parse_order(job.order_no, job.options, job.wave_id)
        return order.source, order.sku

    has_lanes = bridge.supports_lanes()
    # 앱의 자식 탭 추적 수정 적용 전에는 기존 본 작업 통로를 유지한다.
    agent_bridge = bridge
    agents = build_agents(
        reg, agent_bridge, decide, wave, settings.compare_accounts_max, gift_only=office_scoped
    )
    # SKYDIVE_OFF 파일이 있으면 Skydive 없이 기존 방식(하네스가 직접 비교·주문서·결제)으로 산다.
    # GPT 한도를 다 써서 사장님이 전환 지시(2026-12-22). 파일을 지우고 다시 켜면 Skydive 방식으로 돌아간다
    skydive_off = (settings.root / 'SKYDIVE_OFF').exists()
    if skydive_off:
        log.warning('기존 주문 방식으로 돈다 — Skydive 꺼짐(SKYDIVE_OFF)')
    if not settings.dry_run and not skydive_off:
        agents['payer'].skydive_required = True
        agents['recorder'].skydive_required = True
        for agent in agents.values():
            if isinstance(agent, BuyerAgent):
                agent.skydive_required = True
                agent.skydive_retries = 2  # 화면이 삐끗하면 결제 전까지만 두 번 더
    if office_scoped:
        scoped_buyers = [a for a in agents.values() if isinstance(a, BuyerAgent)]
        scoped_buyers += [a.sibling for a in scoped_buyers if a.sibling is not None]
        if not agents['payer'].gift_only or not all(
            a.office_shipping_blocked for a in scoped_buyers
        ):
            raise RuntimeError('사무실 배송 보호 배선 미확인 — 작업 시작 중지')
        log.warning('선물 한정 결제·사무실 배송 보호 배선 확인: True')
    repair_on = settings.repair_enabled
    if repair_on and not app_supports_pay_guard(bridge.scoped(['run_js'])):
        # 앱이 run_js safety:no_pay(결제 버튼 클릭 차단)를 모르면 AI 수리를 켜지 않는다 — 예전 앱은 이 값을
        # 조용히 무시해 가드 없이 돈다(2026-09-24 실결제 사고). 앱을 재시작하면 켜진다
        log.warning(
            '앱이 결제 버튼 차단(safety no_pay)을 지원하지 않아 AI 스크립트 수리를 끈다 — 앱 재시작 필요'
        )
        repair_on = False
    if repair_on:
        # 스크립트 자가 수리 — 구매 에이전트가 저장 스크립트 실패를 AI 로 고쳐 이어 간다
        if settings.repair_api_tiers:
            from samba_agent.repair.tiers import TieredRepairer

            repairer = TieredRepairer(
                root=settings.root,
                claude_model=settings.repair_model,
                timeout_s=settings.repair_timeout_s,
            )
            repairer.record(
                0,
                'configuration',
                'active',
                'Claude Code(Sonnet 5.5) -> Codex(gpt-6.1-sol) -> chat monitor',
            )
            log.info(
                'AI 수리 연결: 1차 Claude Code Sonnet 5.5 → 2차 Codex gpt-6.1-sol → 3차 대화 감시'
            )
        else:
            repairer = ScriptRepairer(
                model=settings.repair_model, timeout_s=settings.repair_timeout_s
            )
        script_source = FileScriptSource(settings.site_scripts_file)
        script_history = ScriptHistory(settings.root / 'script-history')
        for agent in agents.values():
            if isinstance(agent, BuyerAgent | PayerAgent | RecorderAgent | VerifierAgent):
                agent.repairer = repairer
                agent.script_source = script_source
                agent.script_history = script_history
    if wave is not None:
        # 중복 구매 판정에 쓸 "이미 기입된 소싱 주문번호" — 다른 삼바 주문으로 산 기록은 중복이 아니다
        def _known_sourcing() -> set[str] | None:
            try:
                return wave.sourcing_numbers(14)
            except WaveError:
                return None

        for agent in agents.values():
            if isinstance(agent, BuyerAgent):
                agent.known_sourcing_numbers = _known_sourcing
    if has_lanes:
        # 앱이 레인을 알면 계정 비교를 동시에 돌린다(모르면 예전처럼 순서대로 — 한 탭을 서로 건드린다)
        for agent in agents.values():
            if isinstance(agent, BuyerAgent):
                agent.parallel_accounts = True
        log.info('앱이 레인을 지원한다 — 계정 비교를 동시에 돌린다')
    else:
        log.warning('앱이 레인을 모른다 — 계정 비교를 순서대로 돌린다(앱 재시작 필요)')
    allowed_pay = {x.strip() for x in settings.allowed_pay_providers.split(',') if x.strip()}
    if allowed_pay:
        # 결제에 쓸 수 있는 수단을 좁힌다(사용자 설정) — 구매 에이전트의 결제수단 견적이 이 안에서만 고른다
        for agent in agents.values():
            if hasattr(agent, 'allowed_pay_providers'):
                agent.allowed_pay_providers = allowed_pay

    version_fn = functools.partial(harness_version, settings.root, {})
    # from_conn_string 은 컨텍스트 매니저라 __enter__ 만 꺼내 쓰면 매니저가 버려지는 순간 연결이 닫힌다
    # (실기: "Cannot operate on a closed database"). 연결을 직접 열어 프로세스가 사는 동안 유지한다.
    # 워커 스레드와 봇 스레드가 같이 쓰므로 스레드 제약을 푼다(SqliteSaver 는 내부 잠금으로 직렬화)
    checkpointer = SqliteSaver(
        sqlite3.connect(str(settings.root / 'checkpoints.sqlite'), check_same_thread=False)
    )

    # 결제 진입 표시를 큐에 남기려면 실행기가 필요하다 — 아래에서 만들고 콜백으로 잇는다
    def _record_agent(
        state: dict, stage: str, agent: str, result: object, duration_ms: int, attempt: int
    ) -> None:
        """에이전트 1회 실행 → kind='agent' 이벤트. ops.diagnose 가 이 종류만 집계한다."""
        status = str(getattr(result, 'status', ''))
        fail_reason = getattr(result, 'fail_reason', None)
        # 교차 비교(SSG ↔ H몰 등) 결론 — 근거는 체크포인트에만 있어 이벤트로는 어느 쪽을 왜 골랐는지 못 봤다(job 258)
        cross = [
            mask_text(str(getattr(e, 'detail', '')))[:200]
            for e in getattr(result, 'evidence', ()) or ()
            if getattr(e, 'label', '') == '교차 비교'
        ][:4]
        events.write(
            job_id=int(state.get('job_id', 0)),
            version=version_fn(),
            env=settings.harness_env,
            agent=agent,
            kind='agent',
            payload={
                'step': stage,
                'ok': status == 'ok',
                'status': status,
                'fail_reason': str(fail_reason) if fail_reason else None,
                'duration_ms': duration_ms,
                'retries': attempt - 1,
                'order_no': str(getattr(state.get('order'), 'order_no', '')),
                'reason': mask_text(str(getattr(result, 'reason', '')))[:200],
                **({'cross': cross} if cross else {}),
            },
        )

    export = make_export(settings)
    if export is None:
        log.info('외부 기입(EMP·샵마인)은 꺼져 있다 — SAMBA_EXPORT_ENABLED')

    graph = build_supervisor(
        reg,
        agents,
        checkpointer=checkpointer,
        gate=True,
        on_stage_start=lambda state, stage: worker.mark_stage(state, stage),
        on_agent_result=_record_agent,
        exporter=export[1] if export is not None else None,
    )

    _report, _approval_report = make_reporters(lambda: bot)

    operator_service = None
    if settings.operator_enabled and app_supports_pay_guard(bridge.scoped(['run_js'])):
        # AI 대행 — 결제 전에 막힌 작업을 AI 가 읽기 전용으로 보고 retry·cancel·human 을 고른다(사용자 2026-10-08)
        from samba_agent.operator.agent import OperatorAgent
        from samba_agent.operator.service import OperatorService

        def _describe(job: Job) -> tuple[str, str]:
            order = _parse_order(job.order_no, job.options, job.wave_id)
            option = getattr(order, 'option', '') or ''
            return order.source, f'{order.source} · {order.sku} · 옵션 {option}'.strip()

        operator_bridge = bridge.scoped(['run_js']).with_lane('operator')

        def _operator_call(tool: str, args: dict[str, object]) -> str:
            try:
                return operator_bridge.call(tool, **args).result
            except BridgeError as e:
                return f'Error: {e}'

        operator_agent = OperatorAgent(
            model=settings.operator_model, timeout_s=settings.operator_timeout_s
        )
        if settings.repair_api_tiers:
            from samba_agent.repair.tiers import TieredOperator

            operator_agent = TieredOperator(
                root=settings.root,
                claude_model=settings.operator_model,
                timeout_s=settings.operator_timeout_s,
            )
        operator_service = OperatorService(
            operator_agent,
            call=_operator_call,
            queue=queue,
            flag_order=flagger.mark if flagger is not None and not office_scoped else None,
            cancel_confirmed=flagger.confirmed if flagger is not None else None,
            report=_report,
            describe=_describe,
            events_path=settings.root / 'events.sqlite',
        )
        log.info('AI 대행을 켠다 — 결제 전에 막힌 작업의 상황 판단')
    elif settings.operator_enabled:
        log.warning(
            '앱이 결제 버튼 차단(safety no_pay)을 지원하지 않아 AI 대행을 끈다 — 앱 재시작 필요'
        )

    # 롯데온 주문 프로필의 로그인 세션 유지 — 큐를 집기 직전 틈에 90분마다 홈을 한 번 연다(비밀번호는 넣지 않는다).
    # 롯데온을 6.5시간 넘게 안 쓰면 서버 세션이 끝나 주문이 '기존 로그인 미확인'으로 멈췄다(2026-11-26·11-28·12-02).
    # 끄려면 SAMBA_LOTTEON_KEEPALIVE=0
    lotteon_keepalive = None
    if not office_scoped and os.environ.get('SAMBA_LOTTEON_KEEPALIVE') != '0':
        from samba_agent.ops.lotteon_keepalive import make_lotteon_keepalive

        lotteon_keepalive = make_lotteon_keepalive(
            settings.bridge_url, settings.bridge_token.get_secret_value()
        )
        if lotteon_keepalive is not None:
            log.info('롯데온 로그인 세션 유지를 켠다 — 작업 사이 90분마다 홈 1회')

    # 29CM 로그인 쿠키를 30분마다 서버로 옮긴다 — 오토튠 29CM 원가 갱신용(접근 토큰 수명 1시간, 2026-12-09).
    # 끄려면 SAMBA_29CM_COOKIE=0
    cm29_cookie = None
    if not office_scoped and os.environ.get('SAMBA_29CM_COOKIE') != '0':
        from samba_agent.ops.cm29_cookie import make_cm29_cookie_keeper

        cm29_cookie = make_cm29_cookie_keeper(
            settings.bridge_url, settings.bridge_token.get_secret_value(), wave
        )
        if cm29_cookie is not None:
            log.info('29CM 쿠키 옮기기를 켠다 — 작업 사이 30분마다')
    between_hooks = [h for h in (lotteon_keepalive, cm29_cookie) if h is not None]

    def _between_jobs() -> None:
        for hook in between_hooks:
            hook()

    worker = Worker(
        WorkerDeps(
            queue=queue,
            graph=graph,
            version=version_fn,  # 콜러블 그대로 넘긴다 — tick 마다 다시 불러 규칙 변경을 반영한다
            report=_report,
            # 행 id(wave_id)가 있으면 그것으로 조회한다 — 같은 상품주문번호의 다른 행을 읽지 않게
            parse_order=lambda job: _parse_order_patient(job.order_no, job.options, job.wave_id),
            # 같은 주문을 취소 뒤 다시 접수하면 job id(=스레드)가 같다 — 끝난 실행의 attempts·results 가
            # 남은 채 새 입력이 들어가면 재시도 횟수가 이어져 버린다(실기). 끝난 스레드는 지우고 시작한다
            reset_thread=checkpointer.delete_thread,
            approval_report=_approval_report,
            dry_run=settings.dry_run,
            dry_run_digits=settings.dry_run_digits,
            keep_tabs=settings.keep_tabs,
            job_max_s=settings.job_max_minutes * 60,
            auto_approve=settings.auto_approve,
            manual_approve_methods=tuple(
                x.strip() for x in settings.manual_approve_methods.split(',') if x.strip()
            ),
            # 관측 배선 — 실행 1건이 LangSmith span + 로컬 이벤트로 남는다(리뷰 지적 — I3)
            events=events,
            env=settings.harness_env,
            prompt_commit=settings.prompt_commit,
            prune=events.prune,
            # 작업이 연 탭은 끝날 때 닫는다 — 옛 주문서 탭을 다음 작업이 읽던 문제(실기)
            tabs=TabJanitor(
                bridge.scoped(list(TAB_TOOLS)), owned_lanes=frozenset({'taobao', 'harness'})
            ),
            # 앱 채팅이 도는 동안(409 busy)·앱이 꺼진 동안은 큐를 집지 않는다
            ready=lambda: _bridge_ready(bridge),
            between_jobs=_between_jobs if between_hooks else None,
            flag_order=flagger.mark if flagger is not None and not office_scoped else None,
            cancel_confirmed=flagger.confirmed if flagger is not None else None,
            add_memo=wave.add_memo if wave is not None else None,
            # SSG 선물 주문은 결제 뒤 폰 카카오톡에서 선물을 받아야 발송된다(사용자 2026-10-01 하네스 이식)
            after_done=GiftFollowup(
                queue,
                accept=make_after_done(
                    source_of_followup,
                    gift_repair=GiftScreenRepairer(model=settings.repair_model)
                    if settings.repair_enabled
                    else None,
                ),
                source_of_job=_source_sku_of,
                read_detail=detail_reader(bridge),
                verify_only=make_verify_only(),
                phone_session=make_phone_session(),
                read_order=wave.get_order if wave is not None else None,
                add_memo=wave.add_memo if wave is not None else None,
            ),
            operator=operator_service.submit
            if operator_service is not None and not office_scoped
            else None,
            operator_drain=operator_service.drain
            if operator_service is not None and not office_scoped
            else None,
            # 중국 크림(식화) 폰 구매(得物·唯品会 앱)는 사장님 지시로 뺐다(2026-11-30) — 임성희폰을 쓰지 않는다
            phone_sources={},
            sources=frozenset(
                x.strip().upper() for x in settings.intake_sources.split(',') if x.strip()
            ),
        )
    )

    if office_scoped:
        if (
            worker.d.flag_order is not None
            or worker.d.phone_sources
            or worker.d.operator is not None
            or worker.d.operator_drain is not None
        ):
            raise RuntimeError('제한 범위 밖 실행 통로가 열려 있다 — 작업 시작 중지')
        log.warning('선물 제한 범위: 폰 구매·기존 보류 자동 재실행 비활성 확인')

    def _diagnose_text(version: str | None) -> str:
        v = version or version_fn()
        return diagnose(events, version=v).to_markdown()

    slack_app: App | None = None
    if settings.slack_bot_token and settings.slack_app_token:
        slack_app = App(token=settings.slack_bot_token.get_secret_value())

    # 중국 크림 得物 송장 수집(폰 得物 앱 읽기)은 사장님 지시로 뺐다(2026-11-30)
    # 롯데ON 선물 주문 송장(폰 카카오톡 읽기) — 기본 켜짐. 2026-10-20 에 당근 폰 자동화와 겹쳐 끈 적이 있으나
    # 당근 작업을 한 달째 안 해 이유가 사라졌다(사용자 2026-11-18). 끄려면 SAMBA_LOTTEON_GIFT_TRACKING=0
    if wave is not None and os.environ.get('SAMBA_LOTTEON_GIFT_TRACKING') != '0':
        start_lotteon_gift_tracking_loop(
            wave,
            idle=lambda: not any(j.state in ('queued', 'running') for j in queue.live()),
            state_dir=settings.db_path.parent,
        )
    # 카카오페이 결제요청(카톡결제) 전에 폰 카카오톡을 깨운다 — 위 선물 송장 읽기가 끝날 때 카카오톡을 강제 종료해
    # 두면 결제요청 알림이 폰에 울리지 않는다(2026-11-30 저녁 요청 5번 전부 미승인). 끄려면 SAMBA_KAKAO_WAKE=0
    if os.environ.get('SAMBA_KAKAO_WAKE') != '0':
        from samba_agent.ops.kakao_wake import make_kakao_wake

        kakao_wake = make_kakao_wake()
        for agent in agents.values():
            if isinstance(agent, PayerAgent):
                agent.kakao_wake = kakao_wake
    bot = SambaBot(slack_app, worker, queue, settings, _diagnose_text)
    money_slack_app = None
    if settings.money_alert_slack_bot_token is not None:
        # 전용 열쇠가 있으면 그 앱으로 보낸다
        from slack_sdk import WebClient

        class _MoneySlack:
            client = WebClient(token=settings.money_alert_slack_bot_token.get_secret_value())

        money_slack_app = _MoneySlack
    elif slack_app is not None:
        # 전용 열쇠가 없으면 주문 봇과 같은 앱(andrew)으로 보낸다
        money_slack_app = slack_app
    if money_slack_app is None:
        log.warning('무신사머니 잔액 알림 꺼짐 — 슬랙 열쇠가 없다')
    else:
        # 무신사머니 잔액 알림은 문자(알리고)에서 슬랙 #daily_brief 로 옮겼다(사용자 2026-11-25).
        # 슬랙에 못 올리면 False 라 구간을 '보냄'으로 기록하지 않고 다음 확인 때 다시 시도한다
        money_alerts = MoneyBalanceAlerts(
            settings.db_path.parent / 'money-alerts.sqlite',
            SlackChannelPoster(money_slack_app, settings.money_alert_slack_channel).post,
        )
        for agent in agents.values():
            if isinstance(agent, PayerAgent):
                agent.money_balance_alert = money_alerts.observe

        # 야간(00~07시)에 미뤄 둔 잔액 알림을 아침에 보낸다 — 결제가 없어도 5분마다 확인(사용자 2026-11-08)
        def _flush_money_alerts() -> None:
            while True:
                try:
                    money_alerts.flush()
                except Exception as exc:  # noqa: BLE001 — 알림 실패가 하네스를 멈추면 안 된다
                    log.warning('무신사머니 미발송 알림 확인 실패: %s', type(exc).__name__)
                time.sleep(300)

        threading.Thread(target=_flush_money_alerts, name='money-alert-flush', daemon=True).start()

    # 자동 수집 — 삼바웨이브 클라이언트가 있고 켜져 있을 때만 돈다. 슬랙이 없으면 스레드 없이 큐에만 쌓인다
    intake: Intake | None = None
    if wave is not None and settings.intake_enabled:
        intake = Intake(
            wave,
            queue,
            reg,
            bot.post_new,
            bot.post,
            days=settings.intake_days,
            max_new=settings.intake_max_new,
            sources=frozenset(x.strip() for x in settings.intake_sources.split(',') if x.strip()),
            poison_only=settings.intake_poison_only,
            all_sellers_sources=frozenset(
                x.strip() for x in settings.intake_all_sellers_sources.split(',') if x.strip()
            ),
            # 이행 불가(소싱처 상품 삭제) — 재고X 표시 + 취소요청
            on_unfulfillable=flagger.mark if flagger is not None else None,
            cancel_confirmed=flagger.confirmed if flagger is not None else None,
            # 소싱처를 추정도 못 한 주문 — 샵마인·EMP 에서 판매자상품코드를 읽어 온다
            on_unlinked=make_lookup(settings),
            allow_unlinked_cancel=False,
            read_lotteon_orders=make_order_list_reader(bridge),
        )
        bot.intake = intake

    app = build_app(
        reg=reg,
        queue=queue,
        releases=releases,
        root=settings.root,
        version=version_fn,
        report_dir=settings.report_dir,
        # 슬랙이 없을 때 사람이 승인을 넣는 경로(POST /approve) — 슬랙 버튼과 같은 worker.resume
        approve=worker.resume,
    )

    # 이벤트 하나로 통일한다(리뷰 지적 — Minor) — SIGINT/SIGTERM 이 이걸 세우면
    # 워커 고리와(봇 없을 때의) 대기가 함께 풀린다.
    stop = threading.Event()
    signal.signal(signal.SIGINT, lambda *_a: stop.set())
    signal.signal(signal.SIGTERM, lambda *_a: stop.set())

    worker_thread = threading.Thread(
        target=worker.run_forever, args=(stop.is_set,), daemon=True, name='worker'
    )
    api_thread = threading.Thread(target=serve, args=(app,), daemon=True, name='api')
    worker_thread.start()
    api_thread.start()

    if export is not None:
        # 실패한 외부 기입을 그 주문의 슬랙 스레드에 알린다(입력 작업자는 큐에 결과만 적는다)
        def _thread_of(order_no: str) -> str | None:
            job = queue.get(order_no)
            return job.thread_ts if job is not None else None

        notifier = ExportNotifier(
            export[0],
            _thread_of,
            lambda ts, text: bot.post(ts, text),
            post_new=bot.post_new,
            done_targets=[
                *(t for d in EXPORT_DEFERRED for t in (d, f'{d}_cancel')),
                *(('shopmine_lookup', 'emp_lookup') if settings.link_by_seller_code else ()),
            ],
            link=make_linker(wave) if settings.link_by_seller_code and wave is not None else None,
            # 하네스가 다시 떠도 하루 안의 결과는 알린다 — 알린 것은 표시가 남아 되풀이하지 않는다
            since=(datetime.now(UTC) - timedelta(days=1)).isoformat(timespec='seconds'),
        )
        threading.Thread(
            target=notifier.run_forever, args=(stop.is_set,), daemon=True, name='export-notify'
        ).start()

    if wave is not None:
        # 교차 검증 — 하네스가 기입한 값과 삼바웨이브 값을 10분마다 대조한다(2026-10-01 실구매가 덮어쓰기 사고)
        xbridge = bridge.scoped(['run_script', 'run_js']).with_lane('xcheck')

        def _source_status(row: LedgerRow) -> str | None:
            """소싱처 주문 상세의 상태 글자(읽기 전용). 못 읽으면 None."""
            try:
                raw = xbridge.call(
                    'run_script',
                    name='musinsa_order_detail',
                    args=json.dumps(
                        {'source_order_no': row.source_order_no, 'profile': row.account}
                    ),
                ).result
                start = raw.rfind('{"source_order_no"')
                out = json.loads(raw[start:]) if start >= 0 else {}
            except (BridgeError, ValueError):
                return None
            finally:
                try:
                    xbridge.call('run_js', code=_CLOSE_LANE_TABS_JS, safety='no_pay')
                except BridgeError:
                    pass
            if not isinstance(out, dict) or out.get('note'):
                return None
            return str(out.get('status') or '') or None

        # 소싱처 주문 대조 — 무신사 주문 내역·주문 상세를 읽어 삼바에 없는 소싱 주문(중복 구매)과
        # 받는 곳 불일치(직배인데 사무실)를 찾는다(2026-10-02 중복 구매 2건·롯데온 직배 사무실 도착)
        def _audit_js(code: str) -> dict[str, object]:
            try:
                return run_js_json(xbridge.call('run_js', code=code, safety='no_pay').result)
            except BridgeError:
                return {}

        def _musinsa_orders(account: str) -> list[str] | None:
            nos = _audit_js(LIST_JS % {'profile': json.dumps(account)}).get('nos')
            return [str(n) for n in nos] if isinstance(nos, list) else None

        def _musinsa_detail(account: str, no: str) -> SourceDetail | None:
            if not no.isdigit():
                return None
            out = _audit_js(DETAIL_JS % {'profile': json.dumps(account), 'no': no})
            return parse_detail(out, OFFICE_ADDRESS_HINT) if out else None

        def _known_numbers() -> set[str] | None:
            try:
                return (
                    wave.sourcing_numbers(14)
                    | {r.source_order_no for r in crosscheck_ledger.recent(14)}
                    | personal_source_orders()
                )
            except WaveError:
                return None

        # 교차 검증 알림은 #samba-wave 로 (사장님 지시 2026-11-26) — 주문 채널에는 올리지 않는다
        _cc_poster = (
            SlackChannelPoster(slack_app, settings.crosscheck_slack_channel)
            if slack_app is not None
            else None
        )

        def _cc_post(text: str) -> None:
            if _cc_poster is not None:
                _cc_poster.post(text)

        source_audit = SourceAudit(
            accounts=lambda: sorted(
                {
                    r.account
                    for r in crosscheck_ledger.recent(14)
                    if r.site == 'MUSINSA' and r.account
                }
            ),
            list_orders=_musinsa_orders,
            detail=_musinsa_detail,
            known_numbers=_known_numbers,
            alert=lambda text: _cc_post(text),
        )
        checker = CrossChecker(
            crosscheck_ledger,
            wave,
            lambda text: _cc_post(text),
            source_status=_source_status,
            source_detail=lambda row: (
                _musinsa_detail(row.account, row.source_order_no)
                if row.site == 'MUSINSA' and row.account
                else None
            ),
            source_audit=source_audit,
            # 주문 작업이 도는 동안에는 브라우저를 건드리지 않는다
            idle=lambda: not any(j.state in ('queued', 'running') for j in queue.live()),
        )
        if (
            not settings.crosscheck_off
        ):  # 사장님 지시 2026-11-27: 교차검증 통째로 끔(SAMBA_CROSSCHECK_OFF=1)
            threading.Thread(
                target=checker.run_forever, args=(stop.is_set,), daemon=True, name='crosscheck'
            ).start()

    if intake is not None:
        threading.Thread(
            target=intake.run_forever,
            args=(stop.is_set, float(settings.intake_interval_s)),
            daemon=True,
            name='intake',
        ).start()
        # 당근은 채팅에서 바로판매를 확인한 뒤 폰·수거번호를 대조해 기존 주문 저장소에 넣는다.
        # 작업 결과는 파일에만 남기며 새 대화 메시지를 만들지 않는다.
        from tools.daangn.runtime import run_forever as run_daangn_collection

        threading.Thread(
            target=run_daangn_collection,
            args=(settings, wave, stop),
            daemon=True,
            name='daangn-collection',
            kwargs={'on_saved': intake.wake},
        ).start()
    else:
        log.warning('자동 수집을 띄우지 않는다 — 삼바웨이브 설정이 없거나 꺼져 있다')

    if slack_app is not None:
        # start() 안에서 Socket Mode 핸들러를 직접 띄운다 — 여기서 또 띄우지 않는다(리뷰 지적 — Minor)
        bot.start()
    else:
        log.warning('슬랙 토큰이 없다 — 봇 없이 큐/API 만 돈다')
        stop.wait()


if __name__ == '__main__':
    main()
