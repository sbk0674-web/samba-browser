"""무신사머니 채우기(Filler) ↔ 상품권 예약 장부(voucher_reservation_budget) 연결 어댑터 — 선택, 기본 꺼짐.

운영 CLI(money_topup_fill.main)·스케줄에는 연결하지 않는다. 테스트나 사람이 직접 조립할 때만 쓴다.
결제·네트워크 호출은 이 모듈이 하지 않는다 — Filler 에 이미 들어 있는 pay/rejudge/redeem 콜백을 감쌀 뿐이다.

규칙(fail closed):
- 결제 콜백을 부르기 *전에* 장부에 70,000원 예약을 잡는다. 한도(4,000,000원)를 넘으면 결제하지 않고 '막힘'으로 돌려준다.
- 시도 하나 = 장부 예약 하나. attempt_id → reservation_id 를 같은 SQLite 파일의 시도 기록 표에 남겨
  재시작해도 그 예약에 다시 묶인다(장부 파일 = 시도 기록 파일이라 다른 장부와 섞이지 않는다).
- 결과를 모르는 이전 시도(결제 호출 중 죽음·확인불가·결제됨인데 등록 확인 전·중복 주문번호)가 하나라도 있으면
  새 결제를 시작하지 않는다. 사람이 장부에서 void 하거나 acknowledge 로 사유를 남겨야 풀린다.
- 결제됨이 확인되면 등록(redeem)을 부르기 전에 장부를 charged 로 바꾼다.
- 확인불가는 장부 unknown 으로 두고 절대 풀지 않는다(재판정이 미결제여도 unknown 유지). 자동 void 는 없다.
- 미결제로 확인된 시도도 예약은 pending 으로 한도에 남는다(해제는 사람 void 만).
- 같은 주문번호가 다시 오면 등록하지 않고 멈춘다(장부는 unknown, 시도는 미해결).
- 한 프로세스가 한 장부를 쓰는 것을 전제로 한다(미해결 확인과 시도 기록 삽입은 한 트랜잭션).
"""

from __future__ import annotations

import contextlib
import sqlite3
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from typing import Any

from samba_agent.ops import money_topup_fill as fill
from samba_agent.ops import money_voucher_buy as buy
from samba_agent.ops import money_voucher_redeem as redeem
from samba_agent.ops import voucher_reservation_budget as budget

# 시도 단계
PH_RESERVING = 'reserving'  # 시도 기록만 있고 장부 예약 전·중 — 결제 콜백은 아직 안 불렀다
PH_RESERVED = 'reserved'  # 예약됨, 결제 콜백 부르기 직전·중 — 결과 모름
PH_PAID = 'paid'  # 결제됨 확인(장부 charged), 등록 확인 전
PH_UNKNOWN = 'unknown'  # 결제 여부 모름(장부 unknown)
PH_DUPLICATE = 'duplicate'  # 이미 본 주문번호가 다시 옴(장부 unknown)
PH_REDEEM_UNCONFIRMED = 'redeem_unconfirmed'  # 결제됨, 등록 실패·확인 불충분
PH_REDEEMED = 'redeemed'  # 결제·등록·7만원 증가까지 확인
PH_NOT_PAID = 'not_paid'  # 미결제 확인(장부 예약은 그대로 한도에 남음)
PH_PREFLIGHT = 'preflight_blocked'  # 결제 시작 전 막힘(장부 예약은 그대로)
PH_CAP_REFUSED = 'cap_refused'  # 한도 초과로 예약 거절 — 결제 안 함
PH_ABANDONED = 'abandoned'  # 예약 전에 죽음 — 장부에 아무것도 없음, 결제 안 함
PH_ORPHAN = 'orphan_reserved'  # 예약 뒤 결제 콜백 전에 죽음 — 결제 안 함, 예약은 한도에 남음
PH_VOIDED = 'voided'  # 사람이 장부에서 void 함
PH_HUMAN = 'human_resolved'  # 사람이 사유를 남기고 풀어 줌(장부는 건드리지 않음)

# 다음 결제를 막는 단계
UNRESOLVED = frozenset(
    {PH_RESERVING, PH_RESERVED, PH_PAID, PH_UNKNOWN, PH_DUPLICATE, PH_REDEEM_UNCONFIRMED}
)
# 결제 콜백이 불렸을 수 있는 단계 — 장부에 예약이 반드시 있어야 한다
PAY_STARTED = frozenset(
    {
        PH_RESERVED,
        PH_PAID,
        PH_UNKNOWN,
        PH_DUPLICATE,
        PH_REDEEM_UNCONFIRMED,
        PH_REDEEMED,
        PH_NOT_PAID,
        PH_PREFLIGHT,
    }
)
# 장부가 charged 여야 하는 단계
CHARGED_PHASES = frozenset({PH_PAID, PH_REDEEM_UNCONFIRMED, PH_REDEEMED})

_SCHEMA = """
CREATE TABLE IF NOT EXISTS voucher_topup_attempts (
    attempt_id     TEXT PRIMARY KEY,
    reservation_id TEXT NOT NULL UNIQUE,
    phase          TEXT NOT NULL,
    order_no       TEXT,
    note           TEXT,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
)
"""
_INDEX = 'CREATE INDEX IF NOT EXISTS voucher_topup_attempts_order ON voucher_topup_attempts(order_no)'


class GuardError(Exception):
    """예산 장부 어댑터 오류의 기본형."""


class LedgerBindingError(GuardError):
    """시도 기록과 장부 예약이 서로 맞지 않음 — 다른 장부이거나 장부가 손상됨."""


class _Busy(Exception):
    """미해결 시도가 있어 새 시도를 시작하지 않음(내부용)."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _valid_increase(res: redeem.RedeemResult, amount: int) -> bool:
    """상품권 충전내역을 확인한다. 이전 등록 결과는 기존 잔액 기준을 적용한다."""
    if res.history_verified:
        return amount == redeem.AMOUNT_KRW
    return (
        fill.valid_balance(res.before)
        and fill.valid_balance(res.after)
        and int(res.after) - int(res.before) == amount  # type: ignore[arg-type]
    )


class GuardedPayment:
    """Filler 의 결제·재판정·등록 콜백을 예약 장부로 감싼다.

    Args:
        ledger: 이 채우기가 쓸 장부. 시도 기록 표도 같은 SQLite 파일에 만든다.
        amount_krw: 한 장 금액(기본 70,000원).
        new_attempt_id: 시도 식별자 생성기(테스트에서 바꿔 끼운다).
    """

    def __init__(
        self,
        ledger: budget.VoucherReservationLedger,
        *,
        amount_krw: int = fill.AMOUNT_KRW,
        new_attempt_id: Callable[[], str] = budget.new_attempt_id,
        busy_timeout_s: float = 30.0,
    ) -> None:
        if not isinstance(ledger, budget.VoucherReservationLedger):
            raise GuardError('장부는 VoucherReservationLedger 여야 함')
        self.ledger = ledger
        self.amount_krw = amount_krw
        self._new_attempt_id = new_attempt_id
        self._busy_timeout_s = busy_timeout_s
        self._current: str | None = None
        self._attached = False
        self._inner_pay: Callable[[bool], dict[str, Any]] | None = None
        self._inner_rejudge: Callable[[dict[str, Any]], tuple[str, str | None]] | None = None
        self._inner_link: Callable[..., redeem.RedeemResult] | None = None
        self._inner_contact: Callable[..., redeem.RedeemResult] | None = None
        with self._connect() as conn:
            conn.execute(_SCHEMA)
            conn.execute(_INDEX)
        # 재시작: 이전 실행의 시도를 장부와 맞춘다(안 맞으면 여기서 멈춘다)
        self.reconcile()

    # ───────── SQLite ─────────

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(
            self.ledger.db_path, timeout=self._busy_timeout_s, isolation_level=None
        )
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    @contextlib.contextmanager
    def _write_txn(self) -> Iterator[sqlite3.Connection]:
        with self._connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            try:
                yield conn
            except BaseException:
                conn.execute('ROLLBACK')
                raise
            else:
                conn.execute('COMMIT')

    def _set(
        self, attempt_id: str, phase: str, *, order_no: str | None = None, note: str | None = None
    ) -> None:
        with self._write_txn() as conn:
            conn.execute(
                'UPDATE voucher_topup_attempts SET phase = ?, '
                'order_no = COALESCE(?, order_no), note = COALESCE(?, note), updated_at = ? '
                'WHERE attempt_id = ?',
                (phase, order_no, note, _now_iso(), attempt_id),
            )

    def attempt(self, attempt_id: str) -> dict[str, Any] | None:
        """시도 기록 한 줄."""
        with self._connect() as conn:
            row = conn.execute(
                'SELECT * FROM voucher_topup_attempts WHERE attempt_id = ?', (attempt_id,)
            ).fetchone()
        return dict(row) if row is not None else None

    def attempts(self) -> list[dict[str, Any]]:
        """시도 기록 전체(만든 순서)."""
        with self._connect() as conn:
            rows = conn.execute(
                'SELECT * FROM voucher_topup_attempts ORDER BY created_at, rowid'
            ).fetchall()
        return [dict(r) for r in rows]

    def unresolved(self) -> list[dict[str, Any]]:
        """다음 결제를 막는 시도들."""
        return [a for a in self.attempts() if a['phase'] in UNRESOLVED]

    def _order_seen(self, order_no: str, exclude: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                'SELECT 1 FROM voucher_topup_attempts WHERE order_no = ? AND attempt_id != ?',
                (order_no, exclude),
            ).fetchone()
        return row is not None

    # ───────── 재시작 정리 ─────────

    def reconcile(self) -> None:
        """시도 기록을 장부와 맞춘다. 자동으로 예약을 풀지는 않는다.

        Raises:
            LedgerBindingError: 결제가 시작됐을 수 있는 시도의 예약이 장부에 없거나 상태가 어긋남.
        """
        for a in self.attempts():
            aid, rid, phase = a['attempt_id'], a['reservation_id'], a['phase']
            if rid != budget.reservation_id_for(aid):
                raise LedgerBindingError(f'시도 {aid} 의 예약 식별자가 장부 규칙과 다름')
            try:
                rsv: budget.Reservation | None = self.ledger.get(rid)
            except budget.UnknownReservationError:
                rsv = None
            if rsv is not None and rsv.attempt_id != aid:
                raise LedgerBindingError(f'예약 {rid} 이 다른 시도에 묶여 있음')
            if phase == PH_RESERVING:
                # 결제 콜백 전에 멈췄다 — 결제는 없었다. 예약이 남았으면 한도에 그대로 둔다
                if rsv is None:
                    self._set(aid, PH_ABANDONED, note='재시작: 예약 전에 멈춤(결제 안 함)')
                elif rsv.status == budget.STATUS_VOIDED:
                    self._set(aid, PH_VOIDED)
                else:
                    self._set(aid, PH_ORPHAN, note='재시작: 예약 뒤 결제 전에 멈춤(결제 안 함)')
                continue
            if phase not in PAY_STARTED:
                continue
            if rsv is None:
                raise LedgerBindingError(f'시도 {aid}({phase}) 의 예약이 장부에 없음 — 다른 장부?')
            if rsv.status == budget.STATUS_VOIDED:
                if phase in UNRESOLVED:
                    self._set(aid, PH_VOIDED, note=f'사람 void: {rsv.void_reason or ""}'[:200])
                continue
            if phase in CHARGED_PHASES and rsv.status != budget.STATUS_CHARGED:
                raise LedgerBindingError(f'시도 {aid}({phase}) 인데 장부는 {rsv.status}')

    def acknowledge(self, attempt_id: str, note: str) -> None:
        """사람이 확인한 미해결 시도를 푼다. 장부는 건드리지 않는다(한도에 그대로 남는다).

        Args:
            attempt_id: 미해결 시도.
            note: 확인 근거. 빈 문자열 불가.
        """
        if not isinstance(note, str) or not note.strip():
            raise ValueError('사람 확인 사유가 필요함')
        a = self.attempt(attempt_id)
        if a is None or a['phase'] not in UNRESOLVED:
            raise GuardError(f'미해결 시도가 아님: {attempt_id}')
        self._set(attempt_id, PH_HUMAN, note=f'사람 확인: {note.strip()}'[:300])

    # ───────── Filler 연결 ─────────

    def attach(self, filler: fill.Filler) -> fill.Filler:
        """Filler 의 pay/rejudge/redeem 콜백을 이 어댑터로 바꿔 끼운다(한 번만)."""
        if self._attached:
            raise GuardError('이미 Filler 에 붙어 있음')
        self._attached = True
        self._inner_pay = filler.pay
        self._inner_rejudge = filler.rejudge
        self._inner_link = filler.redeem_link_fn
        self._inner_contact = filler.redeem_fn
        filler.pay = self.pay
        # 재판정이 없던 Filler 는 그대로 없음(확인불가면 바로 멈춘다)
        filler.rejudge = self.rejudge if filler.rejudge is not None else None
        filler.redeem_link_fn = self.redeem_link
        filler.redeem_fn = self.redeem_contact
        return filler

    @staticmethod
    def _blocked(reason: str) -> dict[str, Any]:
        # Filler.classify_pay 가 '결제 시작 전 막힘'(P_BLOCKED)으로 읽는 꼴 — 그 자리에서 멈춘다
        return {
            'result': buy.R_ABORT,
            'last_step': 'preflight',
            'order_no': None,
            'reason': f'예산 장부: {reason}',
        }

    def _open_attempt(self) -> str:
        """미해결 시도가 없을 때만 새 시도 기록(reserving)을 남긴다."""
        attempt_id = self._new_attempt_id()
        rid = budget.reservation_id_for(attempt_id)
        now = _now_iso()
        placeholders = ','.join('?' for _ in UNRESOLVED)
        with self._write_txn() as conn:
            busy = conn.execute(
                f'SELECT attempt_id FROM voucher_topup_attempts WHERE phase IN ({placeholders})',
                tuple(UNRESOLVED),
            ).fetchall()
            if busy:
                raise _Busy(', '.join(r['attempt_id'] for r in busy))
            conn.execute(
                'INSERT INTO voucher_topup_attempts '
                '(attempt_id, reservation_id, phase, created_at, updated_at) VALUES (?, ?, ?, ?, ?)',
                (attempt_id, rid, PH_RESERVING, now, now),
            )
        return attempt_id

    def pay(self, force: bool) -> dict[str, Any]:
        """Filler.pay 자리 — 예약 → 결제 콜백 → 결과를 장부에 남긴다."""
        if self._inner_pay is None:
            raise GuardError('attach 전에는 결제하지 않음')
        self._current = None
        self.reconcile()
        try:
            attempt_id = self._open_attempt()
        except _Busy as e:
            return self._blocked(f'이전 시도 결과 미해결({e}) — 사람 확인 전에는 새로 결제하지 않음')
        rid = budget.reservation_id_for(attempt_id)
        try:
            self.ledger.reserve(attempt_id, self.amount_krw)
        except budget.CapExceededError as e:
            self._set(attempt_id, PH_CAP_REFUSED, note=str(e)[:200])
            return self._blocked(f'한도 초과로 예약 거절 — {e}')
        except Exception as e:  # noqa: BLE001 — 예약 여부 모름: reserving 으로 두고 다음 정리에서 장부로 판정
            return self._blocked(f'예약 오류 {type(e).__name__} — 결제하지 않음')
        self._set(attempt_id, PH_RESERVED)
        self._current = attempt_id
        try:
            ps = self._inner_pay(force)
        except Exception as e:  # noqa: BLE001 — 결제 콜백 예외 = 결제 여부 모름
            self.ledger.mark_unknown(rid)
            self._set(attempt_id, PH_UNKNOWN, note=f'결제 콜백 예외 {type(e).__name__}')
            return {
                'result': buy.R_UNKNOWN,
                'order_no': None,
                'reason': f'예산 장부: 결제 콜백 예외 {type(e).__name__} — 결과 모름',
                'guard_attempt_id': attempt_id,
            }
        if not isinstance(ps, dict):
            ps = {'result': None, 'reason': '결제 요약이 dict 가 아님'}
        return self._record_pay(attempt_id, rid, ps)

    def _record_pay(self, attempt_id: str, rid: str, ps: dict[str, Any]) -> dict[str, Any]:
        out = dict(ps)
        out['guard_attempt_id'] = attempt_id
        kind = fill.classify_pay(ps)
        if kind == fill.P_PAID:
            no = str(ps['order_no'])
            if self._order_seen(no, exclude=attempt_id):
                self.ledger.mark_unknown(rid)
                self._set(attempt_id, PH_DUPLICATE, order_no=no, note='이미 본 주문번호')
                # 등록하지 않게 '확인불가'로 바꿔 돌려준다(재판정도 이 시도는 모름으로 답한다)
                return {
                    'result': buy.R_UNKNOWN,
                    'order_no': None,
                    'reason': f'예산 장부: 주문 {no} 이 이전 시도와 같음 — 중복 영수증, 등록 안 함',
                    'guard_attempt_id': attempt_id,
                }
            # 등록 전에 결제를 한도에 확정한다
            self.ledger.mark_charged(rid)
            self._set(attempt_id, PH_PAID, order_no=no)
            return out
        if kind == fill.P_NOT_PAID:
            self._set(attempt_id, PH_NOT_PAID, note=str(ps.get('result'))[:80])
            return out
        if kind == fill.P_BLOCKED:
            self._set(attempt_id, PH_PREFLIGHT)
            return out
        self.ledger.mark_unknown(rid)
        self._set(attempt_id, PH_UNKNOWN, note=str(ps.get('result'))[:80])
        return out

    def rejudge(self, ps: dict[str, Any]) -> tuple[str, str | None]:
        """Filler.rejudge 자리 — 확인불가 시도만 다시 판정한다. 장부 unknown 은 풀지 않는다."""
        aid = self._current
        a = self.attempt(aid) if aid else None
        if a is None or a['phase'] != PH_UNKNOWN or self._inner_rejudge is None:
            return buy.R_UNKNOWN, None
        verdict, no = self._inner_rejudge(ps)
        rid = a['reservation_id']
        if verdict == buy.R_PAID and no:
            no = str(no)
            if self._order_seen(no, exclude=a['attempt_id']):
                self._set(a['attempt_id'], PH_DUPLICATE, order_no=no, note='재판정: 이미 본 주문번호')
                return buy.R_UNKNOWN, None
            self.ledger.mark_charged(rid)  # unknown → charged
            self._set(a['attempt_id'], PH_PAID, order_no=no, note='재판정: 결제됨')
            return verdict, no
        if verdict == buy.R_NOT_PAID:
            # 장부는 unknown 그대로(한도에 남는다) — 시도만 결과가 정해졌다고 적는다
            self._set(a['attempt_id'], PH_NOT_PAID, note='재판정: 미결제(장부 unknown 유지)')
            return verdict, None
        return buy.R_UNKNOWN, None

    def _redeem(self, call: Callable[[], redeem.RedeemResult], order_no: str | None) -> redeem.RedeemResult:
        aid = self._current
        a = self.attempt(aid) if aid else None
        if (
            a is None
            or a['phase'] != PH_PAID
            or (order_no is not None and str(order_no) != a['order_no'])
        ):
            return redeem.RedeemResult(
                False, redeem.R_FAIL, '예산 장부: 결제 확인된 시도와 맞지 않아 등록하지 않음'
            )
        try:
            res = call()
        except Exception as e:  # noqa: BLE001 — 등록 결과 모름: 미해결로 남기고 그대로 올린다
            self._set(a['attempt_id'], PH_REDEEM_UNCONFIRMED, note=f'등록 예외 {type(e).__name__}')
            raise
        if res.ok and _valid_increase(res, self.amount_krw):
            self._set(a['attempt_id'], PH_REDEEMED)
        else:
            self._set(
                a['attempt_id'], PH_REDEEM_UNCONFIRMED, note=f'등록 {res.result}'[:120]
            )
        return res

    def redeem_link(self, reg: Any, acc: str, order_no: str, **kw: Any) -> redeem.RedeemResult:
        """Filler.redeem_link_fn 자리."""
        inner = self._inner_link
        if inner is None:
            raise GuardError('attach 전에는 등록하지 않음')
        return self._redeem(lambda: inner(reg, acc, order_no, **kw), order_no)

    def redeem_contact(
        self, reg: Any, phone: Any, acc: str, used: set[str], **kw: Any
    ) -> redeem.RedeemResult:
        """Filler.redeem_fn 자리(연락처 방식 — 주문번호 인자가 없어 현재 시도로 묶는다)."""
        inner = self._inner_contact
        if inner is None:
            raise GuardError('attach 전에는 등록하지 않음')
        return self._redeem(lambda: inner(reg, phone, acc, used, **kw), None)


def guard_filler(
    filler: fill.Filler, ledger: budget.VoucherReservationLedger, **kw: Any
) -> GuardedPayment:
    """Filler 에 예산 장부 어댑터를 붙여 돌려준다. 운영 CLI 에서는 부르지 않는다."""
    guard = GuardedPayment(ledger, **kw)
    guard.attach(filler)
    return guard
