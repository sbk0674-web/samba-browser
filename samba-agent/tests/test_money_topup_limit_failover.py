"""무신사머니 채우기 — 예약 복구(Recovery)가 켜진 회차의 승인한도 초과 폰 전환(실제 Recovery·Ledger·PhoneSwitch, 가짜 장부·Registrar)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from samba_agent.ops import money_pay_phone as pp
from samba_agent.ops import money_topup_fill as f
from samba_agent.ops import money_voucher_buy as buy
from samba_agent.ops import money_voucher_recovery as rec

KST = timezone(timedelta(hours=9))
NOW = datetime(2026, 12, 1, 17, 0, 0, tzinfo=KST)  # 승인 창(~17:43) 안
CREATED = '2026-12-01T16:58:09+09:00'
CLICK = '2026-12-01T16:58:13+09:00'
HIST = ['202612011654100006', '202612011650340010', '202611301646590002']
NEW = '202612011659050003'
PRIMARY, RESERVE = 'SER-PRIMARY-1111', 'SER-RESERVE-2222'
LIMIT = '카드 승인한도 초과로 거절되었습니다'


class Note:
    def __init__(self) -> None:
        self.posts: list[str] = []

    def post(self, text: str) -> bool:
        self.posts.append(text)
        return True


class Reg:
    def __init__(self, reads: list[Any], *, account: str = 'edelvise06', fresh: bool = True) -> None:
        self.reads, self.account, self.fresh = list(reads), account, fresh
        self.bals = {'edelvise06': 1_930_000}

    def balance(self, acc: str) -> int:
        return self.bals[acc]

    def voucher_orders_proof(self) -> rec.HistoryRead:
        v = self.reads.pop(0) if len(self.reads) > 1 else self.reads[0]
        return rec.HistoryRead(None if v is None else list(v), self.account, self.fresh)


def _build(  # type: ignore[no-untyped-def]
    tmp: Path,
    reads: list[Any],
    *,
    ps_extra: dict[str, Any] | None = None,
    reg_kw: dict[str, Any] | None = None,
    run_extra: dict[str, Any] | None = None,
):
    buy_path, red_path, led_path = tmp / 'buy.json', tmp / 'red.json', tmp / 'att.json'
    buy_path.write_text(json.dumps({'runs': []}), encoding='utf-8')
    red_path.write_text(json.dumps({'redeemed': []}), encoding='utf-8')
    led_path.write_text(json.dumps({'attempts': []}), encoding='utf-8')
    ledger = rec.Ledger(
        led_path, now=lambda: datetime(2026, 12, 1, 16, 58, 9, tzinfo=KST), pid=lambda: 1, alive=lambda p: False
    )
    reg = Reg(reads, **(reg_kw or {}))
    recovery = rec.Recovery(
        reg=reg,
        ledger=ledger,
        notify=Note(),
        buy_state_path=buy_path,
        redeem_state_path=red_path,
        progress_path=tmp / 'p.jsonl',
        sleep=lambda s: None,
        now=lambda: NOW,
        pid=lambda: 1,
        alive=lambda p: False,
    )
    sw = pp.PhoneSwitch(current=PRIMARY, fallback=RESERVE, reserve=RESERVE, probe=lambda s: (pp.H_OK, 'ok'))
    pays: list[bool] = []
    holder: dict[str, f.Filler] = {}

    def pay(force: bool) -> dict[str, Any]:
        att = holder['f'].current_attempt
        assert att is not None
        pays.append(force)
        run = {
            'run_id': 'R1',
            'stage': 'pay',
            'started_kst': CREATED,
            'result': buy.R_NOT_PAID,
            'order_no': None,
            'baseline': list(HIST),
            'pay_click_kst': CLICK,
            'amount': 70_000,
            'attempt_id': att['attempt_id'],
            'target_account': att['account'],
            **(run_extra or {}),
        }
        buy_path.write_text(json.dumps({'runs': [run]}), encoding='utf-8')
        return {
            'result': buy.R_NOT_PAID,
            'order_no': None,
            'run_id': 'R1',
            'reason': '승인 실패',
            'phone_serial': sw.current,
            'phone_refused': True,
            'phone_detail': LIMIT,
            **(ps_extra or {}),
        }

    fl = f.Filler(
        reg=reg,
        phone=None,
        notify=Note(),
        accounts=['edelvise06'],
        max_count=3,
        pay=pay,
        send_via='link',
        live_balance=True,
        ledger=ledger,
        recovery=recovery,
        phone_switch=sw,
        progress_path=tmp / 'prog.jsonl',
        state_path=tmp / 'st.json',
        sleep=lambda s: None,
    )
    holder['f'] = fl
    return fl, sw, ledger, pays


def test_limit_decline_switches_same_slot_with_verified_unchanged_history(tmp_path: Path):
    fl, sw, ledger, pays = _build(tmp_path, [HIST])
    out = fl.run()
    assert out['stop_kind'] == f.LIVE_SWITCH and fl.switch_to == RESERVE and not fl.stopped
    assert ledger.attempts()[0]['state'] == rec.A_NOT_PAID and len(pays) == 1
    assert sw.switched is False  # 확정은 바깥(main)이 commit 할 때


def test_after_one_switch_same_decline_on_reserve_stops_without_second_switch(tmp_path: Path):
    fl, sw, _ledger, pays = _build(tmp_path, [HIST])
    fl.run()
    sw.commit()
    out = fl.run()  # 임성희폰에서도 같은 거절 — 이미 한 번 전환했으니 더 못 옮긴다
    assert out['result'] == '중단' and fl.switch_to is None and len(pays) == 2


@pytest.mark.parametrize(
    'reads,reg_kw,ps_extra,run_extra',
    [
        ([[NEW, *HIST]], None, None, None),  # 새 주문 있음(결제됐을 수 있음)
        ([[]], None, None, None),  # 빈 내역
        ([HIST[:1]], None, None, None),  # 창 시작까지 안 덮임(불완전)
        ([HIST], {'account': 'cannonfort'}, None, None),  # 다른 계정
        ([HIST], {'fresh': False}, None, None),  # 새로고침 미검증
        ([HIST, None], None, None, None),  # 두 번째 읽기 실패
        ([HIST, [NEW, *HIST]], None, None, None),  # 두 번째 읽기에 새 주문
        ([HIST], None, {'phone_serial': RESERVE}, None),  # 다른 폰 귀속
        ([HIST], None, {'phone_refused': False}, None),  # 거절 응답 아님
        ([HIST], None, {'phone_detail': '가맹점 구매한도 초과'}, None),  # 카드 한도 아님
        ([HIST], None, {'run_id': 'OTHER'}, None),  # 다른 실행
        ([HIST], None, None, {'attempt_id': 'OTHER'}),  # 시도 상관관계 없음
        ([HIST], None, None, {'target_account': 'cannonfort'}),  # 대상 계정 불일치
        ([HIST], None, None, {'baseline': None}),  # 기준 목록 없음
    ],
)
def test_unproven_stays_unknown_and_does_not_switch(tmp_path: Path, reads, reg_kw, ps_extra, run_extra):  # type: ignore[no-untyped-def]
    fl, _sw, ledger, _p = _build(tmp_path, reads, ps_extra=ps_extra, reg_kw=reg_kw, run_extra=run_extra)
    out = fl.run()
    assert fl.switch_to is None and fl.stopped, out
    assert ledger.attempts()[0]['state'] != rec.A_NOT_PAID


@pytest.mark.parametrize('reads', [[[NEW, *HIST]], [HIST, [NEW, *HIST]]])
def test_decline_vs_new_order_conflict_holds_and_survives_restart(tmp_path: Path, reads):  # type: ignore[no-untyped-def]
    fl, _sw, ledger, _p = _build(tmp_path, reads)
    fl.run()
    att = ledger.attempts()[0]
    assert att['state'] not in (rec.A_PAID, rec.A_NOT_PAID) and att.get('order_no') is None
    assert att['decline_evidence']['kind'] == 'limit'  # 시도 기록에 보존
    # 재시작·다음 회차 — 새 Recovery 가 같은 장부를 읽어도 후보 1개로 결제 인정하지 않는다(Reg 에 voucher_link 없음)
    again = rec.Recovery(
        reg=Reg([[NEW, *HIST]]),
        ledger=ledger,
        buy_state_path=tmp_path / 'buy.json',
        redeem_state_path=tmp_path / 'red.json',
        sleep=lambda s: None,
        now=lambda: NOW,
    )
    v = again.assess_attempt(att['attempt_id'])
    assert v.kind == rec.V_UNKNOWN
    assert ledger.attempts()[0]['state'] not in (rec.A_PAID, rec.A_NOT_PAID)


def test_ordinary_unknown_without_decline_waits_for_window(tmp_path: Path):
    fl, _sw, ledger, _p = _build(
        tmp_path, [HIST], ps_extra={'phone_refused': False, 'phone_detail': '', 'reason': '승인 미확인'}
    )
    fl.run()
    assert fl.switch_to is None and fl.stopped and ledger.attempts()[0]['state'] == rec.A_INTENT
