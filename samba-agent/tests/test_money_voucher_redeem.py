"""무신사머니 상품권 번호 읽기·등록 — 번호 고르기·마스킹·카카오톡 방 찾기·잔액 판정(가짜 폰·브릿지)."""

import json
from dataclasses import dataclass
from pathlib import Path

import pytest

from samba_agent.ops import money_voucher_redeem as r

# 가짜 번호(실제 번호 아님)
N_OLD = 'AAAA-1111-2222-0001'
N_NEW = 'BBBB-3333-4444-0002'


@dataclass(frozen=True)
class N:
    text: str = ''
    desc: str = ''
    rid: str = ''
    x: int = 100
    y: int = 500


def body(num: str) -> str:
    return f'[무신사] 선물이 도착했어요\n무신사머니 7만원 상품권\n■ 상품권 번호 :  {num}'


ROOM_TITLE = N(text='무신사스토어', y=120)
TAB = N(desc='채팅', y=1530)


def room(*nums: str) -> list[N]:
    out = [ROOM_TITLE]
    for i, n in enumerate(nums):
        out.append(
            N(text='무신사머니 상품권', rid='com.kakao.talk:id/alimtalk_title', y=300 + i * 400)
        )
        out.append(N(text=body(n), y=400 + i * 400))
    return out


# ─── 번호 읽기·고르기·마스킹 ───


def test_find_vouchers_bottom_is_latest():
    vs = r.find_vouchers(room(N_OLD, N_NEW))
    assert [v.last4 for v in vs] == ['0001', '0002']
    assert vs[-1].number == N_NEW


def test_find_vouchers_spacing_and_offscreen():
    nodes = [N(text='■ 상품권 번호: CCCC - 5555 - 6666 - 0003', y=700), N(text=body(N_OLD), y=0)]
    vs = r.find_vouchers(nodes)
    assert len(vs) == 1 and vs[0].number == 'CCCC-5555-6666-0003'


def test_pick_skips_used_and_takes_lowest():
    vs = r.find_vouchers(room(N_OLD, N_NEW))
    assert r.pick_voucher(vs, []).last4 == '0002'
    assert r.pick_voucher(vs, ['0002']).last4 == '0001'
    assert r.pick_voucher(vs, ['0001', '0002']) is None


def test_voucher_masked_repr():
    v = r.find_vouchers(room(N_NEW))[0]
    assert N_NEW not in repr(v) and N_NEW not in str(v)
    assert '3333' not in repr(v)
    assert r.mask_voucher(N_NEW) == '****-****-****-0002'
    assert str(v) == '****-****-****-0002'


def test_scrub_hides_numbers():
    s = r.scrub(f'이미 등록된 상품권입니다 {N_NEW} / {r.normalize(N_OLD)}', [N_NEW])
    assert 'BBBB' not in s and '3333' not in s and 'AAAA' not in s
    assert '0002' in s and '0001' in s


# ─── 잔액 판정 ───


def test_judge_balance():
    assert r.judge_balance(1_000_000, 1_070_000)[0] is True
    ok, why = r.judge_balance(1_000_000, 1_000_000)
    assert not ok and '그대로' in why
    assert r.judge_balance(1_000_000, 1_140_000)[0] is False
    assert r.judge_balance(1_000_000, 1_069_999)[0] is False
    assert r.judge_balance(None, 1_070_000)[0] is False
    assert r.judge_balance(1_000_000, None)[0] is False


# ─── 상태 파일 ───


def test_state_only_last4(tmp_path: Path):
    p = tmp_path / 's.json'
    r.record(p, {'last4': '0002', 'account': 'cannonfort', 'submitted': True})
    assert r.used_from_state(r.load_state(p)) == {'0002'}
    with pytest.raises(ValueError):
        r.record(p, {'last4': N_NEW, 'submitted': True})
    assert N_NEW not in p.read_text(encoding='utf-8')


def test_parse_used():
    assert r._parse_used('0001, abcd,12345,') == {'0001', 'ABCD'}


# ─── 카카오톡 방 찾기(가짜 폰) ───


class FakePhone:
    """화면 목록을 차례로 돌려준다. 마지막 화면은 계속 유지."""

    def __init__(self, screens: list[list[N]]) -> None:
        self.screens = screens
        self.i = 0
        self.actions: list[str] = []

    def nodes(self) -> list[N]:
        s = self.screens[min(self.i, len(self.screens) - 1)]
        return s

    def _next(self, act: str) -> None:
        self.actions.append(act)
        self.i += 1

    def tap(self, x: int, y: int) -> None:
        self._next(f'tap{y}')

    def swipe_up(self) -> None:
        self._next('swipe')

    def key(self, code: str) -> None:
        self.actions.append(f'key{code}')
        if code != '3':
            self.i += 1

    def launch(self, package: str) -> None:
        self.actions.append('launch')


class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += s


def _reader(phone: FakePhone) -> r.KakaoReader:
    c = Clock()
    return r.KakaoReader(phone, sleep=c.sleep, clock=c)


LIST_NO_ROOM = [N(text='SSG닷컴', y=400), TAB]
LIST_WITH_ROOM = [N(text='SSG닷컴', y=400), N(text='무신사스토어', y=700), TAB]


def test_open_room_swipes_down_to_find():
    ph = FakePhone([LIST_NO_ROOM, LIST_NO_ROOM, LIST_WITH_ROOM, room(N_NEW)])
    rd = _reader(ph)
    v = rd.wait_new([], wait_s=0)
    assert v.last4 == '0002'
    # 채팅 탭 한 번, 쓸어 내리기 한 번, 방 줄 누르기, 끝나면 홈
    assert ph.actions == ['launch', 'tap1530', 'swipe', 'tap700', 'key3']


def test_open_room_not_found_fails():
    ph = FakePhone([LIST_NO_ROOM])
    with pytest.raises(r.RedeemError):
        _reader(ph).wait_new([], wait_s=0)
    assert ph.actions.count('swipe') == r.MAX_LIST_SWIPES
    assert ph.actions[-1] == 'key3'


def test_already_in_room():
    ph = FakePhone([room(N_OLD, N_NEW)])
    assert [v.last4 for v in _reader(ph).read_all()] == ['0001', '0002']
    assert ph.actions == ['launch', 'key3']


def test_wait_new_waits_for_unused_number():
    ph = FakePhone([room(N_OLD)])
    rd = _reader(ph)
    calls = {'n': 0}
    orig = ph.nodes

    def nodes() -> list[N]:
        calls['n'] += 1
        return room(N_OLD, N_NEW) if calls['n'] > 3 else orig()

    ph.nodes = nodes  # type: ignore[method-assign]
    v = rd.wait_new(['0001'], wait_s=60)
    assert v.last4 == '0002'


def test_wait_new_timeout():
    ph = FakePhone([room(N_OLD)])
    with pytest.raises(r.RedeemError, match='새 상품권 번호'):
        _reader(ph).wait_new(['0001'], wait_s=30)


# ─── 등록(가짜 브릿지) ───


class _Res:
    def __init__(self, result: str) -> None:
        self.result = result
        self.steps: list = []


class FakeBridge:
    def __init__(
        self, balances: list[int | None], form_ok: bool = True, submit: dict | None = None
    ) -> None:
        self.balances = list(balances)
        self.form_ok = form_ok
        self.submit_reply = (
            submit if submit is not None else {'ok': True, 'clicked': True, 'msg': ''}
        )
        self.codes: list[str] = []
        self.closed: list[str] = []

    def call(self, name: str, **kw: object) -> _Res:
        if name == 'list_tabs':
            return _Res('[{"id": "t1", "kind": "tab"}]')
        if name == 'close_tab':
            self.closed.append(str(kw.get('id')))
            return _Res('ok')
        code = str(kw.get('code') or '')
        self.codes.append(code)
        if 'const PROFILE=' in code:
            b = self.balances.pop(0) if self.balances else None
            return _Res(json.dumps({'verified': b is not None, 'balance': b}))
        if '등록/내역' in code:
            return _Res(
                json.dumps(
                    {
                        'ok': self.form_ok,
                        'tab': 't1',
                        'why': '' if self.form_ok else '등록하기 버튼 없음',
                    }
                )
            )
        if 'NUM =' in code:
            return _Res(json.dumps(self.submit_reply))
        return _Res('{}')


class FakePhoneSide:
    def __init__(self, nums: list[str]) -> None:
        self.nums = nums
        self.used_seen: list[set] = []

    def read_all(self) -> list[r.Voucher]:
        return [r.Voucher(n, i) for i, n in enumerate(self.nums)]

    def wait_new(self, used, wait_s=0):  # type: ignore[no-untyped-def]
        self.used_seen.append(set(used))
        v = r.pick_voucher(self.read_all(), used)
        if v is None:
            raise r.RedeemError('새 번호 없음')
        return v


def _redeem(tmp_path: Path, bridge: FakeBridge, phone: FakePhoneSide, used=()) -> r.RedeemResult:  # type: ignore[no-untyped-def]
    return r.redeem_once(
        r.Registrar(bridge),  # type: ignore[arg-type]
        phone,  # type: ignore[arg-type]
        'cannonfort',
        used,
        state_path=tmp_path / 'st.json',
        wait_s=0,
        sleep=lambda s: None,
    )


def test_redeem_success_by_balance(tmp_path: Path):
    b = FakeBridge([1_000_000, 1_070_000])
    res = _redeem(tmp_path, b, FakePhoneSide([N_OLD, N_NEW]), used=['0001'])
    assert res.ok and res.result == r.R_REDEEMED
    assert res.last4 == '0002' and res.before == 1_000_000 and res.after == 1_070_000
    # 번호는 하이픈 빼고 입력칸에만 들어갔다
    sub = next(c for c in b.codes if 'NUM =' in c)
    assert '"BBBB333344440002"' in sub
    st = (tmp_path / 'st.json').read_text(encoding='utf-8')
    assert '0002' in st and 'BBBB' not in st and '3333' not in st
    assert 't1' in b.closed


def test_redeem_balance_unchanged_is_mismatch(tmp_path: Path):
    b = FakeBridge([1_000_000, 1_000_000, 1_000_000, 1_000_000])
    res = _redeem(tmp_path, b, FakePhoneSide([N_NEW]))
    assert not res.ok and res.result == r.R_MISMATCH and res.submitted
    # 등록을 눌렀으니 같은 번호는 다음에 다시 넣지 않는다
    assert r.used_from_state(r.load_state(tmp_path / 'st.json')) == {'0002'}


def test_redeem_screen_text_success_not_trusted(tmp_path: Path):
    b = FakeBridge(
        [1_000_000, None, None, None],
        submit={'ok': True, 'clicked': True, 'msg': '등록이 완료되었습니다'},
    )
    res = _redeem(tmp_path, b, FakePhoneSide([N_NEW]))
    assert not res.ok and res.result == r.R_MISMATCH


def test_redeem_wrong_amount(tmp_path: Path):
    b = FakeBridge([1_000_000, 1_500_000])
    assert not _redeem(tmp_path, b, FakePhoneSide([N_NEW])).ok


def test_redeem_no_before_balance_does_not_submit(tmp_path: Path):
    b = FakeBridge([None])
    res = _redeem(tmp_path, b, FakePhoneSide([N_NEW]))
    assert not res.ok and not res.submitted
    assert not any('NUM =' in c for c in b.codes)


def test_redeem_form_missing_does_not_submit(tmp_path: Path):
    b = FakeBridge([1_000_000], form_ok=False)
    res = _redeem(tmp_path, b, FakePhoneSide([N_NEW]))
    assert not res.ok and not res.submitted and '등록 화면' in res.reason


def test_redeem_readback_mismatch_not_clicked(tmp_path: Path):
    b = FakeBridge(
        [1_000_000], submit={'ok': False, 'clicked': False, 'why': '입력값 되읽기 불일치'}
    )
    res = _redeem(tmp_path, b, FakePhoneSide([N_NEW]))
    assert not res.ok and not res.submitted and '등록 안 누름' in res.reason
    assert r.load_state(tmp_path / 'st.json') == {'redeemed': []}


def test_redeem_skips_numbers_from_state(tmp_path: Path):
    r.record(tmp_path / 'st.json', {'last4': '0002', 'submitted': True})
    ph = FakePhoneSide([N_OLD, N_NEW])
    b = FakeBridge([1_000_000, 1_070_000])
    res = _redeem(tmp_path, b, ph, used=['0001'])
    assert not res.ok and '번호 읽기' in res.reason
    assert ph.used_seen[-1] == {'0001', '0002'}


def test_redeem_unknown_account(tmp_path: Path):
    res = r.redeem_once(
        r.Registrar(FakeBridge([])),  # type: ignore[arg-type]
        FakePhoneSide([N_NEW]),  # type: ignore[arg-type]
        'someone',
        [],
        state_path=tmp_path / 'st.json',
    )
    assert not res.ok


def test_submit_js_never_presses_enter():
    # page.type 셋째 인자 true 는 엔터(제출) — 되읽기 전에 등록되면 안 된다
    assert 'page.type(parseInt(box[1]), NUM, false)' in r._SUBMIT_JS
    assert 'NUM' not in r._SUBMIT_JS.split('return JSON.stringify({ok:true')[1]
