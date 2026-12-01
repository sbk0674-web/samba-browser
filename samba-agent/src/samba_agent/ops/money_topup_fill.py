"""무신사머니 두 계정(edelvise06 → cannonfort)을 200만원까지 7만원권으로 채운다.

사장님 지시(2026-12-01). 실행: `bash tmp/mvb/py.sh -m samba_agent.ops.money_topup_fill [--plan] [--max-count N]`

- 계정마다 잔액을 읽어 장수 = (2,000,000 − 잔액) // 70,000 (200만원을 넘기지 않는다).
- 한 장마다: money_voucher_buy pay(구매는 항상 edelvise06, 받는 분 이름은 환경변수) → 결제됨이면 대상 계정에 등록 → 잔액 +70,000 확인.
- 보내는 방식 기본은 '링크로 보내기'(--send-via link): 결제한 주문의 선물 링크를 주문 상세 API 에서 얻어 대상 계정
  프로필로 열고 [등록하기](money_voucher_redeem.redeem_link_once). 폰 카카오톡은 열지 않는다.
  '연락처로 보내기'(--send-via contact)는 예전대로 알림톡 번호를 폰에서 읽는다(대기 기본 900초 — 알림톡이 9분 늦은 적 있음).
- 한 장이 '미결제로 확인'(안됨·헥토만·승인 단계 전 중단)이면 멈추지 않고 30초 쉬고 같은 계정의 다음 장으로 넘어간다.
  연속 3번이면 멈춘다. '확인불가'(결제 여부 모름)는 2분 뒤 상품권 주문내역으로 한 번 더 판정해 새 주문이 없으면
  미결제로 보고 이어가고(새 주문이 있으면 결제됨으로 등록까지), 그래도 모르면 멈춘다.
  결제는 됐는데 등록 실패·잔액 불일치면 즉시 멈춘다.
- 실패한 장의 사유(pay 요약의 reason·phone_detail·phone_steps 마지막 3줄 — 이미 가려진 값)를 슬랙 한 줄과 최종 JSON 에 남긴다.
- 한 장이 끝날 때마다 output/money_topup_fill_progress.jsonl 에 한 줄(시각·계정·주문번호·결과·잔액)을 덧붙인다.
- pay 의 '같은 날 성공 기록' 막힘은 이 드라이버가 직전 결제 장의 결제·등록을 확인했을 때만 --force 로 넘긴다
  (첫 장은 --force-first 를 사람이 준 경우만).
- 시작·장마다·끝에 #samba-wave 로 한 줄씩 알린다. 상품권 번호는 끝 4자리만, 링크는 호스트·경로 앞부분만.

--live-balance(선택, 기본 꺼짐): 시작 때 장수를 미리 나누지 않고, 매 결제 직전(등록 확인 뒤 포함)마다 두 계정 잔액을
다시 읽어 '7만원을 더해도 200만원 이하'인 계정을 계정 순서대로 고른다. 채우는 동안 다른 결제로 잔액이 줄면 그 계정을
다시 채운다. 이때 --max-count 는 반드시 양수로 직접 줘야 하고, '결제된 장수' 상한이다(= 카드 결제 총액 상한 ÷ 7만원).
  2026-12-01 사장님 "목표까지 채우도록": 헥토 창·폰 승인 실패처럼 결제 안 된 시도는 상한에 세지 않는다.
  대신 무한 반복을 막는 안전 상한으로 전체 시도는 max_count × LIVE_ATTEMPT_FACTOR 번까지만 한다(미결제 연속 3번 멈춤도 그대로).
- 끝: 어느 계정도 7만원이 안 들어가면 '완료'(goal_complete), 결제 장수 상한(또는 시도 안전 상한)에 먼저 닿으면
  '예산소진'(budget_exhausted, 종료코드 3).
- 막힘(fail closed): 잔액 못 읽음·이상값, 결제 여부 모름, 등록 실패·확인 불충분(전후 차이 ≠ 7만원), 같은 주문번호·
  같은 상품권 번호가 다시 옴, 카드 거절·한도 같은 끝난 거절 — 모두 그 자리에서 멈춘다(우회 없음).

하네스 주문처리를 멈추는 일은 하지 않는다(보고만): samba-agent/PAUSE 파일은 ensure-order-harness.ps1 의 재기동만 막고,
슬랙 '수집 중지'는 새 주문 수집만 멈춘다. 결제 승인은 폰 잠금(공용 → phone.lock)으로 하네스 폰 작업과 순서를 맞춘다.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import logging
import os
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from samba_agent.ops import money_voucher_buy as buy
from samba_agent.ops import money_voucher_redeem as redeem

log = logging.getLogger(__name__)

TARGET_KRW = 2_000_000
AMOUNT_KRW = buy.AMOUNT_KRW
DEFAULT_ACCOUNTS = ('edelvise06', 'cannonfort')
DEFAULT_MAX_COUNT = 30
DEFAULT_SEND_VIA = 'link'
CONTACT_WAIT_S = 900.0  # 연락처로 보내기 — 알림톡 번호를 기다릴 초(9분 늦게 온 적 있음)
PAID_RESULTS = (buy.R_SUCCESS, buy.R_PAID)
NOT_PAID_REST_S = 30.0  # 미결제 확인 뒤 다음 장까지 쉬는 초
UNKNOWN_RECHECK_S = 120.0  # 확인불가 뒤 주문내역을 다시 읽기까지 기다리는 초
MAX_FAIL_STREAK = 3  # 미결제가 연속 이만큼이면 멈춘다
# --live-balance: 결제 안 된 시도까지 포함한 전체 시도 안전 상한 = max_count(결제 장수 상한) × 이 값
LIVE_ATTEMPT_FACTOR = 3
PROGRESS_PATH = buy.ROOT / 'output' / 'money_topup_fill_progress.jsonl'

# pay 결과 분류
P_PAID = 'paid'  # 결제됨(주문번호 있음)
P_NOT_PAID = 'not_paid'  # 결제 안 됨이 확인됨 — 다음 장으로
P_UNKNOWN = 'unknown'  # 결제 여부 모름 — 주문내역 재판정
P_BLOCKED = 'blocked'  # 결제를 시작도 못 하게 막힘(같은 날 기록 등) — 다시 해도 같으니 멈춘다

# --live-balance 끝난 사유
LIVE_GOAL = 'goal_complete'  # 어느 계정도 7만원이 더 안 들어간다
LIVE_BUDGET = 'budget_exhausted'  # 결제 장수 상한(--max-count) 또는 시도 안전 상한에 닿았다 — 목표는 아직
LIVE_FAILED = 'failed'  # 안전장치로 멈춤
RESULT_BUDGET = '예산소진'
EXIT_BUDGET = 3

# 다시 해도 같은 '끝난 거절' — 미결제여도 다음 장으로 넘어가지 않고 멈춘다(--live-balance)
TERMINAL_DECLINE_WORDS = ('한도', '거절', '거부', '거래정지', '거래 정지', '정지된 카드', 'declin', 'limit')


# ───────────────────────── 순수 함수 ─────────────────────────


def count_for(balance: int | None, target: int = TARGET_KRW, amount: int = AMOUNT_KRW) -> int:
    """채울 장수 — 목표를 넘기지 않는다. 잔액을 못 읽으면 0."""
    if balance is None or balance < 0:
        return 0
    return max(0, (target - balance) // amount)


def plan_counts(
    balances: dict[str, int | None], accounts: list[str], max_count: int
) -> dict[str, int]:
    """계정 순서대로 장수를 나누되 합이 max_count 를 넘지 않게."""
    left = max(0, max_count)
    out: dict[str, int] = {}
    for acc in accounts:
        n = min(count_for(balances.get(acc)), left)
        out[acc] = n
        left -= n
    return out


def valid_balance(v: object) -> bool:
    """잔액으로 믿을 수 있는 값인가 — 0 이상의 정수만(bool·실수·문자열·None 은 아니다)."""
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def eligible_accounts(
    balances: dict[str, int | None],
    accounts: list[str],
    target: int = TARGET_KRW,
    amount: int = AMOUNT_KRW,
) -> list[str]:
    """7만원을 더해도 목표 이하인 계정(계정 순서대로). 잔액이 이상하면 넣지 않는다."""
    out: list[str] = []
    for acc in accounts:
        v = balances.get(acc)
        if valid_balance(v) and int(v) + amount <= target:  # type: ignore[arg-type]
            out.append(acc)
    return out


def is_terminal_decline(summary: dict[str, Any]) -> bool:
    """미결제 사유가 카드 거절·한도처럼 다시 해도 같은 것인가."""
    text = ' '.join(
        str(summary.get(k) or '') for k in ('reason', 'phone_detail')
    ).lower()
    return any(w.lower() in text for w in TERMINAL_DECLINE_WORDS)


def parse_pay_summary(stdout: str) -> dict[str, Any]:
    """money_voucher_buy.main 이 마지막 줄에 찍는 요약 JSON. 못 읽으면 빈 dict."""
    for line in reversed(stdout.strip().splitlines()):
        line = line.strip()
        if line.startswith('{'):
            try:
                v = json.loads(line)
                return v if isinstance(v, dict) else {}
            except ValueError:
                continue
    return {}


def pay_stop_reason(summary: dict[str, Any]) -> str | None:
    """pay 결과가 '결제됨'으로 확인되지 않았으면 그 사유(한 줄)."""
    res = summary.get('result')
    if res in PAID_RESULTS:
        if not summary.get('order_no'):
            return f'결제 {res} 인데 주문번호 없음'
        return None
    return f'결제 {res or "결과 없음"}' + (
        f' — {summary.get("reason")}' if summary.get('reason') else ''
    )


def classify_pay(summary: dict[str, Any]) -> str:
    """pay 요약 → P_PAID / P_NOT_PAID / P_UNKNOWN / P_BLOCKED.

    '중단'은 결제 승인 단계에 들어가기 전에 멈춘 것만 미결제로 본다(승인 단계에서 멈췄으면 모름).
    '헥토만 나옴'은 결제창을 닫고 끝난 것이라 미결제.
    """
    res = summary.get('result')
    if res in PAID_RESULTS:
        return P_PAID if summary.get('order_no') else P_UNKNOWN
    if res == buy.R_NOT_PAID or res == buy.R_HECTO_ONLY:
        return P_NOT_PAID
    if res == buy.R_ABORT:
        step = summary.get('last_step')
        if step == 'preflight':
            return P_BLOCKED
        if step in buy.APPROVAL_STEPS:
            return P_UNKNOWN
        return P_NOT_PAID
    return P_UNKNOWN  # 확인불가·결과 없음·모르는 값


def failure_detail(summary: dict[str, Any]) -> dict[str, Any]:
    """실패한 장의 사유 — pay 요약의 reason·phone_detail·phone_steps 마지막 3줄(이미 가려진 값, 한 번 더 가린다)."""
    steps = summary.get('phone_steps') or []
    last3: list[str] = []
    for s in steps[-3:]:
        if isinstance(s, (list, tuple)) and len(s) >= 2:
            last3.append(f'{redeem.scrub(str(s[0]))[:80]} {"✓" if s[1] else "✗"}')
        else:
            last3.append(redeem.scrub(str(s))[:80])
    return {
        'result': summary.get('result'),
        'reason': redeem.scrub(str(summary.get('reason') or ''))[:200],
        'phone_detail': redeem.scrub(str(summary.get('phone_detail') or ''))[:200],
        'phone_steps': last3,
        'last_step': summary.get('last_step'),
    }


def failure_line(d: dict[str, Any]) -> str:
    """failure_detail → 슬랙 한 줄."""
    parts = [f'결제 {d.get("result") or "결과 없음"}']
    if d.get('reason'):
        parts.append(str(d['reason'])[:120])
    if d.get('phone_detail'):
        parts.append('폰: ' + str(d['phone_detail'])[:80])
    if d.get('phone_steps'):
        parts.append('단계: ' + ' / '.join(d['phone_steps']))
    return ' · '.join(parts)


def rejudge_by_history(
    pay_summary: dict[str, Any],
    read_orders: Callable[[], list[str] | None],
    state_path: Path = buy.STATE_PATH,
) -> tuple[str, str | None]:
    """'확인불가' 장을 상품권 주문내역으로 다시 판정 → (결제됨|안됨|확인불가, 주문번호).

    pay 상태 파일의 그 실행(run_id)에서 결제 전 기준 목록(baseline)·결제하기 시각을 읽어 buy.judge_paid 로 본다.
    판정이 나면(결제됨·안됨) 그 실행 기록의 결과를 고쳐 다음 pay 의 '직전 실행 확인불가' 막힘을 푼다.
    """
    run_id = pay_summary.get('run_id')
    runs = [r for r in buy.load_state(state_path).get('runs', []) if r.get('run_id') == run_id]
    if not run_id or not runs:
        return buy.R_UNKNOWN, None
    run = runs[-1]
    since_raw = run.get('pay_click_kst') or run.get('started_kst')
    try:
        since = datetime.fromisoformat(str(since_raw))
    except ValueError:
        return buy.R_UNKNOWN, None
    baseline = run.get('baseline')
    verdict, no = buy.judge_paid(
        read_orders(), baseline if isinstance(baseline, list) else None, since
    )
    if verdict in (buy.R_PAID, buy.R_NOT_PAID):
        fixed = dict(run)
        fixed.update(
            result=verdict,
            order_no=no,
            reason=f'{run.get("reason") or "확인불가"} → 채우기 재판정(주문내역): {verdict}',
            step='done',
        )
        buy.save_run(state_path, fixed)
    return verdict, no


def append_progress(path: Path | None, entry: dict[str, Any]) -> None:
    """진행 한 줄(JSON)을 덧붙인다. 실패해도 채우기는 멈추지 않는다."""
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open('a', encoding='utf-8') as fp:
            fp.write(json.dumps(entry, ensure_ascii=False) + '\n')
    except OSError as e:
        log.warning('진행 기록 실패: %s', e)


# ───────────────────────── 실행 ─────────────────────────


def run_pay(force: bool, send_via: str, slack: bool | None = None) -> dict[str, Any]:
    """money_voucher_buy pay 1장(같은 프로세스). 요약 JSON 을 돌려준다.

    slack=False 면 안쪽 buy.main 에도 --no-slack 을 넘긴다(채우기가 슬랙을 끄면 장별 결제 알림도 끈다).
    None·True 는 예전처럼 플래그 없이(buy 의 pay 기본=켜짐) 돈다.
    """
    argv = ['--stage', 'pay', '--send-via', send_via]
    if force:
        argv.append('--force')
    if slack is False:
        argv.append('--no-slack')
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = buy.main(argv)
    out = parse_pay_summary(buf.getvalue())
    out.setdefault('result', None)
    out['exit_code'] = rc
    return out


@dataclass
class Filler:
    """장수 계산 → (결제 → 등록 → 잔액 확인) 반복. 미결제로 확인된 장은 건너뛰고, 결제된 장이 어긋나면 그 자리에서 멈춘다."""

    reg: Any  # redeem.Registrar 같은 것: balance(account) / voucher_link / submit_link / close_all …
    phone: Any  # contact 일 때만: redeem.PhoneSide 같은 것(read_all / wait_new). link 면 None
    notify: Any  # buy.Notifier 같은 것: post(text)
    accounts: list[str]
    max_count: int
    pay: Callable[[bool], dict[str, Any]]
    send_via: str = DEFAULT_SEND_VIA
    redeem_fn: Callable[..., redeem.RedeemResult] = redeem.redeem_once
    redeem_link_fn: Callable[..., redeem.RedeemResult] = redeem.redeem_link_once
    # 확인불가 재판정: pay 요약 → (판정, 주문번호). None 이면 재판정 없이 멈춘다
    rejudge: Callable[[dict[str, Any]], tuple[str, str | None]] | None = None
    force_first: bool = False
    wait_s: float = CONTACT_WAIT_S
    state_path: Path = redeem.STATE_PATH
    progress_path: Path | None = PROGRESS_PATH
    sleep: Callable[[float], None] = time.sleep
    not_paid_rest_s: float = NOT_PAID_REST_S
    unknown_recheck_s: float = UNKNOWN_RECHECK_S
    max_fail_streak: int = MAX_FAIL_STREAK
    used: set[str] = field(default_factory=set)
    start_bal: dict[str, int | None] = field(default_factory=dict)
    end_bal: dict[str, int | None] = field(default_factory=dict)
    orders: list[str] = field(default_factory=list)
    failures: list[dict[str, Any]] = field(default_factory=list)
    paid: int = 0
    stopped: str | None = None
    # --live-balance: 매 결제 직전 잔액을 다시 읽어 계정을 고른다. max_count = 결제된 장수 상한(결제 안 된 시도는 안 셈)
    live_balance: bool = False
    attempts: int = 0
    outcome: str | None = None
    budget_reason: str = ''

    def stop(self, why: str) -> None:
        self.stopped = why
        self.notify.post(f'⛔ 채우기 중단 — {why}')

    def progress(
        self, account: str, order_no: str | None, result: str, balance: int | None, **kw: Any
    ) -> None:
        append_progress(
            self.progress_path,
            {
                'at': buy.now_kst().isoformat(timespec='seconds'),
                'account': account,
                'order_no': order_no,
                'result': result,
                'balance': balance,
                **kw,
            },
        )

    def _redeem(self, acc: str, order_no: str) -> redeem.RedeemResult:
        if self.send_via == 'link':
            return self.redeem_link_fn(
                self.reg, acc, order_no, state_path=self.state_path, notify=None
            )
        return self.redeem_fn(
            self.reg,
            self.phone,
            acc,
            set(self.used),
            state_path=self.state_path,
            wait_s=self.wait_s,
            notify=None,
        )

    def _settle_unknown(self, ps: dict[str, Any], n: int, acc: str) -> tuple[str, str | None]:
        """확인불가 장 — 2분 뒤 주문내역으로 다시 판정 → (P_PAID|P_NOT_PAID|P_UNKNOWN, 주문번호)."""
        if self.rejudge is None:
            return P_UNKNOWN, None
        self.notify.post(
            f'{n}장째({acc}) 결제 확인불가 — {int(self.unknown_recheck_s)}초 뒤 상품권 주문내역으로 다시 판정'
        )
        self.sleep(self.unknown_recheck_s)
        try:
            verdict, no = self.rejudge(ps)
        except Exception as e:  # noqa: BLE001 — 재판정 오류는 '모름'으로(멈춘다)
            log.warning('재판정 오류: %s', type(e).__name__)
            return P_UNKNOWN, None
        if verdict == buy.R_PAID and no:
            return P_PAID, str(no)
        if verdict == buy.R_NOT_PAID:
            return P_NOT_PAID, None
        return P_UNKNOWN, None

    def _fail(self, ps: dict[str, Any], acc: str, n: int, kind: str) -> dict[str, Any]:
        d = failure_detail(ps)
        d.update(card=n, account=acc, kind=kind, run_id=ps.get('run_id'))
        self.failures.append(d)
        self.progress(
            acc, ps.get('order_no'), kind, self.end_bal.get(acc), reason=failure_line(d)[:300]
        )
        return d

    def run(self) -> dict[str, Any]:
        if self.live_balance:
            return self._run_live()
        for acc in self.accounts:
            self.start_bal[acc] = self.reg.balance(acc)
        missing = [a for a in self.accounts if self.start_bal[a] is None]
        counts = plan_counts(self.start_bal, self.accounts, self.max_count)
        self.end_bal = dict(self.start_bal)
        self.notify.post(
            '채우기 시작 — '
            + ', '.join(
                f'{a} {self._won(self.start_bal[a])} → {counts[a]}장' for a in self.accounts
            )
            + f' (최대 {self.max_count}장, {buy.SEND_VIA.get(self.send_via, self.send_via)})'
        )
        if missing:
            self.stop(f'잔액을 못 읽음: {", ".join(missing)}')
            return self.summary(counts)
        if sum(counts.values()) == 0:
            return self.summary(counts)
        if self.send_via != 'link':
            # 방에 이미 있는 번호는 이번 결제 것이 아니다 — 기준으로 빼 둔다(끝 4자리만)
            try:
                self.used |= {v.last4 for v in self.phone.read_all()}
            except redeem.RedeemError as e:
                self.stop(f'시작 전 알림톡 번호 기준 읽기 실패: {e}')
                return self.summary(counts)
        total = sum(counts.values())
        confirmed_prev = False  # 직전 결제 장의 결제·등록·잔액을 확인했는가(→ 다음 pay --force)
        streak = 0  # 연속 미결제 수
        for acc in self.accounts:
            bal = self.start_bal[acc]
            assert bal is not None
            done = 0
            while done < counts[acc]:
                if count_for(bal) < 1:
                    break
                n = self.paid + 1
                self.notify.post(f'{n}/{total}장 결제 시작 → {acc} (잔액 {bal:,}원)')
                ps = self.pay(confirmed_prev or self.force_first)
                kind = classify_pay(ps)
                order_no = str(ps['order_no']) if kind == P_PAID else None
                if kind == P_UNKNOWN:
                    kind, order_no = self._settle_unknown(ps, n, acc)
                    if kind == P_UNKNOWN:
                        d = self._fail(ps, acc, n, '확인불가')
                        self.stop(
                            f'{n}장째({acc}) 결제 여부 모름(재판정도 확인불가) — {failure_line(d)}'
                        )
                        return self.summary(counts)
                if kind == P_BLOCKED:
                    d = self._fail(ps, acc, n, '막힘')
                    self.stop(f'{n}장째({acc}) 결제 시작 전 막힘 — {failure_line(d)}')
                    return self.summary(counts)
                if kind == P_NOT_PAID:
                    streak += 1
                    d = self._fail(ps, acc, n, '미결제')
                    if streak >= self.max_fail_streak:
                        self.stop(f'미결제 연속 {streak}번 — 마지막: {failure_line(d)}')
                        return self.summary(counts)
                    self.notify.post(
                        f'{n}장째({acc}) 미결제 확인 — {failure_line(d)} · '
                        f'{int(self.not_paid_rest_s)}초 뒤 다음 장(연속 {streak}/{self.max_fail_streak})'
                    )
                    self.sleep(self.not_paid_rest_s)
                    continue
                # 결제됨
                assert order_no is not None
                streak = 0
                self.orders.append(order_no)
                self.paid += 1
                done += 1
                confirmed_prev = False  # 이 장 등록·잔액까지 확인돼야 다음 장 --force
                res = self._redeem(acc, order_no)
                if res.last4:
                    self.used.add(res.last4)
                if res.after is not None:
                    self.end_bal[acc] = res.after
                if not res.ok:
                    self.progress(
                        acc, order_no, f'등록 {res.result}', res.after, reason=res.reason[:200]
                    )
                    self.stop(
                        f'{n}장째 주문 {order_no} 결제됨, {acc} 등록 {res.result}: {res.reason}'
                    )
                    return self.summary(counts)
                if res.before is not None and res.before != bal:
                    # 등록 직전 잔액이 바뀌어 있었다(다른 결제·등록) — 판정은 등록 전·후 차이로 했으니 진행, 알림만
                    self.notify.post(f'참고: {acc} 등록 직전 잔액 {res.before:,} ≠ 예상 {bal:,}')
                bal = int(res.after)  # type: ignore[arg-type]
                self.end_bal[acc] = bal
                confirmed_prev = True
                self.progress(acc, order_no, '완료', bal)
                tail = f'상품권 ****-{res.last4}' if res.last4 else '링크 상품권'
                self.notify.post(
                    f'{n}/{total}장 완료 ✅ 주문 {order_no} · {tail} → {acc} · 잔액 {bal:,}원'
                )
        return self.summary(counts)

    # ───────── --live-balance ─────────

    def _read_balances(self) -> tuple[dict[str, int | None], list[str]]:
        """두 계정 잔액을 새로 읽는다 → (잔액, 못 읽었거나 이상한 계정). 읽기 오류도 '못 읽음'으로."""
        bals: dict[str, int | None] = {}
        bad: list[str] = []
        for acc in self.accounts:
            try:
                v = self.reg.balance(acc)
            except Exception as e:  # noqa: BLE001 — 잔액을 모르면 멈춘다(fail closed)
                log.warning('잔액 읽기 오류(%s): %s', acc, type(e).__name__)
                v = None
            if valid_balance(v):
                bals[acc] = int(v)  # type: ignore[arg-type]
            else:
                bals[acc] = None
                bad.append(acc)
        return bals, bad

    def _run_live(self) -> dict[str, Any]:
        """매 결제 직전(등록 확인 뒤 포함) 잔액을 다시 읽어 채울 계정을 고른다. 상한은 결제된 장수 max_count(시도 안전 상한 × LIVE_ATTEMPT_FACTOR)."""
        if self.max_count < 1:
            self.stop('--live-balance 는 --max-count 양수(결제 장수 상한)가 필요')
            return self._live_summary()
        baseline_done = self.send_via == 'link'
        confirmed_prev = False  # 직전 결제 장의 결제·등록·잔액을 확인했는가(→ 다음 pay --force)
        streak = 0  # 연속 미결제 수
        first = True
        while True:
            bals, bad = self._read_balances()
            self.end_bal = dict(bals)
            if first:
                first = False
                self.start_bal = dict(bals)
                self.notify.post(
                    '채우기 시작(잔액 실시간) — '
                    + ', '.join(f'{a} {self._won(bals[a])}' for a in self.accounts)
                    + f' (결제 최대 {self.max_count}장, '
                    f'{buy.SEND_VIA.get(self.send_via, self.send_via)})'
                )
            if bad:
                self.stop(f'잔액을 못 읽음·이상값: {", ".join(bad)}')
                break
            eligible = eligible_accounts(bals, self.accounts)
            if not eligible:
                self.outcome = LIVE_GOAL
                break
            # 상한은 '결제된 장수'(카드 총액 = 장수 × 7만원). 결제 안 된 시도는 세지 않는다(2026-12-01 사장님)
            if self.paid >= self.max_count:
                self.outcome = LIVE_BUDGET
                self.budget_reason = (
                    f'결제 장수 상한 {self.max_count}장({self.max_count * AMOUNT_KRW:,}원) 소진(목표 미달)'
                )
                self.notify.post(f'{self.budget_reason} — 목표 미달 계정: {", ".join(eligible)}')
                break
            if self.attempts >= self.max_count * LIVE_ATTEMPT_FACTOR:
                self.outcome = LIVE_BUDGET
                self.budget_reason = (
                    f'결제 시도 안전 상한 {self.max_count * LIVE_ATTEMPT_FACTOR}번 소진(미결제 포함, 목표 미달)'
                )
                self.notify.post(f'{self.budget_reason} — 목표 미달 계정: {", ".join(eligible)}')
                break
            if not baseline_done:
                # 방에 이미 있는 번호는 이번 결제 것이 아니다 — 기준으로 빼 둔다(끝 4자리만)
                try:
                    self.used |= {v.last4 for v in self.phone.read_all()}
                except redeem.RedeemError as e:
                    self.stop(f'시작 전 알림톡 번호 기준 읽기 실패: {e}')
                    break
                baseline_done = True
            acc = eligible[0]
            bal = int(bals[acc])  # type: ignore[arg-type]
            self.attempts += 1
            n = self.attempts
            self.notify.post(f'{n}번째 결제 시작 → {acc} (잔액 {bal:,}원, 결제 {self.paid}/{self.max_count}장)')
            ps = self.pay(confirmed_prev or self.force_first)
            kind = classify_pay(ps)
            order_no = str(ps['order_no']) if kind == P_PAID else None
            if kind == P_UNKNOWN:
                kind, order_no = self._settle_unknown(ps, n, acc)
                if kind == P_UNKNOWN:
                    d = self._fail(ps, acc, n, '확인불가')
                    self.stop(f'{n}번째({acc}) 결제 여부 모름(재판정도 확인불가) — {failure_line(d)}')
                    break
            if kind == P_BLOCKED:
                d = self._fail(ps, acc, n, '막힘')
                self.stop(f'{n}번째({acc}) 결제 시작 전 막힘 — {failure_line(d)}')
                break
            if kind == P_NOT_PAID:
                if is_terminal_decline(ps):
                    d = self._fail(ps, acc, n, '거절·한도')
                    self.stop(f'{n}번째({acc}) 카드 거절·한도 — {failure_line(d)}')
                    break
                streak += 1
                d = self._fail(ps, acc, n, '미결제')
                if streak >= self.max_fail_streak:
                    self.stop(f'미결제 연속 {streak}번 — 마지막: {failure_line(d)}')
                    break
                self.notify.post(
                    f'{n}번째({acc}) 미결제 확인 — {failure_line(d)} · '
                    f'{int(self.not_paid_rest_s)}초 뒤 다음 시도(연속 {streak}/{self.max_fail_streak})'
                )
                self.sleep(self.not_paid_rest_s)
                continue
            # 결제됨
            assert order_no is not None
            if order_no in self.orders:
                # 같은 주문번호가 또 왔다 — 이미 등록한 영수증일 수 있으니 등록하지 않고 멈춘다
                self.progress(acc, order_no, '중복 주문번호', bal)
                self.stop(f'{n}번째({acc}) 주문 {order_no} 이 이미 처리한 주문번호와 같음 — 중복 영수증')
                break
            streak = 0
            self.orders.append(order_no)
            self.paid += 1
            confirmed_prev = False  # 이 장 등록·잔액까지 확인돼야 다음 장 --force
            res = self._redeem(acc, order_no)
            if self.send_via != 'link' and res.last4 and res.last4 in self.used:
                self.progress(acc, order_no, '중복 상품권', res.after, reason=f'****-{res.last4}')
                self.stop(f'{n}번째 주문 {order_no} — 상품권 ****-{res.last4} 이 이미 본 번호와 같음')
                break
            if res.last4:
                self.used.add(res.last4)
            if not res.ok:
                self.progress(acc, order_no, f'등록 {res.result}', res.after, reason=res.reason[:200])
                self.stop(f'{n}번째 주문 {order_no} 결제됨, {acc} 등록 {res.result}: {res.reason}')
                break
            if not (
                valid_balance(res.before)
                and valid_balance(res.after)
                and int(res.after) - int(res.before) == AMOUNT_KRW  # type: ignore[arg-type]
            ):
                self.progress(acc, order_no, '등록 확인 불충분', res.after)
                self.stop(
                    f'{n}번째 주문 {order_no} — {acc} 등록 전후 잔액 '
                    f'{self._won(res.before)} → {self._won(res.after)} 로 7만원 증가 확인 안 됨'
                )
                break
            self.end_bal[acc] = int(res.after)  # type: ignore[arg-type]
            confirmed_prev = True
            self.progress(acc, order_no, '완료', res.after)
            tail = f'상품권 ****-{res.last4}' if res.last4 else '링크 상품권'
            self.notify.post(
                f'{n}번째 완료(결제 {self.paid}/{self.max_count}장) ✅ 주문 {order_no} · {tail} → {acc} · '
                f'잔액 {int(res.after):,}원'  # type: ignore[arg-type]
            )
            # 다음 바퀴 첫머리에서 두 계정 잔액을 다시 읽는다
        return self._live_summary()

    def _live_summary(self) -> dict[str, Any]:
        if self.stopped:
            result, kind = '중단', LIVE_FAILED
        elif self.outcome == LIVE_BUDGET:
            result, kind = RESULT_BUDGET, LIVE_BUDGET
        else:
            result, kind = '완료', LIVE_GOAL
        reason = self.stopped or (
            (self.budget_reason or f'결제 장수 상한 {self.max_count}장 소진(목표 미달)')
            if kind == LIVE_BUDGET
            else ''
        )
        head = {'중단': '중단', RESULT_BUDGET: '상한 소진', '완료': '끝(목표 도달)'}[result]
        self.notify.post(
            head
            + ' — '
            + ', '.join(
                f'{a} {self._won(self.start_bal.get(a))} → {self._won(self.end_bal.get(a))}'
                for a in self.accounts
            )
            + f' · 시도 {self.attempts}번 · 결제 {self.paid}/{self.max_count}장'
            + (f' · 주문 {", ".join(self.orders)}' if self.orders else '')
            + (f' · 실패 {len(self.failures)}장' if self.failures else '')
        )
        return {
            'result': result,
            'stop_kind': kind,
            'reason': reason,
            'send_via': self.send_via,
            'live_balance': True,
            'max_count': self.max_count,
            'attempts': self.attempts,
            'start_balance': self.start_bal,
            'end_balance': self.end_bal,
            'paid': self.paid,
            'orders': self.orders,
            'failures': self.failures,
        }

    @staticmethod
    def _won(v: int | None) -> str:
        return f'{v:,}원' if valid_balance(v) else '?'

    def summary(self, counts: dict[str, int]) -> dict[str, Any]:
        line = (
            ('중단' if self.stopped else '끝')
            + ' — '
            + ', '.join(
                f'{a} {self._won(self.start_bal.get(a))} → {self._won(self.end_bal.get(a))}'
                for a in self.accounts
            )
            + f' · 결제 {self.paid}장'
            + (f' · 주문 {", ".join(self.orders)}' if self.orders else '')
            + (f' · 실패 {len(self.failures)}장' if self.failures else '')
        )
        self.notify.post(line)
        return {
            'result': '중단' if self.stopped else '완료',
            'reason': self.stopped or '',
            'send_via': self.send_via,
            'planned': counts,
            'start_balance': self.start_bal,
            'end_balance': self.end_bal,
            'paid': self.paid,
            'orders': self.orders,
            'failures': self.failures,
        }


CAMPAIGN_WAIT_S = 600
CAMPAIGN_MINUTES = 30
CAMPAIGN_HEARTBEAT_S = 60


@contextlib.contextmanager
def phone_campaign(
    notify: Any, *, lock_mod: Any = None, wake: Any = None, wake_kakao: bool = True
):
    """채우기 전체 동안 폰 관제탑 열쇠(결제 급)를 쥐고 1분마다 연장한다. 연락처 방식이면 시작할 때 카톡을 깨운다.

    같은 프로세스의 결제·번호 읽기 잠금(money-voucher:pid, money-voucher-redeem:pid, harness-phone:pid)은
    관제탑이 같은 주인으로 보아 그대로 지나간다. 열쇠를 10분 안에 못 받으면 시작하지 않는다.
    """
    import threading

    from samba_agent.ops.ssg_gift_accept import pay_phone

    # 폰은 --phone(환경변수 SAMBA_PAY_PHONE)으로 고른 폰 — 관제탑 열쇠도 그 폰 것만 쥔다(다른 폰 작업은 안 멈춘다)
    serial = pay_phone()
    mod = lock_mod if lock_mod is not None else buy._load_shared_lock()
    owner = f'money-topup-fill:{os.getpid()}:0'
    if not mod.acquire(serial, owner, minutes=CAMPAIGN_MINUTES, wait=CAMPAIGN_WAIT_S,
                       note='무신사머니 상품권 채우기(전체)', priority='pay'):
        raise RuntimeError(f'폰 {serial} 관제탑 열쇠를 10분 안에 못 받아 채우기를 시작하지 않음')
    stop = threading.Event()

    def beat() -> None:
        while not stop.wait(CAMPAIGN_HEARTBEAT_S):
            try:
                mod.heartbeat(serial, owner, CAMPAIGN_MINUTES)
            except Exception:  # 연장 실패는 다음 회차에 다시
                log.warning('채우기 폰 열쇠 연장 실패(다음 회차에 다시)', exc_info=True)

    t = threading.Thread(target=beat, name='topup-phone-heartbeat', daemon=True)
    t.start()
    try:
        # 송장 읽기 등이 카톡을 강제 종료해 두면 상품권 번호 알림톡이 안 온다(09:10 멈춤) — 시작할 때 깨운다.
        # 링크 방식은 카톡을 쓰지 않으니 깨우지 않는다
        if wake_kakao:
            try:
                if wake is None:
                    from samba_agent.ops import kakao_wake

                    wake = kakao_wake.make_kakao_wake()
                line = wake()
                if line:
                    notify.post(f'카톡 깨우기: {line}')
            except Exception as e:  # noqa: BLE001 — 깨우기 실패는 채우기를 막지 않는다(번호 읽기가 카톡을 다시 연다)
                notify.post(f'참고: 카톡 깨우기 실패 {type(e).__name__}')
        yield
    finally:
        stop.set()
        try:
            mod.release(serial, owner)
        except Exception:  # 놓기 실패는 관제탑이 시간 만료로 정리한다
            log.warning('채우기 폰 열쇠 놓기 실패', exc_info=True)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description='무신사머니 두 계정을 200만원까지 7만원권으로 채운다')
    ap.add_argument(
        '--max-count',
        type=int,
        default=None,
        help=f'이번 실행 최대 장수(기본 {DEFAULT_MAX_COUNT}). --live-balance 면 필수·양수, 결제된 장수 상한(결제 안 된 시도는 안 셈)',
    )
    ap.add_argument(
        '--live-balance',
        action='store_true',
        help='매 결제 직전(등록 확인 뒤 포함) 두 계정 잔액을 다시 읽어 7만원이 들어가는 계정을 고른다',
    )
    ap.add_argument('--accounts', default=','.join(DEFAULT_ACCOUNTS), help='쉼표로(순서대로)')
    ap.add_argument('--plan', action='store_true', help='잔액만 읽어 계획 출력(결제 안 함)')
    ap.add_argument(
        '--send-via',
        choices=('link', 'contact'),
        default=DEFAULT_SEND_VIA,
        help='link(기본): 주문 상세 선물 링크로 등록 / contact: 알림톡 번호를 폰에서 읽어 등록',
    )
    ap.add_argument(
        '--force-first',
        action='store_true',
        help='첫 장도 pay --force (오늘 결제 기록을 사람이 확인했을 때만)',
    )
    ap.add_argument(
        '--wait-s',
        type=float,
        default=CONTACT_WAIT_S,
        help='contact: 결제 뒤 알림톡 번호를 기다릴 초(기본 900)',
    )
    ap.add_argument(
        '--no-phone-lock', action='store_true', help='번호 읽기 때 폰 잠금을 잡지 않는다(테스트용)'
    )
    ap.add_argument(
        '--phone',
        default=None,
        help='결제 승인·번호 읽기에 쓸 폰 시리얼(없으면 환경변수 SAMBA_PAY_PHONE, 그것도 없으면 임성희폰). '
        '다른 폰이면 그 폰만 잠그고 임성희폰 하네스 작업은 계속 돈다',
    )
    ap.add_argument(
        '--slack',
        action=argparse.BooleanOptionalAction,
        default=None,
        help='기본: --plan 아니면 켜짐',
    )
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    if a.live_balance:
        # 결제 장수 상한(카드 총액 상한)이 반드시 사람이 준 값이어야 한다(기본값으로 돌지 않는다)
        if a.max_count is None or a.max_count < 1:
            print(
                json.dumps(
                    {
                        'result': '중단',
                        'reason': '--live-balance 는 --max-count 양수(결제 장수 상한)를 직접 줘야 함',
                    },
                    ensure_ascii=False,
                )
            )
            return 2
        max_count = a.max_count
    else:
        max_count = DEFAULT_MAX_COUNT if a.max_count is None else max(0, a.max_count)
    if a.phone and a.phone.strip():
        # 이 프로세스의 모든 폰 작업(결제 승인·번호 읽기·카톡 깨우기·폰 잠금)이 이 값을 본다 — ssg_gift_accept.pay_phone
        os.environ['SAMBA_PAY_PHONE'] = a.phone.strip()
    accounts = [x.strip() for x in a.accounts.split(',') if x.strip()]
    bad = [x for x in accounts if x not in redeem.ACCOUNTS]
    if bad or not accounts:
        print(json.dumps({'result': '중단', 'reason': f'모르는 계정 {bad}'}, ensure_ascii=False))
        return 2
    slack = a.slack if a.slack is not None else not a.plan
    if not a.plan:
        need = [buy.ENV_RECIPIENT_NAME] + (
            [buy.ENV_RECIPIENT_PHONE] if a.send_via == 'contact' else []
        )
        miss = [k for k in need if not os.environ.get(k, '').strip()]
        if miss:
            print(
                json.dumps(
                    {'result': '중단', 'reason': f'환경변수 없음: {", ".join(miss)}'},
                    ensure_ascii=False,
                )
            )
            return 2
    try:
        with redeem.window_session(slack) as (reg, notify):
            if a.plan:
                bals = {acc: reg.balance(acc) for acc in accounts}
                counts = plan_counts(bals, accounts, max_count)
                block = buy.preflight(
                    buy.load_state(buy.STATE_PATH), buy.now_kst().date().isoformat(), force=False
                )
                out: dict[str, Any] = {
                    'result': '계획',
                    'send_via': a.send_via,
                    'balance': bals,
                    'counts': counts,
                    'total': sum(counts.values()),
                    'after': {
                        acc: (
                            bals[acc] + counts[acc] * AMOUNT_KRW if bals[acc] is not None else None
                        )
                        for acc in accounts
                    },
                    'first_pay_block': block,
                }
                print(json.dumps(out, ensure_ascii=False))
                return 0
            phone = None
            if a.send_via == 'contact':
                locks = (
                    None
                    if a.no_phone_lock
                    else redeem.make_phone_locks('무신사머니 상품권 번호 읽기')
                )
                phone = redeem.PhoneSide(locks=locks)
            filler = Filler(
                reg=reg,
                phone=phone,
                notify=notify,
                accounts=accounts,
                max_count=max_count,
                live_balance=a.live_balance,
                pay=lambda force: run_pay(force, a.send_via, slack=slack),
                send_via=a.send_via,
                rejudge=lambda ps: rejudge_by_history(ps, reg.voucher_orders),
                force_first=a.force_first,
                wait_s=a.wait_s,
            )
            try:
                # 채우기 동안 하네스의 무신사·29CM 주문을 보류한다(사장님 2026-12-01). 이미 사는 중인 주문은 끝날 때까지 기다린다
                from samba_agent.ops import musinsa_hold
                from samba_agent.ops.ssg_gift_accept import pay_phone

                with musinsa_hold.hold('무신사머니 상품권 채우기', phone=pay_phone()):
                    busy = musinsa_hold.wait_harness_idle()
                    if busy:
                        notify.post(f'참고: 하네스가 {busy} 를 사는 중이라 끝나기를 기다리지 못하고 시작합니다')
                    # 채우기가 끝날 때까지 고른 폰의 열쇠를 통째로 쥔다(결제 급) — 장 사이에 송장 읽기·선물 수락이
                    # 끼어들어 카톡을 끄거나 화면을 바꾸지 못하게(사장님 2026-12-01 "2시간짜리 일인데 왜 끼어들어")
                    with phone_campaign(notify, wake_kakao=a.send_via == 'contact'):
                        out = filler.run()
            except Exception as e:  # 예상 못 한 오류도 슬랙에 남기고 멈춘다
                notify.post(
                    f'⛔ 채우기 중단 — 오류 {type(e).__name__} · 결제 {filler.paid}장 · 주문 {filler.orders}'
                )
                raise
    except Exception as e:  # noqa: BLE001 — 마지막 JSON 은 반드시 찍는다
        print(
            json.dumps(
                {'result': '중단', 'reason': f'{type(e).__name__}: {redeem.scrub(str(e))[:160]}'},
                ensure_ascii=False,
            )
        )
        return 5
    print(json.dumps(out, ensure_ascii=False))
    if out['result'] == '완료':
        return 0
    return EXIT_BUDGET if out['result'] == RESULT_BUDGET else 4


if __name__ == '__main__':
    raise SystemExit(main())
