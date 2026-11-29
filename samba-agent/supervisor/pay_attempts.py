r"""pay_attempts.py — 결제 시도 기록(pay_guard)을 읽고 푼다. 영구 잠금을 만들지 않는다.

  python supervisor/pay_attempts.py --list                         # 미해결 결제 시도 목록(읽기 전용)
  python supervisor/pay_attempts.py --resolve                       # 자동 판정: 삼바에 매입번호 있음→결제됨 / 29CM 주문내역에서 읽고 없음→미결제 확정(재큐)
  python supervisor/pay_attempts.py --release <삼바 주문번호> --confirmed-unpaid --note "<확인한 근거>"   # 사람이 주문내역을 보고 푼다

미결제가 확정돼 풀리면(pay_attempt_unresolved 로 멈춘 잡은) 다시 큐에 넣는다 — 다시 살 수 있어야 한다.
못 읽은 건은 잠금을 유지하고 다음 실행에서 다시 읽는다.
"""

import argparse
import json
import logging
import os
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.chdir(ROOT)
sys.path.insert(0, str(ROOT / 'src'))
sys.stdout.reconfigure(encoding='utf-8')
logging.disable(logging.CRITICAL)

from samba_agent.queue import pay_guard  # noqa: E402


def _requeue_if_blocked(order_no: str, wave_id: str | None) -> bool:
    """pay_attempt_unresolved 로 멈춘 잡을 다시 큐에 넣는다(체크포인트 삭제 + queued)."""
    jdb = sqlite3.connect('jobs.sqlite', timeout=30)
    row = jdb.execute(
        "SELECT id FROM jobs WHERE (order_no=? OR (? IS NOT NULL AND wave_id=?)) AND state='needs_ai' "
        "AND error='pay_attempt_unresolved' ORDER BY id DESC LIMIT 1",
        (order_no, wave_id, wave_id),
    ).fetchone()
    if not row:
        return False
    cdb = sqlite3.connect('checkpoints.sqlite', timeout=30)
    for tb in ('writes', 'checkpoints'):
        cdb.execute(f'DELETE FROM {tb} WHERE thread_id=?', (f'job:{row[0]}',))
    cdb.commit()
    jdb.execute(
        "UPDATE jobs SET state='queued', attempts=1, error=NULL, updated_at=? WHERE id=? AND state='needs_ai'",
        (datetime.now(UTC).isoformat(), row[0]),
    )
    jdb.commit()
    return True


def _bridge():
    from samba_agent.bridge.client import BridgeClient  # noqa: PLC0415
    from samba_agent.settings import load_settings  # noqa: PLC0415

    s = load_settings()
    return s, BridgeClient(
        s.bridge_url, s.bridge_token.get_secret_value(), allowed=['run_script'], timeout_s=120, busy_retries=2
    ).with_lane('pay-guard-read')


def _cm29_lookup(attempt: dict) -> tuple[str, str]:
    """29CM 주문내역에서 이 시도의 주문을 읽는다. ('paid', 주문번호) | ('unpaid', 근거) | ('unknown', 이유)."""
    try:
        _s, b = _bridge()
        age_min = max(10, int((datetime.now(UTC) - datetime.fromisoformat(attempt['at'])).total_seconds() / 60) + 10)
        raw = b.call(
            'run_script',
            name='cm29_recent_order',
            args=json.dumps(
                {
                    'profile': attempt.get('account') or '',
                    'name': attempt.get('product') or '',
                    'option': attempt.get('option') or '',
                    'withinMin': age_min,
                },
                ensure_ascii=False,
            ),
        ).result
        out = json.loads(raw[raw.index('{') :]) if '{' in raw else {}
    except Exception as e:  # noqa: BLE001
        return 'unknown', f'읽기 실패: {type(e).__name__}'
    no, note = str(out.get('order_no') or ''), str(out.get('note') or '')
    if no.startswith('ORD'):
        return 'paid', no
    if '결제완료 주문 없음(' in note and '0건' not in note:
        return 'unpaid', note[:120]
    return 'unknown', note[:120] or '결과 없음'


def resolve_all() -> None:
    from samba_agent.__main__ import make_wave  # noqa: PLC0415
    from samba_agent.settings import load_settings  # noqa: PLC0415

    wave = make_wave(load_settings())
    for at in pay_guard.list_unresolved():
        order_no, wave_id = at['order_no'], at['wave_id']
        verdict, detail = 'unknown', '자동 판정 불가'
        try:
            w = wave.get_order(wave_id or order_no)
            if getattr(w, 'sourcing_order_number', None):
                verdict, detail = 'paid', str(w.sourcing_order_number)
        except Exception:  # noqa: BLE001
            pass
        if verdict == 'unknown' and str(at.get('source') or '') == '29CM':
            verdict, detail = _cm29_lookup(at)
        if verdict == 'paid':
            pay_guard.resolve(at['id'], 'paid', source_order_no=detail, note='자동: 매입처 주문 확인')
            print(f'{order_no}: 결제됨 확정(매입처 주문번호 {detail}) — 재큐하지 않는다. 삼바 기록 확인 필요')
        elif verdict == 'unpaid':
            pay_guard.resolve(at['id'], 'unpaid_confirmed', note=f'자동: {detail}')
            back = _requeue_if_blocked(order_no, wave_id)
            print(f'{order_no}: 미결제 확정({detail}) — {"다시 큐에 넣음" if back else "큐에 넣을 멈춘 잡 없음"}')
        else:
            print(f'{order_no}: 잠금 유지 — {detail} (매입처 주문내역을 사람이 확인하고 --release 로 푼다)')


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--list', action='store_true')
    ap.add_argument('--resolve', action='store_true')
    ap.add_argument('--release')
    ap.add_argument('--confirmed-unpaid', action='store_true')
    ap.add_argument('--note', default='')
    a = ap.parse_args()
    if a.release:
        if not (a.confirmed_unpaid and a.note.strip()):
            print('거부: --confirmed-unpaid 와 --note "<주문내역에서 확인한 근거>" 가 둘 다 필요하다')
            return 2
        row = pay_guard.unresolved(a.release, a.release)
        if not row:
            print('미해결 결제 시도가 없다')
            return 0
        pay_guard.resolve(row['id'], 'unpaid_confirmed', note=f'수동: {a.note}')
        back = _requeue_if_blocked(row['order_no'], row['wave_id'])
        print(f'{a.release}: 미결제 확정으로 풀었다 — {"다시 큐에 넣음" if back else "큐에 넣을 멈춘 잡 없음"}')
        return 0
    if a.resolve:
        resolve_all()
        return 0
    rows = pay_guard.list_unresolved()
    if not rows:
        print('미해결 결제 시도 없음')
    for r in rows:
        print(f'{r["order_no"]} | {r["source"]} | {r["account"]} | {r["option"]} | {r["amount"]} | 시도 {r["at"][:19]}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
