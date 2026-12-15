"""무신사머니 인출 — 전액 선택·인출하기 클릭 단계 검증(가짜 page 모의).

실제 앱·브라우저·브릿지·계좌·네트워크는 건드리지 않는다. CLICK_JS 문자열을 node 로 돌리되 page 는 이 파일의
가짜 객체이고, 파이썬 쪽은 가짜 브릿지다. 확인하는 것:
- 전액 클릭으로 화면이 다시 그려져 인출하기 버튼이 바뀌면 새 번호를 쓴다(옛 번호가 다른 버튼을 누르지 않는다)
- page.click 이 거절·예외면 인출하기를 누르지 않거나, 눌렀는지 모르는 채 다시 누르지 않는다
- 입력 금액이 인출 가능 금액과 다르면 인출하기를 누르지 않는다
- '클릭 실패·금액 불일치'와 '클릭은 됐는데 비밀번호 창이 안 뜸'은 다른 문구로 보고한다
"""

import json
import os
import shutil
import subprocess

import pytest

from samba_agent.bridge.client import BridgeResult
from samba_agent.ops import money_withdraw as mw

pytestmark = pytest.mark.skipif(shutil.which('node') is None, reason='node 없음 — CLICK_JS 모의 실행 불가')

# 가짜 page — 클릭 번호를 기록하고, 시나리오가 정한 대로 화면을 바꾼다
HARNESS = r'''
const sc = JSON.parse(process.env.SAMBA_TEST_SCENARIO)
let phase = 0
const clicks = []
const events = []
const page = {
  get: async (o) => {
    const tr = sc.trees[phase]
    const inter = !!(o && o.interactive)
    events.push(inter ? 'get:i' : 'get:t')
    // 텍스트 읽기가 끝난 직후 화면이 다시 그려지는 경우(다음 get 부터 새 화면)
    if (!inter && sc.advanceAfterTextGet && phase === 1) phase = 2
    return { tree: inter ? tr : tr + '\nPAGE TEXT:\n' + (sc.text || '') }
  },
  click: async (id) => {
    clicks.push(id)
    events.push('click:' + id)
    const b = (sc.clickMap || {})[String(id)] || {}
    if (b.throw) throw new Error('click boom')
    if (b.advance) phase = 1
    return b.ret === undefined ? 'clicked' : b.ret
  },
}
const sleep = async () => {}
;(async () => {
__CODE__
})().then(r => console.log(JSON.stringify({ result: JSON.parse(r), clicks, events })))
'''


def _run(scenario: dict, available: int = 12000) -> tuple[dict, list[int]]:
    res, clicks, _events = _run_full(scenario, available)
    return res, clicks


def _run_full(scenario: dict, available: int = 12000) -> tuple[dict, list[int], list[str]]:
    code = mw.CLICK_JS.replace('__AVAILABLE__', str(available))
    src = HARNESS.replace('__CODE__', code)
    # 스크립트는 stdin, 시나리오는 환경변수 — Windows 기본 인코딩(cp949)에 걸리지 않게 UTF-8 로 고정
    p = subprocess.run(
        ['node', '-'],
        input=src, capture_output=True, text=True, encoding='utf-8', timeout=30, check=False,
        env={**os.environ, 'SAMBA_TEST_SCENARIO': json.dumps(scenario)},
    )
    assert p.returncode == 0, p.stderr
    out = json.loads(p.stdout.strip().splitlines()[-1])
    return out['result'], out['clicks'], out['events']


def _tree(go_id: int = 9, amount: str | None = '12,000', extra: str = '') -> str:
    lines = ['[3] button "전액"', f'[{go_id}] button "인출하기"']
    if amount is not None:
        lines.append(f'[5] textbox "출금 금액" value="{amount}"')
    return '\n'.join(lines) + extra


def _scenario(after: str, before: str | None = None, **click_map) -> dict:
    cm = {'3': {'advance': True}}
    cm.update({k: v for k, v in click_map.items()})
    return {'trees': [before or _tree(amount='0'), after], 'clickMap': cm, 'text': '인출 가능 금액 12,000원'}


def test_stable_button_clicks_all_then_go():
    res, clicks = _run(_scenario(_tree()))
    assert res['ok'] is True
    assert clicks == [3, 9]


def test_replaced_go_button_uses_fresh_id_not_stale_one():
    # 전액 클릭 뒤 다시 그려져 인출하기가 9 → 14 로 바뀌고, 옛 9 번은 다른 버튼('취소')이 됐다
    after = '[3] button "전액"\n[9] button "취소"\n[14] button "인출하기"\n[5] textbox "출금 금액" value="12,000"'
    res, clicks = _run(_scenario(after))
    assert res['ok'] is True
    assert clicks == [3, 14], '옛 번호(9)로 다른 버튼을 누르면 안 된다'


def test_all_click_rejected_never_presses_go():
    res, clicks = _run(_scenario(_tree(), **{'3': {'ret': 'error: element 3 not found'}}))
    assert res['ok'] is False
    assert res['stage'] == 'all_click_failed'
    assert clicks == [3]


def test_all_click_throws_never_presses_go():
    res, clicks = _run(_scenario(_tree(), **{'3': {'throw': True}}))
    assert res['ok'] is False
    assert res['stage'] == 'all_click_failed'
    assert clicks == [3]


def test_go_button_gone_after_all_click_does_not_click():
    res, clicks = _run(_scenario('[3] button "전액"\n[5] textbox "출금 금액" value="12,000"'))
    assert res['ok'] is False
    assert res['stage'] == 'no_button'
    assert clicks == [3]


def test_amount_mismatch_holds_without_pressing_go():
    res, clicks = _run(_scenario(_tree(amount='10,000')))
    assert res['ok'] is False
    assert res['stage'] == 'amount_mismatch'
    assert '10000' in res['why'].replace(',', '') and '12000' in res['why'].replace(',', '')
    assert clicks == [3]


def test_amount_match_is_reported_as_checked():
    res, clicks = _run(_scenario(_tree(amount='12000')))
    assert res['ok'] is True and res['checked'] is True
    assert clicks == [3, 9]


def test_amount_unreadable_proceeds_but_reports_unchecked():
    res, clicks = _run(_scenario(_tree(amount=None)))
    assert res['ok'] is True and res['checked'] is False
    assert clicks == [3, 9]


def test_go_click_rejected_is_reported_once_and_not_retried():
    res, clicks = _run(_scenario(_tree(), **{'9': {'ret': 'refused: blocked'}}))
    assert res['ok'] is False
    assert res['stage'] == 'go_click_rejected'
    assert clicks == [3, 9]  # 인출하기는 한 번만


def test_go_click_exception_is_unknown_and_not_retried():
    res, clicks = _run(_scenario(_tree(), **{'9': {'throw': True}}))
    assert res['ok'] is False
    assert res['stage'] == 'go_click_unknown'
    assert clicks == [3, 9]


# ── 실제 doClick 반환 문구: 거절은 실패, '아무 변화 없음'은 내부 재클릭이 있었을 수 있어 결과 불명 ──


@pytest.mark.parametrize('ret', ['denied by user', 'no active tab'])
def test_all_click_denied_or_no_tab_is_failure_and_never_presses_go(ret):
    res, clicks = _run(_scenario(_tree(), **{'3': {'ret': ret}}))
    assert res['ok'] is False
    assert res['stage'] == 'all_click_failed'
    assert clicks == [3]


@pytest.mark.parametrize('ret', ['denied by user', 'no active tab'])
def test_go_click_denied_or_no_tab_is_rejected_and_not_retried(ret):
    res, clicks = _run(_scenario(_tree(), **{'9': {'ret': ret}}))
    assert res['ok'] is False
    assert res['stage'] == 'go_click_rejected'
    assert clicks == [3, 9]


@pytest.mark.parametrize('ret', ['clicked but nothing changed', 'Clicked but nothing changed (retried)'])
def test_go_click_nothing_changed_is_unknown_not_success_and_not_retried(ret):
    # doClick 이 내부에서 다시 눌렀을 수 있다 — 호출 1회 ≠ 실제 클릭 1회. 성공으로 보지도, 다시 누르지도 않는다
    res, clicks = _run(_scenario(_tree(), **{'9': {'ret': ret}}))
    assert res['ok'] is False
    assert res['stage'] == 'go_click_unknown'
    assert clicks == [3, 9]  # 우리 쪽 호출은 한 번


def test_all_click_nothing_changed_still_goes_on_to_amount_check():
    # 전액은 다시 눌려도 같은 선택이라 무해 — 이미 전액이면 변화가 없을 수 있다. 금액 대조는 그대로 한다
    res, clicks = _run(_scenario(_tree(), **{'3': {'ret': 'clicked but nothing changed', 'advance': True}}))
    assert res['ok'] is True and res['checked'] is True
    assert clicks == [3, 9]


def test_dom_replaced_by_text_read_does_not_leave_stale_go_id():
    # 전액 클릭 뒤 읽기에서 화면이 교체되면 옛 번호 9 는 '취소' 가 된다 — 마지막 get 의 번호 14 를 써야 한다
    after1 = _tree()
    after2 = '\n'.join([
        '[3] button "전액"', '[9] button "취소"', '[14] button "인출하기"', '[5] textbox "출금 금액" value="12,000"',
    ])
    sc = {'trees': [_tree(amount='0'), after1, after2], 'clickMap': {'3': {'advance': True}},
          'text': '인출 가능 금액 12,000원', 'advanceAfterTextGet': True}
    res, clicks = _run(sc)
    assert res['ok'] is True
    assert clicks == [3, 14], '텍스트 읽기 중 교체된 화면의 옛 번호로 누르면 안 된다'


def test_go_click_directly_follows_last_get_without_extra_get():
    res, clicks, events = _run_full(_scenario(_tree()))
    assert res['ok'] is True
    i = events.index('click:9')
    assert events[i - 1] == 'get:i', events  # 번호를 얻은 get 바로 뒤에 누른다
    assert events[i + 1:] == [], events  # 누른 뒤 다시 읽거나 누르지 않는다


# ── 파이썬 쪽: 단계별로 다른 보고, 클릭 실패면 비밀번호 단계로 가지 않는다 ──


def _r(v: object) -> BridgeResult:
    return BridgeResult(result=v if isinstance(v, str) else json.dumps(v), steps=())


class Fake:
    def __init__(self, click_result: dict | str, popup: bool = True, after: int | None = None,
                 done_text: str = '인출이 완료되었습니다'):
        self.click_result = click_result
        self.popup = popup
        self.after = after  # 인출 뒤 다시 읽은 인출 가능 금액(None = 못 읽음)
        self.done_text = done_text
        self.opens = 0
        self.log: list[tuple] = []
        self.click_codes: list[str] = []

    def call(self, name, /, **args):
        self.log.append((name,))
        if name == 'run_js':
            code = args['code']
            if "idOf('전액')" in code:
                self.click_codes.append(code)
                return _r(self.click_result)
            if 'url:await page.url()' in code:
                return _r({'text': self.done_text, 'url': 'x'})
            if '인출 가능 금액' in code:
                self.opens += 1
                if self.opens == 1:
                    return _r({'ok': True, 'tab': 'T1', 'available': 12000, 'bank': '국민은행', 'account_tail': '1234'})
                if self.after is None:
                    return _r({'ok': False, 'tab': 'T3', 'why': '인출 화면 아님'})
                return _r({'ok': True, 'tab': 'T3', 'available': self.after})
            if 'balance' in code:
                return _r({'ok': True, 'tab': 'T2', 'balance': 0})
        if name == 'list_tabs':
            return _r([{'id': 'P1', 'kind': 'popup', 'openerId': 'T1'}] if self.popup else [])
        if name == 'find_elements':
            return _r('[5] 가상키패드')
        if name == 'fill_secret':
            return _r('입력 완료')
        return _r('ok')

    def names(self):
        return [e[0] for e in self.log]


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(mw.time, 'sleep', lambda _s: None)


@pytest.mark.parametrize('click_result', [
    {'ok': False, 'stage': 'all_click_failed', 'why': '전액 클릭 거절: error'},
    {'ok': False, 'stage': 'amount_mismatch', 'why': '입력 금액 10,000원 ≠ 인출 가능 12,000원'},
    {'ok': False, 'stage': 'go_click_rejected', 'why': '인출하기 클릭 거절: refused'},
])
def test_click_failure_stops_before_password_stage(click_result):
    b = Fake(click_result)
    msg = mw.withdraw_all('acct', bridge=b)
    assert msg.startswith('⚠️')
    assert click_result['why'] in msg
    assert '비밀번호 창이 안 뜸' not in msg  # 창이 안 뜬 게 아니라 클릭 단계 문제
    assert 'list_tabs' not in b.names() and 'fill_secret' not in b.names()
    assert len(b.click_codes) == 1  # 인출하기 실행 단계는 한 번만


def test_unknown_go_click_without_popup_says_no_money_left_and_never_types_password():
    """[2026-12-15] 결과 불명 → 비밀번호 창을 확인. 안 떴으면 돈이 안 나간 것이 확실하다(비밀번호가 결제 지점)."""
    b = Fake({'ok': False, 'stage': 'go_click_unknown', 'why': '인출하기 클릭 결과 불명(예외): boom'}, popup=False)
    msg = mw.withdraw_all('acct', bridge=b)
    assert msg.startswith('⚠️') and '돈 안 나감' in msg and '다음 결제 뒤 다시' in msg
    assert 'fill_secret' not in b.names()
    assert len(b.click_codes) == 1  # 인출하기를 다시 누르지 않는다


def test_unknown_go_click_with_popup_goes_on_and_confirms_by_available_amount():
    """겹친 창 때문에 '변화 없음'이 와도 비밀번호 창이 떴으면 클릭은 된 것 — 그대로 끝내고 금액으로 확정."""
    b = Fake({'ok': False, 'stage': 'go_click_unknown', 'why': 'clicked but nothing changed'}, popup=True, after=0)
    msg = mw.withdraw_all('acct', bridge=b)
    assert msg.startswith('✅') and '12,000원 → 0원' in msg
    assert b.names().count('fill_secret') == 1
    assert len(b.click_codes) == 1


def test_unparseable_click_response_without_popup_is_not_retried():
    b = Fake('not json', popup=False)
    msg = mw.withdraw_all('acct', bridge=b)
    assert msg.startswith('⚠️') and '돈 안 나감' in msg
    assert 'fill_secret' not in b.names()
    assert len(b.click_codes) == 1


def test_open_failure_shows_raw_reply_instead_of_unknown():
    class Bad(Fake):
        def call(self, name, /, **args):
            if name == 'run_js' and '인출 가능 금액' in args['code']:
                return _r('Error: tab crashed')
            return super().call(name, **args)

    msg = mw.withdraw_all('acct', bridge=Bad({'ok': True}))
    assert '알 수 없음' not in msg and 'tab crashed' in msg


def test_unread_done_text_is_confirmed_by_available_drop():
    """완료 문구·입력 금액을 못 읽어도 인출 가능 금액이 0원이 됐으면 ✅ — '이용내역 확인 필요'를 붙이지 않는다."""
    b = Fake({'ok': True, 'stage': 'clicked', 'checked': False}, after=0, done_text='')
    msg = mw.withdraw_all('acct', bridge=b)
    assert msg.startswith('✅') and '이용내역' not in msg


def test_available_unchanged_means_not_withdrawn():
    b = Fake({'ok': True, 'stage': 'clicked', 'checked': True}, after=12000, done_text='')
    msg = mw.withdraw_all('acct', bridge=b)
    assert msg.startswith('⚠️') and '인출 안 된 것으로 보임' in msg


def test_clicked_but_no_popup_is_reported_as_popup_missing_without_second_click():
    b = Fake({'ok': True, 'stage': 'clicked', 'checked': True}, popup=False)
    msg = mw.withdraw_all('acct', bridge=b)
    assert '출금 비밀번호 창이 안 뜸' in msg
    assert '돈 안 나감' in msg
    assert 'fill_secret' not in b.names()
    assert len(b.click_codes) == 1  # 비밀번호 창이 안 떠도 인출하기를 다시 누르지 않는다


def test_success_notes_unchecked_amount():
    b = Fake({'ok': True, 'stage': 'clicked', 'checked': False})
    msg = mw.withdraw_all('acct', bridge=b)
    assert msg.startswith('✅')
    assert '입력 금액 확인 못 함' in msg


def test_success_with_checked_amount_has_no_note():
    b = Fake({'ok': True, 'stage': 'clicked', 'checked': True})
    msg = mw.withdraw_all('acct', bridge=b)
    assert msg.startswith('✅')
    assert '입력 금액 확인 못 함' not in msg
