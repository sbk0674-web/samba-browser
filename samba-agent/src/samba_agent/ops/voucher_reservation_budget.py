"""상품권 결제 예약 장부 — 결제를 시도하기 전에 한도를 원자적으로 잡아 둔다.

오프라인 SQLite 장부만 다룬다. 실제 결제·스케줄러·네트워크 호출은 하지 않는다.

규칙:
- 합산 한도는 4,000,000원 고정, 금액 단위는 70,000원(단위의 정수배만 허용).
- 결제를 시도하기 *전에* ``reserve`` 로 예약을 잡는다. 한도를 넘으면 거절하고
  트랜잭션을 되돌려 장부에 아무것도 남기지 않는다.
- pending·unknown·charged 는 모두 한도에 계속 잡힌다. 프로세스가 다시 떠도 그대로다.
- 같은 attempt_id 로 두 번 예약하면 거절한다(중복 결제 방지).
- 시간 경과 등으로 자동 해제하지 않는다. 해제는 사람이 사유를 남기는 ``void`` 로만 한다.
"""

from __future__ import annotations

import contextlib
import hashlib
import re
import sqlite3
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

CAP_KRW = 4_000_000
UNIT_KRW = 70_000

STATUS_PENDING = 'pending'
STATUS_UNKNOWN = 'unknown'
STATUS_CHARGED = 'charged'
STATUS_VOIDED = 'voided'

# 한도에 계속 잡히는 상태 — 결제 여부가 불명(unknown)이어도 빼지 않는다
COUNTED_STATUSES = (STATUS_PENDING, STATUS_UNKNOWN, STATUS_CHARGED)

# 허용 전이 — charged·voided 는 끝 상태
_TRANSITIONS: dict[str, frozenset[str]] = {
    STATUS_PENDING: frozenset({STATUS_UNKNOWN, STATUS_CHARGED, STATUS_VOIDED}),
    STATUS_UNKNOWN: frozenset({STATUS_CHARGED, STATUS_VOIDED}),
    STATUS_CHARGED: frozenset(),
    STATUS_VOIDED: frozenset(),
}

_ATTEMPT_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$')

_SCHEMA = """
CREATE TABLE IF NOT EXISTS voucher_reservations (
    reservation_id TEXT PRIMARY KEY,
    attempt_id     TEXT NOT NULL UNIQUE,
    amount_krw     INTEGER NOT NULL CHECK (amount_krw > 0 AND amount_krw % 70000 = 0),
    status         TEXT NOT NULL CHECK (status IN ('pending', 'unknown', 'charged', 'voided')),
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    void_reason    TEXT
)
"""


class ReservationError(Exception):
    """예약 장부 오류의 기본형."""


class CapExceededError(ReservationError):
    """합산 한도를 넘는 예약 요청."""


class DuplicateAttemptError(ReservationError):
    """이미 예약된 attempt_id 로 다시 예약하려 함."""


class InvalidAmountError(ReservationError, ValueError):
    """0 이하이거나 70,000원 단위가 아닌 금액."""


class InvalidAttemptIdError(ReservationError, ValueError):
    """형식이 맞지 않는 attempt_id."""


class UnknownReservationError(ReservationError, KeyError):
    """장부에 없는 reservation_id."""


class InvalidTransitionError(ReservationError):
    """허용되지 않는 상태 전이."""


@dataclass(frozen=True)
class Reservation:
    """장부의 예약 한 줄."""

    reservation_id: str
    attempt_id: str
    amount_krw: int
    status: str
    created_at: str
    updated_at: str
    void_reason: str | None = None

    @property
    def counted(self) -> bool:
        """한도에 잡히는 상태인지."""
        return self.status in COUNTED_STATUSES


def new_attempt_id() -> str:
    """새 시도 식별자를 만든다. 호출자는 이 값을 결제 시도 내내 그대로 써야 한다."""
    return f'att_{uuid.uuid4().hex}'


def reservation_id_for(attempt_id: str) -> str:
    """attempt_id 에서 항상 같은 reservation_id 를 만든다(재시작해도 동일).

    Args:
        attempt_id: 검증된 시도 식별자.

    Returns:
        ``rsv_`` 로 시작하는 고정 식별자.
    """
    digest = hashlib.sha256(attempt_id.encode('utf-8')).hexdigest()
    return f'rsv_{digest[:32]}'


def _validate_attempt_id(attempt_id: str) -> None:
    if not isinstance(attempt_id, str) or not _ATTEMPT_ID_RE.match(attempt_id):
        raise InvalidAttemptIdError(f'attempt_id 형식 오류: {attempt_id!r}')


def _validate_amount(amount_krw: int) -> None:
    # bool 은 int 의 하위형이라 따로 막는다
    if isinstance(amount_krw, bool) or not isinstance(amount_krw, int):
        raise InvalidAmountError(f'금액은 정수여야 함: {amount_krw!r}')
    if amount_krw <= 0 or amount_krw % UNIT_KRW != 0:
        raise InvalidAmountError(f'금액은 {UNIT_KRW}원 단위의 양수여야 함: {amount_krw}')


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _row_to_reservation(row: sqlite3.Row) -> Reservation:
    return Reservation(
        reservation_id=row['reservation_id'],
        attempt_id=row['attempt_id'],
        amount_krw=row['amount_krw'],
        status=row['status'],
        created_at=row['created_at'],
        updated_at=row['updated_at'],
        void_reason=row['void_reason'],
    )


class VoucherReservationLedger:
    """상품권 결제 예약 장부(SQLite 파일 하나).

    연산마다 연결을 새로 열고 닫으므로 스레드·프로세스 여럿이 같은 파일을 써도 된다.
    한도 판단과 삽입은 ``BEGIN IMMEDIATE`` 트랜잭션 안에서 함께 일어난다.
    """

    def __init__(self, db_path: str | Path, *, busy_timeout_s: float = 30.0) -> None:
        self._db_path = Path(db_path)
        self._busy_timeout_s = busy_timeout_s
        with self._connect() as conn:
            conn.execute(_SCHEMA)

    @property
    def db_path(self) -> Path:
        return self._db_path

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        # isolation_level=None: 트랜잭션은 직접 BEGIN/COMMIT/ROLLBACK 으로 다룬다
        conn = sqlite3.connect(
            self._db_path, timeout=self._busy_timeout_s, isolation_level=None
        )
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    @contextlib.contextmanager
    def _write_txn(self) -> Iterator[sqlite3.Connection]:
        """쓰기 잠금을 먼저 잡는 트랜잭션. 예외가 나면 전부 되돌린다."""
        with self._connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            try:
                yield conn
            except BaseException:
                conn.execute('ROLLBACK')
                raise
            else:
                conn.execute('COMMIT')

    @staticmethod
    def _counted_total(conn: sqlite3.Connection) -> int:
        placeholders = ','.join('?' for _ in COUNTED_STATUSES)
        row = conn.execute(
            f'SELECT COALESCE(SUM(amount_krw), 0) FROM voucher_reservations '
            f'WHERE status IN ({placeholders})',
            COUNTED_STATUSES,
        ).fetchone()
        return int(row[0])

    def reserve(self, attempt_id: str, amount_krw: int = UNIT_KRW) -> Reservation:
        """결제 시도 전에 한도를 예약한다.

        Args:
            attempt_id: 이 결제 시도의 고정 식별자(``new_attempt_id`` 권장).
            amount_krw: 예약 금액. 70,000원 단위의 양수.

        Returns:
            pending 상태로 저장된 예약.

        Raises:
            InvalidAttemptIdError: attempt_id 형식 오류.
            InvalidAmountError: 금액 단위 오류.
            DuplicateAttemptError: 같은 attempt_id 가 이미 있음(상태 무관).
            CapExceededError: 예약하면 합산 한도를 넘음.
        """
        _validate_attempt_id(attempt_id)
        _validate_amount(amount_krw)
        reservation_id = reservation_id_for(attempt_id)
        now = _now_iso()
        with self._write_txn() as conn:
            dup = conn.execute(
                'SELECT 1 FROM voucher_reservations WHERE attempt_id = ? OR reservation_id = ?',
                (attempt_id, reservation_id),
            ).fetchone()
            if dup is not None:
                raise DuplicateAttemptError(f'이미 예약된 시도: {attempt_id}')
            total = self._counted_total(conn)
            if total + amount_krw > CAP_KRW:
                raise CapExceededError(
                    f'한도 초과: 잡힌 금액 {total} + 요청 {amount_krw} > 한도 {CAP_KRW}'
                )
            conn.execute(
                'INSERT INTO voucher_reservations '
                '(reservation_id, attempt_id, amount_krw, status, created_at, updated_at) '
                'VALUES (?, ?, ?, ?, ?, ?)',
                (reservation_id, attempt_id, amount_krw, STATUS_PENDING, now, now),
            )
        return Reservation(
            reservation_id=reservation_id,
            attempt_id=attempt_id,
            amount_krw=amount_krw,
            status=STATUS_PENDING,
            created_at=now,
            updated_at=now,
        )

    def _transition(
        self, reservation_id: str, new_status: str, *, void_reason: str | None = None
    ) -> Reservation:
        with self._write_txn() as conn:
            row = conn.execute(
                'SELECT * FROM voucher_reservations WHERE reservation_id = ?',
                (reservation_id,),
            ).fetchone()
            if row is None:
                raise UnknownReservationError(reservation_id)
            current = row['status']
            if new_status not in _TRANSITIONS[current]:
                raise InvalidTransitionError(f'{current} → {new_status} 전이 불가: {reservation_id}')
            now = _now_iso()
            conn.execute(
                'UPDATE voucher_reservations SET status = ?, updated_at = ?, void_reason = ? '
                'WHERE reservation_id = ?',
                (new_status, now, void_reason, reservation_id),
            )
            updated = conn.execute(
                'SELECT * FROM voucher_reservations WHERE reservation_id = ?',
                (reservation_id,),
            ).fetchone()
        return _row_to_reservation(updated)

    def mark_unknown(self, reservation_id: str) -> Reservation:
        """결제 결과를 알 수 없음으로 표시한다. 한도에는 계속 잡힌다."""
        return self._transition(reservation_id, STATUS_UNKNOWN)

    def mark_charged(self, reservation_id: str) -> Reservation:
        """결제 완료가 확인됐음을 표시한다. 한도에는 계속 잡힌다."""
        return self._transition(reservation_id, STATUS_CHARGED)

    def void(self, reservation_id: str, reason: str) -> Reservation:
        """사람이 결제되지 않았음을 확인한 뒤에만 예약을 해제한다.

        자동 경로(타임아웃·재시작·스케줄러)에서 부르면 안 된다.

        Args:
            reservation_id: 해제할 예약.
            reason: 확인 근거. 빈 문자열 불가.
        """
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError('해제 사유가 필요함')
        return self._transition(reservation_id, STATUS_VOIDED, void_reason=reason.strip())

    def get(self, reservation_id: str) -> Reservation:
        """예약 한 줄을 읽는다."""
        with self._connect() as conn:
            row = conn.execute(
                'SELECT * FROM voucher_reservations WHERE reservation_id = ?',
                (reservation_id,),
            ).fetchone()
        if row is None:
            raise UnknownReservationError(reservation_id)
        return _row_to_reservation(row)

    def list_reservations(self) -> list[Reservation]:
        """전체 예약을 만든 순서대로 읽는다."""
        with self._connect() as conn:
            rows = conn.execute(
                'SELECT * FROM voucher_reservations ORDER BY created_at, rowid'
            ).fetchall()
        return [_row_to_reservation(r) for r in rows]

    def counted_total(self) -> int:
        """한도에 잡혀 있는 금액 합계(pending·unknown·charged)."""
        with self._connect() as conn:
            return self._counted_total(conn)

    def remaining(self) -> int:
        """남은 한도."""
        return CAP_KRW - self.counted_total()
