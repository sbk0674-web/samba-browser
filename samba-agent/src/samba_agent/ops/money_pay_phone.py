"""무신사머니 채우기 — 예약(--slot-first-verify) 회차의 결제 폰 고르기와 '카드 승인한도 초과' 때의 1회 전환.

계약(대표 2026-12-01): 매 회 서병기 폰 우선, 서병기가 연결 안 됐거나 디지로카가 정상이 아니면 임성희 폰.
실행 도중 '아직 돈이 안 빠졌음이 확정'이고 '서병기 카드의 승인한도 초과'라는 명확한 증거가 있을 때만 임성희로 한 번 전환한다.
일반 거절·가맹점/상품권 구매한도·이상거래/거래정지·인증 실패·결제 여부 불명은 한도 대체 사유가 아니다(전환 안 함).

이 모듈은 폰을 조작하지 않는다. adb 는 `devices`·`getprop ro.serialno`·`pm list packages` 읽기만 쓰고,
키마스터 DB 는 읽기 전용(mode=ro)으로만 연다. 모든 외부 호출은 주입할 수 있어 모의 시험이 된다.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

log = logging.getLogger(__name__)

PRIMARY_LABEL = '서병기'
FALLBACK_LABEL = '임성희'
PHONE_LABELS = {'서병기': PRIMARY_LABEL, 'SM S916N': PRIMARY_LABEL, 'SM-S916N': PRIMARY_LABEL,
                '임성희': FALLBACK_LABEL}
# 사람이 직접 붙인 이름(정확히 일치) — 이걸로 찾은 시리얼만 '기억'에 저장한다. 모델명 별칭은 기억보다 약하다
EXACT_LABELS = (PRIMARY_LABEL, FALLBACK_LABEL)
# [2026-12-22] 기억 파일 — 키마스터 DB 옆. 여러 PC 폰 목록 동기화가 이름표를 모델명으로 덮거나 줄을 지워도
# 마지막으로 확인된 서병기·임성희 시리얼로 계속 고른다(12-16~12-22 PhonePickError 7회 회차 증발).
KNOWN_FILE_NAME = 'samba_money_pay_phones.json'
LCAC_PACKAGE = 'com.lcacApp'  # money_voucher_buy.LCAC_PACKAGE 와 같은 값(디지로카)

# adb 한 번 호출 → (종료 코드, 표준출력). 시험에서 바꾼다
AdbRun = Callable[[list[str]], tuple[int, str]]


class PhonePickError(Exception):
    """폰을 정할 수 없음 — 사유는 사람에게 보여 줄 한 줄."""


# ───────────────────────── 키마스터 ─────────────────────────


def known_phones_path(db_path: str) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(db_path)), KNOWN_FILE_NAME)


def load_known_phones(path: str) -> dict[str, str]:
    """기억 파일 → {이름: 시리얼}. 없거나 깨졌으면 빈 dict(기억 없이 예전처럼 동작)."""
    try:
        with open(path, encoding='utf-8') as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}
    for label in EXACT_LABELS:
        v = raw.get(label)
        if isinstance(v, str) and v.strip():
            out[label] = v.strip()
    return out


def _save_known_phones(path: str, known: dict[str, str]) -> None:
    """기억 파일 갱신(임시 파일 → 교체). 실패해도 결제 폰 고르기는 계속한다."""
    tmp = f'{path}.tmp'
    try:
        with open(tmp, 'w', encoding='utf-8') as fh:
            json.dump({k: known[k] for k in EXACT_LABELS if k in known}, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except OSError as e:
        log.warning('결제 폰 기억 파일 저장 실패(무시): %s', e)


def read_keymaster_phones(db_path: str, known_path: str | None = None) -> dict[str, str]:
    """키마스터의 등록명 또는 기기명으로 결제 폰을 찾는다. 키마스터 DB 는 읽기 전용.

    우선순위(이름마다): ① 키마스터에 사람이 붙인 정확한 이름('서병기'·'임성희')이 한 시리얼
    → ② 기억 파일(마지막으로 ①로 확인된 시리얼) → ③ 모델명 별칭('SM S916N' 등)이 한 시리얼.
    ①로 정해지면 기억 파일을 갱신한다. 정확한 이름이 여러 시리얼이면 기억값이 그 안에 있을 때만 쓴다.
    두 이름이 같은 시리얼을 가리키면 어느 폰인지 알 수 없으니 그 이름은 고르지 않는다(둘 다면 오류).

    [2026-12-22] 여러 PC 폰 목록 동기화(registry-sync.ts applyRemote)가 이 PC 의 이름표를 모델명으로 덮고
    서병기폰 줄을 지운 뒤, 'SM S916N' 이름표가 엉뚱한 폰(엑스커버)에 붙어 있었다 → 모델명은 기억보다 약하게 둔다.
    """
    try:
        con = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True, timeout=10)
        try:
            rows = con.execute(
                'select label, serial from phones where label in (?, ?, ?, ?)',
                tuple(PHONE_LABELS),
            ).fetchall()
        finally:
            con.close()
    except sqlite3.Error as e:
        raise PhonePickError(f'키마스터 폰 목록 읽기 실패({type(e).__name__})') from e
    kpath = known_path or known_phones_path(db_path)
    known = load_known_phones(kpath)
    exact: dict[str, set[str]] = {}
    alias: dict[str, set[str]] = {}
    for label, serial in rows:
        s = str(serial or '').strip()
        if label not in PHONE_LABELS or not s:
            continue
        target = exact if label in EXACT_LABELS else alias
        target.setdefault(PHONE_LABELS[label], set()).add(s)
    out: dict[str, str] = {}
    learned: dict[str, str] = {}
    for label in EXACT_LABELS:
        ex = exact.get(label, set())
        al = alias.get(label, set())
        mem = known.get(label)
        if len(ex) == 1 and not (al - ex):
            out[label] = learned[label] = next(iter(ex))
        elif len(ex) == 1 and mem is None:
            continue  # 정확한 이름과 모델명 별칭이 서로 다른 폰 — 기억도 없으면 못 정한다(예전 동작)
        elif len(ex) == 1:
            out[label] = learned[label] = next(iter(ex))  # 사람이 붙인 이름이 모델명보다 강하다
        elif len(ex) > 1:
            if mem in ex:
                out[label] = mem
        elif mem:
            out[label] = mem
        elif len(al) == 1:
            out[label] = next(iter(al))
    # 두 이름이 같은 시리얼 → 그 시리얼은 어느 쪽에도 쓰지 않는다
    if len(out) == 2 and out[PRIMARY_LABEL] == out[FALLBACK_LABEL]:
        raise PhonePickError(f'키마스터에서 {PRIMARY_LABEL}·{FALLBACK_LABEL} 이 같은 시리얼 — 정할 수 없음')
    for label in list(out):
        other = FALLBACK_LABEL if label == PRIMARY_LABEL else PRIMARY_LABEL
        if out[label] in exact.get(other, set()) | alias.get(other, set()):
            del out[label]
            learned.pop(label, None)
    if not out:
        raise PhonePickError('키마스터에서 서병기·임성희 폰을 유일하게 식별할 수 없음(기억 파일도 없음)')
    if learned and any(known.get(k) != v for k, v in learned.items()):
        _save_known_phones(kpath, {**known, **learned})
    return out


# ───────────────────────── adb ─────────────────────────


def default_adb_run(adb: str) -> AdbRun:
    from samba_agent.ops.ssg_gift_accept import adb_server_args

    def run(args: list[str]) -> tuple[int, str]:
        try:
            p = subprocess.run(
                [adb, *adb_server_args(), *args],
                capture_output=True,
                timeout=15,
                check=False,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            )
        except (OSError, subprocess.TimeoutExpired):
            return 1, ''
        return p.returncode, p.stdout.decode('utf-8', 'replace')

    return run


def adb_transports(run: AdbRun) -> dict[str, list[str]]:
    """`adb devices` 의 정상(device) 기기 → {실물 시리얼: [연결 이름…]}.

    연결 이름은 USB(시리얼 그대로)·무선(IP:포트·adb-…)이 섞이고 같은 폰이 둘 이상 잡힐 수 있다.
    실물 시리얼은 기기에 물어(getprop ro.serialno) 정한다 — offline·unauthorized 줄과 못 읽는 줄은 뺀다.
    USB(이름=시리얼)를 앞에, 나머지는 이름순으로 둔다.
    """
    rc, out = run(['devices'])
    if rc != 0:
        return {}
    names = [ln.split('\t')[0] for ln in out.splitlines()[1:] if ln.strip().endswith('\tdevice')]
    grouped: dict[str, list[str]] = {}
    for name in names:
        rc, got = run(['-s', name, 'shell', 'getprop', 'ro.serialno'])
        serial = got.strip()
        if rc != 0 or not serial or '\n' in serial or ' ' in serial:
            continue
        grouped.setdefault(serial, []).append(name)
    for serial, lst in grouped.items():
        grouped[serial] = sorted(set(lst), key=lambda n: (n != serial, n))
    return grouped


def has_digiloca(run: AdbRun, transport: str) -> bool:
    rc, out = run(['-s', transport, 'shell', 'pm', 'list', 'packages', LCAC_PACKAGE])
    return rc == 0 and f'package:{LCAC_PACKAGE}' in {ln.strip() for ln in out.splitlines()}


# 폰 상태 — 조회 실패(unknown)와 실제 연결 끊김(offline)·앱 없음(no_app)을 가른다
H_OK = 'ok'
H_OFFLINE = 'offline'  # adb 가 정상 응답했는데 이 시리얼 폰이 정상(device) 목록에 없음
H_NO_APP = 'no_app'  # 연결됐고 패키지 목록도 정상으로 읽었는데 디지로카가 없음
H_UNKNOWN = 'unknown'  # adb 조회 자체가 실패(devices·getprop·pm 비정상 종료) — 끊겼는지 모른다

# 시리얼 → (상태, 사유). 시험에서 바꾼다
ProbeFn = Callable[[str], tuple[str, str]]


def probe_status(run: AdbRun, serial: str) -> tuple[str, str]:
    """이 시리얼 폰의 상태 한 번 조회 → (H_*, 사유). 읽기 명령만 쓴다.

    조회가 하나라도 실패해 '이 폰이 아닐 수도 있는 연결'이 남으면 offline 이 아니라 unknown 이다.
    """
    rc, out = run(['devices'])
    if rc != 0:
        return H_UNKNOWN, 'adb devices 조회 실패'
    names = [ln.split('\t')[0] for ln in out.splitlines()[1:] if ln.strip().endswith('\tdevice')]
    matched: list[str] = []
    unresolved = False
    for name in names:
        rc, got = run(['-s', name, 'shell', 'getprop', 'ro.serialno'])
        real = got.strip()
        if rc != 0 or not real or '\n' in real or ' ' in real:
            unresolved = True
            continue
        if real == serial:
            matched.append(name)
    if not matched:
        if unresolved:
            return H_UNKNOWN, '연결된 기기 시리얼 조회 실패'
        return H_OFFLINE, '연결 안 됨'
    pm_failed = False
    for name in sorted(set(matched), key=lambda n: (n != serial, n)):
        rc, pkgs = run(['-s', name, 'shell', 'pm', 'list', 'packages', LCAC_PACKAGE])
        if rc != 0:
            pm_failed = True
            continue
        if f'package:{LCAC_PACKAGE}' in {ln.strip() for ln in pkgs.splitlines()}:
            return H_OK, '정상'
    if pm_failed:
        return H_UNKNOWN, '패키지 목록 조회 실패'
    return H_NO_APP, f'디지로카({LCAC_PACKAGE}) 없음'


def make_prober(run: AdbRun, retries: int = 2, sleep: Callable[[float], None] | None = None) -> ProbeFn:
    """조회 실패(unknown)는 잠깐 쉬고 몇 번 더 본다. offline·no_app 은 확정이라 다시 보지 않는다."""
    import time

    nap = sleep or time.sleep

    def probe(serial: str) -> tuple[str, str]:
        st, why = probe_status(run, serial)
        for _ in range(retries):
            if st != H_UNKNOWN:
                break
            nap(2.0)
            st, why = probe_status(run, serial)
        return st, why

    return probe


def probe_phone(run: AdbRun, serial: str, transports: dict[str, list[str]]) -> tuple[bool, str]:
    """이 시리얼의 폰이 연결돼 있고 디지로카가 깔려 있나 → (정상, 사유). 연결이 중복이면 하나라도 통하면 정상."""
    names = transports.get(serial)
    if not names:
        return False, '연결 안 됨'
    for name in names:
        if has_digiloca(run, name):
            return True, '정상'
    return False, f'디지로카({LCAC_PACKAGE}) 확인 안 됨'


@dataclass(frozen=True)
class TransportPick:
    """하드웨어 시리얼(ro.serialno)에 대응하는 실제 adb 연결 이름 확정 결과."""

    hardware: str  # 검증된 하드웨어 시리얼(요청 의도)
    transport: str | None  # 승인 도구 요청에 실을 실제 연결 이름(USB 시리얼·adb-…·IP:포트). 못 정하면 None
    reason: str  # 못 정한 사유(정했으면 '확정')

    @property
    def ok(self) -> bool:
        return self.transport is not None


def _transport_rank(name: str, hardware: str) -> tuple[int, str]:
    """고유 USB(이름=시리얼) → mDNS(adb-…) → IP:포트 → 그 밖 순서로 고정한다."""
    if name == hardware:
        return 0, name
    if name.startswith('adb-'):
        return 1, name
    if re.fullmatch(r'\d{1,3}(?:\.\d{1,3}){3}:\d{2,5}', name):
        return 2, name
    return 3, name


def _read_serialno(run: AdbRun, name: str) -> str | None:
    rc, got = run(['-s', name, 'shell', 'getprop', 'ro.serialno'])
    real = got.strip()
    if rc != 0 or not real or '\n' in real or ' ' in real:
        return None
    return real


def resolve_transport(run: AdbRun, hardware: str, locked_serial: str | None = None) -> TransportPick:
    """하드웨어 시리얼 → 실제 adb 연결 이름. 승인 요청에 실을 문자열을 정한다(읽기 명령만).

    앱(wiring.ts)은 요청 phoneSerial 을 연결 이름과 문자열 비교한다 — 무선 연결은 이름에 시리얼이 없어 못 찾는다.
    - 각 정상(device) 연결에 getprop ro.serialno 를 물어 hardware 와 정확히 같은 것만 후보로 한다(부분 일치 금지).
    - 같은 폰의 연결이 여럿이면 USB → mDNS → IP:포트 순으로 고정 선택한다(같은 실물이라 모호하지 않다).
    - 이미 확보한 잠금(locked_serial)이 다른 기기 것이면 중단. 후보가 없거나, 시리얼을 못 읽은 연결이 남아
      이 폰일 수도 있으면(미확정) 중단. 고른 연결은 선택 직후 한 번 더 읽어 같은 기기인지 확인한다.
    """
    if not hardware:
        return TransportPick(hardware, None, '하드웨어 시리얼 없음')
    if locked_serial is not None and locked_serial != hardware:
        return TransportPick(hardware, None, '확보한 폰 잠금이 요청 폰과 다른 기기 것')
    rc, out = run(['devices'])
    if rc != 0:
        return TransportPick(hardware, None, 'adb devices 조회 실패')
    names = [ln.split('\t')[0] for ln in out.splitlines()[1:] if ln.strip().endswith('\tdevice')]
    matched: list[str] = []
    unresolved = False
    for name in names:
        real = _read_serialno(run, name)
        if real is None:
            unresolved = True
        elif real == hardware:
            matched.append(name)
    if not matched:
        return TransportPick(
            hardware, None, '연결 시리얼 일부를 못 읽어 미확정' if unresolved else '연결 안 됨'
        )
    pick = sorted(set(matched), key=lambda n: _transport_rank(n, hardware))[0]
    if _read_serialno(run, pick) != hardware:  # 선택 직후 재확인 — 연결이 바뀌었으면 중단
        return TransportPick(hardware, None, '선택한 연결이 확인 중 바뀜')
    return TransportPick(hardware, pick, '확정')


# ───────────────────────── 고르기 ─────────────────────────


@dataclass(frozen=True)
class PhonePlan:
    chosen: str | None  # 이번 회차 결제 폰 시리얼(없으면 시작 안 함)
    chosen_label: str | None
    fallback: str | None  # 한도 초과 때 한 번 전환할 폰(서병기를 골랐고 임성희도 정상일 때만)
    notes: tuple[str, ...]
    reserve: str | None = None  # 키마스터의 임성희 시리얼(지금 안 이어져 있어도) — 결제 사이 재점검에서 다시 본다


def choose_pay_phone(keymaster: dict[str, str], run: AdbRun) -> PhonePlan:
    """서병기 우선 → 안 되면 임성희. 둘 다 안 되면 chosen=None(시작 안 함)."""
    transports = adb_transports(run)
    notes: list[str] = []
    healthy: dict[str, str] = {}
    for label in (PRIMARY_LABEL, FALLBACK_LABEL):
        serial = keymaster.get(label)
        if not serial:
            notes.append(f'{label}: 키마스터에 없음')
            continue
        ok, why = probe_phone(run, serial, transports)
        notes.append(f'{label}: {why}')
        if ok:
            healthy[label] = serial
    if PRIMARY_LABEL in healthy:
        fb = healthy.get(FALLBACK_LABEL)
        return PhonePlan(healthy[PRIMARY_LABEL], PRIMARY_LABEL, fb, tuple(notes), keymaster.get(FALLBACK_LABEL))
    if FALLBACK_LABEL in healthy:
        return PhonePlan(healthy[FALLBACK_LABEL], FALLBACK_LABEL, None, tuple(notes))
    return PhonePlan(None, None, None, tuple(notes))


# ───────────────────────── 한도 초과 증거 ─────────────────────────

# 카드 승인한도 초과로 읽히는 말(승인·카드·이용 한도 + 초과·부족·넘). '구매한도'·'결제한도' 단독은 일부러 뺀다
_LIMIT_RE = re.compile(r'(승인|카드|이용)\s*한도\s*(를|가|이|은|는)?\s*(초과|부족|넘)')
# 이 말이 한도 문구 곁(앞뒤 25자)에 있으면 카드 한도가 아니다
_NEAR_VETO = ('가맹점', '구매한도', '구매 한도', '상품권', '판매한도', '판매 한도')
# 이 말이 어디에든 있으면 한도가 원인이라고 단정하지 않는다
_GLOBAL_VETO = ('이상거래', '이상 거래', '거래정지', '거래 정지', '인증 실패', '인증실패', '본인확인', '본인 확인')


# 한도 문구가 들어 있는 한 문장 안에 이 말이 있으면 부정문·조건문·안내문이라 실제 거절이 아니다
_CLAUSE_VETO = (
    '않', '아닙', '아니', '경우', '시에', '하면', '라면', '예시', '예:', '예)', '안내', '가이드', '참고',
    '확인하세요', '하세요', '수 있', '될 수', '미만', '이하', '진행 중', '진행중', '대기', '확인 중', '확인중',
)
_CLAUSE_SPLIT = re.compile(r'[.\n!?;|·]|(?:\s-\s)')
_CLAUSE_VETO_RE = re.compile(r'(?:^|[^가-힣])시(?:\s|$)')  # '초과 시 …' 같은 조건


def limit_evidence(texts: Iterable[str]) -> str | None:
    """카드 승인한도 초과가 명확하면 그 근처 글(앞뒤 20자), 아니면 None.

    한 문장(마침표·줄바꿈 등으로 나눔) 단위로 보고, 그 문장에 가맹점·상품권·구매한도 말이나 부정·조건·안내 말이 섞여 있으면 건너뛴다.
    """
    flat = re.sub(r'[ \t\r\f\v]+', ' ', '\n'.join(str(t or '') for t in texts))
    if any(w in flat for w in _GLOBAL_VETO):
        return None
    for clause in _CLAUSE_SPLIT.split(flat):
        m = _LIMIT_RE.search(clause)
        if m is None:
            continue
        if any(w in clause for w in _NEAR_VETO) or any(w in clause for w in _CLAUSE_VETO):
            continue
        if _CLAUSE_VETO_RE.search(clause):
            continue
        return clause[max(0, m.start() - 20) : m.end() + 20].strip()
    return None


# 월 한도 초과: '월 한도'·'월간 이용한도'·'월 이용한도' 등 + 초과·부족·넘
_MONTHLY_RE = re.compile(r'월(?:간)?\s*(?:이용|사용|결제|카드|승인)?\s*한도\s*(?:를|가|이|은|는)?\s*(?:초과|부족|넘)')
# 일 한도·1회 한도·건당 한도는 월 한도가 아니다(문장에 섞여 있으면 건너뜀)
_PERIOD_VETO = ('일일', '1일', '하루', '일 한도', '일한도', '1회', '회당', '건당', '1건', '한 번', '1번')
LIMIT_MONTHLY = 'monthly'
LIMIT_UNSPECIFIED = 'unspecified'


def card_limit_class(texts: Iterable[str]) -> str | None:
    """카드 한도 초과 거절의 종류 — 'monthly'(월/월간 한도) | 'unspecified'(카드·이용·승인 한도라고만) | None(그 밖 전부).

    limit_evidence 와 같은 문장 단위·같은 거부 말(가맹점·상품권·구매한도·부정·조건·안내·이상거래 등)을 쓰고,
    일 한도·1회 한도 문장은 추가로 뺀다. 월 한도 문장이 하나라도 있으면 monthly 우선.
    """
    flat = re.sub(r'[ \t\r\f\v]+', ' ', '\n'.join(str(t or '') for t in texts))
    if any(w in flat for w in _GLOBAL_VETO):
        return None
    found: str | None = None
    for clause in _CLAUSE_SPLIT.split(flat):
        if any(w in clause for w in _NEAR_VETO) or any(w in clause for w in _CLAUSE_VETO):
            continue
        if _CLAUSE_VETO_RE.search(clause) or any(w in clause for w in _PERIOD_VETO):
            continue
        if _MONTHLY_RE.search(clause):
            return LIMIT_MONTHLY
        if _LIMIT_RE.search(clause):
            found = LIMIT_UNSPECIFIED
    return found


# 승인 도구가 폰을 건드리기 전에 돌려주는 '요청한 시리얼 폰이 연결 안 됨' 응답 — 이 한 가지 꼴만 인정한다
# (busy·응답없음·인증 실패·그 밖의 no-phone 은 일치하지 않는다)
_NO_PHONE_RE = re.compile(r'refused:\s*no-phone\s*\(\s*phone\s+(\S+)\s+not connected\s*\)\.?', re.IGNORECASE)


def no_phone_not_connected(reply: str, requested_serial: str | None) -> bool:
    """승인 도구 원문 응답이 '요청한 시리얼 폰 연결 안 됨'(승인 시작 전 거절)이고 시리얼이 요청과 정확히 같은가."""
    if not requested_serial or not isinstance(reply, str):
        return False
    m = _NO_PHONE_RE.fullmatch(reply.strip())
    return m is not None and m.group(1) == requested_serial


def decline_texts(ps: dict[str, Any], phone_serial: str) -> list[str]:
    """한도 전환 근거로 쓸 수 있는 글만 — 선택 폰(phone_serial)에 귀속된 '승인 거절' 응답 하나.

    제외: 불특정 phone_get_screen(phone_screen_after, 시리얼 무관)·진행 로그(phone_steps)·안내가 섞인 reason.
    승인 도구를 부를 때 폰 시리얼을 실어 보냈고(phone_serial 이 지금 폰과 같음) 도구가 거절로 답한(phone_refused) 응답만 인정한다.
    """
    if ps.get('phone_serial') != phone_serial or ps.get('phone_refused') is not True:
        return []
    return [str(ps.get('phone_detail') or '')]


def pay_texts(ps: dict[str, Any]) -> list[str]:
    """pay 요약의 거절 관련 글 전부(이미 가려진 값) — 전환 근거가 아니라 '끝난 거절이면 멈춘다' 판단용."""
    steps = ps.get('phone_steps') or []
    labels = [str(s[0]) for s in steps if isinstance(s, (list, tuple)) and s]
    return [
        str(ps.get('reason') or ''),
        str(ps.get('phone_detail') or ''),
        str(ps.get('phone_screen_after') or ''),
        *labels,
    ]


@dataclass
class PhoneSwitch:
    """한도 초과 때의 1회 전환 판단 — Filler 가 미결제로 확인된 장마다 묻는다."""

    current: str
    fallback: str | None  # 마지막 점검에서 정상으로 확인된 예비폰(없으면 None)
    switched: bool = False
    reserve: str | None = None  # 키마스터의 임성희 시리얼 — fallback 이 None 이어도 결제 사이·전환 직전에 다시 본다
    probe: ProbeFn | None = None  # None 이면 재점검을 하지 않는다(예전 동작)
    ars_block_reason: Callable[[str], str | None] | None = None

    def _candidate(self) -> str | None:
        if self.switched:
            return None
        cand = self.fallback or self.reserve
        return cand if cand and cand != self.current else None

    def _ready(self, serial: str) -> tuple[str, str]:
        """폰 준비상태 한 번 조회(probe 없으면 정상으로 본다 — 예전 동작)."""
        if self.probe is None:
            return H_OK, '점검 안 함'
        return self.probe(serial)

    def decide(self, ps: dict[str, Any], confirmed_not_paid: bool) -> tuple[str | None, str]:
        """→ (전환할 시리얼 또는 None, 사유). 전환 조건을 모두 만족하고 예비폰이 지금 준비돼 있을 때만 시리얼."""
        if self.switched:
            return None, '이미 한 번 전환함'
        cand = self._candidate()
        if cand is None:
            return None, '전환할 임성희 폰 없음'
        if not confirmed_not_paid:
            return None, '미결제로 확정되지 않음'
        if ps.get('order_no'):
            return None, '주문번호가 있음(결제됐을 수 있음)'
        ev = limit_evidence(decline_texts(ps, self.current))
        if ev is None:
            return None, '선택 폰에 귀속된 카드 승인한도 초과 거절 증거 없음'
        st, why = self._ready(cand)  # 한도 전환 직전에도 예비폰이 지금 쓸 수 있는지 다시 본다
        if st != H_OK:
            self.fallback = None
            return None, f'임성희 폰 준비 안 됨({st}: {why})'
        self.fallback = cand
        return cand, f'승인한도 초과 증거: {ev}'

    def decide_no_phone(self, ps: dict[str, Any], proven: bool) -> tuple[str | None, str]:
        """승인 시작 전 '폰 연결 안 됨' 거절 → (전환할 시리얼 또는 None, 사유).

        proven: 호출자(Filler)가 결제창 종료·시도/실행/계정 일치·새로고침 주문내역 두 번 동일을 이미 입증했는가.
        요약이 지금 폰에 귀속된 정확한 no-phone 마커이고 예비폰(임성희)이 지금 정상일 때만 시리얼을 돌려준다.
        """
        if self.switched:
            return None, '이미 한 번 전환함'
        cand = self._candidate()
        if cand is None:
            return None, '전환할 임성희 폰 없음'
        if not proven:
            return None, '미결제로 입증되지 않음'
        if ps.get('order_no'):
            return None, '주문번호가 있음(결제됐을 수 있음)'
        if not (
            ps.get('no_phone_not_connected') is True
            and ps.get('phone_refused') is True
            and ps.get('phone_serial') == self.current
            and ps.get('no_phone_serial') == self.current
        ):
            return None, '선택 폰에 귀속된 승인 전 연결 안 됨 증거 없음'
        st, why = self._ready(cand)
        if st != H_OK:
            self.fallback = None
            return None, f'임성희 폰 준비 안 됨({st}: {why})'
        self.fallback = cand
        return cand, f'폰 {mask_serial(self.current)} 연결 안 됨(승인 시작 전·결제창 종료·주문내역 변화 없음)'

    def recheck(self) -> tuple[str, str]:
        """결제 시작 직전(안전한 경계)마다 부른다 → ('ok'|'switch'|'stop', 사유).

        부르는 쪽은 '직전 장이 등록·잔액까지 확인됐거나 미결제로 확정된' 자리에서만 불러야 한다
        (지불중·결제 불명·등록 미확정에서는 부르지 않는다). 전환은 회차당 한 번 — 이미 전환했거나 서병기가 아닌 폰이면 전환 없이 멈춘다.
        - 현재 폰 정상 → 유지(예비폰 상태만 갱신)
        - 현재 폰 조회 실패 → 끊긴 건지 모르니 전환도 결제도 하지 않고 멈춤
        - 현재 폰 끊김·앱 없음 → 예비폰이 정상이면 'switch'(fallback 이 대상), 아니면 멈춤(결제 시작 금지)
        """
        if self.probe is None:
            return 'ok', '재점검 안 함'
        st, why = self.probe(self.current)
        if st == H_OK:
            cand = self._candidate()
            if cand is not None:
                st2, _ = self.probe(cand)
                self.fallback = cand if st2 == H_OK else None
            return 'ok', '현재 폰 정상'
        if st == H_UNKNOWN:
            return 'stop', f'현재 폰({mask_serial(self.current)}) 상태 조회 실패({why}) — 끊긴 것인지 몰라 결제 시작 안 함'
        cand = self._candidate()
        if cand is None:
            why2 = '이미 한 번 전환함' if self.switched else '전환할 임성희 폰 없음'
            return 'stop', f'현재 폰({mask_serial(self.current)}) {why} — {why2}, 결제 시작 안 함'
        st2, why2 = self.probe(cand)
        if st2 == H_OK:
            self.fallback = cand
            return 'switch', f'현재 폰({mask_serial(self.current)}) {why}'
        self.fallback = None
        if st2 == H_UNKNOWN:
            return 'stop', f'현재 폰 {why}, 임성희 폰 상태 조회 실패({why2}) — 결제 시작 안 함'
        return 'stop', f'서병기·임성희 모두 사용 불가(현재 {why} / 임성희 {why2}) — 결제 시작 안 함'

    def commit(self) -> str:
        """전환을 확정하고 새 현재 폰을 돌려준다(두 번째는 불가)."""
        if self.switched or self.fallback is None:
            raise PhonePickError('전환할 수 없는 상태')
        self.switched = True
        self.current = self.fallback
        return self.current


def mask_serial(serial: str | None) -> str:
    return f'…{serial[-4:]}' if serial and len(serial) > 4 else '?'


def db_path_default() -> str:
    return os.path.join(
        os.environ.get('APPDATA', r'C:\Users\canno\AppData\Roaming'), 'SAMBA Browser', 'data.db'
    )
