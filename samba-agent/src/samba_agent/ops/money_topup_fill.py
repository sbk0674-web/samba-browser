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
  (첫 장은 --force-first 를 사람이 준 경우, 또는 예약 전용 --slot-first-verify 로 오늘 마지막 결제의 주문번호와
  링크 등록 성공 기록(+7만원)이 맞고 그 뒤 미확인 실행이 없음이 확인된 경우만. 링크 방식 전용).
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
import sqlite3
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from samba_agent.ops import money_pay_phone as pay_phone_mod
from samba_agent.ops import money_voucher_buy as buy
from samba_agent.ops import money_voucher_recovery as rec
from samba_agent.ops import money_voucher_redeem as redeem
from samba_agent.ops.ssg_gift_accept import DEFAULT_PHONE as DEFAULT_PAY_PHONE

log = logging.getLogger(__name__)

TARGET_KRW = redeem.TARGET_KRW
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
LIVE_SWITCH = 'phone_switch'  # 서병기 카드 승인한도 초과가 확정돼 임성희폰으로 한 번 옮기려고 잠깐 멈춤(바깥이 이어서 돈다)
CARD_LIMIT_KEYWORD = 'skypass'  # --slack-card-limit 이 지켜보는 카드(이름에 공백 빼고 부분 일치)
CARD_LIMIT_USER_SETTING = '5천만원'  # 사용자 설정 월 한도(카드사 확인값 아님)
RESULT_BUDGET = '예산소진'
EXIT_BUDGET = 3

# 다시 해도 같은 '끝난 거절' — 미결제여도 다음 장으로 넘어가지 않고 멈춘다(--live-balance)
TERMINAL_DECLINE_WORDS = ('한도', '거절', '거부', '거래정지', '거래 정지', '정지된 카드', 'declin', 'limit')


# ───────────────────────── 순수 함수 ─────────────────────────


def registered_musinsa_buyers(path: Path) -> list[str]:
    """삼바브라우저에 저장된 무신사 계정의 이름만 읽는다."""
    with sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True) as conn:
        rows = conn.execute(
            'SELECT a.label FROM accounts a JOIN sites s ON s.id=a.site_id '
            'WHERE s.host = ? AND a.deleted_at IS NULL ORDER BY a.id',
            ('musinsa.com',),
        ).fetchall()
    labels = [row[0] for row in rows if isinstance(row[0], str) and row[0].strip()]
    if len(labels) != len(set(labels)):
        raise ValueError('무신사 계정 이름이 중복됨')
    if redeem.BUYER in labels:
        labels.remove(redeem.BUYER)
        labels.insert(0, redeem.BUYER)
    return labels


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
    # 전환 근거가 못 되는 글(불특정 화면·진행 로그)에 한도·거절이 보여도 '모르는 채로 다시 시도'하지 않고 멈춘다(fail closed)
    text = ' '.join(pay_phone_mod.pay_texts(summary)).lower()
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


def product_limit_before_payment(summary: dict[str, Any]) -> bool:
    """상품 화면에서 구매 제한이 확인되고 결제를 시작하지 않은 경우만 전환한다."""
    return (
        summary.get('result') == buy.R_ABORT
        and summary.get('product_purchase_limit') is True
        and summary.get('last_step') == 'checkout'
        and not summary.get('order_no')
    )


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


def verify_slot_first_force(
    pay_state: dict[str, Any], redeem_state: dict[str, Any], today: str, *, attempts: tuple | list = ()
) -> tuple[bool, str]:
    """예약 회차 전용 — 오늘 결제 이력의 마지막 결제가 '주문번호 + 실제 등록 성공'으로 대조될 때만 첫 장 --force 허용.

    → (허용, 사유). 허용이 아니면 호출자는 --force 없이 pay 를 부르고, buy.preflight 가 예전처럼 막는다(fail closed).
    허용 조건(모두):
      1) 오늘(KST) 결제됨(성공·결제됨) 실행이 있고 주문번호가 있다 — 그중 가장 최근(시작 시각) 것을 본다.
      2) 그 뒤에 시작한 pay 실행은 모두 '미결제로 확인'(classify_pay == P_NOT_PAID)이다 — 확인불가·승인 미종료·막힘은 불허.
      3) 그 주문번호와 등록 계정의 상품권 충전내역이 확인됐다. 예전 기록은 당시의 잔액 검증을 적용한다.
    """
    pays = [r for r in pay_state.get('runs', []) if r.get('stage') == 'pay']
    pays.sort(key=lambda r: str(r.get('started_kst', '')))
    todays_paid = [
        r
        for r in pays
        if r.get('result') in PAID_RESULTS and str(r.get('started_kst', '')).startswith(today)
    ]
    if not todays_paid:
        return False, '오늘 결제된 이력 없음 — 일반 점검만 적용'
    last = todays_paid[-1]
    order_no = str(last.get('order_no') or '').strip()
    if not order_no:
        return False, '오늘 마지막 결제에 주문번호가 없음'
    after = pays[pays.index(last) + 1 :]
    for r in after:
        if classify_pay(r) != P_NOT_PAID:
            return False, f'마지막 결제 뒤 실행({r.get("started_kst")})이 미결제로 확인되지 않음({r.get("result")})'
    hits = [
        e
        for e in redeem_state.get('redeemed', [])
        if str(e.get('order_no') or '') == order_no and e.get('submitted')
    ]
    if not hits:
        return False, f'주문 {order_no} 의 상품권 등록 기록 없음'
    e = hits[-1]
    if e.get('amount', AMOUNT_KRW) != last.get('amount', AMOUNT_KRW) or e.get('buyer', redeem.BUYER) != last.get('buyer', redeem.BUYER):
        return False, f'주문 {order_no} 구매 금액 또는 구매 계정이 등록 기록과 다름'
    if e.get('result') == redeem.R_MISMATCH and e.get('account') == last.get('target_account') and any(
        rec.reviewed_payment(att, last) for att in attempts
    ):
        return True, f'주문 {order_no} 등록 대조는 운영자가 보류함'
    if e.get('result') != redeem.R_REDEEMED:
        return False, f'주문 {order_no} 등록 결과가 등록됨이 아님({e.get("result")})'
    if 'history_verified' in e:
        if e['history_verified'] is True and e.get('account') and e['account'] == last.get('target_account'):
            return True, f'주문 {order_no} 대상 계정 상품권 등록내역 확인'
        return False, f'주문 {order_no} 대상 계정 등록내역 대조 실패'
    b, a = e.get('before'), e.get('after')
    amount = last.get('amount', AMOUNT_KRW)
    if type(amount) is not int or not (valid_balance(b) and valid_balance(a) and int(a) - int(b) == amount):  # type: ignore[arg-type]
        return False, f'주문 {order_no} 등록 전후 잔액 증가가 구매 금액과 다름'
    return True, f'오늘 마지막 결제 주문 {order_no} 등록 성공 확인'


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


def run_pay(
    force: bool,
    send_via: str,
    slack: bool | None = None,
    attempt: dict[str, Any] | None = None,
    no_phone_recover: bool = False,
) -> dict[str, Any]:
    """money_voucher_buy pay 1장(같은 프로세스). 요약 JSON 을 돌려준다.

    slack=False 면 안쪽 buy.main 에도 --no-slack 을 넘긴다(채우기가 슬랙을 끄면 장별 결제 알림도 끈다).
    None·True 는 예전처럼 플래그 없이(buy 의 pay 기본=켜짐) 돈다.
    """
    argv = ['--stage', 'pay', '--send-via', send_via]
    if force:
        argv.append('--force')
    if slack is False:
        argv.append('--no-slack')
    if attempt:
        # 결제 전에 장부에 남긴 시도와 이 pay 실행을 정확히 잇는다(재시작 복구가 run_id·계정으로 대조)
        argv += [
            '--attempt-id',
            str(attempt['attempt_id']),
            '--target-account',
            str(attempt['account']),
            '--attempt-slot',
            str(attempt.get('slot') or ''),
        ]
        if 'amount' in attempt:
            argv += ['--amount', str(attempt['amount'])]
        if 'buyer' in attempt:
            argv += ['--buyer', str(attempt['buyer'])]
        if no_phone_recover:
            # 시도 장부가 있는 신규 시도만 — 승인 시작 전 '폰 연결 안 됨'이면 사람 입력 대기 없이 닫고 판정(채우기가 입증 뒤 전환)
            argv.append('--no-phone-recover')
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
    # 예약 회차 전용 opt-in: 오늘 마지막 결제의 주문번호·등록 성공을 대조해 (허용, 사유) 를 돌려준다. None 이면 꺼짐
    slot_first_check: Callable[[], tuple[bool, str]] | None = None
    # 예약 opt-in: 카드 승인한도 초과가 확정된 미결제일 때 임성희폰으로 한 번 전환(money_pay_phone.PhoneSwitch). 링크 방식 전용
    phone_switch: Any = None
    switch_to: str | None = None  # 전환 요청 — 바깥(main)이 폰·잠금을 바꾸고 run() 을 이어서 부른다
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
    # _run_live 를 폰 전환 뒤 이어 부를 수 있게 지역 상태를 보관한다(결제·등록 확인 상태·연속 미결제·시작 잔액)
    _confirmed_prev: bool = False
    _streak: int = 0
    _live_started: bool = False
    # 예약 재시작 복구(--slot-first-verify, 링크 방식): 결제 전 시도 장부 + 시작 때 중단 회차 자동 대조. None 이면 꺼짐(예전 동작)
    ledger: rec.Ledger | None = None
    recovery: rec.Recovery | None = None
    current_attempt: dict[str, Any] | None = None  # 지금 pay 중인 시도(main 의 pay 람다가 읽어 buy 에 넘긴다)
    _recovered: bool = False
    # --slack-card-limit(opt-in): SKYPASS 카드 한도 초과 미결제 경고 전용 알림(buy.Notifier). None 이면 꺼짐
    card_limit_notify: Any = None
    buyers: list[str] | None = None
    exhausted_products: set[tuple[str, int]] = field(default_factory=set)
    current_buyer: str = redeem.BUYER
    current_amount: int = AMOUNT_KRW
    paid_amount: int = 0
    min_voucher_amount: int = 10_000
    _limit_sent: dict[tuple[str, str], str] = field(default_factory=dict)  # (카드, 폰) → 보낸 종류(성공만)
    _limit_pending: dict[str, tuple[tuple[str, str], str]] = field(default_factory=dict)  # 종류 → (키, 문구) 미전송

    @staticmethod
    def card_limit_kind(ps: dict[str, Any]) -> str | None:
        """pay 요약이 'SKYPASS 카드 한도 초과 거절'로 증명되면 monthly|unspecified, 아니면 None.

        필요(모두): 카드 이름이 SKYPASS · 폰 시리얼이 실린 승인 요청의 거절 응답(phone_refused) · 주문번호·시험 없음 ·
        한도 분류. 분류는 buy 가 전체 응답에서 남긴 phone_limit_class 우선, 없으면 잘린 phone_detail 한 줄만 본다.
        reason·phone_steps·phone_screen_after(진행 로그·임의 화면)는 보지 않는다.
        """
        if CARD_LIMIT_KEYWORD not in ''.join(str(ps.get('card') or '').split()).lower():
            return None
        if ps.get('order_no') or ps.get('dry_run_digits') is not None or ps.get('result') in PAID_RESULTS:
            return None
        if not ps.get('phone_serial') or ps.get('phone_refused') is not True:
            return None
        cls = ps.get('phone_limit_class')
        if cls in (pay_phone_mod.LIMIT_MONTHLY, pay_phone_mod.LIMIT_UNSPECIFIED):
            return str(cls)
        return pay_phone_mod.card_limit_class([str(ps.get('phone_detail') or '')])

    def _send_card_limit(self, kind: str, key: tuple[str, str], text: str) -> bool:
        try:
            ok = bool(self.card_limit_notify.post(text))
        except Exception as e:  # noqa: BLE001 — 알림 오류가 결제 흐름을 막으면 안 된다
            log.warning('카드 한도 알림 오류: %s', type(e).__name__)
            ok = False
        if ok:
            self._limit_sent[key] = kind
            self._limit_pending.pop(kind, None)
        else:
            self._limit_pending[kind] = (key, text)
        return ok

    def _alert_card_limit(self, ps: dict[str, Any], acc: str, unresolved: bool = False) -> None:
        """미결제가 확인된 장에서 SKYPASS 한도 초과면 한 번 알린다(같은 카드·폰에서 성공한 경고는 다시 안 보냄).

        unresolved=True: 재확인 뒤에도 결제 여부가 모름인 장 — 월 한도 거절 근거(monthly)가 있을 때만,
        '미결제·미등록 단정 없이 주문 결과 확인 중'으로 구분해 알린다.
        """
        if self.card_limit_notify is None:
            return
        try:
            kind = self.card_limit_kind(ps)
            if kind is None or (unresolved and kind != pay_phone_mod.LIMIT_MONTHLY):
                return
            key = (''.join(str(ps.get('card') or '').split()).lower(), str(ps.get('phone_serial')))
            prev = self._limit_sent.get(key)
            if prev == kind or prev == pay_phone_mod.LIMIT_MONTHLY:
                return
            phone = pay_phone_mod.mask_serial(str(ps.get('phone_serial')))
            if unresolved:
                what = (
                    f'월 한도 초과 거절 표시됨(사용자 설정 월 한도 {CARD_LIMIT_USER_SETTING} 기준, 카드사 확인값 아님) — '
                    '주문 결과는 확인 중(미결제·미등록 단정 아님)'
                )
            elif kind == pay_phone_mod.LIMIT_MONTHLY:
                what = f'월 한도 초과로 결제 안 됨(사용자 설정 월 한도 {CARD_LIMIT_USER_SETTING} 기준, 카드사 확인값 아님)'
            else:
                what = '카드 한도 초과로 결제 거절 — 월 한도인지는 확인 필요'
            self._send_card_limit(kind, key, f'⚠️ SKYPASS 카드 {what} · {acc} · 폰 {phone}')
        except Exception as e:  # noqa: BLE001 — 어떤 오류도 결제 흐름을 막지 않는다
            log.warning('카드 한도 경고 처리 오류: %s', type(e).__name__)

    def _limit_fields(self) -> dict[str, Any]:
        """최종 JSON 에 붙일 미전송 표시 — 끝나기 전 한 번 다시 보내 보고, 그래도 못 보냈으면 monthly 우선으로 기입."""
        for kind, (key, text) in list(self._limit_pending.items()):
            if self.card_limit_notify is not None:
                self._send_card_limit(kind, key, text)
        for kind in (pay_phone_mod.LIMIT_MONTHLY, pay_phone_mod.LIMIT_UNSPECIFIED):
            if kind in self._limit_pending:
                return {'skypass_limit_alert_pending': kind}
        return {}

    def _recover_before_pay(self) -> bool:
        """첫 결제 전 한 번 — 이전 예약의 중단 회차를 대조·복구한다. False 면 새 결제를 시작하지 않는다(stop 호출됨)."""
        if self.recovery is None or self._recovered:
            return True
        rep = self.recovery.recover()
        if not rep.ok:
            self.stop('재시작 복구 — ' + ' / '.join(rep.reasons)[:600])
            return False
        self._recovered = True
        for item in rep.new_registered:
            # 이전 회차에서 결제됐고 이번에 등록한 것 — 이번 실행 결제 장수 상한(max_count)에도 센다
            self.paid += 1
            if self.buyers is not None:
                amount = item.get('amount', AMOUNT_KRW)
                if type(amount) is not int or amount <= 0:
                    self.stop('복구된 상품권 금액을 확인할 수 없음')
                    return False
                self.paid_amount += amount
            self.orders.append(str(item['order_no']))
        return True

    def _begin_attempt(self, acc: str) -> bool:
        """결제하기 전에 시도(계정·회차·고유 id)를 장부에 먼저 남긴다. 못 남기면 결제하지 않는다."""
        self.current_attempt = None
        if self.ledger is None:
            return True
        try:
            kwargs: dict[str, Any] = {'account': acc}
            if self.buyers is not None:
                kwargs.update(buyer=self.current_buyer, amount=self.current_amount)
            self.current_attempt = self.ledger.begin(**kwargs)
        except (rec.LedgerBusy, rec.LogCorrupt, OSError) as e:
            self.stop(f'결제 시도 장부 기록 실패({type(e).__name__}) — 결제하지 않음: {str(e)[:120]}')
            return False
        return True

    def _ledger_close(self, att: dict[str, Any] | None, state: str, **fields: Any) -> None:
        if self.ledger is None or att is None:
            return
        try:
            self.ledger.update(str(att['attempt_id']), state=state, **fields)
        except (rec.LedgerBusy, rec.LogCorrupt, OSError) as e:
            # 장부를 못 닫으면 닫히지 않은 채 남아 다음 예약 복구가 다시 본다(막는 쪽)
            log.warning('시도 장부 갱신 실패: %s', type(e).__name__)

    def _record_decline(self, att: dict[str, Any] | None, ps: dict[str, Any]) -> None:
        """폰에 귀속된 승인한도 초과 거절 응답이 있으면 시도 장부에 증거로 남긴다(상태는 그대로). 결제됨 요약이면 남기지 않는다."""
        sw = self.phone_switch
        if sw is None or att is None or self.ledger is None or ps.get('order_no'):
            return
        text = pay_phone_mod.limit_evidence(pay_phone_mod.decline_texts(ps, sw.current))
        evidence: dict[str, Any]
        if text is not None:
            evidence = {'kind': 'limit', 'text': text[:80], 'phone_serial': sw.current, 'run_id': ps.get('run_id')}
        elif self._no_phone_marker(ps):
            # 승인 시작 전 연결 안 됨 — 주문내역에 새 주문이 보이면 충돌로 보류하도록 같은 증거 칸에 남긴다
            evidence = {'kind': 'no_phone', 'text': 'not connected', 'phone_serial': sw.current, 'run_id': ps.get('run_id')}
        else:
            return
        try:
            self.ledger.update(str(att['attempt_id']), decline_evidence=evidence)
        except (rec.LedgerBusy, rec.LogCorrupt, OSError) as e:
            log.warning('거절 증거 기록 실패: %s', type(e).__name__)

    def _limit_decline_proven(self, ps: dict[str, Any], att: dict[str, Any]) -> bool:
        """카드 승인한도 초과 거절이 폰에 귀속돼 확정됐고, 이 시도의 주문내역이 결제 전 기준과 같다(새 주문 없음)는 증거가 둘 다 있는가.

        assess_attempt 는 승인 창(45분) 안에서는 '모름'이라 같은 회차 폰 전환을 막는다. 승인한도 초과는 돈이 안 빠진 확정 거절이라
        아래를 모두 만족할 때만 창을 기다리지 않고 미결제로 본다(하나라도 빠지면 False → 기존 '모름' 그대로).
          1) 선택 폰에 귀속된 승인 거절 응답에서 승인한도 초과 증거(pay_phone.limit_evidence)이고 주문번호가 없다
          2) pay 요약·실행 기록·시도 장부의 run_id·attempt_id·대상 계정이 서로 맞는다
          3) 구매 계정(BUYER)으로 검증된 새로고침 주문내역 두 번이 모두 유효하고, 기준 목록과 완전히 같다(빈 내역·잘림·다른 계정·새 주문 불가)
        """
        sw = self.phone_switch
        if sw is None or ps.get('order_no') or sw.switched:
            return False
        if pay_phone_mod.limit_evidence(pay_phone_mod.decline_texts(ps, sw.current)) is None:
            return False
        return self._history_unchanged_proven(ps, att)

    def _no_phone_marker(self, ps: dict[str, Any]) -> bool:
        """pay 요약이 '지금 폰에 귀속된, 승인 시작 전 요청 폰 연결 안 됨' 마커인가(buy 가 정확한 원문 응답에서만 단다)."""
        sw = self.phone_switch
        return bool(
            sw is not None
            and ps.get('no_phone_not_connected') is True
            and ps.get('phone_refused') is True
            and not ps.get('order_no')
            and ps.get('phone_serial') == sw.current
            and ps.get('no_phone_serial') == sw.current
        )

    def _no_phone_proven(self, ps: dict[str, Any], att: dict[str, Any]) -> bool:
        """폰 연결 안 됨(승인 시작 전)이 미결제로 입증됐는가 — 한도거절과 같은 엄격 기준 + 이 실행 기록의 마커 일치.

        결제창 종료는 buy 가 확인한 뒤에만 마커를 단다. 여기서는 시도·실행·계정 일치와, 구매 계정으로 검증된 새로고침 주문내역
        두 번이 결제 전 기준과 완전히 같은지(새 주문 없음)를 본다. 하나라도 빠지면 False → 기존 '모름'(대기·보류) 그대로.
        """
        sw = self.phone_switch
        if sw is None or sw.switched or not self._no_phone_marker(ps):
            return False
        return self._history_unchanged_proven(
            ps, att, run_ok=lambda run: run.get('no_phone_serial') == sw.current and run.get('no_phone_kind') == 'not_connected'
        )

    def _history_unchanged_proven(
        self, ps: dict[str, Any], att: dict[str, Any], run_ok: Callable[[dict[str, Any]], bool] | None = None
    ) -> bool:
        """pay 요약·실행 기록·시도 장부의 run_id·attempt_id·계정이 맞고, 새로고침 주문내역 두 번이 결제 전 기준과 같은가."""
        recv = self.recovery
        if recv is None or self.send_via != 'link':
            return False
        try:
            pay_state = rec.load_strict(recv.buy_state_path, 'runs')
            cur = recv.ledger.get(str(att['attempt_id']))
            run = recv._run_of(pay_state, cur) if cur else None
            if cur is None or run is None or not ps.get('run_id'):
                return False
            if run.get('run_id') != ps.get('run_id') or run.get('attempt_id') != cur.get('attempt_id'):
                return False
            if cur.get('run_id') and cur.get('run_id') != run.get('run_id'):
                return False
            if run.get('target_account') != cur.get('account') or run.get('result') != buy.R_NOT_PAID:
                return False
            if run_ok is not None and not run_ok(run):
                return False
            baseline = run.get('baseline')
            created = rec.parse_kst(cur.get('created_kst'))
            win = recv._window(created, rec.parse_kst(run.get('pay_click_kst')))
            if not isinstance(baseline, list) or not baseline or win is None:
                return False
            reads = recv._read_history()
            now = recv.now()
            for rd in reads:
                if not isinstance(rd, rec.HistoryRead) or rd.account != redeem.BUYER or rd.fresh is not True:
                    return False
                if not rec.history_valid(rd.nos, win[0], now)[0] or rd.nos != baseline:
                    return False
            return len(reads) == 2
        except (rec.LogCorrupt, OSError, ValueError, KeyError, TypeError):
            return False

    def _slot_first_force(self) -> bool:
        """예약 opt-in 이 켜졌고 대조가 통과했을 때만 True. 못 하면 False → pay 의 같은 날 막힘이 그대로 선다."""
        if self.slot_first_check is None:
            return False
        try:
            ok, why = self.slot_first_check()
        except Exception as e:  # noqa: BLE001 — 대조 오류는 '불허'(fail closed)
            log.warning('예약 첫 장 대조 오류: %s', type(e).__name__)
            return False
        self.notify.post(
            ('예약 첫 장 --force 허용 — ' if ok else '예약 첫 장 --force 불허 — ') + why
        )
        return ok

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
            extra = {'amount': self.current_amount} if self.buyers is not None else {}
            return self.redeem_link_fn(
                self.reg, acc, order_no, state_path=self.state_path, notify=None, **extra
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
        att = self.current_attempt
        if self.recovery is not None and att is not None:
            # 시도 장부 모드 — 약한 재판정 대신 복구와 같은 엄격 기준(유효한 주문내역 두 번·후보 1개)으로 입증한다
            self.notify.post(
                f'{n}장째({acc}) 결제 확인불가 — {int(self.unknown_recheck_s)}초 뒤 주문내역으로 엄격 재판정'
            )
            self.sleep(self.unknown_recheck_s)
            v = self.recovery.assess_attempt(str(att['attempt_id']))
            if v.kind == rec.V_PAID and v.order_no:
                return P_PAID, v.order_no
            if v.kind == rec.V_NOT_PAID:
                return P_NOT_PAID, None
            return P_UNKNOWN, None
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
                ps = self.pay(confirmed_prev or self.force_first or self._slot_first_force())
                kind = classify_pay(ps)
                order_no = str(ps['order_no']) if kind == P_PAID else None
                if kind == P_UNKNOWN:
                    kind, order_no = self._settle_unknown(ps, n, acc)
                    if kind == P_UNKNOWN:
                        self._alert_card_limit(ps, acc, unresolved=True)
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
                    self._alert_card_limit(ps, acc)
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
                if res.after is None:
                    self.progress(acc, order_no, '완료', None)
                    self.stop(f'{acc} 상품권 등록 확인 · 잔액 조회 실패로 다음 구매 중단')
                    break
                bal = int(res.after)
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
        if self.buyers is not None and self.ledger is not None:
            from datetime import date

            try:
                attempts = self.ledger.attempts()
            except (rec.LogCorrupt, OSError) as e:
                self.stop(f'상품 구매 한도 기록을 읽지 못함: {type(e).__name__}')
                return self._live_summary()
            today = buy.now_kst().date()
            for item in attempts:
                if item.get('state') != rec.A_NOT_PAID or item.get('note') != '상품 구매 수량 한도':
                    continue
                buyer, amount, available = item.get('buyer'), item.get('amount'), item.get('product_limit_available_on')
                if buyer not in self.buyers or type(amount) is not int or not isinstance(available, str):
                    continue
                try:
                    if today < date.fromisoformat(available):
                        self.exhausted_products.add((buyer, amount))
                except ValueError:
                    continue
        baseline_done = self.send_via == 'link'
        self.switch_to = None
        self.outcome = None
        confirmed_prev = self._confirmed_prev  # 직전 결제 장의 결제·등록·잔액을 확인했는가(→ 다음 pay --force)
        streak = self._streak  # 연속 미결제 수
        while True:
            bals, bad = self._read_balances()
            self.end_bal = dict(bals)
            if not self._live_started:
                self._live_started = True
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
            if self.recovery is not None and not self._recovered:
                # 이전 예약의 중단 회차를 주문내역·등록 기록으로 대조(첫 결제 전, 목표 도달 판정보다도 먼저)
                paid_before = self.paid
                if not self._recover_before_pay():
                    break
                if self.paid != paid_before:
                    continue  # 방금 등록으로 잔액이 바뀌었다 — 처음부터 다시 읽는다
            eligible = eligible_accounts(
                bals, self.accounts, amount=10_000 if self.buyers is not None else AMOUNT_KRW
            )
            if not eligible:
                self.outcome = LIVE_GOAL
                break
            # 상한은 '결제된 장수'(카드 총액 = 장수 × 7만원). 결제 안 된 시도는 세지 않는다(2026-12-01 사장님)
            if self.paid >= self.max_count:
                self.outcome = LIVE_BUDGET
                self.budget_reason = (
                    f'결제 장수 상한 {self.max_count}장'
                    + (f'({self.max_count * AMOUNT_KRW:,}원)' if self.buyers is None else f'(결제 {self.paid_amount:,}원)')
                    + ' 소진(목표 미달)'
                )
                self.notify.post(f'{self.budget_reason} — 목표 미달 계정: {", ".join(eligible)}')
                break
            attempt_cap = self.max_count * LIVE_ATTEMPT_FACTOR + (len(self.buyers) * 9 if self.buyers else 0)
            if self.attempts >= attempt_cap:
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
            if self.phone_switch is not None and self.send_via == 'link':
                # 안전한 경계(직전 장이 등록·잔액까지 확인됐거나 미결제로 확정, 다음 결제 시작 전) — 결제 폰이 아직 쓸 수 있는지 다시 본다.
                # 지불중·결제 불명·등록 미확정은 위에서 이미 break 로 나갔으니 여기까지 오지 않는다
                act, why = self.phone_switch.recheck()
                if act == 'stop':
                    self.stop(f'결제 시작 전 폰 재점검 — {why}')
                    break
                if act == 'switch':
                    self.switch_to = self.phone_switch.fallback
                    self.outcome = LIVE_SWITCH
                    self._confirmed_prev, self._streak = confirmed_prev, streak
                    self.notify.post(f'결제 시작 전 폰 재점검 — {why} · 임성희폰으로 한 번 전환(결제 {self.paid}장 유지)')
                    break
            acc = eligible[0]
            if self.buyers is not None:
                from samba_agent.ops.money_voucher_selection import choose_voucher

                choice = choose_voucher(
                    balances=bals, targets=self.accounts, buyers=self.buyers, exhausted=self.exhausted_products,
                    max_amount=4_000_000 - self.paid_amount,
                    min_amount=self.min_voucher_amount,
                )
                if choice is None:
                    if 4_000_000 - self.paid_amount < 10_000:
                        self.outcome = LIVE_BUDGET
                        self.budget_reason = '이번 회차 총 구매금액 4,000,000원 상한'
                    else:
                        self.stop('구매 가능한 상품권 또는 계정을 고르지 못함')
                    break
                acc, self.current_buyer, self.current_amount = choice
                self.reg.buyer = self.current_buyer
                self.reg.amount = self.current_amount
            bal = int(bals[acc])  # type: ignore[arg-type]
            self.attempts += 1
            n = self.attempts
            self.notify.post(f'{n}번째 결제 시작 → {acc} (잔액 {bal:,}원, 결제 {self.paid}/{self.max_count}장)')
            if not self._begin_attempt(acc):  # 결제하기 전에 계정·회차·고유 id 를 장부에 먼저 남긴다
                break
            att = self.current_attempt
            ps = self.pay(confirmed_prev or self.force_first or self._slot_first_force())
            kind = classify_pay(ps)
            if self.buyers is not None and product_limit_before_payment(ps):
                fields: dict[str, Any] = {'run_id': ps.get('run_id'), 'note': '상품 구매 수량 한도'}
                if isinstance(ps.get('product_limit_available_on'), str):
                    fields['product_limit_available_on'] = ps['product_limit_available_on']
                self._ledger_close(att, rec.A_NOT_PAID, **fields)
                self.exhausted_products.add((self.current_buyer, self.current_amount))
                self.sleep(2.0)
                continue
            self._record_decline(att, ps)  # 한도 거절 증거를 재시작 뒤에도 알 수 있게 시도 장부에 남긴다(재판정·복구가 본다)
            direct_not_paid = kind == P_NOT_PAID  # pay 가 직접 '미결제'로 끝낸 것만(재판정으로 바뀐 것은 한도 전환 근거에서 뺀다)
            np_ok = False  # 승인 시작 전 폰 연결 안 됨이 미결제로 입증됐는가(입증되면 임성희 1회 전환 근거)
            order_no = str(ps['order_no']) if kind == P_PAID else None
            if att is not None:
                if kind == P_PAID:
                    self._ledger_close(att, rec.A_PAID, order_no=order_no, run_id=ps.get('run_id'))
                elif kind == P_BLOCKED:
                    self._ledger_close(att, rec.A_BLOCKED, run_id=ps.get('run_id'))
                elif kind == P_NOT_PAID and ps.get('result') == buy.R_NOT_PAID and self.recovery is not None:
                    # pay 의 '안됨'은 빈 주문내역·기준 누락에 약하다 — 복구와 같은 엄격 기준(유효한 내역 두 번)으로 다시 입증한다
                    if self._no_phone_marker(ps):
                        np_ok = self._no_phone_proven(ps, att)
                    v = self.recovery.assess_attempt(str(att['attempt_id']))
                    if v.kind == rec.V_PAID and v.order_no:
                        kind, order_no, direct_not_paid = P_PAID, v.order_no, False
                    elif v.kind == rec.V_UNKNOWN:
                        if self._limit_decline_proven(ps, att):
                            # 승인한도 초과 확정 거절 + 구매 계정 내역 두 번 기준과 동일 → 승인 45분 창을 기다리지 않고 미결제로 닫는다
                            self._ledger_close(att, rec.A_NOT_PAID, run_id=ps.get('run_id'), note='승인한도 초과 확정 거절·주문내역 기준과 동일(새 주문 없음)')
                        elif np_ok:
                            # 승인 시작 전 폰 연결 안 됨 + 결제창 종료 + 주문내역 기준과 동일 → 승인 창을 기다리지 않고 미결제로 닫는다
                            self._ledger_close(att, rec.A_NOT_PAID, run_id=ps.get('run_id'), note='폰 연결 안 됨(승인 시작 전)·결제창 종료·주문내역 기준과 동일(새 주문 없음)')
                        else:
                            kind, direct_not_paid = P_UNKNOWN, False
                    if kind != P_NOT_PAID:
                        np_ok = False
                elif kind == P_NOT_PAID:
                    self._ledger_close(att, rec.A_NOT_PAID, run_id=ps.get('run_id'), note='승인 전 중단·헥토만(구조적 미결제)')
            if kind == P_UNKNOWN:
                kind, order_no = self._settle_unknown(ps, n, acc)
                if kind == P_UNKNOWN:
                    self._alert_card_limit(ps, acc, unresolved=True)
                    d = self._fail(ps, acc, n, '확인불가')
                    self.stop(f'{n}번째({acc}) 결제 여부 모름(재판정도 확인불가) — {failure_line(d)}')
                    break
            if kind == P_BLOCKED:
                d = self._fail(ps, acc, n, '막힘')
                self.stop(f'{n}번째({acc}) 결제 시작 전 막힘 — {failure_line(d)}')
                break
            if kind == P_NOT_PAID:
                self._alert_card_limit(ps, acc)
                if self.phone_switch is not None and self.send_via == 'link':
                    target, why = self.phone_switch.decide(ps, direct_not_paid)
                    if not target and np_ok:
                        target, why = self.phone_switch.decide_no_phone(ps, True)
                    if not target and np_ok:
                        # 입증된 '폰 연결 안 됨'인데 전환 못 함 — 같은 폰으로 되풀이하지 않고 멈춘다(주문 없음·창 종료는 확인됨)
                        d = self._fail(ps, acc, n, '폰 연결 안 됨')
                        self.stop(f'{n}번째({acc}) 폰 연결 안 됨(승인 시작 전) · 전환 못 함 — {why} · {failure_line(d)}')
                        break
                    if target:
                        d = self._fail(ps, acc, n, '한도 전환')
                        self.switch_to = target
                        self.outcome = LIVE_SWITCH
                        self._confirmed_prev, self._streak = confirmed_prev, streak
                        self.notify.post(
                            f'{n}번째({acc}) 미결제 확정 + {"폰 연결 안 됨" if np_ok else "카드 승인한도 초과"} — 임성희폰으로 한 번 전환 · {why} · '
                            f'{failure_line(d)}'
                        )
                        break
                    if why.startswith('임성희 폰 준비 안 됨'):
                        self.notify.post(f'{n}번째({acc}) 카드 승인한도 초과인데 한도 전환 못 함 — {why}')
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
            if self.buyers is not None:
                self.paid_amount += self.current_amount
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
            if res.history_verified and res.after is None:
                self._ledger_close(att, rec.A_REDEEMED, order_no=order_no)
                self.progress(acc, order_no, '완료', None)
                self.end_bal[acc] = None
                self.stop(f'{acc} 상품권 등록 확인 · 잔액 조회 실패로 다음 구매 중단')
                break
            if not (
                valid_balance(res.before)
                and valid_balance(res.after)
                and (res.history_verified or int(res.after) - int(res.before) == self.current_amount)  # type: ignore[arg-type]
            ):
                self.progress(acc, order_no, '등록 확인 불충분', res.after)
                self.stop(
                    f'{n}번째 주문 {order_no} — {acc} 등록 전후 잔액 '
                    f'{self._won(res.before)} → {self._won(res.after)} 로 '
                    f'{"7만원" if self.buyers is None else f"{self.current_amount:,}원"} 증가 확인 안 됨'
                )
                break
            self.end_bal[acc] = int(res.after)  # type: ignore[arg-type]
            confirmed_prev = True
            self._ledger_close(att, rec.A_REDEEMED, order_no=order_no)
            self.progress(acc, order_no, '완료', res.after)
            tail = f'상품권 ****-{res.last4}' if res.last4 else '링크 상품권'
            self.notify.post(
                f'{n}번째 완료(결제 {self.paid}/{self.max_count}장) ✅ 주문 {order_no} · {tail} → {acc} · '
                f'잔액 {int(res.after):,}원'  # type: ignore[arg-type]
            )
            # 다음 바퀴 첫머리에서 두 계정 잔액을 다시 읽는다
        return self._live_summary()

    def _live_summary(self) -> dict[str, Any]:
        if self.outcome == LIVE_SWITCH and not self.stopped:
            # 폰을 바꿔 이어 도는 중간 결과 — 최종 알림·종료 판정을 하지 않는다(바깥이 run() 을 다시 부른다)
            return {
                'result': '전환',
                'stop_kind': LIVE_SWITCH,
                'paid': self.paid,
                'orders': self.orders,
                'attempts': self.attempts,
                'failures': self.failures,
            }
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
            **({'multi_buyer': True, 'paid_amount': self.paid_amount} if self.buyers is not None else {}),
            'orders': self.orders,
            'failures': self.failures,
            **self._limit_fields(),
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
            **self._limit_fields(),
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


def pick_auto_pay_phone(
    db_path: str | None = None, run: pay_phone_mod.AdbRun | None = None
) -> pay_phone_mod.PhoneSwitch | str:
    """예약 회차 결제 폰 고르기 → PhoneSwitch(현재 폰·전환 후보) 또는 못 정한 사유(문자열)."""
    from samba_agent.ops.ssg_gift_accept import DEFAULT_ADB

    adb_run = run or pay_phone_mod.default_adb_run(os.environ.get('SAMBA_ADB') or DEFAULT_ADB)
    try:
        km = pay_phone_mod.read_keymaster_phones(db_path or pay_phone_mod.db_path_default())
    except pay_phone_mod.PhonePickError as e:
        return f'결제 폰을 못 정함 — {e}'
    plan = pay_phone_mod.choose_pay_phone(km, adb_run)
    print(
        '결제 폰 선택: '
        + (f'{plan.chosen_label} {pay_phone_mod.mask_serial(plan.chosen)}' if plan.chosen else '없음')
        + f' · 한도 전환 후보 {"임성희 " + pay_phone_mod.mask_serial(plan.fallback) if plan.fallback else "없음"}'
        + ' · '
        + ' / '.join(plan.notes),
        file=sys.stderr,
    )
    if plan.chosen is None:
        return '결제 폰 없음 — ' + ' / '.join(plan.notes) + ' (서병기·임성희 모두 연결·디지로카 확인 안 됨, 결제 시작 안 함)'
    return pay_phone_mod.PhoneSwitch(
        current=plan.chosen,
        fallback=plan.fallback,
        # 서병기를 골랐을 때만 임성희를 예비로 본다(지금 안 이어져 있어도 결제 사이에 다시 확인) — 임성희를 골랐으면 전환 없음
        reserve=plan.reserve if plan.chosen_label == pay_phone_mod.PRIMARY_LABEL else None,
        probe=pay_phone_mod.make_prober(adb_run),
    )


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
    ap.add_argument('--multi-buyer', action='store_true', help='등록된 구매 계정과 금액권을 순서대로 사용')
    ap.add_argument('--min-voucher', type=int, default=10_000, help='선택할 가장 작은 상품권 금액')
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
        '--slot-first-verify',
        action='store_true',
        help='예약 회차 전용: 오늘 마지막 결제의 주문번호가 상품권 등록 성공 기록(+7만원)과 맞고 그 뒤 미확인 실행이 '
        '없을 때만 첫 장 pay --force. 못 맞추면 force 없이 가서 같은 날 막힘이 그대로 선다(--force-first 와 다름)',
    )
    ap.add_argument(
        '--auto-pay-phone',
        action='store_true',
        help='예약 회차 전용(--slot-first-verify·--live-balance·link 와 함께, --phone 과는 못 함): 키마스터 phones.label '
        "'서병기'·'임성희' 시리얼을 읽어 adb 에서 정상·디지로카 확인된 폰을 서병기 우선으로 고른다. 서병기 카드 승인한도 초과가 "
        '미결제로 확정된 때만 임성희폰으로 한 번 전환',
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
    ap.add_argument(
        '--slack-card-limit',
        action='store_true',
        help='SKYPASS 카드 한도 초과로 미결제가 확인되면 #samba-wave 로 경고(--no-slack 이어도 이 경고만 별도 전송). '
        '월 한도는 사용자 설정 5천만원 기준. 못 보내면 최종 JSON skypass_limit_alert_pending 에 남긴다',
    )
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    buyers = None
    if a.multi_buyer:
        from samba_agent.ops.money_voucher_selection import DENOMINATIONS

        if a.min_voucher not in DENOMINATIONS:
            print(json.dumps({'result': '중단', 'reason': '최소 상품권 금액이 올바르지 않음'}, ensure_ascii=False))
            return 2
        if not (a.live_balance and a.slot_first_verify and a.send_via == 'link' and not a.plan):
            print(json.dumps({'result': '중단', 'reason': '다계정 구매에는 실시간 잔액·복구·링크 방식이 필요함'}, ensure_ascii=False))
            return 2
        try:
            buyers = registered_musinsa_buyers(Path(os.environ['APPDATA']) / 'SAMBA Browser' / 'data.db')
        except (OSError, sqlite3.Error, KeyError, ValueError) as exc:
            print(json.dumps({'result': '중단', 'reason': f'구매 계정 목록 확인 실패: {type(exc).__name__}'}, ensure_ascii=False))
            return 2
        if not buyers:
            print(json.dumps({'result': '중단', 'reason': '구매 계정이 없음'}, ensure_ascii=False))
            return 2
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
    phone_switch = None
    if a.auto_pay_phone:
        conflict = (
            '--phone 과 같이 못 씀'
            if (a.phone and a.phone.strip())
            else None
            if (a.slot_first_verify and a.live_balance and a.send_via == 'link' and not a.plan)
            else '--slot-first-verify·--live-balance·link(--plan 아님) 필요'
        )
        if conflict:
            print(json.dumps({'result': '중단', 'reason': f'--auto-pay-phone: {conflict}'}, ensure_ascii=False))
            return 2
        picked = pick_auto_pay_phone()
        if isinstance(picked, str):
            print(json.dumps({'result': '중단', 'reason': picked}, ensure_ascii=False))
            return 4
        phone_switch = picked
        # 고른 폰을 모든 폰 작업이 보게 하고, 임성희폰이어도 승인 요청에 시리얼을 넘기게 한다(담당 폰 기본 분기 차단)
        os.environ['SAMBA_PAY_PHONE'] = phone_switch.current
        os.environ['SAMBA_PAY_PHONE_EXPLICIT'] = '1'
    elif a.phone and a.phone.strip():
        # 이 프로세스의 모든 폰 작업(결제 승인·번호 읽기·카톡 깨우기·폰 잠금)이 이 값을 본다 — ssg_gift_accept.pay_phone
        os.environ['SAMBA_PAY_PHONE'] = a.phone.strip()
        if a.phone.strip() == DEFAULT_PAY_PHONE:
            # 임성희폰을 --phone 으로 직접 지정하면 담당 폰(다른 폰일 수 있음)으로 새지 않게 시리얼을 승인 요청에 넘긴다
            os.environ['SAMBA_PAY_PHONE_EXPLICIT'] = '1'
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
            # 예약 재시작 복구: --slot-first-verify + --live-balance + link 경로에서만 켠다(결제 전 시도 장부 + 시작 때 자동 대조)
            use_recovery = bool(a.slot_first_verify and a.live_balance and a.send_via == 'link')
            ledger = rec.Ledger() if use_recovery else None
            recovery = (
                rec.Recovery(reg=reg, ledger=ledger, notify=notify, progress_path=PROGRESS_PATH)
                if ledger is not None
                else None
            )
            limit_notify = None
            if a.slack_card_limit:
                try:
                    limit_notify = buy.Notifier(True, buy._settings())
                except Exception as e:  # noqa: BLE001 — 알림 준비 실패는 결제를 막지 않는다(미전송으로 JSON 에 남김)
                    log.warning('카드 한도 알림 준비 실패: %s', type(e).__name__)
                    limit_notify = buy.Notifier(False, None)
            filler = Filler(
                card_limit_notify=limit_notify,
                reg=reg,
                phone=phone,
                notify=notify,
                accounts=accounts,
                max_count=max_count,
                live_balance=a.live_balance,
                ledger=ledger,
                recovery=recovery,
                buyers=buyers,
                min_voucher_amount=a.min_voucher,
                pay=lambda force: run_pay(
                    force,
                    a.send_via,
                    slack=slack,
                    attempt=getattr(filler, 'current_attempt', None),
                    no_phone_recover=phone_switch is not None and ledger is not None,
                ),
                send_via=a.send_via,
                rejudge=lambda ps: rejudge_by_history(ps, reg.voucher_orders),
                force_first=a.force_first,
                slot_first_check=(
                    (
                        lambda: verify_slot_first_force(
                            buy.load_state(buy.STATE_PATH),
                            redeem.load_state(redeem.STATE_PATH),
                            buy.now_kst().date().isoformat(),
                            attempts=ledger.attempts() if ledger is not None else (),
                        )
                    )
                    if a.slot_first_verify and a.send_via == 'link'
                    else None
                ),
                wait_s=a.wait_s,
                phone_switch=phone_switch,
            )

            def run_leg(expect_phone: str | None) -> dict[str, Any]:
                # 무신사·29CM 신규 주문을 보류하고, 충전 폰을 관제탑에 바로 요청한다.
                from samba_agent.ops import musinsa_hold
                from samba_agent.ops.ssg_gift_accept import pay_phone

                # 승인 폰·폰 잠금·보류 열쇠가 모두 pay_phone() 한 값을 본다 — 고른 폰과 다르면 시작하지 않는다
                if expect_phone is not None and pay_phone() != expect_phone:
                    raise RuntimeError('결제 폰 환경값이 고른 폰과 다름 — 시작하지 않음')
                with musinsa_hold.hold('무신사머니 상품권 채우기', phone=pay_phone()):
                    # 채우기가 끝날 때까지 고른 폰의 열쇠를 통째로 쥔다(결제 급) — 장 사이에 송장 읽기·선물 수락이
                    # 끼어들어 카톡을 끄거나 화면을 바꾸지 못하게(사장님 2026-12-01 "2시간짜리 일인데 왜 끼어들어")
                    with phone_campaign(notify, wake_kakao=a.send_via == 'contact'):
                        return filler.run()

            try:
                out = run_leg(phone_switch.current if phone_switch else None)
                if phone_switch is not None and filler.switch_to:
                    # 서병기 열쇠·보류를 놓은 뒤(위 with 가 끝남) 임성희폰으로 바꿔 같은 Filler 로 이어 돈다(결제 장수·상한·주문 공유)
                    old = pay_phone_mod.mask_serial(phone_switch.current)
                    new = phone_switch.commit()
                    os.environ['SAMBA_PAY_PHONE'] = new
                    notify.post(f'결제 폰 전환(1회) {old} → {pay_phone_mod.mask_serial(new)} — 결제 {filler.paid}장 유지')
                    out = run_leg(new)
                    out['phone_switched'] = True
                if phone_switch is not None:
                    out['pay_phone'] = pay_phone_mod.mask_serial(phone_switch.current)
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
