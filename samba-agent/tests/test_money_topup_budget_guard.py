"""채우기(Filler, 잔액 실시간) + 예약 장부 어댑터 — 가짜 결제·실제 임시 장부로 재시작·한도·중복·재시도 금지 확인.

실제 결제·네트워크·폰 호출은 없다. 장부는 tmp_path 의 SQLite 파일.
"""

import sqlite3
from pathlib import Path

import pytest

from samba_agent.ops import money_topup_budget_guard as g
from samba_agent.ops import money_topup_fill as f
from samba_agent.ops import money_voucher_buy as buy
from samba_agent.ops import money_voucher_redeem as r
from samba_agent.ops import voucher_reservation_budget as b

ACC = 'edelvise06'


# ─── 가짜 ───


class Reg:
    def __init__(self, bals: dict) -> None:
        self.bals = dict(bals)

    def balance(self, acc: str):  # type: ignore[no-untyped-def]
        return self.bals.get(acc)


class Note:
    def __init__(self) -> None:
        self.posts: list[str] = []

    def post(self, text: str) -> bool:
        self.posts.append(text)
        return True


class World:
    """결제·등록 콜백(가짜). 결제는 정해진 결과를 차례로 돌려주고, 부른 횟수를 센다."""

    def __init__(self, reg: Reg, pays: list, redeems: list | None = None, ledger=None) -> None:  # type: ignore[no-untyped-def]
        self.reg = reg
        self.pays = list(pays)
        self.redeems = list(redeems or [])
        self.ledger = ledger
        self.pay_calls = 0
        self.redeem_calls: list[str] = []
        self.status_at_redeem: list[str] = []
        self.slept: list[float] = []

    def pay(self, force: bool) -> dict:
        self.pay_calls += 1
        item = self.pays.pop(0)
        if isinstance(item, BaseException):
            raise item
        return dict(item)

    def redeem_link(self, reg, acc, order_no, **kw):  # type: ignore[no-untyped-def]
        self.redeem_calls.append(order_no)
        if self.ledger is not None:
            # 등록을 부르는 순간 이 주문의 예약이 이미 charged 인지(결제를 등록 전에 셌는지)
            self.status_at_redeem.append(sorted({x.status for x in self.ledger.list_reservations()})[-1])
        kind = self.redeems.pop(0) if self.redeems else 'ok'
        before = reg.bals[acc]
        if kind == 'ok':
            reg.bals[acc] = before + 70_000
            return r.RedeemResult(True, r.R_REDEEMED, 'ok', before=before, after=before + 70_000, submitted=True)
        return r.RedeemResult(False, r.R_FAIL, '등록 실패', before=before, after=before)

    def redeem_contact(self, reg, phone, acc, used, **kw):  # type: ignore[no-untyped-def]
        raise AssertionError('링크 방식 테스트에서 연락처 등록을 부르면 안 됨')


def _paid(i: int) -> dict:
    return {'result': buy.R_SUCCESS, 'order_no': f'20261201100000000{i}'}


NOT_PAID = {'result': buy.R_NOT_PAID, 'order_no': None, 'reason': '폰 승인 실패 후 사람 입력 시간 만료'}
UNKNOWN = {'result': buy.R_UNKNOWN, 'order_no': None, 'reason': '승인 화면에서 끊김'}


def _ids(prefix: str = 'att'):  # type: ignore[no-untyped-def]
    n = iter(range(1, 10_000))
    return lambda: f'{prefix}-{next(n):04d}-guard'


def _run(
    tmp_path: Path,
    bals: dict,
    pays: list,
    redeems: list | None = None,
    *,
    max_count: int = 10,
    rejudge=None,  # type: ignore[no-untyped-def]
    prefix: str = 'att',
    ledger_cls=b.VoucherReservationLedger,
) -> tuple:  # type: ignore[no-untyped-def]
    """새 프로세스처럼 장부·어댑터·Filler 를 새로 만들어(같은 장부 파일) 한 번 돌릴 준비를 한다."""
    ledger = ledger_cls(tmp_path / 'ledger.sqlite')
    reg = Reg(bals)
    w = World(reg, pays, redeems, ledger)
    fl = f.Filler(
        reg=reg,
        phone=None,
        notify=Note(),
        accounts=list(bals),
        max_count=max_count,
        pay=w.pay,
        send_via='link',
        redeem_fn=w.redeem_contact,
        redeem_link_fn=w.redeem_link,
        rejudge=rejudge,
        state_path=tmp_path / 'st.json',
        progress_path=tmp_path / 'progress.jsonl',
        sleep=w.slept.append,
        live_balance=True,
    )
    guard = g.guard_filler(fl, ledger, new_attempt_id=_ids(prefix))
    return fl, w, guard, ledger


def _statuses(ledger: b.VoucherReservationLedger) -> list[str]:
    return [x.status for x in ledger.list_reservations()]


# ─── 정상 흐름 ───


def test_paid_is_charged_before_redeem_then_redeemed(tmp_path: Path):
    fl, w, guard, ledger = _run(tmp_path, {ACC: 1_860_000}, [_paid(1), _paid(2)])
    out = fl.run()
    assert out['result'] == '완료' and out['stop_kind'] == f.LIVE_GOAL and out['paid'] == 2
    assert w.pay_calls == 2
    # 등록을 부를 때 장부는 이미 charged(결제를 등록 전에 셈)
    assert w.status_at_redeem == [b.STATUS_CHARGED, b.STATUS_CHARGED]
    assert _statuses(ledger) == [b.STATUS_CHARGED, b.STATUS_CHARGED]
    assert ledger.counted_total() == 140_000
    assert [a['phase'] for a in guard.attempts()] == [g.PH_REDEEMED, g.PH_REDEEMED]
    assert [a['order_no'] for a in guard.attempts()] == [_paid(1)['order_no'], _paid(2)['order_no']]
    assert guard.unresolved() == []


def test_not_paid_stays_counted_but_does_not_block(tmp_path: Path):
    fl, w, guard, ledger = _run(tmp_path, {ACC: 1_930_000}, [NOT_PAID, _paid(1)])
    out = fl.run()
    assert out['result'] == '완료' and w.pay_calls == 2
    # 미결제 시도의 예약은 자동으로 풀지 않는다(pending 그대로 한도에 남음)
    assert _statuses(ledger) == [b.STATUS_PENDING, b.STATUS_CHARGED]
    assert ledger.counted_total() == 140_000
    assert [a['phase'] for a in guard.attempts()] == [g.PH_NOT_PAID, g.PH_REDEEMED]


# ─── 확인불가: 절대 풀지 않음·재시도 없음 ───


def test_unknown_is_never_released_and_not_retried_across_restart(tmp_path: Path):
    fl, w, guard, ledger = _run(tmp_path, {ACC: 1_000_000}, [UNKNOWN, _paid(1)])
    out = fl.run()
    assert out['result'] == '중단' and w.pay_calls == 1 and w.redeem_calls == []
    assert _statuses(ledger) == [b.STATUS_UNKNOWN] and ledger.counted_total() == 70_000

    # 재시작: 같은 장부 파일, 새 프로세스 — 결제 콜백을 부르지 않고 막는다
    fl2, w2, guard2, ledger2 = _run(tmp_path, {ACC: 1_000_000}, [_paid(1)], prefix='run2')
    out2 = fl2.run()
    assert out2['result'] == '중단' and '미해결' in out2['reason']
    assert w2.pay_calls == 0
    assert _statuses(ledger2) == [b.STATUS_UNKNOWN] and ledger2.counted_total() == 70_000
    assert [a['phase'] for a in guard2.unresolved()] == [g.PH_UNKNOWN]


def test_pay_callback_exception_becomes_unknown_without_retry(tmp_path: Path):
    fl, w, guard, ledger = _run(tmp_path, {ACC: 1_000_000}, [RuntimeError('bridge down'), _paid(1)])
    out = fl.run()
    assert out['result'] == '중단' and w.pay_calls == 1
    assert _statuses(ledger) == [b.STATUS_UNKNOWN]
    assert guard.attempts()[0]['phase'] == g.PH_UNKNOWN


def test_unknown_rejudged_paid_is_charged_before_redeem(tmp_path: Path):
    no = _paid(7)['order_no']
    fl, w, guard, ledger = _run(
        tmp_path, {ACC: 1_930_000}, [UNKNOWN], rejudge=lambda ps: (buy.R_PAID, no)
    )
    out = fl.run()
    assert out['result'] == '완료' and w.pay_calls == 1 and w.redeem_calls == [no]
    assert w.status_at_redeem == [b.STATUS_CHARGED]
    assert guard.attempts()[0]['phase'] == g.PH_REDEEMED


def test_unknown_rejudged_not_paid_keeps_unknown_counted(tmp_path: Path):
    fl, w, guard, ledger = _run(
        tmp_path, {ACC: 1_930_000}, [UNKNOWN, _paid(1)], rejudge=lambda ps: (buy.R_NOT_PAID, None)
    )
    out = fl.run()
    assert out['result'] == '완료' and w.pay_calls == 2
    # 재판정이 미결제여도 장부 unknown 은 그대로(풀지 않음) — 다음 시도는 진행
    assert _statuses(ledger) == [b.STATUS_UNKNOWN, b.STATUS_CHARGED]
    assert ledger.counted_total() == 140_000
    assert [a['phase'] for a in guard.attempts()] == [g.PH_NOT_PAID, g.PH_REDEEMED]


# ─── 재시작: 결제 중 죽음·등록 실패 ───


def test_crash_during_pay_blocks_until_human_void(tmp_path: Path):
    fl, w, guard, ledger = _run(tmp_path, {ACC: 1_930_000}, [KeyboardInterrupt()])
    with pytest.raises(KeyboardInterrupt):
        fl.run()
    assert w.pay_calls == 1
    assert _statuses(ledger) == [b.STATUS_PENDING]
    assert guard.attempts()[0]['phase'] == g.PH_RESERVED

    fl2, w2, guard2, ledger2 = _run(tmp_path, {ACC: 1_930_000}, [_paid(1)], prefix='run2')
    out2 = fl2.run()
    assert out2['result'] == '중단' and w2.pay_calls == 0
    assert ledger2.counted_total() == 70_000

    # 사람이 결제 안 됨을 확인하고 장부에서 void → 다음 실행은 진행
    rid = guard2.attempts()[0]['reservation_id']
    ledger2.void(rid, '사람 확인: 주문내역에 없음')
    fl3, w3, guard3, ledger3 = _run(tmp_path, {ACC: 1_930_000}, [_paid(1)], prefix='run3')
    out3 = fl3.run()
    assert out3['result'] == '완료' and w3.pay_calls == 1
    assert [a['phase'] for a in guard3.attempts()] == [g.PH_VOIDED, g.PH_REDEEMED]
    assert ledger3.counted_total() == 70_000


def test_redeem_failure_blocks_next_run_until_acknowledged(tmp_path: Path):
    fl, w, guard, ledger = _run(tmp_path, {ACC: 1_860_000}, [_paid(1)], ['fail'])
    out = fl.run()
    assert out['result'] == '중단' and w.pay_calls == 1
    assert _statuses(ledger) == [b.STATUS_CHARGED]
    assert guard.attempts()[0]['phase'] == g.PH_REDEEM_UNCONFIRMED

    fl2, w2, guard2, _ = _run(tmp_path, {ACC: 1_860_000}, [_paid(2)], prefix='run2')
    assert fl2.run()['result'] == '중단' and w2.pay_calls == 0

    with pytest.raises(ValueError):
        guard2.acknowledge(guard2.attempts()[0]['attempt_id'], '  ')
    guard2.acknowledge(guard2.attempts()[0]['attempt_id'], '등록 화면에서 직접 등록 확인')

    fl3, w3, guard3, ledger3 = _run(tmp_path, {ACC: 1_930_000}, [_paid(2)], prefix='run3')
    assert fl3.run()['result'] == '완료' and w3.pay_calls == 1
    # 사람 확인으로 풀어도 결제된 예약은 한도에 계속 남는다
    assert ledger3.counted_total() == 140_000


@pytest.mark.parametrize('after_reserve', [False, True])
def test_crash_around_reserve_is_reconciled_without_paying(tmp_path: Path, after_reserve: bool):
    class Crashy(b.VoucherReservationLedger):
        def reserve(self, attempt_id, amount_krw=b.UNIT_KRW):  # type: ignore[no-untyped-def]
            if after_reserve:
                super().reserve(attempt_id, amount_krw)
            raise KeyboardInterrupt

    fl, w, guard, _ = _run(tmp_path, {ACC: 1_930_000}, [_paid(1)], ledger_cls=Crashy)
    with pytest.raises(KeyboardInterrupt):
        fl.run()
    assert w.pay_calls == 0 and guard.attempts()[0]['phase'] == g.PH_RESERVING

    # 재시작 정리: 결제 콜백 전이었으니 막지 않는다. 예약이 남았으면 한도에 그대로
    fl2, w2, guard2, ledger2 = _run(tmp_path, {ACC: 1_930_000}, [_paid(1)], prefix='run2')
    first = guard2.attempts()[0]['phase']
    assert first == (g.PH_ORPHAN if after_reserve else g.PH_ABANDONED)
    assert fl2.run()['result'] == '완료' and w2.pay_calls == 1
    assert ledger2.counted_total() == (140_000 if after_reserve else 70_000)


# ─── 한도 ───


def test_cap_refuses_reservation_before_paying(tmp_path: Path):
    pre = b.VoucherReservationLedger(tmp_path / 'ledger.sqlite')
    for i in range(56):  # 3,920,000원
        pre.reserve(f'prefill-{i:04d}-other')
    fl, w, guard, ledger = _run(tmp_path, {ACC: 1_000_000}, [_paid(1), _paid(2), _paid(3)])
    out = fl.run()
    # 1장(3,990,000원)까지만 결제, 2장째는 예약 거절 → 결제 콜백 안 부름
    assert out['result'] == '중단' and '한도' in out['reason']
    assert w.pay_calls == 1 and out['paid'] == 1
    assert ledger.counted_total() == 3_990_000 <= b.CAP_KRW
    assert [a['phase'] for a in guard.attempts()] == [g.PH_REDEEMED, g.PH_CAP_REFUSED]
    assert guard.unresolved() == []

    # 재시작해도 한도는 그대로 — 결제 없음
    fl2, w2, _, ledger2 = _run(tmp_path, {ACC: 1_070_000}, [_paid(2)], prefix='run2')
    assert fl2.run()['result'] == '중단' and w2.pay_calls == 0
    assert ledger2.counted_total() == 3_990_000


# ─── 중복 ───


def test_duplicate_order_is_not_redeemed_and_blocks(tmp_path: Path):
    fl, w, guard, ledger = _run(tmp_path, {ACC: 1_000_000}, [_paid(1), _paid(1), _paid(2)])
    out = fl.run()
    assert out['result'] == '중단' and w.pay_calls == 2
    assert w.redeem_calls == [_paid(1)['order_no']]  # 두 번째 같은 주문은 등록 안 함
    assert _statuses(ledger) == [b.STATUS_CHARGED, b.STATUS_UNKNOWN]
    assert ledger.counted_total() == 140_000
    assert [a['phase'] for a in guard.attempts()] == [g.PH_REDEEMED, g.PH_DUPLICATE]

    fl2, w2, _, _ = _run(tmp_path, {ACC: 1_070_000}, [_paid(2)], prefix='run2')
    assert fl2.run()['result'] == '중단' and w2.pay_calls == 0


def test_duplicate_found_by_rejudge_is_not_redeemed(tmp_path: Path):
    dup = _paid(1)['order_no']
    fl, w, guard, ledger = _run(
        tmp_path, {ACC: 1_000_000}, [_paid(1), UNKNOWN], rejudge=lambda ps: (buy.R_PAID, dup)
    )
    out = fl.run()
    assert out['result'] == '중단' and w.pay_calls == 2 and w.redeem_calls == [dup]
    assert _statuses(ledger) == [b.STATUS_CHARGED, b.STATUS_UNKNOWN]
    assert guard.attempts()[1]['phase'] == g.PH_DUPLICATE


# ─── 묶음·연결 ───


def test_binding_broken_fails_closed_on_restart(tmp_path: Path):
    fl, _, guard, ledger = _run(tmp_path, {ACC: 1_930_000}, [UNKNOWN])
    fl.run()
    rid = guard.attempts()[0]['reservation_id']
    conn = sqlite3.connect(ledger.db_path)
    try:
        conn.execute('DELETE FROM voucher_reservations WHERE reservation_id = ?', (rid,))
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(g.LedgerBindingError):
        g.GuardedPayment(b.VoucherReservationLedger(tmp_path / 'ledger.sqlite'))


def test_redeem_refused_without_matching_paid_attempt(tmp_path: Path):
    fl, w, guard, _ = _run(tmp_path, {ACC: 1_930_000}, [])
    res = guard.redeem_link(fl.reg, ACC, _paid(1)['order_no'])
    assert not res.ok and w.redeem_calls == []


def test_attach_once_and_keeps_missing_rejudge(tmp_path: Path):
    fl, _, guard, _ = _run(tmp_path, {ACC: 1_930_000}, [])
    assert fl.rejudge is None and fl.pay == guard.pay
    with pytest.raises(g.GuardError):
        guard.attach(fl)


def test_operational_cli_does_not_import_guard():
    src = Path(f.__file__).read_text(encoding='utf-8')
    assert 'money_topup_budget_guard' not in src and 'voucher_reservation_budget' not in src
