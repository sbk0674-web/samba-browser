"""무신사머니 200만원 채우기 — 장수 계산·중단 조건·--force 넘기는 때(가짜 결제·등록)."""

import json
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
        self.link_orders: list[tuple[str, str]] = []
        self.slept: list[float] = []
        self.n = 0

    def pay(self, force: bool) -> dict:
        self.forces.append(force)
        return self.pays.pop(0)

    def redeem_link(self, reg, acc, order_no, **kw):  # type: ignore[no-untyped-def]
        self.link_orders.append((acc, order_no))
        return self.redeem(reg, None, acc, set(), **kw)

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
    kw.setdefault('send_via', 'contact')
    kw.setdefault('progress_path', tmp_path / 'progress.jsonl')
    kw.setdefault('sleep', sc.slept.append)
    fl = f.Filler(
        reg=reg,
        phone=Phone(['9999']),
        notify=note,
        accounts=list(bals),
        max_count=max_count,
        pay=sc.pay,
        redeem_fn=sc.redeem,
        redeem_link_fn=sc.redeem_link,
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


NOT_PAID = {'result': buy.R_NOT_PAID, 'order_no': None, 'reason': '폰 승인 실패 후 사람 입력 시간 만료'}


def _abort(step: str | None, reason: str = '숫자코드를 못 읽음') -> dict:
    return {'result': buy.R_ABORT, 'order_no': None, 'reason': reason, 'last_step': step}


def test_not_paid_continues_to_next_card(tmp_path: Path):
    bals = {'edelvise06': 1_860_000, 'cannonfort': 1_930_000}  # 2장 + 1장
    pays = [_paid(1), NOT_PAID, _paid(2), _paid(3)]
    fl, sc, note = _filler(tmp_path, bals, pays, ['ok', 'ok', 'ok'])
    out = fl.run()
    assert out['result'] == '완료' and out['paid'] == 3
    assert out['end_balance'] == {'edelvise06': 2_000_000, 'cannonfort': 2_000_000}
    assert sc.slept == [30.0]  # 미결제 뒤 30초 쉬고 같은 계정 다음 장
    # 미결제 장은 직전 결제 장의 확인 상태(--force)를 바꾸지 않는다
    assert sc.forces == [False, True, True, True]
    assert len(out['failures']) == 1 and out['failures'][0]['kind'] == '미결제'
    assert out['failures'][0]['account'] == 'edelvise06'
    assert any('미결제 확인' in p and '사람 입력 시간 만료' in p for p in note.posts)
    assert not any('⛔' in p for p in note.posts)


def test_not_paid_three_in_a_row_stops(tmp_path: Path):
    pays = [NOT_PAID, _abort('checkout'), {'result': buy.R_HECTO_ONLY, 'order_no': None}]
    fl, sc, note = _filler(tmp_path, {'edelvise06': 1_790_000}, pays, [])
    out = fl.run()
    assert out['result'] == '중단' and out['paid'] == 0 and '연속 3번' in out['reason']
    assert len(sc.forces) == 3 and sc.slept == [30.0, 30.0]
    assert [d['kind'] for d in out['failures']] == ['미결제'] * 3
    assert any('⛔' in p for p in note.posts)


def test_streak_resets_after_paid_card(tmp_path: Path):
    pays = [NOT_PAID, NOT_PAID, _paid(1), NOT_PAID, NOT_PAID, _paid(2)]
    fl, _sc, _ = _filler(tmp_path, {'edelvise06': 1_860_000}, pays, ['ok', 'ok'])
    out = fl.run()
    assert out['result'] == '완료' and out['paid'] == 2 and len(out['failures']) == 4


def test_abort_in_approval_is_unknown_not_skipped(tmp_path: Path):
    # 승인 단계(approving)에서 끝난 '중단'은 결제 여부 모름 — 재판정이 없으면 멈춘다(넘어가지 않는다)
    fl, sc, _ = _filler(tmp_path, {'edelvise06': 1_790_000}, [_abort('approving')], [])
    out = fl.run()
    assert out['result'] == '중단' and '확인불가' in out['reason'] and len(sc.forces) == 1


def test_preflight_block_stops_immediately(tmp_path: Path):
    blk = _abort('preflight', '오늘(2026-12-01) 이미 결제 성공 — 다시 사려면 --force')
    fl, sc, _ = _filler(tmp_path, {'edelvise06': 1_790_000}, [blk], [])
    out = fl.run()
    assert out['result'] == '중단' and '막힘' in out['reason'] and sc.slept == []


def test_stop_on_unknown_without_rejudge(tmp_path: Path):
    fl, sc, _ = _filler(tmp_path, {'edelvise06': 1_790_000}, [{'result': buy.R_UNKNOWN}], [])
    out = fl.run()
    assert out['result'] == '중단' and '확인불가' in out['reason'] and len(sc.forces) == 1


def test_unknown_rejudged_not_paid_continues(tmp_path: Path):
    seen: list[dict] = []

    def rejudge(ps: dict) -> tuple:
        seen.append(ps)
        return buy.R_NOT_PAID, None

    pays = [{'result': buy.R_UNKNOWN, 'run_id': 'r1'}, _paid(1)]
    fl, sc, _note = _filler(tmp_path, {'edelvise06': 1_930_000}, pays, ['ok'], rejudge=rejudge)
    out = fl.run()
    assert out['result'] == '완료' and out['paid'] == 1
    assert seen[0]['run_id'] == 'r1'
    assert sc.slept == [120.0, 30.0]  # 2분 뒤 재판정 → 미결제로 30초 쉬고 다음 장
    assert out['failures'][0]['kind'] == '미결제'


def test_unknown_rejudged_paid_goes_on_to_redeem(tmp_path: Path):
    def rejudge(ps: dict) -> tuple:
        return buy.R_PAID, '202612011100000009'

    fl, sc, _ = _filler(
        tmp_path,
        {'edelvise06': 1_930_000},
        [{'result': buy.R_UNKNOWN, 'run_id': 'r1'}],
        ['ok'],
        rejudge=rejudge,
        send_via='link',
    )
    out = fl.run()
    assert out['result'] == '완료' and out['orders'] == ['202612011100000009']
    assert sc.link_orders == [('edelvise06', '202612011100000009')]
    assert sc.slept == [120.0] and out['failures'] == []


def test_unknown_rejudged_still_unknown_stops(tmp_path: Path):
    fl, sc, _ = _filler(
        tmp_path,
        {'edelvise06': 1_790_000},
        [{'result': buy.R_UNKNOWN, 'run_id': 'r1'}, _paid(1)],
        ['ok'],
        rejudge=lambda ps: (buy.R_UNKNOWN, None),
    )
    out = fl.run()
    assert out['result'] == '중단' and len(sc.forces) == 1 and sc.slept == [120.0]
    assert out['failures'][0]['kind'] == '확인불가'


def test_failure_reason_kept_with_phone_detail(tmp_path: Path):
    steps = [[f'단계{i}', True] for i in range(5)] + [['로카페이 화면 못 찾음', False]]
    ps = dict(NOT_PAID, phone_detail='refused: lcac-not-ready', phone_steps=steps, run_id='r9')
    fl, _sc, note = _filler(tmp_path, {'edelvise06': 1_930_000}, [ps, _paid(1)], ['ok'])
    out = fl.run()
    d = out['failures'][0]
    assert d['phone_detail'] == 'refused: lcac-not-ready' and d['run_id'] == 'r9'
    assert d['phone_steps'] == ['단계3 ✓', '단계4 ✓', '로카페이 화면 못 찾음 ✗']
    line = next(p for p in note.posts if '미결제 확인' in p)
    assert '폰: refused: lcac-not-ready' in line and '로카페이 화면 못 찾음 ✗' in line


def test_failure_detail_masks_numbers():
    d = f.failure_detail({'result': buy.R_NOT_PAID, 'reason': '번호 ABCD-1234-EFGH-5678 오류'})
    assert 'ABCD-1234-EFGH' not in d['reason'] and '5678' in d['reason']


def test_progress_jsonl_one_line_per_card(tmp_path: Path):
    pays = [_paid(1), NOT_PAID, _paid(2)]
    fl, _sc, _ = _filler(tmp_path, {'edelvise06': 1_860_000}, pays, ['ok', 'ok'])
    fl.run()
    lines = [
        json.loads(x)
        for x in (tmp_path / 'progress.jsonl').read_text(encoding='utf-8').splitlines()
    ]
    assert [x['result'] for x in lines] == ['완료', '미결제', '완료']
    assert lines[0]['order_no'] == '202612011000000001' and lines[0]['balance'] == 1_930_000
    assert lines[1]['order_no'] is None and lines[1]['account'] == 'edelvise06'
    assert all(x['at'] for x in lines)


def test_link_mode_skips_kakao_and_registers_by_order(tmp_path: Path):
    class NoPhone:
        def read_all(self) -> list:
            raise AssertionError('링크 방식은 카톡을 읽지 않는다')

    fl, sc, _note = _filler(
        tmp_path, {'edelvise06': 1_860_000}, [_paid(1), _paid(2)], ['ok', 'ok'], send_via='link'
    )
    fl.phone = NoPhone()
    out = fl.run()
    assert out['result'] == '완료' and out['send_via'] == 'link'
    assert sc.link_orders == [
        ('edelvise06', '202612011000000001'),
        ('edelvise06', '202612011000000002'),
    ]


def test_redeem_failure_after_paid_stops_even_in_link_mode(tmp_path: Path):
    fl, sc, _note = _filler(
        tmp_path, {'edelvise06': 1_790_000}, [_paid(1), _paid(2)], ['mismatch'], send_via='link'
    )
    out = fl.run()
    assert out['result'] == '중단' and len(sc.forces) == 1 and sc.slept == []


def test_classify_pay():
    assert f.classify_pay(_paid(1)) == f.P_PAID
    assert f.classify_pay({'result': buy.R_SUCCESS}) == f.P_UNKNOWN  # 번호 없으면 모름
    assert f.classify_pay(NOT_PAID) == f.P_NOT_PAID
    assert f.classify_pay({'result': buy.R_HECTO_ONLY}) == f.P_NOT_PAID
    assert f.classify_pay(_abort('checkout')) == f.P_NOT_PAID
    assert f.classify_pay(_abort('phone_lock')) == f.P_NOT_PAID
    assert f.classify_pay(_abort(None)) == f.P_NOT_PAID
    assert f.classify_pay(_abort('preflight')) == f.P_BLOCKED
    for step in buy.APPROVAL_STEPS:
        assert f.classify_pay(_abort(step)) == f.P_UNKNOWN
    assert f.classify_pay({'result': buy.R_UNKNOWN}) == f.P_UNKNOWN
    assert f.classify_pay({'result': None}) == f.P_UNKNOWN


def test_rejudge_by_history_updates_pay_state(tmp_path: Path):
    st = tmp_path / 'pay.json'
    base = ['202612010900000001']
    run = {
        'run_id': 'r1',
        'stage': 'pay',
        'started_kst': '2026-12-01T10:00:00+09:00',
        'pay_click_kst': '2026-12-01T10:01:00+09:00',
        'baseline': base,
        'result': buy.R_UNKNOWN,
        'step': 'done',
    }
    buy.save_run(st, run)
    # 직전 실행이 확인불가라 다음 pay 가 막혀 있다
    assert buy.preflight(buy.load_state(st), '2026-12-01', force=False)
    # 주문내역을 못 읽으면 모름, 상태는 그대로
    assert f.rejudge_by_history({'run_id': 'r1'}, lambda: None, st) == (buy.R_UNKNOWN, None)
    assert buy.load_state(st)['runs'][-1]['result'] == buy.R_UNKNOWN
    # 새 주문이 없으면 미결제 → 상태를 고쳐 다음 pay 막힘이 풀린다
    assert f.rejudge_by_history({'run_id': 'r1'}, lambda: list(base), st) == (buy.R_NOT_PAID, None)
    assert buy.load_state(st)['runs'][-1]['result'] == buy.R_NOT_PAID
    assert buy.preflight(buy.load_state(st), '2026-12-01', force=False) is None
    # 새 주문이 있으면 결제됨 + 그 주문번호
    buy.save_run(st, run)
    v = f.rejudge_by_history({'run_id': 'r1'}, lambda: [*base, '202612011002000001'], st)
    assert v == (buy.R_PAID, '202612011002000001')
    # 모르는 실행
    assert f.rejudge_by_history({'run_id': 'zz'}, lambda: base, st) == (buy.R_UNKNOWN, None)
    assert f.rejudge_by_history({}, lambda: base, st) == (buy.R_UNKNOWN, None)


def test_phone_campaign_skips_kakao_wake_in_link_mode():
    class Mod:
        def acquire(self, *a, **k):  # type: ignore[no-untyped-def]
            return True

        def heartbeat(self, *a, **k):  # type: ignore[no-untyped-def]
            return True

        def release(self, *a, **k):  # type: ignore[no-untyped-def]
            return True

    woke: list[int] = []
    note = Note()
    with f.phone_campaign(note, lock_mod=Mod(), wake=lambda: woke.append(1), wake_kakao=False):
        pass
    assert woke == []
    with f.phone_campaign(note, lock_mod=Mod(), wake=lambda: woke.append(1) or ''):
        pass
    assert woke == [1]


def test_main_link_needs_only_recipient_name(monkeypatch, capsys):
    monkeypatch.delenv(buy.ENV_RECIPIENT_NAME, raising=False)
    monkeypatch.delenv(buy.ENV_RECIPIENT_PHONE, raising=False)
    assert f.main(['--no-slack']) == 2
    out = capsys.readouterr().out
    assert buy.ENV_RECIPIENT_NAME in out and buy.ENV_RECIPIENT_PHONE not in out
    assert f.main(['--no-slack', '--send-via', 'contact']) == 2
    assert buy.ENV_RECIPIENT_PHONE in capsys.readouterr().out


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


# ─── --live-balance(잔액 실시간) ───


class LiveReg(Reg):
    """잔액 읽기를 공용 기록(log)에 남긴다 — 결제 직전마다 두 계정을 다시 읽었는지 본다."""

    def __init__(self, bals: dict, log: list) -> None:
        super().__init__(bals)
        self.log = log

    def balance(self, acc: str):  # type: ignore[no-untyped-def]
        self.log.append(('bal', acc))
        return self.bals.get(acc)


def _live(
    tmp_path: Path,
    bals: dict,
    pays: list,
    redeems: list,
    max_count: int = 10,
    after_redeem=None,  # type: ignore[no-untyped-def]
    redeem_override=None,  # type: ignore[no-untyped-def]
    **kw,
) -> tuple:  # type: ignore[no-untyped-def]
    """--live-balance Filler(링크 방식 기본). after_redeem(n, reg) 로 등록 뒤 다른 결제의 잔액 변화를 흉내 낸다."""
    log: list = []
    reg = LiveReg(bals, log)
    sc = Script(reg, pays, redeems)
    note = Note()

    def pay(force: bool) -> dict:
        log.append(('pay',))
        return sc.pay(force)

    def redeem_link(reg_, acc, order_no, **k):  # type: ignore[no-untyped-def]
        if redeem_override is not None:
            sc.link_orders.append((acc, order_no))
            out = redeem_override(reg_, acc, order_no)
        else:
            out = sc.redeem_link(reg_, acc, order_no, **k)
        if after_redeem is not None:
            after_redeem(len(sc.link_orders), reg_)
        return out

    kw.setdefault('send_via', 'link')
    kw.setdefault('progress_path', tmp_path / 'progress.jsonl')
    kw.setdefault('sleep', sc.slept.append)
    fl = f.Filler(
        reg=reg,
        phone=kw.pop('phone', None),
        notify=note,
        accounts=list(bals),
        max_count=max_count,
        pay=pay,
        redeem_fn=sc.redeem,
        redeem_link_fn=redeem_link,
        state_path=tmp_path / 'st.json',
        live_balance=True,
        **kw,
    )
    return fl, sc, note, log


def test_live_pure_helpers():
    assert f.valid_balance(0) and f.valid_balance(1_930_000)
    for bad in (None, -1, True, False, 1.5, '1000000'):
        assert not f.valid_balance(bad)
    acc = ['edelvise06', 'cannonfort']
    assert f.eligible_accounts({'edelvise06': 1_930_000, 'cannonfort': 1_930_001}, acc) == ['edelvise06']
    assert f.eligible_accounts({'edelvise06': 2_000_000, 'cannonfort': 0}, acc) == ['cannonfort']
    assert f.eligible_accounts({'edelvise06': None, 'cannonfort': -5}, acc) == []
    assert f.is_terminal_decline({'reason': '카드 한도 초과'})
    assert f.is_terminal_decline({'phone_detail': 'Card DECLINED'})
    assert not f.is_terminal_decline(NOT_PAID)  # 사람 입력 시간 만료는 다시 해 볼 수 있다


def test_live_cross_account_decrease_refills_and_rereads_before_each_pay(tmp_path: Path):
    # 1장째 edelvise06 을 채운 뒤 cannonfort 가 다른 결제로 7만원 줄고, 2장째 뒤 edelvise06 이 10만원 준다
    def spend(n: int, reg: Reg) -> None:
        if n == 1:
            reg.bals['cannonfort'] -= 70_000
        if n == 2:
            reg.bals['edelvise06'] -= 100_000

    fl, sc, note, log = _live(
        tmp_path,
        {'edelvise06': 1_930_000, 'cannonfort': 2_000_000},
        [_paid(1), _paid(2), _paid(3)],
        ['ok', 'ok', 'ok'],
        max_count=5,
        after_redeem=spend,
    )
    out = fl.run()
    assert out['result'] == '완료' and out['stop_kind'] == f.LIVE_GOAL
    assert out['attempts'] == 3 and out['paid'] == 3
    assert [a for a, _ in sc.link_orders] == ['edelvise06', 'cannonfort', 'edelvise06']
    assert out['end_balance'] == {'edelvise06': 1_970_000, 'cannonfort': 2_000_000}
    # 결제마다 바로 앞에서 두 계정 잔액을 새로 읽었다(등록 확인 뒤 포함)
    for i, e in enumerate(log):
        if e == ('pay',):
            assert log[i - 2 : i] == [('bal', 'edelvise06'), ('bal', 'cannonfort')]
    # 끝에도 다시 읽어 목표 도달을 확인했다
    assert log[-2:] == [('bal', 'edelvise06'), ('bal', 'cannonfort')]
    assert sc.forces == [False, True, True]
    assert not any('⛔' in p for p in note.posts)


def test_live_budget_exhausted_is_not_goal_complete(tmp_path: Path):
    fl, sc, note, _ = _live(
        tmp_path, {'edelvise06': 1_000_000}, [_paid(1), _paid(2), _paid(3)], ['ok'] * 3, max_count=2
    )
    out = fl.run()
    assert out['result'] == f.RESULT_BUDGET and out['stop_kind'] == f.LIVE_BUDGET
    assert out['result'] != '완료' and out['attempts'] == 2 and len(sc.forces) == 2
    assert out['end_balance'] == {'edelvise06': 1_140_000}
    assert '소진' in out['reason'] and not any('⛔' in p for p in note.posts)


def test_live_budget_counts_paid_only_not_unpaid_attempts(tmp_path: Path):
    # 2026-12-01 사장님 "목표까지 채우도록": 결제 안 된 시도(헥토·폰 승인 실패)는 상한에 세지 않는다
    fl, sc, _, _ = _live(
        tmp_path, {'edelvise06': 1_000_000}, [NOT_PAID, NOT_PAID, _paid(1), _paid(2)], ['ok'] * 2, max_count=1
    )
    out = fl.run()
    assert out['stop_kind'] == f.LIVE_BUDGET and out['attempts'] == 3 and out['paid'] == 1
    assert len(sc.forces) == 3  # 미결제 2번 뒤 결제 1장 — 결제 장수 상한 1장에서 멈춘다(2장째 안 삼)
    assert '결제 장수 상한 1장(70,000원)' in out['reason']


def test_live_attempt_safety_cap_stops_endless_unpaid(tmp_path: Path):
    # 결제 안 된 시도만 계속되면 시도 안전 상한(max_count × LIVE_ATTEMPT_FACTOR)에서 멈춘다
    cap = 2 * f.LIVE_ATTEMPT_FACTOR
    pays = [NOT_PAID, NOT_PAID, _paid(1)] + [NOT_PAID] * (cap + 5)
    fl, sc, _, _ = _live(tmp_path, {'edelvise06': 1_000_000}, pays, ['ok'], max_count=2, max_fail_streak=100)
    out = fl.run()
    assert out['stop_kind'] == f.LIVE_BUDGET and out['attempts'] == cap and out['paid'] == 1
    assert len(sc.forces) == cap and '안전 상한' in out['reason']


def test_live_goal_already_complete_pays_nothing(tmp_path: Path):
    fl, sc, _, _ = _live(tmp_path, {'edelvise06': 2_000_000, 'cannonfort': 1_930_001}, [], [])
    out = fl.run()
    assert out['result'] == '완료' and out['stop_kind'] == f.LIVE_GOAL and sc.forces == []


def test_live_requires_positive_budget(tmp_path: Path):
    for mc in (0, -3):
        fl, sc, _, _ = _live(tmp_path, {'edelvise06': 1_000_000}, [_paid(1)], ['ok'], max_count=mc)
        out = fl.run()
        assert out['result'] == '중단' and out['stop_kind'] == f.LIVE_FAILED and sc.forces == []


def test_live_stops_on_invalid_balance_before_paying(tmp_path: Path):
    for bad in (None, -1, True, 1.5, '1000000'):
        fl, sc, _, _ = _live(tmp_path, {'edelvise06': 1_000_000, 'cannonfort': bad}, [_paid(1)], ['ok'])
        out = fl.run()
        assert out['result'] == '중단' and 'cannonfort' in out['reason'] and sc.forces == []


def test_live_stops_when_balance_read_raises(tmp_path: Path):
    fl, sc, _, _ = _live(tmp_path, {'edelvise06': 1_000_000}, [_paid(1)], ['ok'])

    def boom(acc: str):  # type: ignore[no-untyped-def]
        raise RuntimeError('창 없음')

    fl.reg.balance = boom  # type: ignore[method-assign]
    out = fl.run()
    assert out['result'] == '중단' and sc.forces == []


def test_live_stops_when_balance_missing_after_redemption(tmp_path: Path):
    def lose(n: int, reg: Reg) -> None:
        reg.bals['cannonfort'] = None

    fl, sc, _, _ = _live(
        tmp_path,
        {'edelvise06': 1_860_000, 'cannonfort': 1_000_000},
        [_paid(1), _paid(2)],
        ['ok', 'ok'],
        after_redeem=lose,
    )
    out = fl.run()
    assert out['result'] == '중단' and out['paid'] == 1 and len(sc.forces) == 1


def test_live_stops_on_uncertain_payment(tmp_path: Path):
    fl, sc, _, _ = _live(tmp_path, {'edelvise06': 1_000_000}, [{'result': buy.R_UNKNOWN}, _paid(1)], ['ok'])
    out = fl.run()
    assert out['result'] == '중단' and '확인불가' in out['reason'] and len(sc.forces) == 1


def test_live_stops_on_preflight_block(tmp_path: Path):
    fl, sc, _, _ = _live(tmp_path, {'edelvise06': 1_000_000}, [_abort('preflight'), _paid(1)], ['ok'])
    out = fl.run()
    assert out['result'] == '중단' and '막힘' in out['reason'] and len(sc.forces) == 1


def test_live_stops_on_uncertain_redemption(tmp_path: Path):
    for kind in ('fail', 'mismatch'):
        fl, sc, _, _ = _live(tmp_path, {'edelvise06': 1_000_000}, [_paid(1), _paid(2)], [kind])
        out = fl.run()
        assert out['result'] == '중단' and out['paid'] == 1 and len(sc.forces) == 1


def test_live_stops_when_redeem_ok_but_increase_not_70000(tmp_path: Path):
    def weird(reg, acc, order_no):  # type: ignore[no-untyped-def]
        b = reg.bals[acc]
        return r.RedeemResult(True, r.R_REDEEMED, 'ok', before=b, after=b + 10_000, submitted=True)

    fl, sc, _, _ = _live(
        tmp_path, {'edelvise06': 1_000_000}, [_paid(1), _paid(2)], [], redeem_override=weird
    )
    out = fl.run()
    assert out['result'] == '중단' and '7만원' in out['reason'] and len(sc.forces) == 1


def test_live_stops_on_duplicate_order_receipt(tmp_path: Path):
    fl, sc, _, _ = _live(tmp_path, {'edelvise06': 1_000_000}, [_paid(1), _paid(1), _paid(2)], ['ok', 'ok'])
    out = fl.run()
    assert out['result'] == '중단' and '중복' in out['reason']
    assert len(sc.link_orders) == 1 and out['orders'] == ['202612011000000001'] and len(sc.forces) == 2


def test_live_stops_on_duplicate_voucher_in_contact_mode(tmp_path: Path):
    def dup(reg, phone, acc, used, **kw):  # type: ignore[no-untyped-def]
        b = reg.bals[acc]
        reg.bals[acc] = b + 70_000
        return r.RedeemResult(True, r.R_REDEEMED, 'ok', last4='9999', before=b, after=b + 70_000)

    fl, sc, _, _ = _live(
        tmp_path, {'edelvise06': 1_000_000}, [_paid(1), _paid(2)], [], send_via='contact', phone=Phone(['9999'])
    )
    fl.redeem_fn = dup
    out = fl.run()
    assert out['result'] == '중단' and '9999' in out['reason'] and len(sc.forces) == 1


def test_live_stops_on_terminal_decline(tmp_path: Path):
    decline = dict(NOT_PAID, reason='카드 승인 거절 — 한도 초과')
    fl, sc, _, _ = _live(tmp_path, {'edelvise06': 1_000_000}, [decline, _paid(1)], ['ok'])
    out = fl.run()
    assert out['result'] == '중단' and out['failures'][0]['kind'] == '거절·한도'
    assert len(sc.forces) == 1 and sc.slept == []


def test_live_not_paid_retry_still_capped_by_streak(tmp_path: Path):
    fl, sc, _, _ = _live(tmp_path, {'edelvise06': 1_000_000}, [NOT_PAID] * 3 + [_paid(1)], ['ok'])
    out = fl.run()
    assert out['result'] == '중단' and '연속 3번' in out['reason'] and len(sc.forces) == 3


def test_main_live_requires_explicit_positive_max_count(monkeypatch, capsys):
    monkeypatch.delenv(buy.ENV_RECIPIENT_NAME, raising=False)
    for argv in (['--live-balance'], ['--live-balance', '--max-count', '0'], ['--live-balance', '--max-count', '-1']):
        assert f.main(['--no-slack', *argv]) == 2
        assert '--max-count' in capsys.readouterr().out
    # 옛 방식은 --max-count 없이도 그대로(환경변수 검사까지 간다)
    assert f.main(['--no-slack']) == 2
    assert '환경변수 없음' in capsys.readouterr().out


# ─── 슬랙 끔 전달(채우기 --no-slack → 안쪽 buy.main --no-slack) ───


def _fake_buy_main(calls: list[list[str]]):
    """buy.main 대역 — argv 만 기록하고 요약 JSON 한 줄을 찍는다(결제·네트워크 없음)."""

    def fake(argv: list[str]) -> int:
        calls.append(list(argv))
        print('로그 한 줄')
        print(json.dumps({'result': '결제완료', 'order_no': '202612011000000001'}, ensure_ascii=False))
        return 0

    return fake


def test_run_pay_passes_no_slack_only_when_false(monkeypatch):
    calls: list[list[str]] = []
    monkeypatch.setattr(buy, 'main', _fake_buy_main(calls))
    out = f.run_pay(False, 'link', slack=False)
    assert out['result'] == '결제완료' and out['exit_code'] == 0
    assert calls[-1] == ['--stage', 'pay', '--send-via', 'link', '--no-slack']
    f.run_pay(True, 'contact', slack=False)
    assert calls[-1] == ['--stage', 'pay', '--send-via', 'contact', '--force', '--no-slack']
    # 예전 호출(인자 둘)·slack=True 는 argv 그대로 — buy 의 pay 기본(켜짐)을 따른다
    f.run_pay(False, 'link')
    assert calls[-1] == ['--stage', 'pay', '--send-via', 'link']
    f.run_pay(True, 'link', slack=True)
    assert calls[-1] == ['--stage', 'pay', '--send-via', 'link', '--force']


def _launch_main(monkeypatch, argv: list[str]) -> list[list[str]]:
    """main 을 끝까지 돌리되 창·폰·하네스 보류·결제는 전부 대역. 안쪽 buy.main 이 받은 argv 를 돌려준다."""
    import contextlib as _cl

    from samba_agent.ops import musinsa_hold
    from samba_agent.ops import ssg_gift_accept

    calls: list[list[str]] = []
    seen_slack: list[bool] = []
    monkeypatch.setenv(buy.ENV_RECIPIENT_NAME, '테스트')
    monkeypatch.setattr(buy, 'main', _fake_buy_main(calls))

    @_cl.contextmanager
    def fake_session(slack: bool):
        seen_slack.append(slack)
        yield object(), Note()

    class FakeFiller:
        def __init__(self, **kw) -> None:
            self.pay = kw['pay']
            self.paid = 0
            self.orders: list[str] = []

        def run(self) -> dict:
            self.pay(False)
            self.pay(True)
            return {'result': '완료'}

    monkeypatch.setattr(r, 'window_session', fake_session)
    monkeypatch.setattr(f, 'Filler', FakeFiller)
    monkeypatch.setattr(f, 'phone_campaign', lambda *a, **k: _cl.nullcontext())
    monkeypatch.setattr(musinsa_hold, 'hold', lambda *a, **k: _cl.nullcontext())
    monkeypatch.setattr(musinsa_hold, 'wait_harness_idle', lambda *a, **k: None)
    monkeypatch.setattr(ssg_gift_accept, 'pay_phone', lambda: 'TEST')
    assert f.main(argv) == 0
    calls.append(['session_slack', str(seen_slack[-1])])
    return calls


def test_main_no_slack_reaches_inner_buy_argv(monkeypatch, capsys):
    calls = _launch_main(monkeypatch, ['--no-slack'])
    assert calls[-1] == ['session_slack', 'False']
    assert calls[0] == ['--stage', 'pay', '--send-via', 'link', '--no-slack']
    assert calls[1] == ['--stage', 'pay', '--send-via', 'link', '--force', '--no-slack']
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])['result'] == '완료'


def test_main_default_slack_keeps_inner_buy_argv(monkeypatch, capsys):
    # 기본(--plan 아님)=슬랙 켜짐 → 안쪽 argv 는 예전 그대로
    calls = _launch_main(monkeypatch, ['--send-via', 'link'])
    assert calls[-1] == ['session_slack', 'True']
    assert calls[0] == ['--stage', 'pay', '--send-via', 'link']
    assert calls[1] == ['--stage', 'pay', '--send-via', 'link', '--force']
    capsys.readouterr()
