"""무신사머니 예약 재시작 복구(money_voucher_recovery) — 크래시/재시작·확정 결제·이미 등록·불명·날짜경계·다중 후보·계정 착오·빈 화면·한도.

실제 브라우저·폰·결제·운영 장부는 쓰지 않는다(전부 tmp_path 의 가짜 장부와 가짜 Registrar).
"""

from __future__ import annotations

import contextlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from samba_agent.ops import money_topup_fill as f
from samba_agent.ops import money_voucher_buy as buy
from samba_agent.ops import money_voucher_recovery as rec
from samba_agent.ops import money_voucher_redeem as r

KST = timezone(timedelta(hours=9))
NOW = datetime(2026, 12, 1, 18, 0, 0, tzinfo=KST)
GATE = 'https://www.musinsa.com/member/gate-payment/voucher/ABCDEFGH1234'

# 시도(16:58:09 생성, 16:58:13 결제하기) — 창은 16:57:13 ~ 17:43:13
CREATED = '2026-12-01T16:58:09+09:00'
CLICK = '2026-12-01T16:58:13+09:00'
OLD_A = '202612011654100006'  # 16:54:10 (창 시작 전, 기준 목록)
OLD_B = '202612011650340010'
OLD_C = '202611301646590002'  # 어제 — 목록이 창 시작보다 오래된 주문까지 덮는다는 증거
HIST = [OLD_A, OLD_B, OLD_C]  # 최신순
NEW = '202612011659050003'  # 16:59:05 — 창 안의 새 주문
NEW2 = '202612011701100004'


class Note:
    def __init__(self) -> None:
        self.posts: list[str] = []

    def post(self, text: str) -> bool:
        self.posts.append(text)
        return True


class FakeReg:
    """Registrar 대역 — 주문내역(읽을 때마다 다음 값, 마지막은 반복)·잔액·선물 링크 상태."""

    def __init__(
        self,
        reads: list[Any],
        bals: dict[str, int | None],
        share: bool | dict[str, bool] = True,
        *,
        verified: bool = True,
        account: str = 'edelvise06',
    ) -> None:
        self.reads = list(reads)
        self.bals = dict(bals)
        self.share = share
        self.verified = verified  # 주문내역 읽기가 계정·새로고침을 증명하는가
        self.account = account  # 증명된 로그인 계정
        self.link_calls: list[str] = []
        self.history_reads = 0

    def voucher_orders(self) -> list[str] | None:
        self.history_reads += 1
        v = self.reads.pop(0) if len(self.reads) > 1 else self.reads[0]
        return None if v is None else list(v)

    def voucher_orders_proof(self) -> rec.HistoryRead | None:
        nos = self.voucher_orders()
        if nos is None:
            return None
        return rec.HistoryRead(nos, self.account if self.verified else None, self.verified)

    def balance(self, acc: str) -> int | None:
        return self.bals.get(acc)

    def voucher_link(self, order_no: str) -> r.VoucherLink:
        self.link_calls.append(order_no)
        s = self.share.get(order_no, True) if isinstance(self.share, dict) else self.share
        return r.VoucherLink(GATE, order_no, '상태', s)

    def close_all(self) -> int:
        return 0


class FakeRedeem:
    """redeem_link_once 대역 — 부른 (계정, 주문)을 남기고 성공이면 잔액·등록 장부를 진짜처럼 바꾼다."""

    def __init__(self, ok: bool = True) -> None:
        self.ok = ok
        self.calls: list[tuple[str, str]] = []

    def __call__(self, reg: FakeReg, account: str, order_no: str, *, state_path: Path, notify: Any = None, **kw: Any) -> r.RedeemResult:
        self.calls.append((account, order_no))
        if not self.ok:
            return r.RedeemResult(False, r.R_FAIL, '링크 등록 화면 실패')
        before = int(reg.bals[account])  # type: ignore[arg-type]
        reg.bals[account] = before + 70_000
        r.record(
            state_path,
            {
                'at': NOW.isoformat(timespec='seconds'),
                'via': 'link',
                'phase': r.PHASE_FINAL,
                'account': account,
                'order_no': order_no,
                'submitted': True,
                'result': r.R_REDEEMED,
                'before': before,
                'after': before + 70_000,
            },
        )
        return r.RedeemResult(True, r.R_REDEEMED, 'ok', before=before, after=before + 70_000, submitted=True)


def _run(rid: str, result: str | None = None, **kw: Any) -> dict[str, Any]:
    d: dict[str, Any] = {
        'run_id': rid,
        'started_kst': '2026-12-01T16:58:09+09:00',
        'stage': 'pay',
        'step': 'approving',
        'result': result,
        'order_no': None,
        'baseline': list(HIST),
        'pay_click_kst': CLICK,
        'amount': 70_000,  # 결제 실행 기록의 금액 — 주문내역 후보를 이 실행의 것으로 볼 근거
        'target_account': 'cannonfort',
    }
    d.update(kw)
    return d


def _att(aid: str = 'A1', account: str = 'cannonfort', state: str = rec.A_INTENT, **kw: Any) -> dict[str, Any]:
    d: dict[str, Any] = {
        'attempt_id': aid,
        'slot': '20261201-16',
        'account': account,
        'amount': 70_000,
        'state': state,
        'created_kst': CREATED,
        'updated_kst': CREATED,
        'pid': 999,
        'run_id': None,
        'order_no': None,
    }
    d.update(kw)
    return d


def _red(order_no: str, account: str, before: int = 1_000_000, **kw: Any) -> dict[str, Any]:
    d: dict[str, Any] = {
        'at': '2026-12-01T16:50:00+09:00',
        'via': 'link',
        'phase': r.PHASE_FINAL,
        'account': account,
        'order_no': order_no,
        'submitted': True,
        'result': r.R_REDEEMED,
        'before': before,
        'after': before + 70_000,
    }
    d.update(kw)
    return d


def _intent(order_no: str, account: str, before: int = 1_000_000) -> dict[str, Any]:
    return {
        'at': '2026-12-01T17:00:00+09:00',
        'via': 'link',
        'phase': r.PHASE_INTENT,
        'account': account,
        'order_no': order_no,
        'submitted': False,
        'result': r.R_ATTEMPT,
        'before': before,
    }


class Env:
    def __init__(self, tmp: Path, *, runs: list[dict] | None = None, reds: list[dict] | None = None, atts: list[dict] | None = None) -> None:
        self.buy_path = tmp / 'buy.json'
        self.red_path = tmp / 'redeem.json'
        self.led_path = tmp / 'attempts.json'
        self.progress = tmp / 'progress.jsonl'
        self.buy_path.write_text(json.dumps({'runs': runs or []}, ensure_ascii=False), encoding='utf-8')
        self.red_path.write_text(json.dumps({'redeemed': reds or []}, ensure_ascii=False), encoding='utf-8')
        self.led_path.write_text(json.dumps({'attempts': atts or []}, ensure_ascii=False), encoding='utf-8')

    def runs(self) -> list[dict]:
        return json.loads(self.buy_path.read_text(encoding='utf-8'))['runs']

    def reds(self) -> list[dict]:
        return json.loads(self.red_path.read_text(encoding='utf-8'))['redeemed']

    def atts(self) -> list[dict]:
        return json.loads(self.led_path.read_text(encoding='utf-8'))['attempts']

    def ledger(self, alive: Any = lambda p: False) -> rec.Ledger:
        return rec.Ledger(self.led_path, now=lambda: NOW, pid=lambda: 111, alive=alive)

    def recovery(
        self, reg: FakeReg, fn: FakeRedeem | None = None, alive: Any = lambda p: False, now: datetime = NOW
    ) -> rec.Recovery:
        return rec.Recovery(
            reg=reg,
            ledger=self.ledger(alive),
            notify=Note(),
            buy_state_path=self.buy_path,
            redeem_state_path=self.red_path,
            progress_path=self.progress,
            redeem_link_fn=fn or FakeRedeem(),
            sleep=lambda s: None,
            now=lambda: now,
            pid=lambda: 111,
            alive=alive,
        )


BALS = {'edelvise06': 1_000_000, 'cannonfort': 1_000_000}


# ─── 시도 장부 ───


def test_ledger_begin_writes_before_pay_and_blocks_second_open_attempt(tmp_path: Path):
    env = Env(tmp_path)
    led = env.ledger()
    a = led.begin(account='cannonfort', slot='S1')
    assert a['state'] == rec.A_INTENT and a['account'] == 'cannonfort' and a['attempt_id']
    assert env.atts()[0]['attempt_id'] == a['attempt_id']  # 파일에 이미 있다
    with pytest.raises(rec.LedgerBusy):
        led.begin(account='edelvise06')  # 닫히지 않은 시도가 있으면 새 시도를 못 연다
    led.update(a['attempt_id'], state=rec.A_NOT_PAID)
    b = led.begin(account='edelvise06')
    assert b['attempt_id'] != a['attempt_id']


def test_ledger_preserves_buyer_and_amount_for_recovery(tmp_path: Path):
    ledger = Env(tmp_path).ledger()
    attempt = ledger.begin(account='edelvise06', buyer='buyer-b', amount=500_000)
    assert attempt['buyer'] == 'buyer-b' and attempt['amount'] == 500_000
    assert ledger.get(attempt['attempt_id'])['buyer'] == 'buyer-b'


def test_owned_requires_purchase_amount_and_buyer_to_match_attempt(tmp_path: Path):
    env = Env(tmp_path)
    recovery = env.recovery(FakeReg([HIST], BALS))
    attempt = _att(amount=500_000, buyer='buyer-b')
    run = _run('R1', amount=500_000, buyer='buyer-b', attempt_id='A1')
    window = (datetime.fromisoformat(CREATED), datetime.fromisoformat(CLICK))
    assert recovery._owned(run, attempt, {'runs': []}, {'attempts': []}, window)[0]
    assert not recovery._owned({**run, 'amount': 70_000}, attempt, {'runs': []}, {'attempts': []}, window)[0]
    assert not recovery._owned({**run, 'buyer': 'other'}, attempt, {'runs': []}, {'attempts': []}, window)[0]


def test_attempt_context_must_use_recorded_buyer_and_amount(tmp_path: Path):
    env = Env(tmp_path)
    registrar = r.Registrar(None)
    recovery = env.recovery(registrar)
    assert recovery._set_attempt_context(_att(amount=500_000, buyer='buyer-b'))
    assert registrar.buyer == 'buyer-b' and registrar.amount == 500_000
    assert not recovery._set_attempt_context(_att(amount=55_000, buyer='buyer-b'))
    assert not recovery._set_attempt_context(_att(amount=500_000, buyer=''))


def test_recovery_does_not_accept_wrong_amount_or_buyer(tmp_path: Path):
    env = Env(tmp_path)
    registrar = r.Registrar(None, buyer='buyer-b', amount=500_000)
    recovery = env.recovery(registrar)
    entry = _red(NEW, 'edelvise06', after=1_500_000, amount=500_000, buyer='buyer-b', history_verified=True)
    assert recovery._is_success(entry, NEW, 'edelvise06')
    assert not recovery._is_success({**entry, 'amount': 70_000}, NEW, 'edelvise06')
    assert not recovery._is_success({**entry, 'buyer': 'other'}, NEW, 'edelvise06')


def test_ledger_corrupt_file_is_error_not_empty(tmp_path: Path):
    env = Env(tmp_path)
    env.led_path.write_text('{깨짐', encoding='utf-8')
    with pytest.raises(rec.LogCorrupt):
        env.ledger().begin(account='cannonfort')
    env.led_path.write_text('', encoding='utf-8')
    with pytest.raises(rec.LogCorrupt):
        env.ledger().load()


# ─── 크래시/재시작 → 미결제 재개 ───


def test_restart_proves_not_paid_then_resumes_and_clears_preflight(tmp_path: Path):
    env = Env(tmp_path, runs=[_run('R1', attempt_id='A1', target_account='cannonfort')], atts=[_att('A1')])
    # 재시작 전: 결과 없는 승인 단계 실행이라 preflight 가 막는다
    assert buy.preflight(buy.load_state(env.buy_path), '2026-12-01', force=False)
    reg = FakeReg([HIST], BALS)
    fn = FakeRedeem()
    rep = env.recovery(reg, fn).recover()
    assert rep.ok and fn.calls == [] and not rep.new_registered
    assert env.atts()[0]['state'] == rec.A_NOT_PAID
    assert env.runs()[0]['result'] == buy.R_NOT_PAID
    assert buy.preflight(buy.load_state(env.buy_path), '2026-12-01', force=False) is None
    assert reg.history_reads == 2  # 유효한 주문내역을 두 번 읽었다


def test_no_ledger_legacy_unresolved_run_not_paid_is_cleared(tmp_path: Path):
    env = Env(tmp_path, runs=[_run('R1')])
    rep = env.recovery(FakeReg([HIST], BALS)).recover()
    assert rep.ok
    assert env.runs()[0]['result'] == buy.R_NOT_PAID


# ─── 확정 결제 → 재구매 없이 원래 계정에 한 번만 등록 ───


def test_paid_found_in_history_registers_once_to_original_account(tmp_path: Path):
    env = Env(tmp_path, runs=[_run('R1', attempt_id='A1', target_account='cannonfort')], atts=[_att('A1', 'cannonfort')])
    reg = FakeReg([[NEW, *HIST]], BALS)
    fn = FakeRedeem()
    rep = env.recovery(reg, fn).recover()
    assert rep.ok and fn.calls == [('cannonfort', NEW)]
    assert rep.new_registered == [{'order_no': NEW, 'account': 'cannonfort'}]
    assert reg.bals == {'edelvise06': 1_000_000, 'cannonfort': 1_070_000}
    assert env.atts()[0]['state'] == rec.A_REDEEMED and env.atts()[0]['order_no'] == NEW
    assert env.runs()[0]['result'] == buy.R_PAID and env.runs()[0]['order_no'] == NEW
    # 다시 재시작해도 두 번 등록하지 않는다
    fn2 = FakeRedeem()
    rep2 = env.recovery(FakeReg([[NEW, *HIST]], reg.bals), fn2).recover()
    assert rep2.ok and fn2.calls == [] and not rep2.new_registered


def test_confirmed_paid_run_registers_without_reading_history_or_rebuying(tmp_path: Path):
    run = _run('R1', buy.R_SUCCESS, step='done', order_no=NEW, attempt_id='A1', target_account='cannonfort')
    env = Env(tmp_path, runs=[run], atts=[_att('A1', 'cannonfort', rec.A_PAID, order_no=NEW, run_id='R1')])
    reg = FakeReg([None], BALS)  # 주문내역이 안 읽혀도 이미 결제 확정이면 등록은 진행
    fn = FakeRedeem()
    rep = env.recovery(reg, fn).recover()
    assert rep.ok and fn.calls == [('cannonfort', NEW)] and reg.history_reads == 0


def test_registration_would_exceed_cap_blocks_without_registering(tmp_path: Path):
    run = _run('R1', buy.R_SUCCESS, step='done', order_no=NEW, attempt_id='A1')
    env = Env(tmp_path, runs=[run], atts=[_att('A1', 'cannonfort', rec.A_PAID, order_no=NEW, run_id='R1')])
    fn = FakeRedeem()
    rep = env.recovery(FakeReg([HIST], {'edelvise06': 0, 'cannonfort': 1_960_000}), fn).recover()
    assert not rep.ok and fn.calls == [] and '한도' in rep.reasons[0]


def test_register_failure_blocks_new_payment(tmp_path: Path):
    run = _run('R1', buy.R_SUCCESS, step='done', order_no=NEW, attempt_id='A1')
    env = Env(tmp_path, runs=[run], atts=[_att('A1', 'cannonfort', rec.A_PAID, order_no=NEW, run_id='R1')])
    rep = env.recovery(FakeReg([HIST], BALS), FakeRedeem(ok=False)).recover()
    assert not rep.ok and env.atts()[0]['state'] == rec.A_PAID  # 닫지 않는다


# ─── 이미 등록 → 건너뜀 / 계정 착오 ───


def test_already_registered_is_skipped(tmp_path: Path):
    run = _run('R1', buy.R_SUCCESS, step='done', order_no=NEW, attempt_id='A1')
    env = Env(
        tmp_path,
        runs=[run],
        reds=[_red(NEW, 'cannonfort')],
        atts=[_att('A1', 'cannonfort', rec.A_PAID, order_no=NEW, run_id='R1')],
    )
    fn = FakeRedeem()
    reg = FakeReg([HIST], BALS)
    rep = env.recovery(reg, fn).recover()
    assert rep.ok and fn.calls == [] and not rep.new_registered
    assert env.atts()[0]['state'] == rec.A_REDEEMED


def test_registered_to_other_account_blocks_and_never_re_registers(tmp_path: Path):
    run = _run('R1', buy.R_SUCCESS, step='done', order_no=NEW, attempt_id='A1')
    env = Env(
        tmp_path,
        runs=[run],
        reds=[_red(NEW, 'edelvise06')],  # 대상은 cannonfort 인데 edelvise06 에 등록됨
        atts=[_att('A1', 'cannonfort', rec.A_PAID, order_no=NEW, run_id='R1')],
    )
    fn = FakeRedeem()
    rep = env.recovery(FakeReg([HIST], BALS), fn).recover()
    assert not rep.ok and fn.calls == [] and '다른 계정' in rep.reasons[0]


def test_unknown_target_account_in_ledger_blocks(tmp_path: Path):
    run = _run('R1', buy.R_SUCCESS, step='done', order_no=NEW, attempt_id='A1')
    env = Env(tmp_path, runs=[run], atts=[_att('A1', 'someone_else', rec.A_PAID, order_no=NEW, run_id='R1')])
    fn = FakeRedeem()
    assert not env.recovery(FakeReg([HIST], BALS), fn).recover().ok and fn.calls == []


def test_paid_order_number_equal_to_other_payment_is_not_confirmed(tmp_path: Path):
    other = _run('R0', buy.R_SUCCESS, step='done', order_no=NEW, started_kst='2026-12-01T16:40:00+09:00')
    mine = _run('R1', buy.R_SUCCESS, step='done', order_no=NEW, attempt_id='A1')  # 같은 번호를 또 가짐
    env = Env(tmp_path, runs=[other, mine], reds=[_red(NEW, 'cannonfort')], atts=[_att('A1', 'cannonfort', rec.A_PAID, order_no=NEW, run_id='R1')])
    fn = FakeRedeem()
    rep = env.recovery(FakeReg([HIST], BALS), fn).recover()
    assert not rep.ok and fn.calls == []


# ─── 등록 제출 여부 불명 → 재제출 없이 읽기 증빙 ───


def _unknown_submit_env(tmp_path: Path) -> Env:
    run = _run('R1', buy.R_SUCCESS, step='done', order_no=NEW, attempt_id='A1')
    return Env(
        tmp_path,
        runs=[run],
        reds=[_intent(NEW, 'cannonfort', 1_000_000)],
        atts=[_att('A1', 'cannonfort', rec.A_PAID, order_no=NEW, run_id='R1')],
    )


def test_submit_unknown_balance_plus_link_off_alone_is_never_recorded_as_registered(tmp_path: Path):
    # 잔액 +7만원·링크 공유 꺼짐이 같이 보여도 명시적 등록 결과가 아니면 등록됨으로 기록하지 않는다(재제출도 없다)
    env = _unknown_submit_env(tmp_path)
    reg = FakeReg([HIST], {'edelvise06': 1_000_000, 'cannonfort': 1_070_000}, share=False)
    fn = FakeRedeem()
    before = env.reds()
    rep = env.recovery(reg, fn).recover()
    assert not rep.ok and fn.calls == []
    assert env.reds() == before  # 등록 장부에 아무것도 쓰지 않았다
    assert NEW in r.open_intents({'redeemed': env.reds()})
    assert env.atts()[0]['state'] == rec.A_PAID
    assert reg.balance('cannonfort') == 1_070_000 and reg.link_calls == []  # 잔액·링크는 근거로 읽지도 않는다


def test_submit_unknown_is_rechecked_each_run_and_closes_on_explicit_result(tmp_path: Path):
    env = _unknown_submit_env(tmp_path)
    reg = FakeReg([HIST], BALS, share=False)
    fn = FakeRedeem()
    assert not env.recovery(reg, fn).recover().ok  # 1회차: 명시적 결과 없음 → 보류
    # 2회차 전에 등록 장부에 주문번호·대상 계정이 적힌 최종 '등록됨' 결과가 생기면 그때 닫는다
    r.record(env.red_path, _red(NEW, 'cannonfort', 1_000_000))
    rep = env.recovery(reg, fn).recover()
    assert rep.ok and fn.calls == [] and env.atts()[0]['state'] == rec.A_REDEEMED


def test_explicit_result_without_account_is_not_accepted(tmp_path: Path):
    run = _run('R1', buy.R_SUCCESS, step='done', order_no=NEW, attempt_id='A1')
    noacc = _red(NEW, 'cannonfort')
    noacc.pop('account')
    env = Env(tmp_path, runs=[run], reds=[noacc], atts=[_att('A1', 'cannonfort', rec.A_PAID, order_no=NEW, run_id='R1')])
    fn = FakeRedeem()
    rep = env.recovery(FakeReg([HIST], BALS, share=False), fn).recover()
    assert not rep.ok and fn.calls == []
    assert env.atts()[0]['state'] == rec.A_PAID


@pytest.mark.parametrize(
    ('bal', 'share'),
    [(1_000_000, True), (1_070_000, True), (1_000_000, False), (1_050_000, False), (None, False), (1_070_000, False)],
)
def test_submit_unknown_without_full_evidence_blocks_and_never_resubmits(tmp_path: Path, bal: int | None, share: bool):
    env = _unknown_submit_env(tmp_path)
    fn = FakeRedeem()
    rep = env.recovery(FakeReg([HIST], {'edelvise06': 1_000_000, 'cannonfort': bal}, share=share), fn).recover()
    assert not rep.ok and fn.calls == []
    assert NEW in r.open_intents({'redeemed': env.reds()})  # 의도는 열린 채 — 다음 예약이 다시 본다
    assert env.atts()[0]['state'] == rec.A_PAID


def test_mismatch_entry_is_also_verified_by_evidence_not_resubmitted(tmp_path: Path):
    run = _run('R1', buy.R_SUCCESS, step='done', order_no=NEW, attempt_id='A1')
    mism = _red(NEW, 'cannonfort', result=r.R_MISMATCH, after=1_000_000)  # 눌렀지만 잔액이 늦게 반영
    env = Env(tmp_path, runs=[run], reds=[mism], atts=[_att('A1', 'cannonfort', rec.A_PAID, order_no=NEW, run_id='R1')])
    fn = FakeRedeem()
    rep = env.recovery(FakeReg([HIST], {'cannonfort': 1_070_000, 'edelvise06': 0}, share=False), fn).recover()
    assert not rep.ok and fn.calls == []  # 눌렀지만 결과가 '잔액 불일치' — 잔액이 늦게 맞아 보여도 등록됨으로 기록하지 않는다
    assert not any(e.get('source') == 'recovery_evidence' for e in env.reds())


# ─── 불명은 다음 예약에서 재조회(막고, 상태는 그대로) ───


def _blocked_env(tmp_path: Path) -> Env:
    return Env(tmp_path, runs=[_run('R1', attempt_id='A1')], atts=[_att('A1')])


@pytest.mark.parametrize(
    'reads',
    [
        [None],  # 조회 실패
        [[]],  # 빈 일반 페이지(로그인만 되고 목록이 안 그려짐)
        [[NEW, '202612011658000001']],  # 목록이 창 시작까지 안 덮임(잘림)
        [[OLD_C, NEW, OLD_A]],  # 최신순 아님
        [['202612011659300009', NEW, *HIST]],  # 후보 2개
        [[*HIST], [NEW, *HIST]],  # 읽을 때마다 후보가 달라짐
        [['쓰레기', *HIST]],  # 주문번호 꼴 아님
        [['202612021200000001', *HIST]],  # 미래 시각
    ],
)
def test_untrustworthy_history_never_authorizes(tmp_path: Path, reads: list[Any]):
    env = _blocked_env(tmp_path)
    fn = FakeRedeem()
    rep = env.recovery(FakeReg(reads, BALS), fn).recover()
    assert not rep.ok and fn.calls == []
    assert env.atts()[0]['state'] == rec.A_INTENT  # 닫지 않는다 → 다음 예약에 다시 본다
    assert env.runs()[0]['result'] is None
    assert buy.preflight(buy.load_state(env.buy_path), '2026-12-01', force=False)  # 새 결제 여전히 막힘


def test_second_read_failure_blocks(tmp_path: Path):
    env = _blocked_env(tmp_path)
    assert not env.recovery(FakeReg([HIST, None], BALS)).recover().ok


def test_known_other_payment_in_window_is_not_mistaken_as_this_attempt(tmp_path: Path):
    other = _run('R0', buy.R_SUCCESS, step='done', order_no=NEW, started_kst='2026-12-01T16:59:00+09:00', pay_click_kst='2026-12-01T16:59:02+09:00')
    env = Env(
        tmp_path,
        runs=[other, _run('R1', attempt_id='A1')],
        reds=[_red(NEW, 'edelvise06')],
        atts=[_att('A1')],
    )
    fn = FakeRedeem()
    rep = env.recovery(FakeReg([[NEW, *HIST]], BALS), fn).recover()
    assert rep.ok and fn.calls == []  # NEW 는 다른 결제(이미 등록됨)라 이 시도의 후보가 아니다 → 미결제 입증
    assert env.atts()[0]['state'] == rec.A_NOT_PAID


def test_order_outside_window_is_not_a_candidate(tmp_path: Path):
    env = _blocked_env(tmp_path)
    late = '202612011800000001'  # 결제하기 + 45분보다 한참 뒤(다른 일)
    rep = env.recovery(FakeReg([[late, *HIST]], BALS)).recover()
    assert rep.ok and env.atts()[0]['state'] == rec.A_NOT_PAID


# ─── 로그 손상·누락은 허가가 아니다 ───


@pytest.mark.parametrize('which', ['buy', 'redeem', 'ledger'])
@pytest.mark.parametrize('content', ['{깨짐', '', '[]', '{"runs": 3}'])
def test_corrupt_logs_block(tmp_path: Path, which: str, content: str):
    env = _blocked_env(tmp_path)
    path = {'buy': env.buy_path, 'redeem': env.red_path, 'ledger': env.led_path}[which]
    path.write_text(content, encoding='utf-8')
    reg = FakeReg([HIST], BALS)
    fn = FakeRedeem()
    rep = env.recovery(reg, fn).recover()
    assert not rep.ok and fn.calls == [] and reg.history_reads == 0


def test_corrupt_buy_state_is_preserved_not_silently_erased(tmp_path: Path):
    p = tmp_path / 'state.json'
    p.write_text('{깨짐', encoding='utf-8')
    buy.save_run(p, {'run_id': 'X', 'stage': 'pay'})
    saved = list(tmp_path.glob('state.corrupt-*.json'))
    assert len(saved) == 1 and saved[0].read_text(encoding='utf-8') == '{깨짐'


def test_missing_logs_with_no_history_is_clean_start(tmp_path: Path):
    rep = rec.Recovery(
        reg=FakeReg([HIST], BALS),
        ledger=rec.Ledger(tmp_path / 'a.json', now=lambda: NOW, pid=lambda: 1, alive=lambda p: False),
        buy_state_path=tmp_path / 'b.json',
        redeem_state_path=tmp_path / 'c.json',
        sleep=lambda s: None,
        now=lambda: NOW,
    ).recover()
    assert rep.ok and not rep.actions


# ─── 날짜 경계 ───


def test_unknown_payment_from_yesterday_is_not_buried_by_date_change(tmp_path: Path):
    run = _run(
        'R1',
        attempt_id='A1',
        target_account='edelvise06',
        started_kst='2026-11-30T23:58:00+09:00',
        pay_click_kst='2026-11-30T23:59:50+09:00',
    )
    env = Env(
        tmp_path,
        runs=[run],
        atts=[_att('A1', 'edelvise06', created_kst='2026-11-30T23:58:00+09:00', updated_kst='2026-11-30T23:58:00+09:00')],
    )
    midnight = '202612010000300001'  # 자정 넘어 결제됨(주문번호 날짜가 하루 뒤)
    fn = FakeRedeem()
    reg = FakeReg([[midnight, OLD_C]], BALS)
    rep = env.recovery(reg, fn).recover()
    assert rep.ok and fn.calls == [('edelvise06', midnight)]
    assert env.atts()[0]['state'] == rec.A_REDEEMED


# ─── 동시 실행 ───


def test_other_live_process_attempt_blocks(tmp_path: Path):
    env = Env(tmp_path, runs=[_run('R1', attempt_id='A1')], atts=[_att('A1', pid=4242)])
    reg = FakeReg([HIST], BALS)
    rep = env.recovery(reg, alive=lambda p: p == 4242).recover()
    assert not rep.ok and reg.history_reads == 0 and '진행 중' in rep.reasons[0]


def test_lock_held_by_live_process_blocks_second_recovery(tmp_path: Path):
    env = _blocked_env(tmp_path)
    env.led_path.with_suffix('.json.lock').write_text('4242', encoding='utf-8')
    reg = FakeReg([HIST], BALS)
    rep = env.recovery(reg, alive=lambda p: p == 4242).recover()
    assert not rep.ok and reg.history_reads == 0


def test_stale_lock_of_dead_process_is_taken_over(tmp_path: Path):
    env = _blocked_env(tmp_path)
    env.led_path.with_suffix('.json.lock').write_text('4242', encoding='utf-8')
    assert env.recovery(FakeReg([HIST], BALS), alive=lambda p: False).recover().ok


# ─── 이전 배포에서 남은 미확정(대상 계정 없음) ───


def _legacy_env(tmp_path: Path) -> Env:
    # 마지막으로 확인된 잔액: edelvise06 1,960,000 · cannonfort 1,860,000
    reds = [_red(OLD_A, 'edelvise06', 1_890_000, after=1_960_000), _red(OLD_B, 'cannonfort', 1_790_000, after=1_860_000)]
    return Env(tmp_path, runs=[_run('R1')], reds=reds)


def test_legacy_target_never_inferred_from_balance_change_and_link_off(tmp_path: Path):
    # 한 계정만 +7만원이고 링크 공유가 꺼져 있어도, 명시적 등록 기록(주문번호·대상 계정)이 없으면 추측해 기록하지 않는다
    env = _legacy_env(tmp_path)
    reg = FakeReg([[NEW, *HIST]], {'edelvise06': 1_960_000, 'cannonfort': 1_930_000}, share=False)
    fn = FakeRedeem()
    before = env.reds()
    rep = env.recovery(reg, fn).recover()
    assert not rep.ok and fn.calls == []
    assert env.reds() == before and not any(e.get('order_no') == NEW for e in env.reds())
    assert env.runs()[0]['result'] == buy.R_PAID and env.runs()[0]['order_no'] == NEW  # 결제됨 자체는 입증됐다
    # 다음 회차에도 같은 보류(매 회 재조회)
    assert not env.recovery(FakeReg([[NEW, *HIST]], reg.bals, share=False), FakeRedeem()).recover().ok


def test_legacy_target_accepted_only_by_explicit_registration_record(tmp_path: Path):
    # 결제됨이 기록된 실행 + 주문번호·대상 계정이 적힌 명시적 등록 결과 → 통과
    run = _run('R1', buy.R_SUCCESS, step='done', order_no=NEW)
    env = Env(tmp_path, runs=[run], reds=[_red(NEW, 'cannonfort', 1_860_000)])
    fn = FakeRedeem()
    rep = env.recovery(FakeReg([HIST], BALS, share=False), fn).recover()
    assert rep.ok and fn.calls == []


def test_unresolved_run_with_orphan_registered_order_in_window_is_held_not_called_not_paid(tmp_path: Path):
    # 결제 실행 기록 없이 등록 장부에만 있는 주문이 창 안에 있다 — '미결제'로 덮어 새로 사지 않고 보류
    env = Env(tmp_path, runs=[_run('R1')], reds=[_red(NEW, 'cannonfort', 1_860_000)])
    rep = env.recovery(FakeReg([[NEW, *HIST]], BALS, share=False), FakeRedeem()).recover()
    assert not rep.ok and env.runs()[0]['result'] is None


@pytest.mark.parametrize(
    ('bals', 'share'),
    [
        ({'edelvise06': 1_960_000, 'cannonfort': 1_860_000}, False),  # 아무도 안 늘었다
        ({'edelvise06': 2_030_000, 'cannonfort': 1_930_000}, False),  # 둘 다 +7만원 — 가릴 수 없다
        ({'edelvise06': 1_960_000, 'cannonfort': 1_930_000}, True),  # 링크가 아직 살아 있다
        ({'edelvise06': 1_960_000, 'cannonfort': 1_940_000}, False),  # 증가분이 7만원이 아니다
        ({'edelvise06': 1_960_000, 'cannonfort': None}, False),  # 잔액을 못 읽음
    ],
)
def test_legacy_target_not_guessed_when_evidence_is_ambiguous(tmp_path: Path, bals: dict, share: bool):
    env = _legacy_env(tmp_path)
    fn = FakeRedeem()
    rep = env.recovery(FakeReg([[NEW, *HIST]], bals, share=share), fn).recover()
    assert not rep.ok and fn.calls == []
    assert not any(e.get('order_no') == NEW for e in env.reds())  # 아무 계정에도 등록 기록을 만들지 않았다


def test_legacy_old_paid_run_without_registration_blocks_next_day(tmp_path: Path):
    # 어제 결제됐고 등록 기록이 없다 — 날짜가 넘어가도 '오늘 기록 아님'으로 묻히지 않는다
    old = _run('R0', buy.R_SUCCESS, step='done', order_no=OLD_C, started_kst='2026-11-30T16:46:00+09:00')
    env = Env(tmp_path, runs=[old])
    fn = FakeRedeem()
    rep = env.recovery(FakeReg([HIST], BALS, share=True), fn).recover()
    assert not rep.ok and fn.calls == []


# ─── 등록 장부: 누르기 전 의도 기록 ───


class LinkReg:
    """redeem_link_once 가 부르는 Registrar 대역."""

    def __init__(self, bals: list[int | None], state_path: Path, *, clicked: bool = True, crash: bool = False) -> None:
        self.bals = list(bals)
        self.state_path = state_path
        self.clicked = clicked
        self.crash = crash
        self.intent_seen_at_click: bool | None = None

    def voucher_link(self, order_no: str) -> r.VoucherLink:
        return r.VoucherLink(GATE, order_no, '', True)

    def balance(self, account: str) -> int | None:
        return self.bals.pop(0) if len(self.bals) > 1 else self.bals[0]

    def submit_link(self, link: r.VoucherLink, account: str) -> dict[str, Any]:
        self.intent_seen_at_click = NEW in r.open_intents(r.load_state(self.state_path))
        if self.crash:
            raise _Crash  # 프로세스가 눌렀을 수 있는 시점에 죽음
        return {'ok': self.clicked, 'clicked': self.clicked, 'last4': 'ABCD', 'history_verified': self.clicked, 'msg': ''}

    def close_all(self) -> int:
        return 0


class _Crash(BaseException):
    pass


def test_redeem_writes_intent_before_click_and_closes_it_after(tmp_path: Path):
    st = tmp_path / 'st.json'
    reg = LinkReg([1_000_000, 1_070_000], st)
    res = r.redeem_link_once(reg, 'cannonfort', NEW, state_path=st, sleep=lambda s: None)  # type: ignore[arg-type]
    assert res.ok and reg.intent_seen_at_click is True  # 누를 때 의도가 이미 장부에 있었다
    state = r.load_state(st)
    assert r.open_intents(state) == {}
    assert state['redeemed'][-1]['phase'] == r.PHASE_FINAL and state['redeemed'][-1]['submitted'] is True


def test_redeem_crash_after_click_leaves_open_intent_and_blocks_resubmit(tmp_path: Path):
    st = tmp_path / 'st.json'
    with pytest.raises(_Crash):
        r.redeem_link_once(LinkReg([1_000_000], st, crash=True), 'cannonfort', NEW, state_path=st, sleep=lambda s: None)  # type: ignore[arg-type]
    state = r.load_state(st)
    assert NEW in r.open_intents(state) and NEW in r.orders_from_state(state)
    again = LinkReg([1_000_000, 1_070_000], st)
    res = r.redeem_link_once(again, 'cannonfort', NEW, state_path=st, sleep=lambda s: None)  # type: ignore[arg-type]
    assert not res.ok and '이미 등록' in res.reason and again.intent_seen_at_click is None  # 다시 누르지 않았다


def test_redeem_not_clicked_discards_intent_so_retry_is_allowed(tmp_path: Path):
    st = tmp_path / 'st.json'
    res = r.redeem_link_once(LinkReg([1_000_000], st, clicked=False), 'cannonfort', NEW, state_path=st, sleep=lambda s: None)  # type: ignore[arg-type]
    assert not res.ok and not res.submitted
    assert r.load_state(st) == {'redeemed': []}


def test_redeem_intent_write_failure_means_no_click(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    st = tmp_path / 'st.json'
    reg = LinkReg([1_000_000], st)

    def boom(*a: Any, **k: Any) -> None:
        raise OSError('disk full')

    monkeypatch.setattr(r, 'record', boom)
    res = r.redeem_link_once(reg, 'cannonfort', NEW, state_path=st, sleep=lambda s: None)  # type: ignore[arg-type]
    assert not res.ok and reg.intent_seen_at_click is None


# ─── Filler 연결(실제 진입점의 흐름) ───


def _filler(env: Env, reg: FakeReg, pay: Any, fn: FakeRedeem, max_count: int = 5, **kw: Any) -> f.Filler:
    recovery = env.recovery(reg, fn)
    fl = f.Filler(
        reg=reg,
        phone=None,
        notify=Note(),
        accounts=list(reg.bals),
        max_count=max_count,
        pay=pay,
        redeem_link_fn=fn,
        state_path=env.red_path,
        live_balance=True,
        send_via='link',
        progress_path=env.progress,
        sleep=lambda s: None,
        ledger=recovery.ledger,
        recovery=recovery,
        **kw,
    )
    return fl


def test_filler_recovers_before_first_pay_and_records_attempt_before_pay(tmp_path: Path):
    env = Env(tmp_path, runs=[_run('R1', attempt_id='A0')], atts=[_att('A0')])  # 지난 회차 중단분
    reg = FakeReg([HIST], {'edelvise06': 1_930_000})
    fn = FakeRedeem()
    seen: list[dict] = []
    box: dict[str, f.Filler] = {}

    def pay(force: bool) -> dict:
        att = box['fl'].current_attempt
        assert att is not None  # 결제하기 전에 시도가 정해져 있다
        on_disk = [a for a in env.atts() if a['attempt_id'] == att['attempt_id']]
        assert on_disk and on_disk[0]['state'] == rec.A_INTENT and on_disk[0]['account'] == 'edelvise06'
        seen.append(att)
        # 이 pay 실행도 시도와 같은 id 로 buy 상태에 남는다고 가정
        return {'result': buy.R_SUCCESS, 'order_no': NEW2, 'run_id': 'R2'}

    fl = _filler(env, reg, pay, fn)
    box['fl'] = fl
    out = fl.run()
    assert out['result'] == '완료' and len(seen) == 1
    assert env.atts()[0]['state'] == rec.A_NOT_PAID  # 지난 회차는 미결제 입증으로 닫힘
    assert env.atts()[1]['state'] == rec.A_REDEEMED and env.atts()[1]['order_no'] == NEW2
    assert fn.calls == [('edelvise06', NEW2)]


def test_filler_does_not_pay_when_recovery_cannot_prove(tmp_path: Path):
    env = Env(tmp_path, runs=[_run('R1', attempt_id='A0')], atts=[_att('A0')])
    paid: list[bool] = []
    fl = _filler(env, FakeReg([[]], {'edelvise06': 1_930_000}), lambda force: paid.append(force) or {}, FakeRedeem())  # type: ignore[arg-type,func-returns-value]
    out = fl.run()
    assert out['result'] == '중단' and not paid and '재시작 복구' in out['reason']


def test_filler_registers_recovered_payment_and_counts_it_against_cap(tmp_path: Path):
    env = Env(tmp_path, runs=[_run('R1', attempt_id='A0', target_account='edelvise06')], atts=[_att('A0', 'edelvise06')])
    reg = FakeReg([[NEW, *HIST]], {'edelvise06': 1_860_000})
    fn = FakeRedeem()
    paid: list[bool] = []
    fl = _filler(env, reg, lambda force: paid.append(force) or {}, fn, max_count=1)  # type: ignore[arg-type,func-returns-value]
    out = fl.run()
    # 복구로 등록한 1장이 결제 장수 상한(1)을 채웠다 → 새로 결제하지 않고 예산 소진으로 끝난다
    assert fn.calls == [('edelvise06', NEW)] and not paid
    assert out['stop_kind'] == f.LIVE_BUDGET and out['paid'] == 1 and out['orders'] == [NEW]


def test_filler_new_pay_after_recovered_one_when_cap_allows(tmp_path: Path):
    env = Env(tmp_path, runs=[_run('R1', attempt_id='A0', target_account='edelvise06')], atts=[_att('A0', 'edelvise06')])
    reg = FakeReg([[NEW, *HIST]], {'edelvise06': 1_860_000})
    fn = FakeRedeem()

    def pay(force: bool) -> dict:
        return {'result': buy.R_SUCCESS, 'order_no': NEW2, 'run_id': 'R2'}

    out = _filler(env, reg, pay, fn, max_count=2).run()
    assert fn.calls == [('edelvise06', NEW), ('edelvise06', NEW2)]
    assert out['result'] == '완료' and out['paid'] == 2 and reg.bals['edelvise06'] == 2_000_000


def test_filler_strictly_rechecks_pay_not_paid_and_catches_hidden_payment(tmp_path: Path):
    env = Env(tmp_path)
    reg = FakeReg([[NEW, *HIST]], {'edelvise06': 1_930_000})
    fn = FakeRedeem()
    box: dict[str, f.Filler] = {}

    def pay(force: bool) -> dict:
        att = box['fl'].current_attempt
        assert att is not None
        run = _run('R2', buy.R_NOT_PAID, step='done', attempt_id=att['attempt_id'], target_account='edelvise06')
        env.buy_path.write_text(json.dumps({'runs': [run]}, ensure_ascii=False), encoding='utf-8')
        # pay 는 약한 판정으로 '안됨'이라 했지만 실제로는 결제된 건(주문내역에 새 주문)
        return {'result': buy.R_NOT_PAID, 'order_no': None, 'run_id': 'R2'}

    fl = _filler(env, reg, pay, fn)
    box['fl'] = fl
    out = fl.run()
    assert fn.calls == [('edelvise06', NEW)] and out['paid'] == 1


def test_filler_pay_not_paid_with_empty_history_page_stops_instead_of_continuing(tmp_path: Path):
    env = Env(tmp_path)
    reg = FakeReg([[]], {'edelvise06': 1_930_000})  # 빈 일반 페이지
    box: dict[str, f.Filler] = {}
    calls: list[int] = []

    def pay(force: bool) -> dict:
        calls.append(1)
        att = box['fl'].current_attempt
        assert att is not None
        run = _run('R2', buy.R_NOT_PAID, step='done', attempt_id=att['attempt_id'])
        env.buy_path.write_text(json.dumps({'runs': [run]}, ensure_ascii=False), encoding='utf-8')
        return {'result': buy.R_NOT_PAID, 'order_no': None, 'run_id': 'R2'}

    fl = _filler(env, reg, pay, FakeRedeem())
    box['fl'] = fl
    out = fl.run()
    assert out['result'] == '중단' and calls == [1]  # 미결제로 단정하고 다음 장으로 넘어가지 않는다
    assert env.atts()[-1]['state'] == rec.A_INTENT  # 닫히지 않음 → 다음 예약 복구가 이어서 본다


def test_filler_structural_not_paid_closes_attempt_and_new_attempt_can_start(tmp_path: Path):
    env = Env(tmp_path)
    reg = FakeReg([HIST], {'edelvise06': 1_930_000})
    fn = FakeRedeem()
    pays = [
        {'result': buy.R_ABORT, 'order_no': None, 'last_step': 'checkout', 'run_id': 'R1'},  # 승인 전 중단 = 구조적 미결제
        {'result': buy.R_SUCCESS, 'order_no': NEW2, 'run_id': 'R2'},
    ]
    out = _filler(env, reg, lambda force: pays.pop(0), fn).run()
    assert out['result'] == '완료'
    assert [a['state'] for a in env.atts()] == [rec.A_NOT_PAID, rec.A_REDEEMED]


def test_filler_stops_if_attempt_cannot_be_recorded(tmp_path: Path):
    env = Env(tmp_path)
    env.led_path.write_text('{깨짐', encoding='utf-8')
    paid: list[bool] = []
    fl = _filler(env, FakeReg([HIST], {'edelvise06': 1_930_000}), lambda force: paid.append(force) or {}, FakeRedeem())  # type: ignore[arg-type,func-returns-value]
    out = fl.run()
    assert out['result'] == '중단' and not paid


def test_filler_without_recovery_keeps_old_behavior(tmp_path: Path):
    env = Env(tmp_path)
    reg = FakeReg([HIST], {'edelvise06': 1_930_000})
    fn = FakeRedeem()
    fl = f.Filler(
        reg=reg,
        phone=None,
        notify=Note(),
        accounts=['edelvise06'],
        max_count=3,
        pay=lambda force: {'result': buy.R_SUCCESS, 'order_no': NEW2},
        redeem_link_fn=fn,
        state_path=env.red_path,
        live_balance=True,
        send_via='link',
        progress_path=env.progress,
        sleep=lambda s: None,
    )
    assert fl.run()['result'] == '완료' and fn.calls == [('edelvise06', NEW2)]
    assert env.atts() == []  # 장부를 쓰지 않는다


# ─── 실제 진입점(main/run_pay) 연결 ───


def _fake_buy_main(calls: list[list[str]]):  # type: ignore[no-untyped-def]
    def fake(argv: list[str]) -> int:
        calls.append(list(argv))
        print(json.dumps({'result': '결제완료', 'order_no': NEW}, ensure_ascii=False))
        return 0

    return fake


def test_run_pay_passes_attempt_identity_to_buy(monkeypatch: pytest.MonkeyPatch):
    calls: list[list[str]] = []
    monkeypatch.setattr(buy, 'main', _fake_buy_main(calls))
    f.run_pay(False, 'link', attempt={'attempt_id': 'A9', 'account': 'cannonfort', 'slot': 'S9'})
    assert calls[-1][-6:] == ['--attempt-id', 'A9', '--target-account', 'cannonfort', '--attempt-slot', 'S9']
    f.run_pay(False, 'link')
    assert '--attempt-id' not in calls[-1]


def _launch(monkeypatch: pytest.MonkeyPatch, argv: list[str]) -> dict[str, Any]:
    from samba_agent.ops import musinsa_hold, ssg_gift_accept

    seen: dict[str, Any] = {}

    @contextlib.contextmanager
    def fake_session(slack: bool):  # type: ignore[no-untyped-def]
        yield object(), Note()

    class FakeFiller:
        def __init__(self, **kw: Any) -> None:
            seen.update(kw)
            self.paid = 0
            self.orders: list[str] = []
            self.switch_to = None

        def run(self) -> dict:
            return {'result': '완료'}

    monkeypatch.setenv(buy.ENV_RECIPIENT_NAME, '테스트')
    monkeypatch.setattr(r, 'window_session', fake_session)
    monkeypatch.setattr(f, 'Filler', FakeFiller)
    monkeypatch.setattr(f, 'phone_campaign', lambda *a, **k: contextlib.nullcontext())
    monkeypatch.setattr(musinsa_hold, 'hold', lambda *a, **k: contextlib.nullcontext())
    monkeypatch.setattr(musinsa_hold, 'wait_harness_idle', lambda *a, **k: None)
    monkeypatch.setattr(ssg_gift_accept, 'pay_phone', lambda: 'TEST')
    assert f.main(argv) == 0
    return seen


def test_main_slot_first_verify_live_link_wires_ledger_and_recovery(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    kw = _launch(monkeypatch, ['--slot-first-verify', '--live-balance', '--max-count', '3', '--send-via', 'link'])
    assert isinstance(kw['ledger'], rec.Ledger) and isinstance(kw['recovery'], rec.Recovery)
    assert kw['recovery'].ledger is kw['ledger'] and kw['slot_first_check'] is not None
    capsys.readouterr()


@pytest.mark.parametrize(
    'argv',
    [
        ['--live-balance', '--max-count', '3', '--send-via', 'link'],  # 예약 옵션 없음
        ['--slot-first-verify', '--send-via', 'link'],  # live 아님
    ],
)
def test_main_without_slot_live_link_has_no_recovery(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], argv: list[str]):
    kw = _launch(monkeypatch, argv)
    assert kw['ledger'] is None and kw['recovery'] is None
    capsys.readouterr()


def test_normal_path_already_succeeded_today_unaffected(tmp_path: Path):
    """정상 경로: 오늘 이미 성공·등록까지 끝난 기록만 있으면 복구는 아무것도 하지 않고 통과, 첫 장 force 점검도 그대로."""
    run = _run('R1', buy.R_SUCCESS, step='done', order_no=OLD_A, started_kst='2026-12-01T16:54:00+09:00', pay_click_kst='2026-12-01T16:54:05+09:00')
    env = Env(tmp_path, runs=[run], reds=[_red(OLD_A, 'edelvise06')], atts=[_att('A0', 'edelvise06', rec.A_REDEEMED, order_no=OLD_A, run_id='R1')])
    reg = FakeReg([None], BALS)
    fn = FakeRedeem()
    rep = env.recovery(reg, fn).recover()
    assert rep.ok and fn.calls == [] and reg.history_reads == 0
    ok, _ = f.verify_slot_first_force(buy.load_state(env.buy_path), r.load_state(env.red_path), '2026-12-01')
    assert ok


# ─── 회차 표시(8시간: 00·08·16 KST) ───


@pytest.mark.parametrize(
    ('hhmm', 'expected'),
    [
        ('00:00', '20261130-23'),  # 09시 전은 전날 23시 회차
        ('08:59', '20261130-23'),
        ('09:00', '20261201-09'),
        ('17:59', '20261201-09'),
        ('18:00', '20261201-18'),
        ('22:59', '20261201-18'),
        ('23:00', '20261201-23'),
        ('23:59', '20261201-23'),
    ],
)
def test_slot_id_manual_rounds_down_to_previous_scheduled_slot(monkeypatch: pytest.MonkeyPatch, hhmm: str, expected: str):
    monkeypatch.delenv(rec.SLOT_ENV, raising=False)
    h, m = (int(x) for x in hhmm.split(':'))
    assert rec.slot_id(datetime(2026, 12, 1, h, m, tzinfo=KST)) == expected


def test_slot_id_uses_valid_cron_env_and_keeps_display_format(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(rec.SLOT_ENV, '2026120109')
    assert rec.slot_id(datetime(2026, 12, 1, 23, 0, tzinfo=KST)) == '20261201-09'


@pytest.mark.parametrize('valid', ['2026120109', '2026120118', '2026120123'])
def test_slot_id_accepts_each_valid_cron_env(monkeypatch: pytest.MonkeyPatch, valid: str):
    monkeypatch.setenv(rec.SLOT_ENV, valid)
    assert rec.slot_id(datetime(2026, 12, 1, 3, 0, tzinfo=KST)) == f'{valid[:8]}-{valid[8:]}'


@pytest.mark.parametrize(
    'bad',
    [
        '', '2026023000', '2026-12-01', '202612010', '20261201000', 'abcdefghij', '2026023009',  # 형식·날짜 오류
        '2026120100', '2026120102', '2026120108', '2026120114', '2026120116', '2026120120',  # 옛 00·02·08·14·16·20시 회차
    ],
)
def test_slot_id_ignores_invalid_cron_env(monkeypatch: pytest.MonkeyPatch, bad: str):
    monkeypatch.setenv(rec.SLOT_ENV, bad)
    assert rec.slot_id(datetime(2026, 12, 1, 19, 0, tzinfo=KST)) == '20261201-18'


def test_ledger_begin_records_cron_slot_by_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(rec.SLOT_ENV, '2026120118')
    assert Env(tmp_path).ledger().begin(account='cannonfort')['slot'] == '20261201-18'


@pytest.mark.parametrize('old', ['20261201-07', '20261201-15', '20261201-00', '20261201-02', '20261201-08', '20261201-14', '20261201-16', '20261201-20'])
def test_old_ledger_slot_labels_are_preserved(tmp_path: Path, old: str):
    """옛 회차 표기는 begin 에 명시하면 그대로 장부에 남고, 새 회차 규칙으로 바뀌지 않는다."""
    led = Env(tmp_path).ledger()
    assert led.begin(account='cannonfort', slot=old)['slot'] == old
    assert led.attempts()[-1]['slot'] == old  # 파일에서 다시 읽어도 원문 그대로


# ─── 살아 있는 PID 잠금은 나이가 많아도 뺏지 않는다 ───


def _age_lock(lock: Path) -> None:
    import os

    old = lock.stat().st_mtime - 10 * rec.LOCK_STALE_S
    os.utime(lock, (old, old))


def test_old_lock_of_live_process_is_never_taken_over(tmp_path: Path):
    env = _blocked_env(tmp_path)
    lock = env.led_path.with_suffix('.json.lock')
    lock.write_text('4242', encoding='utf-8')
    _age_lock(lock)
    reg = FakeReg([HIST], BALS)
    rep = env.recovery(reg, alive=lambda p: p == 4242).recover()
    assert not rep.ok and reg.history_reads == 0
    assert lock.read_text(encoding='utf-8') == '4242'  # 그대로 남아 있다


def test_old_lock_of_dead_process_is_taken_over(tmp_path: Path):
    env = _blocked_env(tmp_path)
    lock = env.led_path.with_suffix('.json.lock')
    lock.write_text('4242', encoding='utf-8')
    _age_lock(lock)
    assert env.recovery(FakeReg([HIST], BALS), alive=lambda p: False).recover().ok


# ─── 미결제 입증 조건: 창 경과·검증된 계정·새로고침 ───


@pytest.mark.parametrize('evidence', [
    {'reason': '비밀번호 입력 뒤 폰 거절 — [결제 완료] 6회에도 완료 화면 없음'},
    {'reason': '폰 승인 ok 뒤 주문 완료 화면 안 보임', 'phone_pin_entered': True},
])
def test_high_value_pin_entered_without_order_remains_unresolved(tmp_path: Path, evidence: dict):
    run = _run('R1', buy.R_NOT_PAID, attempt_id='A1', amount=300_000,
               **evidence)
    env = Env(tmp_path, runs=[run], atts=[_att('A1', amount=300_000)])
    verdict = env.recovery(FakeReg([HIST], BALS)).assess_attempt('A1')
    assert verdict.kind == rec.V_UNKNOWN
    assert env.atts()[0]['state'] == rec.A_INTENT


def test_not_paid_not_proven_before_pay_window_has_passed(tmp_path: Path):
    env = _blocked_env(tmp_path)
    early = datetime(2026, 12, 1, 17, 18, 13, tzinfo=KST)  # 결제하기 후 20분 — 창(45분) 안
    rep = env.recovery(FakeReg([HIST], BALS), now=early).recover()
    assert not rep.ok and env.atts()[0]['state'] == rec.A_INTENT and env.runs()[0]['result'] is None
    assert '창' in rep.reasons[0]
    # 같은 증거라도 창이 지나면 입증된다
    assert env.recovery(FakeReg([HIST], BALS), now=NOW).recover().ok
    assert env.atts()[0]['state'] == rec.A_NOT_PAID


@pytest.mark.parametrize('kw', [{'verified': False}, {'account': 'cannonfort'}])
def test_not_paid_requires_verified_buyer_account_and_fresh_read(tmp_path: Path, kw: dict[str, Any]):
    env = _blocked_env(tmp_path)
    rep = env.recovery(FakeReg([HIST], BALS, **kw)).recover()
    assert not rep.ok and env.atts()[0]['state'] == rec.A_INTENT and env.runs()[0]['result'] is None


def test_plain_order_list_without_account_proof_never_proves_not_paid(tmp_path: Path):
    class PlainReg(FakeReg):
        voucher_orders_proof = None  # type: ignore[assignment]  # 계정·새로고침 증명을 못 하는 예전 Registrar

    env = _blocked_env(tmp_path)
    assert not env.recovery(PlainReg([HIST], BALS)).recover().ok
    assert env.atts()[0]['state'] == rec.A_INTENT


def test_unverified_single_candidate_is_not_taken_as_paid(tmp_path: Path):
    env = Env(tmp_path, runs=[_run('R1', attempt_id='A1')], atts=[_att('A1')])
    fn = FakeRedeem()
    rep = env.recovery(FakeReg([[NEW, *HIST]], BALS, verified=False), fn).recover()
    assert not rep.ok and fn.calls == []


# ─── 후보 1개라는 이유만으로 다른 주문을 가로채지 않는다 ───


@pytest.mark.parametrize(
    'case',
    [
        'no_run',  # 이 시도의 결제 실행 기록이 없음
        'other_attempt_id',  # 실행 기록의 attempt_id 가 다름
        'no_amount',  # 금액 근거 없음
        'wrong_amount',
        'other_target',  # 대상 계정이 다름
        'no_click',  # 결제하기 시각 없음
        'no_baseline',  # 기준 목록 없음
        'run_id_mismatch',  # 시도 장부 run_id 와 다름
        'overlapping_attempt',  # 창이 겹치는 다른 미확정 시도
        'overlapping_run',  # 창이 겹치는 다른 미확정 결제 실행
    ],
)
def test_single_candidate_without_ownership_evidence_is_held(tmp_path: Path, case: str):
    run_kw: dict[str, Any] = {'attempt_id': 'A1'}
    att_kw: dict[str, Any] = {}
    runs: list[dict[str, Any]] = []
    atts: list[dict[str, Any]] = []
    if case == 'other_attempt_id':
        run_kw['attempt_id'] = 'A9'
    elif case == 'no_amount':
        run_kw['amount'] = None
    elif case == 'wrong_amount':
        run_kw['amount'] = 50_000
    elif case == 'other_target':
        run_kw['target_account'] = 'edelvise06'
    elif case == 'no_click':
        run_kw['pay_click_kst'] = None
    elif case == 'no_baseline':
        run_kw['baseline'] = None
    elif case == 'run_id_mismatch':
        att_kw['run_id'] = 'RX'
    elif case == 'overlapping_attempt':
        atts.append(_att('A2', 'edelvise06', created_kst='2026-12-01T17:10:00+09:00'))
    elif case == 'overlapping_run':
        runs.append(_run('R2', started_kst='2026-12-01T17:10:00+09:00', pay_click_kst='2026-12-01T17:10:05+09:00'))
    if case != 'no_run':
        runs.insert(0, _run('R1', **run_kw))
    env = Env(tmp_path, runs=runs, atts=[_att('A1', **att_kw), *atts])
    fn = FakeRedeem()
    rep = env.recovery(FakeReg([[NEW, *HIST]], BALS), fn).recover()
    assert not rep.ok and fn.calls == []
    assert env.atts()[0]['state'] == rec.A_INTENT and not any(e.get('order_no') == NEW for e in env.reds())
    assert all(x.get('order_no') != NEW for x in env.runs())
