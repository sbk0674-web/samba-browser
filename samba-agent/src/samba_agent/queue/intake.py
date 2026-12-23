"""자동 수집 — 삼바웨이브의 미이행 주문을 스스로 큐에 넣는다(계획 Task D).

한 바퀴(`run_once`)가 하는 일은 셋뿐이다.
1. 삼바웨이브에서 최근 `days` 일 미이행 주문을 받아 결제 시각이 오래된 것부터 본다.
2. 이미 살아 있는(큐에 있는) 주문은 건너뛴다 — 같은 주문을 두 번 사지 않는다.
3. 남은 주문은 슬랙에 최상위 메시지를 하나 올리고, 그 ts 를 스레드로 삼아 큐에 넣는다.

맡을 구매 에이전트가 없는 소싱처(KREAM 보류·수기·스니커덩크 등)도 일단 큐에 넣되 바로
`needs_ai` 으로 닫고 스레드에 한 줄 남긴다 — 사람이 보게 하되 하네스는 손대지 않는다.
슬랙에 나가는 문구에는 개인정보(이름·전화·주소)를 넣지 않는다(계획 Global Constraints).
"""

import logging
import re
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from samba_agent.agents.contracts import OrderRef
from samba_agent.failures import FailReason
from samba_agent.queue import kakao_unpaid
from samba_agent.queue.db import JobQueue
from samba_agent.wave.client import WaveClient, WaveError, WaveOrder, flag_text

log = logging.getLogger(__name__)

# 카카오페이 미승인 주문을 다시 요청하기까지 기다리는 시간(분)
KAKAO_RETRY_MINUTES = 20

# 소싱처를 끝내 못 찾은 주문을 취소중으로 정리하기까지 기다리는 시간 — 추정·접두어 연결·판매자상품코드 읽기가 돌 틈을 준다
UNLINKED_CANCEL_AFTER = timedelta(minutes=60)

# 상품명 속 번호가 품번·색상 코드뿐이라 소싱처 상품번호를 모르는 주문을 넘겨 둘 때 쓰는 작업 오류 이름
UNLINKED_ERROR = 'unlinked_source'

# 슬랙 최상위 메시지에 싣는 상품명 길이 — 길면 스레드 제목이 읽히지 않는다
SKU_LIMIT = 40
# run_forever 가 멈춤 신호를 확인하는 간격(초). 주기가 길어도 종료는 빠르게 한다
TICK_S = 0.5
REQUEUE_NEEDS_HUMAN_ERRORS = frozenset({'unknown', 'permission_denied', 'bridge_down'})
REQUEUE_AFTER = timedelta(minutes=2)
# 카카오페이 승인이 2번 안 와 멈춘 주문은 1시간 뒤 다시 요청한다. 누적 6회 뒤 멈추던 상한은 제거(사용자 2026-12-03).
KAKAO_REQUEUE_AFTER = timedelta(hours=1)

# KT알파쇼핑 주문번호는 직수집이 '17자리:3자리', 플레이오토 경유가 '17자리-3자리' 로 들어온다 — 같은 주문의 두 표기
_TWIN_ORDER_NO = re.compile(r'^(\d{17})([-:])(\d{3})$')


def twin_order_no(order_no: str) -> str | None:
    """같은 마켓 주문의 다른 표기(구분자 ':' ↔ '-'). 그런 꼴이 아니면 None."""
    m = _TWIN_ORDER_NO.match(order_no or '')
    if not m:
        return None
    sep = ':' if m.group(2) == '-' else '-'
    return f'{m.group(1)}{sep}{m.group(3)}'


# 앞부분 + 구분자(':' '-' 공백) + 끝 숫자 — 롯데홈쇼핑 '20261118J71863:1142232850' ↔ '20261118J71863 1142232850' 같은
# 17자리가 아닌 번호도 구분자만 바뀐 채 한 번 더 들어온다(실기 2026-11-18 스노우피크 티: 두 계정으로 이중 결제)
_LOOSE_TWIN_ORDER_NO = re.compile(r'^(\S+?)([-: ])(\d{3,12})$')


def twin_order_nos(order_no: str) -> list[str]:
    """같은 마켓 주문이 구분자(':' '-' 공백)만 바뀐 채 다시 들어온 표기들. 그런 꼴이 아니면 빈 목록."""
    m = _LOOSE_TWIN_ORDER_NO.match(order_no or '')
    if not m:
        return []
    head, sep, tail = m.groups()
    return [f'{head}{x}{tail}' for x in (':', '-', ' ') if x != sep]


@dataclass(frozen=True)
class IntakeReport:
    """한 바퀴 결과. 슬랙 `주문처리 전체` 답장이 이 숫자를 그대로 읽어 준다."""

    seen: int = 0
    enqueued: int = 0
    skipped_live: int = 0
    unsupported: int = 0

    def as_line(self) -> str:
        return (
            f'수집 {self.seen}건 · 접수 {self.enqueued}건 · '
            f'진행중 제외 {self.skipped_live}건 · 미지원 {self.unsupported}건'
        )


def _paid_key(order: WaveOrder) -> tuple[int, float]:
    """결제 시각 오름차순. 시각이 없는 건은 맨 뒤로 민다."""
    paid: datetime | None = order.paid_at
    if paid is None:
        return (1, 0.0)
    return (0, paid.timestamp())


def _is_daangn(order: WaveOrder) -> bool:
    """당근 주문인가 — 주문번호가 '당근 N' 이거나 판매자·채널이 당근마켓(상품주문번호 FMIB… 모양)."""
    return (order.order_number or '').startswith('당근 ') or any(
        (value or '').strip().startswith('당근마켓') for value in (order.seller, order.channel_name)
    )


def _is_bunjang(order: WaveOrder) -> bool:
    """번개장터 판매 주문인가 — 판매자·채널이 번개장터(주문번호는 숫자만이라 번호로는 못 가른다)."""
    return any(
        (value or '').strip().startswith('번개') or (value or '').strip().lower().startswith('bunjang')
        for value in (order.seller, order.channel_name)
    )


def _daangn_single_stock(order: WaveOrder) -> bool:
    """재고 1개짜리 중고 판매 주문 — 하네스 줄 맨 앞에서 산다.

    당근(무신사 유즈드)에 더해 번개장터 주문도 재고가 하나라 최우선이다(사장님 2026-12-13
    "당근마켓 번개장터는 재고가 하나라서 주문 하네스 최우선 순위로 배정하라고 했는데 왜 안 된 거야?" —
    번장 105762080 이 19:40 접수 뒤 2시간 37분 줄 뒤에서 기다리다 품절).
    """
    if _is_bunjang(order):
        return True
    return (_is_daangn(order)
            and (order.source_site or '').upper() == 'MUSINSA'
            and bool(order.source_url))


def intake_line(order: OrderRef) -> str:
    """슬랙 최상위 메시지 한 줄. 개인정보는 애초에 OrderRef 에 없다.

    플래그(가격X·재고X·직원A 등)는 오류일 수 있어 제외하지 않는다 — 접수하고 줄 끝에 덧붙여
    사람이 결제 승인 때 보게 한다.
    """
    line = f'접수: {order.order_no} · {order.source} · {order.sku[:SKU_LIMIT]} · {order.qty}개'
    if order.flags:
        line += f' · ⚠ {flag_text(order.flags)}'
    return line


class Intake:
    """삼바웨이브 → 큐 자동 수집 고리."""

    def __init__(
        self,
        wave: WaveClient,
        queue: JobQueue,
        registry_or_sources: object,
        post_new: Callable[[str], str | None],
        post_line: Callable[[str | None, str], bool],
        *,
        days: int,
        requester: str = 'intake',
        max_new: int = 5,
        sources: frozenset[str] = frozenset(),
        poison_only: bool = False,
        all_sellers_sources: frozenset[str] = frozenset(),
        on_unfulfillable: Callable[[str, str], str | None] | None = None,
        cancel_confirmed: Callable[[str, str], bool] | None = None,
        on_unlinked: Callable[[str, str | None], str | None] | None = None,
        allow_unlinked_cancel: bool = True,
        read_lotteon_orders: Callable[[str], str] | None = None,
    ) -> None:
        self._wave = wave
        self._queue = queue
        self._registry = registry_or_sources
        self._post_new = post_new
        self._post_line = post_line
        self._days = days
        self._requester = requester
        self._allow_unlinked_cancel = allow_unlinked_cancel
        # 롯데온 계정 → 주문내역 글. 카카오페이 미승인 주문을 다시 요청하기 전에 정말 안 샀는지 본다
        self._read_lotteon_orders = read_lotteon_orders
        # 한 바퀴에 새로 접수하는 상한 — 첫 기동 때 수십 건이 슬랙에 한꺼번에 쏟아지지 않게
        self._max_new = max_new
        # 수집 범위 — 비어 있으면 전부. 소싱처 id(대문자)로 비교한다
        self._sources = frozenset(x.upper() for x in sources)
        self._poison_only = poison_only
        # 포이즌 제한의 예외 — 이 소싱처는 판매처와 무관하게 모두 이행(사용자 2026-09-24: 무신사)
        self._all_sellers = frozenset(x.upper() for x in all_sellers_sources)
        # 이행 불가 주문 처리(가격X·재고X 표시 + 취소요청) — (주문 키(행 id), 실패 사유)
        self._on_unfulfillable = on_unfulfillable
        self._cancel_confirmed = cancel_confirmed
        # 범위 밖 소싱처 미등록 주문 중 이미 연결을 시도한 주문(주기마다 되풀이하지 않는다)
        self._linked_only: set[str] = set()
        # 소싱처를 추정도 못 한 주문 — 샵마인·EMP 의 판매자상품코드를 읽어 달라고 넘긴다(주문번호, 판매처)
        self._on_unlinked = on_unlinked
        self._lookup_asked: set[str] = set()
        # 마켓 취소로 이미 취소중 정리를 끝낸 주문 행 id
        self._cancel_settled: set[str] = set()
        # 소싱처가 비어 있는 채로 처음 본 시각(주문 행 id) — 오래 비어 있으면 취소중으로 정리한다
        self._unlinked_since: dict[str, datetime] = {}
        self._unlinked_cancelled: set[str] = set()
        # 슬랙 `수집 중지` 가 세우는 깃발. 세워져 있으면 run_once 는 아무것도 하지 않는다
        self.paused = False
        self._wake = threading.Event()

    def wake(self) -> None:
        """수거 확인 후 저장된 새 주문을 정기 주기까지 기다리지 않고 받는다."""
        self._wake.set()

    def pause(self) -> None:
        self.paused = True

    def resume(self) -> None:
        self.paused = False

    def run_once(self) -> IntakeReport:
        """한 바퀴. 삼바웨이브가 응답하지 않으면 빈 보고를 돌려주고 다음 주기를 기다린다."""
        if self.paused:
            return IntakeReport()
        try:
            orders = self._wave.pending_orders(days=self._days)
        except WaveError as e:
            log.warning('자동 수집 실패 — 다음 주기에 다시 해본다: %s', e)
            return IntakeReport()

        self._settle_market_cancelled()
        self._wake_rexmonde_carryovers({o.to_order_ref().wave_key for o in orders})
        seen = enqueued = skipped_live = unsupported = 0
        handled: set[str] = set()
        # 이번 목록에 실려 온 주문번호 — 같은 마켓 주문의 두 표기(KT알파 ':001' ↔ 플레이오토 '-001')가 함께 오면 대시 쪽을 거른다
        listed_numbers = {o.order_number for o in orders}
        for wave_order in sorted(orders, key=lambda o: (not _daangn_single_stock(o), _paid_key(o))):
            seen += 1
            order = wave_order.to_order_ref()
            if self._dash_twin_listed(order.order_no, listed_numbers):
                skipped_live += 1
                continue
            self._ask_lookup(wave_order)
            if self._allow_unlinked_cancel and self._cancel_unlinked(wave_order):
                continue
            if wave_order.inferred_product_prefix and not (wave_order.source_site or '').strip():
                # 상품명이 잘려 소싱처를 추정 못 한 주문 — 접두어 연결만 한 번 부탁하고 접수하지 않는다
                # (소싱처가 없어 살 수 없다). 연결되면 다음 주기에 소싱처가 채워져 들어온다
                if order.wave_key not in self._linked_only:
                    self._linked_only.add(order.wave_key)
                    self._link_prefix(wave_order)
                continue
            if wave_order.inferred_unreliable and not (wave_order.source_site or '').strip():
                # 상품명이 잘려 끝의 상품번호가 없고 남은 번호는 품번·색상 코드뿐인 주문 — 그 번호로 사면 다른 상품이고,
                # 그 번호의 상품이 없다고 재고X 로 취소하면 살 수 있는 주문을 버린다(실기 2026-12-02 20261201135934:
                # 룰루레몬 색상 코드 072761 → 무신사 72761(신발)로 세 번 헛돎). 사지도 취소하지도 않고 한 번 넘긴다
                if (
                    order.wave_key not in handled
                    and enqueued + unsupported < self._max_new
                    and not self._already_queued(order)
                ):
                    handled.add(order.wave_key)
                    unsupported += 1
                    self._hand_unlinked(wave_order, order)
                continue
            if not self._in_scope(wave_order):
                # 이행 범위 밖이라도 소싱처 미등록 주문은 상품관리 상품에 연결만 해 둔다(사용자 2026-09-25 — ABC마트).
                # 연결되면 소싱처가 채워져 다음 주기부터는 추정 주문이 아니다
                if wave_order.source_inferred and order.wave_key not in self._linked_only:
                    self._linked_only.add(order.wave_key)
                    self._link_inferred(wave_order, None, None)
                continue
            # 작업은 삼바웨이브 행(id) 단위다 — 같은 상품주문번호라도 행(사이즈)이 다르면 따로 산다
            if order.wave_key in handled or self._already_queued(order):
                # 앱이 죽어(bridge_down) 사러 가기도 전에 멈춘 건은 사람이 이어서 하기를 기다리지 않고 한 번 다시 넣는다
                # (실기 2026-10-06 탑텐 청자켓: bridge_down 으로 멈춘 채 20시간+ 방치). 미이행 목록에 아직 있는 주문만 —
                # 취소·기입된 주문은 목록에 없다
                self._retry_bridge_down(order)
                skipped_live += 1
                continue
            if enqueued + unsupported >= self._max_new:
                break
            handled.add(order.wave_key)
            ts = self._post_new(intake_line(order))
            options = ({'_order_received_at': wave_order.paid_at.isoformat()}
                       if wave_order.paid_at else {})
            if _daangn_single_stock(wave_order):
                options['_daangn_single_stock'] = True
            job, _created = self._queue.enqueue(
                order.order_no,
                self._requester,
                options,
                thread_ts=ts,
                wave_id=order.wave_id,
            )
            if self._supported(order):
                if wave_order.source_inferred and not self._link_inferred(wave_order, job.id, ts):
                    continue
                enqueued += 1
                continue
            # 맡을 구매 에이전트가 없다 — 큐에 흔적만 남기고 바로 사람에게 넘긴다
            unsupported += 1
            self._queue.finish(job.id, 'needs_ai', error=f'unsupported: {order.source}')
            self._post_line(ts, f'미지원 소싱처: {order.source} — AI 직접 확인·수리 필요')
        return IntakeReport(
            seen=seen, enqueued=enqueued, skipped_live=skipped_live, unsupported=unsupported
        )

    def _wake_rexmonde_carryovers(self, listed: set[str]) -> None:
        """목록 일수·개수 상한 밖으로 밀린 대기 주문도 18시에 상세 상태를 다시 확인한다."""
        from samba_agent.ops import rexmonde_bundle as rb

        now = rb.now_ts()
        edge = rb.cutoff(now)
        if now < edge or rb.batch_marker(edge).exists():
            return
        for job in self._queue.rexmonde_waiters():
            if job.key in listed:
                continue
            try:
                detail = self._wave.get_order(job.key)
            except WaveError:
                continue
            if detail.to_order_ref().wave_key != job.key or not self._in_scope(detail):
                continue
            if detail.status == 'cancelling':
                self._queue.settle_rexmonde_wait(self._queue.path, job.id, detail)
                continue
            if rb.ineligible(detail):
                continue
            rb.intake_waiting(job, self._queue, self._post_new, now=now)

    def _cancel_unlinked(self, wave_order: WaveOrder) -> bool:
        """소싱처 매칭에 끝내 실패한 주문을 취소중으로 정리한다. 정리했으면 True(접수하지 않는다).

        상품명 끝 번호 추정·접두어 연결·판매자상품코드 읽기를 다 거쳐도 소싱처가 비어 있으면 살 수 없는 주문이다.
        방치하지 않고 근거를 남겨 취소중으로 둔다(사용자 2026-10-08: "매칭이 안 되면 취소중인 거 몰라?").
        처음 본 뒤 UNLINKED_CANCEL_AFTER 가 지나야 한다 — 연결이 돌 틈을 준다. 하네스가 이미 다루는 주문은 건드리지 않는다.
        """
        # 당근은 보유 재고가 있어 소싱처 공란만으로 취소 사유가 되지 않는다.
        if (wave_order.order_number or '').strip().startswith('당근 ') or any(
            (value or '').strip().startswith('당근마켓')
            for value in (wave_order.seller, wave_order.channel_name)
        ):
            return False
        if (wave_order.source_site or '').strip() or wave_order.source_inferred:
            return False
        if (wave_order.source_url or '').strip():
            return False  # 원본 주소가 있으면 미연결이나 품절이라고 단정하지 않는다
        if wave_order.inferred_product_prefix:
            return False  # 접두어 연결이 아직 가능성이 있다
        if wave_order.inferred_unreliable:
            return False  # 상품명의 품번으로 수집상품을 찾을 수 있다 — 취소하지 않고 넘긴다(_hand_unlinked)
        key = (wave_order.id or '').strip()
        if not key or key in self._unlinked_cancelled:
            return key in self._unlinked_cancelled
        job = self._queue.find(wave_order.order_number, key)
        if job is not None:
            return False
        first = self._unlinked_since.setdefault(key, datetime.now(UTC))
        if datetime.now(UTC) - first < UNLINKED_CANCEL_AFTER:
            return False
        try:
            changed = self._wave.set_cancel_requested(
                key,
                '소싱처 매칭 실패 — 상품명 끝 번호 추정·접두어 연결·판매자상품코드 읽기로도 소싱처를 못 찾아 살 수 없음',
            )
        except WaveError as e:
            log.info('소싱처 미등록 주문 취소중 정리 실패 %s: %s', wave_order.order_number, e)
            return False
        self._unlinked_cancelled.add(key)
        if changed:
            line = f'{wave_order.order_number} 소싱처 매칭 실패 — 취소중으로 정리'
            log.info(line)
            self._post_new(line)
        return True

    def _ask_lookup(self, wave_order: WaveOrder) -> None:
        """소싱처가 없고 상품명으로 추정도 못 한 주문 — 판매자상품코드 읽기를 한 번 요청한다."""
        if self._on_unlinked is None or (wave_order.source_site or '').strip():
            return
        if wave_order.order_number in self._lookup_asked:
            return
        self._lookup_asked.add(wave_order.order_number)
        target = self._on_unlinked(wave_order.order_number, wave_order.seller)
        if target:
            log.info(
                '소싱처 미등록 주문 %s — 판매자상품코드 읽기 요청(%s)',
                wave_order.order_number,
                target,
            )

    def _hand_unlinked(self, wave_order: WaveOrder, order: OrderRef) -> None:
        """상품번호를 알 수 없는 소싱처 미등록 주문을 큐에 needs_ai 로만 남긴다 — 구매도 취소도 하지 않는다.

        상품명의 품번으로 삼바 상품관리의 수집상품을 찾아 이으면 살 수 있는 주문이다. 삼바에 소싱처가 채워지면
        (판매자상품코드 읽기·사람·AI 어느 쪽이 이었든) _already_queued 가 이 작업을 다시 큐에 넣는다.
        """
        ts = self._post_new(intake_line(order))
        options: dict[str, object] = (
            {'_order_received_at': wave_order.paid_at.isoformat()} if wave_order.paid_at else {}
        )
        job, _created = self._queue.enqueue(
            order.order_no, self._requester, options, thread_ts=ts, wave_id=order.wave_id
        )
        self._queue.finish(job.id, 'needs_ai', error=UNLINKED_ERROR)
        line = (
            f'소싱처 미등록 — {wave_order.inferred_unreliable}. 상품명의 품번으로 수집상품을 찾아 '
            '연결 필요(연결되면 자동으로 다시 접수) — AI 직접 확인·수리 필요'
        )
        log.info('%s %s', order.order_no, line)
        self._post_line(ts, line)

    def _link_prefix(self, wave_order: WaveOrder) -> None:
        """상품명이 잘려 롯데온 상품번호 뒷자리가 없는 주문 — 접두어로 수집상품에 연결만 한다.

        삼바웨이브가 접두어에 맞는 수집상품이 정확히 하나일 때만 잇는다(없거나 여럿이면 409). 실패는 근거만
        남긴다 — 이 주문은 소싱처가 비어 있어 어차피 범위 밖이고, 판매자상품코드 읽기(_ask_lookup)가 따로 돈다.
        """
        prefix = wave_order.inferred_product_prefix or ''
        key = (wave_order.id or '').strip() or wave_order.order_number
        try:
            out = self._wave.link_product(key, prefix, 'LOTTEON')
        except WaveError as e:
            log.info(
                '잘린 상품번호 연결 실패 %s LOTTEON %s*: %s', wave_order.order_number, prefix, e
            )
            return
        log.info(
            '잘린 상품번호 연결 %s → LOTTEON %s* 상품관리 상품에 연결(주문 %s건)',
            wave_order.order_number,
            prefix,
            out.get('linked_orders', 1),
        )

    def _link_inferred(self, wave_order: WaveOrder, job_id: int | None, ts: str | None) -> bool:
        """소싱처 미등록 주문(상품명 숫자로 무신사·ABC마트 추정)을 수집상품에 연결한다. 이행을 이어 가면 True.

        소싱처에서 상품이 사라졌으면(삼바웨이브 404) 재고X·취소요청으로 마감한다. 그 밖의 연결 실패는 근거만
        남기고 구매는 이어 간다 — 추정한 상품 URL 로 살 수는 있다. job_id 가 없으면 연결만 한다(범위 밖).
        """
        site = wave_order.source_site or 'MUSINSA'
        product_id = wave_order.inferred_product_id or ''
        label = f'{site} {product_id}'
        key = (wave_order.id or '').strip() or wave_order.order_number
        try:
            out = self._wave.link_product(key, product_id, site)
        except WaveError as e:
            log.info('소싱처 미등록 주문 연결 실패 %s %s: %s', wave_order.order_number, label, e)
            if e.status == 404:
                if job_id is not None:
                    self._queue.finish(job_id, 'needs_ai', error=str(FailReason.OUT_OF_STOCK))
                done = (
                    self._on_unfulfillable(key, str(FailReason.OUT_OF_STOCK))
                    if self._on_unfulfillable
                    else None
                )
                if job_id is not None and done and self._cancel_confirmed:
                    try:
                        if self._cancel_confirmed(key, str(FailReason.OUT_OF_STOCK)):
                            self._queue.finish(
                                job_id, 'cancelled', error=str(FailReason.OUT_OF_STOCK)
                            )
                    except Exception:
                        log.exception(
                            '접수 단계 취소 확인 실패 — needs_ai 유지: %s', wave_order.order_number
                        )
                self._post_line(
                    ts,
                    f'소싱처 상품 없음({label}) — 재고X' + (f' · {done}' if done else ''),
                )
                return False
            self._post_line(ts, f'수집상품 연결 실패({label}): {e} — 구매는 이어 간다')
            return True
        how = '새로 수집해 연결' if out.get('collected') else '상품관리 상품에 연결'
        log.info('소싱처 미등록 주문 연결 %s → %s %s', wave_order.order_number, label, how)
        self._post_line(ts, f'소싱처 미등록 → {label} {how}(주문 {out.get("linked_orders", 1)}건)')
        return True

    def run_forever(self, stop: Callable[[], bool], interval_s: float) -> None:
        """주기 실행. 멈춤 신호는 대기 중에도 `TICK_S` 마다 확인한다."""
        while not stop():
            try:
                self.run_once()
            except Exception:  # 한 바퀴가 깨져도 고리는 계속 돈다
                log.exception('자동 수집 한 바퀴가 실패했다 — 다음 주기로 넘어간다')
            waited = 0.0
            while waited < interval_s and not stop():
                if self._wake.is_set():
                    self._wake.clear()
                    break
                nap = min(TICK_S, interval_s - waited)
                time.sleep(nap)
                waited += nap

    def _in_scope(self, order: WaveOrder) -> bool:
        """수집 범위 안인가 — 소싱처 목록·포이즌 판매만(사용자 설정)."""
        if self._sources and str(order.source_site or '').upper() not in self._sources:
            return False
        if (self._poison_only and not _daangn_single_stock(order)
                and str(order.source_site or '').upper() not in self._all_sellers):
            from samba_agent.supervisor.policy import is_poison_seller

            if not is_poison_seller(order.seller):
                return False
        return True

    def _already_queued(self, order: OrderRef) -> bool:
        """큐에 어떤 상태로든 이미 있는 삼바웨이브 행인가.

        살아 있는 건은 물론이고 needs_ai·failed·cancelled 로 끝난 건도 건너뛴다 — 삼바웨이브에서는
        여전히 미이행이라 매 주기 되살아나 사람이 정리하기 전까지 무한 반복된다. 다시 돌리는 건
        슬랙 `이어서`(retry) 나 사람의 결정이다. 행 id 로 찾고, 행 id 가 없는 옛 행은 같은 상품주문번호면
        막되 done 이면 막지 않는다(이미 기입한 다른 행 — 실기 20261005DFA7D9 230 done 뒤 210 이 안 들어갔다).
        """
        job = self._queue.find(order.order_no, order.wave_id)
        if job is None:
            # 같은 마켓 주문이 다른 수집 경로로 한 번 더 들어온 행(KT알파 '…:001' ↔ 플레이오토 '…-001')이면
            # 이미 산 것을 또 사지 않는다(실기 2026-10-26: 202610261605060003 뒤 202610261703190004 이중 구매).
            # 삼바웨이브 쪽 수집기도 거르지만, 여기서도 막아야 수집기 회귀 때 결제까지 가지 않는다
            for twin in twin_order_nos(order.order_no):
                twin_job = self._queue.find(twin, None)
                # 쌍둥이가 큐에 어떤 상태로든 있으면 이 행은 중복 수집이다 — 예전엔 done 일 때만 막아서
                # 쌍둥이가 needs_ai(주문 조회 실패)로 멈춰 있는 사이 대시 행이 들어와 사러 갔다
                # (실기 2026-10-27 08:31 지프 후드 3297 — 결제 직전 사람이 멈춤)
                if twin_job is not None:
                    log.warning(
                        '중복 수집 행 건너뜀: %s 는 %s(큐 상태 %s) 와 같은 마켓 주문이다 — 삼바웨이브 수집기 점검 필요',
                        order.order_no,
                        twin,
                        twin_job.state,
                    )
                    return True
            return False
        if job.state == 'needs_ai' and job.error == UNLINKED_ERROR:
            # 상품번호를 몰라 넘겨 둔 주문(_hand_unlinked) — 그 사이 수집상품에 연결돼 소싱처가 채워졌으면 다시 큐에 넣는다
            if (order.source or '').strip():
                self._queue.requeue_waiting(job.id, UNLINKED_ERROR)
                log.info('소싱처가 연결돼 다시 큐에 넣었다: %s (%s)', order.order_no, order.source)
            return True
        if self._requeue_safe_needs_ai(job):
            return True
        return True

    def _dash_twin_listed(self, order_no: str, listed: set[str]) -> bool:
        """플레이오토 표기('-001') 행인데 직수집 표기(':001')가 같은 미이행 목록에 있으면 중복 수집 행이다.

        두 행은 같은 마켓 주문 하나다. 콜론 행만 이행하고 대시 행은 접수하지 않는다(삼바웨이브 수집기가
        지운 대시 행을 다시 만들어도 여기서 막힌다 — 2026-10-27 지프 후드가 하룻밤 5번 다시 들어왔다).
        """
        m = _TWIN_ORDER_NO.match(order_no or '')
        if not m or m.group(2) != '-':
            return False
        colon = f'{m.group(1)}:{m.group(3)}'
        if colon not in listed:
            return False
        log.warning('중복 수집 행 건너뜀: %s 는 %s(같은 목록) 과 같은 마켓 주문이다 — 대시 행은 접수하지 않는다', order_no, colon)
        return True

    def _requeue_safe_needs_ai(self, job) -> bool:
        """자동수리 실패(needs_ai) 중 결제 전 오류만 다시 큐에 넣는다.

        품절·마진·검증불일치·결제중단은 결론이거나 결제 위험이 있어 여기서 재시도하지 않는다.
        """
        if job.state == 'waiting' and job.error == 'rexmonde_wait':
            # 렉스몬드 묶음 대기(김성준 2026-12-14) — 매일 18시 재판정, 48시간 넘으면 한 번 알림, 쌓인 알림 전송
            from samba_agent.ops import rexmonde_bundle

            return rexmonde_bundle.intake_waiting(job, self._queue, self._post_new)
        if job.state == 'needs_ai' and job.error == 'kakao_unapproved':
            # 미승인 결제창은 닫고 대기한다. 다른 수단으로 바꾸지 않고, 1시간 뒤 같은 카카오페이로 다시 요청한다.
            # 삼바 주문 메모에 한 번 남긴다(사용자 2026-11-08)
            noted: set[int] = self.__dict__.setdefault('_kakao_noted', set())
            if job.id not in noted:
                try:
                    self._wave.add_memo(
                        job.order_no,
                        '[하네스] 카카오페이 결제요청 미승인 — 이번 결제창 종료, 결제 완료 여부 확인 후 1시간 뒤 자동 재요청',
                    )
                    noted.add(job.id)
                except Exception as exc:  # noqa: BLE001 — 메모 실패는 무시
                    log.warning('카카오페이 미승인 메모 실패(무시): %s %s', job.order_no, exc)
            return self._requeue_kakao_unapproved(job)
        if job.state == 'needs_ai' and job.error == 'musinsa_hold':
            # 무신사머니 채우기 중이라 비켜 둔 주문 — 보류가 풀리면 횟수와 상관없이 다시 넣는다(사장님 2026-12-01)
            from samba_agent.ops import musinsa_hold

            if musinsa_hold.active():
                return False
            self._queue.requeue_waiting(job.id, musinsa_hold.HOLD_ERROR)
            log.info('무신사 보류가 풀려 다시 큐에 넣었다: %s', job.order_no)
            return True
        if job.state == 'needs_ai' and job.error == 'after_hours':
            # 밤에 카카오페이 승인을 미룬 결제 전 대기 — 업무시간이 되면 횟수와 상관없이 다시 넣는다
            # (실기 2026-11-05 08:21: 롯데온 4건이 아침까지 그대로 멈춰 있었다)
            from samba_agent.agents.payer import kakao_request_allowed

            if not kakao_request_allowed(datetime.now(UTC)):
                return False
            self._queue.requeue_waiting(job.id)
            log.info('업무시간 대기 결제를 다시 큐에 넣었다: %s', job.order_no)
            return True
        if job.state != 'needs_ai' or (job.error or '') not in REQUEUE_NEEDS_HUMAN_ERRORS:
            return False
        if job.attempts >= 1:
            return False
        if self._paid_already(job.id):
            # 결제를 마친 작업은 자동으로 다시 넣지 않는다 — 처음부터 다시 돌아 같은 상품을 또 산다
            # (실기 2026-11-11 21:22 752780415189051: 결제 후 삼바 기입 530 실패 → 'unknown' 자동 재큐 → 구매 재시작)
            return False
        try:
            idle = datetime.now(UTC) - datetime.fromisoformat(job.updated_at)
        except ValueError:
            return False
        if idle < REQUEUE_AFTER:
            return False
        try:
            self._queue.retry(job.id)
        except ValueError:
            return False
        log.info('자동수리 실패 작업을 다시 큐에 넣었다: %s (%s)', job.order_no, job.error)
        return True

    def _requeue_kakao_unapproved(self, job) -> bool:
        """카카오페이 승인이 2번 안 와 멈춘 주문을 1시간 뒤 처음부터 다시 큐에 넣는다(사용자 2026-11-28).

        다시 넣지 않는 경우: 1시간이 안 지남 · 결제 성공 기록이 있음(또는 못 읽음) · 삼바에 매입번호가 이미 있거나
        취소된 주문 · 삼바 조회 실패.
        결제 시도 기록이 잠겨 있으면 롯데온 주문내역에서 안 산 것이 확실할 때만 풀고 다시 넣는다(사장님 2026-12-23).
        """
        try:
            idle = datetime.now(UTC) - datetime.fromisoformat(job.updated_at)
        except ValueError:
            return False
        if idle < KAKAO_REQUEUE_AFTER:
            return False
        if self._paid_already(job.id):
            return False
        try:
            order = self._wave.get_order(job.key)
        except Exception as exc:  # noqa: BLE001 — 삼바를 못 읽으면 결제 여부를 모르니 다시 넣지 않는다
            log.warning('카카오 미승인 재큐 건너뜀(삼바 조회 실패): %s %s', job.order_no, exc)
            return False
        if getattr(order, 'sourcing_order_number', None) or getattr(order, 'status', '') in ('cancelling', 'cancelled'):
            return False
        if not self._release_unpaid_kakao(job, order):
            return False
        self._reset_checkpoints(job.id)
        round_no = self._queue.requeue_kakao_unapproved(job.id)
        if round_no:
            log.info('카카오페이 미승인 주문을 1시간 뒤 다시 큐에 넣었다(%d번째): %s', round_no, job.order_no)
        return bool(round_no)

    def _release_unpaid_kakao(self, job, order) -> bool:
        """잠긴 결제 시도가 없거나 미결제를 확인해 풀었으면 True. 모르면 잠근 채 다음 주기에 다시 본다."""
        path = getattr(self._queue, 'path', None)
        if path is None:
            return True
        reader = self._read_lotteon_orders
        if getattr(order, 'order_type', None) == 'gift':
            reader = None  # 선물 주문이 주문내역에 같은 모양으로 보이는지 확인된 적이 없다
        if any(j.state == 'running' for j in self._queue.live()):
            return False  # 주문이 도는 동안에는 삼바 브라우저에 탭을 열지 않는다
        try:
            ok, why = kakao_unpaid.release_if_unpaid(job, path, reader)
        except Exception as exc:  # noqa: BLE001 — 못 읽으면 결제 여부를 모르니 잠금을 유지한다
            ok, why = False, f'주문내역 읽기 실패: {type(exc).__name__}'
        if not ok:
            log.warning('카카오 미승인 재큐 보류: %s %s', job.order_no, why)
        elif why:
            log.info('카카오 미승인 결제 잠금 해제: %s %s', job.order_no, why)
        return ok

    def _reset_checkpoints(self, job_id: int) -> None:
        """그 작업의 체크포인트를 지워 처음(견적)부터 다시 돌게 한다. 못 지우면 이어서 돈다."""
        path = getattr(self._queue, 'path', None)
        if path is None:
            return
        cp = Path(path).parent / 'checkpoints.sqlite'
        if not cp.exists():
            return
        try:
            with sqlite3.connect(cp, timeout=30) as conn:
                for table in ('writes', 'checkpoints'):
                    conn.execute(f'DELETE FROM {table} WHERE thread_id=?', (f'job:{job_id}',))
        except sqlite3.Error as exc:
            log.warning('체크포인트 지우기 실패(이어서 돈다): job=%s %s', job_id, exc)

    def _paid_already(self, job_id: int) -> bool:
        """이 작업에 결제 성공 기록(events 의 pay ok)이 있는가. 못 읽으면 결제한 것으로 본다(재구매가 더 위험하다)."""
        path = getattr(self._queue, 'path', None)
        if path is None:
            return False
        events = Path(path).parent / 'events.sqlite'
        if not events.exists():
            return False
        try:
            con = sqlite3.connect(f'file:{events}?mode=ro', uri=True, timeout=5)
            try:
                row = con.execute(
                    "SELECT 1 FROM events WHERE job_id=? AND kind='agent' "
                    "AND json_extract(payload,'$.step')='pay' AND json_extract(payload,'$.ok')=1 LIMIT 1",
                    (job_id,),
                ).fetchone()
            finally:
                con.close()
        except sqlite3.Error:
            return True
        return row is not None

    def _settle_market_cancelled(self) -> None:
        """마켓이 이미 취소로 돌린 미이행 주문을 취소중으로 넘겨 정리한다(삼바웨이브가 마켓 취소완료와 맞춰 마감한다).

        /pending-orders 는 이런 주문을 일부러 빼서 주문접수로 영영 남는다(실기 2026-10-06 탑텐 청자켓 20시간+).
        소싱처에서 산 게 없는 주문(목록이 소싱번호 없는 것만 준다)이고, 하네스가 지금 그 주문을 처리 중이면 건너뛴다.
        """
        fetch = getattr(self._wave, 'market_cancelled_pending', None)
        if fetch is None:
            return
        try:
            items = fetch(self._days)
        except WaveError as e:
            log.info('마켓 취소 주문 조회 실패 — 다음 주기에 다시: %s', e)
            return
        for item in items:
            key = item['id']
            if key in self._cancel_settled:
                continue
            job = self._queue.find(item['order_number'], key)
            if job is not None and job.state in ('running', 'queued'):
                continue
            try:
                changed = self._wave.set_cancel_requested(
                    key,
                    f'마켓 배송상태 {item["shipping_status"] or "취소"} — 미이행(소싱처 구매 없음) 상태로 남아 취소중으로 정리',
                )
            except WaveError as e:
                log.info('마켓 취소 주문 정리 실패 %s: %s', item['order_number'], e)
                continue
            self._cancel_settled.add(key)
            if changed:
                line = f'{item["order_number"]} 마켓 {item["shipping_status"] or "취소"} — 미이행 주문을 취소중으로 정리'
                log.info(line)
                self._post_new(line)

    def _retry_bridge_down(self, order: OrderRef) -> None:
        """bridge_down 으로 사람에게 넘어간 작업을 5분 뒤 한 번 다시 넣는다(결제 단계 진입 전 끊김만 — 결제 중 끊김은 pay_interrupted)."""
        job = self._queue.find(order.order_no, order.wave_id)
        if job is None or job.state != 'needs_ai' or (job.error or '') != 'bridge_down':
            return
        if job.attempts >= 1:
            return
        try:
            idle = datetime.now(UTC) - datetime.fromisoformat(job.updated_at)
        except ValueError:
            return
        if idle < timedelta(minutes=5):
            return
        try:
            self._queue.retry(job.id)
        except ValueError:
            return
        log.info('bridge_down 으로 멈춘 작업을 다시 넣었다: %s', order.order_no)

    def _supported(self, order: OrderRef) -> bool:
        """이 소싱처를 맡을 구매 에이전트가 있는가.

        등록부(`Registry.pick`)를 주면 그 판단을 그대로 쓰고, 소싱처 표(`Sources`)만 주면
        표에 있고 `hold` 가 아닌지로 본다. 둘 다 아니면 막지 않는다(판단할 근거가 없다).
        """
        pick = getattr(self._registry, 'pick', None)
        if callable(pick):
            return pick('buyer', order, {}) is not None
        by_id = getattr(self._registry, 'by_id', None)
        if callable(by_id):
            found = by_id(order.source)
            return found is not None and found.status != 'hold'
        return True
