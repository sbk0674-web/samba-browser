"""결제 시도 기록 — 같은 주문이 두 번 결제되는 것을 사람·세션의 판단이 아니라 구조로 막는다(사용자 2026-11-29).

- 결제 버튼을 누르는 스크립트를 부르기 직전에 주문번호 단위로 한 줄을 남긴다(`attempted`).
- 결제가 끝나 소싱 주문번호를 읽으면 `paid`, 결제가 시작되기 전에 실패했다고 아는 경우(결제창을 못 열었다·카카오 미승인 등)엔
  `unpaid_confirmed` 로 바로 푼다. 그 밖의 실패는 `attempted` 로 남아 재큐·재결제를 코드로 막는다.
- 풀리는 길: 삼바에 매입처 주문번호가 들어감 / 매입처 주문내역에서 같은 상품·옵션 주문이 없음을 확인 / 사람이 확인해 해제.
  영구 잠금은 없다 — `supervisor/pay_attempts.py` 가 주기적으로 읽고 푼다.
"""

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

DEFAULT_DB = Path(__file__).resolve().parents[3] / 'jobs.sqlite'

_SCHEMA = """
CREATE TABLE IF NOT EXISTS pay_attempts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  order_no TEXT NOT NULL,
  wave_id TEXT,
  at TEXT NOT NULL,
  account TEXT,
  source TEXT,
  product TEXT,
  option TEXT,
  amount REAL,
  state TEXT NOT NULL DEFAULT 'attempted',
  source_order_no TEXT,
  resolved_at TEXT,
  note TEXT
)
"""
_INDEX = 'CREATE INDEX IF NOT EXISTS ix_pay_attempts_order ON pay_attempts(order_no, state)'
SCHEMA_SQL = _SCHEMA

# 대기 중인 잡 중 미해결 결제 시도가 있는 것을 사람이 볼 수 있게 needs_ai 로 옮긴다(큐가 집어 가지 않는다)
BLOCK_QUEUED_SQL = (
    "UPDATE jobs SET state='needs_ai', error='pay_attempt_unresolved', updated_at=? "
    "WHERE state='queued' AND EXISTS (SELECT 1 FROM pay_attempts p WHERE p.state='attempted' "
    "AND (p.order_no=jobs.order_no OR (jobs.wave_id IS NOT NULL AND p.wave_id=jobs.wave_id)))"
)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def connect(path: Path | str | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path or DEFAULT_DB), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute(_SCHEMA)
    conn.execute(_INDEX)
    conn.commit()
    return conn


def record_attempt(
    order_no: str,
    wave_id: str | None,
    *,
    account: object = None,
    source: object = None,
    product: object = None,
    option: object = None,
    amount: object = None,
    path: Path | str | None = None,
) -> int:
    """결제 직전 기록. 같은 주문에 미해결이 이미 있으면 그 행을 돌려준다(두 줄이 되지 않게)."""
    conn = connect(path)
    try:
        open_row = _unresolved(conn, order_no, wave_id)
        if open_row is not None:
            return int(open_row['id'])
        try:
            amt = float(amount) if amount not in (None, '') else None  # type: ignore[arg-type]
        except (TypeError, ValueError):
            amt = None
        cur = conn.execute(
            'INSERT INTO pay_attempts(order_no, wave_id, at, account, source, product, option, amount) VALUES (?,?,?,?,?,?,?,?)',
            (
                order_no,
                wave_id,
                _now(),
                str(account or '')[:80],
                str(source or '')[:40],
                str(product or '')[:200],
                str(option or '')[:120],
                amt,
            ),
        )
        conn.commit()
        return int(cur.lastrowid or 0)
    finally:
        conn.close()


def _unresolved(conn: sqlite3.Connection, order_no: str, wave_id: str | None = None):
    return conn.execute(
        "SELECT * FROM pay_attempts WHERE state='attempted' AND (order_no=? OR (? IS NOT NULL AND wave_id=?)) "
        'ORDER BY id DESC LIMIT 1',
        (order_no, wave_id, wave_id),
    ).fetchone()


def unresolved(order_no: str, wave_id: str | None = None, path: Path | str | None = None) -> dict | None:
    """미해결 결제 시도(있으면 그 행)."""
    conn = connect(path)
    try:
        row = _unresolved(conn, order_no, wave_id)
        return dict(row) if row is not None else None
    finally:
        conn.close()


def resolve(
    attempt_id: int,
    state: str,
    *,
    source_order_no: str | None = None,
    note: str = '',
    path: Path | str | None = None,
) -> None:
    """state: 'paid' | 'unpaid_confirmed'."""
    if state not in ('paid', 'unpaid_confirmed'):
        raise ValueError(f'알 수 없는 상태: {state}')
    conn = connect(path)
    try:
        conn.execute(
            "UPDATE pay_attempts SET state=?, source_order_no=coalesce(?, source_order_no), resolved_at=?, note=? "
            "WHERE id=? AND state='attempted'",
            (state, source_order_no, _now(), note[:200], attempt_id),
        )
        conn.commit()
    finally:
        conn.close()


def list_unresolved(path: Path | str | None = None) -> list[dict]:
    conn = connect(path)
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM pay_attempts WHERE state='attempted' ORDER BY id")]
    finally:
        conn.close()
