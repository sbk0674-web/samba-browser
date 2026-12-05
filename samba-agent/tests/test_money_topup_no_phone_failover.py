"""무신사머니 채우기 — 승인 시작 전 '요청 폰 연결 안 됨'(refused: no-phone) 때의 임성희 1회 전환.

두 층을 시험한다.
1) money_voucher_buy.Runner — 정확한 원문 응답·시리얼 일치·진행 흔적 없음일 때만 사람 입력 대기 없이 결제창을 닫고 판정
2) money_topup_fill.Filler — 결제창 종료·시도/실행/계정 일치·새로고침 주문내역 두 번 동일을 입증한 신규 시도만 전환
(가짜 브릿지·장부·Registrar — 실결제·실기기·슬랙 없음)
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from samba_agent.ops import money_pay_phone as pp
from samba_agent.ops import money_topup_fill as f
from samba_agent.ops import money_voucher_buy as m
from samba_agent.ops import money_voucher_recovery as rec

KST = timezone(timedelta(hours=9))
PRIMARY, RESERVE = 'SER-PRIMARY-1111', 'SER-RESERVE-2222'
NO_PHONE = f'refused: no-phone (phone {PRIMARY} not connected)'


# ───────────────────────── 순수 판별 ─────────────────────────


@pytest.mark.parametrize(
    'reply,serial,want',
    [
        (NO_PHONE, PRIMARY, True),
        (f'  {NO_PHONE}\n', PRIMARY, True),
        (NO_PHONE, RESERVE, False),  # 요청 시리얼과 다름
        (NO_PHONE, None, False),
        (f'refused: no-phone (phone {PRIMARY} busy)', PRIMARY, False),
        (f'refused: no-phone (phone {PRIMARY} not responding)', PRIMARY, False),
        (f'refused: no-phone (phone {PRIMARY} not connected) then PIN entered', PRIMARY, False),
        (f'refused: auth-failed (phone {PRIMARY} not connected)', PRIMARY, False),
        ('refused: no-phone', PRIMARY, False),
        (f'ok: no-phone (phone {PRIMARY} not connected)', PRIMARY, False),
        ('', PRIMARY, False),
    ],
)
def test_no_phone_not_connected_exact_only(reply: str, serial: str | None, want: bool):
    assert pp.no_phone_not_connected(reply, serial) is want
    assert m.no_phone_not_connected(reply, serial) is want


# ───────────────────────── buy.Runner ─────────────────────────


class _Res:
    def __init__(self, result: str, steps: list | None = None) -> None:
        self.result = result
        self.steps = steps or []


class Bridge:
    """폰 승인은 지정한 응답, 결제창(popup)은 close_tab 뒤 사라진다(stuck=True 면 안 사라짐)."""

    def __init__(self, reply: str, steps: list | None = None, stuck: bool = False, nos: list | None = None) -> None:
        self.reply, self.steps, self.stuck = reply, steps or [], stuck
        self.nos = nos or []
        self.popup_open = True
        self.approvals = 0

    def call(self, name: str, **kw: object) -> _Res:
        if name == 'phone_approve_payment':
            self.approvals += 1
            return _Res(self.reply, self.steps)
        if name == 'list_tabs':
            tabs = [{'id': 't1', 'kind': 'tab'}]
            if self.popup_open:
                tabs.append({'id': 'p1', 'kind': 'popup'})
            return _Res(json.dumps(tabs))
        if name == 'close_tab':
            if kw.get('id') == 'p1' and not self.stuck:
                self.popup_open = False
            return _Res('ok')
        if name == 'phone_get_screen':
            return _Res('screen')
        code = str(kw.get('code') or '')
        if code == m._LOTTECARD_CODE_JS:
            return _Res('{"code": "1234567", "left": "09:30"}')
        if 'order-detail' in code:
            return _Res(json.dumps({'ok': True, 'nos': self.nos}))
        return _Res('{}')


class Note(m.Notifier):
    def __init__(self) -> None:
        super().__init__(False, None)
        self.posts: list[str] = []
        self.unmasked: list[str] = []

    def post(self, text: str) -> bool:  # type: ignore[override]
        self.posts.append(text)
        return True

    def post_unmasked(self, text: str) -> bool:  # type: ignore[override]
        self.unmasked.append(text)
        return True


def _runner(tmp_path: Path, b: Bridge, recover: bool = True) -> tuple[m.Runner, Note]:
    run = m._new_run('pay')
    run['pay_click_kst'] = run['started_kst']
    note = Note()
    r = m.Runner(
        b,  # type: ignore[arg-type]
        'pay',
        'link',
        1,
        note,
        tmp_path / 'state.json',
        run,
        sleep=lambda s: None,
        no_phone_recover=recover,
    )
    return r, note


@pytest.fixture(autouse=True)
def _phone_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('SAMBA_PAY_PHONE', PRIMARY)
    monkeypatch.setenv('SAMBA_PAY_PHONE_EXPLICIT', '1')
    monkeypatch.setattr(m.time, 'sleep', lambda s: None)


def _since() -> datetime:
    return datetime.now(KST) - timedelta(minutes=1)


def test_buy_exact_no_phone_closes_window_without_human_wait(tmp_path: Path):
    b = Bridge(NO_PHONE)
    r, note = _runner(tmp_path, b)
    assert r.pay_lottecard([], _since()) == m.R_NOT_PAID
    assert b.popup_open is False and b.approvals == 1
    assert note.unmasked == []  # 사람 재승인 숫자코드를 올리지 않는다
    assert r.summary['no_phone_not_connected'] is True and r.summary['no_phone_serial'] == PRIMARY
    assert r.summary['phone_serial'] == PRIMARY and r.summary['phone_refused'] is True
    st = m.load_state(tmp_path / 'state.json')['runs'][-1]
    assert st['no_phone_serial'] == PRIMARY and st['no_phone_kind'] == 'not_connected' and st['step'] == 'done'


@pytest.mark.parametrize(
    'reply,steps',
    [
        (f'refused: no-phone (phone {PRIMARY} busy)', []),
        (f'refused: no-phone (phone {RESERVE} not connected)', []),  # 요청 시리얼과 다름
        (NO_PHONE + ' extra', []),
        (NO_PHONE, [('결제창 숫자코드 입력', True)]),  # 승인 진행 흔적
        (NO_PHONE, [('결제 비밀번호 입력(6자리)', True)]),  # PIN 진행
    ],
)
def test_buy_other_refusals_keep_human_wait(tmp_path: Path, reply: str, steps: list):
    b = Bridge(reply, steps)
    r, note = _runner(tmp_path, b)
    waited: list[str] = []
    r.wait_done = lambda s: waited.append(str(r.run['step']))  # type: ignore[method-assign]
    r.press_done_after_pin = lambda *a, **k: m.R_UNKNOWN  # type: ignore[method-assign]
    r.pay_lottecard([], _since())
    assert 'no_phone_not_connected' not in r.summary
    pin = m.pin_entered(steps)
    assert (len(note.unmasked) == 0) == pin  # PIN 이 없으면 기존처럼 숫자코드+대기
    if not pin:
        assert waited[:1] == ['waiting_human']


def test_buy_flag_off_keeps_old_behavior(tmp_path: Path):
    b = Bridge(NO_PHONE)
    r, note = _runner(tmp_path, b, recover=False)
    waited: list[str] = []
    r.wait_done = lambda s: waited.append(str(r.run['step']))  # type: ignore[method-assign]
    r.pay_lottecard([], _since())
    assert len(note.unmasked) == 1 and waited[:1] == ['waiting_human']
    assert 'no_phone_not_connected' not in r.summary


def test_buy_window_not_closed_falls_back_to_old_flow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    b = Bridge(NO_PHONE, stuck=True)
    r, note = _runner(tmp_path, b)
    monkeypatch.setattr(m, 'POPUP_CLOSE_WAIT_S', 0.0)
    r.wait_popups_closed = lambda timeout_s=0.0: False  # type: ignore[method-assign]
    waited: list[str] = []
    r.wait_done = lambda s: waited.append(str(r.run['step']))  # type: ignore[method-assign]
    r.pay_lottecard([], _since())
    assert 'no_phone_not_connected' not in r.summary and 'no_phone_serial' not in r.summary
    assert r.run.get('no_phone_serial') is None
    assert len(note.unmasked) == 1 and waited[:1] == ['waiting_human']


# ───────────────────────── Filler 통합 ─────────────────────────

NOW = datetime(2026, 12, 2, 14, 40, 0, tzinfo=KST)  # 승인 창 안
CREATED = '2026-12-02T14:36:09+09:00'
CLICK = '2026-12-02T14:36:13+09:00'
HIST = ['202612021254100006', '202612021250340010', '202612011646590002']
NEW = '202612021437050003'


class FNote:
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
    markers: bool = True,
    ps_extra: dict[str, Any] | None = None,
    run_extra: dict[str, Any] | None = None,
    reg_kw: dict[str, Any] | None = None,
    probe=lambda s: (pp.H_OK, 'ok'),
    reply: str | None = None,
):
    buy_path, red_path, led_path = tmp / 'buy.json', tmp / 'red.json', tmp / 'att.json'
    buy_path.write_text(json.dumps({'runs': []}), encoding='utf-8')
    red_path.write_text(json.dumps({'redeemed': []}), encoding='utf-8')
    led_path.write_text(json.dumps({'attempts': []}), encoding='utf-8')
    ledger = rec.Ledger(
        led_path, now=lambda: datetime(2026, 12, 2, 14, 36, 9, tzinfo=KST), pid=lambda: 1, alive=lambda p: False
    )
    reg = Reg(reads, **(reg_kw or {}))
    recovery = rec.Recovery(
        reg=reg,
        ledger=ledger,
        notify=FNote(),
        buy_state_path=buy_path,
        redeem_state_path=red_path,
        progress_path=tmp / 'p.jsonl',
        sleep=lambda s: None,
        now=lambda: NOW,
        pid=lambda: 1,
        alive=lambda p: False,
    )
    sw = pp.PhoneSwitch(current=PRIMARY, fallback=RESERVE, reserve=RESERVE, probe=probe)
    pays: list[bool] = []
    holder: dict[str, f.Filler] = {}

    def pay(force: bool) -> dict[str, Any]:
        att = holder['f'].current_attempt
        assert att is not None
        pays.append(force)
        mk_run = {'no_phone_serial': sw.current, 'no_phone_kind': 'not_connected'} if markers else {}
        run = {
            'run_id': 'R1',
            'stage': 'pay',
            'started_kst': CREATED,
            'result': m.R_NOT_PAID,
            'order_no': None,
            'baseline': list(HIST),
            'pay_click_kst': CLICK,
            'amount': 70_000,
            'attempt_id': att['attempt_id'],
            'target_account': att['account'],
            **mk_run,
            **(run_extra or {}),
        }
        buy_path.write_text(json.dumps({'runs': [run]}), encoding='utf-8')
        mk_ps = {'no_phone_not_connected': True, 'no_phone_serial': sw.current} if markers else {}
        return {
            'result': m.R_NOT_PAID,
            'order_no': None,
            'run_id': 'R1',
            'reason': '폰 연결 안 됨(승인 시작 전 거절)',
            'phone_serial': sw.current,
            'phone_refused': True,
            'phone_detail': reply or f'refused: no-phone (phone {sw.current} not connected)',
            **mk_ps,
            **(ps_extra or {}),
        }

    fl = f.Filler(
        reg=reg,
        phone=None,
        notify=FNote(),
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


def test_proven_no_phone_switches_once_to_reserve(tmp_path: Path):
    fl, sw, ledger, pays = _build(tmp_path, [HIST])
    out = fl.run()
    assert out['stop_kind'] == f.LIVE_SWITCH and fl.switch_to == RESERVE and not fl.stopped
    att = ledger.attempts()[0]
    assert att['state'] == rec.A_NOT_PAID and len(pays) == 1
    assert att['decline_evidence']['kind'] == 'no_phone'
    assert sw.switched is False  # 확정은 바깥(main)이 commit 할 때
    assert any('폰 연결 안 됨' in p for p in fl.notify.posts)  # type: ignore[attr-defined]


def test_second_no_phone_after_switch_does_not_switch_again(tmp_path: Path):
    fl, sw, _ledger, pays = _build(tmp_path, [HIST])
    fl.run()
    sw.commit()
    out = fl.run()
    assert out['result'] == '중단' and fl.switch_to is None and len(pays) == 2


def test_switch_blocked_when_reserve_unhealthy_and_stops(tmp_path: Path):
    fl, sw, _ledger, pays = _build(tmp_path, [HIST], probe=lambda s: (pp.H_OK, '정상') if s == PRIMARY else (pp.H_OFFLINE, '연결 안 됨'))
    out = fl.run()
    assert fl.switch_to is None and out['result'] == '중단' and len(pays) == 1  # 같은 폰으로 되풀이하지 않는다


@pytest.mark.parametrize(
    'reads,reg_kw,ps_extra,run_extra,markers',
    [
        ([[NEW, *HIST]], None, None, None, True),  # 새 주문 있음
        ([[]], None, None, None, True),  # 빈 내역
        ([HIST[:1]], None, None, None, True),  # 창 시작까지 안 덮임
        ([HIST], {'account': 'cannonfort'}, None, None, True),  # 다른 계정
        ([HIST], {'fresh': False}, None, None, True),  # 새로고침 미검증
        ([HIST, None], None, None, None, True),  # 두 번째 읽기 실패
        ([HIST, [NEW, *HIST]], None, None, None, True),  # 두 번째 읽기에 새 주문
        ([HIST], None, {'phone_serial': RESERVE}, None, True),  # 다른 폰 귀속
        ([HIST], None, {'no_phone_serial': RESERVE}, None, True),  # 마커 시리얼 불일치
        ([HIST], None, {'phone_refused': False}, None, True),  # 거절 응답 아님
        ([HIST], None, {'run_id': 'OTHER'}, None, True),  # 다른 실행
        ([HIST], None, None, {'attempt_id': 'OTHER'}, True),  # 시도 상관관계 없음
        ([HIST], None, None, {'target_account': 'cannonfort'}, True),  # 대상 계정 불일치
        ([HIST], None, None, {'baseline': None}, True),  # 기준 목록 없음
        ([HIST], None, None, {'no_phone_serial': None}, True),  # 실행 기록에 마커 없음(소급 불가)
        ([HIST], None, None, None, False),  # 요약·실행 기록 모두 마커 없음 — 14시 건처럼 예전 방식 시도
    ],
)
def test_unproven_stays_held_and_does_not_switch(tmp_path: Path, reads, reg_kw, ps_extra, run_extra, markers):  # type: ignore[no-untyped-def]
    fl, _sw, ledger, _p = _build(
        tmp_path, reads, markers=markers, ps_extra=ps_extra, run_extra=run_extra, reg_kw=reg_kw
    )
    out = fl.run()
    assert fl.switch_to is None and fl.stopped, out
    # 미확정 건은 장부에 열린 채로 보존 — 다음 회차가 새 주문으로 잘못 짝짓지 않게 복구가 다시 본다
    assert ledger.attempts()[0]['state'] not in (rec.A_NOT_PAID, rec.A_PAID, rec.A_REDEEMED)


@pytest.mark.parametrize('reads', [[[NEW, *HIST]], [HIST, [NEW, *HIST]]])
def test_no_phone_vs_new_order_conflict_is_preserved(tmp_path: Path, reads):  # type: ignore[no-untyped-def]
    fl, _sw, ledger, _p = _build(tmp_path, reads)
    fl.run()
    att = ledger.attempts()[0]
    assert att['state'] not in (rec.A_PAID, rec.A_NOT_PAID) and att.get('order_no') is None
    assert att['decline_evidence']['kind'] == 'no_phone'
    again = rec.Recovery(
        reg=Reg([[NEW, *HIST]]),
        ledger=ledger,
        buy_state_path=tmp_path / 'buy.json',
        redeem_state_path=tmp_path / 'red.json',
        sleep=lambda s: None,
        now=lambda: NOW,
    )
    assert again.assess_attempt(att['attempt_id']).kind == rec.V_UNKNOWN
    assert ledger.attempts()[0]['state'] not in (rec.A_PAID, rec.A_NOT_PAID)


def test_limit_decline_path_still_works_alongside(tmp_path: Path):
    # 한도거절 기존 경로는 그대로(마커 없음 + 한도 문구)
    fl, _sw, ledger, _p = _build(
        tmp_path, [HIST], markers=False, reply='카드 승인한도 초과로 거절되었습니다'
    )
    out = fl.run()
    assert out['stop_kind'] == f.LIVE_SWITCH and fl.switch_to == RESERVE
    assert ledger.attempts()[0]['state'] == rec.A_NOT_PAID
