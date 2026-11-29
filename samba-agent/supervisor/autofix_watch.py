r"""autofix_watch.py — 멈춘 주문을 Claude 가 고치고 재큐한다(일본 주문만 제외, 마진 미달·품절은 판정이 틀렸는지 확인). **andrew 가 시킬 때만** 돈다.

스스로 돌지 않는다(예약 작업 없음). andrew 가 `samba_check\autofix_run.py <삼바 주문번호>` 로 한 건씩 시킨다.
  python supervisor/autofix_watch.py --candidates          # 시킬 만한 주문 목록만 본다(읽기 전용)
  python supervisor/autofix_watch.py <삼바 주문번호>        # 그 주문 1건을 고친다(오래 걸린다 — 백그라운드로 띄울 것)
  python supervisor/autofix_watch.py --status              # 지금 도는 것·최근 결과

하는 일: 일본 주문만 거부하고 나머지는 전부(마진 미달·품절은 판정 검증) → `claude -p` 로 원인 찾기 → 코드 수정 →
시험 → 안전 재시작 → 재큐. 같은 주문은 1번만(최강 모델로 실패하면 포기하고 보고 — andrew 가 사장님께 알린다), 하루 40번. 결과는 supervisor/autofix_log.jsonl.
andrew 의 재큐·재시작과 겹치지 않게 잠금(autofix.lock)을 쓴다 — 도는 동안 requeue_safe 는 거부한다.

끄는 법: supervisor\AUTOFIX_OFF 파일을 만든다(지우면 시킬 수 있다). 푸시는 하지 않는다("푸시"는 사용자만).
"""

import datetime as dt
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.chdir(ROOT)
sys.path.insert(0, str(ROOT / 'src'))
sys.path.insert(0, str(ROOT / 'supervisor'))
sys.stdout.reconfigure(encoding='utf-8')
logging.disable(logging.CRITICAL)

OFF_FILE = ROOT / 'supervisor' / 'AUTOFIX_OFF'
STATE_FILE = ROOT / 'supervisor' / 'autofix_state.json'
LOG_FILE = ROOT / 'supervisor' / 'autofix_log.jsonl'
RUN_DIR = ROOT / 'supervisor' / 'autofix_runs'
LOCK_FILE = ROOT / 'supervisor' / 'autofix.lock'

from samba_agent.queue import pay_guard  # noqa: E402

SETTLE_S = 90  # 잡이 멈춘 뒤 이만큼 지나야 손댄다(하네스가 스스로 재시도·마무리하는 시간)
LOOKBACK_H = 72  # 이 시간 안에 멈춘 잡만 본다(6시간이던 것을 늘림 — 6시간 지난 나이키 스트럭처 3485200516 2914928204 가 후보에서 빠져 방치됐다, 사용자 2026-11-29)
MAX_ATTEMPTS_PER_ORDER = 1  # 최강 모델·최대 추론으로 한 번 해 보고 실패하면 포기하고 보고한다(사용자 2026-11-29)
RETRY_GAP_MIN = 10  # 같은 주문 재시도 간격
MAX_RUNS_PER_DAY = 40
RUN_TIMEOUT_S = 60 * 60
# 수리는 가장 강한 모델·최대 추론으로 돌린다(사용자 2026-11-29). 시험: claude-fable-5-2·claude-opus-5-5 모두 이 계정에서 실행됨
REPAIR_MODEL = 'claude-fable-5-2'
REPAIR_FALLBACK_MODEL = 'claude-opus-5-5'
REPAIR_EFFORT = 'max'
# 일본 주문(JP_MANUAL) 말고는 전부 본다(사용자 2026-11-29). 마진 미달·품절은 '판정이 맞는지' 먼저 확인한다 — 진짜면 취소(하네스가 이미 취소중으로 둔다),
# 29CM 처럼 쿠폰·적립금·가격을 잘못 읽어 틀린 판정이면 코드를 고치고 되살린다. 삼바에서 이미 끝난 잡(WAVE_DONE)은 닫기만 하면 된다
ALLOWED_CATEGORIES = {'OPTION', 'OTHER', 'LOGIN', 'LOTTE_PROFILE_REVIEW', 'PAY_UNKNOWN', 'KAKAO_EXPIRED', 'RUN_STUCK', 'MARGIN', 'WAVE_CANCEL'}
# 취소 진행 중(WAVE_CANCEL)인 잡은 마진 미달·품절 사유일 때만 판정 검증 대상이다(다른 사유로 취소된 건은 건드리지 않는다)
CANCEL_VERIFY_WORDS = ('마진 미달', '품절')
# 사람이 정해야 하는 사유 — 코드를 고칠 일이 아니다
USER_DECISION_WORDS = ('일본 주문',)


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return default


def log(entry: dict) -> None:
    entry = {'at': now_utc().isoformat(), **entry}
    with open(LOG_FILE, 'a', encoding='utf-8') as f:
        f.write(json.dumps(entry, ensure_ascii=False) + '\n')


def acquire_lock(order_no: str = '') -> bool:
    """한 번에 하나만 돈다. 40분 넘은 잠금은 죽은 것으로 보고 치운다."""
    try:
        if LOCK_FILE.exists() and (now_utc().timestamp() - LOCK_FILE.stat().st_mtime) > RUN_TIMEOUT_S + 300:
            LOCK_FILE.unlink()
        fd = os.open(str(LOCK_FILE), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, f'{os.getpid()}|{order_no}'.encode('utf-8'))  # 수리 중인 주문번호 — 재큐 도구는 이 주문만 막는다
        os.close(fd)
        return True
    except OSError:
        return False


def release_lock() -> None:
    try:
        LOCK_FILE.unlink()
    except OSError:
        pass


def code_recently_edited(minutes: int = 10) -> bool:
    """다른 세션이 코드를 만지는 중인가 — 커밋 안 된 수정이 있고 최근 N분 안에 바뀐 소스·스크립트가 있을 때만 쉰다.

    이미 커밋된 수정은 진행 중인 작업이 아니다(2026-11-29: 커밋한 뒤에도 10분 가드가 수리를 계속 거부했다).
    """
    cutoff = now_utc().timestamp() - minutes * 60
    try:
        out = subprocess.run(
            ['git', 'status', '--porcelain', '--untracked-files=no', '--', 'src', 'site-scripts', 'sources.yaml'],
            cwd=str(ROOT), capture_output=True, text=True, encoding='utf-8', timeout=30,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    for line in out.splitlines():
        rel = line[3:].strip().strip('"')
        if not rel or rel.endswith('.bak') or '.bak_' in rel:
            continue
        try:
            if (ROOT.parent / rel).stat().st_mtime > cutoff or (ROOT / rel).stat().st_mtime > cutoff:
                return True
        except OSError:
            continue
    return False


def pick_candidate(state: dict):
    """고칠 만한 멈춘 잡 1건. (order_no, job_id, agent, reason, category) 또는 None."""
    from supervise_diff import classify, last_reason  # noqa: PLC0415

    from samba_agent.__main__ import make_wave  # noqa: PLC0415
    from samba_agent.settings import load_settings  # noqa: PLC0415

    jdb = sqlite3.connect('file:jobs.sqlite?mode=ro', uri=True, timeout=30)
    edb = sqlite3.connect('file:events.sqlite?mode=ro', uri=True, timeout=30)
    rows = jdb.execute(
        "SELECT id, order_no, wave_id, state, updated_at, coalesce(error,'') FROM jobs "
        "WHERE state IN ('needs_ai','failed') ORDER BY updated_at ASC"
    ).fetchall()
    wave = None
    for jid, order_no, wave_id, jstate, updated_at, err in rows:
        try:
            t = dt.datetime.fromisoformat(updated_at)
            if t.tzinfo is None:
                t = t.replace(tzinfo=dt.timezone.utc)
        except ValueError:
            continue
        age = (now_utc() - t).total_seconds()
        if age < SETTLE_S or age > LOOKBACK_H * 3600:
            continue
        rec = state.get('orders', {}).get(order_no, {})
        if rec.get('attempts', 0) >= MAX_ATTEMPTS_PER_ORDER:
            continue
        if rec.get('last_at') and (now_utc() - dt.datetime.fromisoformat(rec['last_at'])).total_seconds() < RETRY_GAP_MIN * 60:
            continue
        agent, reason = last_reason(edb, jid)
        if not reason or any(w in reason for w in USER_DECISION_WORDS):
            continue
        if pay_guard.unresolved(order_no, wave_id):
            continue  # 결제 시도가 풀리지 않은 주문은 수리·재큐하지 않는다(중복 결제 방지)
        if wave is None:
            wave = make_wave(load_settings())
        try:
            w = wave.get_order(wave_id or order_no)
        except Exception:  # noqa: BLE001 — 삼바 조회 실패면 이번엔 건너뛴다
            continue
        category = classify(jstate, updated_at, agent, reason, w)
        if category not in ALLOWED_CATEGORIES:
            continue
        if category == 'WAVE_CANCEL' and not any(k in reason for k in CANCEL_VERIFY_WORDS):
            continue
        return order_no, jid, agent, reason, category
    return None


PROMPT = """당신은 삼바웨이브 주문 하네스(samba-agent)의 자동 수리 담당이다. 사람은 없다 — 스스로 끝까지 한다.

[멈춘 주문]
- 삼바 주문번호: {order_no}
- 멈춘 에이전트: {agent}
- 분류: {category}
- 마지막 사유: {reason}
- 이번이 {attempt}번째 시도다(최대 {max_attempts}번).
- 앞선 시도 결과(있으면): {previous}

[먼저 읽을 것]
1. supervisor/SUPERVISOR.md 전체 — 규칙·금지·함정이 다 들어 있다. 어기지 마라.
2. AGENTS.md 와 CLAUDE.md(있으면).
3. 이 주문의 증거: events.sqlite 의 마지막 이벤트, evidence/ 폴더의 화면 캡처, logs/ 의 최근 하네스 로그(주문번호로 검색).

[할 일]
1. 원인을 직접 확인한다(추측 금지). 쿠폰·옵션·주소·주문서 읽기·로그인 화면·결제창·기록·검증 등 어느 단계든 코드 문제면 고친다.
2. 코드(src/ 또는 site-scripts/)를 고친다. 시험을 추가·실행한다(관련 시험만, `.venv\\Scripts\\python.exe -m pytest tests -q -k <키워드>`).
3. 앱에서 실제 화면을 시험해야 하면 **하네스를 멈추지 않는다(hold_on.py 금지 — 사장님 지시 2026-11-29).** 하네스가 쓰지 않는 자리에서 시험한다:
   - 먼저 지금 실행 중인 잡이 쓰는 소싱처·계정을 읽는다(jobs.sqlite 의 running 잡 → events.sqlite 마지막 buyer/payer 이벤트의 account, 또는 `list_tabs` 로 하네스 레인 탭의 profile).
   - 같은 소싱처에 다른 계정(키마스터 `list_accounts`: 예 edelvise06·cannonfort·hwangnol06 중 하네스가 안 쓰는 쪽)이 있으면 그 계정 프로필로, 레인 이름은 `claude-diag-<소싱처>` 로 시험한다. 하네스 레인·탭·주문서 탭은 열지도 닫지도 않는다. 다른 계정이 없고 같은 계정을 꼭 써야 하면 그 소싱처 잡이 실행 중이 아닐 때만 한다.
   - 시험이 끝나면 연 탭은 모두 닫는다. 결제는 절대 누르지 않는다.
4. 하네스는 소스에서 실행된다 — 고친 뒤 `.venv\\Scripts\\python.exe -X utf8 C:\\Users\\canno\\samba-claude-tools\\safe_restart2.py` 로 재시작한다(실행 중 작업이 끝나길 기다린다). 재시작 뒤 1~2분 기다려 하네스가 다시 떴는지 확인한다.
5. 재큐: `bash C:/Users/canno/.hermes/scripts/samba_check/run.sh requeue_safe.py {order_no} --reason "<한 줄 근거>"` — 이 도구가 결제 후·취소 주문을 거부한다. 결제 여부가 불확실하다는 사유(PAY_UNKNOWN)면 먼저 소싱처 주문내역(읽기 전용)에서 '결제 안 됨'을 직접 확인하고, 확인했을 때만 `--confirmed-unpaid` 를 붙인다. **이미 결제됐으면 재구매(재큐)는 절대 하지 말고**, 막힌 기록·검증 단계의 코드를 고쳐 그 단계가 이어지게 한다(삼바에 매입번호·원가가 들어가야 끝이다).
6. 재큐 후 3분 안에 그 주문이 다음 단계로 넘어갔는지 jobs.sqlite 로 확인한다(읽기 전용).
7. 고친 파일은 `git add <고친 파일만>` 후 한국어로 커밋한다(메시지 끝에 `Co-Authored-By: Claude <noreply@anthropic.com>`). **git push 는 절대 하지 않는다.**

[절대 금지]
- 결제·재결제, 결제 비밀번호·로그인 비밀번호 입력, 카카오 미승인 상태에서 다른 수단으로 전환.
- 주문 취소, 대체 판매처로 구매, 사이즈·색을 바꿔 구매, 마진 기준·정책 변경.
- 결제됐는데 재큐(재구매)하는 것. 결제 여부는 소싱처 주문내역으로 직접 확인한다.
- 로그인이 막혔을 때 비밀번호를 입력하는 것(화면·프로필·탭·세션 문제를 고친다). 비밀번호는 사용자가 직접 입력해야만 하는 경우에만 RESULT: needs_user.
- 일본 주문이면 손대지 말고 RESULT: needs_user.

[마진 미달·품절 사유일 때 — 판정이 맞는지부터 확인한다]
- 목적: 진짜 마진 미달·진짜 품절이면 취소가 맞다(하네스가 이미 취소중으로 처리한다 — 그대로 두고 RESULT: genuine_cancel). 문제는 29CM 처럼 하네스가 쿠폰·적립금·가격·옵션을 잘못 읽어 **틀린** 판정을 내리는 경우다.
- 소싱처 상품 페이지·주문서를 읽기 전용으로 직접 열어(결제 없이) 최저 결제액(쿠폰·적립금·등급할인 반영)과 옵션 재고를 구한다. 하네스 값과 다르면 읽기·계산 코드가 틀린 것이다 — 고친다.
- 틀린 판정이었는데 삼바가 이미 '취소중'이면 되살린다: backend 의 `StatusRevert`(harness_internal.py 의 되돌리기 경로)를 코드에서 찾아 삼바에서 주문접수로 되돌린 뒤 재큐한다. 찾지 못하거나 확신이 없으면 되돌리지 말고 RESULT: needs_user 로 근거를 쓴다.
- 마진 기준(포이즌 -3%·그 밖 0% 초과)은 바꾸지 않는다.
- 하네스가 쓰는 계정·레인(탭)에서 시험하기, 하네스를 hold_on 으로 멈추기. 재시작은 코드 반영에 꼭 필요할 때만 safe_restart2 로 한다.
- 앞선 시도가 있었다면 같은 수정을 반복하지 마라. 앞 시도의 로그(supervisor/autofix_runs/)를 읽고 왜 안 됐는지 확인한 뒤 다른 원인·다른 방법으로 고친다. 그래도 사람이 정해야 하는 일이면 RESULT: needs_user 로 이유를 쓴다.

[끝낼 때]
한 번에 끝낸다 — 이번이 유일한 시도다. 못 고치면 억지로 반복하지 말고 포기하고 아래처럼 보고한다(원인으로 확인한 것·시도한 것·막힌 곳을 SUMMARY 에).
마지막 두 줄을 정확히 이렇게 쓴다(한 줄씩):
RESULT: fixed_requeued | genuine_cancel | needs_user | not_fixed
SUMMARY: <원인과 고친 것을 초등학생도 알게 한두 문장, 숫자는 천 단위 콤마>
"""


def run_claude(order_no: str, agent: str, reason: str, category: str, attempt: int, previous: str = '') -> tuple[int, str]:
    from samba_agent.llm.auth import fallback_tokens  # noqa: PLC0415

    prompt = PROMPT.format(
        order_no=order_no,
        agent=agent,
        category=category,
        reason=reason[:700],
        attempt=attempt,
        previous=previous or '없음(첫 시도)',
        max_attempts=MAX_ATTEMPTS_PER_ORDER,
    )
    tokens = fallback_tokens()
    cmd = [
        'claude',
        '-p',
        prompt,
        '--permission-mode',
        'acceptEdits',
        '--allowedTools',
        'Read',
        'Edit',
        'Write',
        'Grep',
        'Glob',
        'Bash',
        '--model',
        REPAIR_MODEL,
        '--effort',
        REPAIR_EFFORT,
        '--fallback-model',
        REPAIR_FALLBACK_MODEL,
        '--max-turns',
        '150',
    ]
    last = (1, '')
    for tok in tokens[:1] or ['']:  # 첫 토큰만 쓴다(나머지는 조직이 막아 둔 계정)
        env = {**os.environ, 'CLAUDE_CODE_OAUTH_TOKEN': tok} if tok else dict(os.environ)
        try:
            r = subprocess.run(
                cmd, cwd=str(ROOT), env=env, capture_output=True, text=True, encoding='utf-8', timeout=RUN_TIMEOUT_S,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),  # 검은 콘솔 창이 뜨지 않게(2026-11-29)
            )
            last = (r.returncode, (r.stdout or '') + (('\n[stderr]\n' + r.stderr) if r.stderr else ''))
        except subprocess.TimeoutExpired as e:
            out = e.stdout.decode('utf-8', 'replace') if isinstance(e.stdout, bytes) else (e.stdout or '')
            last = (124, out + '\n[시간 초과]')
    return last


def list_candidates(state: dict) -> list[tuple]:
    """시킬 만한 주문 전부(읽기 전용)."""
    out: list[tuple] = []
    seen_state = json.loads(json.dumps(state))
    for _ in range(20):
        c = pick_candidate(seen_state)
        if not c:
            break
        out.append(c)
        seen_state.setdefault('orders', {})[c[0]] = {'attempts': 99}
    return out


def status() -> None:
    held = LOCK_FILE.exists()
    print('잠금(자동 수리 도는 중):', '예' if held else '아니오', '| 꺼짐 스위치:', '켜짐(시킬 수 없다)' if OFF_FILE.exists() else '꺼짐(시킬 수 있다)')
    try:
        lines = LOG_FILE.read_text(encoding='utf-8').strip().split('\n')[-6:]
    except OSError:
        lines = []
    for ln in lines:
        try:
            e = json.loads(ln)
            print(' ', e.get('at', '')[:19], e.get('event'), e.get('order_no'), e.get('result', ''), (e.get('summary') or e.get('reason') or '')[:100])
        except ValueError:
            pass


def main() -> int:
    args = sys.argv[1:]
    state = load_json(STATE_FILE, {})
    if args and args[0] == '--status':
        status()
        return 0
    if args and args[0] == '--candidates':
        for order_no, _jid, agent, reason, category in list_candidates(state):
            print(f'{order_no} | {category} | {agent} | {reason[:120]}')
        return 0
    if not args:
        print('사용법: autofix_watch.py <삼바 주문번호> | --candidates | --status')
        return 2
    order_no = args[0]
    if OFF_FILE.exists():
        print('거부: 자동 수리가 꺼져 있다(supervisor\\AUTOFIX_OFF) — 사용자가 켜야 한다')
        return 3
    RUN_DIR.mkdir(exist_ok=True)
    today = (now_utc() + dt.timedelta(hours=9)).strftime('%Y-%m-%d')
    if state.get('day') != today:
        state['day'], state['runs'] = today, 0
    if state.get('runs', 0) >= MAX_RUNS_PER_DAY:
        print('거부: 오늘 시도 한도(40번)를 넘었다')
        return 3
    cand = next((c for c in list_candidates(state) if c[0] == order_no), None)
    if not cand:
        print('거부: 이 주문은 자동 수리 대상이 아니다(결제 후·결제 미확정·일본·로그인·마진·확정 품절·이미 2번 시도 등). --candidates 로 확인')
        return 3
    if code_recently_edited():
        print('거부: 최근 10분 안에 다른 세션이 코드를 고쳤다 — 잠시 뒤 다시')
        return 3
    if not acquire_lock(order_no):
        print('거부: 다른 자동 수리가 돌고 있다')
        return 3
    try:
        order_no, jid, agent, reason, category = cand
        rec = state.setdefault('orders', {}).setdefault(order_no, {'attempts': 0})
        rec['attempts'] += 1
        rec['last_at'] = now_utc().isoformat()
        state['runs'] = state.get('runs', 0) + 1
        STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding='utf-8')
        log({'event': 'start', 'order_no': order_no, 'category': category, 'agent': agent, 'reason': reason[:200], 'attempt': rec['attempts']})
        rc, out = run_claude(order_no, agent, reason, category, rec['attempts'], ' / '.join(rec.get('history', [])[-3:]))
        stamp = (now_utc() + dt.timedelta(hours=9)).strftime('%Y%m%d-%H%M%S')
        (RUN_DIR / f'{stamp}-{re.sub(r"[^0-9A-Za-z:_-]", "_", order_no)}.txt').write_text(out, encoding='utf-8')
        result = (re.findall(r'^RESULT:\s*(\S+)', out, re.M) or ['unknown'])[-1]
        summary = (re.findall(r'^SUMMARY:\s*(.+)$', out, re.M) or [''])[-1]
        rec['result'] = result
        rec.setdefault('history', []).append(f'{rec["attempts"]}번째 {result}: {summary[:120]}')
        STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding='utf-8')
        log({'event': 'done', 'order_no': order_no, 'rc': rc, 'result': result, 'summary': summary[:300]})
        print(f'{order_no}: {result} {summary[:120]}')
        return 0
    finally:
        release_lock()


if __name__ == '__main__':
    raise SystemExit(main())
