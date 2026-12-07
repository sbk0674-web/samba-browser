"""하드웨어 시리얼 → 실제 adb 연결 이름 확정(resolve_transport)과 상품권 결제 요청 조립 시험. 폰·adb 는 가짜."""

from __future__ import annotations

from pathlib import Path

import pytest

from samba_agent.ops import money_pay_phone as pp
from samba_agent.ops import money_voucher_buy as m
from tests.test_money_voucher_buy import FakeBridge, FakeHarnessLock, FakeShared, _runner, _since

SB = 'R3CRA05HY3R'  # 서병기(무선 연결만 — 이름에 시리얼 없음)
SH = 'R5CR30LFATY'  # 임성희(USB + 무선 둘)
SB_IP = '192.168.45.31:5555'
SH_IP = '192.168.45.32:5555'
SH_MDNS = f'adb-{SH}-abcdef._adb-tls-connect._tcp'


def _adb(devices: dict[str, str | None], *, offline: tuple[str, ...] = (), flip: dict[str, str] | None = None):
    """devices: {연결 이름: ro.serialno(None 이면 getprop 실패)}. flip: 두 번째 읽기부터 바뀌는 값."""
    reads: dict[str, int] = {}
    calls: list[list[str]] = []

    def run(args: list[str]) -> tuple[int, str]:
        calls.append(args)
        if args == ['devices']:
            rows = [f'{n}\tdevice' for n in devices] + [f'{n}\toffline' for n in offline]
            return 0, 'List of devices attached\n' + '\n'.join(rows) + '\n'
        if args[:1] == ['-s'] and args[2:] == ['shell', 'getprop', 'ro.serialno']:
            name = args[1]
            reads[name] = reads.get(name, 0) + 1
            if flip and name in flip and reads[name] >= 2:
                return 0, flip[name] + '\n'
            val = devices.get(name)
            return (1, '') if val is None else (0, val + '\n')
        return 1, ''

    run.calls = calls  # type: ignore[attr-defined]
    return run


def test_wireless_only_picks_ip_transport():
    run = _adb({SB_IP: SB, SH_IP: SH})
    pick = pp.resolve_transport(run, SB)
    assert pick.ok and pick.transport == SB_IP and pick.hardware == SB


def test_two_transports_prefer_usb_then_mdns_then_ip():
    assert pp.resolve_transport(_adb({SH_IP: SH, SH: SH}), SH).transport == SH
    assert pp.resolve_transport(_adb({SH_IP: SH, SH_MDNS: SH}), SH).transport == SH_MDNS


def test_not_connected_or_other_device_only_stops():
    assert not pp.resolve_transport(_adb({SH_IP: SH}), SB).ok
    assert pp.resolve_transport(_adb({}), SB).reason == '연결 안 됨'
    # offline 줄은 후보가 아니다
    assert not pp.resolve_transport(_adb({SH_IP: SH}, offline=(SB_IP,)), SB).ok


def test_exact_match_only_no_substring():
    # 이름에 시리얼이 들어 있어도 실제 ro.serialno 가 다르면 후보가 아니다
    run = _adb({f'x{SB}x': 'OTHER0000'})
    assert not pp.resolve_transport(run, SB).ok


def test_unreadable_connection_is_unconfirmed_not_not_connected():
    pick = pp.resolve_transport(_adb({SB_IP: None, SH_IP: SH}), SB)
    assert not pick.ok and '미확정' in pick.reason


def test_unreadable_extra_connection_does_not_block_a_proven_match():
    pick = pp.resolve_transport(_adb({SB_IP: SB, '192.168.45.99:5555': None}), SB)
    assert pick.transport == SB_IP


def test_held_lock_for_other_device_stops_before_adb():
    run = _adb({SB_IP: SB})
    pick = pp.resolve_transport(run, SB, locked_serial=SH)
    assert not pick.ok and run.calls == []  # type: ignore[attr-defined]
    assert pp.resolve_transport(run, SB, locked_serial=SB).ok


def test_connection_changed_during_check_stops():
    run = _adb({SB_IP: SB}, flip={SB_IP: SH})
    assert not pp.resolve_transport(run, SB).ok


def test_address_and_port_rotate_and_old_address_is_reused():
    devices = {SB_IP: SB}
    run = _adb(devices)
    assert pp.resolve_transport(run, SB, SB).transport == SB_IP
    new_address = '192.0.2.27:41235'
    devices.update({SB_IP: SH, new_address: SB})
    assert pp.resolve_transport(run, SB, SB).transport == new_address


def test_adb_failure_stops():
    assert not pp.resolve_transport(lambda a: (1, ''), SB).ok
    assert not pp.resolve_transport(_adb({SB_IP: SB}), '').ok


# ───────────────────────── 승인 요청 조립 ─────────────────────────


def _env(monkeypatch: pytest.MonkeyPatch, serial: str) -> None:
    monkeypatch.setenv('SAMBA_PAY_PHONE', serial)
    monkeypatch.setenv('SAMBA_PAY_PHONE_EXPLICIT', '1')


def test_request_carries_transport_summary_keeps_hardware(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _env(monkeypatch, SB)
    ev: list = []
    b = FakeBridge(ev)
    monkeypatch.setattr(m.Runner, 'wait_done', lambda *_: {'no': '202612011000000001', 'amount70': True})
    r = _runner(tmp_path, b, resolve_transport=lambda hw: pp.resolve_transport(_adb({SB_IP: SB}), hw))
    r.pay_lottecard([], _since())
    assert b.approve_args is not None and b.approve_args['phoneSerial'] == SB_IP
    assert r.summary['phone_serial'] == SB
    assert r.summary['phone_request_serial'] == SB_IP


def test_releases_distinct_ip_lease_after_approval(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _env(monkeypatch, SB)
    ev: list = []
    released: list[tuple[str, str]] = []

    class Shared(FakeShared):
        def release(self, serial: str, owner: str) -> None:
            released.append((serial, owner))

    lease = 'harness-phone:42:7'
    locks = m.PhoneLocks(shared=Shared(ev), harness=FakeHarnessLock(ev, lease=lease), serial=SB, owner='outer')
    bridge = FakeBridge(ev, approve_reply='refused: dry-run (typed 1 digits then cancelled)')
    r = _runner(tmp_path, bridge, phone_locks=locks, dry_run_digits=1,
                resolve_transport=lambda hw: pp.resolve_transport(_adb({SB_IP: SB}), hw))
    r.pay_lottecard([], _since())
    assert released == [(SB_IP, lease)]


def test_does_not_release_shared_hardware_lease_for_mdns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _env(monkeypatch, SB)
    ev: list = []
    released: list[tuple[str, str]] = []

    class Shared(FakeShared):
        def release(self, serial: str, owner: str) -> None:
            released.append((serial, owner))

    locks = m.PhoneLocks(shared=Shared(ev), harness=FakeHarnessLock(ev, lease='harness-phone:42:7'),
                         serial=SB, owner='outer')
    bridge = FakeBridge(ev, approve_reply='refused: dry-run (typed 1 digits then cancelled)')
    mdns = f'adb-{SB}-abcdef._adb-tls-connect._tcp'
    r = _runner(tmp_path, bridge, phone_locks=locks, dry_run_digits=1,
                resolve_transport=lambda hw: pp.resolve_transport(_adb({mdns: SB}), hw))
    r.pay_lottecard([], _since())
    assert released == []


def test_usb_transport_same_as_hardware_has_no_extra_field(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _env(monkeypatch, SH)
    ev: list = []
    b = FakeBridge(ev)
    monkeypatch.setattr(m.Runner, 'wait_done', lambda *_: {'no': '202612011000000001', 'amount70': True})
    r = _runner(tmp_path, b, resolve_transport=lambda hw: pp.resolve_transport(_adb({SH: SH, SH_IP: SH}), hw))
    r.pay_lottecard([], _since())
    assert b.approve_args is not None and b.approve_args['phoneSerial'] == SH
    assert r.summary['phone_serial'] == SH and 'phone_request_serial' not in r.summary


def test_unresolved_transport_aborts_before_approval(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _env(monkeypatch, SB)
    ev: list = []
    stopped: list = []
    b = FakeBridge(ev)
    r = _runner(
        tmp_path,
        b,
        resolve_transport=lambda hw: pp.resolve_transport(_adb({SH_IP: SH}), hw),  # 다른 기기만 연결
        stop_lcac=lambda: stopped.append(1) or '끔',
    )
    with pytest.raises(m.Abort, match='결제하지 않음'):
        r.pay_lottecard([], _since())
    assert 'approve' not in ev and stopped == []


def test_default_phone_without_explicit_sends_no_serial(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv('SAMBA_PAY_PHONE', raising=False)
    monkeypatch.delenv('SAMBA_PAY_PHONE_EXPLICIT', raising=False)
    ev: list = []
    b = FakeBridge(ev)
    monkeypatch.setattr(m.Runner, 'wait_done', lambda *_: {'no': '202612011000000001', 'amount70': True})
    called: list = []
    r = _runner(tmp_path, b, resolve_transport=lambda hw: called.append(hw))
    r.pay_lottecard([], _since())
    assert b.approve_args is not None and 'phoneSerial' not in b.approve_args and called == []
    assert r.summary['phone_serial'] is None


def test_no_phone_error_matches_request_transport_marker_keeps_hardware(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _env(monkeypatch, SB)
    ev: list = []
    b = FakeBridge(ev, approve_reply=f'refused: no-phone (phone {SB_IP} not connected)')
    seen: list = []
    r = _runner(
        tmp_path,
        b,
        no_phone_recover=True,
        resolve_transport=lambda hw: pp.resolve_transport(_adb({SB_IP: SB}), hw),
    )
    r.close_for_no_phone = lambda baseline, since, serial: seen.append(serial) or m.R_NOT_PAID  # type: ignore[method-assign]
    assert r.pay_lottecard([], _since()) == m.R_NOT_PAID
    assert seen == [SB]  # 마커의 시리얼은 하드웨어 정체성
    # 하드웨어 시리얼로 적힌 오류문은 요청한 연결 이름과 달라 복구 대상이 아니다
    seen.clear()
    b2 = FakeBridge([], approve_reply=f'refused: no-phone (phone {SB} not connected)')
    r2 = _runner(
        tmp_path,
        b2,
        no_phone_recover=True,
        resolve_transport=lambda hw: pp.resolve_transport(_adb({SB_IP: SB}), hw),
    )
    r2.close_for_no_phone = lambda baseline, since, serial: seen.append(serial) or m.R_NOT_PAID  # type: ignore[method-assign]
    r2.wait_done = lambda s: None  # type: ignore[method-assign]
    r2.finish_by_history = lambda *a, **k: m.R_UNKNOWN  # type: ignore[method-assign]
    r2.pay_lottecard([], _since())
    assert seen == []
