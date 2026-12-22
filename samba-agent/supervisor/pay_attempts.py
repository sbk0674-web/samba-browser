r"""pay_attempts.py — 결제 시도 기록(pay_guard)을 읽는다. 새 제출은 자동 해제하지 않는다.

  python supervisor/pay_attempts.py --list                         # 미해결 결제 시도 목록(읽기 전용)
  python supervisor/pay_attempts.py --resolve                       # 구형 기록만 자동 판정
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


MUSINSA_SOURCES = ('MUSINSA', '무신사')
MUSINSA_MIN_AGE_MIN = 20  # 결제 시도 뒤 이만큼 지나야 '없음'을 미결제로 본다(주문내역 반영 지연 여유)
MUSINSA_BEFORE_MIN = 15  # 주문번호 시각이 시도 시각보다 이만큼 앞서도 같은 결제로 본다(주문서 생성 → 시도 기록 사이)
MUSINSA_AFTER_MIN = 90  # 시도 뒤 이만큼 안에 생긴 주문까지 같은 결제 후보로 본다
_KST_OFFSET = 9 * 3600


def _musinsa_order_time(order_no: str) -> datetime | None:
    """무신사 주문번호 앞 14자리 = 주문 시각(KST, yyyyMMddHHmmss). 예 202612051732290001 → 12-05 17:32:29 KST."""
    import re  # noqa: PLC0415

    if not re.fullmatch(r'\d{16,20}', order_no or ''):
        return None
    try:
        kst = datetime.strptime(order_no[:14], '%Y%m%d%H%M%S').replace(tzinfo=UTC)
    except ValueError:
        return None
    return datetime.fromtimestamp(kst.timestamp() - _KST_OFFSET, UTC)


def parse_musinsa_order_list(page: str) -> list[tuple[str, set[str]]]:
    """주문내역 화면(get_page)에서 (주문번호, 상품번호 집합) 목록. '주문 상세' 링크 뒤의 상품 링크를 그 주문에 붙인다."""
    import re  # noqa: PLC0415

    orders: list[tuple[str, set[str]]] = []
    for line in page.splitlines():
        m = re.search(r'href=\S*/order/order-detail/(\d{16,20})', line)
        if m:
            orders.append((m.group(1), set()))
            continue
        p = re.search(r'href=\S*musinsa\.com/(?:app/)?products/(\d+)', line)
        if p and orders:
            orders[-1][1].add(p.group(1))
    return orders


def decide_musinsa(
    page: str, attempt_at: datetime, product_id: str, used_order_nos: set[str], now: datetime
) -> tuple[str, str]:
    """무신사 주문내역으로 결제 여부 판정. ('paid', 주문번호) | ('unpaid', 근거) | ('unknown', 이유).

    미결제 확정은 모두 맞을 때만: 로그인 확인 · 주문 1건 이상 읽음 · 시도 뒤 20분 지남 ·
    목록이 시도 15분 전보다 오래된 주문까지 보여 줌(시간 구간을 다 덮음) · 그 구간에 이 상품 주문 없음.
    구간 안에 이 상품 주문이 있으면 결제됨(다른 결제 시도가 이미 가져간 주문번호는 뺀다).
    """
    if '로그아웃' not in page:
        return 'unknown', '무신사 로그인 확인 안 됨'
    if not product_id:
        return 'unknown', '상품번호 모름'
    orders = [(no, pids, _musinsa_order_time(no)) for no, pids in parse_musinsa_order_list(page)]
    orders = [o for o in orders if o[2] is not None]
    if not orders:
        return 'unknown', '주문내역에서 주문을 못 읽음'
    lo = attempt_at.timestamp() - MUSINSA_BEFORE_MIN * 60
    hi = attempt_at.timestamp() + MUSINSA_AFTER_MIN * 60
    hits = [no for no, pids, t in orders if lo <= t.timestamp() <= hi and product_id in pids and no not in used_order_nos]
    if len(hits) == 1:
        return 'paid', hits[0]
    if len(hits) > 1:
        return 'unknown', f'같은 상품 주문 {len(hits):,}건'
    if (now - attempt_at).total_seconds() < MUSINSA_MIN_AGE_MIN * 60:
        return 'unknown', f'시도 뒤 {MUSINSA_MIN_AGE_MIN:,}분이 안 지남'
    if min(t.timestamp() for _no, _p, t in orders) >= lo:
        return 'unknown', '주문내역 첫 화면이 시도 시각 앞까지 닿지 않음'
    return 'unpaid', f'무신사 주문내역에 시도 시각 앞뒤로 상품 {product_id} 주문 없음({len(orders):,}건 확인)'


def _musinsa_lookup(attempt: dict, product_id: str) -> tuple[str, str]:
    """무신사 주문내역(그 계정 프로필)을 새 탭으로 읽고 닫는다(읽기만)."""
    import re  # noqa: PLC0415
    import time  # noqa: PLC0415

    import httpx  # noqa: PLC0415

    from samba_agent.settings import load_settings  # noqa: PLC0415

    account = str(attempt.get('account') or '')
    if not account:
        return 'unknown', '계정 모름'
    s = load_settings()
    # 하네스 본 창과 다른 창·레인으로 읽는다 — 같은 창이면 하네스가 일하는 동안 409(busy)만 돌아온다(실측 12-05)
    headers = {
        'X-Samba-Token': s.bridge_token.get_secret_value(),
        'X-Samba-Window': 'pay-guard-read',
        'X-Samba-Lane': 'pay-guard-read',
    }

    def call(client: httpx.Client, name: str, **args: object) -> str:
        for _ in range(60):  # 409(busy) 는 최대 약 60초 기다린다
            r = client.post(f'{s.bridge_url}/tool/{name}', json={'args': args}, headers=headers)
            if r.status_code != 409:
                break
            time.sleep(1)
        r.raise_for_status()
        return str(r.json().get('result') or '')

    tab = ''
    page = ''
    with httpx.Client(timeout=120) as client:
        try:
            opened = call(client, 'new_tab', url='https://www.musinsa.com/order/order-list', profile=account)
            tab = (re.search(r'tab (\S+)', opened) or [None, ''])[1]
            for _ in range(6):
                time.sleep(2)
                page = call(client, 'get_page')
                if 'order-detail/' in page:
                    break
        except (httpx.HTTPError, ValueError) as e:
            return 'unknown', f'읽기 실패: {type(e).__name__}'
        finally:
            if tab:
                try:
                    call(client, 'close_tab', id=tab)
                except (httpx.HTTPError, ValueError):
                    print(f'주의: 읽기 탭({tab})을 못 닫았다')
    used = {
        str(r[0])
        for r in sqlite3.connect('file:jobs.sqlite?mode=ro', uri=True).execute(
            "SELECT source_order_no FROM pay_attempts WHERE source_order_no IS NOT NULL AND id != ?", (attempt['id'],)
        )
    }
    return decide_musinsa(page, datetime.fromisoformat(attempt['at']), product_id, used, datetime.now(UTC))


def _product_id(w) -> str:
    import re  # noqa: PLC0415

    m = re.search(r'/products/(\d+)', str(getattr(w, 'source_url', '') or ''))
    return m.group(1) if m else ''


def resolve_one(at: dict, wave) -> tuple[str, str]:
    """미해결 시도 하나를 판정하고 기록한다. ('paid'|'unpaid'|'unknown', 근거)."""
    order_no, wave_id = at['order_no'], at['wave_id']
    if pay_guard.requires_receipt(at.get('note')):
        return 'unknown', '이번 결제의 영수증 또는 미결제 직접 확인 필요 — 자동 해제 금지'
    verdict, detail = 'unknown', '자동 판정 불가'
    w = None
    try:
        w = wave.get_order(wave_id or order_no)
        if getattr(w, 'sourcing_order_number', None):
            verdict, detail = 'paid', str(w.sourcing_order_number)
    except Exception:  # noqa: BLE001
        pass
    source = str(at.get('source') or '')
    if verdict == 'unknown' and source == '29CM':
        verdict, detail = _cm29_lookup(at)
    elif verdict == 'unknown' and source in MUSINSA_SOURCES and w is not None:
        verdict, detail = _musinsa_lookup(at, _product_id(w))
    try:
        if verdict == 'paid':
            pay_guard.resolve(at['id'], 'paid', source_order_no=detail, note='자동: 매입처 주문 확인',
                              expected_order=(order_no, wave_id), automatic=True)
        elif verdict == 'unpaid':
            pay_guard.resolve(at['id'], 'unpaid_confirmed', note=f'자동: {detail}',
                              expected_order=(order_no, wave_id), automatic=True)
    except (ValueError, RuntimeError, sqlite3.Error):
        return 'unknown', '원장 대조 실패 — 자동 해제 금지'
    return verdict, detail


def resolve_all() -> None:
    from samba_agent.__main__ import make_wave  # noqa: PLC0415
    from samba_agent.settings import load_settings  # noqa: PLC0415

    wave = make_wave(load_settings())
    for at in pay_guard.list_unresolved():
        order_no, wave_id = at['order_no'], at['wave_id']
        verdict, detail = resolve_one(at, wave)  # 판정 결과는 resolve_one 이 pay_guard 에 기록한다
        if verdict == 'paid':
            print(f'{order_no}: 결제됨 확정(매입처 주문번호 {detail}) — 재큐하지 않는다. 삼바 기록 확인 필요')
        elif verdict == 'unpaid':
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
        pay_guard.resolve(row['id'], 'unpaid_confirmed', note=f'수동: {a.note}', confirmed_unpaid=True,
                          expected_order=(row['order_no'], row['wave_id']))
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
