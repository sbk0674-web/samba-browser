"""폰별 잠금 — 상품권 채우기를 다른 폰으로 하면 그 폰만 막히고 임성희폰 하네스 작업은 계속 돈다(2026-12-01)."""

from __future__ import annotations

import json
import os
import time

import pytest

from samba_agent.ops import musinsa_hold as mh
from samba_agent.ops import ssg_gift_accept as sga

OTHER = 'R9OTHERPHONE'


def test_pay_phone_reads_env(monkeypatch):
    monkeypatch.delenv('SAMBA_PAY_PHONE', raising=False)
    assert sga.pay_phone() == sga.DEFAULT_PHONE
    monkeypatch.setenv('SAMBA_PAY_PHONE', f' {OTHER} ')
    assert sga.pay_phone() == OTHER


def test_lock_path_default_keeps_old_name_other_phone_gets_own_file(tmp_path):
    base = str(tmp_path / 'phone.lock')
    assert sga.lock_path_for(base, sga.DEFAULT_PHONE) == base
    assert sga.lock_path_for(base, '') == base
    assert sga.lock_path_for(base, OTHER) == str(tmp_path / f'phone-{OTHER}.lock')
    # 무선 디버깅 이름처럼 이상한 글자는 파일 이름에 쓸 수 있게 바꾼다
    assert sga.lock_path_for(base, 'adb-X:5555') == str(tmp_path / 'phone-adb-X_5555.lock')


def test_other_phone_file_lock_does_not_block_default_phone(tmp_path, monkeypatch):
    base = str(tmp_path / 'phone.lock')
    default_lock = sga.PhoneLock(base)
    other_lock = sga.PhoneLock(base)
    second_default = sga.PhoneLock(base)

    monkeypatch.delenv('SAMBA_PAY_PHONE', raising=False)
    assert default_lock._try_file_lock()
    try:
        # 같은 폰(기본 폰) 잠금은 막힌다
        assert not second_default._try_file_lock()
        # 다른 폰 잠금은 다른 파일이라 안 막힌다
        monkeypatch.setenv('SAMBA_PAY_PHONE', OTHER)
        assert other_lock._try_file_lock()
        other_lock._drop_file_lock()
    finally:
        default_lock._drop_file_lock()


def _write_hold(f, phone=None):
    data = {'pid': os.getpid(), 'since': time.time(), 'reason': '채우기'}
    if phone is not None:
        data['phone'] = phone
    f.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')


def test_hold_records_phone_and_only_that_phone_is_busy(tmp_path):
    f = tmp_path / 'hold.json'
    with mh.hold('채우기', f, phone=OTHER):
        assert json.loads(f.read_text(encoding='utf-8'))['phone'] == OTHER
        assert mh.held_phone(f) == OTHER
        # 다른 폰으로 채우는 중 — 임성희폰 일(선물 수락·롯데ON 송장)은 쉬지 않는다
        assert mh.phone_busy(sga.DEFAULT_PHONE, f) is None
        assert mh.phone_busy(OTHER, f) == '채우기'
        # 무선 디버깅 이름도 같은 폰으로 본다
        assert mh.phone_busy(f'adb-{OTHER}-abc._adb-tls-connect._tcp', f) == '채우기'
        # 무신사·29CM 주문 보류는 폰과 상관없이 그대로(같은 무신사 계정·머니)
        assert mh.blocks('MUSINSA', f) == '채우기'
        assert mh.blocks('29CM', f) == '채우기'
    assert mh.phone_busy(OTHER, f) is None


def test_old_hold_file_without_phone_means_default_phone(tmp_path):
    f = tmp_path / 'hold.json'
    _write_hold(f)
    assert mh.held_phone(f) == sga.DEFAULT_PHONE
    assert mh.phone_busy(sga.DEFAULT_PHONE, f) == '채우기'
    assert mh.phone_busy(OTHER, f) is None


def test_hold_defaults_to_process_phone(tmp_path, monkeypatch):
    monkeypatch.setenv('SAMBA_PAY_PHONE', OTHER)
    f = tmp_path / 'hold.json'
    with mh.hold('채우기', f):
        assert mh.held_phone(f) == OTHER


def test_phone_busy_without_serial_uses_process_phone(tmp_path, monkeypatch):
    f = tmp_path / 'hold.json'
    _write_hold(f, OTHER)
    monkeypatch.delenv('SAMBA_PAY_PHONE', raising=False)
    assert mh.phone_busy(path=f) is None
    monkeypatch.setenv('SAMBA_PAY_PHONE', OTHER)
    assert mh.phone_busy(path=f) == '채우기'


def test_phone_campaign_takes_lease_on_chosen_phone(monkeypatch):
    from samba_agent.ops import money_topup_fill as fill

    monkeypatch.setenv('SAMBA_PAY_PHONE', OTHER)
    calls: list[tuple[str, str]] = []

    class Lock:
        def acquire(self, serial, owner, **kw):
            calls.append(('acquire', serial))
            return True

        def heartbeat(self, serial, owner, minutes):
            calls.append(('heartbeat', serial))

        def release(self, serial, owner):
            calls.append(('release', serial))

    class Note:
        def post(self, _text):
            pass

    with fill.phone_campaign(Note(), lock_mod=Lock(), wake=lambda: ''):
        pass
    assert calls[0] == ('acquire', OTHER)
    assert calls[-1] == ('release', OTHER)
    assert all(s == OTHER for _, s in calls)


def test_fill_phone_option_sets_env(monkeypatch):
    from samba_agent.ops import money_topup_fill as fill

    # setenv 로 먼저 기록해 둬야 main 이 바꾼 값을 시험 끝에 되돌린다(다른 시험으로 새지 않게)
    monkeypatch.setenv('SAMBA_PAY_PHONE', sga.DEFAULT_PHONE)
    # 모르는 계정으로 바로 끝나게 해서 폰 옵션이 환경변수에 들어가는지만 본다
    rc = fill.main(['--phone', OTHER, '--accounts', 'nobody', '--plan'])
    assert rc == 2
    assert os.environ['SAMBA_PAY_PHONE'] == OTHER


@pytest.mark.parametrize('serial,expected', [(sga.DEFAULT_PHONE, None), (OTHER, OTHER)])
def test_voucher_pay_passes_phone_serial_only_for_other_phone(monkeypatch, tmp_path, serial, expected):
    """기본 폰이면 phoneSerial 을 안 넘긴다(예전 앱과 같은 요청), 다른 폰이면 넘긴다."""
    monkeypatch.setenv('SAMBA_PAY_PHONE', serial)
    from tests.test_money_voucher_buy import FakeBridge, _runner, _since

    monkeypatch.delenv('SAMBA_PAY_PHONE_EXPLICIT', raising=False)
    bridge = FakeBridge([], approve_reply='refused: dry-run (typed 2 digits then cancelled)')
    runner = _runner(tmp_path, bridge, dry_run_digits=2)
    runner.pay_lottecard([], _since())
    assert bridge.approve_args is not None
    assert bridge.approve_args.get('phoneSerial') == expected
    assert ('phoneSerial' in bridge.approve_args) == (expected is not None)
