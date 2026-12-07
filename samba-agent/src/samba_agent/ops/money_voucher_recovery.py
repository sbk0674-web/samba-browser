"""무신사머니 상품권 예약 — 재시작 복구(중단 회차의 결제·등록을 주문내역·등록 기록과 자동 대조).

배경(2026-12-01): 예약 회차가 결제 승인 단계에서 프로세스째 끊기면(`step=approving`, `result=None`) 결제가 됐는지,
됐다면 어느 계정에 등록하려던 것인지 사람이 주문내역을 보고 풀어야 했다. 이 모듈이 다음 예약 시작 때 그것을 읽기만으로
대조해 (1) 안 샀음이 입증되면 이어서 사고, (2) 샀는데 등록 전이면 원래 계정에 한 번만 등록하고, (3) 이미 등록됐으면 건너뛰고,
(4) 등록 버튼을 눌렀는지 모르면 다시 제출하지 않고 읽기로만 증빙을 보며, (5) 그래도 불확실하면 새 결제를 막고 다음 예약에 다시 본다.

원칙 — 불확실하면 새 결제를 하지 않는다(fail closed). 로그 손상·누락·조회 실패는 절대 '허가'가 되지 않는다.

- 시도 장부(output/money_voucher_attempts.json): 결제하기 '전에' 계정·회차·고유 id 를 먼저 남기고(intent),
  결제 확정(paid)·등록 확인(redeemed)·미결제 확정(not_paid)으로만 닫는다. 닫히지 않은 시도가 있으면 새 시도를 못 연다.
- 등록 장부(money_voucher_redeem_state.json): 등록 버튼을 누르기 전에 의도(intent)를 남긴다. 최종 기록이 없으면 '눌렀는지 모름'.
- 결제 여부는 상품권 주문내역(읽기)으로만 입증한다. 아래를 모두 만족할 때만 '미결제'/'결제됨'으로 확정한다.
  · 두 번 읽어 모두 유효(주문번호 꼴·최신순·시간 창을 덮음 — 창 시작보다 오래된 주문이 목록에 보임 → 빈 일반 페이지·잘린 목록은 불인정)
  · 후보 = 시간 창 안의 새 주문 중 기준 목록·다른 결제 실행·등록 장부·진행 기록에 이미 있는 번호를 뺀 것
  · 후보 0개 → 미결제, 1개 → 그 주문, 2개 이상 → 확정 안 함
- 등록 증빙: 주문번호·대상 계정과 해당 상품권의 충전내역을 확인한다. 예전 기록에는 당시의 잔액 검증을 적용한다.
  잔액 변화·선물 링크 공유 꺼짐만으로는 등록 성공을 기록하지 않는다 — 증빙이 없으면 재제출 없이 보류하고 매 회 다시 본다.
- 미결제 입증은 결제 창(결제하기 +45분)이 지난 뒤, 계정이 검증된 완전한 새로고침 주문내역(`voucher_orders_proof`)에서만 한다.
- 주문내역의 새 주문 1개를 '결제됨'으로 볼 때도 그 시도의 실행 기록(attempt_id·run_id·대상 계정·금액·결제하기 시각·기준 목록)이
  맞아야 하고, 창이 겹치는 다른 미확정 시도·실행이 있으면 보류한다(다른 주문을 가로채지 않는다).
- 이전 배포에서 남은(시도 장부 없는) 결제는 대상 계정이 기록에 없다 — 명시적 등록 기록이 없으면 추측하지 않고 보류한다.
- 살아 있는 PID 가 쥔 잠금은 나이와 상관없이 뺏지 않는다.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import sys
import time
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from samba_agent.ops import money_voucher_buy as buy
from samba_agent.ops import money_voucher_redeem as redeem
from samba_agent.ops.source_audit import ordered_at

log = logging.getLogger(__name__)

LEDGER_PATH = buy.ROOT / 'output' / 'money_voucher_attempts.json'
LEDGER_KEEP = 200
AMOUNT_KRW = buy.AMOUNT_KRW
TARGET_KRW = 2_000_000
PAID_RESULTS = (buy.R_SUCCESS, buy.R_PAID)
# 결제하기를 누른 뒤 승인·완료까지 걸릴 수 있는 최대 시간 — 이 창 밖 새 주문은 이 시도의 것으로 보지 않는다
PAY_WINDOW = timedelta(minutes=45)
WINDOW_MARGIN = timedelta(seconds=60)
FUTURE_SLACK = timedelta(minutes=10)
READ_GAP_S = 3.0
LOCK_STALE_S = 2 * 3600  # 소유 PID 를 모를 때(빈 잠금 파일)만 나이로 판단 — 살아 있는 PID 잠금은 나이와 무관하게 유지
SLOT_HOURS = (9, 18, 23)  # 예약 회차(KST 09·18·23시) — 이전 00·02·08·14·16·20시 표기는 장부에 그대로 남는다
SLOT_ENV = 'SAMBA_MONEY_CRON_SLOT'

# 시도 상태
A_INTENT = 'intent'  # 결제하기 전 기록
A_PAID = 'paid'  # 결제 확정(주문번호 있음) — 등록 전
A_REDEEMED = 'redeemed'  # 등록·잔액 +7만원 확인 끝(닫힘)
A_NOT_PAID = 'not_paid'  # 미결제 입증(닫힘)
A_BLOCKED = 'blocked'  # 결제 실행이 시작도 못 하고 막힘(닫힘)
A_REVIEWED = 'paid_registration_deferred'  # 결제됨. 운영자가 확인하고 해당 주문의 등록 대조만 보류함
TERMINAL = (A_REDEEMED, A_NOT_PAID, A_BLOCKED, A_REVIEWED)


def reviewed_payment(att: dict[str, Any], run: dict[str, Any]) -> bool:
    return att.get('state') == A_REVIEWED and all(
        att.get(key) and att[key] == run.get(other)
        for key, other in [('order_no', 'order_no'), ('run_id', 'run_id'), ('attempt_id', 'attempt_id'), ('account', 'target_account')]
    )

V_PAID = 'paid'
V_NOT_PAID = 'not_paid'
V_UNKNOWN = 'unknown'


class LogCorrupt(Exception):
    """장부 파일이 깨졌거나 꼴이 다르다 — 빈 장부로 보지 않고 멈춘다."""


class LedgerBusy(Exception):
    """다른 실행이 장부를 쥐고 있거나 닫히지 않은 시도가 있다."""


def parse_kst(raw: object) -> datetime | None:
    """시간대가 있는 ISO 시각만 인정한다(시간대 없는 값은 비교가 어긋나 None)."""
    try:
        t = datetime.fromisoformat(str(raw))
    except ValueError:
        return None
    return t if t.tzinfo is not None else None


def pid_alive(pid: int) -> bool:
    """프로세스가 살아 있는가. Windows 에서 os.kill(pid, 0) 은 프로세스를 죽이므로 쓰지 않는다."""
    if pid <= 0:
        return False
    if sys.platform == 'win32':
        import ctypes

        k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        try:
            code = ctypes.c_ulong()
            if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                return True  # 모르면 살아 있다고 본다(막는 쪽)
            return code.value == 259  # STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def load_strict(path: Path, key: str) -> dict[str, Any]:
    """장부 읽기 — 없으면 빈 장부, 있는데 못 읽거나 꼴이 다르면 LogCorrupt(빈 장부로 둔갑시키지 않는다)."""
    try:
        raw = path.read_text(encoding='utf-8')
    except FileNotFoundError:
        return {key: []}
    except OSError as e:
        raise LogCorrupt(f'{path.name} 읽기 실패({type(e).__name__})') from e
    try:
        v = json.loads(raw)
    except ValueError as e:
        raise LogCorrupt(f'{path.name} 내용이 JSON 이 아님') from e
    if not isinstance(v, dict) or not isinstance(v.get(key), list) or any(not isinstance(x, dict) for x in v[key]):
        raise LogCorrupt(f'{path.name} 꼴이 다름')
    return v


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding='utf-8')
    tmp.replace(path)


def _prev_slot(t: datetime) -> datetime:
    """t 이하의 가장 가까운 예약 회차 시각(09·18·23시). 09시 전이면 전날 23시 회차로 내린다."""
    for h in reversed(SLOT_HOURS):
        if t.hour >= h:
            return t.replace(hour=h, minute=0, second=0, microsecond=0)
    return (t - timedelta(days=1)).replace(hour=SLOT_HOURS[-1], minute=0, second=0, microsecond=0)


def slot_id(now: datetime | None = None) -> str:
    """회차 표시 'YYYYMMDD-HH'(예약은 09·18·23시 KST, 이전 00·02·08·14·16·20시 표기 장부는 그대로 읽는다) — 사람이 장부를 읽을 때 쓰는 표시일 뿐 판정에는 쓰지 않는다.

    SAMBA_MONEY_CRON_SLOT=YYYYMMDDHH 가 실제 있는 날짜·회차 시각이면 그것을 쓴다. 없거나 값이 이상하면(수동 실행 포함)
    지금 시각 직전의 회차로 내린다.
    """
    raw = os.environ.get(SLOT_ENV, '').strip()
    if len(raw) == 10 and raw.isdigit() and int(raw[8:]) in SLOT_HOURS:
        try:
            datetime.strptime(raw[:8], '%Y%m%d')
        except ValueError:
            pass
        else:
            return f'{raw[:8]}-{raw[8:]}'
    t = now or buy.now_kst()
    return _prev_slot(t).strftime('%Y%m%d-%H')


# ───────────────────────── 시도 장부 ─────────────────────────


class Ledger:
    """결제 시도 장부 — 결제하기 전에 먼저 쓰고, 입증된 결과로만 닫는다. 쓰기는 잠금 파일로 겹치지 않게 한다."""

    def __init__(
        self,
        path: Path = LEDGER_PATH,
        *,
        now: Callable[[], datetime] = buy.now_kst,
        pid: Callable[[], int] = os.getpid,
        alive: Callable[[int], bool] = pid_alive,
    ) -> None:
        self.path = path
        self.lock_path = path.with_suffix(path.suffix + '.lock')
        self.now = now
        self.pid = pid
        self.alive = alive
        self._depth = 0

    # ─ 잠금 ─
    def _acquire(self, wait_s: float) -> None:
        deadline = time.monotonic() + wait_s
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        while True:
            try:
                fd = os.open(str(self.lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                holder = 0
                with contextlib.suppress(OSError, ValueError):
                    holder = int(self.lock_path.read_text(encoding='utf-8').strip() or 0)
                try:
                    age = time.time() - self.lock_path.stat().st_mtime
                except OSError:
                    continue  # 그 사이 풀렸다 — 다시 시도
                # 살아 있는 PID 가 쥔 잠금은 오래됐어도 뺏지 않는다. 죽은 PID 거나, 소유자를 모르는 오래된 빈 잠금만 치운다
                if (holder and not self.alive(holder)) or (not holder and age > LOCK_STALE_S):
                    with contextlib.suppress(OSError):
                        self.lock_path.unlink()
                    continue
                if time.monotonic() >= deadline:
                    raise LedgerBusy('다른 실행이 시도 장부를 쥐고 있음') from None
                time.sleep(0.2)
                continue
            with os.fdopen(fd, 'w', encoding='utf-8') as fp:
                fp.write(str(self.pid()))
            return

    @contextlib.contextmanager
    def locked(self, wait_s: float = 10.0) -> Any:
        if self._depth > 0:
            self._depth += 1
            try:
                yield
            finally:
                self._depth -= 1
            return
        self._acquire(wait_s)
        self._depth = 1
        try:
            yield
        finally:
            self._depth = 0
            with contextlib.suppress(OSError):
                self.lock_path.unlink()

    # ─ 읽기·쓰기 ─
    def load(self) -> dict[str, Any]:
        return load_strict(self.path, 'attempts')

    def attempts(self) -> list[dict[str, Any]]:
        return list(self.load()['attempts'])

    def get(self, attempt_id: str) -> dict[str, Any] | None:
        for a in self.attempts():
            if a.get('attempt_id') == attempt_id:
                return a
        return None

    def begin(
        self, *, account: str, slot: str | None = None, amount: int = AMOUNT_KRW, buyer: str = redeem.BUYER
    ) -> dict[str, Any]:
        """결제하기 '전에' 시도를 먼저 남긴다. 닫히지 않은 시도가 있으면 LedgerBusy(복구가 먼저 닫아야 한다)."""
        with self.locked():
            st = self.load()
            opened = [a for a in st['attempts'] if a.get('state') not in TERMINAL]
            if opened:
                raise LedgerBusy(
                    f'닫히지 않은 결제 시도 {len(opened)}건({opened[0].get("attempt_id")}, 상태 {opened[0].get("state")})'
                )
            t = self.now().isoformat(timespec='seconds')
            att: dict[str, Any] = {
                'attempt_id': f'{self.now().strftime("%Y%m%d%H%M%S")}-{uuid.uuid4().hex[:8]}',
                'slot': slot or slot_id(self.now()),
                'account': account,
                'buyer': buyer,
                'amount': amount,
                'state': A_INTENT,
                'created_kst': t,
                'updated_kst': t,
                'pid': self.pid(),
                'run_id': None,
                'order_no': None,
            }
            st['attempts'] = [*st['attempts'], att][-LEDGER_KEEP:]
            _write_json(self.path, st)
            return dict(att)

    def update(self, attempt_id: str, **fields: Any) -> dict[str, Any]:
        with self.locked():
            st = self.load()
            for a in st['attempts']:
                if a.get('attempt_id') == attempt_id:
                    a.update(fields)
                    a['updated_kst'] = self.now().isoformat(timespec='seconds')
                    _write_json(self.path, st)
                    return dict(a)
            raise LogCorrupt(f'시도 {attempt_id} 가 장부에 없음')


# ───────────────────────── 주문내역 판정(순수) ─────────────────────────


@dataclass(frozen=True)
class Verdict:
    kind: str  # V_PAID | V_NOT_PAID | V_UNKNOWN
    order_no: str | None = None
    why: str = ''


def history_valid(nos: object, window_start: datetime, now: datetime) -> tuple[bool, str]:
    """주문내역 한 번 읽은 결과가 '없다'를 말할 근거가 되는가.

    - 비어 있으면(로그인만 되고 목록이 안 그려진 일반 페이지) 불인정 — 계정엔 늘 주문이 있다.
    - 모든 번호가 주문번호 꼴이고, 최신순으로 정렬돼 있고, 미래가 아니어야 한다.
    - 창 시작보다 오래된 주문이 목록에 보여야 한다 — 그래야 창 안 주문이 목록 밖으로 밀려나지 않았다고 볼 수 있다.
    """
    if not isinstance(nos, list) or not nos:
        return False, '주문내역이 비어 있음(목록이 안 그려졌을 수 있음)'
    ats: list[datetime] = []
    for n in nos:
        if not isinstance(n, str) or not redeem.ORDER_NO_RE.match(n):
            return False, '주문번호 꼴이 다른 항목이 섞임'
        at = ordered_at(n)
        if at is None:
            return False, '주문번호에서 시각을 못 읽음'
        ats.append(at)
    if any(ats[i] < ats[i + 1] for i in range(len(ats) - 1)):
        return False, '주문내역이 최신순이 아님'
    if ats[0] > now + FUTURE_SLACK:
        return False, '주문내역에 미래 시각이 있음'
    if not min(ats) < window_start:
        return False, '주문내역이 시간 창 시작까지 안 덮임(목록이 잘렸을 수 있음)'
    return True, ''


def history_candidates(
    nos: Iterable[str],
    window_start: datetime,
    window_end: datetime,
    baseline: Iterable[str] | None,
    known: Iterable[str],
) -> list[str]:
    """시간 창 안의 새 주문 — 기준 목록과 이미 알려진 다른 결제 번호는 뺀다."""
    skip = set(baseline or ()) | set(known)
    out = []
    for n in nos:
        at = ordered_at(n)
        if n in skip or at is None:
            continue
        if window_start <= at <= window_end:
            out.append(n)
    return sorted(set(out))


@dataclass(frozen=True)
class HistoryRead:
    """주문내역 한 번 읽은 결과 — 어느 계정으로 읽었는지(검증)와 완전히 새로 읽었는지(새로고침)까지 담는다."""

    nos: list[str] | None
    account: str | None = None  # 읽은 화면에서 확인된 로그인 계정(검증 못 하면 None)
    fresh: bool = False  # 캐시·이전 화면이 아니라 완전히 새로고침해 읽었는가


def judge_history(
    reads: Sequence[object],
    *,
    window_start: datetime,
    window_end: datetime,
    baseline: Iterable[str] | None,
    known: Iterable[str],
    now: datetime,
    buyer: str = redeem.BUYER,
    owned: tuple[bool, str] = (True, ''),
) -> Verdict:
    """주문내역 여러 번 읽은 것 → 결제됨(1개)/미결제(0개)/모름. 읽기마다 유효하고 후보가 같아야 확정한다.

    - 읽기는 HistoryRead(또는 번호 목록 — 이 경우 계정·새로고침 미검증)다.
    - 미결제는 결제 창이 끝난 뒤(window_end + 여유), 모든 읽기가 구매 계정(buyer)으로 검증된 새로고침일 때만 확정한다.
    - 결제됨은 후보가 1개이고 owned(그 시도의 실행 기록 근거)가 통과할 때만 확정한다 — 아니면 보류.
    """
    if len(reads) < 2:
        return Verdict(V_UNKNOWN, None, '주문내역을 두 번 읽지 못함')
    known_set = set(known)
    sets: list[tuple[str, ...]] = []
    verified = True
    for rd in reads:
        if rd is None:
            return Verdict(V_UNKNOWN, None, '주문내역 조회 실패')
        if not isinstance(rd, HistoryRead):
            rd = HistoryRead(rd if isinstance(rd, list) else None)  # type: ignore[arg-type]
        if rd.nos is None:
            return Verdict(V_UNKNOWN, None, '주문내역 조회 실패')
        ok, why = history_valid(rd.nos, window_start, now)
        if not ok:
            return Verdict(V_UNKNOWN, None, why)
        verified = verified and rd.account == buyer and rd.fresh
        sets.append(tuple(history_candidates(rd.nos, window_start, window_end, baseline, known_set)))
    if len(set(sets)) != 1:
        return Verdict(V_UNKNOWN, None, '읽을 때마다 새 주문 후보가 달라짐')
    cand = sets[0]
    if not cand:
        if not verified:
            return Verdict(V_UNKNOWN, None, f'구매 계정({buyer})·새로고침이 검증된 주문내역이 아니라 미결제 입증 불가')
        if now < window_end + WINDOW_MARGIN:
            return Verdict(V_UNKNOWN, None, '결제 창이 아직 안 지남 — 미결제 입증은 창이 지난 뒤에만')
        return Verdict(V_NOT_PAID, None, '결제 창이 지난 뒤 검증된 새로고침 주문내역 두 번에 새 주문 없음')
    if len(cand) > 1:
        return Verdict(V_UNKNOWN, None, f'새 주문 후보 {len(cand)}개 — 어느 것인지 확정 못 함')
    if not verified:
        return Verdict(V_UNKNOWN, None, f'구매 계정({buyer})·새로고침이 검증된 주문내역이 아니라 후보 {cand[0]} 를 확정 못 함')
    if not owned[0]:
        return Verdict(V_UNKNOWN, None, f'후보 {cand[0]} 가 이 시도의 것이라는 근거 부족 — {owned[1]}')
    return Verdict(V_PAID, cand[0], '시간 창 안 새 주문 1개·시도 근거 일치')


# ───────────────────────── 복구 ─────────────────────────


@dataclass
class Report:
    ok: bool = True
    reasons: list[str] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)
    new_registered: list[dict[str, Any]] = field(default_factory=list)  # 이번 복구가 직접 등록한 것(장수 합산용)

    def block(self, why: str) -> Report:
        self.ok = False
        self.reasons.append(why)
        return self


def _valid_balance(v: object) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


@dataclass
class Recovery:
    """읽기 전용 증거 대조 + (입증될 때만) 원래 계정에 한 번 등록. reg 는 Registrar 같은 것."""

    reg: Any  # balance(account) / voucher_orders() / voucher_link(order_no) / close_all()
    ledger: Ledger
    notify: Any = None
    buy_state_path: Path = buy.STATE_PATH
    redeem_state_path: Path = redeem.STATE_PATH
    progress_path: Path | None = None
    accounts: Sequence[str] = redeem.ACCOUNTS
    target_krw: int = TARGET_KRW
    redeem_link_fn: Callable[..., redeem.RedeemResult] = redeem.redeem_link_once
    sleep: Callable[[float], None] = time.sleep
    now: Callable[[], datetime] = buy.now_kst
    read_gap_s: float = READ_GAP_S
    pid: Callable[[], int] = os.getpid
    alive: Callable[[int], bool] = pid_alive

    # ─ 보조 ─
    def _set_attempt_context(self, att: dict[str, Any]) -> bool:
        from samba_agent.ops.money_voucher_selection import product_for

        buyer = att.get('buyer', redeem.BUYER)
        amount = att.get('amount', AMOUNT_KRW)
        if not isinstance(buyer, str) or not buyer.strip() or type(amount) is not int or product_for(amount) is None:
            return False
        if isinstance(self.reg, redeem.Registrar):
            self.reg.buyer = buyer
            self.reg.amount = amount
        elif buyer != redeem.BUYER or amount != AMOUNT_KRW:
            return False
        return True

    def _say(self, text: str) -> None:
        if self.notify is not None:
            with contextlib.suppress(Exception):
                self.notify.post(text)

    def _progress_rows(self) -> list[dict[str, Any]]:
        if self.progress_path is None:
            return []
        rows: list[dict[str, Any]] = []
        try:
            for line in self.progress_path.read_text(encoding='utf-8').splitlines():
                with contextlib.suppress(ValueError):
                    v = json.loads(line)
                    if isinstance(v, dict):
                        rows.append(v)
        except OSError:
            return []
        return rows

    def _known_orders(
        self,
        pay_state: dict[str, Any],
        red_state: dict[str, Any],
        led_state: dict[str, Any],
        *,
        skip_run: str | None,
        skip_attempt: str | None,
    ) -> set[str]:
        """이미 다른 결제로 알려진 주문번호(이 시도·이 실행 자신은 뺀다)."""
        known: set[str] = set()
        for r in pay_state.get('runs', []):
            if r.get('order_no') and r.get('run_id') != skip_run:
                known.add(str(r['order_no']))
        for e in red_state.get('redeemed', []):
            if e.get('order_no'):
                known.add(str(e['order_no']))
        for a in led_state.get('attempts', []):
            if a.get('order_no') and a.get('attempt_id') != skip_attempt:
                known.add(str(a['order_no']))
        for row in self._progress_rows():
            if row.get('order_no'):
                known.add(str(row['order_no']))
        return known

    @staticmethod
    def _other_payment_orders(
        pay_state: dict[str, Any], led_state: dict[str, Any], *, skip_run: str | None, skip_attempt: str | None
    ) -> set[str]:
        """다른 결제 실행·다른 시도가 이미 가진 주문번호 — 같은 번호가 이 시도에도 붙으면 '같은 번호의 다른 결제'다.

        등록 장부·진행 기록은 이 시도 자신의 주문도 정상적으로 담으므로 여기엔 넣지 않는다.
        """
        out: set[str] = set()
        for r in pay_state.get('runs', []):
            if r.get('order_no') and r.get('run_id') != skip_run:
                out.add(str(r['order_no']))
        for a in led_state.get('attempts', []):
            if a.get('order_no') and a.get('attempt_id') != skip_attempt:
                out.add(str(a['order_no']))
        return out

    def _read_one(self) -> HistoryRead | None:
        """주문내역 한 번 읽기. 계정·새로고침을 증명하는 voucher_orders_proof 가 있으면 그것을, 없으면 미검증 읽기로 둔다."""
        proof = getattr(self.reg, 'voucher_orders_proof', None)
        if callable(proof):
            v = proof()
            if isinstance(v, HistoryRead):
                return v
            if isinstance(v, dict):
                return HistoryRead(v.get('nos'), v.get('account'), v.get('fresh') is True)
            return None
        nos = self.reg.voucher_orders()
        return None if nos is None else HistoryRead(nos)

    def _read_history(self) -> list[HistoryRead | None]:
        reads: list[HistoryRead | None] = []
        for i in range(2):
            if i:
                self.sleep(self.read_gap_s)
            try:
                reads.append(self._read_one())
            except Exception as e:  # noqa: BLE001 — 조회 오류(BridgeError 포함)는 '못 읽음'
                log.warning('주문내역 조회 오류: %s', type(e).__name__)
                reads.append(None)
        return reads

    def _history_verdict(
        self,
        *,
        window_start: datetime,
        window_end: datetime,
        baseline: object,
        known: set[str],
        owned: tuple[bool, str] = (True, ''),
        backed: set[str] | None = None,
    ) -> Verdict:
        now = self.now()
        v = judge_history(
            self._read_history(),
            window_start=window_start,
            window_end=window_end,
            baseline=baseline if isinstance(baseline, list) else None,
            known=known,
            now=now,
            owned=owned,
            buyer=getattr(self.reg, 'buyer', redeem.BUYER),
        )
        if v.kind == V_NOT_PAID and backed is not None:
            # 창 안에 결제 실행 기록 없이 등록 장부·진행 기록에만 있는 주문 — 이 시도의 것일 수 있어 '미결제'로 덮지 않는다
            orphans = sorted(
                n for n in known if n not in backed and (at := ordered_at(n)) is not None and window_start <= at <= window_end
            )
            if orphans:
                return Verdict(V_UNKNOWN, None, f'창 안에 결제 실행 기록 없는 기록 주문 {orphans[0]} 가 있어 미결제 입증 불가')
        return v

    @staticmethod
    def _backed_orders(pay_state: dict[str, Any], led_state: dict[str, Any]) -> set[str]:
        """다른 결제 실행·시도 기록이 직접 소유한 주문번호."""
        out = {str(r['order_no']) for r in pay_state.get('runs', []) if r.get('order_no')}
        out |= {str(a['order_no']) for a in led_state.get('attempts', []) if a.get('order_no')}
        return out

    @staticmethod
    def _window(start: datetime | None, click: datetime | None) -> tuple[datetime, datetime] | None:
        if start is None:
            return None
        anchor = min(start, click) if click else start
        return anchor - WINDOW_MARGIN, (click or start) + PAY_WINDOW

    def _overlapping_open(
        self,
        pay_state: dict[str, Any],
        led_state: dict[str, Any],
        mine: tuple[datetime, datetime],
        *,
        skip_run: str | None,
        skip_attempt: str | None,
    ) -> str | None:
        """내 창과 겹치는 다른 미확정 시도·실행 — 있으면 새 주문 1개가 누구 것인지 가를 수 없다."""
        for a in led_state.get('attempts', []):
            if a.get('attempt_id') == skip_attempt or a.get('state') in (*TERMINAL, A_PAID):
                continue
            w = self._window(parse_kst(a.get('created_kst')), None)
            if w is None or (w[0] <= mine[1] and mine[0] <= w[1]):
                return f'다른 미확정 시도 {a.get("attempt_id")}'
        for r in pay_state.get('runs', []):
            if r.get('stage') != 'pay' or r.get('run_id') == skip_run or r.get('dry_run_digits') is not None:
                continue
            if r.get('result') not in (None, '', buy.R_UNKNOWN):
                continue
            w = self._window(parse_kst(r.get('started_kst')), parse_kst(r.get('pay_click_kst')))
            if w is None or (w[0] <= mine[1] and mine[0] <= w[1]):
                return f'다른 미확정 결제 실행 {r.get("run_id")}'
        return None

    def _owned(
        self,
        run: dict[str, Any] | None,
        att: dict[str, Any] | None,
        pay_state: dict[str, Any],
        led_state: dict[str, Any],
        mine: tuple[datetime, datetime],
    ) -> tuple[bool, str]:
        """주문내역의 새 주문 1개를 이 시도·실행의 것으로 볼 근거(실행 기록)가 있는가. 후보가 하나라는 사실만으로는 부족하다."""
        if run is None:
            return False, '이 시도의 결제 실행 기록이 없음'
        if parse_kst(run.get('pay_click_kst')) is None:
            return False, '결제하기를 누른 시각 기록이 없음'
        if not isinstance(run.get('baseline'), list):
            return False, '결제 전 주문내역(기준 목록) 기록이 없음'
        expected_amount = att.get('amount') if att is not None else AMOUNT_KRW
        from samba_agent.ops.money_voucher_selection import product_for

        if type(expected_amount) is not int or product_for(expected_amount) is None or run.get('amount') != expected_amount:
            return False, '실행 기록과 시도 장부의 상품권 금액이 다르거나 없음'
        if att is not None:
            if run.get('buyer', redeem.BUYER) != att.get('buyer', redeem.BUYER):
                return False, '실행 기록과 시도 장부의 구매 계정이 다름'
            if run.get('attempt_id') != att.get('attempt_id'):
                return False, '실행 기록의 attempt_id 가 시도와 다름'
            if att.get('run_id') and att.get('run_id') != run.get('run_id'):
                return False, '시도 장부의 run_id 가 실행 기록과 다름'
            if run.get('target_account') != att.get('account'):
                return False, '실행 기록의 대상 계정이 시도와 다름'
        other = self._overlapping_open(
            pay_state, led_state, mine, skip_run=run.get('run_id'), skip_attempt=(att or {}).get('attempt_id')
        )
        if other:
            return False, f'{other} 와 창이 겹쳐 가를 수 없음'
        return True, ''

    @staticmethod
    def _run_of(pay_state: dict[str, Any], att: dict[str, Any]) -> dict[str, Any] | None:
        for r in pay_state.get('runs', []):
            if r.get('stage') != 'pay':
                continue
            if r.get('attempt_id') == att.get('attempt_id') or (att.get('run_id') and r.get('run_id') == att.get('run_id')):
                return r
        return None

    def _rewrite_run(self, run: dict[str, Any] | None, result: str, order_no: str | None, note: str) -> None:
        """증거로 확정한 결과를 결제 실행 기록에 반영한다(이후 preflight·slot 점검이 같은 사실을 본다)."""
        if run is None:
            return
        fixed = dict(run)
        fixed.update(
            result=result,
            order_no=order_no,
            reason=f'{run.get("reason") or "결과 없음"} → 복구 대조: {note}',
            step='done',
        )
        buy.save_run(self.buy_state_path, fixed)

    # ─ 시도 한 건의 결제 여부 ─
    def assess_attempt(self, attempt_id: str) -> Verdict:
        """시도의 결제 여부를 주문내역으로 입증(읽기). 입증되면 결제 실행 기록·시도 장부를 갱신한다."""
        try:
            pay_state = load_strict(self.buy_state_path, 'runs')
            red_state = load_strict(self.redeem_state_path, 'redeemed')
            led_state = self.ledger.load()
        except LogCorrupt as e:
            return Verdict(V_UNKNOWN, None, f'장부 손상: {e}')
        att = next((a for a in led_state['attempts'] if a.get('attempt_id') == attempt_id), None)
        if att is None:
            return Verdict(V_UNKNOWN, None, '시도 장부에 없음')
        return self._assess(att, pay_state, red_state, led_state)

    def _assess(
        self,
        att: dict[str, Any],
        pay_state: dict[str, Any],
        red_state: dict[str, Any],
        led_state: dict[str, Any],
    ) -> Verdict:
        run = self._run_of(pay_state, att)
        known = self._known_orders(
            pay_state,
            red_state,
            led_state,
            skip_run=run.get('run_id') if run else None,
            skip_attempt=att.get('attempt_id'),
        )
        # 결제됨이 이미 기록돼 있으면(실행 기록의 주문번호와 장부가 어긋나지 않을 때) 그것을 쓴다
        recorded: str | None = None
        if run is not None and run.get('result') in PAID_RESULTS:
            recorded = str(run.get('order_no') or '')
            if not recorded:
                return Verdict(V_UNKNOWN, None, '결제됨 기록인데 주문번호 없음')
            if att.get('order_no') and str(att['order_no']) != recorded:
                return Verdict(V_UNKNOWN, None, '시도 장부와 결제 실행 기록의 주문번호가 다름')
        elif att.get('state') == A_PAID and att.get('order_no') and run is None:
            recorded = str(att['order_no'])
        if recorded is not None:
            if not redeem.ORDER_NO_RE.match(recorded):
                return Verdict(V_UNKNOWN, None, '주문번호 꼴이 다름')
            if recorded in self._other_payment_orders(
                pay_state,
                led_state,
                skip_run=run.get('run_id') if run else None,
                skip_attempt=att.get('attempt_id'),
            ):
                return Verdict(V_UNKNOWN, None, f'주문 {recorded} 가 다른 결제 기록에도 있음 — 같은 번호의 다른 결제')
            return Verdict(V_PAID, recorded, '결제 기록')
        created = parse_kst(att.get('created_kst'))
        if created is None:
            return Verdict(V_UNKNOWN, None, '시도 시각을 못 읽음')
        click = parse_kst(run.get('pay_click_kst')) if run else None
        win = self._window(created, click)
        if win is None:
            return Verdict(V_UNKNOWN, None, '시도 시각을 못 읽음')
        v = self._history_verdict(
            window_start=win[0],
            window_end=win[1],
            baseline=run.get('baseline') if run else None,
            known=known,
            owned=self._owned(run, att, pay_state, led_state, win),
            backed=self._backed_orders(pay_state, led_state),
        )
        if v.kind == V_PAID and att.get('decline_evidence'):
            # 이 실행에서 카드 승인한도 거절 응답이 있었는데 주문내역에는 새 주문이 보인다 — 증거가 서로 충돌한다.
            # 명시적 주문·결제 식별자(위 '결제 기록')가 없으면 후보 1개만 보고 결제·등록으로 인정하지 않고 보류한다(기록도 바꾸지 않음).
            return Verdict(V_UNKNOWN, None, '승인한도 거절 기록과 주문내역의 새 주문이 충돌 — 명시적 주문 식별자 없이 후보만으로 결제 인정 불가')
        if v.kind == V_NOT_PAID and run is not None and att.get('amount', AMOUNT_KRW) >= 100_000:
            pin_entered = run.get('phone_pin_entered') is True or str(run.get('reason') or '').startswith('비밀번호 입력 뒤 폰 거절')
            if pin_entered:
                return Verdict(V_UNKNOWN, None, '비밀번호 입력 후 주문이 없어 카드 승인 상태를 확인할 수 없음')
        if v.kind == V_NOT_PAID:
            if run is not None and run.get('result') != buy.R_NOT_PAID:
                self._rewrite_run(run, buy.R_NOT_PAID, None, v.why)
            self.ledger.update(str(att['attempt_id']), state=A_NOT_PAID, note=v.why)
        elif v.kind == V_PAID:
            self._rewrite_run(run, buy.R_PAID, v.order_no, v.why)
            self.ledger.update(str(att['attempt_id']), state=A_PAID, order_no=v.order_no, run_id=(run or {}).get('run_id'), via='history')
        return v

    # ─ 등록 ─
    def _entries(self, order_no: str) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
        """(등록을 눌렀거나 누른 건지 모르는 항목들, 열린 의도). 못 눌렀다고 닫힌 항목은 뺀다."""
        st = load_strict(self.redeem_state_path, 'redeemed')
        mine = [e for e in st['redeemed'] if str(e.get('order_no') or '') == order_no]
        pressed = [e for e in mine if e.get('submitted')]
        return pressed, redeem.open_intents(st).get(order_no)

    def _is_success(self, e: dict[str, Any], order_no: str, account: str | None) -> bool:
        """명시적 등록 결과 — 주문번호·대상 계정이 다 적혀 있고 '등록됨'·+7만원일 때만. account 가 None 이면 알려진 계정 중 하나."""
        acc = e.get('account')
        if str(e.get('order_no') or '') != order_no or acc not in self.accounts or (account is not None and acc != account):
            return False
        amount = getattr(self.reg, 'amount', AMOUNT_KRW)
        buyer = getattr(self.reg, 'buyer', redeem.BUYER)
        if e.get('amount', AMOUNT_KRW) != amount or e.get('buyer', redeem.BUYER) != buyer:
            return False
        b, a = e.get('before'), e.get('after')
        return bool(
            e.get('submitted')
            and e.get('result') == redeem.R_REDEEMED
            and _valid_balance(b)
            and (e['history_verified'] is True if 'history_verified' in e else _valid_balance(a) and int(a) - int(b) == amount)
        )

    def _ensure_registered(self, account: str, order_no: str, rep: Report) -> str:
        """결제된 주문을 account 에 '정확히 한 번' 등록되게 한다 → 'done'(이미 등록)|'registered'(방금 등록)|'blocked'."""
        if account not in self.accounts:
            rep.block(f'주문 {order_no}: 대상 계정이 장부에 없거나 모르는 값({account})')
            return 'blocked'
        try:
            pressed, intent = self._entries(order_no)
        except LogCorrupt as e:
            rep.block(f'등록 장부 손상: {e}')
            return 'blocked'
        wrong = [e for e in [*pressed, *([intent] if intent else [])] if e.get('account') and e.get('account') != account]
        if wrong:
            rep.block(f'주문 {order_no} 는 다른 계정({wrong[-1].get("account")})으로 등록을 눌러 봄 — 대상 {account} 와 달라 멈춤')
            return 'blocked'
        if any(self._is_success(e, order_no, account) for e in pressed):
            rep.actions.append(f'주문 {order_no} 는 {account} 에 이미 등록됨 — 건너뜀')
            return 'done'
        if not pressed and intent is None:
            return self._register_now(account, order_no, rep)
        return self._verify_unknown_submit(account, order_no, pressed, intent, rep)

    def _register_now(self, account: str, order_no: str, rep: Report) -> str:
        amount = getattr(self.reg, 'amount', AMOUNT_KRW)
        try:
            bal = self.reg.balance(account)
        except Exception as e:  # noqa: BLE001
            log.warning('잔액 읽기 오류: %s', type(e).__name__)
            bal = None
        if not _valid_balance(bal):
            rep.block(f'주문 {order_no}: {account} 잔액을 못 읽어 등록하지 않음')
            return 'blocked'
        if int(bal) + amount > self.target_krw:
            rep.block(
                f'주문 {order_no}: {account} 잔액 {int(bal):,}원에 {amount:,}원을 더하면 한도 {self.target_krw:,}원 초과 — 등록하지 않음'
            )
            return 'blocked'
        kwargs: dict[str, Any] = {'state_path': self.redeem_state_path, 'notify': None}
        if amount != AMOUNT_KRW:
            kwargs['amount'] = amount
        res = self.redeem_link_fn(self.reg, account, order_no, **kwargs)
        ok = (
            res.ok
            and _valid_balance(res.before)
            and (res.history_verified or (_valid_balance(res.after) and int(res.after) - int(res.before) == amount))  # type: ignore[arg-type]
        )
        if not ok:
            rep.block(f'주문 {order_no} 결제됨 — {account} 등록 {res.result}: {res.reason}')
            return 'blocked'
        rep.actions.append(f'주문 {order_no} → {account} 등록 완료(+{amount:,}원)')
        item = {'order_no': order_no, 'account': account}
        if amount != AMOUNT_KRW:
            item['amount'] = amount
        rep.new_registered.append(item)
        return 'registered'

    def _verify_unknown_submit(
        self,
        account: str,
        order_no: str,
        pressed: list[dict[str, Any]],
        intent: dict[str, Any] | None,
        rep: Report,
    ) -> str:
        """등록을 눌렀는지·반영됐는지 모른다 — 다시 제출하지 않는다.

        잔액 +7만원이나 선물 링크 공유 꺼짐만으로는 등록 성공을 기록하지 않는다(다른 입금·다른 주문 등록과 구분이 안 된다).
        주문번호·대상 계정이 적힌 명시적 등록 결과(_ensure_registered 가 이미 확인)가 없으면 보류하고 매 회 다시 본다.
        """
        base = intent or (pressed[-1] if pressed else {})
        rep.block(
            f'주문 {order_no}: {account} 등록 결과가 명시적으로 확인되지 않음(등록 장부 상태 {base.get("result") or "?"}) — '
            '잔액·링크 공유 상태만으로는 등록됨으로 기록하지 않고, 다시 제출하지 않음, 다음 예약에 재조회'
        )
        return 'blocked'

    # ─ 이전 배포 실행(시도 장부 없음) ─
    def _infer_legacy_target(self, order_no: str, red_state: dict[str, Any], rep: Report) -> bool:
        """대상 계정이 기록에 없는 결제 — 명시적 등록 기록이 없으면 잔액·링크 상태로 추측하지 않고 보류한다(항상 False, 기록 안 씀)."""
        rep.block(
            f'주문 {order_no}: 이전 배포 결제 — 주문번호와 대상 계정이 적힌 명시적 등록 기록이 없어 보류'
            '(잔액 변화·링크 공유 꺼짐만으로는 등록됨으로 기록하지 않음), 다음 예약에 재조회'
        )
        return False

    def _resolve_legacy_run(
        self, run: dict[str, Any], pay_state: dict[str, Any], red_state: dict[str, Any], led_state: dict[str, Any], rep: Report
    ) -> None:
        started = parse_kst(run.get('started_kst'))
        if started is None:
            rep.block(f'실행 {run.get("run_id")}: 시작 시각을 못 읽음')
            return
        click = parse_kst(run.get('pay_click_kst'))
        win = self._window(started, click)
        assert win is not None
        v = self._history_verdict(
            window_start=win[0],
            window_end=win[1],
            baseline=run.get('baseline'),
            known=self._known_orders(pay_state, red_state, led_state, skip_run=run.get('run_id'), skip_attempt=None),
            owned=self._owned(run, None, pay_state, led_state, win),
            backed=self._backed_orders(pay_state, led_state),
        )
        if v.kind == V_NOT_PAID:
            self._rewrite_run(run, buy.R_NOT_PAID, None, v.why)
            rep.actions.append(f'실행 {run.get("run_id")}: 미결제 입증({v.why})')
            return
        if v.kind == V_UNKNOWN or not v.order_no:
            rep.block(f'실행 {run.get("run_id")}({run.get("started_kst")}): 결제 여부 불명 — {v.why}')
            return
        self._rewrite_run(run, buy.R_PAID, v.order_no, v.why)
        rep.actions.append(f'실행 {run.get("run_id")}: 결제됨 입증 — 주문 {v.order_no}')
        self._check_paid_registered(v.order_no, None, red_state, rep)

    def _check_paid_registered(self, order_no: str, account: str | None, red_state: dict[str, Any], rep: Report) -> None:
        """대상 계정이 알려진 결제(account)는 _ensure_registered, 모르는 결제는 등록 기록이 있거나 잔액 증거가 있어야 한다."""
        if account is not None:
            self._ensure_registered(account, order_no, rep)
            return
        try:
            pressed, intent = self._entries(order_no)
        except LogCorrupt as e:
            rep.block(f'등록 장부 손상: {e}')
            return
        if any(self._is_success(e, order_no, None) for e in pressed):
            return
        if pressed or intent is not None:
            rep.block(f'주문 {order_no}: 등록을 눌렀는지 불명(대상 계정 기록 없음) — 다시 제출하지 않음, 다음 예약에 재조회')
            return
        self._infer_legacy_target(order_no, red_state, rep)

    # ─ 진입점 ─
    def recover(self) -> Report:
        """새 결제 전에 부른다. Report.ok 가 아니면 새 결제를 시작하지 않는다."""
        rep = Report()
        try:
            with self.ledger.locked(wait_s=0.0):
                self._recover_locked(rep)
        except LedgerBusy as e:
            rep.block(str(e))
        except LogCorrupt as e:
            rep.block(f'장부 손상: {e}')
        except Exception as e:  # noqa: BLE001 — 복구 오류는 허가가 아니라 멈춤
            log.warning('복구 오류: %s', type(e).__name__)
            rep.block(f'복구 중 오류 {type(e).__name__}: {redeem.scrub(str(e))[:120]}')
        for line in rep.actions:
            self._say('복구: ' + line)
        for line in rep.reasons:
            self._say('⛔ 복구 불가: ' + line)
        return rep

    def _recover_locked(self, rep: Report) -> None:
        pay_state = load_strict(self.buy_state_path, 'runs')
        red_state = load_strict(self.redeem_state_path, 'redeemed')
        led_state = self.ledger.load()

        # 1) 시도 장부에서 닫히지 않은 것
        linked_runs: set[str] = set()
        for att in led_state['attempts']:
            if att.get('run_id'):
                linked_runs.add(str(att['run_id']))
        for r in pay_state['runs']:
            if r.get('attempt_id'):
                linked_runs.add(str(r.get('run_id')))
        for att in list(led_state['attempts']):
            if att.get('state') in TERMINAL:
                continue
            if int(att.get('pid') or 0) not in (0, self.pid()) and self.alive(int(att.get('pid') or 0)):
                rep.block(f'시도 {att.get("attempt_id")}: 다른 실행(pid {att.get("pid")})이 아직 진행 중일 수 있음')
                return
            self._recover_attempt(att, rep)
            if not rep.ok:
                return
            pay_state = load_strict(self.buy_state_path, 'runs')
            red_state = load_strict(self.redeem_state_path, 'redeemed')
            led_state = self.ledger.load()

        # 2) 이전 배포 실행 — 결과가 안 나온 pay 실행(날짜 무관, 시도 장부에 안 묶인 것)
        if not self._set_attempt_context({'buyer': redeem.BUYER, 'amount': AMOUNT_KRW}):
            rep.block('이전 결제의 구매 계정 설정 실패')
            return
        for run in pay_state['runs']:
            if run.get('stage') != 'pay' or str(run.get('run_id')) in linked_runs:
                continue
            if run.get('dry_run_digits') is not None:
                continue  # 시험(결제 안 함)
            if run.get('result') in (None, '', buy.R_UNKNOWN):
                self._resolve_legacy_run(run, pay_state, red_state, led_state, rep)
                if not rep.ok:
                    return
                pay_state = load_strict(self.buy_state_path, 'runs')
                red_state = load_strict(self.redeem_state_path, 'redeemed')
                led_state = self.ledger.load()

        # 3) 가장 최근 결제(날짜 무관)가 등록으로 이어졌는지 — 시도 장부에 묶인 것은 위에서 끝냈다
        paid_runs = sorted(
            (r for r in pay_state['runs'] if r.get('stage') == 'pay' and r.get('result') in PAID_RESULTS and r.get('order_no')),
            key=lambda r: str(r.get('started_kst', '')),
        )
        if paid_runs:
            last = paid_runs[-1]
            att_of = next((a for a in led_state['attempts'] if a.get('run_id') == last.get('run_id') or a.get('order_no') == last.get('order_no')), None)
            if att_of is None:
                self._check_paid_registered(str(last['order_no']), None, red_state, rep)
            elif att_of.get('state') != A_REDEEMED and not reviewed_payment(att_of, last):
                if not self._set_attempt_context(att_of):
                    rep.block('마지막 결제의 구매 계정 또는 금액을 확인할 수 없음')
                    return
                self._check_paid_registered(str(last['order_no']), str(att_of.get('account')), red_state, rep)

        # 4) 등록 장부의 열린 의도(시도 장부에 없는 것) — 눌렀는지 모름
        red_state = load_strict(self.redeem_state_path, 'redeemed')
        for no, e in redeem.open_intents(red_state).items():
            if not self._set_attempt_context(e):
                rep.block(f'주문 {no}: 열린 등록 의도의 구매 계정 또는 금액을 확인할 수 없음')
                return
            acc = str(e.get('account') or '')
            if acc not in self.accounts:
                rep.block(f'주문 {no}: 열린 등록 의도의 계정을 모름')
                return
            if self._ensure_registered(acc, no, rep) == 'blocked':
                return

    def _recover_attempt(self, att: dict[str, Any], rep: Report) -> None:
        aid = str(att['attempt_id'])
        if not self._set_attempt_context(att):
            rep.block(f'시도 {aid}: 구매 계정 또는 상품권 금액을 확인할 수 없음')
            return
        pay_state = load_strict(self.buy_state_path, 'runs')
        red_state = load_strict(self.redeem_state_path, 'redeemed')
        led_state = self.ledger.load()
        v = self._assess(att, pay_state, red_state, led_state)
        if v.kind == V_UNKNOWN:
            rep.block(f'시도 {aid}({att.get("account")}, 회차 {att.get("slot")}): 결제 여부 불명 — {v.why} · 다음 예약에 재조회')
            return
        if v.kind == V_NOT_PAID:
            rep.actions.append(f'시도 {aid}: 미결제 입증 — {v.why}')
            return
        no = str(v.order_no)
        rep.actions.append(f'시도 {aid}: 결제됨 — 주문 {no} ({v.why})')
        outcome = self._ensure_registered(str(att.get('account') or ''), no, rep)
        if outcome == 'blocked':
            return
        self.ledger.update(aid, state=A_REDEEMED, order_no=no, redeemed_via='recovery' if outcome == 'registered' else 'already')
