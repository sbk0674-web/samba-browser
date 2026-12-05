"""SKYPASS 월 한도 거절 + 결제 여부 끝내 모름(P_UNKNOWN 최종 중단) 경고 — 고립 테스트(가짜 결제·알림만, 실결제·실전송 없음)."""

from pathlib import Path
from typing import Any

from samba_agent.ops import money_topup_fill as f
from samba_agent.ops import money_voucher_buy as buy
from samba_agent.ops import money_voucher_redeem as r

SKY = 'SKYPASS롯데 플래티넘 체크카드'
ACC = 'edelvise06'


class _Reg:
    def __init__(self, bals: dict[str, int | None]) -> None:
        self.bals = dict(bals)

    def balance(self, acc: str) -> int | None:
        return self.bals.get(acc)


class _Note:
    def __init__(self) -> None:
        self.posts: list[str] = []

    def post(self, text: str) -> bool:
        self.posts.append(text)
        return True


class _Limit:
    def __init__(self, ok: bool = True, boom: bool = False) -> None:
        self.ok, self.boom, self.posts = ok, boom, []

    def post(self, text: str) -> bool:
        self.posts.append(text)
        if self.boom:
            raise RuntimeError('slack down')
        return self.ok


def _unknown(cls: str | None = 'monthly', **kw: Any) -> dict[str, Any]:
    ps: dict[str, Any] = {
        'result': buy.R_UNKNOWN,
        'order_no': None,
        'card': SKY,
        'phone_serial': 'R5CR30LFATY',
        'phone_refused': True,
        'phone_detail': 'x',
    }
    if cls:
        ps['phone_limit_class'] = cls
    ps.update(kw)
    return ps


def _paid_ps(i: int = 1) -> dict[str, Any]:
    return {'result': buy.R_SUCCESS, 'order_no': f'20261202100000000{i}'}


def _build(tmp_path: Path, pays: list, ln: Any, live: bool, rejudge: Any = None, redeems: int = 0):  # type: ignore[no-untyped-def]
    reg = _Reg({ACC: 1_000_000})
    note = _Note()
    calls = {'pay': 0, 'redeem': 0}
    sleeps: list[float] = []

    def pay(force: bool) -> dict:
        calls['pay'] += 1
        return pays.pop(0)

    def _redeem(reg_, *a, **k):  # type: ignore[no-untyped-def]
        calls['redeem'] += 1
        before = reg_.bals[ACC]
        reg_.bals[ACC] = before + 70_000
        return r.RedeemResult(True, r.R_REDEEMED, 'ok', last4='0001', before=before, after=before + 70_000, submitted=True)

    fl = f.Filler(
        reg=reg,
        phone=None if live else _PhoneStub(),
        notify=note,
        accounts=[ACC],
        max_count=1 if redeems else 10,
        pay=pay,
        redeem_fn=lambda reg_, ph, acc, used, **k: _redeem(reg_),
        redeem_link_fn=lambda reg_, acc, no, **k: _redeem(reg_),
        state_path=tmp_path / 'st.json',
        progress_path=tmp_path / 'progress.jsonl',
        send_via='link' if live else 'contact',
        live_balance=live,
        sleep=sleeps.append,
        card_limit_notify=ln,
        rejudge=rejudge,
    )
    return fl, calls, note


class _PhoneStub:
    def read_all(self) -> list[r.Voucher]:
        return []


MODES = pytest_params = (True, False)


def test_unknown_with_monthly_evidence_alerts_once_with_distinct_text(tmp_path: Path):
    for live in MODES:
        ln = _Limit()
        fl, calls, _ = _build(tmp_path, [_unknown()], ln, live)
        out = fl.run()
        assert out['result'] == '중단' and out['paid'] == 0 and calls['pay'] == 1 and calls['redeem'] == 0
        assert len(ln.posts) == 1, live
        txt = ln.posts[0]
        assert '월 한도' in txt and '확인 중' in txt and '단정 아님' in txt and ACC in txt
        assert '결제 안 됨' not in txt  # 미결제 단정 문구 없음
        assert 'skypass_limit_alert_pending' not in out


def test_unknown_rejudge_still_unknown_alerts_but_resolved_does_not(tmp_path: Path):
    # 재확인(rejudge) 뒤에도 모름 → 경고
    for live in MODES:
        ln = _Limit()
        fl, _, _ = _build(tmp_path, [_unknown()], ln, live, rejudge=lambda ps: (buy.R_UNKNOWN, None))
        fl.run()
        assert len(ln.posts) == 1, live
    # 재확인에서 결제됨으로 확정 → 경고 없음(이미 성공)
    ln = _Limit()
    fl, calls, _ = _build(tmp_path, [_unknown()], ln, True, rejudge=lambda ps: (buy.R_PAID, '202612021000000009'), redeems=1)
    out = fl.run()
    assert out['paid'] == 1 and ln.posts == []
    # 재확인에서 미결제로 확정 → unknown 경고 아님(기존 미결제 경로가 따로 알림)
    ln = _Limit()
    fl, _, _ = _build(tmp_path, [_unknown()], ln, True, rejudge=lambda ps: (buy.R_NOT_PAID, None))
    fl.max_fail_streak = 1
    fl.run()
    assert len(ln.posts) == 1 and '확인 중' not in ln.posts[0]


def test_unknown_without_monthly_evidence_not_alerted(tmp_path: Path):
    cases = [
        _unknown(cls=None, phone_detail='일반 오류'),  # 월 근거 없음
        _unknown(cls='unspecified'),  # 월/불명 구분 없는 한도
        _unknown(cls=None, phone_detail='카드 이용한도 초과'),
        _unknown(phone_refused=False),
        _unknown(phone_serial=None),
        _unknown(card='LOCA Professional'),
        _unknown(order_no='202612021000000001'),  # 주문번호 있음
        _unknown(dry_run_digits=3),  # 시험
        _unknown(cls=None, phone_detail='x', reason='월 한도 초과', phone_steps=[('월 한도 초과', False)], phone_screen_after='월 한도 초과'),
    ]
    for live in MODES:
        for ps in cases:
            ln = _Limit()
            fl, _, _ = _build(tmp_path, [dict(ps)], ln, live)
            fl.run()
            assert ln.posts == [], (live, ps)


def test_unknown_alert_send_failure_keeps_pending_and_stop(tmp_path: Path):
    for ln in (_Limit(ok=False), _Limit(boom=True)):
        for live in MODES:
            fl, calls, _ = _build(tmp_path, [_unknown()], ln, live)
            out = fl.run()
            assert out['result'] == '중단' and '결제 여부 모름' in out['reason']
            assert out['skypass_limit_alert_pending'] == 'monthly'  # 종료 보고에 미전송 표시
            assert calls['pay'] == 1 and calls['redeem'] == 0  # 재시도·전환 없음


def test_unknown_alert_pending_reuses_on_final_report_and_dedupes(tmp_path: Path):
    class Flaky(_Limit):
        def post(self, text: str) -> bool:
            self.posts.append(text)
            return len(self.posts) >= 2  # 첫 전송 실패 → 종료 보고에서 한 번 재전송 성공

    ln = Flaky()
    fl, _, _ = _build(tmp_path, [_unknown()], ln, True)
    out = fl.run()
    assert len(ln.posts) == 2 and ln.posts[0] == ln.posts[1]
    assert 'skypass_limit_alert_pending' not in out
    # 같은 카드·폰에서 이미 보낸 월 한도 경고는 다시 보내지 않는다
    ln2 = _Limit()
    fl2, _, _ = _build(tmp_path, [_unknown()], ln2, True)
    fl2._alert_card_limit(_unknown(), ACC)
    fl2._alert_card_limit(_unknown(), ACC, unresolved=True)
    assert len(ln2.posts) == 1


def test_unknown_alert_disabled_when_notify_none(tmp_path: Path):
    for live in MODES:
        fl, _, _ = _build(tmp_path, [_unknown()], None, live)
        out = fl.run()
        assert out['result'] == '중단' and 'skypass_limit_alert_pending' not in out
