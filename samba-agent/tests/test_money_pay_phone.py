"""무신사머니 예약 회차 — 결제 폰 고르기(서병기 우선·임성희 예비)와 카드 승인한도 초과 때 1회 전환.

실결제·폰 조작 없음: adb·키마스터 DB·pay·등록은 모두 가짜.
"""

import contextlib
import os
import sqlite3
from pathlib import Path

import pytest

from samba_agent.ops import money_pay_phone as pp
from samba_agent.ops import money_topup_fill as f
from samba_agent.ops import money_voucher_buy as buy
from samba_agent.ops import money_voucher_redeem as r
from samba_agent.ops import ssg_gift_accept as sga

SBG = 'R3CRA05HY3R'  # 서병기
LSH = sga.DEFAULT_PHONE  # 임성희

LIMIT = '롯데카드 승인한도 초과로 승인 거절'


# ─── 가짜 adb ───


class FakeAdb:
    """name -> (state, 실물 시리얼, 디지로카 설치 여부)."""

    def __init__(self, devs: dict[str, tuple[str, str, bool]]) -> None:
        self.devs = devs
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str]) -> tuple[int, str]:
        self.calls.append(list(args))
        if args == ['devices']:
            return 0, 'List of devices attached\n' + ''.join(f'{n}\t{v[0]}\n' for n, v in self.devs.items())
        if args[0] == '-s' and args[1] in self.devs:
            state, serial, pkg = self.devs[args[1]]
            if state != 'device':
                return 1, ''
            if 'getprop' in args:
                return 0, serial + '\n'
            if 'pm' in args:
                return 0, f'package:{pp.LCAC_PACKAGE}\n' if pkg else ''
        return 1, ''


KM = {pp.PRIMARY_LABEL: SBG, pp.FALLBACK_LABEL: LSH}


def test_primary_first_when_both_healthy():
    adb = FakeAdb({SBG: ('device', SBG, True), LSH: ('device', LSH, True)})
    plan = pp.choose_pay_phone(KM, adb)
    assert plan.chosen == SBG and plan.chosen_label == '서병기' and plan.fallback == LSH


def test_fallback_phone_when_primary_not_connected():
    adb = FakeAdb({LSH: ('device', LSH, True)})
    plan = pp.choose_pay_phone(KM, adb)
    assert plan.chosen == LSH and plan.chosen_label == '임성희' and plan.fallback is None


@pytest.mark.parametrize('state', ['offline', 'unauthorized'])
def test_primary_offline_or_unauthorized_uses_fallback(state):
    adb = FakeAdb({SBG: (state, SBG, True), LSH: ('device', LSH, True)})
    assert pp.choose_pay_phone(KM, adb).chosen == LSH


def test_primary_without_digiloca_uses_fallback():
    adb = FakeAdb({SBG: ('device', SBG, False), LSH: ('device', LSH, True)})
    plan = pp.choose_pay_phone(KM, adb)
    assert plan.chosen == LSH and plan.fallback is None


def test_both_down_chooses_nothing():
    plan = pp.choose_pay_phone(KM, FakeAdb({}))
    assert plan.chosen is None and plan.fallback is None
    # 연결은 됐어도 디지로카가 둘 다 없으면 마찬가지
    adb = FakeAdb({SBG: ('device', SBG, False), LSH: ('device', LSH, False)})
    assert pp.choose_pay_phone(KM, adb).chosen is None


def test_fallback_candidate_requires_healthy_fallback():
    adb = FakeAdb({SBG: ('device', SBG, True), LSH: ('device', LSH, False)})
    plan = pp.choose_pay_phone(KM, adb)
    assert plan.chosen == SBG and plan.fallback is None


def test_wireless_and_duplicate_connections_resolve_to_real_serial():
    # 같은 서병기 폰이 USB·무선(IP:포트)으로 둘 다 잡힘 — 한 대로 보고, 아무 쪽에서나 디지로카가 확인되면 정상
    adb = FakeAdb(
        {
            SBG: ('device', SBG, False),
            '192.168.0.9:5555': ('device', SBG, True),
            'adb-R5CR30LFATY-x._adb-tls-connect._tcp': ('device', LSH, True),
        }
    )
    t = pp.adb_transports(adb)
    assert set(t) == {SBG, LSH} and t[SBG] == [SBG, '192.168.0.9:5555']
    plan = pp.choose_pay_phone(KM, adb)
    assert plan.chosen == SBG and plan.fallback == LSH


def test_serial_lookalike_connection_name_is_not_trusted():
    # 연결 이름에 시리얼이 들어 있어도 기기가 대는 실물 시리얼이 다르면 그 폰이 아니다
    adb = FakeAdb({f'adb-{SBG}-x': ('device', 'OTHER12345', True)})
    assert pp.choose_pay_phone(KM, adb).chosen is None


# ─── 키마스터 ───


def _km_db(tmp_path: Path, rows: list[tuple[str, str]]) -> str:
    p = tmp_path / 'data.db'
    con = sqlite3.connect(p)
    con.execute('create table phones (id integer primary key, label text, serial text)')
    con.executemany('insert into phones(label, serial) values (?, ?)', rows)
    con.commit()
    con.close()
    return str(p)


def test_keymaster_exact_labels(tmp_path: Path):
    db = _km_db(tmp_path, [('서병기', SBG), ('임성희', LSH), ('서병기폰', 'WRONG'), ('임성희2', 'WRONG2')])
    assert pp.read_keymaster_phones(db) == {'서병기': SBG, '임성희': LSH}


@pytest.mark.parametrize('label', ['서병기', 'SM S916N', 'SM-S916N'])
def test_primary_phone_recognized_by_registered_name(tmp_path: Path, label: str):
    db = _km_db(tmp_path, [(label, SBG), ('임성희', LSH)])
    assert pp.read_keymaster_phones(db) == {'서병기': SBG, '임성희': LSH}


def test_primary_phone_names_with_different_serials_are_rejected(tmp_path: Path):
    db = _km_db(tmp_path, [('서병기', SBG), ('SM S916N', 'OTHER')])
    with pytest.raises(pp.PhonePickError):
        pp.read_keymaster_phones(db)


def test_ambiguous_primary_does_not_block_unambiguous_fallback(tmp_path: Path):
    db = _km_db(tmp_path, [('SM S916N', SBG), ('SM S916N', 'OTHER'), ('임성희', LSH)])
    assert pp.read_keymaster_phones(db) == {'임성희': LSH}


def test_ambiguous_fallback_does_not_block_unambiguous_primary(tmp_path: Path):
    db = _km_db(tmp_path, [('서병기', SBG), ('임성희', LSH), ('임성희', 'OTHER')])
    assert pp.read_keymaster_phones(db) == {'서병기': SBG}


def test_phone_shared_with_ambiguous_other_name_is_not_selected(tmp_path: Path):
    db = _km_db(tmp_path, [('서병기', SBG), ('서병기', 'OTHER'), ('임성희', SBG)])
    with pytest.raises(pp.PhonePickError):
        pp.read_keymaster_phones(db)


def test_keymaster_ambiguous_or_missing_fails_closed(tmp_path: Path):
    d1 = tmp_path / 'a'
    d1.mkdir()
    with pytest.raises(pp.PhonePickError):  # 같은 label 이 서로 다른 시리얼
        pp.read_keymaster_phones(_km_db(d1, [('서병기', SBG), ('서병기', 'X1')]))
    d2 = tmp_path / 'b'
    d2.mkdir()
    with pytest.raises(pp.PhonePickError):  # 두 label 이 같은 시리얼
        pp.read_keymaster_phones(_km_db(d2, [('서병기', SBG), ('임성희', SBG)]))
    d3 = tmp_path / 'c'
    d3.mkdir()
    assert pp.read_keymaster_phones(_km_db(d3, [('임성희', LSH)])) == {'임성희': LSH}
    with pytest.raises(pp.PhonePickError):  # DB 없음
        pp.read_keymaster_phones(str(tmp_path / 'nope.db'))


def test_known_file_survives_registry_sync_wiping_labels(tmp_path: Path):
    # [2026-12-22] 사람이 붙인 이름으로 한 번 확인되면 기억한다
    db = _km_db(tmp_path, [('서병기', SBG), ('임성희', LSH)])
    assert pp.read_keymaster_phones(db) == {'서병기': SBG, '임성희': LSH}
    assert pp.load_known_phones(pp.known_phones_path(db)) == {'서병기': SBG, '임성희': LSH}
    # 동기화가 이름표를 모델명으로 덮고 서병기 줄을 지우고, 'SM S916N' 을 엉뚱한 폰에 붙였다
    con = sqlite3.connect(db)
    con.execute('delete from phones')
    con.executemany(
        'insert into phones(label, serial) values (?, ?)',
        [('SM S916N', 'XCOVER5'), ('SM A426N', LSH), ('SM S901N', 'OTHER')],
    )
    con.commit()
    con.close()
    assert pp.read_keymaster_phones(db) == {'서병기': SBG, '임성희': LSH}


def test_exact_label_beats_known_file_and_updates_it(tmp_path: Path):
    db = _km_db(tmp_path, [('서병기', 'NEWPHONE'), ('SM S916N', SBG), ('임성희', LSH)])
    kp = pp.known_phones_path(db)
    Path(kp).write_text('{"서병기": "%s", "임성희": "%s"}' % (SBG, LSH), encoding='utf-8')
    assert pp.read_keymaster_phones(db) == {'서병기': 'NEWPHONE', '임성희': LSH}
    assert pp.load_known_phones(kp)['서병기'] == 'NEWPHONE'


def test_model_alias_alone_does_not_override_known_file(tmp_path: Path):
    db = _km_db(tmp_path, [('SM S916N', 'XCOVER5')])
    Path(pp.known_phones_path(db)).write_text('{"서병기": "%s"}' % SBG, encoding='utf-8')
    assert pp.read_keymaster_phones(db) == {'서병기': SBG}


def test_ambiguous_exact_label_uses_known_only_if_among_them(tmp_path: Path):
    db = _km_db(tmp_path, [('서병기', SBG), ('서병기', 'X1')])
    kp = pp.known_phones_path(db)
    Path(kp).write_text('{"서병기": "%s"}' % SBG, encoding='utf-8')
    assert pp.read_keymaster_phones(db) == {'서병기': SBG}
    Path(kp).write_text('{"서병기": "ELSEWHERE"}', encoding='utf-8')
    with pytest.raises(pp.PhonePickError):
        pp.read_keymaster_phones(db)


def test_broken_known_file_is_ignored(tmp_path: Path):
    db = _km_db(tmp_path, [('SM S916N', SBG)])
    Path(pp.known_phones_path(db)).write_text('{깨짐', encoding='utf-8')
    assert pp.read_keymaster_phones(db) == {'서병기': SBG}


def test_keymaster_without_fallback_label_is_primary_only(tmp_path: Path):
    d = tmp_path / 'd'
    d.mkdir()
    km = pp.read_keymaster_phones(_km_db(d, [('서병기', SBG)]))
    adb = FakeAdb({SBG: ('device', SBG, True), LSH: ('device', LSH, True)})
    plan = pp.choose_pay_phone(km, adb)
    assert plan.chosen == SBG and plan.fallback is None


# ─── 한도 초과 증거 ───


@pytest.mark.parametrize(
    'text',
    [
        '롯데카드 승인한도 초과',
        '카드 한도가 초과되었습니다',
        '카드한도 초과로 승인이 거절되었습니다',
        '이용 한도를 초과하여 결제할 수 없습니다',
    ],
)
def test_limit_evidence_explicit(text):
    assert pp.limit_evidence([text])


@pytest.mark.parametrize(
    'text',
    [
        '',
        '승인 거절',
        '카드 승인이 거절되었습니다',
        '구매한도 초과',
        '상품권 구매 한도를 초과했습니다',
        '가맹점 한도 초과로 승인 불가',
        '이상거래로 의심되어 거래정지 — 승인한도 초과',
        '인증 실패(비밀번호 오류)',
        '결제 불명 — 결과 확인불가',
        '한도',
    ],
)
def test_limit_evidence_not_enough(text):
    assert pp.limit_evidence([text]) is None


# ─── 전환 판단 ───


def _ps(**kw) -> dict:  # type: ignore[no-untyped-def]
    # phone_serial·phone_refused: 승인 도구에 폰 시리얼을 실어 보냈고 도구가 거절로 답했다는 표시(money_voucher_buy 가 채움)
    return {
        'result': buy.R_NOT_PAID,
        'order_no': None,
        'phone_detail': LIMIT,
        'phone_serial': SBG,
        'phone_refused': True,
        **kw,
    }


def test_switch_decide_only_when_confirmed_and_explicit():
    sw = pp.PhoneSwitch(current=SBG, fallback=LSH)
    assert sw.decide(_ps(), True)[0] == LSH
    assert sw.decide(_ps(), False)[0] is None  # 미결제 확정 아님
    assert sw.decide(_ps(order_no='2026'), True)[0] is None  # 주문번호 있음
    assert sw.decide(_ps(phone_detail='승인 거절'), True)[0] is None  # 증거 약함
    assert sw.decide(_ps(phone_detail='구매 한도 초과'), True)[0] is None
    assert pp.PhoneSwitch(current=SBG, fallback=None).decide(_ps(), True)[0] is None


def test_switch_only_once():
    sw = pp.PhoneSwitch(current=SBG, fallback=LSH)
    assert sw.commit() == LSH and sw.current == LSH
    assert sw.decide(_ps(), True)[0] is None
    with pytest.raises(pp.PhonePickError):
        sw.commit()


# ─── Filler 통합(가짜 결제·등록) ───


class Reg:
    def __init__(self, bals: dict[str, int | None]) -> None:
        self.bals = dict(bals)

    def balance(self, acc: str) -> int | None:
        return self.bals.get(acc)


class Note:
    def __init__(self) -> None:
        self.posts: list[str] = []

    def post(self, text: str) -> bool:
        self.posts.append(text)
        return True


class Script:
    def __init__(self, reg: Reg, pays: list[dict]) -> None:
        self.reg, self.pays = reg, pays
        self.forces: list[bool] = []
        self.phones: list[str] = []  # pay 를 부른 순간의 결제 폰(환경값)
        self.slept: list[float] = []
        self.redeems = 0
        self.after_redeem = None  # 등록이 끝난 직후 부르는 시험용 훅(폰 연결 상태를 바꾼다)

    def pay(self, force: bool) -> dict:
        self.forces.append(force)
        self.phones.append(os.environ.get('SAMBA_PAY_PHONE', ''))
        return self.pays.pop(0)

    def redeem_link(self, reg, acc, order_no, **kw):  # type: ignore[no-untyped-def]
        before = reg.bals[acc]
        reg.bals[acc] = before + 70_000
        self.redeems += 1
        if self.after_redeem is not None:
            self.after_redeem(self.redeems)
        return r.RedeemResult(
            True, r.R_REDEEMED, 'ok', last4=None, before=before, after=before + 70_000, submitted=True
        )


def _paid(i: int) -> dict:
    return {'result': buy.R_SUCCESS, 'order_no': f'2026120110000000{i:02d}'}


def _limit_decline(serial: str = SBG) -> dict:
    return _ps(reason='폰 승인 실패 후 사람 입력 시간 만료', phone_serial=serial)


def _filler(tmp_path: Path, pays: list[dict], max_count: int = 5, bal: int = 1_000_000, **kw):  # type: ignore[no-untyped-def]
    reg = Reg({'edelvise06': bal})
    sc = Script(reg, pays)
    note = Note()
    fl = f.Filler(
        reg=reg,
        phone=None,
        notify=note,
        accounts=['edelvise06'],
        max_count=max_count,
        pay=sc.pay,
        redeem_link_fn=sc.redeem_link,
        send_via='link',
        live_balance=True,
        state_path=tmp_path / 'st.json',
        progress_path=tmp_path / 'p.jsonl',
        sleep=sc.slept.append,
        **kw,
    )
    return fl, sc, note


def _run_with_switch(fl, sc, sw, monkeypatch):  # type: ignore[no-untyped-def]
    """main 이 하는 일과 같은 흐름 — 전환 요청이 오면 환경값을 바꾸고 같은 Filler 로 이어 돈다."""
    monkeypatch.setenv('SAMBA_PAY_PHONE', sw.current)
    out = fl.run()
    if fl.switch_to:
        monkeypatch.setenv('SAMBA_PAY_PHONE', sw.commit())
        out = fl.run()
    return out


def test_limit_decline_switches_once_and_shares_paid_count(tmp_path: Path, monkeypatch):
    sw = pp.PhoneSwitch(current=SBG, fallback=LSH)
    # 서병기 1장 결제 → 한도 초과 미결제 → 임성희로 전환 → 이어서 1장(상한 2장에서 멈춤)
    fl, sc, note = _filler(tmp_path, [_paid(1), _limit_decline(), _paid(2)], max_count=2, phone_switch=sw)
    out = _run_with_switch(fl, sc, sw, monkeypatch)
    assert sc.phones == [SBG, SBG, LSH]
    assert out['paid'] == 2 and out['result'] == f.RESULT_BUDGET
    assert fl.paid == 2 and len(fl.orders) == 2
    assert sc.forces == [False, True, True]  # 직전 장 등록 확인이 전환 뒤에도 이어진다
    assert sum(1 for p in note.posts if '한 번 전환' in p) == 1
    assert fl.reg.bals['edelvise06'] == 1_000_000 + 2 * 70_000  # 두 장 모두 같은 계정에 등록


def test_second_limit_decline_after_switch_stops(tmp_path: Path, monkeypatch):
    sw = pp.PhoneSwitch(current=SBG, fallback=LSH)
    fl, sc, _n = _filler(tmp_path, [_limit_decline(), _limit_decline(), _paid(9)], phone_switch=sw)
    out = _run_with_switch(fl, sc, sw, monkeypatch)
    assert out['result'] == '중단' and '카드 거절·한도' in out['reason']
    assert sc.phones == [SBG, LSH]  # 두 번째 전환 없음, 세 번째 결제 시도도 없음
    assert fl.paid == 0


def test_fixed_phone_cap_not_reset_by_switch(tmp_path: Path, monkeypatch):
    sw = pp.PhoneSwitch(current=SBG, fallback=LSH)
    fl, sc, _n = _filler(tmp_path, [_paid(1), _limit_decline(), _paid(2), _paid(3)], max_count=2, phone_switch=sw)
    _run_with_switch(fl, sc, sw, monkeypatch)
    assert fl.paid == 2 and len(sc.pays) == 1  # 3번째 paid 는 쓰이지 않음(상한 2장)


@pytest.mark.parametrize(
    'decline',
    [
        {'result': buy.R_NOT_PAID, 'order_no': None, 'phone_detail': '카드 승인 거절'},  # 애매한 거절
        {'result': buy.R_NOT_PAID, 'order_no': None, 'reason': '구매한도 초과 안내'},  # 구매한도
        {'result': buy.R_NOT_PAID, 'order_no': None, 'phone_detail': '이상거래 — 승인한도 초과'},
        {'result': buy.R_NOT_PAID, 'order_no': None, 'phone_detail': '인증 실패'},
    ],
)
def test_ambiguous_declines_do_not_switch(tmp_path: Path, monkeypatch, decline):
    sw = pp.PhoneSwitch(current=SBG, fallback=LSH)
    fl, sc, _n = _filler(tmp_path, [decline, _paid(1)], max_count=1, phone_switch=sw)
    out = _run_with_switch(fl, sc, sw, monkeypatch)
    assert fl.switch_to is None and not sw.switched
    assert set(sc.phones) == {SBG} and out['result'] != '전환'  # 인증 실패 같은 일반 미결제는 같은 폰으로 재시도


def test_unconfirmed_payment_never_switches(tmp_path: Path, monkeypatch):
    # 결제 여부 불명(확인불가) — 한도 문구가 있어도 전환하지 않고 멈춘다(재판정 없음 → 불명 유지)
    sw = pp.PhoneSwitch(current=SBG, fallback=LSH)
    unknown = {'result': buy.R_UNKNOWN, 'order_no': None, 'phone_detail': LIMIT}
    fl, sc, _n = _filler(tmp_path, [unknown, _paid(1)], phone_switch=sw)
    out = _run_with_switch(fl, sc, sw, monkeypatch)
    assert out['result'] == '중단' and '확인불가' in out['reason'] and not sw.switched and sc.phones == [SBG]
    # 승인 단계 중단(approving)도 불명 — 전환 없음
    sw2 = pp.PhoneSwitch(current=SBG, fallback=LSH)
    mid = {'result': buy.R_ABORT, 'last_step': 'approving', 'order_no': None, 'phone_detail': LIMIT}
    fl2, sc2, _n2 = _filler(tmp_path, [mid, _paid(1)], phone_switch=sw2)
    out2 = _run_with_switch(fl2, sc2, sw2, monkeypatch)
    assert out2['result'] == '중단' and not sw2.switched and sc2.phones == [SBG]


def test_paid_with_limit_text_never_switches(tmp_path: Path, monkeypatch):
    sw = pp.PhoneSwitch(current=SBG, fallback=LSH)
    weird = {'result': buy.R_NOT_PAID, 'order_no': '2026120199', 'phone_detail': LIMIT}
    fl, sc, _n = _filler(tmp_path, [weird, _paid(1)], phone_switch=sw)
    _run_with_switch(fl, sc, sw, monkeypatch)
    assert not sw.switched and sc.phones == [SBG]


def test_no_switch_when_switch_not_opted_in(tmp_path: Path, monkeypatch):
    fl, sc, _n = _filler(tmp_path, [_limit_decline(), _paid(1)], phone_switch=None)
    monkeypatch.setenv('SAMBA_PAY_PHONE', SBG)
    out = fl.run()
    assert out['result'] == '중단' and fl.switch_to is None and len(sc.phones) == 1


def test_fallback_phone_already_chosen_has_no_switch(tmp_path: Path, monkeypatch):
    # 처음부터 임성희를 골랐으면(서병기 미연결) 한도 초과여도 더 옮길 곳이 없다
    sw = pp.PhoneSwitch(current=LSH, fallback=None)
    fl, sc, _n = _filler(tmp_path, [_limit_decline(), _paid(1)], phone_switch=sw)
    out = _run_with_switch(fl, sc, sw, monkeypatch)
    assert out['result'] == '중단' and sc.phones == [LSH]


# ─── 폰 상태 조회: 조회 실패 vs 실제 오프라인 ───


class FlakyAdb(FakeAdb):
    """조회 자체를 실패시킬 수 있는 가짜 adb. fail_devices/fail_getprop/fail_pm 이 켜지면 해당 호출이 비정상 종료."""

    def __init__(self, devs: dict[str, tuple[str, str, bool]]) -> None:
        super().__init__(devs)
        self.fail_devices = False
        self.fail_getprop = False
        self.fail_pm = False

    def __call__(self, args: list[str]) -> tuple[int, str]:
        if self.fail_devices and args == ['devices']:
            self.calls.append(list(args))
            return 1, ''
        if self.fail_getprop and 'getprop' in args:
            self.calls.append(list(args))
            return 1, ''
        if self.fail_pm and 'pm' in args:
            self.calls.append(list(args))
            return 1, ''
        return super().__call__(args)


def _nap(_s: float) -> None:
    return None


def test_probe_status_distinguishes_lookup_failure_from_offline():
    adb = FlakyAdb({SBG: ('device', SBG, True)})
    assert pp.probe_status(adb, SBG)[0] == pp.H_OK
    assert pp.probe_status(adb, LSH)[0] == pp.H_OFFLINE  # adb 는 정상 응답했고 그 폰만 없다
    adb.devs[LSH] = ('offline', LSH, True)
    assert pp.probe_status(adb, LSH)[0] == pp.H_OFFLINE
    adb.fail_devices = True
    assert pp.probe_status(adb, SBG)[0] == pp.H_UNKNOWN  # adb 자체가 실패 — 끊겼는지 모른다
    adb.fail_devices = False
    adb.fail_getprop = True
    assert pp.probe_status(adb, SBG)[0] == pp.H_UNKNOWN  # 기기는 보이는데 시리얼을 못 읽음
    adb.fail_getprop = False
    adb.fail_pm = True
    assert pp.probe_status(adb, SBG)[0] == pp.H_UNKNOWN  # 패키지 목록 조회 실패 ≠ 앱 없음
    adb.fail_pm = False
    adb.devs[SBG] = ('device', SBG, False)
    assert pp.probe_status(adb, SBG)[0] == pp.H_NO_APP


def test_prober_retries_lookup_failure_but_not_definite_offline():
    adb = FlakyAdb({})
    probe = pp.make_prober(adb, retries=2, sleep=_nap)
    assert probe(SBG)[0] == pp.H_OFFLINE
    assert sum(1 for c in adb.calls if c == ['devices']) == 1  # 확정 오프라인은 다시 안 본다
    adb.calls.clear()
    adb.fail_devices = True
    assert probe(SBG)[0] == pp.H_UNKNOWN
    assert sum(1 for c in adb.calls if c == ['devices']) == 3  # 첫 조회 + 재시도 2번


# ─── 결제 사이 폰 재점검(안전한 경계) ───


def _live_switch(adb: FakeAdb, *, current: str = SBG, fallback: str | None = LSH, reserve: str | None = LSH):  # type: ignore[no-untyped-def]
    return pp.PhoneSwitch(
        current=current, fallback=fallback, reserve=reserve, probe=pp.make_prober(adb, sleep=_nap)
    )


def test_primary_drops_after_first_charge_switches_before_next_pay(tmp_path: Path, monkeypatch):
    adb = FlakyAdb({SBG: ('device', SBG, True), LSH: ('device', LSH, True)})
    sw = _live_switch(adb)
    fl, sc, note = _filler(tmp_path, [_paid(1), _paid(2)], max_count=2, phone_switch=sw)
    sc.after_redeem = lambda n: adb.devs.pop(SBG) if n == 1 else None  # 첫 장 등록 뒤 서병기 끊김
    out = _run_with_switch(fl, sc, sw, monkeypatch)
    assert sc.phones == [SBG, LSH]  # 두 번째 장은 임성희폰으로 시작
    assert out['paid'] == 2 and out['result'] == f.RESULT_BUDGET and sw.switched
    assert sc.forces == [False, True]
    assert sum(1 for p in note.posts if '폰 재점검' in p and '한 번 전환' in p) == 1


def test_healthy_primary_stays_between_charges(tmp_path: Path, monkeypatch):
    adb = FlakyAdb({SBG: ('device', SBG, True), LSH: ('device', LSH, True)})
    sw = _live_switch(adb)
    fl, sc, _n = _filler(tmp_path, [_paid(1), _paid(2), _paid(3)], max_count=3, phone_switch=sw)
    out = _run_with_switch(fl, sc, sw, monkeypatch)
    assert sc.phones == [SBG, SBG, SBG] and not sw.switched and out['paid'] == 3


def test_spare_connected_later_is_used_for_limit_switch(tmp_path: Path, monkeypatch):
    # 시작 때 임성희 미연결(fallback None) → 첫 장 뒤 연결 → 서병기 한도 초과 → 임성희로 전환
    adb = FlakyAdb({SBG: ('device', SBG, True)})
    sw = _live_switch(adb, fallback=None)
    fl, sc, _n = _filler(tmp_path, [_paid(1), _limit_decline(), _paid(2)], max_count=2, phone_switch=sw)
    sc.after_redeem = lambda n: adb.devs.__setitem__(LSH, ('device', LSH, True)) if n == 1 else None
    out = _run_with_switch(fl, sc, sw, monkeypatch)
    assert sc.phones == [SBG, SBG, LSH] and sw.switched and out['paid'] == 2


def test_limit_switch_rechecks_spare_phone_right_before_switching(tmp_path: Path, monkeypatch):
    # 한도 초과 미결제가 확정됐지만 그 사이 임성희가 끊겼다 → 전환 안 하고 멈춘다(결제 재시도 없음)
    adb = FlakyAdb({SBG: ('device', SBG, True), LSH: ('device', LSH, True)})
    sw = _live_switch(adb)
    fl, sc, note = _filler(tmp_path, [_paid(1), _limit_decline(), _paid(2)], max_count=3, phone_switch=sw)

    def drop_lsh(n: int) -> None:
        if n == 1:
            adb.devs.pop(LSH)

    sc.after_redeem = drop_lsh
    out = _run_with_switch(fl, sc, sw, monkeypatch)
    assert out['result'] == '중단' and not sw.switched and fl.switch_to is None
    assert sc.phones == [SBG, SBG] and len(sc.pays) == 1  # 세 번째 결제 시도 없음
    assert any('한도 전환 못 함' in p for p in note.posts)


def test_both_phones_offline_between_charges_starts_no_payment(tmp_path: Path, monkeypatch):
    adb = FlakyAdb({SBG: ('device', SBG, True), LSH: ('device', LSH, True)})
    sw = _live_switch(adb)
    fl, sc, note = _filler(tmp_path, [_paid(1), _paid(2)], max_count=2, phone_switch=sw)
    sc.after_redeem = lambda n: (adb.devs.clear() if n == 1 else None)
    out = _run_with_switch(fl, sc, sw, monkeypatch)
    assert out['result'] == '중단' and '모두 사용 불가' in out['reason']
    assert sc.phones == [SBG] and fl.paid == 1 and not sw.switched
    assert len(sc.pays) == 1  # 두 번째 결제는 시작도 안 함


def test_lookup_failure_does_not_switch_or_pay(tmp_path: Path, monkeypatch):
    adb = FlakyAdb({SBG: ('device', SBG, True), LSH: ('device', LSH, True)})
    sw = _live_switch(adb)
    fl, sc, _n = _filler(tmp_path, [_paid(1), _paid(2)], max_count=2, phone_switch=sw)
    sc.after_redeem = lambda n: setattr(adb, 'fail_devices', True) if n == 1 else None
    out = _run_with_switch(fl, sc, sw, monkeypatch)
    assert out['result'] == '중단' and '조회 실패' in out['reason']
    assert not sw.switched and fl.switch_to is None and sc.phones == [SBG] and len(sc.pays) == 1


def test_primary_down_and_spare_lookup_fails_stops(tmp_path: Path, monkeypatch):
    # 서병기는 확정 오프라인, 임성희는 조회 실패 — 전환하지 않고 멈춘다
    adb = FlakyAdb({SBG: ('device', SBG, True), LSH: ('device', LSH, True)})
    sw = _live_switch(adb)
    fl, sc, _n = _filler(tmp_path, [_paid(1), _paid(2)], max_count=2, phone_switch=sw)

    def hook(n: int) -> None:
        if n == 1:
            adb.devs.pop(SBG)
            adb.devs[LSH] = ('device', LSH, True)
            adb.fail_getprop = True  # 남은 기기(임성희)의 시리얼 조회가 실패

    sc.after_redeem = hook
    out = _run_with_switch(fl, sc, sw, monkeypatch)
    assert out['result'] == '중단' and not sw.switched and len(sc.pays) == 1


def test_switch_only_once_per_round_even_if_spare_drops_later(tmp_path: Path, monkeypatch):
    adb = FlakyAdb({SBG: ('device', SBG, True), LSH: ('device', LSH, True)})
    sw = _live_switch(adb)
    fl, sc, _n = _filler(tmp_path, [_paid(1), _paid(2), _paid(3)], max_count=3, phone_switch=sw)

    def hook(n: int) -> None:
        if n == 1:
            adb.devs.pop(SBG)  # → 임성희로 전환
        if n == 2:
            adb.devs.pop(LSH)  # 임성희도 끊김, 서병기가 다시 붙어도 되돌아가지 않는다
            adb.devs[SBG] = ('device', SBG, True)

    sc.after_redeem = hook
    out = _run_with_switch(fl, sc, sw, monkeypatch)
    assert sc.phones == [SBG, LSH] and out['result'] == '중단' and fl.paid == 2 and len(sc.pays) == 1


def test_no_recheck_when_payment_or_registration_unsettled(tmp_path: Path, monkeypatch):
    # 결제 불명(확인불가)·등록 실패 — 재점검·전환 없이 그 자리에서 멈춘다
    class Spy:
        calls = 0

        def __call__(self, serial: str) -> tuple[str, str]:
            Spy.calls += 1
            return pp.H_OK, 'ok'

    spy = Spy()
    sw = pp.PhoneSwitch(current=SBG, fallback=LSH, reserve=LSH, probe=spy)
    unknown = {'result': buy.R_UNKNOWN, 'order_no': None}
    fl, sc, _n = _filler(tmp_path, [unknown, _paid(1)], phone_switch=sw)
    before = Spy.calls
    out = _run_with_switch(fl, sc, sw, monkeypatch)
    assert out['result'] == '중단' and len(sc.pays) == 1
    assert Spy.calls - before == 2  # 첫 결제 직전 한 번(현재 폰 + 예비폰)만, 불명 뒤에는 없음
    # 등록 실패
    Spy.calls = 0
    sw2 = pp.PhoneSwitch(current=SBG, fallback=LSH, reserve=LSH, probe=spy)
    fl2, sc2, _n2 = _filler(tmp_path, [_paid(1), _paid(2)], phone_switch=sw2)
    fl2.redeem_link_fn = lambda *a, **k: r.RedeemResult(False, r.R_MISMATCH, '잔액 불일치', before=1, after=1, submitted=True)
    out2 = _run_with_switch(fl2, sc2, sw2, monkeypatch)
    assert out2['result'] == '중단' and Spy.calls == 2 and len(sc2.pays) == 1


# ─── 한도 원인 검증 보강 ───


@pytest.mark.parametrize(
    'text',
    [
        '카드 승인한도 초과 시 결제가 거절될 수 있습니다',  # 가이드·조건문
        '승인한도 초과가 아닙니다',  # 부정문
        '카드 승인한도를 초과하지 않았습니다',
        '※ 안내: 카드 승인한도 초과 여부를 확인하세요',
        '예시) 승인한도 초과',
        '진행 중: 카드 한도 초과 확인',
        '롯데상품권 가맹점 한도 초과',
        '상품권 승인한도 초과',
    ],
)
def test_limit_evidence_rejects_guide_negation_and_merchant_text(text):
    assert pp.limit_evidence([text]) is None


def test_limit_evidence_is_per_clause():
    # 같은 글 안에 안내 문장과 실제 거절 문장이 같이 있으면 거절 문장만 본다
    assert pp.limit_evidence(['안내: 상품권 구매한도 초과 시 거절됩니다.\n카드 승인한도 초과로 승인 거절'])
    assert pp.limit_evidence(['안내: 카드 승인한도 초과 시 거절됩니다.\n승인이 거절되었습니다']) is None


def test_unattributed_screen_or_progress_log_does_not_switch_but_stops(tmp_path: Path, monkeypatch):
    # phone_get_screen(시리얼 무관)·진행 로그에만 한도 문구 — 전환하지 않고, 같은 폰으로 다시 시도하지도 않고 멈춘다
    screen_only = {
        'result': buy.R_NOT_PAID,
        'order_no': None,
        'reason': '폰 승인 실패 후 사람 입력 시간 만료',
        'phone_detail': 'refused: timeout',
        'phone_serial': SBG,
        'phone_refused': True,
        'phone_screen_after': '롯데카드 승인한도 초과로 승인 거절',
        'phone_steps': [('안내: 서비스 이용한도 초과 시 거절', False)],
    }
    sw = pp.PhoneSwitch(current=SBG, fallback=LSH)
    fl, sc, _n = _filler(tmp_path, [screen_only, _paid(1)], phone_switch=sw)
    out = _run_with_switch(fl, sc, sw, monkeypatch)
    assert not sw.switched and fl.switch_to is None and sc.phones == [SBG]
    assert out['result'] == '중단' and '카드 거절·한도' in out['reason']  # 미결제 재시도 루프가 한도를 무시하지 않는다


@pytest.mark.parametrize(
    'kw',
    [
        {'phone_serial': LSH},  # 다른 폰 응답
        {'phone_serial': None},  # 시리얼을 안 실은 요청의 응답
        {'phone_refused': False},  # 거절이 아닌 응답
        {'phone_detail': '서비스 이용한도 초과 안내'},  # 문구가 약함
        {'phone_detail': '롯데상품권 가맹점 승인한도 초과'},  # 가맹점·상품권
        {'phone_detail': 'refused: 카드 승인한도 초과 시 거절될 수 있음(안내)'},  # 안내문
    ],
)
def test_decide_requires_attributed_clear_card_limit(kw):
    sw = pp.PhoneSwitch(current=SBG, fallback=LSH)
    assert sw.decide(_ps(**kw), True)[0] is None
    assert sw.decide(_ps(), True)[0] == LSH  # 대조: 정상 증거는 전환


def test_reason_alone_never_switches():
    # reason 에는 주문서 화면 안내 같은 글이 섞일 수 있다 — 한도 문구가 reason 에만 있으면 전환 근거가 아니다
    sw = pp.PhoneSwitch(current=SBG, fallback=LSH)
    ps = _ps(phone_detail='refused: timeout', reason='결제창 거절·한도 안내 — 카드 승인한도 초과')
    assert sw.decide(ps, True)[0] is None


# ─── main: 폰 고르기·환경값·충돌 ───


@contextlib.contextmanager
def _boom(*a, **k):  # type: ignore[no-untyped-def]
    raise RuntimeError('세션 안 엶(시험)')
    yield


def test_main_auto_phone_needs_slot_verify_and_no_manual_phone(capsys, monkeypatch):
    base = ['--auto-pay-phone', '--live-balance', '--max-count', '1']
    assert f.main(base) == 2  # --slot-first-verify 없음
    assert f.main([*base, '--slot-first-verify', '--phone', SBG]) == 2  # --phone 과 함께 못 씀
    assert f.main(['--auto-pay-phone', '--slot-first-verify', '--max-count', '1']) == 2  # --live-balance 없음
    capsys.readouterr()


def test_main_both_phones_down_starts_nothing(capsys, monkeypatch):
    monkeypatch.setattr(f, 'pick_auto_pay_phone', lambda *a, **k: '결제 폰 없음 — 둘 다 연결 안 됨')
    monkeypatch.setattr(f.redeem, 'window_session', _boom)
    rc = f.main(['--auto-pay-phone', '--slot-first-verify', '--live-balance', '--max-count', '1'])
    assert rc == 4
    assert '결제 폰 없음' in capsys.readouterr().out


def test_main_sets_chosen_phone_env_and_explicit_flag(capsys, monkeypatch):
    monkeypatch.setenv('SAMBA_PAY_PHONE', 'stale')
    monkeypatch.setenv('SAMBA_PAY_PHONE_EXPLICIT', '')
    monkeypatch.setenv(buy.ENV_RECIPIENT_NAME, '시험')
    monkeypatch.setattr(f, 'pick_auto_pay_phone', lambda *a, **k: pp.PhoneSwitch(current=LSH, fallback=None))
    monkeypatch.setattr(f.redeem, 'window_session', _boom)
    f.main(['--auto-pay-phone', '--slot-first-verify', '--live-balance', '--max-count', '1'])
    assert os.environ['SAMBA_PAY_PHONE'] == LSH  # 임성희여도 명시값
    assert os.environ['SAMBA_PAY_PHONE_EXPLICIT'] == '1'
    capsys.readouterr()
    monkeypatch.setenv('SAMBA_PAY_PHONE_EXPLICIT', '')


def test_pick_auto_pay_phone_end_to_end_with_fakes(tmp_path: Path, capsys):
    db = _km_db(tmp_path, [('서병기', SBG), ('임성희', LSH)])
    adb = FakeAdb({SBG: ('device', SBG, True), LSH: ('device', LSH, True)})
    sw = f.pick_auto_pay_phone(db, adb)
    assert isinstance(sw, pp.PhoneSwitch) and sw.current == SBG and sw.fallback == LSH
    down = f.pick_auto_pay_phone(db, FakeAdb({}))
    assert isinstance(down, str) and '결제 시작 안 함' in down
    bad = f.pick_auto_pay_phone(str(tmp_path / 'none.db'), adb)
    assert isinstance(bad, str)
    err = capsys.readouterr().err
    assert SBG not in err and LSH not in err  # 시리얼은 끝 4자리만 로그


# ─── 승인 요청에 폰 시리얼이 실제로 실린다 ───


class _Res:
    def __init__(self, result: str) -> None:
        self.result = result
        self.steps: list = []


class Bridge:
    def __init__(self) -> None:
        self.approve_args: dict | None = None

    def call(self, name: str, **kw: object) -> _Res:
        if name == 'phone_approve_payment':
            self.approve_args = dict(kw)
            return _Res('refused: dry-run (typed 1 digits then cancelled)')
        if name == 'list_tabs':
            return _Res('[{"id": "p1", "kind": "popup"}, {"id": "t1", "kind": "tab"}]')
        if name == 'phone_get_screen':
            return _Res('screen')
        if str(kw.get('code') or '') == buy._LOTTECARD_CODE_JS:
            return _Res('{"code": "1234567", "left": "09:30"}')
        if 'order-detail' in str(kw.get('code') or ''):
            return _Res('{"ok": true, "nos": []}')
        return _Res('{}')


def _approve_args(tmp_path: Path) -> dict | None:
    from datetime import datetime, timedelta, timezone

    b = Bridge()
    run = buy._new_run('pay')
    run['pay_click_kst'] = run['started_kst']
    rn = buy.Runner(b, 'pay', 'link', 1, buy.Notifier(False, None), tmp_path / 's.json', run, dry_run_digits=1)  # type: ignore[arg-type]
    rn.pay_lottecard([], datetime(2026, 12, 1, 10, 0, tzinfo=timezone(timedelta(hours=9))))
    return b.approve_args


def test_approve_request_carries_phone_serial_by_rule(tmp_path: Path, monkeypatch):
    # 기본: 임성희 + 명시 안 함 → 예전처럼 안 넘김(앱 기본 분기)
    monkeypatch.setenv('SAMBA_PAY_PHONE', LSH)
    monkeypatch.setenv('SAMBA_PAY_PHONE_EXPLICIT', '')
    a = _approve_args(tmp_path)
    assert a is not None and 'phoneSerial' not in a
    # 다른 폰이면 넘김
    monkeypatch.setenv('SAMBA_PAY_PHONE', SBG)
    assert (_approve_args(tmp_path) or {}).get('phoneSerial') == SBG
    # 임성희를 '명시'하면 넘김 → 앱이 키마스터 담당 폰(서병기)으로 새지 않는다
    monkeypatch.setenv('SAMBA_PAY_PHONE', LSH)
    monkeypatch.setenv('SAMBA_PAY_PHONE_EXPLICIT', '1')
    assert (_approve_args(tmp_path) or {}).get('phoneSerial') == LSH


def test_manual_phone_option_for_default_phone_is_explicit(monkeypatch, capsys):
    monkeypatch.setenv('SAMBA_PAY_PHONE', 'x')
    monkeypatch.setenv('SAMBA_PAY_PHONE_EXPLICIT', '')
    assert f.main(['--phone', LSH, '--accounts', 'nobody', '--plan']) == 2
    assert os.environ['SAMBA_PAY_PHONE'] == LSH and os.environ.get('SAMBA_PAY_PHONE_EXPLICIT') == '1'
    monkeypatch.setenv('SAMBA_PAY_PHONE_EXPLICIT', '')
    capsys.readouterr()
