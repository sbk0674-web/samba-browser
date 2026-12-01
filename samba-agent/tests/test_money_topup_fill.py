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
