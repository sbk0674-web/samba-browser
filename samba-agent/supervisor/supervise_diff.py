"""하네스 감독 — 지난 점검 이후 '바뀐 것'만 보여 주는 스크립트.

기본은 읽기 전용이다. jobs.sqlite·events.sqlite 는 읽기 전용으로 열고, 삼바 API 는 조회만 한다.
쓰는 동작은 --close-stale 을 줄 때만 한다(삼바에서 이미 처리·취소된 주문의 열린 잡만 닫는다).

실행(samba-agent 폴더에서):
    .venv\\Scripts\\python.exe -X utf8 supervisor\\supervise_diff.py            # 바뀐 것만
    .venv\\Scripts\\python.exe -X utf8 supervisor\\supervise_diff.py --full     # 전체 목록
    .venv\\Scripts\\python.exe -X utf8 supervisor\\supervise_diff.py --no-save  # 상태 저장 안 함(시험)
    .venv\\Scripts\\python.exe -X utf8 supervisor\\supervise_diff.py --close-stale  # 삼바 처리 끝난 잡 닫기

보고에는 삼바에서 검색되는 주문번호(order_no)만 쓴다. 내부 작업번호는 --ids 를 줄 때만 보인다.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import os
import sqlite3
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATE_FILE = Path(__file__).resolve().parent / 'supervise_state.json'
os.chdir(ROOT)
sys.path.insert(0, str(ROOT / 'src'))
sys.stdout.reconfigure(encoding='utf-8')
logging.disable(logging.CRITICAL)

from samba_agent.__main__ import make_wave  # noqa: E402
from samba_agent.settings import load_settings  # noqa: E402

LIVE_STATES = ('needs_ai', 'failed', 'running', 'queued')
# 삼바가 이 상태이고 소싱 번호가 있으면 구매는 끝난 주문이다
PROCESSED_WAVE = {'wait_ship', 'shipping', 'delivered', 'arrived', 'collecting', 'invoice_printed'}
CANCELLED_WAVE = {'cancelling', 'cancelled'}
JP_SITES = ('ABCMART_JP', 'GRANDSTAGE_JP', 'SNKRDUNK', 'ATMOS')
IDLE_RUNNING_MIN = 15

# 분류 이름 → (표시 문구, 누가 해야 하나)
CATEGORIES = {
    'KAKAO_EXPIRED': ('이전 카카오페이 승인 만료 — 미결제 확인 후 복귀 시 재큐', '감독'),
    'PAY_UNKNOWN': ('결제 여부 미확정 — 재결제 금지, 소싱처 주문내역 먼저 확인', '사람/감독'),
    'WAVE_DONE': ('삼바에선 이미 구매 처리됨 — 잡만 열려 있음', '자동(--close-stale)'),
    'WAVE_CANCEL': ('삼바에서 취소 진행·완료 — 잡만 열려 있음', '자동(--close-stale)'),
    'JP_MANUAL': ('일본 주문 — 하네스는 못 삼, 사람이 직접 구매', '사람'),
    'LOGIN': ('소싱 계정 로그인 실패 기록 — 현재 화면 확인 필요', '감독(화면 확인)'),
    'LOTTE_PROFILE_REVIEW': ('롯데온 하네스 로그인 기록 — 기존 로그인 탭·주문 프로필 대조 필요', '감독(재로그인 없이 확인)'),
    'OPTION': ('옵션 불일치·품절', '감독(사이즈표·대체 판매처 확인) 후 사람 결정'),
    'MARGIN': ('마진 미달로 하네스가 취소 판단', '확인만'),
    'RUN_STUCK': (f'실행 중인데 {IDLE_RUNNING_MIN}분 넘게 변화 없음', '감독(화면 확인)'),
    'OTHER': ('그 밖의 사유', '감독(원인 확인)'),
}


def kst(iso: str) -> str:
    try:
        t = dt.datetime.fromisoformat(iso)
        if t.tzinfo is None:
            t = t.replace(tzinfo=dt.timezone.utc)
        return t.astimezone(dt.timezone(dt.timedelta(hours=9))).strftime('%m-%d %H:%M')
    except ValueError:
        return iso[:16]


def last_reason(ev: sqlite3.Connection, job_id: int) -> tuple[str, str]:
    """그 잡의 마지막 에이전트 이벤트 — (에이전트 이름, 사유)."""
    row = ev.execute(
        "SELECT agent, payload FROM events WHERE job_id=? AND kind='agent' ORDER BY id DESC LIMIT 1",
        (job_id,),
    ).fetchone()
    if not row:
        return '', ''
    try:
        p = json.loads(row[1])
    except (TypeError, ValueError):
        return row[0], ''
    return row[0], str(p.get('reason') or '').replace('\n', ' ')


def classify(job_state: str, updated_at: str, agent: str, reason: str, wave) -> str:
    wstatus = getattr(wave, 'status', '') if wave else ''
    has_no = bool(getattr(wave, 'sourcing_order_number', None)) if wave else False
    site = str(getattr(wave, 'source_site', '') or '').upper() if wave else ''
    if '결제 여부 미확정' in reason or '재결제 금지' in reason:
        return 'PAY_UNKNOWN'
    if job_state in ('needs_ai', 'failed'):
        if wstatus in CANCELLED_WAVE:
            return 'WAVE_CANCEL'
        if wstatus in PROCESSED_WAVE and has_no:
            return 'WAVE_DONE'
    if '스크립트 미작성' in reason and (site in JP_SITES or any(s in agent for s in ('jp', 'snkrdunk'))):
        return 'JP_MANUAL'
    if agent == 'buyer.lotteon' and ('로그인 실패' in reason or '비밀번호 재입력 안 함' in reason):
        return 'LOTTE_PROFILE_REVIEW'
    if agent == 'payer' and '카카오페이 승인' in reason and '미승인' in reason:
        return 'KAKAO_EXPIRED'
    if '로그인 실패' in reason:
        return 'LOGIN'
    if '마진 미달' in reason:
        return 'MARGIN'
    if '옵션' in reason or '품절' in reason:
        return 'OPTION'
    if job_state == 'running':
        try:
            t = dt.datetime.fromisoformat(updated_at)
            age = dt.datetime.now(dt.timezone.utc) - t
            if age > dt.timedelta(minutes=IDLE_RUNNING_MIN):
                return 'RUN_STUCK'
        except ValueError:
            pass
    return 'OTHER'


def load_state() -> dict[str, dict[str, str]]:
    try:
        return json.loads(STATE_FILE.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def main() -> int:
    ap = argparse.ArgumentParser(description='하네스 감독 — 바뀐 것만 보고')
    ap.add_argument('--full', action='store_true', help='바뀐 것이 아니라 전체 목록')
    ap.add_argument('--no-save', action='store_true', help='이번 상태를 저장하지 않는다')
    ap.add_argument('--close-stale', action='store_true', help='삼바에서 처리·취소된 열린 잡을 닫는다(쓰기)')
    ap.add_argument('--ids', action='store_true', help='내부 작업번호도 표시(보고용 아님)')
    ap.add_argument('--days', type=int, default=7, help='멈춘 잡은 최근 N일 것만 분석(0 이면 전부, 느리다)')
    args = ap.parse_args()

    wave = make_wave(load_settings())
    jdb = sqlite3.connect('file:jobs.sqlite?mode=ro', uri=True)
    edb = sqlite3.connect('file:events.sqlite?mode=ro', uri=True)
    now = dt.datetime.now(dt.timezone.utc)

    placeholders = ','.join('?' for _ in LIVE_STATES)
    # 실행·대기는 항상 본다. 멈춘 잡은 최근 --days 일 안에 바뀐 것만 분석한다(옛 잡까지 읽으면 몇 분 걸린다)
    cutoff = (now - dt.timedelta(days=args.days)).isoformat() if args.days > 0 else ''
    jobs = jdb.execute(
        f'SELECT id, order_no, wave_id, state, updated_at FROM jobs WHERE state IN ({placeholders}) '
        "AND (state IN ('running','queued') OR updated_at >= ?) ORDER BY id",
        (*LIVE_STATES, cutoff),
    ).fetchall()
    old_open = jdb.execute(
        "SELECT COUNT(*) FROM jobs WHERE state IN ('needs_ai','failed') AND updated_at < ?", (cutoff,)
    ).fetchone()[0] if args.days > 0 else 0

    cur: dict[str, dict[str, str]] = {}
    rows: list[dict[str, str]] = []
    for jid, order_no, wave_id, state, updated_at in jobs:
        key = wave_id or order_no
        try:
            w = wave.get_order(key)
        except Exception:  # 삼바 조회 실패는 숨기지 않고 표시한다
            w = None
        agent, reason = last_reason(edb, jid)
        cat = classify(state, updated_at, agent, reason, w)
        if cat == 'LOTTE_PROFILE_REVIEW':
            had_expiry = edb.execute(
                "SELECT 1 FROM events WHERE job_id=? AND kind='agent' AND agent='payer' "
                "AND payload LIKE '%카카오페이 승인%' AND payload LIKE '%미승인%' LIMIT 1",
                (jid,),
            ).fetchone()
            if had_expiry:
                reason = '이전 카카오페이 승인 만료 · 이후 결제 단계 미도달. 주문내역 확인 전 재큐 금지.'
        wstatus = getattr(w, 'status', '조회실패') if w else '조회실패'
        has_no = '소싱O' if (w and getattr(w, 'sourcing_order_number', None)) else '소싱X'
        name = (getattr(w, 'product_name', '') or '')[:28] if w else ''
        row = {
            'order_no': str(order_no),
            'job_id': str(jid),
            'state': state,
            'cat': cat,
            'wave': f'{wstatus}/{has_no}',
            'name': name,
            'reason': reason[:90],
            'updated': kst(updated_at),
            'sig': f'{state}|{cat}|{wstatus}|{has_no}',
        }
        cur[str(order_no)] = row
        rows.append(row)

    prev = load_state()
    new = [r for r in rows if r['order_no'] not in prev]
    changed = [r for r in rows if r['order_no'] in prev and prev[r['order_no']].get('sig') != r['sig']]
    resolved_keys = [k for k in prev if k not in cur]

    kst_now = now.astimezone(dt.timezone(dt.timedelta(hours=9))).strftime('%m-%d %H:%M')
    counts = Counter(r['state'] for r in rows)
    print(
        f'[하네스 감독 {kst_now} KST] 실행 {counts["running"]:,}건 · 대기 {counts["queued"]:,}건 · '
        f'멈춤(최근 {args.days}일) {counts["needs_ai"] + counts["failed"]:,}건'
        + (f' · 그 전에 멈춘 채 열린 잡 {old_open:,}건(--days 0 으로 분석)' if old_open else '')
    )

    def show(r: dict[str, str], mark: str) -> None:
        label, who = CATEGORIES[r['cat']]
        tail = f' (작업 {r["job_id"]})' if args.ids else ''
        print(f'{mark} {r["order_no"]}{tail} {r["name"]}')
        print(f'    {label} → {who} | 삼바 {r["wave"]} | {r["updated"]}')
        if r['cat'] in ('OPTION', 'LOGIN', 'OTHER', 'PAY_UNKNOWN', 'RUN_STUCK', 'LOTTE_PROFILE_REVIEW') and r['reason']:
            print(f'    사유: {r["reason"]}')

    if args.full:
        for r in rows:
            show(r, '•')
    else:
        for r in new:
            show(r, '[새로]')
        for r in changed:
            old = prev[r['order_no']].get('sig', '?')
            print(f'[바뀜] 이전 {old}')
            show(r, '       ')
        for k in resolved_keys:
            old = prev[k]
            print(f'[해결] {k} (이전 분류 {old.get("cat", "?")}) — 이제 열린 잡 없음')
        unchanged = [r for r in rows if r['order_no'] in prev and prev[r['order_no']].get('sig') == r['sig']]
        if unchanged:
            by = Counter(CATEGORIES[r['cat']][0].split(' — ')[0] for r in unchanged)
            print('[변화 없음] ' + ' · '.join(f'{k} {v}건' for k, v in by.items()))
        if not (new or changed or resolved_keys):
            print('바뀐 것 없음')

    # 긴급: 결제 미확정은 바뀌지 않았어도 매번 한 줄 알린다(재결제 사고 방지)
    for r in rows:
        if r['cat'] == 'PAY_UNKNOWN' and r not in new and r not in changed and not args.full:
            print(f'[긴급 유지] {r["order_no"]} 결제 여부 미확정 — 재결제 금지')

    # 자동 수리(Claude)가 포기한 주문 — 정기보고에 따로 쓴다(사장님 2026-11-29). 그 주문의 잡이 아직 열려 있는 동안 매번 나온다
    try:
        log_path = Path(__file__).resolve().parent / 'autofix_log.jsonl'
        last: dict[str, dict] = {}
        for ln in log_path.read_text(encoding='utf-8').splitlines():
            try:
                e = json.loads(ln)
            except ValueError:
                continue
            if e.get('event') == 'done':
                last[str(e.get('order_no'))] = e
        # 삼바에서 이미 끝난 주문(WAVE_DONE·WAVE_CANCEL)과 사람이 멈춘 수리(stopped_by_user)는 '수리 실패'가 아니다
        open_orders = {r['order_no'] for r in rows if r['cat'] not in ('WAVE_DONE', 'WAVE_CANCEL')}
        failed = [
            e for o, e in last.items() if o in open_orders and e.get('result') not in ('fixed_requeued', 'genuine_cancel', 'stopped_by_user')
        ]
        if (Path(__file__).resolve().parent / 'autofix.lock').exists():
            print('[수리 중] 자동 수리(Claude)가 돌고 있다 — 끝나면 결과를 보고한다')
        for e in failed:
            print(f'[수리 실패] {e["order_no"]} — 최강 모델로 1번 수리했으나 {e.get("result")}: {str(e.get("summary") or "")[:160]} → 사장님이 보셔야 한다')
    except OSError:
        pass

    if args.close_stale:
        w_db = sqlite3.connect('jobs.sqlite')
        closed = []
        for r in rows:
            if r['state'] != 'needs_ai':
                continue
            target = {'WAVE_DONE': 'done', 'WAVE_CANCEL': 'cancelled'}.get(r['cat'])
            if not target:
                continue
            n = w_db.execute(
                "UPDATE jobs SET state=?, error=NULL WHERE id=? AND state='needs_ai'",
                (target, int(r['job_id'])),
            ).rowcount
            if n:
                closed.append(f'{r["order_no"]}→{target}')
        w_db.commit()
        print('[닫음] ' + (', '.join(closed) if closed else '없음'))

    if not args.no_save:
        keep = {k: {'sig': v['sig'], 'cat': v['cat']} for k, v in cur.items()}
        STATE_FILE.write_text(json.dumps(keep, ensure_ascii=False, indent=1), encoding='utf-8')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
