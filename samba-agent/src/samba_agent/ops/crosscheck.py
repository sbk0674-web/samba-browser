"""교차 검증 — 하네스가 기입한 값(장부)과 삼바웨이브에 지금 들어 있는 값을 주기적으로 대조한다.

[2026-10-01 사고] 외부 프로그램이 발주 끝난 주문 약 270건의 실구매가·주문계정을 덮어썼는데
하네스는 기입 직후 한 번만 되읽어서 몰랐다. 기입할 때 장부(ledger.sqlite)에 값을 남기고,
그 뒤로도 삼바웨이브 값이 장부와 같은지 계속 본다. 다르면 알리고, 실구매가·주문계정은 한 번 되돌린다.

    python -m samba_agent.ops.crosscheck backfill   # 하네스 로그에서 장부를 채운다
    python -m samba_agent.ops.crosscheck check      # 한 번 대조하고 다른 것을 찍는다(되돌리지 않는다)
"""

from __future__ import annotations

import glob
import json
import logging
import re
import sqlite3
import sys
import threading
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from samba_agent.ops.source_audit import SourceAudit, SourceDetail, delivery_mismatch

if TYPE_CHECKING:
    from samba_agent.wave.client import WaveClient, WaveOrder

_log = logging.getLogger(__name__)

# 실구매가가 이만큼 넘게 다르면 덮어쓴 것으로 본다(적립 확정 같은 몇백 원 보정은 사람이 한 것 — 건드리지 않는다)
COST_GAP_MIN_WON = 1000
COST_GAP_RATE = 0.03
# 취소·반품으로 원가를 지운 주문은 장부와 달라도 정상이다
_VOID_STATES = {
    'cancelled', 'cancel_requested', 'cancelling', 'returned', 'returning', 'return_requested',
    'exchange_requested', 'exchanging', 'exchanged',
}  # fmt: skip
DEFAULT_DAYS = 14
# 발송 전 상태 — 이때만 소싱처 주문이 취소됐는지 본다
_BEFORE_SHIP_STATES = {'wait_ship', 'preparing'}
# 소싱처 주문 상세로 상태를 읽을 수 있는 곳(상태 글자가 확인된 스크립트만)
SOURCE_CHECK_SITES = {'MUSINSA'}
SOURCE_CHECKS_PER_CYCLE = 3
SOURCE_RECHECK_HOURS = 6
# 주문접수로 이만큼 넘게 남으면 방치로 보고 알린다
STALE_PENDING_HOURS = 6
# 하네스 시작 직후엔 자동 취소중 처리가 한 바퀴 돌 시간을 준다(재시작 때 쌓인 주문이 한꺼번에 보고되던 문제)
STALE_STARTUP_GRACE_MIN = 20
# 로그에서 되살린 줄의 restored_at 표시 — 자동으로 되돌리지 않는다
BACKFILLED = 'backfill'
DEFAULT_INTERVAL_S = 600.0


@dataclass(frozen=True)
class LedgerRow:
    """하네스가 기입한 주문 한 줄."""

    order_no: str
    source_order_no: str
    cost: float
    shipping_fee: float
    account: str
    site: str
    recorded_at: str
    state: str = 'ok'
    restored_at: str | None = None
    source_checked_at: str | None = None
    # 삼바웨이브 행 id(ord_…) — 같은 주문번호의 다른 행과 구분해 조회·되돌린다. 옛 줄은 빈 문자열
    wave_id: str = ''

    @property
    def wave_key(self) -> str:
        return self.wave_id or self.order_no


@dataclass(frozen=True)
class Finding:
    """장부와 다른 값 하나."""

    order_no: str
    field: str  # 'source_order_no' | 'cost' | 'account' | 'margin'
    ledger: str
    actual: str

    def line(self) -> str:
        label = {
            'source_order_no': '소싱주문번호',
            'cost': '실구매가',
            'account': '주문계정',
            'margin': '역마진',
        }[self.field]
        return f'{self.order_no} {label}: 하네스 기입 {self.ledger} → 지금 {self.actual}'


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec='seconds')


def _login_id(value: str | None) -> str:
    return (value or '').strip().split('@')[0].lower()


class Ledger:
    """하네스 기입 장부(sqlite). 연결은 부를 때마다 열고 닫는다 — 기록·점검 스레드가 따로 쓴다."""

    def __init__(self, path: Path | str) -> None:
        self._path = str(path)
        with closing(self._open()) as db, db:
            db.execute(
                'CREATE TABLE IF NOT EXISTS ledger('
                'order_no TEXT NOT NULL, source_order_no TEXT NOT NULL, cost REAL NOT NULL, '
                'shipping_fee REAL NOT NULL DEFAULT 0, account TEXT NOT NULL DEFAULT "", '
                'site TEXT NOT NULL DEFAULT "", recorded_at TEXT NOT NULL, '
                'state TEXT NOT NULL DEFAULT "ok", restored_at TEXT, '
                'PRIMARY KEY(order_no, source_order_no))'
            )
            cols = {r[1] for r in db.execute('PRAGMA table_info(ledger)')}
            if 'source_checked_at' not in cols:
                db.execute('ALTER TABLE ledger ADD COLUMN source_checked_at TEXT')
            if 'wave_id' not in cols:
                db.execute('ALTER TABLE ledger ADD COLUMN wave_id TEXT NOT NULL DEFAULT ""')

    def _open(self) -> sqlite3.Connection:
        db = sqlite3.connect(self._path, timeout=20)
        db.row_factory = sqlite3.Row
        return db

    def put(
        self,
        order_no: str,
        source_order_no: str,
        cost: float,
        shipping_fee: float = 0,
        account: str = '',
        site: str = '',
        recorded_at: str | None = None,
        *,
        trusted: bool = True,
        wave_id: str = '',
    ) -> None:
        """기입한 값을 남긴다. 같은 주문·소싱번호를 다시 적으면 새 값으로 바꾼다(재기입).

        ``trusted=False`` 는 로그에서 되살린 줄 — 다르면 알리기만 하고 되돌리지는 않는다(로그 짝짓기가 틀릴 수 있다).
        """
        with self._open() as db:
            db.execute(
                'INSERT INTO ledger(order_no, source_order_no, cost, shipping_fee, account, site, recorded_at, restored_at, wave_id) '
                'VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(order_no, source_order_no) DO UPDATE SET '
                'cost=excluded.cost, shipping_fee=excluded.shipping_fee, account=excluded.account, '
                'site=excluded.site, recorded_at=excluded.recorded_at, state="ok", restored_at=excluded.restored_at, '
                'wave_id=CASE WHEN excluded.wave_id <> \'\' THEN excluded.wave_id ELSE ledger.wave_id END',
                (
                    order_no,
                    source_order_no,
                    float(cost),
                    float(shipping_fee),
                    account,
                    site,
                    recorded_at or _now(),
                    None if trusted else BACKFILLED,
                    wave_id,
                ),
            )

    def recent(self, days: int = DEFAULT_DAYS) -> list[LedgerRow]:
        """최근 기입 중 아직 살아 있는 줄(주문마다 가장 나중 것). 취소·원복으로 끝난 줄은 뺀다."""
        since = (datetime.now(UTC) - timedelta(days=days)).isoformat(timespec='seconds')
        with self._open() as db:
            rows = db.execute(
                'SELECT * FROM ledger WHERE recorded_at >= ? ORDER BY recorded_at', (since,)
            ).fetchall()
        latest: dict[str, LedgerRow] = {}
        for r in rows:
            row = LedgerRow(**dict(r))
            latest[row.wave_key] = row
        return [r for r in latest.values() if r.state == 'ok']

    def mark(self, row: LedgerRow, state: str) -> None:
        with self._open() as db:
            db.execute(
                'UPDATE ledger SET state=? WHERE order_no=? AND source_order_no=?',
                (state, row.order_no, row.source_order_no),
            )

    def mark_source_checked(self, row: LedgerRow) -> None:
        with self._open() as db:
            db.execute(
                'UPDATE ledger SET source_checked_at=? WHERE order_no=? AND source_order_no=?',
                (_now(), row.order_no, row.source_order_no),
            )

    def mark_restored(self, row: LedgerRow) -> None:
        with self._open() as db:
            db.execute(
                'UPDATE ledger SET restored_at=? WHERE order_no=? AND source_order_no=?',
                (_now(), row.order_no, row.source_order_no),
            )


_default: Ledger | None = None
_default_lock = threading.Lock()


def configure(path: Path | str) -> Ledger:
    """기록 에이전트가 쓸 장부를 정한다(하네스 시작 때 한 번)."""
    global _default
    with _default_lock:
        _default = Ledger(path)
        return _default


def check_review_ledger(path: Path, order_no: str, wave_id: str, *,
                        receipt: LedgerRow | None = None, save: bool = False) -> None:
    """실결제는 빈 장부 행부터 시작한다. 기입 뒤에는 처음 확인한 값만 한 번 남긴다."""
    with _default_lock:
        if not _default or not order_no or not wave_id or not Path(_default._path).samefile(path):
            raise ValueError('교차검증 장부 미연결')
        if save and receipt is None:
            raise ValueError('영수증 없이 장부를 기록할 수 없음')
        if receipt is not None and (
            receipt.order_no != order_no or receipt.wave_id != wave_id or not receipt.source_order_no
            or not receipt.account or not receipt.site or receipt.cost <= 0 or receipt.shipping_fee < 0
        ):
            raise ValueError('교차검증 기입 근거 불일치')
        # 없는 파일을 새로 만들거나 기존 행을 덮어쓰지 않는다.
        uri = path.resolve(strict=True).as_uri() + '?mode=rw'
        with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db:
            db.row_factory = sqlite3.Row

            def read():
                return db.execute(
                    "SELECT * FROM ledger WHERE wave_id=? OR order_no=? "
                    "OR (source_order_no=? AND upper(site)=upper(?))",
                    (wave_id, order_no, receipt.source_order_no if receipt else '',
                     receipt.site if receipt else ''),
                ).fetchall()

            def verify(rows):
                if len(rows) != 1 or receipt is None or any(
                    rows[0][field] != getattr(receipt, field) for field in (
                        'wave_id', 'order_no', 'source_order_no', 'account', 'site', 'cost', 'shipping_fee', 'state'
                    )
                ) or rows[0]['restored_at'] is not None:
                    raise ValueError('교차검증 장부에 이미 있거나 다른 기록')

            with db:
                db.execute('BEGIN IMMEDIATE')
                rows = read()
                if rows:
                    verify(rows)
                elif save and receipt is not None:
                    db.execute(
                        'INSERT INTO ledger(order_no,source_order_no,cost,shipping_fee,account,site,recorded_at,wave_id) '
                        'VALUES (?,?,?,?,?,?,?,?)',
                        (order_no, receipt.source_order_no, receipt.cost, receipt.shipping_fee,
                         receipt.account, receipt.site, _now(), wave_id),
                    )
                    verify(read())
            if save:
                verify(read())


def note_recorded(
    order_no: str,
    source_order_no: str,
    cost: float,
    shipping_fee: float,
    account: str,
    site: str,
    *,
    wave_id: str = '',
) -> None:
    """기입이 끝난 값을 장부에 남긴다. 장부가 없거나 쓰기에 실패해도 주문 진행은 막지 않는다."""
    if _default is None or not order_no or not source_order_no:
        return
    try:
        _default.put(order_no, source_order_no, cost, shipping_fee, account, site, wave_id=wave_id)
    except sqlite3.Error:
        _log.exception('교차 검증 장부 기록 실패: %s', order_no)


def is_void(order: WaveOrder) -> bool:
    """취소·반품·원복으로 이행 기록이 지워진 주문인가(장부와 달라도 정상)."""
    status = (order.status or '').strip().lower()
    if status in _VOID_STATES:
        return True
    return not (order.sourcing_order_number or '').strip() and not float(order.cost or 0)


def compare(row: LedgerRow, order: WaveOrder) -> list[Finding]:
    """장부 한 줄과 삼바웨이브 주문을 대조한다. 같으면 빈 목록."""
    found: list[Finding] = []
    actual_no = (order.sourcing_order_number or '').strip()
    if actual_no != row.source_order_no:
        found.append(
            Finding(row.order_no, 'source_order_no', row.source_order_no, actual_no or '(빈칸)')
        )
        return found  # 다른 구매 기록이다 — 값 대조는 뜻이 없다
    actual_cost = float(order.cost or 0)
    if abs(actual_cost - row.cost) > max(COST_GAP_MIN_WON, row.cost * COST_GAP_RATE):
        found.append(Finding(row.order_no, 'cost', f'{row.cost:,.0f}원', f'{actual_cost:,.0f}원'))
    actual_account = _login_id(order.sourcing_account_username)
    if row.account and actual_account and actual_account != _login_id(row.account):
        found.append(
            Finding(row.order_no, 'account', row.account, order.sourcing_account_username or '')
        )
    found.extend(margin_findings(row, order))
    return found


def margin_findings(row: LedgerRow, order: WaveOrder) -> list[Finding]:
    """산 값이 정산금보다 큰 역마진 구매를 잡는다 — 값이 장부와 같아도 한다.

    장부와 삼바웨이브가 같은 값이어도 그 값이 틀리면(구매창 가격 ¥674 를 믿고 실결제 ¥1090 을 낸 득물 건, 2026-10-08)
    기존 대조는 통과했다. 정산금(revenue)보다 원가+배송비가 크면 알린다. 자동으로 되돌리지 않는다 — 사람이 본다.
    """
    # 포이즌 판매는 부가세 환급이 따로 들어온다 — 원가+배송이 정산금보다 조금 커도 손해가 아니다(사용자 2026-11-04)
    if str(getattr(order, 'seller', '') or '').lower().startswith('poison'):
        return []
    revenue = float(getattr(order, 'revenue', 0) or 0)
    if revenue <= 0:
        return []
    total = float(order.cost or 0) + float(order.shipping_fee or 0)
    if total <= revenue:
        return []
    return [
        Finding(
            row.order_no,
            'margin',
            f'정산 {revenue:,.0f}원',
            f'원가+배송 {total:,.0f}원(손실 {total - revenue:,.0f}원)',
        )
    ]


_KST = timezone(timedelta(hours=9))


def _date_only(when: datetime) -> bool:
    """결제 시각이 날짜만 들어온 값인가 — 한국 시각 0시 0분으로 찍혀 있다(플레이오토 주문).

    초는 보지 않는다 — KT알파 주문은 0시 0분 1초로 들어온다(실기 2026-10-02: 방금 수집된 주문이 '17시간째').
    """
    kst = when.astimezone(_KST)
    return (kst.hour, kst.minute) == (0, 0)


class CrossChecker:
    """장부의 최근 기입을 삼바웨이브와 대조하고, 다른 값을 알리고 한 번 되돌린다."""

    def __init__(
        self,
        ledger: Ledger,
        wave: WaveClient,
        alert: Callable[[str], object] | None = None,
        *,
        restore: bool = True,
        days: int = DEFAULT_DAYS,
        source_status: Callable[[LedgerRow], str | None] | None = None,
        idle: Callable[[], bool] | None = None,
        source_audit: SourceAudit | None = None,
        source_detail: Callable[[LedgerRow], SourceDetail | None] | None = None,
    ) -> None:
        self._ledger = ledger
        self._wave = wave
        self._alert = alert
        self._restore = restore
        self._days = days
        # 소싱처 주문 상세의 상태 글자를 읽는 함수(브라우저를 쓴다) — 주문 작업이 없을 때만 부른다
        self._source_status = source_status
        self._idle = idle
        # 소싱처 주문 내역 ↔ 삼바 기록 대조(삼바에 없는 소싱 주문 = 중복 구매 의심)
        self._source_audit = source_audit
        # 소싱처 주문 상세(상태·받는 곳)를 읽는 함수 — 있으면 source_status 대신 쓰고 받는 곳도 대조한다
        self._source_detail = source_detail
        self._told: set[tuple[str, str, str]] = set()
        # 결제 시각이 날짜만 들어오는 주문(플레이오토)을 처음 본 시각 — 경과 시간을 여기서부터 잰다
        self._first_seen: dict[str, datetime] = {}
        self._started_at = datetime.now(UTC)

    def run_once(self) -> list[Finding]:
        from samba_agent.wave.client import WaveError

        all_found: list[Finding] = []
        fixed: list[str] = []
        before_ship: list[LedgerRow] = []
        kinds: dict[str, tuple[str, ...]] = {}
        for row in self._ledger.recent(self._days):
            try:
                order = self._wave.get_order(
                    row.wave_key, sourcing_order_number=row.source_order_no
                )
            except WaveError as e:
                _log.debug('교차 검증: %s 조회 실패 — 다음 주기에 다시 본다: %s', row.order_no, e)
                continue
            if is_void(order):
                self._ledger.mark(row, 'voided')
                continue
            if (order.status or '').strip().lower() in _BEFORE_SHIP_STATES:
                before_ship.append(row)
                kinds[row.order_no] = order.flags
            found = compare(row, order)
            if not found:
                continue
            all_found.extend(found)
            # 역마진은 알리기만 한다 — 장부 값으로 되돌릴 일이 아니다
            restorable = [f for f in found if f.field != 'margin']
            if (
                restorable
                and self._restore
                and row.restored_at is None
                and self._restore_row(row, order, restorable)
            ):
                fixed.append(row.order_no)
        fresh = [f for f in all_found if (f.order_no, f.field, f.actual) not in self._told]
        if fresh:
            self._told.update((f.order_no, f.field, f.actual) for f in fresh)
            lines = [
                f.line() + (' — 하네스 기입 값으로 되돌림' if f.order_no in fixed else '')
                for f in fresh
            ]
            text = (
                f'⚠ [교차 검증] 하네스 기입과 삼바웨이브 값이 다르다 {len(fresh)}건\n'
                + '\n'.join(lines[:30])
            )
            _log.warning(text)
            if self._alert is not None:
                try:
                    self._alert(text)
                except Exception:  # noqa: BLE001 — 알림 실패가 점검을 멈추게 하지 않는다
                    _log.exception('교차 검증 알림 실패')
        self._check_sources(before_ship, kinds)
        self._check_stale_pending()
        if self._source_audit is not None and (self._idle is None or self._idle()):
            try:
                self._source_audit.run_once(self._idle)
            except Exception:  # noqa: BLE001 — 대조 실패가 다른 점검을 멈추게 하지 않는다
                _log.exception('교차 검증: 소싱처 주문 대조 실패')
        return all_found

    def _check_stale_pending(self) -> None:
        """주문접수로 오래 남은 주문을 알린다 — 소싱처를 못 찾아 수집에도 안 잡힌 채 방치되는 주문이 있었다.

        실기 2026-10-02: KT알파 10/1 주문이 소싱처 미등록으로 하루 넘게 주문접수에 남아 취소 판단이 빠졌다.
        이행하거나 근거를 남겨 취소중으로 넘겨야 한다(마켓별 절차는 사람이 잇는다). 주문마다 하루에 한 번만 알린다.
        """
        from samba_agent.wave.client import WaveError

        if datetime.now(UTC) - self._started_at < timedelta(minutes=STALE_STARTUP_GRACE_MIN):
            return
        try:
            pending = self._wave.pending_orders(days=7)
        except WaveError:
            return
        now = datetime.now(UTC)
        today = now.date().isoformat()
        old: list[str] = []
        for order in pending:
            if (order.status or 'pending').strip().lower() != 'pending' or order.paid_at is None:
                continue
            paid = order.paid_at if order.paid_at.tzinfo else order.paid_at.replace(tzinfo=UTC)
            if _date_only(paid):
                # 날짜만 있는 결제 시각(그날 0시)으로 재면 방금 들어온 주문도 '13시간째'가 된다(실기 2026-10-02 GS이숍)
                paid = max(paid, self._first_seen.setdefault(order.order_number, now))
            hours = (now - paid).total_seconds() / 3600
            if hours < STALE_PENDING_HOURS or (order.order_number, 'stale', today) in self._told:
                continue
            self._told.add((order.order_number, 'stale', today))
            source = (order.source_site or '').strip() or '소싱처 미등록'
            old.append(
                f'{order.order_number} ({order.seller or "-"} · {source} · {hours:.0f}시간째)'
            )
        if not old:
            return
        text = (
            f'⚠ [교차 검증] 주문접수로 {STALE_PENDING_HOURS}시간 넘게 남은 주문 {len(old)}건 — 이행하거나 근거를 남겨 취소중으로 넘겨야 한다\n'
            + '\n'.join(old[:30])
        )
        _log.warning(text)
        if self._alert is not None:
            try:
                self._alert(text)
            except Exception:  # noqa: BLE001 — 알림 실패가 점검을 멈추게 하지 않는다
                _log.exception('교차 검증 알림 실패')

    def _check_sources(
        self, rows: list[LedgerRow], kinds: dict[str, tuple[str, ...]] | None = None
    ) -> None:
        """아직 발송 전인 이행 주문의 소싱처 주문이 취소됐는지 본다(한 주기에 몇 건씩, 주문 작업이 없을 때만).

        소싱처에서 취소됐는데 삼바웨이브에는 이행으로 남으면 고객 주문이 방치된다(실기 2026-10-01 비니·나이키).
        """
        if self._source_status is None and self._source_detail is None:
            return
        since = (datetime.now(UTC) - timedelta(hours=SOURCE_RECHECK_HOURS)).isoformat(
            timespec='seconds'
        )
        due = [
            r for r in rows if r.site in SOURCE_CHECK_SITES and (r.source_checked_at or '') < since
        ]
        for row in due[:SOURCE_CHECKS_PER_CYCLE]:
            if self._idle is not None and not self._idle():
                return
            try:
                if self._source_detail is not None:
                    detail = self._source_detail(row)
                    status = detail.status if detail is not None else None
                else:
                    detail = None
                    status = self._source_status(row) if self._source_status is not None else None
            except Exception:  # noqa: BLE001 — 한 건 실패로 점검을 멈추지 않는다
                _log.exception('교차 검증: %s 소싱처 상태 확인 실패', row.order_no)
                continue
            if status is None:
                continue  # 못 읽었다 — 다음 주기에 다시 본다
            self._ledger.mark_source_checked(row)
            # 받는 곳이 기록(직배·까대기)과 다른가 — 직배인데 사무실로 가면 고객이 못 받는다(실기 2026-09-30 롯데온)
            wrong = (
                delivery_mismatch((kinds or {}).get(row.order_no, ()), detail.to_office)
                if detail
                else None
            )
            if wrong and '취소' not in status:
                text = (
                    f'⚠ [교차 검증] 받는 곳이 기록과 다르다 — {row.order_no} ({row.site} {row.source_order_no}): {wrong}. '
                    '출고 전이면 소싱처에서 배송지를 고치거나 취소 후 다시 산다'
                )
                _log.warning(text)
                if self._alert is not None:
                    try:
                        self._alert(text)
                    except Exception:  # noqa: BLE001 — 알림 실패가 점검을 멈추게 하지 않는다
                        _log.exception('교차 검증 알림 실패')
            if '취소' in status and '요청' not in status:
                text = (
                    f'⚠ [교차 검증] 소싱처 주문이 취소됐는데 삼바웨이브는 이행 상태다 — {row.order_no} '
                    f'({row.site} {row.source_order_no}, 상태 "{status}"). 기록을 주문접수로 되돌리고 다시 사야 한다'
                )
                _log.warning(text)
                if self._alert is not None:
                    try:
                        self._alert(text)
                    except Exception:  # noqa: BLE001 — 알림 실패가 점검을 멈추게 하지 않는다
                        _log.exception('교차 검증 알림 실패')

    def _restore_row(self, row: LedgerRow, order: WaveOrder, found: list[Finding]) -> bool:
        """실구매가·주문계정을 장부 값으로 한 번 되돌린다. 소싱주문번호가 다르면 손대지 않는다(재구매·사람 수정)."""
        from samba_agent.wave.client import WaveError

        if any(f.field == 'source_order_no' for f in found):
            return False
        account_id = (
            self._wave.sourcing_account_id(row.site, row.account)
            if row.site and row.account
            else None
        )
        try:
            self._wave.record_sourcing(
                row.wave_key,
                sourcing_order_number=row.source_order_no,
                cost=row.cost,
                # 배송비는 사람이 바꾸는 값(반품비·까대기)이라 지금 값을 지킨다
                shipping_fee=float(order.shipping_fee or 0),
                sourcing_account_id=account_id,
            )
        except WaveError:
            _log.exception('교차 검증: %s 되돌리기 실패', row.order_no)
            return False
        self._ledger.mark_restored(row)
        return True

    def run_forever(
        self, should_stop: Callable[[], bool], interval_s: float = DEFAULT_INTERVAL_S
    ) -> None:
        import time

        while not should_stop():
            try:
                self.run_once()
            except Exception:  # noqa: BLE001 — 점검 고리는 죽지 않는다
                _log.exception('교차 검증 주기 실패')
            waited = 0.0
            while waited < interval_s and not should_stop():
                time.sleep(2.0)
                waited += 2.0


# ── 로그에서 장부 채우기 ──────────────────────────────────────────────────────────────────

_SITE_OF_BUYER = {
    'musinsa': 'MUSINSA', 'cm29': '29CM', 'lotteon': 'LOTTEON', 'abc': 'ABCmart', 'ssg': 'SSG',
    'fashionplus': 'FashionPlus', 'shoemaker': 'SHOEMAKER', 'hmall': 'TheHyundai', 'gsshop': 'GSShop',
}  # fmt: skip


def _buyer_of(source_order_no: str) -> str | None:
    """소싱주문번호 모양으로 산 사이트를 가린다(교차 비교로 계정 선택 줄이 여러 사이트 것일 때)."""
    if source_order_no.startswith('ORD'):
        return 'cm29'
    if re.fullmatch(r'\d{18}', source_order_no):
        return 'musinsa'
    if re.fullmatch(r'\d{16}', source_order_no):
        return 'lotteon'
    return None


def backfill(ledger: Ledger, log_dir: Path) -> int:
    """하네스 로그의 기입(PUT …/sourcing 200 + [기입 확인])을 장부에 넣는다. 넣은 줄 수를 준다."""
    count = 0
    for path in sorted(glob.glob(str(log_dir / 'harness-2*.log'))):
        m = re.search(r'harness-(\d{4})(\d{2})(\d{2})-', path)
        if not m:
            continue
        day = '-'.join(m.groups())
        accounts: dict[str, str] = {}
        last_buyer = ''
        last_put: str | None = None
        with open(path, encoding='utf-8', errors='replace') as f:
            for line in f:
                hit = re.search(r'buyer\.(\w+) 근거 \[계정 선택\] (\S+)', line)
                if hit:
                    last_buyer = hit.group(1)
                    accounts[last_buyer] = hit.group(2)
                    continue
                hit = re.search(r'PUT \S+/orders/([^/\s]+)/sourcing "HTTP/1.1 200', line)
                if hit:
                    last_put = hit.group(1).replace('%20', ' ')
                    continue
                if '[기입 확인]' in line and last_put:
                    try:
                        values = json.loads(line.split('[기입 확인]')[1])
                    except ValueError:
                        continue
                    no = str(values.get('source_order_no') or '')
                    if no:
                        buyer = _buyer_of(no) or last_buyer
                        # 로그 시각은 한국 시각이다
                        at = datetime.fromisoformat(f'{day}T{line[:8]}+09:00').astimezone(UTC)
                        account = accounts.get(buyer, '')
                        ledger.put(
                            last_put, no, float(values.get('real_price') or 0),
                            float(values.get('shipping_fee') or 0),
                            '' if '*' in account else account,  # 로그에서 가려진 아이디는 모르는 값이다
                            _SITE_OF_BUYER.get(buyer, ''), at.isoformat(timespec='seconds'), trusted=False,
                        )  # fmt: skip
                        count += 1
                    last_put = None
                    accounts = {}
    return count


def main(argv: list[str] | None = None) -> int:
    from samba_agent.settings import load_settings
    from samba_agent.wave.client import WaveClient

    args = list(sys.argv[1:] if argv is None else argv)
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    settings = load_settings()
    ledger = Ledger(settings.root / 'ledger.sqlite')
    cmd = args[0] if args else 'check'
    if cmd == 'backfill':
        print(f'장부에 {backfill(ledger, settings.root / "logs")}줄 넣음')
        return 0
    if cmd in ('check', 'fix'):
        if not (settings.wave_internal_token and settings.wave_tenant_id):
            print('삼바웨이브 설정이 없다')
            return 2
        wave = WaveClient(
            settings.wave_url,
            settings.wave_internal_token.get_secret_value(),
            settings.wave_tenant_id,
        )
        found = CrossChecker(ledger, wave, restore=cmd == 'fix').run_once()
        for f in found:
            print(f.line())
        print(f'장부 {len(ledger.recent())}건 중 다른 값 {len(found)}개')
        return 1 if found else 0
    print(__doc__)
    return 2


if __name__ == '__main__':
    raise SystemExit(main())
