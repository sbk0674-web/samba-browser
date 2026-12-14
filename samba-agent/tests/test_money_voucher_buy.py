"""무신사머니 상품권 충전 스크립트의 순수 함수 — 팝업 분류·주문서 검사·재시도 한도·상태 파일."""

import contextlib
from datetime import datetime
from pathlib import Path

import pytest

from samba_agent.ops import money_voucher_buy as m

KST = m.KST

# 실기 2026-11-30 주문서(링크로 보내기 + 카드 결제 + 롯데카드) 요소 목록 일부 — 이름 값은 비었는지만
FORM_TREE = '\n'.join(
    [
        '[34] radio "연락처로 보내기"',
        '[35] radio value="off"',
        '[39] radio "카카오톡으로 보내기"',
        '[40] radio value="off"',
        '[42] radio "링크로 보내기"',
        '[43] radio value="on"',
        '[70] textbox name=recipientName filled',
        '[45] textbox name=senderName filled',
        '[60] radio "카드 결제"',
        '[61] radio value="on"',
        '[71] textbox "카드를 선택해주세요." value="롯데카드"',
        '[74] textbox value="일시불"',
        '[68] button "70,000원 결제하기"',
    ]
)
FORM_TEXT = '주문 상품 무신사머니 상품권 무신사머니 7만원 상품권 70,000원 결제 수단 무신사페이 혜택 관리 카드 결제'
URL = 'https://www.musinsa.com/order/order-form'


# ─── 팝업 분류 ───


def test_hecto_by_url():
    assert m.classify_popups([{'url': 'https://npg.settlebank.co.kr/pay', 'title': ''}]) == 'hecto'


def test_hecto_by_title_or_text_even_with_lottecard():
    ps = [
        {'url': 'https://sps.lottecard.co.kr/app/x', 'title': '롯데카드'},
        {'url': 'https://pg.example.com/', 'title': '', 'text': '핵토파이낸셜 결제'},
    ]
    assert m.classify_popups(ps) == 'hecto'
    assert m.classify_popups([{'url': 'https://x.com', 'title': 'HECTO Financial'}]) == 'hecto'
    assert m.classify_popups([{'url': 'https://x.com', 'text': '헥토파이낸셜'}]) == 'hecto'


def test_lottecard_only():
    ps = [{'url': 'https://sps.lottecard.co.kr/app/paypage', 'title': '롯데카드'}]
    assert m.classify_popups(ps) == 'lottecard'


def test_none_unknown_loading():
    assert m.classify_popups([]) == 'none'
    assert m.classify_popups([{'url': 'https://pay.other.com/'}]) == 'unknown'
    # 롯데카드처럼 보여도 접두어가 정확해야 한다
    assert m.classify_popups([{'url': 'https://evil.com/?sps.lottecard.co.kr/'}]) == 'unknown'
    assert m.classify_popups([{'url': 'about:blank'}, {'url': 'https://sps.lottecard.co.kr/a'}]) == 'loading'


# ─── 재시도 한도 ───


def test_retry_limit():
    assert m.decide_after_popup('hecto', 1, 5) == 'retry'
    assert m.decide_after_popup('hecto', 4, 5) == 'retry'
    assert m.decide_after_popup('hecto', 5, 5) == 'give_up'
    assert m.decide_after_popup('lottecard', 5, 5) == 'proceed'
    assert m.decide_after_popup('none', 1, 5) == 'abort'
    assert m.decide_after_popup('unknown', 1, 5) == 'abort'


# ─── 주문서·금액 ───


def test_order_form_ok():
    f = m.parse_order_form(URL, FORM_TREE, FORM_TEXT)
    assert f.amount == 70_000
    assert f.pay_button_amount == 70_000
    assert f.qty == 1 and '1장' in f.qty_basis
    assert f.card == '롯데카드' and f.installment == '일시불'
    assert f.send_via == 'link'
    assert f.card_pay_on is True
    assert m.check_order_form(f) == []
    assert m.required_input_problems(f) == []


def test_order_form_wrong_amount_and_card():
    tree = FORM_TREE.replace('70,000원 결제하기', '700,000원 결제하기').replace('value="롯데카드"', 'value=""')
    text = FORM_TEXT.replace('70,000원', '7,000원')
    f = m.parse_order_form(URL, tree, text)
    bad = m.check_order_form(f)
    assert any('상품 금액' in b for b in bad)
    assert any('결제하기 버튼 금액' in b for b in bad)
    assert any('롯데카드' in b for b in bad)
    assert any('수량' in b for b in bad)  # 금액이 안 맞으면 1장으로 추정하지 않는다


def test_order_form_wrong_host_and_product():
    f = m.parse_order_form('https://evil.example/order', FORM_TREE, FORM_TEXT.replace('7만원', '5만원'))
    bad = m.check_order_form(f)
    assert any('무신사가 아님' in b for b in bad)
    assert any('상품명' in b for b in bad)


def test_explicit_quantity_two_fails():
    f = m.parse_order_form(URL, FORM_TREE, FORM_TEXT.replace('70,000원', '70,000원 수량 2'))
    assert f.qty == 2
    assert any('수량' in b for b in m.check_order_form(f))


def test_contact_default_with_empty_recipient_blocks():
    tree = (
        FORM_TREE.replace('[35] radio value="off"', '[35] radio value="on"')
        .replace('[43] radio value="on"', '[43] radio value="off"')
        .replace('recipientName filled', 'recipientName empty')
        + '\n[38] textbox name=recipientMobile empty'
    )
    f = m.parse_order_form(URL, tree, FORM_TEXT)
    assert f.send_via == 'contact'
    probs = m.required_input_problems(f)
    assert probs and 'recipientName' in probs[0] and 'recipientMobile' in probs[0]


def test_link_with_empty_recipient_name_blocks():
    # 실기: 링크·카카오도 받는 분 이름이 비면 "받는 분의 이름을 확인해주세요"로 막힌다
    f = m.parse_order_form(URL, FORM_TREE.replace('recipientName filled', 'recipientName empty'), FORM_TEXT)
    probs = m.required_input_problems(f)
    assert probs and 'recipientName' in probs[0] and '--recipient-name' in probs[0]
    assert 'recipientMobile' not in probs[0]


def test_radio_on_missing():
    assert m.radio_on(FORM_TREE, '없는 방식') is None
    assert m.radio_on(FORM_TREE, '카카오톡으로 보내기') is False


# ─── 코드·잔여 시간·주문내역 판정 ───


def test_left_seconds_and_code_line():
    assert m.parse_left_seconds('09:41') == 581
    assert m.parse_left_seconds('x') is None
    assert m.parse_left_seconds(None) is None
    line = m.code_line('1234567', '09:41')
    assert '1234567' in line and '09:41' in line and '디지로카' in line


def test_code_line_not_masked():
    # 7자리 숫자코드는 마스킹 패턴(전화번호)에 걸리지 않아야 그대로 보인다
    from samba_agent.ops.masking import mask_text

    line = m.code_line('0101234', '05:00')
    assert mask_text(line) == line


def test_judge_paid():
    since = datetime(2026, 11, 30, 10, 0, 0, tzinfo=KST)
    old = '202611300030110004'
    new = '202611301000300001'
    assert m.judge_paid([new, old], [old], since) == (m.R_PAID, new)
    assert m.judge_paid([old], [old], since) == (m.R_NOT_PAID, None)
    assert m.judge_paid(None, [old], since) == (m.R_UNKNOWN, None)
    # 기준 목록을 못 읽었는데 새 번호도 없으면 단정하지 않는다
    assert m.judge_paid([old], None, since) == (m.R_UNKNOWN, None)
    # 기준 목록이 없어도 시각이 뒤면 결제됨
    assert m.judge_paid([new], None, since) == (m.R_PAID, new)


# ─── 상태 파일·중복 방지 ───


def _run(stage: str, started: str, result: object, step: str = 'done', no: object = None) -> dict:
    return {'run_id': started, 'stage': stage, 'started_kst': started, 'result': result, 'step': step, 'order_no': no}


def test_state_roundtrip(tmp_path: Path):
    p = tmp_path / 'out' / 'state.json'
    assert m.load_state(p) == {'runs': []}
    r = _run('pay', '2026-11-30T10:00:00+09:00', None, 'approving')
    m.save_run(p, r)
    r['result'] = m.R_SUCCESS
    m.save_run(p, r)
    st = m.load_state(p)
    assert len(st['runs']) == 1 and st['runs'][0]['result'] == m.R_SUCCESS
    for i in range(60):
        m.save_run(p, _run('checkout', f'x{i}', 'ok'))
    assert len(m.load_state(p)['runs']) == m.STATE_KEEP


def test_state_broken_file(tmp_path: Path):
    p = tmp_path / 's.json'
    p.write_text('{깨짐', encoding='utf-8')
    assert m.load_state(p) == {'runs': []}


def test_preflight_unknown_blocks_without_force():
    st = {'runs': [_run('pay', '2026-11-29T10:00:00+09:00', m.R_UNKNOWN)]}
    assert m.preflight(st, '2026-11-30', force=False)
    assert m.preflight(st, '2026-11-30', force=True) is None


def test_preflight_unfinished_approving_blocks():
    st = {'runs': [_run('pay', '2026-11-29T10:00:00+09:00', None, 'approving')]}
    assert m.preflight(st, '2026-11-30', force=False)


def test_preflight_same_day_success_blocks():
    st = {'runs': [_run('pay', '2026-11-30T09:00:00+09:00', m.R_SUCCESS, no='2026113009')]}
    assert m.preflight(st, '2026-11-30', force=False)
    assert m.preflight(st, '2026-12-01', force=False) is None


def test_preflight_ignores_non_pay_runs():
    st = {'runs': [_run('popup', '2026-11-30T09:00:00+09:00', m.R_UNKNOWN), _run('checkout', 'a', m.R_SUCCESS)]}
    assert m.preflight(st, '2026-11-30', force=False) is None


def test_preflight_dry_run_does_not_block_real_pay():
    # 시험 결과는 같은 날 성공으로 치지 않는다 — 다음 실제 pay 가 --force 없이 돈다
    st = {'runs': [_run('pay', '2026-11-30T09:00:00+09:00', m.R_DRY_RUN)]}
    assert m.preflight(st, '2026-11-30', force=False) is None


# ─── 롯데카드 승인(가짜 브릿지) ───


class _Res:
    def __init__(self, result: str) -> None:
        self.result = result
        self.steps: list = []


class FakeBridge:
    """도구 이름·스크립트로 응답을 고르는 가짜 브릿지. 부른 순서를 events 에 남긴다."""

    def __init__(self, events: list, approve_reply: str = 'ok') -> None:
        self.events = events
        self.approve_reply = approve_reply
        self.approve_args: dict | None = None
        self.closed: list[str] = []

    def call(self, name: str, **kw: object) -> _Res:
        if name == 'phone_approve_payment':
            self.events.append('approve')
            self.approve_args = dict(kw)
            return _Res(self.approve_reply)
        if name == 'list_tabs':
            return _Res('[{"id": "p1", "kind": "popup"}, {"id": "t1", "kind": "tab"}]')
        if name == 'close_tab':
            self.closed.append(str(kw.get('id')))
            return _Res('ok')
        if name == 'phone_get_screen':
            return _Res('screen')
        code = str(kw.get('code') or '')
        if code == m._LOTTECARD_CODE_JS:
            self.events.append('read_code')
            return _Res('{"code": "1234567", "left": "09:30"}')
        if 'order-detail' in code:
            self.events.append('history')
            return _Res('{"ok": true, "nos": []}')
        return _Res('{}')


class FakeShared:
    def __init__(self, events: list, ok: bool = True) -> None:
        self.events, self.ok = events, ok
        self.acquire_args: tuple | None = None

    def acquire(self, serial: str, owner: str, minutes: int = 30, wait: int = 1800, note: str = '') -> bool:
        self.events.append('shared_acquire')
        self.acquire_args = (serial, owner, minutes, wait)
        return self.ok

    def release(self, serial: str, owner: str) -> None:
        self.events.append('shared_release')


class FakeHarnessLock:
    """PHONE_BUSY 흉내. lease 가 있으면 파일 잠금 뒤 관제탑 열쇠까지 받은 것(_lease_owner), None 이면 파일 잠금만."""

    def __init__(self, events: list, ok: bool = True, lease: str | None = None) -> None:
        self.events, self.ok, self.lease = events, ok, lease
        self._lease_owner: str | None = None
        self.prio_seen: tuple | None = None
        self._prio: tuple | None = None

    @contextlib.contextmanager
    def priority(self, level: str, purpose: str = ''):  # type: ignore[no-untyped-def]
        old, self._prio = self._prio, (level, purpose)
        try:
            yield
        finally:
            self._prio = old

    def acquire(self, timeout: float | None = None) -> bool:
        self.events.append('harness_acquire')
        self.prio_seen = self._prio
        if self.ok:
            self._lease_owner = self.lease
        return self.ok

    def release(self) -> None:
        self.events.append('harness_release')
        self._lease_owner = None


def _runner(tmp_path: Path, bridge: FakeBridge, **kw: object) -> m.Runner:
    run = m._new_run('pay')
    run['pay_click_kst'] = run['started_kst']
    return m.Runner(
        bridge,  # type: ignore[arg-type]
        'pay',
        'contact',
        1,
        m.Notifier(False, None),
        tmp_path / 'state.json',
        run,
        **kw,  # type: ignore[arg-type]
    )


def _since() -> datetime:
    return datetime(2026, 11, 30, 10, 0, 0, tzinfo=KST)


def test_card_passed_to_phone_approve(tmp_path: Path):
    ev: list = []
    b = FakeBridge(ev, approve_reply='refused: dry-run (typed 2 digits then cancelled)')
    r = _runner(tmp_path, b, dry_run_digits=2)
    r.pay_lottecard([], _since())
    assert b.approve_args is not None
    # 끝 4자리 없이 이름만 — 폰마다 끝자리가 다르다(2026-12-01)
    assert b.approve_args['card'] == m.DEFAULT_CARD == 'SKYPASS롯데 플래티넘 체크카드'
    assert b.approve_args['provider'] == 'lottecard' and b.approve_args['code'] == '1234567'
    assert b.approve_args['dryRunDigits'] == 2
    # 옵션으로 다른 카드
    b2 = FakeBridge([], approve_reply='refused: dry-run (typed 1 digits then cancelled)')
    _runner(tmp_path, b2, card='LOCA', dry_run_digits=1).pay_lottecard([], _since())
    assert b2.approve_args is not None and b2.approve_args['card'] == 'LOCA'


def test_real_pay_passes_card_without_dry_run(tmp_path: Path, monkeypatch):
    # 실제 결제: card 는 넘기고 dryRunDigits 는 넘기지 않는다. 완료 화면 대기는 0초로 줄여 주문내역 판정까지만
    monkeypatch.setattr(m, 'COMPLETE_WAIT_S', 0.0)
    b = FakeBridge([], approve_reply='ok')
    r = _runner(tmp_path, b)
    assert r.pay_lottecard([], _since()) == m.R_NOT_PAID
    assert b.approve_args is not None
    assert b.approve_args['card'] == m.DEFAULT_CARD
    assert 'dryRunDigits' not in b.approve_args
    # 결제 비밀번호는 키마스터 결제 수단 '기타'(other) = SKYPASS 카드 항목
    assert b.approve_args['vaultProvider'] == m.DEFAULT_VAULT_PROVIDER == 'other'


def test_vault_provider_passed_and_overridable(tmp_path: Path):
    b = FakeBridge([], approve_reply='refused: dry-run (typed 1 digits then cancelled)')
    _runner(tmp_path, b, dry_run_digits=1).pay_lottecard([], _since())
    assert b.approve_args is not None and b.approve_args['vaultProvider'] == 'other'
    b2 = FakeBridge([], approve_reply='refused: dry-run (typed 1 digits then cancelled)')
    _runner(tmp_path, b2, card='LOCA', vault_provider='lottecard', dry_run_digits=1).pay_lottecard(
        [], _since()
    )
    assert b2.approve_args is not None
    assert b2.approve_args['vaultProvider'] == 'lottecard' and b2.approve_args['card'] == 'LOCA'


def test_vault_provider_option_default_and_choices(monkeypatch, tmp_path: Path):
    # --vault-provider 기본 other, lottecard 도 받고 그 밖의 값은 argparse 가 거절한다
    captured: dict = {}

    class Stop(Exception):
        pass

    class S:
        class _T:
            def get_secret_value(self) -> str:
                return 't'

        bridge_token = _T()
        bridge_url = 'http://127.0.0.1:1'

    monkeypatch.setattr(m, '_settings', lambda: S())

    def fake_save_run(path: Path, run: dict) -> None:
        raise Stop()

    orig = m.Runner.__init__

    def spy(self, *a, **kw):  # type: ignore[no-untyped-def]
        orig(self, *a, **kw)
        captured['vp'] = self.vault_provider
        captured['card'] = self.card

    monkeypatch.setattr(m.Runner, '__init__', spy)
    monkeypatch.setattr(m, 'save_run', fake_save_run)
    monkeypatch.setattr(m.WindowGuard, 'names', lambda self: [])

    base = ['--stage', 'checkout', '--state', str(tmp_path / 's.json'), '--no-slack']
    for argv, want in ((base, 'other'), ([*base, '--vault-provider', 'lottecard'], 'lottecard')):
        try:
            m.main(argv)
        except Stop:
            pass
        assert captured['vp'] == want
        assert captured['card'] == m.DEFAULT_CARD
    with pytest.raises(SystemExit):
        m.main([*base, '--vault-provider', 'toss'])


def test_dry_run_reply_recorded_as_test_not_success(tmp_path: Path):
    ev: list = []
    b = FakeBridge(ev, approve_reply='refused: dry-run (typed 2 digits then cancelled)')
    r = _runner(tmp_path, b, dry_run_digits=2)
    assert m.is_dry_run_reply(b.approve_reply)
    assert not m.is_dry_run_reply('refused: stuck')
    result = r.pay_lottecard([], _since())
    assert result == m.R_DRY_RUN
    st = m.load_state(tmp_path / 'state.json')
    assert st['runs'][-1]['result'] == m.R_DRY_RUN
    # 사람 입력 대기로 가지 않았고, 롯데카드 창(팝업)을 닫았다
    assert r.run.get('step') == 'done'
    assert 'p1' in b.closed
    # 주문내역으로 혹시 결제됐는지 확인했다
    assert 'history' in ev
    # 같은 날 다음 실제 pay 는 막히지 않는다
    assert m.preflight(st, r.run['started_kst'][:10], force=False) is None


def test_dry_run_refused_other_reason_aborts_without_human_wait(tmp_path: Path):
    b = FakeBridge([], approve_reply='refused: card-not-found')
    r = _runner(tmp_path, b, dry_run_digits=2)
    try:
        r.pay_lottecard([], _since())
        raise AssertionError('Abort 가 나야 한다')
    except m.Abort as e:
        assert '시험' in str(e)
    assert r.run.get('step') != 'waiting_human'


LEASE = 'harness-phone:42:7'


def test_phone_locks_arbiter_on_only_harness_lock(tmp_path: Path):
    # 관제탑 켜짐: PHONE_BUSY 가 파일 잠금 → 열쇠를 다 받는다. 공용 잠금을 따로(먼저) 잡지 않는다(교착 방지)
    ev: list = []
    b = FakeBridge(ev, approve_reply='refused: dry-run (typed 1 digits then cancelled)')
    harness = FakeHarnessLock(ev, lease=LEASE)
    locks = m.PhoneLocks(shared=FakeShared(ev), harness=harness, serial='SERIAL1', owner='money-voucher:1:0')
    r = _runner(tmp_path, b, dry_run_digits=1, phone_locks=locks)
    r.pay_lottecard([], _since())
    assert 'shared_acquire' not in ev and 'shared_release' not in ev
    assert ev[0] == 'harness_acquire' and ev[-1] == 'harness_release'
    assert ev.index('approve') > ev.index('harness_acquire')
    # 우선순위 문맥 안에서 잡았다
    assert harness.prio_seen == ('pay', '무신사머니 상품권 결제')
    # 앱 결제 승인에는 실제 열쇠 주인(하네스 잠금 owner)을 넘긴다
    assert b.approve_args is not None and b.approve_args['leaseOwner'] == LEASE
    assert locks.lease_owner() == 'money-voucher:1:0'  # hold 밖에서는 비어 있다


def test_phone_locks_file_only_takes_shared_after_harness(tmp_path: Path):
    # 열쇠 없이 파일 잠금만 잡힌 경우: 파일 잠금 → 공용 잠금 순서, 푸는 건 역순
    ev: list = []
    b = FakeBridge(ev, approve_reply='refused: dry-run (typed 1 digits then cancelled)')
    shared = FakeShared(ev)
    locks = m.PhoneLocks(shared=shared, harness=FakeHarnessLock(ev), serial='SERIAL1', owner='money-voucher:1:0')
    r = _runner(tmp_path, b, dry_run_digits=1, phone_locks=locks)
    r.pay_lottecard([], _since())
    assert ev[:2] == ['harness_acquire', 'shared_acquire']
    assert ev.index('approve') > ev.index('shared_acquire')
    assert ev[-2:] == ['shared_release', 'harness_release']
    assert shared.acquire_args == ('SERIAL1', 'money-voucher:1:0', 15, 600)
    assert b.approve_args is not None and b.approve_args['leaseOwner'] == 'money-voucher:1:0'


@pytest.mark.parametrize('lease', [LEASE, None])
def test_phone_locks_released_on_error(tmp_path: Path, lease: str | None):
    ev: list = []

    class Boom(FakeBridge):
        def call(self, name: str, **kw: object) -> _Res:
            if name == 'phone_approve_payment':
                raise RuntimeError('boom')
            return super().call(name, **kw)

    harness = FakeHarnessLock(ev, lease=lease)
    locks = m.PhoneLocks(shared=FakeShared(ev), harness=harness, serial='S', owner='o')
    r = _runner(tmp_path, Boom(ev), phone_locks=locks)
    with pytest.raises(RuntimeError):
        r.pay_lottecard([], _since())
    assert ev[-1] == 'harness_release'
    assert ev.count('shared_acquire') == ev.count('shared_release')
    assert harness._lease_owner is None and locks.lease_owner() == 'o'


def test_phone_locks_release_harness_even_if_shared_release_fails():
    ev: list = []

    class BadRelease(FakeShared):
        def release(self, serial: str, owner: str) -> None:
            ev.append('shared_release')
            raise OSError('release fail')

    locks = m.PhoneLocks(shared=BadRelease(ev), harness=FakeHarnessLock(ev), serial='S', owner='o')
    with pytest.raises(OSError), locks.hold():
        pass
    assert ev == ['harness_acquire', 'shared_acquire', 'shared_release', 'harness_release']


def test_harness_lock_busy_no_approval(tmp_path: Path):
    # 하네스 잠금(파일 잠금·열쇠)을 못 잡음 → Abort, 공용 잠금은 건드리지 않는다
    ev: list = []
    b = FakeBridge(ev)
    locks = m.PhoneLocks(shared=FakeShared(ev), harness=FakeHarnessLock(ev, ok=False), serial='S', owner='o')
    r = _runner(tmp_path, b, phone_locks=locks)
    with pytest.raises(m.Abort):
        r.pay_lottecard([], _since())
    assert ev == ['harness_acquire']
    assert 'p1' in b.closed  # 결제창을 닫았다


def test_shared_lock_busy_no_approval_and_harness_released(tmp_path: Path):
    # 파일 잠금만 잡힌 뒤 공용 잠금을 못 잡음 → Abort, 파일 잠금은 푼다
    ev: list = []
    b = FakeBridge(ev)
    locks = m.PhoneLocks(shared=FakeShared(ev, ok=False), harness=FakeHarnessLock(ev), serial='S', owner='o')
    r = _runner(tmp_path, b, phone_locks=locks)
    with pytest.raises(m.Abort):
        r.pay_lottecard([], _since())
    assert 'approve' not in ev and 'read_code' not in ev
    assert ev == ['harness_acquire', 'shared_acquire', 'harness_release']
    assert 'p1' in b.closed


def test_recipient_option_beats_env(monkeypatch, tmp_path: Path):
    # 옵션이 없으면 환경변수, 옵션이 있으면 옵션(가짜 값만 쓴다)
    monkeypatch.setenv(m.ENV_RECIPIENT_NAME, '환경')
    monkeypatch.setenv(m.ENV_RECIPIENT_PHONE, '010-0000-0000')
    captured: dict = {}

    class Stop(Exception):
        pass

    class S:
        class _T:
            def get_secret_value(self) -> str:
                return 't'

        bridge_token = _T()
        bridge_url = 'http://127.0.0.1:1'

    monkeypatch.setattr(m, '_settings', lambda: S())

    def fake_save_run(path: Path, run: dict) -> None:
        raise Stop()

    orig = m.Runner.__init__

    def spy(self, *a, **kw):  # type: ignore[no-untyped-def]
        orig(self, *a, **kw)
        captured['name'] = self.recipient_name
        captured['phone'] = self.recipient_phone

    monkeypatch.setattr(m.Runner, '__init__', spy)
    monkeypatch.setattr(m, 'save_run', fake_save_run)
    monkeypatch.setattr(m.WindowGuard, 'names', lambda self: [])

    def run(argv: list[str]) -> None:
        # 상태 파일 쓰기에서 멈춘다(브릿지·창에 닿기 전)
        try:
            m.main(argv)
        except Stop:
            pass

    base = ['--stage', 'checkout', '--state', str(tmp_path / 's.json'), '--no-slack']
    run(base)
    assert captured == {'name': '환경', 'phone': '01000000000'}
    captured.clear()
    run([*base, '--recipient-name', '옵션'])
    assert captured['name'] == '옵션' and captured['phone'] == '01000000000'


# ─── 비밀번호 입력 뒤 폰 거절 → [결제 완료] 재시도(2026-12-01) ───

PIN_STEPS = [
    ('결제창 숫자코드 입력', True),
    ('결제 비밀번호 입력(6자리)', True),
    ('결제 실패: verify-failed', False),
]


class _ResS(_Res):
    def __init__(self, result: str, steps: list) -> None:
        super().__init__(result)
        self.steps = steps


class DoneBridge(FakeBridge):
    """폰 승인은 거절+진행 로그, [결제 완료] 누른 횟수·완료 확인 응답을 흉내 낸다."""

    def __init__(self, events: list, steps: list, done_after: int | None) -> None:
        super().__init__(events, approve_reply='refused: verify-failed')
        self.steps = steps
        self.done_after = done_after  # [결제 완료]를 이만큼 누른 뒤 완료 화면(None 이면 끝까지 안 뜸)
        self.done_clicks = 0

    def call(self, name: str, **kw: object) -> _Res:
        if name == 'phone_approve_payment':
            self.events.append('approve')
            self.approve_args = dict(kw)
            return _ResS(self.approve_reply, self.steps)
        code = str(kw.get('code') or '')
        if name == 'run_js' and code == m._LOTTECARD_DONE_JS:
            self.events.append('done_click')
            self.done_clicks += 1
            return _Res('{"clicked": true}')
        if name == 'run_js' and 'amount70' in code:
            self.events.append('done_check')
            if self.done_after is not None and self.done_clicks >= self.done_after:
                return _Res('{"done": true, "no": "202612011000000001", "amount70": true}')
            return _Res('{"done": false}')
        return super().call(name, **kw)


class RecNotifier(m.Notifier):
    def __init__(self) -> None:
        super().__init__(False, None)
        self.posts: list[str] = []
        self.unmasked: list[str] = []

    def post(self, text: str) -> bool:
        self.posts.append(text)
        return True

    def post_unmasked(self, text: str) -> bool:
        self.unmasked.append(text)
        return True


def _pin_runner(tmp_path: Path, b: FakeBridge, **kw: object) -> tuple[m.Runner, RecNotifier, list]:
    run = m._new_run('pay')
    run['pay_click_kst'] = run['started_kst']
    notify = RecNotifier()
    sleeps: list = []
    r = m.Runner(
        b,  # type: ignore[arg-type]
        'pay',
        'contact',
        1,
        notify,
        tmp_path / 'state.json',
        run,
        sleep=sleeps.append,
        **kw,  # type: ignore[arg-type]
    )
    return r, notify, sleeps


def test_pin_entered():
    assert m.pin_entered(PIN_STEPS)
    assert not m.pin_entered([('결제창 숫자코드 입력', True), ('결제 비밀번호 입력(6자리)', False)])
    assert not m.pin_entered([('결제창 숫자코드 입력', True), ('결제 실패: stuck', False)])
    assert not m.pin_entered([])


def test_ars_approved_phone_then_presses_pc_complete(tmp_path: Path):
    """폰 인증 성공 뒤에만 기존 PC 결제 완료와 주문 확인이 이어진다."""
    events: list = []
    bridge = DoneBridge(events, [('ARS 인증 완료', True)], done_after=1)
    bridge.approve_reply = 'ok'
    runner, _, _ = _pin_runner(tmp_path, bridge, amount_krw=300_000)
    assert runner.pay_lottecard([], _since()) == m.R_SUCCESS
    assert bridge.approve_args['amountKrw'] == 300_000
    assert events.index('approve') < events.index('done_click') < events.index('done_check')


def test_refused_after_pin_presses_done_until_complete(tmp_path: Path):
    ev: list = []
    b = DoneBridge(ev, PIN_STEPS, done_after=3)
    r, notify, sleeps = _pin_runner(tmp_path, b)
    assert r.pay_lottecard([], _since()) == m.R_SUCCESS
    assert b.done_clicks == 3
    assert sleeps == [m.DONE_RETRY_GAP_S] * 3
    # 숫자코드를 슬랙에 올리는 사람 입력 대기로 가지 않았다
    assert notify.unmasked == []
    assert not any('사람 입력 대기' in p for p in notify.posts)
    st = m.load_state(tmp_path / 'state.json')['runs'][-1]
    assert st['result'] == m.R_SUCCESS and st['order_no'] == '202612011000000001'
    assert r.summary['pin_done_tries'] == 3


def test_refused_after_pin_gives_up_after_six_then_history(tmp_path: Path):
    ev: list = []
    b = DoneBridge(ev, PIN_STEPS, done_after=None)
    r, notify, sleeps = _pin_runner(tmp_path, b)
    # 주문내역에 새 번호가 없으면 '안됨' — 재결제하지 않는다
    assert r.pay_lottecard([], _since()) == m.R_NOT_PAID
    assert b.done_clicks == m.DONE_RETRY_TIMES == 6
    assert len(sleeps) == 6 and all(s == 8.0 for s in sleeps)
    assert 'history' in ev
    assert ev.count('approve') == 1
    assert notify.unmasked == []
    assert r.run['step'] == 'done'


def test_refused_before_pin_keeps_human_wait(tmp_path: Path):
    ev: list = []
    steps = [('결제창 숫자코드 입력', True), ('결제 실패: stuck', False)]
    b = DoneBridge(ev, steps, done_after=None)
    r, notify, _ = _pin_runner(tmp_path, b)
    waited: list = []

    def fake_wait(seconds: float) -> None:
        waited.append(r.run['step'])

    r.wait_done = fake_wait  # type: ignore[method-assign]
    assert r.pay_lottecard([], _since()) == m.R_NOT_PAID
    # 지금 동작 그대로: 숫자코드 슬랙 + 사람 입력 대기, [결제 완료] 재시도 없음
    assert b.done_clicks == 0
    assert len(notify.unmasked) == 1 and '1234567' in notify.unmasked[0]
    assert waited == ['waiting_human']


def test_lcac_force_stop_before_approve(tmp_path: Path):
    ev: list = []
    b = FakeBridge(ev, approve_reply='refused: dry-run (typed 1 digits then cancelled)')

    def stop() -> str:
        ev.append('lcac')
        return '끔'

    r = _runner(tmp_path, b, dry_run_digits=1, stop_lcac=stop)
    r.pay_lottecard([], _since())
    assert ev.index('read_code') < ev.index('lcac') < ev.index('approve')
    assert r.summary['lcac_stop'] == '끔'


def test_lcac_force_stop_failure_only_warns(tmp_path: Path):
    ev: list = []
    b = FakeBridge(ev, approve_reply='refused: dry-run (typed 1 digits then cancelled)')

    def boom() -> str:
        raise OSError('adb 없음')

    r = _runner(tmp_path, b, dry_run_digits=1, stop_lcac=boom)
    assert r.pay_lottecard([], _since()) == m.R_DRY_RUN
    assert 'approve' in ev
    assert r.summary['lcac_stop'].startswith('오류')


def test_force_stop_lcac_uses_adb_without_window(monkeypatch):
    import subprocess

    from samba_agent.ops import ssg_gift_accept as sga

    calls: list = []
    monkeypatch.setattr(sga, 'find_phone_serial', lambda adb, want: 'dev-1')
    monkeypatch.delenv('SAMBA_ADB_SERVER', raising=False)

    class Done:
        returncode = 0

    def fake_run(cmd, **kw):  # type: ignore[no-untyped-def]
        calls.append((cmd, kw))
        return Done()

    monkeypatch.setattr(subprocess, 'run', fake_run)
    assert m.force_stop_lcac(adb='adb.exe') == '끔'
    cmd, kw = calls[0]
    assert cmd == ['adb.exe', '-s', 'dev-1', 'shell', 'am', 'force-stop', 'com.lcacApp']
    assert kw['creationflags'] == getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    # 폰을 못 찾으면 adb 를 부르지 않고 경고만
    monkeypatch.setattr(sga, 'find_phone_serial', lambda adb, want: None)
    assert m.force_stop_lcac(adb='adb.exe') == '폰 못 찾음'
    assert len(calls) == 1


def test_preflight_blocks_unfinished_pin_retry():
    st = {'runs': [_run('pay', '2026-11-29T10:00:00+09:00', None, 'pin_done_retry')]}
    assert m.preflight(st, '2026-11-30', force=False)


def test_phone_locks_priority_passed():
    ev: list = []
    got: dict = {}

    class Shared(FakeShared):
        def acquire(self, serial, owner, minutes=30, wait=1800, note='', priority='batch'):  # type: ignore[no-untyped-def,override]
            got['priority'] = priority
            return True

    locks = m.PhoneLocks(shared=Shared(ev), harness=FakeHarnessLock(ev), serial='S', owner='o', priority='gift')
    with locks.hold():
        pass
    assert got['priority'] == 'gift'
    assert m.PhoneLocks(shared=Shared(ev), harness=FakeHarnessLock(ev), serial='S', owner='o').priority == 'pay'


def test_busy_retry_is_180_tries():
    # 브릿지 busy(409)는 1초 간격 최대 180회 — 다른 세션이 30초 넘게 쥐어 결제 직전 '중단'이 잦았다(2026-12-01)
    assert m.BUSY_TRIES == 180


def test_finish_by_history_puts_reason_in_summary(tmp_path: Path):
    # 폰 승인이 비밀번호 전에 실패해 주문내역으로 끝나도 사유가 요약(채우기가 읽는 마지막 JSON)에 남는다
    r = _runner(tmp_path, FakeBridge([]))
    assert r.finish_by_history([], _since(), '폰 승인 실패 후 사람 입력 시간 만료') == m.R_NOT_PAID
    assert r.summary['reason'] == '폰 승인 실패 후 사람 입력 시간 만료'
    assert r.summary['history_check'] == m.R_NOT_PAID


# ─── 헥토 창 뒤 같은 주문서 탭으로 다시 누르기 ───

HECTO = {'id': 'p1', 'url': 'https://npg.settlebank.co.kr/pay', 'title': '헥토파이낸셜', 'text': '결제 수단 선택'}
LOTTE = {'id': 'p2', 'url': 'https://sps.lottecard.co.kr/app/paypage', 'title': '롯데카드', 'text': ''}


def _snap(**over: object) -> dict:
    s = {'ok': True, 'tab': 't1', 'url': URL, 'tree': FORM_TREE, 'text': FORM_TEXT, 'notice': '', 'popups': []}
    s.update(over)
    return s


class CheckoutBridge:
    """결제하기·팝업 읽기·주문서 재확인 스크립트에 차례로 답하는 가짜 브릿지(실제 브라우저·결제 없음)."""

    def __init__(
        self, popup_rounds: list[list[dict]], rechecks: list[dict] | None = None, warn: list[str] | None = None
    ) -> None:
        self.popup_rounds = list(popup_rounds)
        self.rechecks = list(rechecks or [])
        self.warn = warn or []
        self.pay_clicks = 0
        self.recheck_calls = 0
        self.closed: list[str] = []
        self.current: list[dict] = []

    def call(self, name: str, **kw: object) -> _Res:
        import json

        if name == 'list_tabs':
            tabs = [{'id': p['id'], 'kind': 'popup'} for p in self.current] + [{'id': 't1', 'kind': 'tab'}]
            return _Res(json.dumps(tabs))
        if name == 'close_tab':
            self.closed.append(str(kw.get('id')))
            self.current = [p for p in self.current if p['id'] != kw.get('id')]
            return _Res('ok')
        code = str(kw.get('code') or '')
        if '결제하기 버튼 없음' in code:
            assert '"t1"' in code  # 같은 주문서 탭에서 누른다
            self.pay_clicks += 1
            self.current = self.popup_rounds.pop(0)
            return _Res(json.dumps({'ok': True, 'amount': m.AMOUNT_KRW}))
        if '주문서 탭 없음' in code:
            self.recheck_calls += 1
            return _Res(json.dumps(self.rechecks.pop(0) if self.rechecks else _snap()))
        if 'popups:out' in code:
            return _Res(json.dumps({'popups': self.current, 'url': URL, 'warn': self.warn}))
        raise AssertionError(f'예상 밖 스크립트: {code[:60]}')


def _loop_runner(tmp_path: Path, b: CheckoutBridge, max_retries: int = 5) -> tuple[m.Runner, list]:
    r = m.Runner(
        b,  # type: ignore[arg-type]
        'popup',
        'link',
        max_retries,
        m.Notifier(False, None),
        tmp_path / 'state.json',
        m._new_run('popup'),
        sleep=lambda s: None,
    )
    opened: list = []

    def fake_open() -> m.OrderForm:
        opened.append(1)
        r.tab = 't1'
        return m.parse_order_form(URL, FORM_TREE, FORM_TEXT)

    r.open_checkout = fake_open  # type: ignore[method-assign]
    return r, opened


def test_hecto_retry_keeps_same_checkout_tab(tmp_path: Path, monkeypatch):
    slept: list = []
    monkeypatch.setattr(m.time, 'sleep', slept.append)
    b = CheckoutBridge([[HECTO], [LOTTE]])
    r, opened = _loop_runner(tmp_path, b)
    assert r.attempt_loop() == 'lottecard'
    # 재시도 한 번 = 2초 대기 한 번(팝업 폴링의 1초 대기는 따로 섞인다)
    assert slept.count(2) == 1
    assert len(opened) == 1  # 주문서는 한 번만 연다
    assert b.pay_clicks == 2 and b.recheck_calls == 1
    assert b.closed == ['p1']  # 헥토 창만 닫고 주문서 탭(t1)은 남긴다
    assert r.run['attempts'] == 2 and r.run['hecto'] == 1


class SlowCloseBridge(CheckoutBridge):
    """close_tab 을 불러도 결제창이 바로 안 사라지고 list_tabs 몇 번 뒤에 사라진다(2026-12-01 실기)."""

    def __init__(self, *a: object, lag: int = 2, **k: object) -> None:
        super().__init__(*a, **k)  # type: ignore[arg-type]
        self.lag = lag
        self.pending: list[str] = []

    def call(self, name: str, **kw: object) -> _Res:
        if name == 'close_tab':
            self.closed.append(str(kw.get('id')))
            self.pending.append(str(kw.get('id')))
            return _Res('ok')
        if name == 'list_tabs' and self.pending:
            if self.lag <= 0:
                self.current = [p for p in self.current if p['id'] not in self.pending]
                self.pending = []
            else:
                self.lag -= 1
        return super().call(name, **kw)


def test_hecto_retry_waits_until_popups_really_closed(tmp_path: Path, monkeypatch):
    # 닫은 결제창이 늦게 사라져도 사라질 때까지 기다렸다가 같은 주문서로 다시 누른다(2초만 보고 포기하지 않음)
    monkeypatch.setattr(m.time, 'sleep', lambda s: None)
    b = SlowCloseBridge([[HECTO], [LOTTE]], lag=3)
    r, opened = _loop_runner(tmp_path, b)
    assert r.attempt_loop() == 'lottecard'
    assert b.pay_clicks == 2 and b.recheck_calls == 1 and len(opened) == 1


def test_hecto_popups_never_close_still_stops(tmp_path: Path, monkeypatch):
    # 끝내 안 사라지면 기다림이 끝난 뒤 재확인이 '결제창이 아직 열려 있음'으로 중단 — 다시 누르지 않는다
    clock = [0.0]
    monkeypatch.setattr(m.time, 'sleep', lambda s: clock.__setitem__(0, clock[0] + s))
    monkeypatch.setattr(m.time, 'monotonic', lambda: clock[0])
    still = [{'id': HECTO['id'], 'url': HECTO.get('url', '')}]
    b = SlowCloseBridge([[HECTO], [LOTTE]], rechecks=[_snap(popups=still)], lag=10_000)
    r, _ = _loop_runner(tmp_path, b)
    with pytest.raises(m.Abort, match='아직 열려 있음'):
        r.attempt_loop()
    assert b.pay_clicks == 1
    # 기다림은 POPUP_CLOSE_WAIT_S 근처에서 끝난다(끝없이 기다리지 않음)
    assert m.POPUP_CLOSE_WAIT_S <= clock[0] <= m.POPUP_CLOSE_WAIT_S + 5


def test_hecto_retry_bound_kept(tmp_path: Path, monkeypatch):
    slept: list = []
    monkeypatch.setattr(m.time, 'sleep', slept.append)
    b = CheckoutBridge([[dict(HECTO, id=f'h{i}')] for i in range(3)])
    r, opened = _loop_runner(tmp_path, b, max_retries=3)
    assert r.attempt_loop() == 'hecto_only'
    assert slept.count(2) == 2
    assert b.pay_clicks == 3 and b.recheck_calls == 2 and len(opened) == 1
    assert 't1' not in b.closed


@pytest.mark.parametrize(
    'text,warn',
    [
        ('카드사 승인 거절되었습니다', []),
        ('1일 결제 한도를 초과하였습니다', []),
        ('결제 수단 선택', ['구매 한도 초과로 결제할 수 없습니다']),
    ],
)
def test_hecto_refusal_or_limit_never_retried(tmp_path: Path, text: str, warn: list):
    b = CheckoutBridge([[dict(HECTO, text=text)], [LOTTE]], warn=warn)
    r, _ = _loop_runner(tmp_path, b)
    with pytest.raises(m.Abort, match='거절·한도'):
        r.attempt_loop()
    assert b.pay_clicks == 1 and b.recheck_calls == 0
    assert b.closed == ['p1']


@pytest.mark.parametrize(
    'snap,why',
    [
        (_snap(tree=FORM_TREE.replace('70,000원 결제하기', '69,000원 결제하기')), 'pay_button_amount'),
        (_snap(text=FORM_TEXT.replace('7만원 상품권 70,000원', '7만원 상품권 80,000원')), 'amount'),
        (_snap(url='https://www.musinsa.com/order/order-form?id=2'), '주소가 바뀜'),
        (_snap(tab='t9'), '다른 탭'),
        (_snap(popups=[{'id': 'p9', 'url': 'about:blank'}]), '결제창 1개'),
        (_snap(notice='카드 한도초과 안내'), '안내'),
        ({'ok': False, 'why': '주문서 탭 없음'}, '다시 읽기 실패'),
    ],
)
def test_recheck_mismatch_stops_without_retry(tmp_path: Path, snap: dict, why: str):
    b = CheckoutBridge([[HECTO], [LOTTE]], rechecks=[snap])
    r, opened = _loop_runner(tmp_path, b)
    with pytest.raises(m.Abort, match='재확인 실패') as ei:
        r.attempt_loop()
    assert why in str(ei.value)
    assert b.pay_clicks == 1 and len(opened) == 1  # 두 번째 결제하기는 누르지 않는다


def test_recheck_bridge_error_is_uncertain(tmp_path: Path):
    b = CheckoutBridge([[HECTO], [LOTTE]])
    r, _ = _loop_runner(tmp_path, b)
    real = b.call

    def flaky(name: str, **kw: object) -> _Res:
        if '주문서 탭 없음' in str(kw.get('code') or ''):
            from samba_agent.bridge.client import FailReason

            raise m.BridgeError(FailReason.UNKNOWN, '끊김')
        return real(name, **kw)

    b.call = flaky  # type: ignore[method-assign]
    with pytest.raises(m.Abort, match='상태 모름'):
        r.attempt_loop()
    assert b.pay_clicks == 1


def test_same_checkout_problems_clean():
    form = m.parse_order_form(URL, FORM_TREE, FORM_TEXT)
    assert m.same_checkout_problems(form, 't1', _snap()) == []
    assert m.same_checkout_problems(form, None, _snap()) == ['주문서 탭을 모름']


def test_refusal_notices():
    assert m.refusal_notices(['결제 수단 선택', '']) == []
    assert m.refusal_notices(['Card DECLINED']) != []
    assert m.popup_refusals([{'title': '헥토', 'text': '이용 제한된 카드'}], []) != []


def test_main_preflight_block_marks_last_step(tmp_path: Path, capsys):
    import json

    st = tmp_path / 'state.json'
    today = m.now_kst().isoformat(timespec='seconds')
    m.save_run(st, _run('pay', today, m.R_SUCCESS, no='202612010000000001'))
    assert m.main(['--stage', 'pay', '--state', str(st), '--no-slack']) == 2
    s = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert s['result'] == m.R_ABORT and s['last_step'] == 'preflight'


# ─── 상품 페이지 로그아웃 → 삼바브라우저 자동로그인(사용자 2026-12-14) ───


class LoginBridge:
    """상품 페이지 열기 스크립트에 차례로 답하고, login 도구 호출을 기록하는 가짜 브릿지."""

    def __init__(self, opens: list[dict], login_replies: list[str]) -> None:
        self.opens = list(opens)
        self.login_replies = list(login_replies)
        self.calls: list[tuple[str, dict]] = []

    def call(self, name: str, **kw: object) -> _Res:
        import json

        self.calls.append((name, dict(kw)))
        if name == 'login':
            return _Res(self.login_replies.pop(0))
        if name in ('switch_tab', 'close_tab'):
            return _Res('ok')
        code = str(kw.get('code') or '')
        if '로그아웃 링크 없음' in code:
            return _Res(json.dumps(self.opens.pop(0)))
        raise AssertionError(f'예상 밖 호출: {name} {code[:60]}')


def _login_runner(tmp_path: Path, b: LoginBridge, monkeypatch) -> m.Runner:
    monkeypatch.setattr(m, 'LOGIN_SETTLE_S', 0)
    r = m.Runner(
        b,  # type: ignore[arg-type]
        'popup',
        'link',
        1,
        m.Notifier(False, None),
        tmp_path / 'state.json',
        m._new_run('popup'),
        sleep=lambda s: None,
    )
    r.profile = 'cheld0623'
    return r


def test_로그아웃이면_자동로그인하고_상품페이지를_다시_연다(tmp_path, monkeypatch):
    b = LoginBridge(
        [
            {'ok': False, 'tab': 't1', 'why': m.NOT_SIGNED_IN_WHY},
            {'ok': False, 'tab': 't2', 'why': '선물하기 (회원 전용) 버튼 없음'},
        ],
        ['submitted: login form filled', 'already signed in'],
    )
    r = _login_runner(tmp_path, b, monkeypatch)
    with pytest.raises(m.Abort, match='선물하기'):
        r.open_checkout()
    names = [n for n, _ in b.calls]
    assert names.count('login') == 2
    assert ('login', {'accountLabel': 'cheld0623'}) in b.calls
    assert ('close_tab', {'id': 't1'}) in b.calls  # 로그인한 탭은 닫고 새로 연다
    assert r.summary['auto_login'] == '성공'


def test_자동로그인이_안_되면_예전처럼_로그인_안_됨으로_중단한다(tmp_path, monkeypatch):
    b = LoginBridge(
        [{'ok': False, 'tab': 't1', 'why': m.NOT_SIGNED_IN_WHY}],
        ['no saved account for this host'],
    )
    r = _login_runner(tmp_path, b, monkeypatch)
    with pytest.raises(m.Abort, match='로그인 안 됨'):
        r.open_checkout()
    assert [n for n, _ in b.calls].count('login') == 1
    assert not b.opens  # 상품 페이지를 다시 열지 않는다


def test_로그인돼_있으면_login을_부르지_않는다(tmp_path, monkeypatch):
    b = LoginBridge([{'ok': False, 'tab': 't1', 'why': '선물하기 (회원 전용) 버튼 없음'}], [])
    r = _login_runner(tmp_path, b, monkeypatch)
    with pytest.raises(m.Abort):
        r.open_checkout()
    assert 'login' not in [n for n, _ in b.calls]
