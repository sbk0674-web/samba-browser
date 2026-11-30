"""무신사머니 200만원 채우기 — 장수 계산·중단 조건·--force 넘기는 때(가짜 결제·등록)."""

from pathlib import Path

from samba_agent.ops import money_topup_fill as f
from samba_agent.ops import money_voucher_buy as buy
from samba_agent.ops import money_voucher_redeem as r

# ─── 장수 계산 ───


def test_count_for():
    assert f.count_for(1_070_000) == 13  # 930,000 // 70,000
    assert f.count_for(1_000_000) == 14  # 1,000,000 // 70,000
    assert f.count_for(1_930_000) == 1
    assert f.count_for(1_930_001) == 0  # 1장 더 사면 200만원을 넘는다
    assert f.count_for(2_000_000) == 0
    assert f.count_for(2_500_000) == 0
    assert f.count_for(None) == 0
    # 계산한 장수만큼 사도 200만원을 넘지 않는다
    for bal in (0, 1, 69_999, 1_070_000, 1_999_999):
        assert bal + f.count_for(bal) * 70_000 <= 2_000_000


def test_plan_counts_respects_max_and_order():
    bals = {'edelvise06': 1_070_000, 'cannonfort': 1_000_000}
    acc = ['edelvise06', 'cannonfort']
    assert f.plan_counts(bals, acc, 30) == {'edelvise06': 13, 'cannonfort': 14}
    assert f.plan_counts(bals, acc, 15) == {'edelvise06': 13, 'cannonfort': 2}
    assert f.plan_counts(bals, acc, 5) == {'edelvise06': 5, 'cannonfort': 0}
    assert f.plan_counts({'edelvise06': None, 'cannonfort': 1_000_000}, acc, 30) == {
        'edelvise06': 0,
        'cannonfort': 14,
    }


def test_parse_pay_summary_and_stop_reason():
    out = 'noise\n{"result": "성공", "order_no": "202612011000000001"}\n'
    s = f.parse_pay_summary(out)
    assert s['order_no'] == '202612011000000001'
    assert f.pay_stop_reason(s) is None
    assert f.pay_stop_reason({'result': buy.R_PAID, 'order_no': '1'}) is None
    for bad in (buy.R_NOT_PAID, buy.R_UNKNOWN, buy.R_ABORT, buy.R_HECTO_ONLY, None):
        assert f.pay_stop_reason({'result': bad, 'order_no': None})
    assert f.pay_stop_reason({'result': buy.R_SUCCESS, 'order_no': None})  # 번호 없으면 멈춘다
    assert f.parse_pay_summary('깨진 출력') == {}


# ─── 드라이버(가짜) ───


class Reg:
    def __init__(self, bals: dict[str, int | None]) -> None:
        self.bals = dict(bals)

    def balance(self, acc: str) -> int | None:
        return self.bals.get(acc)


class Phone:
    def __init__(self, base: list[str]) -> None:
        self.base = base

    def read_all(self) -> list[r.Voucher]:
        return [r.Voucher(f'AAAA-0000-0000-{x}', i) for i, x in enumerate(self.base)]


class Note:
    def __init__(self) -> None:
        self.posts: list[str] = []

    def post(self, text: str) -> bool:
        self.posts.append(text)
        return True


class Script:
    """결제·등록 결과를 차례로 돌려주고 부른 인자를 남긴다."""

    def __init__(self, reg: Reg, pays: list[dict], redeems: list[str]) -> None:
        self.reg = reg
        self.pays = pays
        self.redeems = redeems  # 'ok' | 'fail' | 'mismatch'
        self.forces: list[bool] = []
        self.used_seen: list[set] = []
        self.n = 0

    def pay(self, force: bool) -> dict:
        self.forces.append(force)
        return self.pays.pop(0)

    def redeem(self, reg, phone, acc, used, **kw):  # type: ignore[no-untyped-def]
        self.used_seen.append(set(used))
        kind = self.redeems.pop(0)
        self.n += 1
        l4 = f'{self.n:04d}'
        before = reg.bals[acc]
        if kind == 'ok':
            reg.bals[acc] = before + 70_000
            return r.RedeemResult(
                True,
                r.R_REDEEMED,
                'ok',
                last4=l4,
                before=before,
                after=before + 70_000,
                submitted=True,
            )
        if kind == 'mismatch':
            return r.RedeemResult(
                False,
                r.R_MISMATCH,
                '잔액 그대로',
                last4=l4,
                before=before,
                after=before,
                submitted=True,
            )
        return r.RedeemResult(False, r.R_FAIL, '번호 읽기: 없음', last4=None, before=None)


def _paid(i: int) -> dict:
    return {'result': buy.R_SUCCESS, 'order_no': f'20261201100000000{i}'}


def _filler(
    tmp_path: Path, bals: dict, pays: list, redeems: list, max_count: int = 30, **kw
) -> tuple:  # type: ignore[no-untyped-def]
    reg = Reg(bals)
    sc = Script(reg, pays, redeems)
    note = Note()
    fl = f.Filler(
        reg=reg,
        phone=Phone(['9999']),
        notify=note,
        accounts=list(bals),
        max_count=max_count,
        pay=sc.pay,
        redeem_fn=sc.redeem,
        state_path=tmp_path / 'st.json',
        **kw,
    )
    return fl, sc, note


def test_fill_runs_all_and_forces_only_after_confirmed(tmp_path: Path):
    bals = {'edelvise06': 1_860_000, 'cannonfort': 1_930_000}  # 2장 + 1장
    fl, sc, note = _filler(tmp_path, bals, [_paid(1), _paid(2), _paid(3)], ['ok', 'ok', 'ok'])
    out = fl.run()
    assert out['result'] == '완료' and out['paid'] == 3
    assert out['end_balance'] == {'edelvise06': 2_000_000, 'cannonfort': 2_000_000}
    # 첫 장은 --force 없이, 그 뒤는 직전 장 결제·등록을 확인했으니 --force
    assert sc.forces == [False, True, True]
    # 방에 원래 있던 번호(9999)와 앞서 등록한 번호는 다음 장에서 뺀다
    assert sc.used_seen[0] == {'9999'}
    assert sc.used_seen[2] == {'9999', '0001', '0002'}
    assert note.posts[0].startswith('채우기 시작') and note.posts[-1].startswith('끝')
    assert sum('완료 ✅' in p for p in note.posts) == 3


def test_force_first_option(tmp_path: Path):
    fl, sc, _ = _filler(tmp_path, {'edelvise06': 1_930_000}, [_paid(1)], ['ok'], force_first=True)
    fl.run()
    assert sc.forces == [True]


def test_stop_on_not_paid(tmp_path: Path):
    bals = {'edelvise06': 1_790_000, 'cannonfort': 1_930_000}
    pays = [_paid(1), {'result': buy.R_NOT_PAID, 'order_no': None, 'reason': 'x'}, _paid(3)]
    fl, sc, note = _filler(tmp_path, bals, pays, ['ok', 'ok', 'ok'])
    out = fl.run()
    assert out['result'] == '중단' and out['paid'] == 1
    assert len(sc.forces) == 2  # 셋째 장으로 넘어가지 않았다
    assert any('⛔' in p and '안됨' in p for p in note.posts)


def test_stop_on_unknown(tmp_path: Path):
    fl, sc, _ = _filler(tmp_path, {'edelvise06': 1_790_000}, [{'result': buy.R_UNKNOWN}], [])
    out = fl.run()
    assert out['result'] == '중단' and '확인불가' in out['reason'] and len(sc.forces) == 1


def test_stop_on_redeem_failure_and_mismatch(tmp_path: Path):
    for kind in ('fail', 'mismatch'):
        fl, sc, note = _filler(
            tmp_path,
            {'edelvise06': 1_790_000, 'cannonfort': 1_000_000},
            [_paid(1), _paid(2)],
            [kind],
        )
        out = fl.run()
        assert out['result'] == '중단'
        assert out['paid'] == 1 and out['orders'] == ['202612011000000001']
        assert len(sc.forces) == 1  # 다음 장 결제 안 함
        assert any('⛔' in p for p in note.posts)


def test_stop_when_balance_unreadable(tmp_path: Path):
    fl, sc, _ = _filler(tmp_path, {'edelvise06': None, 'cannonfort': 1_000_000}, [], [])
    out = fl.run()
    assert out['result'] == '중단' and sc.forces == []


def test_max_count_limits(tmp_path: Path):
    fl, _, _ = _filler(
        tmp_path,
        {'edelvise06': 1_000_000, 'cannonfort': 1_000_000},
        [_paid(1), _paid(2)],
        ['ok', 'ok'],
        max_count=2,
    )
    out = fl.run()
    assert out['paid'] == 2 and out['planned'] == {'edelvise06': 2, 'cannonfort': 0}


def test_nothing_to_do(tmp_path: Path):
    fl, sc, _ = _filler(tmp_path, {'edelvise06': 2_000_000}, [], [])
    out = fl.run()
    assert out['result'] == '완료' and out['paid'] == 0 and sc.forces == []


def test_baseline_read_failure_stops_before_pay(tmp_path: Path):
    class BadPhone(Phone):
        def read_all(self) -> list[r.Voucher]:
            raise r.RedeemError('방 없음')

    fl, sc, _ = _filler(tmp_path, {'edelvise06': 1_930_000}, [_paid(1)], ['ok'])
    fl.phone = BadPhone([])
    out = fl.run()
    assert out['result'] == '중단' and sc.forces == []


def test_main_requires_recipient_env(monkeypatch, capsys):
    monkeypatch.delenv(buy.ENV_RECIPIENT_NAME, raising=False)
    monkeypatch.delenv(buy.ENV_RECIPIENT_PHONE, raising=False)
    assert f.main(['--no-slack']) == 2
    assert '환경변수 없음' in capsys.readouterr().out


def test_main_rejects_unknown_account(capsys):
    assert f.main(['--accounts', 'edelvise06,nobody', '--plan']) == 2
