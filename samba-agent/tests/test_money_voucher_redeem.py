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
            submit if submit is not None else {'ok': True, 'clicked': True, 'history_verified': True, 'msg': ''}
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
        if '마이페이지 무신사머니 버튼' in code:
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
    b = FakeBridge([1_000_000] * 4, submit={'ok': True, 'clicked': True, 'history_verified': False})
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
    b = FakeBridge([1_000_000, 1_500_000], submit={'ok': True, 'clicked': True, 'history_verified': False})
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


# ─── 링크로 보내기(가짜 브릿지) ───

TOKEN = 'P1234567890123ABCDEF'
GATE = 'https://www.musinsa.com/member/gate-payment/voucher/' + TOKEN
ONELINK = (
    'https://musinsa.onelink.me/ZZUO?af_dp=musinsaad%3A%2F%2Fweb%3Flink%3D'
    + 'https%253A%252F%252Fwww.musinsa.com%252Fmember%252Fgate-payment%252Fvoucher%252F'
    + TOKEN
    + '&af_web_dp=https%3A%2F%2Fwww.musinsa.com%2Fmember%2Fgate-payment%2Fvoucher%2F'
    + TOKEN
    + '&deep_link_value=webview&pid=x'
)
ORDER = '202612011018200002'


def _view(
    order: str = ORDER, link: str = ONELINK, share: bool = True, state: str = '구매 완료'
) -> dict:
    return {
        'result': 'SUCCESS',
        'orderList': {
            'orderNo': order,
            'orderOptionList': [
                {
                    'isDigitalVoucher': True,
                    'orderStateText': state,
                    'voucherLink': link,
                    'buttonStatus': {'digitalVoucherShareEnabled': share},
                }
            ],
        },
    }


def _fetch_reply(data: dict) -> str:
    import base64

    raw = base64.b64encode(json.dumps(data, ensure_ascii=False).encode('utf-8')).decode()
    return json.dumps({'ok': True, 'bytes': 1, 'type': 'application/json', 'b64': raw})


def test_gate_url_from_onelink_and_direct():
    assert r.gate_url_from(ONELINK) == GATE
    assert r.gate_url_from(GATE) == GATE
    assert r.gate_url_from('https://evil.example.com/member/gate-payment/voucher/' + TOKEN) is None
    assert (
        r.gate_url_from('https://musinsa.onelink.me/ZZUO?af_web_dp=https%3A%2F%2Fevil.com%2Fx')
        is None
    )
    assert r.gate_url_from('') is None


def test_parse_order_view():
    v = r.parse_order_view(_view(), ORDER)
    assert v.url == GATE and v.share_enabled and v.state_text == '구매 완료'
    # repr·str 에는 토큰이 없다
    assert TOKEN not in repr(v) and TOKEN not in str(v)
    assert str(v) == 'https://www.musinsa.com/member/gate-payment/voucher/…'
    assert not r.parse_order_view(_view(share=False, state='사용 완료'), ORDER).share_enabled
    for bad in (
        _view(order='202612010000000000'),
        _view(link=''),
        _view(link='https://x.com/a'),
        {},
    ):
        with pytest.raises(r.RedeemError) as e:
            r.parse_order_view(bad, ORDER)
        assert TOKEN not in str(e.value)
    not_voucher = _view()
    not_voucher['orderList']['orderOptionList'][0]['isDigitalVoucher'] = False
    with pytest.raises(r.RedeemError):
        r.parse_order_view(not_voucher, ORDER)


def test_scrub_hides_link_token_and_transaction_key():
    txt = (
        f'열기 {GATE} → https://money.musinsapayments.com/voucher/external?transactionKey={TOKEN}'
        f'&a=1 / {ONELINK}'
    )
    out = r.scrub(txt)
    assert TOKEN not in out and 'transactionKey=…' in out and 'gate-payment/voucher/…' in out
    assert r.mask_link(GATE) == 'https://www.musinsa.com/member/gate-payment/voucher/…'
    assert r.mask_link('엉터리') == '<링크 아님>'


def test_decode_fetch():
    import base64

    assert r.decode_fetch(_fetch_reply({'a': 1})) == {'a': 1}
    with pytest.raises(r.RedeemError):
        r.decode_fetch('HTTP 401')
    html = base64.b64encode(b'<html>login</html>').decode()
    with pytest.raises(r.RedeemError):
        r.decode_fetch(json.dumps({'ok': True, 'b64': html}))


class LinkBridge:
    """링크 방식 가짜 브릿지: 주문 상세 열기·fetch_url·링크 등록·잔액."""

    def __init__(
        self,
        balances: list[int | None],
        views: list[object] | None = None,
        submit: dict | None = None,
        submit_error: bool = False,
    ) -> None:
        self.balances = list(balances)
        self.views = list(views) if views is not None else [_view()]
        self.submit_reply = (
            submit
            if submit is not None
            else {'ok': True, 'clicked': True, 'confirm': False, 'last4': 'ABCD', 'history_verified': True, 'msg': '완료'}
        )
        self.submit_error = submit_error
        self.calls: list[tuple[str, dict]] = []
        self.closed: list[str] = []

    def call(self, name: str, **kw: object) -> _Res:
        from samba_agent.bridge.client import BridgeError, FailReason

        self.calls.append((name, dict(kw)))
        if name == 'list_tabs':
            return _Res('[{"id": "t9", "kind": "tab"}]')
        if name == 'close_tab':
            self.closed.append(str(kw.get('id')))
            return _Res('ok')
        if name == 'fetch_url':
            v = self.views.pop(0) if self.views else 'HTTP 500'
            return _Res(_fetch_reply(v) if isinstance(v, dict) else str(v))
        code = str(kw.get('code') or '')
        if 'const PROFILE=' in code:
            b = self.balances.pop(0) if self.balances else None
            return _Res(json.dumps({'verified': b is not None, 'balance': b}))
        if '주문 상세|주문번호' in code:
            return _Res(json.dumps({'ok': True, 'tab': 'd1'}))
        if 'const LINK =' in code:
            if self.submit_error:
                raise BridgeError(FailReason.BRIDGE_DOWN, '응답 없음', 500)
            return _Res(json.dumps(self.submit_reply))
        return _Res('{}')

    def codes(self, needle: str) -> list[str]:
        return [
            str(kw.get('code'))
            for n, kw in self.calls
            if n == 'run_js' and needle in str(kw.get('code'))
        ]


def _link_redeem(tmp_path: Path, b: LinkBridge, account: str = 'edelvise06', **kw):  # type: ignore[no-untyped-def]
    return r.redeem_link_once(
        r.Registrar(b),  # type: ignore[arg-type]
        account,
        ORDER,
        state_path=tmp_path / 'st.json',
        sleep=lambda s: None,
        **kw,
    )


def test_link_redeem_checks_chosen_amount_and_records_it(tmp_path):
    bridge = LinkBridge([1_000_000, 1_500_000])
    reg = r.Registrar(bridge, amount=500_000)
    result = r.redeem_link_once(reg, 'edelvise06', ORDER, amount=500_000,
                                state_path=tmp_path / 'st.json', sleep=lambda _: None)
    assert result.ok
    assert r.load_state(tmp_path / 'st.json')['redeemed'][-1]['amount'] == 500_000
    assert '무신사머니 50만원 상품권' in bridge.codes('const LINK =')[0]


def test_link_redeem_does_not_exceed_balance_target(tmp_path):
    bridge = LinkBridge([1_600_000])
    reg = r.Registrar(bridge, amount=500_000)
    result = r.redeem_link_once(reg, 'edelvise06', ORDER, amount=500_000,
                                state_path=tmp_path / 'st.json', sleep=lambda _: None)
    assert not result.ok
    assert not bridge.codes('const LINK =')


def test_voucher_link_reads_api_in_buyer_tab_and_closes_it():
    b = LinkBridge([])
    v = r.Registrar(b).voucher_link(ORDER)  # type: ignore[arg-type]
    assert v.url == GATE
    opened = b.codes('주문 상세|주문번호')[0]
    assert '"edelvise06"' in opened and ORDER in opened
    fetch = next(kw for n, kw in b.calls if n == 'fetch_url')
    assert fetch['url'] == 'https://www.musinsa.com/order-service/my/order/get_order_view/' + ORDER
    assert b.closed == ['d1']
    with pytest.raises(r.RedeemError):
        r.Registrar(b).voucher_link('12345')  # type: ignore[arg-type]


def test_get_link_retries_until_link_appears():
    b = LinkBridge([], views=[_view(link=''), 'HTTP 502', _view()])
    slept: list[float] = []
    v = r.get_link(r.Registrar(b), ORDER, tries=4, gap_s=7, sleep=slept.append)  # type: ignore[arg-type]
    assert v.url == GATE and slept == [7, 7]
    b2 = LinkBridge([], views=[_view(link='')] * 3)
    with pytest.raises(r.RedeemError) as e:
        r.get_link(r.Registrar(b2), ORDER, tries=3, gap_s=0, sleep=lambda s: None)  # type: ignore[arg-type]
    assert '링크 없음' in str(e.value)


def test_redeem_link_success_records_order_without_link(tmp_path: Path):
    b = LinkBridge([1_000_000, 1_070_000])
    res = _link_redeem(tmp_path, b, account='cannonfort')
    assert res.ok and res.result == r.R_REDEEMED and res.last4 == 'ABCD'
    assert res.before == 1_000_000 and res.after == 1_070_000 and res.submitted
    sub = b.codes('const LINK =')[0]
    # 링크는 대상 계정 프로필로 연다
    assert json.dumps(GATE) in sub and '"cannonfort"' in sub
    st = (tmp_path / 'st.json').read_text(encoding='utf-8')
    assert ORDER in st and TOKEN not in st and 'gate-payment' not in st
    assert r.orders_from_state(r.load_state(tmp_path / 'st.json')) == {ORDER}
    # 같은 주문은 다시 등록하지 않는다
    b2 = LinkBridge([1_070_000, 1_140_000])
    again = _link_redeem(tmp_path, b2, account='cannonfort')
    assert not again.ok and '이미 등록' in again.reason and not b2.codes('const LINK =')


def test_redeem_link_share_disabled_or_no_link_does_not_submit(tmp_path: Path):
    b = LinkBridge([1_000_000], views=[_view(share=False, state='사용 완료')])
    res = _link_redeem(tmp_path, b)
    assert not res.ok and not res.submitted and '사용 완료' in res.reason
    assert not b.codes('const LINK =')
    b2 = LinkBridge([1_000_000], views=['HTTP 401'])
    res2 = _link_redeem(tmp_path, b2, link_tries=1)
    assert not res2.ok and '링크 얻기' in res2.reason and not b2.codes('const LINK =')


def test_redeem_link_needs_before_balance(tmp_path: Path):
    b = LinkBridge([None])
    res = _link_redeem(tmp_path, b)
    assert not res.ok and not res.submitted and not b.codes('const LINK =')


def test_redeem_link_screen_problem_not_clicked(tmp_path: Path):
    b = LinkBridge(
        [1_000_000],
        submit={
            'ok': False,
            'clicked': False,
            'why': '번호가 채워진 입력칸 없음',
            'msg': f'이미 등록된 상품권 transactionKey={TOKEN}',
        },
    )
    res = _link_redeem(tmp_path, b)
    assert not res.ok and not res.submitted and '등록 안 누름' in res.reason
    assert TOKEN not in res.reason
    assert r.load_state(tmp_path / 'st.json') == {'redeemed': []}


def test_redeem_link_needs_exact_voucher_even_when_refund_equals_face_value(tmp_path: Path):
    b = LinkBridge([1_000_000, 1_070_000], submit={'ok': True, 'clicked': True, 'history_verified': False})
    res = _link_redeem(tmp_path, b)
    assert not res.ok and res.result == r.R_MISMATCH and res.submitted
    # 브릿지 오류가 난 경우에도 같은 금액의 환불을 등록 성공으로 기록하지 않는다.
    b3 = LinkBridge([500_000, 570_000], submit_error=True)
    res3 = _link_redeem(tmp_path / 'x', b3)
    assert not res3.ok and res3.submitted and res3.last4 is None


@pytest.mark.parametrize('after', [1_209_500, 1_061_860, 1_000_000])
def test_verified_voucher_survives_other_money_movements(tmp_path, after):
    res = _link_redeem(tmp_path, LinkBridge([1_000_000, after, after, after]))
    assert res.ok and res.history_verified and res.after == after
    assert r.load_state(tmp_path / 'st.json')['redeemed'][-1]['history_verified'] is True


def test_refund_fills_account_before_submit(tmp_path):
    bridge = LinkBridge([1_950_000])
    res = _link_redeem(tmp_path, bridge)
    assert not res.submitted and not bridge.codes('const LINK =')


def test_link_submit_js_returns_no_link_or_number():
    js = r._LINK_SUBMIT_JS
    tail = js.split('return JSON.stringify({ok:true')[1]
    assert 'LINK' not in tail and 'num,' not in tail and 'num}' not in tail
    assert 'hide(' in js and 'transactionKey=' in js


def test_main_link_stage_prints_masked_link(monkeypatch, capsys, tmp_path: Path):
    import contextlib

    b = LinkBridge([])

    @contextlib.contextmanager
    def fake_session(slack):  # type: ignore[no-untyped-def]
        yield r.Registrar(b), None  # type: ignore[arg-type]

    monkeypatch.setattr(r, 'window_session', fake_session)
    assert r.main(['--stage', 'link', '--order', ORDER, '--state', str(tmp_path / 's.json')]) == 0
    out = capsys.readouterr().out
    assert TOKEN not in out and 'onelink' not in out
    s = json.loads(out.strip().splitlines()[-1])
    assert s['result'] == r.R_LINK and s['link'].endswith('/member/gate-payment/voucher/…')
    assert s['share_enabled'] is True


def test_main_link_stage_requires_order(capsys):
    assert r.main(['--stage', 'link']) == 2
    assert r.main(['--stage', 'redeem-link', '--order', ORDER]) == 2
    assert '--account 필요' in capsys.readouterr().out
