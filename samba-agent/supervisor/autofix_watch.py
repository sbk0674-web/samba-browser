r"""autofix_watch.py — 결제 전에 멈춘 주문(쿠폰·옵션·주소 등)을 Claude 가 바로 고치고 재큐한다.

예약 작업이 2분마다 1회 실행한다(한 번에 주문 1건). 하는 일:
  1. 멈춘 잡(needs_ai·failed) 중 '결제 전' 사유만 고른다 — 결제 후·결제 미확정·일본·로그인·마진·확정 품절은 건드리지 않는다.
  2. `claude -p` 로 Claude 를 실행해 원인 찾기 → 코드 수정 → 시험 → 안전 재시작 → 재큐까지 시킨다.
  3. 같은 주문은 최대 2번, 하루 12번까지만 시도한다. 결과는 supervisor/autofix_log.jsonl 에 남긴다.

끄는 법: supervisor\AUTOFIX_OFF 파일을 만든다(지우면 다시 켜진다).
푸시는 하지 않는다(사용자가 "푸시"라고 해야만 한다).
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

SETTLE_S = 90  # 잡이 멈춘 뒤 이만큼 지나야 손댄다(하네스가 스스로 재시도·마무리하는 시간)
LOOKBACK_H = 6  # 이 시간 안에 멈춘 잡만 본다
MAX_ATTEMPTS_PER_ORDER = 2
RETRY_GAP_MIN = 20  # 같은 주문 재시도 간격
MAX_RUNS_PER_DAY = 12
RUN_TIMEOUT_S = 40 * 60
ALLOWED_CATEGORIES = {'OPTION', 'OTHER'}
PAY_WORDS = ('결제 여부 미확정', '재결제 금지', '결제 완료', '결제 성공')
# 사람이 정해야 하는 사유 — 코드를 고칠 일이 아니다
USER_DECISION_WORDS = ('확정 품절', '마진 미달', '로그인 실패', '비밀번호', '일본 주문')
# 결제 에이전트 실패 중 결제 전인 것
PAYER_PRE_PAY_WORDS = ('결제창을 열지 못했다', 'order form mismatch', '주문서')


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


def acquire_lock() -> bool:
    """한 번에 하나만 돈다. 40분 넘은 잠금은 죽은 것으로 보고 치운다."""
    try:
        if LOCK_FILE.exists() and (now_utc().timestamp() - LOCK_FILE.stat().st_mtime) > RUN_TIMEOUT_S + 300:
            LOCK_FILE.unlink()
        fd = os.open(str(LOCK_FILE), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode())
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
    """다른 세션이 코드를 만지는 중인가 — 최근 N분 안에 바뀐 소스·스크립트가 있으면 이번 회차는 쉰다(동시 수정 충돌 방지)."""
    cutoff = now_utc().timestamp() - minutes * 60
    for base, pattern in ((ROOT / 'src', '*.py'), (ROOT / 'site-scripts', '*.js'), (ROOT, 'sources.yaml')):
        for f in base.rglob(pattern) if base.is_dir() else [base / pattern]:
            try:
                if f.is_file() and f.stat().st_mtime > cutoff and '__pycache__' not in f.parts:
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
        if not reason or err == 'verify_mismatch' or agent.startswith(('verifier', 'recorder')):
            continue
        if any(w in reason for w in PAY_WORDS) or any(w in reason for w in USER_DECISION_WORDS):
            continue
        if agent == 'payer' and not any(w in reason for w in PAYER_PRE_PAY_WORDS):
            continue
        if wave is None:
            wave = make_wave(load_settings())
        try:
            w = wave.get_order(wave_id or order_no)
        except Exception:  # noqa: BLE001 — 삼바 조회 실패면 이번엔 건너뛴다
            continue
        if getattr(w, 'sourcing_order_number', None):
            continue  # 이미 산 주문
        category = classify(jstate, updated_at, agent, reason, w)
        if category not in ALLOWED_CATEGORIES:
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

[먼저 읽을 것]
1. supervisor/SUPERVISOR.md 전체 — 규칙·금지·함정이 다 들어 있다. 어기지 마라.
2. AGENTS.md 와 CLAUDE.md(있으면).
3. 이 주문의 증거: events.sqlite 의 마지막 이벤트, evidence/ 폴더의 화면 캡처, logs/ 의 최근 하네스 로그(주문번호로 검색).

[할 일]
1. 원인을 직접 확인한다(추측 금지). 쿠폰·옵션·주소·주문서 읽기 오류 같은 '결제 전' 문제만 고친다.
2. 코드(src/ 또는 site-scripts/)를 고친다. 시험을 추가·실행한다(관련 시험만, `.venv\\Scripts\\python.exe -m pytest tests -q -k <키워드>`).
3. 앱에서 실제 화면을 시험해야 하면 먼저 `.venv\\Scripts\\python.exe -X utf8 C:\\Users\\canno\\samba-claude-tools\\hold_on.py` 로 새 작업 시작을 막고, 끝나면 반드시 `hold_off.py` 로 푼다. 시험 레인 이름은 `claude-diag-...` 만 쓴다. 결제는 절대 누르지 않는다.
4. 하네스는 소스에서 실행된다 — 고친 뒤 `.venv\\Scripts\\python.exe -X utf8 C:\\Users\\canno\\samba-claude-tools\\safe_restart2.py` 로 재시작한다(실행 중 작업이 끝나길 기다린다). 재시작 뒤 1~2분 기다려 하네스가 다시 떴는지 확인한다.
5. 재큐: `bash C:/Users/canno/.hermes/scripts/samba_check/run.sh requeue_safe.py {order_no} --reason "<한 줄 근거>"` — 이 도구가 결제 후·취소 주문을 거부한다. 거부되면 억지로 넣지 말고 이유를 보고한다.
6. 재큐 후 3분 안에 그 주문이 다음 단계로 넘어갔는지 jobs.sqlite 로 확인한다(읽기 전용).
7. 고친 파일은 `git add <고친 파일만>` 후 한국어로 커밋한다(메시지 끝에 `Co-Authored-By: Claude <noreply@anthropic.com>`). **git push 는 절대 하지 않는다.**

[절대 금지]
- 결제·재결제, 결제 비밀번호·로그인 비밀번호 입력, 카카오 미승인 상태에서 다른 수단으로 전환.
- 주문 취소, 대체 판매처로 구매, 사이즈·색을 바꿔 구매, 마진 기준·정책 변경.
- 결제 여부가 불확실하면(소싱 번호·결제 완료 기록이 하나라도 보이면) 아무것도 재큐하지 말고 RESULT: needs_user.
- 실제로 품절이거나 사람이 정해야 하는 일이면 코드를 억지로 고치지 말고 RESULT: needs_user.
- 하네스 계정·레인(탭)에서 하네스가 도는 중에 시험하기(3번의 hold_on 없이는 금지).
- 같은 원인으로 이미 고쳤는데 또 같은 곳에서 멈췄다면 같은 수정을 반복하지 말고 RESULT: needs_user 로 이유를 쓴다.

[끝낼 때]
마지막 두 줄을 정확히 이렇게 쓴다(한 줄씩):
RESULT: fixed_requeued | needs_user | not_fixed
SUMMARY: <원인과 고친 것을 초등학생도 알게 한두 문장, 숫자는 천 단위 콤마>
"""


def run_claude(order_no: str, agent: str, reason: str, category: str, attempt: int) -> tuple[int, str]:
    from samba_agent.llm.auth import fallback_tokens  # noqa: PLC0415

    prompt = PROMPT.format(
        order_no=order_no,
        agent=agent,
        category=category,
        reason=reason[:700],
        attempt=attempt,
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
        '--max-turns',
        '80',
    ]
    last = (1, '')
    for tok in tokens[:1] or ['']:  # 첫 토큰만 쓴다(나머지는 조직이 막아 둔 계정)
        env = {**os.environ, 'CLAUDE_CODE_OAUTH_TOKEN': tok} if tok else dict(os.environ)
        try:
            r = subprocess.run(
                cmd, cwd=str(ROOT), env=env, capture_output=True, text=True, encoding='utf-8', timeout=RUN_TIMEOUT_S
            )
            last = (r.returncode, (r.stdout or '') + (('\n[stderr]\n' + r.stderr) if r.stderr else ''))
        except subprocess.TimeoutExpired as e:
            out = e.stdout.decode('utf-8', 'replace') if isinstance(e.stdout, bytes) else (e.stdout or '')
            last = (124, out + '\n[시간 초과]')
    return last


def main() -> int:
    if OFF_FILE.exists():
        return 0
    RUN_DIR.mkdir(exist_ok=True)
    state = load_json(STATE_FILE, {})
    today = (now_utc() + dt.timedelta(hours=9)).strftime('%Y-%m-%d')
    if state.get('day') != today:
        state['day'], state['runs'] = today, 0
    if state.get('runs', 0) >= MAX_RUNS_PER_DAY:
        return 0
    if not acquire_lock():
        return 0
    try:
        if code_recently_edited():
            return 0
        cand = pick_candidate(state)
        if not cand:
            return 0
        order_no, jid, agent, reason, category = cand
        rec = state.setdefault('orders', {}).setdefault(order_no, {'attempts': 0})
        rec['attempts'] += 1
        rec['last_at'] = now_utc().isoformat()
        state['runs'] = state.get('runs', 0) + 1
        STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding='utf-8')
        log({'event': 'start', 'order_no': order_no, 'category': category, 'agent': agent, 'reason': reason[:200], 'attempt': rec['attempts']})
        rc, out = run_claude(order_no, agent, reason, category, rec['attempts'])
        stamp = (now_utc() + dt.timedelta(hours=9)).strftime('%Y%m%d-%H%M%S')
        (RUN_DIR / f'{stamp}-{re.sub(r"[^0-9A-Za-z:_-]", "_", order_no)}.txt').write_text(out, encoding='utf-8')
        result = (re.findall(r'^RESULT:\s*(\S+)', out, re.M) or ['unknown'])[-1]
        summary = (re.findall(r'^SUMMARY:\s*(.+)$', out, re.M) or [''])[-1]
        rec['result'] = result
        STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding='utf-8')
        log({'event': 'done', 'order_no': order_no, 'rc': rc, 'result': result, 'summary': summary[:300]})
        print(f'{order_no}: {result} {summary[:120]}')
        return 0
    finally:
        release_lock()


if __name__ == '__main__':
    raise SystemExit(main())
