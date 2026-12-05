"""예약 경로: 폰 승인 'refused: stuck' 조치 알림 한 건(--no-slack 이어도 이 알림만 전송)."""

from pathlib import Path

from samba_agent.ops import money_voucher_buy as m
from test_money_voucher_buy import PIN_STEPS, DoneBridge, RecNotifier, _pin_runner, _since

STUCK_STEPS = [('결제창 숫자코드 입력', True), ('결제 실패: stuck', False)]


def _stuck_runner(tmp_path: Path, reply: str, alert: RecNotifier | None, monkeypatch, steps=STUCK_STEPS):
    monkeypatch.setattr(m, 'phone_label', lambda hw: '임성희폰')
    b = DoneBridge([], steps, done_after=None)
    b.approve_reply = reply
    r, notify, _ = _pin_runner(tmp_path, b)
    r.stuck_alert = alert
    waited: list = []
    r.wait_done = lambda seconds: waited.append(r.run['step'])  # type: ignore[method-assign]
    return r, notify, waited


def test_stuck_alert_once_with_action_and_no_secrets(tmp_path: Path, monkeypatch):
    alert = RecNotifier()
    r, notify, waited = _stuck_runner(tmp_path, 'refused: stuck', alert, monkeypatch)
    assert r.pay_lottecard([], _since()) == m.R_NOT_PAID
    assert len(alert.posts) == 1 and alert.unmasked == []
    text = alert.posts[0]
    assert '임성희폰' in text and '디지로카' in text and '남은 시간' in text
    assert '진행 중인 건만 확인' in text and '로그인 만료' not in text  # 원인 단정 금지
    assert '1234567' not in text  # 숫자코드 원문 금지
    # 기존 흐름 유지: 숫자코드 한 줄 + 사람 입력 대기
    assert len(notify.unmasked) == 1 and waited == ['waiting_human']


def test_stuck_alert_skipped_for_other_refusal_or_unset(tmp_path: Path, monkeypatch):
    alert = RecNotifier()
    r, _n, _w = _stuck_runner(tmp_path, 'refused: verify-failed', alert, monkeypatch)
    r.pay_lottecard([], _since())
    assert alert.posts == []
    r2, _n2, waited = _stuck_runner(tmp_path, 'refused: stuck', None, monkeypatch)
    assert r2.pay_lottecard([], _since()) == m.R_NOT_PAID and waited == ['waiting_human']


def test_stuck_alert_failure_keeps_flow(tmp_path: Path, monkeypatch):
    class Boom(RecNotifier):
        def post(self, text: str) -> bool:
            raise RuntimeError('slack down')

    r, notify, waited = _stuck_runner(tmp_path, 'refused: stuck', Boom(), monkeypatch)
    assert r.pay_lottecard([], _since()) == m.R_NOT_PAID
    assert len(notify.unmasked) == 1 and waited == ['waiting_human']


def test_stuck_alert_skipped_after_pin(tmp_path: Path, monkeypatch):
    alert = RecNotifier()
    r, _n, _w = _stuck_runner(tmp_path, 'refused: stuck', alert, monkeypatch, steps=PIN_STEPS)
    r.pay_lottecard([], _since())
    assert alert.posts == []  # 비밀번호 입력 뒤는 별도 경로


def test_phone_label_fallbacks(monkeypatch):
    import samba_agent.ops.money_pay_phone as pp

    monkeypatch.setattr(pp, 'db_path_default', lambda: 'x')
    monkeypatch.setattr(pp, 'read_keymaster_phones', lambda p: {'서병기': 'AAAA1111', '임성희': 'BBBB2222'})
    assert m.phone_label('BBBB2222') == '임성희폰'
    assert m.phone_label('AAAA1111') == '서병기폰'
    assert m.phone_label('CCCC3333') == '폰 …3333'  # 확인 못 하면 끝 4자리만
    assert m.phone_label(None) == '결제 폰 미확인'
    assert 'CCCC3333' not in m.stuck_alert_text(m.phone_label('CCCC3333'), 125)


def test_stuck_alert_text_remaining_time():
    assert '2분 5초' in m.stuck_alert_text('임성희폰', 125)


def test_main_wires_alert_only_for_scheduled_path(monkeypatch, tmp_path):
    seen: dict = {}

    class StopRun(Exception):
        pass

    real_runner = m.Runner

    def spy(*a, **k):  # type: ignore[no-untyped-def]
        r = real_runner(*a, **k)
        seen['r'] = r
        return r

    class Tok:
        def get_secret_value(self) -> str:
            return 't'

    class Settings:
        bridge_token = Tok()
        bridge_url = 'http://x'
        slack_bot_token = None

    def boom(self) -> None:  # type: ignore[no-untyped-def]
        raise StopRun

    monkeypatch.setattr(m, 'Runner', spy)
    monkeypatch.setattr(m, '_settings', lambda: Settings())
    monkeypatch.setattr(m, 'preflight', lambda *a, **k: None)
    monkeypatch.setattr(m.WindowGuard, 'open', boom)
    for explicit, attempt, expect in (('1', 'a1', True), ('', 'a1', False), ('1', None, False)):
        monkeypatch.setenv('SAMBA_PAY_PHONE_EXPLICIT', explicit)
        argv = ['--stage', 'pay', '--no-slack', '--no-phone-lock', '--state', str(tmp_path / 'state.json')]
        if attempt:
            argv += ['--attempt-id', attempt, '--target-account', 'x']
        seen.clear()
        try:
            m.main(argv)
        except StopRun:
            pass
        assert 'r' in seen
        assert (seen['r'].stuck_alert is not None) is expect
