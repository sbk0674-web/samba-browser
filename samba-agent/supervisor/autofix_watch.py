r"""autofix_watch.py — 멈춘 주문을 Claude 가 고치고 재큐한다(일본 주문만 제외, 마진 미달·품절은 판정이 틀렸는지 확인). **andrew 가 시킬 때만** 돈다.

스스로 돌지 않는다(예약 작업 없음). andrew 가 `samba_check\autofix_run.py <삼바 주문번호>` 로 한 건씩 시킨다.
2026-12-05: andrew(SSH = 화면 없는 0번 세션)는 요청 파일(supervisor\autofix_request.json)만 쓰고, 화면 세션의
SAMBA Watchdog(scripts\samba-watchdog.ps1)이 `--from-request` 로 띄운다. 0번 세션에서 직접 띄운 수리는 거부한다(session_reject).
  python supervisor/autofix_watch.py --from-request <파일>  # 감시자 전용 — 요청 파일을 읽고 지운 뒤 그 주문을 고친다
  python supervisor/autofix_watch.py --candidates          # 시킬 만한 주문 목록만 본다(읽기 전용, 개수 제한 없음)
  python supervisor/autofix_watch.py --check <삼바 주문번호> # 그 주문 1건만 대상인지 본다(읽기 전용, 대상이면 종료코드 0)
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
import time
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
# 수리기가 셸 명령을 하나도 못 돌린 실행(runner_failed)은 주문 시도로 치지 않고 돌려준다 — 같은 주문에 이 횟수까지만(무한 반복 방지).
# 2026-12-03~04 Codex 수리 4건이 명령 실행기가 안 떠 2~4분 만에 not_fixed 로 끝나 주문마다 1번뿐인 시도를 써 버렸다.
MAX_RUNNER_REFUNDS = 2
MAX_RUNS_PER_DAY = 40
RUN_TIMEOUT_S = 60 * 60
# 시간 초과로 끊은 Claude 의 남은 출력을 받으려고 기다리는 시간. 끝났든 아니든 잠금은 유지한다 —
# Windows 에서는 부모(claude)가 끝나도 자식 트리(node·bash·python·git)가 살아 코드를 계속 고칠 수 있다.
KILL_WAIT_S = 60
TASKKILL_WAIT_S = 30  # Windows 자식 트리 끊기(taskkill /T /F) 기다리는 시간 — 성공해도 종료 증거로 쓰지 않는다
# Claude 가 오류로 끝났을 때 Codex 로 넘기기 전 자식 트리 종료 증명(Windows Job Object, 사용자 2026-12-07).
CREATE_SUSPENDED = 0x00000004  # Job 에 넣기 전엔 Claude 가 한 줄도 못 돌게(자식을 못 띄우게) 멈춘 채 만든다
JOB_EXIT_WAIT_S = 10  # Claude 종료 뒤 Job 안 프로세스가 0 이 되길 기다리는 시간 — 넘으면 잠금 유지·needs_user·Codex 전환 보류
# 수리 기본값: Sonnet 5.5 · high(사용자 2026-12-05, 추론 강도 high 초과 금지).
REPAIR_MODEL = 'claude-sonnet-5-5'
REPAIR_FALLBACK_MODEL = 'claude-sonnet-5-5'
REPAIR_EFFORT = 'high'
# 일본 주문(JP_MANUAL) 말고는 전부 본다(사용자 2026-11-29). 마진 미달·품절은 '판정이 맞는지' 먼저 확인한다 — 진짜면 취소(하네스가 이미 취소중으로 둔다),
# 29CM 처럼 쿠폰·적립금·가격을 잘못 읽어 틀린 판정이면 코드를 고치고 되살린다. 삼바에서 이미 끝난 잡(WAVE_DONE)은 닫기만 하면 된다
# 2026-12-03: 20건 넘는 주문 접수를 열면서 결제 미확정(PAY_UNKNOWN)·취소(WAVE_CANCEL)는 이번 범위에서 전부 막는다(독립 검토 지적)
ALLOWED_CATEGORIES = {'OPTION', 'OTHER', 'LOGIN', 'LOTTE_PROFILE_REVIEW', 'KAKAO_EXPIRED', 'RUN_STUCK', 'MARGIN'}
# 결제 여부가 불확실하다는 사유 — pay_guard 기록이 비어 있어도 막는다(classify 의 PAY_UNKNOWN 판정 문구와 같다)
PAY_UNKNOWN_WORDS = ('결제 여부 미확정', '재결제 금지')
# 삼바 주문이 '미발주'로 확인될 때만 손댄다. payer.WAVE_PENDING_STATUS 와 같은 값 — 그 밖의 상태·빈 값은 전부 막는다
WAVE_UNORDERED_STATUSES = frozenset({'pending'})
# 삼바 상세 응답에 실제로 있어야 하는 필드(기본값으로 채워진 것은 인정하지 않는다)
WAVE_REQUIRED_FIELDS = ('id', 'order_number', 'status', 'sourcing_order_number', 'cost')
_MISSING = object()
# 사람이 정해야 하는 사유 — 코드를 고칠 일이 아니다
USER_DECISION_WORDS = ('일본 주문',)
# 일본 주문 — 사유·에이전트·분류와 상관없이 삼바 응답 원본으로 막는다(2026-12-03 검토).
# classify 의 JP_MANUAL 은 '스크립트 미작성' 사유일 때만 붙어, 옵션·로그인 같은 일반 사유의 일본 주문이 OPTION 등으로 통과했다.
# supervise_diff.JP_SITES 와 같은 값 + 이름에 JP·JAPAN 이 든 소싱처 전부
JP_SITE_CODES = frozenset({'ABCMART_JP', 'GRANDSTAGE_JP', 'SNKRDUNK', 'ATMOS'})
JP_SITE_RE = re.compile(r'(?:^|[^A-Z])(?:JP|JPN|JAPAN)(?:$|[^A-Z])|SNKRDUNK|ATMOS|일본|日本')
JP_HOST_WORDS = ('snkrdunk', 'atmos-tokyo', 'abc-mart.net', 'gs-abc-mart', 'grandstage')
# 일본 표시를 찾는 응답 원본 필드(문자열만 본다). 상품명은 '일본 한정' 같은 문구가 흔해 보지 않는다
JP_TEXT_FIELDS = ('source_site', 'source_seller', 'seller', 'sales_channel_alias', 'channel_name', 'action_tag')
JP_AGENT_WORDS = ('jp', 'japan', 'snkrdunk', 'atmos')
JP_REASON_RE = re.compile(r'일본|日本|japan|(?:^|[^A-Za-z])JP(?:$|[^A-Za-z])', re.IGNORECASE)
# 마켓 취소 — GET /orders/{id} 원본에 shipping_status(판매처 동기화 값)가 실린다(tools/audit_naver_costs.py 보존 대조 목록).
# WaveOrderDetail 은 extra='ignore' 라 이 값을 버리므로 원본 dict 로 본다. 필드가 없거나 문자열이 아니면 막는다(fail closed)
MARKET_STATUS_FIELD = 'shipping_status'
MARKET_CANCEL_WORDS = ('취소', '반품', '교환', '환불', '반송', '클레임', '철회', 'cancel', 'return', 'refund', 'exchange', 'claim')
# 키 이름에 이 말이 든 필드(cancel_requested_at·cancelled_at·claim_status 등)는 값이 있으면 막는다 — 백엔드 이름을 다 몰라도 막히게
MARKET_CANCEL_KEY_WORDS = ('cancel', 'claim', 'refund', 'return')
# 조회 주소에 넣는 행 id — 경로·질의 문자(/ ? # % 공백 등)가 있으면 조회하지 않는다
WAVE_KEY_RE = re.compile(r'[A-Za-z0-9_\-]+')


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


_lock_content: str | None = None  # 이 프로세스가 만든 잠금 내용 — 이것과 같을 때만 지운다


def lock_is_stale() -> bool:
    """잠금이 실행 제한보다 오래됐는가(알림용 — 지우지는 않는다)."""
    try:
        return (now_utc().timestamp() - LOCK_FILE.stat().st_mtime) > RUN_TIMEOUT_S + 300
    except OSError:
        return False


def acquire_lock(order_no: str = '') -> bool:
    """한 번에 하나만 돈다. 이미 있는 잠금은 오래됐어도 지우지 않는다 — 다른 프로세스 것일 수 있다(2026-12-03).

    죽은 잠금은 사람이 확인하고 치운다(status 에 '오래된 잠금'으로 보인다).
    """
    global _lock_content
    content = f'{os.getpid()}|{order_no}'  # 수리 중인 주문번호 — 재큐 도구는 이 주문만 막는다
    try:
        fd = os.open(str(LOCK_FILE), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except OSError:
        return False
    try:
        os.write(fd, content.encode('utf-8'))
    finally:
        os.close(fd)
    _lock_content = content
    return True


def release_lock() -> None:
    """내가 만든 잠금일 때만 지운다(내용이 다르면 다른 프로세스 것 — 그대로 둔다)."""
    global _lock_content
    if _lock_content is None:
        return
    try:
        if LOCK_FILE.read_text(encoding='utf-8') == _lock_content:
            LOCK_FILE.unlink()
    except OSError:
        pass
    finally:
        _lock_content = None


class StateError(Exception):
    """상태 파일을 읽을 수 없다 — 한도를 모르니 거부한다."""


def load_state_strict() -> dict:
    """상태 파일 읽기(없으면 빈 상태). 깨졌거나 못 읽으면 StateError — 한도가 0 으로 초기화된 것처럼 보이면 안 된다."""
    if not STATE_FILE.exists():
        return {}
    try:
        data = json.loads(STATE_FILE.read_text(encoding='utf-8'))
    except (OSError, ValueError) as e:
        raise StateError(f'상태 파일을 읽지 못했다: {type(e).__name__}') from e
    if not isinstance(data, dict) or not isinstance(data.get('orders', {}), dict):
        raise StateError('상태 파일 형식이 아니다')
    return data


def wave_block_reason(w, order_no: str | None, wave_id: str | None) -> str | None:
    """삼바 조회값이 '요청한 그 행의 실제 미발주'로 확인되지 않으면 막는 사유. 어떤 분류보다 먼저 본다(fail closed).

    - 조회값 없음, 또는 Pydantic 모델이 아니라 응답에 실제로 온 필드를 알 수 없음 → 막는다
    - 응답에 id·order_number·status·sourcing_order_number·cost 가 실제로 없으면 막는다.
      WaveOrderDetail 은 빠진 필드를 기본값(None·'')으로 채우므로 getattr 로는 '없음'과 '비어 있음'을 못 가른다
      (2026-12-03 검토) — model_fields_set 으로 응답에 있었는지 본다. 값이 null 로 명시된 것은 '없음'으로 인정한다
    - 잡의 주문번호·행 id 가 없거나, 응답의 order_number·id 와 정확히 같지 않으면 막는다(다른 주문·다른 행)
    - 소싱 주문번호가 있으면 상태와 상관없이 막는다(pending 이어도 이미 산 주문일 수 있다)
    - 원가가 0 이 아닌 값으로 기록돼 있으면 막는다(기입이 끝난 주문)
    - 상태가 미발주(pending)가 아니면 막는다(취소중·취소·배송 등 전부)
    """
    if w is None:
        return '삼바 조회값 없음'
    fields_set = getattr(w, 'model_fields_set', None)
    if not isinstance(fields_set, (set, frozenset)):
        return '삼바 조회값의 응답 필드를 확인할 수 없음'
    missing = [f for f in WAVE_REQUIRED_FIELDS if f not in fields_set]
    if missing:
        return f'삼바 응답에 필드 없음({",".join(missing)})'
    if not isinstance(order_no, str) or not order_no:
        return '잡 주문번호 없음'
    if not isinstance(wave_id, str) or not wave_id:
        return '잡 행 id 없음'
    resp_no = getattr(w, 'order_number', _MISSING)
    resp_id = getattr(w, 'id', _MISSING)
    if not isinstance(resp_no, str) or not resp_no or resp_no != order_no:
        return '삼바 응답 주문번호가 요청과 다름'
    if not isinstance(resp_id, str) or not resp_id or resp_id != wave_id:
        return '삼바 응답 행 id 가 요청과 다름'
    status = getattr(w, 'status', _MISSING)
    sourcing_no = getattr(w, 'sourcing_order_number', _MISSING)
    cost = getattr(w, 'cost', _MISSING)
    if status is _MISSING or sourcing_no is _MISSING or cost is _MISSING:
        return '삼바 조회값 불완전(필드 없음)'
    if not isinstance(status, str) or not status.strip():
        return '삼바 상태 비어 있음'
    if sourcing_no is not None and (not isinstance(sourcing_no, str) or sourcing_no.strip()):
        return '소싱 주문번호 있음'
    if cost is not None:
        try:
            if float(cost) != 0:
                return '원가 기록 있음'
        except (TypeError, ValueError):
            return '원가 값 이상'
    if status.strip().lower() not in WAVE_UNORDERED_STATUSES:
        return f'미발주 상태 아님({status.strip()[:30]})'
    return None


def japan_block_reason(raw, agent: str | None, reason: str | None, job_error: str | None = None) -> str | None:
    """일본 주문이거나 일본인지 확인할 수 없으면 막는 사유. 사유 문구·에이전트·분류와 독립으로 응답 원본을 본다(fail closed).

    - 원본이 dict 가 아니면 막는다
    - 원본 source_site 가 없거나 문자열이 아니거나 비어 있으면 막는다. WaveOrder 모델은 빈 소싱처를 상품명으로
      추정해 채우므로(_infer_source) 모델 값이 아니라 원본 값을 본다
    - 소싱처 코드·판매처·채널·태그에 JP·JAPAN·일본·SNKRDUNK·ATMOS 가 있으면 막는다
    - 소싱 주소 호스트가 .jp 이거나 일본 사이트면 막는다(주소가 문자열이 아니면 막는다)
    - 에이전트 이름에 jp·snkrdunk·atmos, 사유·잡 오류에 일본·JP 가 있으면 막는다
    """
    if not isinstance(raw, dict):
        return '삼바 응답 원본 없음 — 일본 여부 확인 불가'
    site = raw.get('source_site', _MISSING)
    if site is _MISSING or not isinstance(site, str) or not site.strip():
        return '소싱처 비어 있음 — 일본 여부 확인 불가'
    if site.strip().upper() in JP_SITE_CODES:
        return f'일본 소싱처({site.strip()[:30]})'
    for f in JP_TEXT_FIELDS:
        v = raw.get(f)
        if v is None:
            continue
        if not isinstance(v, str):
            return f'{f} 값 이상 — 일본 여부 확인 불가'
        if JP_SITE_RE.search(v.upper()):
            return f'일본 표시({f})'
    url = raw.get('source_url')
    if url is not None:
        if not isinstance(url, str):
            return 'source_url 값 이상 — 일본 여부 확인 불가'
        m = re.match(r'\s*(?:[a-zA-Z][a-zA-Z0-9+.-]*:)?//([^/?#\s]+)', url)
        host = (m.group(1) if m else '').rsplit('@', 1)[-1].split(':', 1)[0].lower().rstrip('.')
        if host.endswith('.jp') or any(w in host for w in JP_HOST_WORDS):
            return '일본 사이트 주소'
    return japan_job_reason(agent, reason, job_error)


def japan_job_reason(agent: str | None, reason: str | None, job_error: str | None = None) -> str | None:
    """잡 쪽(에이전트·사유·잡 오류)의 일본 표시 — 삼바 조회 전에도 본다."""
    a = agent.lower() if isinstance(agent, str) else ''
    if any(w in a for w in JP_AGENT_WORDS):
        return '일본 에이전트'
    for text in (reason, job_error):
        if isinstance(text, str) and JP_REASON_RE.search(text):
            return '사유에 일본 표시'
    return None


def _truthy_value(v) -> bool:
    """값이 '있음'인가 — None·빈 문자열(공백뿐)·0·False·빈 목록은 없음."""
    if v is None or v is False:
        return False
    if isinstance(v, str):
        return bool(v.strip())
    if isinstance(v, (int, float)):
        return v != 0
    if isinstance(v, (list, tuple, dict, set)):
        return bool(v)
    return True  # 모르는 모양은 있음으로(fail closed)


def market_cancel_block_reason(raw) -> str | None:
    """마켓(판매처) 쪽 취소·반품·교환이거나 그걸 확인할 수 없으면 막는 사유(fail closed).

    삼바 status 가 pending 이어도 마켓이 이미 취소로 돌린 미이행 주문이 있다(intake._settle_market_cancelled 가 나중에
    취소중으로 정리하는 것들). 그 사이 수리·재큐하면 취소된 주문을 산다.
    - 원본이 dict 가 아니면 막는다
    - shipping_status 필드가 응답에 없거나(모르는 판) 문자열·null 이 아니면 막는다
    - shipping_status 에 취소·반품·교환·환불 등이 들어 있으면 막는다
    - 키 이름에 cancel·claim·refund·return 이 든 최상위 필드(cancel_requested_at 등)에 값이 있으면 막는다
    """
    if not isinstance(raw, dict):
        return '삼바 응답 원본 없음 — 마켓 취소 여부 확인 불가'
    if MARKET_STATUS_FIELD not in raw:
        return f'삼바 응답에 {MARKET_STATUS_FIELD} 없음 — 마켓 취소 여부 확인 불가'
    ss = raw[MARKET_STATUS_FIELD]
    if ss is not None and not isinstance(ss, str):
        return f'{MARKET_STATUS_FIELD} 값 이상'
    low = (ss or '').lower()
    if any(w in low for w in MARKET_CANCEL_WORDS):
        return f'마켓 취소·반품 상태({(ss or "").strip()[:30]})'
    for k, v in raw.items():
        if isinstance(k, str) and any(w in k.lower() for w in MARKET_CANCEL_KEY_WORDS) and _truthy_value(v):
            return f'마켓 취소 표시 필드 있음({k[:40]})'
    return None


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


_JOB_COLUMNS = "SELECT id, order_no, wave_id, state, updated_at, coalesce(error,'') FROM jobs WHERE state IN ('needs_ai','failed')"


def _load_job_rows(order_no: str | None = None) -> list[tuple]:
    """멈춘 잡 행(읽기 전용). 주문번호를 주면 그 주문 행만 — 판정 조건은 행마다 독립이라 전체에서 고르는 것과 같다.

    읽고 바로 닫는다(커서를 연 채 느린 삼바 호출을 하면 하네스 쓰기가 막힌다).
    """
    jdb = sqlite3.connect('file:jobs.sqlite?mode=ro', uri=True, timeout=30)
    try:
        if order_no is None:
            return jdb.execute(_JOB_COLUMNS + ' ORDER BY updated_at ASC').fetchall()
        return jdb.execute(_JOB_COLUMNS + ' AND order_no=? ORDER BY updated_at ASC', (order_no,)).fetchall()
    finally:
        jdb.close()


def _evaluate_row(row: tuple, state: dict, last_reason_fn, classify_fn, pay_unresolved_fn, get_wave_order):
    """잡 한 행이 수리 대상인가 — 맞으면 (order_no, job_id, agent, reason, category), 아니면 None.

    조건(예전 pick_candidate 보다 엄격, 완화 금지): 멈춘 지 SETTLE_S 이상·LOOKBACK_H 이내, 주문별 시도 한도·재시도 간격,
    사유 없음·일본 주문 제외, 결제 미확정 사유·결제 시도 미해결 제외, 삼바 조회 실패 제외,
    행 id 없는 잡 제외, 삼바 조회값이 그 행의 미발주로 확인되지 않으면(없음·응답 필드 누락·주문번호/행 id 불일치·소싱번호·원가·
    pending 아님) 분류 전에 제외, 허용 분류만(취소·결제 미확정 없음).
    2026-12-03: 일본 주문(응답 원본 소싱처·판매처·주소·에이전트·사유·잡 오류)과 마켓 취소(shipping_status·cancel_* 필드)는
    사유·분류와 독립으로 응답 원본(dict)에서 막는다. 소싱처·shipping_status 가 응답에 없으면 확인 불가로 막는다.
    여기서 나는 예상 밖 오류(사유·결제 기록·분류)는 잡지 않는다 — 부르는 쪽이 거부(fail closed)로 처리한다.
    """
    jid, order_no, wave_id, jstate, updated_at, job_err = row
    try:
        t = dt.datetime.fromisoformat(updated_at)
        if t.tzinfo is None:
            t = t.replace(tzinfo=dt.timezone.utc)
    except (TypeError, ValueError):
        return None
    age = (now_utc() - t).total_seconds()
    if age < SETTLE_S or age > LOOKBACK_H * 3600:
        return None
    rec = state.get('orders', {}).get(order_no, {})
    if rec.get('attempts', 0) >= MAX_ATTEMPTS_PER_ORDER:
        return None
    if rec.get('last_at') and (now_utc() - dt.datetime.fromisoformat(rec['last_at'])).total_seconds() < RETRY_GAP_MIN * 60:
        return None
    agent, reason = last_reason_fn(jid)
    if not reason or any(w in reason for w in USER_DECISION_WORDS):
        return None
    if any(w in reason for w in PAY_UNKNOWN_WORDS):
        return None  # 결제 미확정 사유 — pay_guard 기록이 비어 있어도 막는다
    if pay_unresolved_fn(order_no, wave_id):
        return None  # 결제 시도가 풀리지 않은 주문은 수리·재큐하지 않는다(중복 결제 방지)
    if not isinstance(wave_id, str) or not wave_id:
        return None  # 행 id 없는 잡 — 상품주문번호만으로는 어느 행인지 확정 못 한다(한 번호에 행 여럿)
    if not WAVE_KEY_RE.fullmatch(wave_id):
        return None  # 주소에 그대로 넣을 수 없는 행 id(경로·질의 문자) — 다른 주문을 조회할 수 있어 막는다
    # 일본 표시가 사유·에이전트·잡 오류에 있으면 조회 전에 막는다(분류와 무관)
    if japan_job_reason(agent, reason, job_err):
        return None
    try:
        raw = get_wave_order(wave_id)  # GET /orders/{행 id} 응답 원본(dict) — 모델이 버리는 shipping_status 등을 본다
    except Exception:  # noqa: BLE001 — 삼바 조회 실패면 이번엔 건너뛴다
        return None
    # 일본·마켓 취소는 응답 원본으로, 어떤 분류보다 먼저 막는다(fail closed)
    if japan_block_reason(raw, agent, reason, job_err):
        return None
    if market_cancel_block_reason(raw):
        return None
    try:
        from samba_agent.wave.client import WaveOrderDetail  # noqa: PLC0415

        w = WaveOrderDetail.model_validate(raw)  # get_order 와 같은 모델 — model_fields_set 이 '응답에 실제로 온 필드'다
    except Exception:  # noqa: BLE001 — 모델로 못 읽는 응답은 막는다
        return None
    if wave_block_reason(w, order_no, wave_id):
        return None  # 미발주로 확인 안 됨 — 분류보다 먼저 막는다
    category = classify_fn(jstate, updated_at, agent, reason, w)
    if category not in ALLOWED_CATEGORIES:
        return None
    return order_no, jid, agent, reason, category


def _scan_candidates(state: dict, order_no: str | None = None, first_only: bool = False) -> list[tuple]:
    """멈춘 잡을 한 번씩만 훑어 수리 대상을 모은다(개수 제한 없음). 같은 주문은 오래된 첫 적격 행 하나만."""
    from supervise_diff import classify, last_reason  # noqa: PLC0415

    from samba_agent.__main__ import make_wave  # noqa: PLC0415
    from samba_agent.settings import load_settings  # noqa: PLC0415

    rows = _load_job_rows(order_no)
    if not rows:
        return []
    wave_box: list = []

    def get_wave_order(key: str):
        """GET /orders/{행 id} 응답 원본(dict). WaveClient.get_order 와 같은 호출(조회만)이되 모델로 바꾸기 전 값을 준다.

        get_order 는 WaveOrderDetail(extra='ignore')로 바꿔 shipping_status·cancel_* 를 버린다 — 마켓 취소를 못 본다.
        """
        if not wave_box:
            wave_box.append(make_wave(load_settings()))  # 삼바 클라이언트 생성 실패는 그대로 올린다(fail closed)
        request = getattr(wave_box[0], '_request', None)
        if not callable(request):
            raise RuntimeError('삼바 클라이언트에 원본 조회가 없다')
        return request('GET', f'/orders/{key}')

    out: list[tuple] = []
    seen: set[str] = set()
    edb = sqlite3.connect('file:events.sqlite?mode=ro', uri=True, timeout=30)
    try:
        for row in rows:
            if row[1] in seen:
                continue  # 같은 주문의 다른 잡 행 — 이미 대상으로 잡았다(중복 제외)
            c = _evaluate_row(row, state, lambda jid: last_reason(edb, jid), classify, pay_guard.unresolved, get_wave_order)
            if not c:
                continue
            out.append(c)
            seen.add(c[0])
            if first_only:
                break
    finally:
        edb.close()
    return out


def pick_candidate(state: dict):
    """고칠 만한 멈춘 잡 1건. (order_no, job_id, agent, reason, category) 또는 None."""
    found = _scan_candidates(state, first_only=True)
    return found[0] if found else None


def check_candidate(state: dict, order_no: str):
    """그 주문 하나만 수리 대상인지 본다(목록 개수와 상관없이). 대상이면 튜플, 아니면 None.

    목록(list_candidates)과 같은 조건이다. 예상 밖 오류는 부르는 쪽이 거부로 처리한다.
    """
    if not isinstance(order_no, str) or not order_no.strip() or order_no.startswith('-'):
        return None
    found = _scan_candidates(state, order_no=order_no, first_only=True)
    if not found or found[0][0] != order_no:
        return None
    return found[0]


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
- 사이즈표·옵션 안내가 **그림(이미지)** 이면 그 그림 파일을 내려받아(읽기 전용, `supervisor/autofix_runs/` 아래) Read 도구로 직접 열어 읽는다. '그림이라 못 읽었다'는 이유로 needs_user 금지(사장님 2026-12-07). 표에서 주문 옵션(예: `베이지 M`)이 소싱처 옵션 하나(예: 090)에 딱 맞으면 그 옵션 재고로 판정한다 — 이건 사이즈를 바꾸는 게 아니라 같은 사이즈를 찾는 것이다. 표를 읽었는데도 두 칸에 걸치거나 표가 없을 때만 RESULT: needs_user 로 읽은 표 내용을 그대로 적는다.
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
    from samba_agent.ops.repair_provider import claude_quota_refused

    # 수리 순서: 1순위 Claude Code, 2순위 Codex(사용자 2026-12-05). SAMBA_CODEX_REPAIR_UNTIL 기한이 있어도 Codex 가 먼저 나서지 않는다.
    # Codex 는 한 번만, 세 경우에만 쓴다(사용자 2026-12-07 — 한도·로그인·실행 오류로 끝나면 Codex 전환):
    #  1) 띄우기 전 한도 확인에서 Claude 가 거절됐을 때  2) Popen 자체가 OSError 로 실패했을 때(아무것도 뜨지 않았다)
    #  3) Claude 가 정상 종료했지만 오류(종료코드 0 아님·RESULT 줄 없음)로 끝났고, 자식 트리까지 전부 끝났다고 입증됐을 때
    # 잠금 규칙(사용자 2026-12-07): Claude 프로세스가 한 번이라도 떴으면, 자식 트리 종료가 입증될 때만(Windows Job Object 의
    # 살아 있는 프로세스 0) 잠금을 푼다. 입증 못 하면(윈도우 아님·Job 생성·배정 실패·조회 실패·자식 생존·예외·시간 초과)
    # 결과가 무엇이든(종료코드 0·RESULT 줄 있음 포함) _keep_lock·needs_user·Codex 전환 금지. 부모가 끝났다고 자식이 0 이라고 추측하지 않는다.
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
    tok = tokens[0] if tokens else ''  # 첫 토큰만 쓴다(나머지는 조직이 막아 둔 계정)
    env = {**os.environ, 'CLAUDE_CODE_OAUTH_TOKEN': tok} if tok else dict(os.environ)
    try:
        original_lock = LOCK_FILE.stat()
    except OSError:
        return 1, 'RESULT: needs_user\nSUMMARY: 주문 잠금을 확인할 수 없어 수리 시작 중단'
    refused = claude_quota_refused(REPAIR_MODEL, env)
    if not _owns_order_lock(order_no, original_lock) or OFF_FILE.exists():
        return 1, 'RESULT: needs_user\nSUMMARY: 자동 수리 중지 또는 주문 잠금 변경으로 수리 시작 중단'
    if refused:
        rc, output = _run_codex_repair(prompt)
        return rc, '[Claude 한도 거절 → Codex 수리]\n' + output
    try:
        proc, job = _start_claude(cmd, env)
    except OSError as e:
        # Popen 자체가 실패했다(실행 파일 없음·권한 등) — 아무것도 뜨지 않았으니 Codex 로 한 번만 넘긴다(사용자 2026-12-07).
        # _start_claude 는 Popen 이 프로세스를 돌려준 뒤에는 OSError 를 올리지 않는다(아래 Exception 으로 온다).
        # 넘기기 직전에 꺼짐 스위치와 잠금 소유를 다시 본다 — 시작을 기다리는 사이 사용자가 껐거나 잠금이 바뀌었을 수 있다.
        started = f'[Claude 시작 실패: {type(e).__name__}: {str(e)[:200]}]'
        if OFF_FILE.exists() or not _owns_order_lock(order_no, original_lock):
            return 1, started + '\nRESULT: needs_user\nSUMMARY: Claude 시작 실패 — 자동 수리 중지 또는 주문 잠금 변경으로 Codex 전환 중단'
        rc, output = _run_codex_repair(prompt)
        return rc, '[Claude 시작 실패 → Codex 수리]\n' + started + '\n---\n' + output
    except Exception as e:  # noqa: BLE001 — OSError 아닌 시작 오류·시작 뒤 Job 배정 오류: 떴는지·자식이 있는지 모른다
        _keep_lock()
        return 1, (
            f'[Claude 시작 오류: {type(e).__name__}: {str(e)[:200]}]'
            '\nRESULT: needs_user\nSUMMARY: Claude 시작 중 오류 — 프로세스가 떴는지 몰라 잠금 유지, Codex 전환·추가 수리 금지'
        )
    except BaseException:
        _keep_lock()  # 시작 중 인터럽트 — 떴는지 모른다
        raise
    # 여기부터 Claude 가 떴다. 자식 트리 종료가 입증되지 않은 채 빠져나가는 모든 길(예외·시간 초과·조회 실패·자식 생존·
    # 정상 결과)에서 잠금을 남긴다 — run_order 의 finally: release_lock() 이 잠금을 지우면 남은 자식 트리와 다음 수리가 겹친다.
    try:
        exited, rc, output = _wait_claude(proc)
        # 시간 초과·종료 미확인은 Job 이 비었다고 나와도 잠금 유지 — 조회하지 않는다
        unproven = _claude_tree_exited(job) if exited else None
    except BaseException:
        _keep_lock()
        raise
    finally:
        _job_close(job)  # 핸들만 닫는다 — 안의 프로세스는 죽이지 않는다
    if not exited:
        _keep_lock()
        return 124, (
            output
            + '\nRESULT: needs_user\nSUMMARY: Claude 수리 시간 초과 또는 종료 미확인 — 자식 프로세스가 남았을 수 있어 잠금 유지, Codex 전환·추가 수리 금지'
        )
    reported = rc == 0 or bool(re.search(r'^RESULT:\s*\S', output, re.M))
    if unproven:
        # 부모는 끝났지만 자식 트리 종료를 입증 못 했다 — 결과 줄이 있어도(fixed_requeued 라도) 잠금 유지·Codex 금지
        _keep_lock()
        how = f'Claude 종료(종료코드 {rc}, 결과 줄 있음)' if reported else f'Claude 오류 종료(종료코드 {rc}, 결과 줄 없음)'
        return rc, output + f'\nRESULT: needs_user\nSUMMARY: {how} — 자식 트리 종료 미입증, 잠금 유지·Codex 전환 보류: {unproven}'
    # 자식 트리까지 끝났다고 입증됐다 — 잠금은 run_order 가 평소처럼 푼다
    if reported:
        return rc, output  # Claude 가 끝까지 보고했다(종료코드 0 또는 결과 줄 있음). 그대로 돌려준다
    # 오류 종료(한도·로그인·실행 오류 등, 결과 줄 없음) + 트리 종료 입증 — Codex 로 한 번 넘긴다
    if OFF_FILE.exists() or not _owns_order_lock(order_no, original_lock):
        return rc, output + '\nRESULT: needs_user\nSUMMARY: Claude 오류 종료 — 자동 수리 중지 또는 주문 잠금 변경으로 Codex 전환 중단'
    codex_rc, codex_out = _run_codex_repair(prompt)
    return codex_rc, f'[Claude 오류 종료(종료코드 {rc}) · 자식 트리 종료 확인 → Codex 수리]\n' + output + '\n---\n' + codex_out


def _start_claude(cmd: list, env: dict):
    """Claude 를 띄운다. (proc, job) — job 은 Claude 와 그 자식 전부가 든 Windows Job Object, 없으면 None(종료 입증 불가).

    Windows: 멈춘 채(CREATE_SUSPENDED) 만들어 Job 에 넣은 뒤 재개한다 — Job 에 들기 전에 자식을 띄울 틈이 없다.
    Job 은 빠져나가기(breakaway)를 허락하지 않으므로 Claude 가 CreateProcess 로 띄운 자식·손자는 부모가 죽어도 전부 Job 안에 남는다.
    Job 에 못 넣으면(생성·배정·재개 실패) job=None 으로 평소처럼 돈다 — 그 경우 자식 트리 종료를 입증할 수 없어
    결과가 무엇이든 잠금 유지·Codex 금지다.
    OSError 는 Popen 자체가 실패했을 때만(아무것도 뜨지 않았다) 그대로 올린다 — 부르는 쪽이 Codex 로 넘긴다.
    Popen 이 프로세스를 돌려준 뒤의 오류(Job 배정 중 예외)는 잠금을 남기고 트리를 끊어 본 뒤 RuntimeError 로 올린다
    (OSError 로 올리면 '시작 전 실패'로 오인돼 Codex 로 넘어간다). 인터럽트는 잠금을 남기고 그대로 올린다.
    """
    flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)  # 검은 콘솔 창이 뜨지 않게(2026-11-29)
    job = _job_open() if os.name == 'nt' else None
    if job is not None:
        flags |= CREATE_SUSPENDED
    try:
        proc = subprocess.Popen(
            cmd, cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8',
            creationflags=flags,
        )
    except BaseException:
        _job_close(job)
        raise
    try:
        if job is not None and not _job_adopt(job, proc):
            _job_close(job)
            job = None
    except BaseException as e:
        _keep_lock()  # 떴는데 Job 에 들었는지·자식을 띄웠는지 모른다
        _kill_process_tree(proc)  # 최선 — 종료 증거로 쓰지 않는다
        _job_close(job)
        if isinstance(e, Exception):
            raise RuntimeError(f'Claude 시작 뒤 Job 배정 오류: {type(e).__name__}: {str(e)[:200]}') from e
        raise
    return proc, job


def _claude_tree_exited(job) -> str | None:
    """정상 종료한 Claude 의 프로세스 트리가 전부 끝났다고 입증되면 None, 아니면 입증 못 한 이유.

    Job 의 '살아 있는 프로세스 수'가 0 으로 읽혔을 때만 입증이다 — Claude 와 그가 CreateProcess 로 띄운 모든 자식·손자가 끝났다.
    윈도우 아님·Job 없음·조회 실패·조회 예외·시간 안에 0 이 안 됨은 모두 '입증 못 함'이다(자식이 0 이라고 추측하지 않는다).
    한계: 서비스(작업 스케줄러·WMI·COM 서버)를 통해 띄운 프로세스는 Job 밖이라 셀 수 없다.
    """
    if os.name != 'nt':
        return '윈도우가 아님 — Job Object 가 없고 프로세스 그룹은 setsid 로 빠져나갈 수 있어 자식 종료를 입증할 수 없다'
    if job is None:
        return 'Claude 를 Job Object 에 넣지 못함(생성·배정·재개 실패) — 자식 트리 종료를 셀 수 없다'
    deadline = time.monotonic() + JOB_EXIT_WAIT_S
    while True:
        try:
            active = _job_active_processes(job)
        except Exception as e:  # noqa: BLE001 — 못 세면 입증 실패
            return f'Job Object 조회 실패({type(e).__name__}) — 자식 트리 종료를 셀 수 없다'
        if active is None or isinstance(active, bool) or not isinstance(active, int) or active < 0:
            return 'Job Object 조회 실패 — 자식 트리 종료를 셀 수 없다'
        if active == 0:
            return None
        if time.monotonic() >= deadline:
            return f'Claude 가 띄운 프로세스 {active}개가 {JOB_EXIT_WAIT_S}초 뒤에도 살아 있다'
        time.sleep(0.5)


def _win_job_api():
    """kernel32·ntdll 함수(Windows 전용). 이 모듈만 쓰는 WinDLL 이라 다른 코드의 ctypes 설정(windll)을 건드리지 않는다."""
    import ctypes  # noqa: PLC0415

    k = ctypes.WinDLL('kernel32', use_last_error=True)
    nt = ctypes.WinDLL('ntdll')
    handle, dword, boolean = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int
    k.CreateJobObjectW.restype, k.CreateJobObjectW.argtypes = handle, (ctypes.c_void_p, ctypes.c_wchar_p)
    k.AssignProcessToJobObject.restype, k.AssignProcessToJobObject.argtypes = boolean, (handle, handle)
    k.QueryInformationJobObject.restype = boolean
    k.QueryInformationJobObject.argtypes = (handle, ctypes.c_int, ctypes.c_void_p, dword, ctypes.c_void_p)
    k.CloseHandle.restype, k.CloseHandle.argtypes = boolean, (handle,)
    nt.NtResumeProcess.restype, nt.NtResumeProcess.argtypes = ctypes.c_long, (handle,)
    return k, nt


def _job_open():
    """빈 Job Object(제한 없음 — breakaway 불허, 닫아도 안의 프로세스를 죽이지 않음). 실패하면 None."""
    try:
        k, _ = _win_job_api()
        return k.CreateJobObjectW(None, None) or None
    except Exception:  # noqa: BLE001 — 못 만들면 증명 없이 돈다(오류 종료 때 Codex 보류)
        return None


def _job_adopt(job, proc) -> bool:
    """멈춘 채 만든 Claude 를 Job 에 넣고 재개한다. 넣기·재개 둘 다 됐을 때만 True.

    재개를 못 했으면 Claude 는 한 줄도 돌지 않은 채 멈춰 있다 — 끊는다(자식이 있을 수 없다). 끊기도 실패하면
    communicate 가 시간 초과로 끝나 잠금이 유지된다.
    """
    assigned = resumed = False
    try:
        k, nt = _win_job_api()
        h = int(proc._handle)  # Popen 이 쥔 프로세스 핸들(모든 권한) — PID 재사용 걱정이 없다
        assigned = bool(k.AssignProcessToJobObject(job, h))
        resumed = nt.NtResumeProcess(h) == 0
    except Exception:  # noqa: BLE001
        pass
    if not resumed:
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass
    return assigned and resumed


def _job_active_processes(job) -> int | None:
    """Job 안의 살아 있는 프로세스 수(JobObjectBasicAccountingInformation.ActiveProcesses). 조회 실패면 None."""
    try:
        import ctypes  # noqa: PLC0415

        class _Accounting(ctypes.Structure):  # JOBOBJECT_BASIC_ACCOUNTING_INFORMATION(48바이트)
            _fields_ = [
                ('TotalUserTime', ctypes.c_int64),
                ('TotalKernelTime', ctypes.c_int64),
                ('ThisPeriodTotalUserTime', ctypes.c_int64),
                ('ThisPeriodTotalKernelTime', ctypes.c_int64),
                ('TotalPageFaultCount', ctypes.c_uint32),
                ('TotalProcesses', ctypes.c_uint32),
                ('ActiveProcesses', ctypes.c_uint32),
                ('TotalTerminatedProcesses', ctypes.c_uint32),
            ]

        k, _ = _win_job_api()
        info = _Accounting()
        if not k.QueryInformationJobObject(job, 1, ctypes.byref(info), ctypes.sizeof(info), None):
            return None
        return int(info.ActiveProcesses)
    except Exception:  # noqa: BLE001 — 못 세면 입증 실패(보류)
        return None


def _job_close(job) -> None:
    """Job 핸들만 닫는다(최선). 안의 프로세스에는 영향이 없다."""
    if job is None:
        return
    try:
        k, _ = _win_job_api()
        k.CloseHandle(job)
    except Exception:  # noqa: BLE001
        pass


def _keep_lock() -> None:
    """수리 프로세스가 끝났는지 모를 때 — release_lock 이 이 잠금을 지우지 않게 한다.

    잠금 파일은 남고(status 에 '도는 중', 오래되면 '오래된 잠금'), 다음 수리·requeue_safe 는 거부된다. 사람이 확인하고 치운다.
    """
    global _lock_content
    _lock_content = None


def _owns_order_lock(order_no: str, original_lock) -> bool:
    """수리 시작 때 본 그 잠금 파일을 이 프로세스가 이 주문으로 아직 쥐고 있는가(못 읽으면 아니다)."""
    if original_lock is None:
        return False
    try:
        with LOCK_FILE.open(encoding='utf-8') as lock:
            return bool(
                os.path.samestat(original_lock, os.fstat(lock.fileno()))
                and _lock_content == f'{os.getpid()}|{order_no}'
                and lock.read() == _lock_content
            )
    except OSError:
        return False


def _wait_claude(proc) -> tuple[bool, int, str]:
    """띄운 Claude 가 끝나길 기다린다. (정상 종료 확인 여부, 종료코드, 출력).

    정상 종료(communicate 가 시간 안에 끝남)만 True. 시간 초과·대기 중 오류는 자식 트리를 끊어 보되(최선) 언제나 False 다 —
    Windows 에서 부모 claude 가 끝난 것은 자식 트리(node·bash·python·git)가 끝났다는 증거가 아니고,
    taskkill /T 도 부모를 잃은 손자나 따로 뜬 프로세스를 다 잡는다는 보장이 없다. 그래서 끊은 뒤 종료를 확인했어도 잠금은 유지한다.
    인터럽트(KeyboardInterrupt 등)는 트리를 끊어 본 뒤 그대로 올린다 — 부르는 쪽이 잠금을 남긴다.
    """
    try:
        stdout, stderr = proc.communicate(timeout=RUN_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        note = '[시간 초과]'
    except Exception as e:  # noqa: BLE001 — 파이프 오류 등: 프로세스가 살아 있을 수 있다
        _kill_process_tree(proc)
        return False, 124, f'[대기 오류: {type(e).__name__}: {str(e)[:200]}]'
    except BaseException:
        _kill_process_tree(proc)
        raise
    else:
        return True, proc.returncode, (stdout or '') + (('\n[stderr]\n' + stderr) if stderr else '')
    _kill_process_tree(proc)
    partial = ''
    try:
        # 남은 출력만 받는다(기록용). 돌아와도 종료 증거가 아니다 — 자식이 파이프를 물려받지 않았으면 부모만 끝나도 돌아온다.
        out, _ = proc.communicate(timeout=KILL_WAIT_S)
        partial = out or ''
    except Exception:  # noqa: BLE001 — 못 받아도 결론(종료 미확인·잠금 유지)은 같다
        pass
    return False, 124, partial + '\n' + note


def _kill_process_tree(proc) -> None:
    """띄운 Claude 와 그 자식 트리를 끊어 본다(최선). 예외를 내지 않는다(인터럽트 제외). 성공해도 종료 증거로 쓰지 않는다.

    Windows: proc.kill() 은 부모(TerminateProcess)만 끊는다 — 부모가 살아 있는 동안 taskkill /T /F 로 트리를 먼저 끊는다.
    Popen 이 프로세스 핸들을 쥐고 있어 그 PID 는 다른 프로세스에 재사용되지 않는다.
    """
    if os.name == 'nt':
        taskkill = os.path.join(os.environ.get('SystemRoot', r'C:\Windows'), 'System32', 'taskkill.exe')
        try:
            subprocess.run(
                [taskkill, '/T', '/F', '/PID', str(proc.pid)], capture_output=True, timeout=TASKKILL_WAIT_S,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            )
        except Exception:  # noqa: BLE001 — 최선 시도. 실패해도 잠금 유지로 막는다
            pass
    try:
        proc.kill()
    except Exception:  # noqa: BLE001
        pass


def _run_codex_repair(prompt: str) -> tuple[int, str]:
    # 잠금 유지는 _keep_lock 과 같은 일을 직접 한다 — 이 함수만 떼어 시험하는 기존 테스트(_keep_lock 미포함)와 호환
    global _lock_content
    from samba_agent.ops.codex_repair import RepairProcessUncertain, run_repair

    try:
        return run_repair(prompt, ROOT, RUN_TIMEOUT_S)
    except RepairProcessUncertain:
        _lock_content = None
        return 124, 'RESULT: needs_user\nSUMMARY: Codex 수리 종료 미확인 — 잠금 유지, 추가 수리 금지'
    except Exception as e:  # noqa: BLE001 — Codex 가 떴는지·끝났는지 모른다: 잠금 유지
        _lock_content = None
        return 124, f'[Codex 수리 오류: {type(e).__name__}: {str(e)[:200]}]\nRESULT: needs_user\nSUMMARY: Codex 수리 종료 미확인 — 잠금 유지, 추가 수리 금지'
    except BaseException:
        _lock_content = None
        raise


def list_candidates(state: dict) -> list[tuple]:
    """시킬 만한 주문 전부(읽기 전용).

    예전엔 pick_candidate 를 최대 20번만 불러 21번째부터의 적격 주문이 목록에 안 나왔고,
    목록으로 대상 여부를 보던 개별 접수(main·autofix_run.py)가 그 주문을 '대상 아님'으로 거부했다(2026-12-03).
    이제 한 번 훑어 전부 모은다. 개별 접수는 check_candidate 로 그 주문만 본다.
    """
    return _scan_candidates(state)


def status() -> None:
    held = LOCK_FILE.exists()
    if held and lock_is_stale():
        print('주의: 실행 제한보다 오래된 잠금 — 자동으로 지우지 않는다. 그 프로세스가 죽었는지 사람이 확인하고 치울 것')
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
        for c in list_candidates(state):
            order_no, _jid, agent, reason, category = c
            hold = cause_reject(state, c)  # 같은 원인 중복 — 시키지 말 것
            print(f'{order_no} | {category} | {agent} | {reason[:120]}' + (f' | 보류: {hold[4:]}' if hold else ''))
        return 0
    if args and args[0] == '--check':
        # 주문 1건만 대상인지 본다(읽기 전용) — autofix_run.py 가 접수 전에 쓴다. 대상일 때만 0 과 '<주문번호> | ...' 한 줄
        if len(args) != 2:
            print('사용법: autofix_watch.py --check <삼바 주문번호>')
            return 2
        try:
            c = check_candidate(load_state_strict(), args[1])
        except Exception as e:  # noqa: BLE001 — 판정·상태 읽기 오류는 대상 아님으로(fail closed)
            print(f'거부: 대상 판정 중 오류 — {type(e).__name__}: {str(e)[:200]}')
            return 3
        if not c:
            print('거부: 이 주문은 자동 수리 대상이 아니다')
            return 3
        dup = cause_reject(load_state_strict(), c)
        if dup:
            print(dup)
            return 3
        print(f'{c[0]} | {c[4]} | {c[2]} | {c[3][:120]}')
        return 0
    if args and args[0] == '--from-request':
        # 화면 세션의 SAMBA Watchdog 이 andrew 의 요청 파일을 넘겨 띄운다(autofix_run.py → 요청 파일 → 감시자 → 여기)
        if len(args) != 2:
            print('사용법: autofix_watch.py --from-request <요청 파일>')
            return 2
        order_no = take_request(Path(args[1]))
        if isinstance(order_no, tuple):
            log({'event': 'rejected', 'order_no': order_no[1], 'reason': order_no[0]})
            print(order_no[0])
            return 3
        rc, message = run_order(order_no)
        if rc != 0:
            log({'event': 'rejected', 'order_no': order_no, 'reason': message})
        print(message)
        return rc
    if not args or args[0].startswith('-'):
        print('사용법: autofix_watch.py <삼바 주문번호> | --candidates | --check <삼바 주문번호> | --status')
        return 2
    rc, message = run_order(args[0])
    print(message)
    return rc


def current_session_id() -> int | None:
    """이 프로세스의 윈도우 세션 번호(0 = 서비스·SSH 처럼 화면 없는 세션). 윈도우가 아니거나 못 읽으면 None."""
    if os.name != 'nt':
        return None
    import ctypes  # noqa: PLC0415

    sid = ctypes.c_ulong()
    if not ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(sid)):
        return None
    return sid.value


def session_reject(session_id: int | None) -> str | None:
    """화면 없는 세션(0번)에서는 수리를 시작하지 않는다.

    2026-12-03~04: andrew 가 SSH(0번 세션)로 띄운 수리에서 Codex 샌드박스 명령 실행기가 한 번도 뜨지 않아
    수리 4건이 명령 하나 못 돌리고 not_fixed 로 끝났다. 같은 명령이 화면 세션(1번)에서는 12초에 끝났다.
    andrew 는 autofix_run.py 로 요청 파일만 쓰고, 화면 세션의 SAMBA Watchdog 이 `--from-request` 로 띄운다.
    """
    if session_id == 0:
        return '거부: 화면 없는 세션(0번, SSH·서비스)에서는 수리를 시작하지 않는다 — autofix_run.py 요청 파일 경로로 띄울 것'
    return None


REQUEST_FILE = ROOT / 'supervisor' / 'autofix_request.json'
REQUEST_MAX_AGE_S = 180  # 이보다 오래된 요청은 버린다(andrew 는 '시작 실패'로 이미 보고했다)


def take_request(path: Path) -> str | tuple[str, str]:
    """감시자가 넘긴 요청 파일을 읽고 지운다. 통과면 주문번호, 아니면 (거부 문구, 주문번호 또는 '')."""
    try:
        raw = path.read_text(encoding='utf-8-sig')
    except OSError as e:
        return (f'거부: 요청 파일을 못 읽었다({type(e).__name__})', '')
    finally:
        try:
            path.unlink()
        except OSError:
            pass
    try:
        req = json.loads(raw)
        order_no = req['order_no']
        at = dt.datetime.fromisoformat(req['at'])
    except (ValueError, KeyError, TypeError):
        return ('거부: 요청 파일 형식이 틀렸다', '')
    if not isinstance(order_no, str) or not order_no.strip() or order_no.startswith('-'):
        return ('거부: 요청의 주문번호가 틀렸다', '')
    if at.tzinfo is None:
        return ('거부: 요청 시각에 시간대가 없다', order_no)
    age = (now_utc() - at).total_seconds()
    if age < -60 or age > REQUEST_MAX_AGE_S:
        return (f'거부: 요청이 너무 오래됐다({int(age):,}초)', order_no)
    return order_no


def run_order(order_no: str) -> tuple[int, str]:
    """주문 1건 수리. (종료코드, 마지막 문구)."""
    rejected = session_reject(current_session_id())
    if rejected:
        return 3, rejected
    # 잠금 전 검사(빠른 거부). 잠금을 쥔 뒤 상태를 다시 읽어 같은 검사를 한 번 더 한다 — 동시 접수 경합 방지
    reason_rejected = _admission_reject(order_no)
    if reason_rejected:
        return reason_rejected
    if code_recently_edited():
        return 3, '거부: 최근 10분 안에 다른 세션이 코드를 고쳤다 — 잠시 뒤 다시'
    if not acquire_lock(order_no):
        stale = ' (실행 제한보다 오래된 잠금 — 다른 프로세스 것일 수 있어 지우지 않는다, 사람이 확인)' if lock_is_stale() else ''
        return 3, '거부: 다른 자동 수리가 돌고 있다' + stale
    try:
        # 잠금 전에 읽은 상태는 버린다 — 그 사이 다른 접수가 한도·시도 횟수를 올렸을 수 있다
        admitted = _admit_locked(order_no)
        if isinstance(admitted, str):
            return 3, admitted + ' (잠금 뒤 재확인)'
        state, cand = admitted
        RUN_DIR.mkdir(exist_ok=True)
        order_no, jid, agent, reason, category = cand
        rec = state.setdefault('orders', {}).setdefault(order_no, {'attempts': 0})
        rec['attempts'] += 1
        rec['last_at'] = now_utc().isoformat()
        state['runs'] = state.get('runs', 0) + 1
        record_cause(state, cand, 'running')  # 같은 원인의 다른 주문이 동시에·뒤이어 수리로 들어오지 않게
        STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding='utf-8')
        log({'event': 'start', 'order_no': order_no, 'category': category, 'agent': agent, 'reason': reason[:200], 'attempt': rec['attempts']})
        rc, out = run_claude(order_no, agent, reason, category, rec['attempts'], ' / '.join(rec.get('history', [])[-3:]))
        stamp = (now_utc() + dt.timedelta(hours=9)).strftime('%Y%m%d-%H%M%S')
        (RUN_DIR / f'{stamp}-{re.sub(r"[^0-9A-Za-z:_-]", "_", order_no)}.txt').write_text(out, encoding='utf-8')
        result = (re.findall(r'^RESULT:\s*(\S+)', out, re.M) or ['unknown'])[-1]
        summary = (re.findall(r'^SUMMARY:\s*(.+)$', out, re.M) or [''])[-1]
        rec['result'] = result
        rec.setdefault('history', []).append(f'{rec["attempts"]}번째 {result}: {summary[:120]}')
        settle_attempt(rec, result)
        record_cause(state, cand, result)
        STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding='utf-8')
        # 수리 프로세스 종료를 확인하지 못했으면 run_claude 가 _keep_lock() 으로 소유를 내려놨다 — 아래 release_lock 은 지우지 않는다
        lock_kept = _lock_content is None
        log({'event': 'done', 'order_no': order_no, 'rc': rc, 'result': result, 'summary': summary[:300], 'lock_kept': lock_kept})
        return 0, f'{order_no}: {result} {summary[:120]}' + (' (잠금 유지 — 수리 프로세스 종료 미확인, 사람이 확인 후 치울 것)' if lock_kept else '')
    finally:
        release_lock()


def settle_attempt(rec: dict, result: str) -> None:
    """수리기가 명령을 하나도 못 돌린 실행은 시도 횟수를 돌려준다(MAX_RUNNER_REFUNDS 번까지). 그 밖 결과는 그대로 1회로 센다."""
    if result != 'runner_failed':
        return
    refunds = int(rec.get('runner_refunds', 0) or 0)
    if refunds >= MAX_RUNNER_REFUNDS:
        return
    rec['runner_refunds'] = refunds + 1
    rec['attempts'] = max(0, int(rec.get('attempts', 0) or 0) - 1)


def _today_kst() -> str:
    return (now_utc() + dt.timedelta(hours=9)).strftime('%Y-%m-%d')


# 하네스 주문처리 수리는 하루 원인 수 한도 없음(사장님 2026-12-08) — '하루 3가지'는 마감 후 미이행 분석(오토튠·수집 분류)용이다.
# 같은 원인 주문은 한 번만 고치고 나머지는 재큐로 처리하는 중복 막기만 남긴다.
# 같은 원인으로 오늘 이미 끝난 수리 결과별 거부 문구 — runner_failed(명령을 하나도 못 돌림)는 시도로 치지 않아 다시 받는다
_CAUSE_DONE_REJECT = {
    'running': '같은 원인을 지금 고치는 중이다 — 끝나면 재큐로 처리',
    'fixed_requeued': '같은 원인은 오늘 이미 고쳤다 — 수리 말고 재큐만 하면 된다',
    'genuine_cancel': '같은 원인은 진짜 취소로 확인됐다 — 고칠 코드가 없다(수리 불필요)',
    'needs_user': '같은 원인은 오늘 사람 판단이 필요하다고 나왔다 — 다시 고치지 않는다',
    'not_fixed': '같은 원인은 오늘 고치지 못했다 — 같은 수리를 반복하지 않는다',
}


def cause_key(agent: str | None, category: str | None, reason: str | None) -> str:
    """주문마다 다른 값(숫자·주소·주문번호)을 지운 사유로 '원인'을 만든다 — 같은 원인 주문을 한 번만 고치게."""
    text = (reason or '').lower()
    text = re.sub(r'https?://\S+', ' ', text)
    text = re.sub(r'\d[\d,.:/_-]*', '#', text)
    text = re.sub(r'\s+', ' ', text).strip()[:80]
    return f'{category or ""}|{agent or ""}|{text}'


def cause_reject(state: dict, cand: tuple) -> str | None:
    """같은 원인 중복이면 거부 문구, 아니면 None(원인 수 한도 없음). 상태의 날짜가 오늘이 아니면 오늘 원인은 없다."""
    causes = state.get('causes', {}) if state.get('day') == _today_kst() else {}
    if not isinstance(causes, dict):
        return '거부: 상태 파일의 오늘 원인 목록이 깨졌다 — 중복을 확인할 수 없다'
    _order_no, _jid, agent, reason, category = cand
    prev = causes.get(cause_key(agent, category, reason))
    if isinstance(prev, dict):
        result = prev.get('result') or 'running'
        if result == 'running' and _cause_running_stale(prev):
            return None  # 수리 프로세스가 죽어 결과를 못 적은 기록 — 원인 하나를 하루 내내 막지 않는다
        msg = _CAUSE_DONE_REJECT.get(result)
        if msg:
            return f'거부: {msg} (먼저 고친 주문 {prev.get("order", "?")})'
        return None  # runner_failed 등 — 시도로 치지 않은 결과는 다시 받는다
    return None


def _cause_running_stale(prev: dict) -> bool:
    """'고치는 중' 기록이 실행 제한보다 훨씬 오래됐는가(수리 프로세스가 결과를 못 적고 죽은 경우)."""
    try:
        at = dt.datetime.fromisoformat(prev.get('at') or '')
    except (TypeError, ValueError):
        return True
    if at.tzinfo is None:
        at = at.replace(tzinfo=dt.UTC)
    return (now_utc() - at).total_seconds() > RUN_TIMEOUT_S + 900  # 실행 제한 + 15분 여유


def record_cause(state: dict, cand: tuple, result: str) -> None:
    """오늘 원인 목록에 이 주문의 원인과 결과를 적는다(day 는 _admit_locked 가 오늘로 맞춰 둔다)."""
    order_no, _jid, agent, reason, category = cand
    causes = state.setdefault('causes', {})
    causes[cause_key(agent, category, reason)] = {'order': order_no, 'result': result, 'at': now_utc().isoformat()}


def _admit_locked(order_no: str) -> tuple[dict, tuple] | str:
    """접수 판정 — 통과면 (오늘로 맞춘 상태, 후보), 아니면 거부 문구. 상태 파일은 매번 새로 읽는다. 오류는 전부 거부."""
    if OFF_FILE.exists():
        return '거부: 자동 수리가 꺼져 있다(supervisor\\AUTOFIX_OFF) — 사용자가 켜야 한다'
    try:
        state = load_state_strict()
    except StateError as e:
        return f'거부: {e} — 한도를 확인할 수 없다'
    if state.get('day') != _today_kst():
        state['day'], state['runs'], state['causes'] = _today_kst(), 0, {}
    try:
        runs = int(state.get('runs', 0) or 0)
    except (TypeError, ValueError):
        return '거부: 상태 파일의 오늘 시도 수가 숫자가 아니다'
    if runs >= MAX_RUNS_PER_DAY:
        return f'거부: 오늘 시도 한도({MAX_RUNS_PER_DAY}번)를 넘었다'
    state['runs'] = runs
    try:
        cand = check_candidate(state, order_no)  # 목록 20건 제한과 상관없이 그 주문만 같은 조건으로 본다(주문별 한도·간격 포함)
    except Exception as e:  # noqa: BLE001 — 판정 중 오류는 거부(fail closed)
        return f'거부: 대상 판정 중 오류 — {type(e).__name__}: {str(e)[:200]}'
    if not cand:
        return '거부: 이 주문은 자동 수리 대상이 아니다(결제 후·결제 미확정·취소·일본·미발주 아님·이미 시도 등). --candidates 로 확인'
    dup = cause_reject(state, cand)
    if dup:
        return dup
    return state, cand


def _admission_reject(order_no: str) -> tuple[int, str] | None:
    """잠금 전 빠른 거부 — 판정은 _admit_locked 와 같다."""
    admitted = _admit_locked(order_no)
    return (3, admitted) if isinstance(admitted, str) else None


if __name__ == '__main__':
    raise SystemExit(main())
