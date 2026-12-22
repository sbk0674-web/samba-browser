"""결제 시도 기록 — 같은 주문이 두 번 결제되는 것을 사람·세션의 판단이 아니라 구조로 막는다(사용자 2026-11-29).

- 결제 버튼을 누르는 스크립트를 부르기 직전에 주문번호 단위로 한 줄을 남긴다(`attempted`).
- 새 제출은 영수증 확인 전까지 `attempted` 로 유지한다. 주문내역에 보이지 않는다는 이유로 풀지 않는다.
- 미결제를 사람이 직접 확인한 경우에는 근거를 남겨 수동으로 해제할 수 있다.
"""

import re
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
RECEIPT_REQUIRED = 'receipt_required_v1'


def review_note(review_id: str) -> str:
    """Skydive 요청 ID는 인계 대조용이다. 판매처 거래번호로 쓰지 않는다."""
    if not isinstance(review_id, str) or not re.fullmatch('[0-9a-f]{32}', review_id):
        raise ValueError('Skydive 요청 ID 오류')
    return RECEIPT_REQUIRED + ':' + review_id


def requires_receipt(note: object) -> bool:
    return isinstance(note, str) and (note == RECEIPT_REQUIRED or note.startswith(RECEIPT_REQUIRED + ':'))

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
    require_new: bool = False,
    review_id: str | None = None,
) -> int:
    """기록 조회는 멱등이다. 실제 제출은 require_new로 기존 시도 재사용을 거부한다."""
    marker = RECEIPT_REQUIRED if require_new else None
    if review_id is not None:
        if not require_new or not wave_id:
            raise ValueError('Skydive 전용 신규 결제 시도 필요')
        marker = review_note(review_id)
    conn = connect(path)
    try:
        conn.execute('BEGIN IMMEDIATE')
        if review_id is not None and conn.execute(
            'SELECT 1 FROM pay_attempts WHERE substr(note,1,?)=?', (len(marker), marker)
        ).fetchone():
            raise RuntimeError('Skydive 요청 이미 사용')
        if require_new and (not order_no.strip() or conn.execute(
            "SELECT 1 FROM pay_attempts WHERE (order_no=? OR wave_id=?) AND state!='unpaid_confirmed'",
            (order_no, wave_id),
        ).fetchone()):
            raise RuntimeError('결제 진행 중이거나 이미 기록된 주문')
        open_row = _unresolved(conn, order_no, wave_id)
        if open_row is not None:
            return int(open_row['id'])
        try:
            amt = float(amount) if amount not in (None, '') else None  # type: ignore[arg-type]
        except (TypeError, ValueError):
            amt = None
        cur = conn.execute(
            'INSERT INTO pay_attempts(order_no, wave_id, at, account, source, product, option, amount, note) '
            'VALUES (?,?,?,?,?,?,?,?,?)',
            (
                order_no,
                wave_id,
                _now(),
                str(account or '')[:80],
                str(source or '')[:40],
                str(product or '')[:200],
                str(option or '')[:120],
                amt,
                marker,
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
    expected_order: tuple[str, str | None] | None = None,
    automatic: bool = False,
    confirmed_unpaid: bool = False,
    review_id: str | None = None,
) -> None:
    """state: 'paid' | 'unpaid_confirmed'."""
    if state not in ('paid', 'unpaid_confirmed'):
        raise ValueError(f'알 수 없는 상태: {state}')
    if state == 'paid':
        if not isinstance(source_order_no, str) or not source_order_no.strip():
            raise ValueError('영수증 주문번호 없음')
        source_order_no = source_order_no.strip()
    elif source_order_no is not None:
        raise ValueError('미결제에 주문번호를 기록할 수 없음')
    conn = connect(path)
    try:
        conn.execute('BEGIN IMMEDIATE')
        row = conn.execute(
            "SELECT * FROM pay_attempts WHERE id=? AND state='attempted'", (attempt_id,)
        ).fetchone()
        if row is None or (expected_order is not None and expected_order != (row['order_no'], row['wave_id'])):
            raise RuntimeError('결제 시도 상태 또는 주문 불일치')
        if requires_receipt(row['note']) and (
            automatic or (state == 'unpaid_confirmed' and not (confirmed_unpaid and note.strip()))
        ):
            raise RuntimeError('영수증 또는 미결제 직접 확인 필요')
        bound = requires_receipt(row['note']) and row['note'] != RECEIPT_REQUIRED
        if bound or review_id is not None:
            if expected_order is None or not bound:
                raise RuntimeError('Skydive 결제 시도 불일치')
            if state == 'paid' and (review_id is None or row['note'] != review_note(review_id)):
                raise RuntimeError('Skydive 판단과 결제 시도 불일치')
            # 보류 해제 뒤에도 같은 판단을 다시 쓰지 않는다.
            note = row['note'] if state == 'paid' else row['note'] + ' ' + note
        if state == 'paid' and conn.execute(
            "SELECT 1 FROM pay_attempts WHERE id<>? AND trim(source_order_no)=? "
            "AND (coalesce(source,'')='' OR ?='' OR upper(trim(source))=upper(trim(?)))",
            (attempt_id, source_order_no, row['source'] or '', row['source'] or ''),
        ).fetchone():
            raise RuntimeError('이미 다른 결제 시도에 귀속된 영수증')
        changed = conn.execute(
            "UPDATE pay_attempts SET state=?, source_order_no=coalesce(?, source_order_no), resolved_at=?, note=? "
            "WHERE id=? AND state='attempted'",
            (state, source_order_no, _now(), note[:200], attempt_id),
        )
        if changed.rowcount != 1:
            raise RuntimeError('결제 원장 확정 실패')
        conn.commit()
    finally:
        conn.close()


def list_unresolved(path: Path | str | None = None) -> list[dict]:
    conn = connect(path)
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM pay_attempts WHERE state='attempted' ORDER BY id")]
    finally:
        conn.close()
