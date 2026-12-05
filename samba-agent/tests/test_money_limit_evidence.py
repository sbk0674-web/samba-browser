"""일반 거절(refused: verify-failed/stuck/declined) + 같은 결제 롯데카드 팝업의 발급사 월한도 증거 테스트."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from samba_agent.ops import money_limit_evidence as ev
from samba_agent.ops import money_voucher_buy as m
from tests.test_money_voucher_buy import DoneBridge, _pin_runner, _Res, _since

LOTTE = 'https://sps.lottecard.co.kr/app/x'
OK_CARD = [('카드 확인: SKYPASS롯데 플래티넘 체크카드', True)]
PIN = [('결제창 숫자코드 입력', True), ('결제 비밀번호 입력(6자리)', True)]
STEPS = [('결제창 숫자코드 입력', True), *OK_CARD, *PIN[1:]]
MONTHLY = '월 이용한도를 초과하여 승인이 거절되었습니다.'


def _popup(text: str, url: str = LOTTE) -> dict:
    return {'url': url, 'title': '롯데카드', 'text': text}


def _call(reply='refused: verify-failed', steps=STEPS, serial='R3', dry=False, existing=None, popups=None):
    return ev.issuer_limit_class(
        reply=reply,
        steps=steps,
        phone_serial=serial,
        dry=dry,
        existing_class=existing,
        read_popups=lambda: popups if popups is not None else [_popup(MONTHLY)],
    )


def test_monthly_from_same_payment_popup():
    assert _call() == 'monthly'
    assert _call(reply='refused: stuck') == 'monthly'
    assert _call(reply='Refused: declined') == 'monthly'
    assert _call(popups=[_popup('카드 이용한도를 초과하였습니다.')]) == 'unspecified'
    assert _call(steps=[('Card confirmed: SKYPASS롯데', True)]) == 'monthly'


@pytest.mark.parametrize(
    'kw',
    [
        dict(serial=None),  # 승인폰 시리얼 귀속 없음
        dict(dry=True),
        dict(existing='unspecified'),  # 이미 응답에서 분류됨
        dict(reply='ok'),
        dict(reply='refused: pin-wrong'),  # 일반 거절 아님
        dict(reply='refused: 월 한도 초과'),  # 라벨 있는 응답은 기존 경로
        dict(steps=[('카드 확인: SKYPASS', False)]),  # 실패한 로그
        dict(steps=[('카드 확인: LOCA Professional', True)]),  # 다른 카드
        dict(steps=[]),
        dict(popups=[]),
        dict(popups=[_popup(MONTHLY, 'https://settlebank.co.kr/x')]),  # 헥토 창
        dict(popups=[_popup(MONTHLY), _popup('x', 'https://other.example/')]),  # 다른 창 혼재
        dict(popups=[_popup('1일 이용한도를 초과하였습니다.')]),  # 일 한도
        dict(popups=[_popup('상품권 구매한도를 초과하였습니다.')]),  # 상품권 한도
        dict(popups=[_popup('월 이용한도 초과 — 결제 비밀번호를 입력해 주세요')]),  # 비밀번호 화면
        dict(popups=[_popup('보안 키패드 월 이용한도 초과')]),
        dict(popups=[_popup('결제 비밀번호 오류입니다.')]),  # PIN 실패
    ],
)
def test_negative_cases(kw):
    assert _call(**kw) is None


def test_read_failure_is_no_evidence():
    def boom():
        raise RuntimeError('x')

    assert (
        ev.issuer_limit_class(
            reply='refused: stuck', steps=STEPS, phone_serial='R3', dry=False, existing_class=None, read_popups=boom
        )
        is None
    )


_NODE_HARNESS = r'''
const st = JSON.parse(process.argv[1])
const log = {gets: [], switches: []}
let cur = st.tabs.find(t => t.id === st.start) || st.tabs[0]
const tabs = {
  list: async () => st.tabs.map(t => ({id: t.id, kind: t.kind, url: t.url, title: t.title, openerId: t.openerId ?? null})),
  switch: async (id) => { log.switches.push(String(id)); cur = st.tabs.find(t => String(t.id) === String(id)); if (!cur) throw new Error('no tab') },
}
const page = {
  url: async () => cur.url,
  get: async () => { log.gets.push(String(cur.id)); return {tree: 'PAGE TEXT:\n' + (cur.text || '')} },
}
const run = new Function('tabs', 'page', 'return (async () => {' + process.argv[2] + '})()')
run(tabs, page).then(r => { console.log(JSON.stringify({result: JSON.parse(r), log})) })
'''


def _node_run(code: str, tabs: list, start: str) -> dict:
    import subprocess

    p = subprocess.run(
        ['node', '-e', _NODE_HARNESS, json.dumps({'tabs': tabs, 'start': start}), code],
        capture_output=True, text=True, encoding='utf-8', timeout=30, check=True,
    )
    return json.loads(p.stdout)


class PopupBridge(DoneBridge):
    """_LIMIT_POPUP_JS 를 실제로 node 에서 돌린다 — 탭 목록의 openerId·호스트·읽은 탭을 기록."""

    def __init__(self, events: list, steps: list, popups: list) -> None:
        super().__init__(events, steps, done_after=None)
        self.tabs = popups
        self.popup_reads = 0
        self.gets: list[str] = []
        self.switches: list[str] = []
        self.codes: list[str] = []
        self.leaked: list[str] = []

    def call(self, name: str, **kw: object) -> _Res:
        code = str(kw.get('code') or '')
        if name == 'run_js' and 'openerId' in code:
            self.popup_reads += 1
            self.codes.append(code)
            out = _node_run(code, self.tabs, 't1')
            self.gets += out['log']['gets']
            self.switches += out['log']['switches']
            raw = json.dumps(out['result'], ensure_ascii=False)
            self.leaked.append(raw)
            return _Res(raw)
        return super().call(name, **kw)


def _tab(id_: str, kind: str, url: str, text: str = '', opener: str | None = None) -> dict:
    return {'id': id_, 'kind': kind, 'url': url, 'title': '롯데카드', 'text': text, 'openerId': opener}


def _lp(text: str, opener: str | None = 't1', url: str = LOTTE, id_: str = 'p1') -> dict:
    return _tab(id_, 'popup', url, text, opener)


def _run(tmp_path: Path, popups: list, steps: list = STEPS):
    b = PopupBridge([], steps, [_tab('t1', 'tab', 'https://order.example/'), *popups])
    r, _n, _s = _pin_runner(tmp_path, b)
    r.tab = 't1'
    assert r.pay_lottecard([], _since()) == m.R_NOT_PAID  # 판정은 그대로(주문내역에 없음 → 안됨)
    assert b.events.count('approve') == 1  # 재결제 없음
    return r, b


def test_runner_records_class_only(tmp_path: Path, monkeypatch):
    monkeypatch.setenv('SAMBA_PAY_PHONE_EXPLICIT', '1')
    r, b = _run(tmp_path, [_lp(MONTHLY)])
    assert r.summary['phone_limit_class'] == 'monthly'
    assert r.summary['phone_serial'] and r.summary['phone_refused'] is True
    assert MONTHLY not in json.dumps(r.summary, ensure_ascii=False)  # 원문 저장 금지
    assert b.popup_reads >= 1
    assert b.gets == ['p1']  # 본인 팝업만 읽음
    assert b.switches[-1] == 't1'  # 주문서 탭 복원
    assert all(MONTHLY not in raw for raw in b.leaked)  # 브리지 결과에 원문 없음


def test_runner_classifies_unspecified(tmp_path: Path, monkeypatch):
    monkeypatch.setenv('SAMBA_PAY_PHONE_EXPLICIT', '1')
    r, _ = _run(tmp_path, [_lp('카드 이용한도를 초과하였습니다.')])
    assert r.summary['phone_limit_class'] == 'unspecified'


def test_runner_no_serial_no_read(tmp_path: Path, monkeypatch):
    monkeypatch.delenv('SAMBA_PAY_PHONE_EXPLICIT', raising=False)
    monkeypatch.setattr('samba_agent.ops.ssg_gift_accept.pay_phone', lambda: 'DEFAULT', raising=False)
    monkeypatch.setattr('samba_agent.ops.ssg_gift_accept.DEFAULT_PHONE', 'DEFAULT', raising=False)
    r, b = _run(tmp_path, [_lp(MONTHLY)])
    assert 'phone_limit_class' not in r.summary
    assert b.popup_reads == 0  # 시리얼 귀속 없으면 팝업도 읽지 않는다


def test_runner_other_card_or_pin_failure_not_flagged(tmp_path: Path, monkeypatch):
    monkeypatch.setenv('SAMBA_PAY_PHONE_EXPLICIT', '1')
    r, _ = _run(tmp_path, [_lp(MONTHLY)], steps=[*PIN, ('카드 확인: LOCA', True)])
    assert 'phone_limit_class' not in r.summary
    r2, _ = _run(tmp_path, [_lp('결제 비밀번호 오류입니다.')])
    assert 'phone_limit_class' not in r2.summary


@pytest.mark.parametrize(
    'popups',
    [
        [_lp(MONTHLY, opener='t2')],  # 다른 거래(opener)의 롯데카드 팝업
        [_lp(MONTHLY, opener=None)],  # opener 없음
        [_lp(MONTHLY), _lp(MONTHLY, id_='p2')],  # 이 탭의 팝업 여럿
        [_lp(MONTHLY), _lp('x', url='https://settlebank.co.kr/x', id_='p2')],  # 헥토 혼재 → 여럿
        [_lp(MONTHLY, url='https://sps.lottecard.co.kr.evil.example/x')],  # 호스트 위장
        [_lp(MONTHLY, url='http://sps.lottecard.co.kr/x')],  # http
        [_lp(MONTHLY, url='https://sps.lottecard.co.kr:8443/x')],  # 포트
        [_lp(MONTHLY, url='https://other.lottecard.co.kr/x')],  # 다른 호스트
        [],  # 대상 없음
    ],
)
def test_runner_foreign_or_ambiguous_popup_never_read(tmp_path: Path, monkeypatch, popups):
    monkeypatch.setenv('SAMBA_PAY_PHONE_EXPLICIT', '1')
    r, b = _run(tmp_path, popups)
    assert 'phone_limit_class' not in r.summary
    assert b.gets == []  # page.get 자체를 하지 않는다
    assert b.switches == []  # 팝업으로 이동도 안 함


def test_runner_other_opener_popup_ignored_when_own_exists(tmp_path: Path, monkeypatch):
    monkeypatch.setenv('SAMBA_PAY_PHONE_EXPLICIT', '1')
    r, b = _run(tmp_path, [_lp('1일 이용한도를 초과하였습니다.', opener='t2', id_='px'), _lp(MONTHLY)])
    assert r.summary['phone_limit_class'] == 'monthly'
    assert b.gets == ['p1']  # 남의 팝업(px)은 읽지 않음


@pytest.mark.parametrize(
    'text',
    ['월 이용한도 초과 — 결제 비밀번호를 입력해 주세요', '보안 키패드 월 이용한도 초과', '1일 이용한도를 초과하였습니다.', '안내'],
)
def test_runner_secure_daily_or_plain_not_classified(tmp_path: Path, monkeypatch, text):
    monkeypatch.setenv('SAMBA_PAY_PHONE_EXPLICIT', '1')
    r, b = _run(tmp_path, [_lp(text)])
    assert 'phone_limit_class' not in r.summary
    assert b.switches[-1] == 't1'  # 읽었더라도 주문서 탭 복원


def _limit_code(tab: str = 't1') -> str:
    return m._LIMIT_POPUP_JS.replace('__TAB__', json.dumps(tab))


@pytest.mark.parametrize(
    'url,allowed',
    [
        ('https://sps.lottecard.co.kr/app/x', True),
        ('https://sps.lottecard.co.kr:443/app/x', True),
        ('https://sps.lottecard.co.kr', True),
        ('http://sps.lottecard.co.kr/app/x', False),
        ('https://user@sps.lottecard.co.kr/x', False),
        ('https://sps.lottecard.co.kr@evil.example/x', False),
        ('https://sps.lottecard.co.kr.evil.example/x', False),
        ('https://evil.example/sps.lottecard.co.kr/', False),
        ('https://sps.lottecard.co.kr:8443/x', False),
    ],
)
def test_limit_popup_js_works_without_url_global(url, allowed):
    # 실제 run-js vm 컨텍스트엔 URL 글로벌이 없다 — 없는 조건을 명시적으로 모의
    code = 'if (typeof URL !== "undefined") throw new Error("URL leaked")\n' + _limit_code()
    harness_code = 'delete globalThis.URL\n' + code
    tabs = [_tab('t1', 'tab', 'https://order.example/'), _lp(MONTHLY, url=url)]
    out = _node_run(harness_code, tabs, 't1')
    assert (out['log']['gets'] != []) is allowed
