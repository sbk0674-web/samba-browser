"""무신사머니 두 계정(edelvise06 → cannonfort)을 200만원까지 7만원권으로 채운다.

사장님 지시(2026-12-01). 실행: `bash tmp/mvb/py.sh -m samba_agent.ops.money_topup_fill [--plan] [--max-count N]`

- 계정마다 잔액을 읽어 장수 = (2,000,000 − 잔액) // 70,000 (200만원을 넘기지 않는다).
- 한 장마다: money_voucher_buy pay(구매는 항상 edelvise06, 받는 분은 환경변수) → 성공이면 money_voucher_redeem 으로
  대상 계정에 등록 → 잔액 +70,000 확인.
- 결제 '안됨'·'확인불가'·중단, 등록 실패, 잔액 불일치가 하나라도 나오면 즉시 전체 중단(다음 장으로 넘어가지 않는다)하고 슬랙에 알린다.
- pay 의 '같은 날 성공 기록' 막힘은 이 드라이버가 직전 장의 결제·등록을 확인했을 때만 --force 로 넘긴다
  (첫 장은 --force-first 를 사람이 준 경우만).
- 시작·장마다·끝에 #samba-wave 로 한 줄씩 알린다. 상품권 번호는 끝 4자리만.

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
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from samba_agent.ops import money_voucher_buy as buy
from samba_agent.ops import money_voucher_redeem as redeem

log = logging.getLogger(__name__)

TARGET_KRW = 2_000_000
AMOUNT_KRW = buy.AMOUNT_KRW
DEFAULT_ACCOUNTS = ('edelvise06', 'cannonfort')
DEFAULT_MAX_COUNT = 30
PAID_RESULTS = (buy.R_SUCCESS, buy.R_PAID)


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
    """pay 결과가 '결제됨'으로 확인되지 않았으면 중단 사유."""
    res = summary.get('result')
    if res in PAID_RESULTS:
        if not summary.get('order_no'):
            return f'결제 {res} 인데 주문번호 없음'
        return None
    return f'결제 {res or "결과 없음"}' + (
        f' — {summary.get("reason")}' if summary.get('reason') else ''
    )


# ───────────────────────── 실행 ─────────────────────────


def run_pay(force: bool, send_via: str) -> dict[str, Any]:
    """money_voucher_buy pay 1장(같은 프로세스). 요약 JSON 을 돌려준다."""
    argv = ['--stage', 'pay', '--send-via', send_via]
    if force:
        argv.append('--force')
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = buy.main(argv)
    out = parse_pay_summary(buf.getvalue())
    out.setdefault('result', None)
    out['exit_code'] = rc
    return out


@dataclass
class Filler:
    """장수 계산 → (결제 → 등록 → 잔액 확인) 반복. 무엇이든 어긋나면 그 자리에서 멈춘다."""

    reg: Any  # redeem.Registrar 같은 것: balance(account) / open_form / submit / close_all
    phone: Any  # redeem.PhoneSide 같은 것: read_all() / wait_new(used, wait_s)
    notify: Any  # buy.Notifier 같은 것: post(text)
    accounts: list[str]
    max_count: int
    pay: Callable[[bool], dict[str, Any]]
    redeem_fn: Callable[..., redeem.RedeemResult] = redeem.redeem_once
    force_first: bool = False
    wait_s: float = redeem.DEFAULT_WAIT_S
    state_path: Path = redeem.STATE_PATH
    used: set[str] = field(default_factory=set)
    start_bal: dict[str, int | None] = field(default_factory=dict)
    end_bal: dict[str, int | None] = field(default_factory=dict)
    orders: list[str] = field(default_factory=list)
    paid: int = 0
    stopped: str | None = None

    def stop(self, why: str) -> None:
        self.stopped = why
        self.notify.post(f'⛔ 채우기 중단 — {why}')

    def run(self) -> dict[str, Any]:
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
            + f' (최대 {self.max_count}장)'
        )
        if missing:
            self.stop(f'잔액을 못 읽음: {", ".join(missing)}')
            return self.summary(counts)
        if sum(counts.values()) == 0:
            return self.summary(counts)
        # 방에 이미 있는 번호는 이번 결제 것이 아니다 — 기준으로 빼 둔다(끝 4자리만)
        try:
            self.used |= {v.last4 for v in self.phone.read_all()}
        except redeem.RedeemError as e:
            self.stop(f'시작 전 알림톡 번호 기준 읽기 실패: {e}')
            return self.summary(counts)
        confirmed_prev = False
        for acc in self.accounts:
            bal = self.start_bal[acc]
            assert bal is not None
            for _ in range(counts[acc]):
                if count_for(bal) < 1:
                    break
                n = self.paid + 1
                total = sum(counts.values())
                self.notify.post(f'{n}/{total}장 결제 시작 → {acc} (잔액 {bal:,}원)')
                ps = self.pay(confirmed_prev or self.force_first)
                why = pay_stop_reason(ps)
                if why:
                    self.stop(f'{n}장째({acc}) {why}')
                    return self.summary(counts)
                order_no = str(ps['order_no'])
                self.orders.append(order_no)
                self.paid += 1
                confirmed_prev = False  # 이 장 등록·잔액까지 확인돼야 다음 장 --force
                res = self.redeem_fn(
                    self.reg,
                    self.phone,
                    acc,
                    set(self.used),
                    state_path=self.state_path,
                    wait_s=self.wait_s,
                    notify=None,
                )
                if res.last4:
                    self.used.add(res.last4)
                if res.after is not None:
                    self.end_bal[acc] = res.after
                if not res.ok:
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
                self.notify.post(
                    f'{n}/{total}장 완료 ✅ 주문 {order_no} · 상품권 ****-{res.last4} → {acc} · 잔액 {bal:,}원'
                )
        return self.summary(counts)

    @staticmethod
    def _won(v: int | None) -> str:
        return f'{v:,}원' if v is not None else '?'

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
        )
        self.notify.post(line)
        return {
            'result': '중단' if self.stopped else '완료',
            'reason': self.stopped or '',
            'planned': counts,
            'start_balance': self.start_bal,
            'end_balance': self.end_bal,
            'paid': self.paid,
            'orders': self.orders,
        }


CAMPAIGN_WAIT_S = 600
CAMPAIGN_MINUTES = 30
CAMPAIGN_HEARTBEAT_S = 60


@contextlib.contextmanager
def phone_campaign(notify: Any, *, lock_mod: Any = None, wake: Any = None):
    """채우기 전체 동안 폰 관제탑 열쇠(결제 급)를 쥐고 1분마다 연장한다. 시작할 때 카톡을 깨운다.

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
        # 송장 읽기 등이 카톡을 강제 종료해 두면 상품권 번호 알림톡이 안 온다(09:10 멈춤) — 시작할 때 깨운다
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
    ap.add_argument('--max-count', type=int, default=DEFAULT_MAX_COUNT, help='이번 실행 최대 장수')
    ap.add_argument('--accounts', default=','.join(DEFAULT_ACCOUNTS), help='쉼표로(순서대로)')
    ap.add_argument('--plan', action='store_true', help='잔액만 읽어 계획 출력(결제 안 함)')
    ap.add_argument('--send-via', choices=tuple(buy.SEND_VIA), default='contact')
    ap.add_argument(
        '--force-first',
        action='store_true',
        help='첫 장도 pay --force (오늘 결제 기록을 사람이 확인했을 때만)',
    )
    ap.add_argument(
        '--wait-s',
        type=float,
        default=redeem.DEFAULT_WAIT_S,
        help='결제 뒤 알림톡 번호를 기다릴 초',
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
                counts = plan_counts(bals, accounts, a.max_count)
                block = buy.preflight(
                    buy.load_state(buy.STATE_PATH), buy.now_kst().date().isoformat(), force=False
                )
                out: dict[str, Any] = {
                    'result': '계획',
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
            locks = (
                None if a.no_phone_lock else redeem.make_phone_locks('무신사머니 상품권 번호 읽기')
            )
            filler = Filler(
                reg=reg,
                phone=redeem.PhoneSide(locks=locks),
                notify=notify,
                accounts=accounts,
                max_count=max(0, a.max_count),
                pay=lambda force: run_pay(force, a.send_via),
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
                    with phone_campaign(notify):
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
    return 0 if out['result'] == '완료' else 4


if __name__ == '__main__':
    raise SystemExit(main())
