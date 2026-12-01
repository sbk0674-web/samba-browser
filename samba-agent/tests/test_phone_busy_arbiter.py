"""하네스 폰 잠금(PHONE_BUSY)이 폰 관제탑 열쇠를 받고·놓고·양보하는지 — 관제탑은 가짜로 바꾼다."""

from __future__ import annotations

import pytest

from samba_agent.ops import phone_arbiter_client as client
from samba_agent.ops import ssg_gift_accept as sga


class FakeArbiter:
    def __init__(self, grant: bool = True) -> None:
        self.grant = grant
        self.calls: list[tuple] = []
        self.yield_now = False

    def acquire(self, serial, owner, *, priority, purpose, wait_s):
        self.calls.append(('acquire', serial, owner.split(':')[0], priority, purpose))
        return self.grant

    def release(self, serial, owner):
        self.calls.append(('release', serial, owner.split(':')[0]))

    def must_yield(self, serial, owner):
        return self.yield_now


@pytest.fixture
def fake(monkeypatch, tmp_path):
    f = FakeArbiter()
    monkeypatch.setattr(client, 'acquire', f.acquire)
    monkeypatch.setattr(client, 'release', f.release)
    monkeypatch.setattr(client, 'must_yield', f.must_yield)
    lock = sga.PhoneLock(str(tmp_path / 'phone.lock'))
    monkeypatch.setattr(sga, 'PHONE_BUSY', lock)
    return f, lock


def test_lock_takes_and_returns_lease_with_priority(fake):
    f, lock = fake
    with lock.priority('gift', 'SSG 선물 수락'), lock:
        with lock:  # 재진입은 열쇠를 다시 받지 않는다
            pass
    assert f.calls == [
        ('acquire', sga.DEFAULT_PHONE, 'harness-phone', 'gift', 'SSG 선물 수락'),
        ('release', sga.DEFAULT_PHONE, 'harness-phone'),
    ]


def test_default_priority_is_batch(fake):
    f, lock = fake
    with lock:
        pass
    assert f.calls[0][3] == 'batch'


def test_refused_lease_frees_file_lock(fake, tmp_path):
    f, lock = fake
    f.grant = False
    assert lock.acquire(timeout=0) is False
    f.grant = True
    other = sga.PhoneLock(str(tmp_path / 'phone.lock'))
    assert other.acquire(timeout=0) is True  # 파일 잠금이 남지 않았다
    other.release()


def test_phone_run_raises_yield_when_arbiter_asks(fake, monkeypatch):
    f, lock = fake
    monkeypatch.setattr(sga.subprocess, 'run', lambda *a, **k: pytest.fail('양보해야 하는데 adb 를 불렀다'))
    phone = sga.Phone('adb', 'serial')
    with lock:
        f.yield_now = True
        lock._last_check = 0.0
        with pytest.raises(sga.PhoneYield):
            phone._run('shell', 'echo')


def test_no_yield_check_without_lock(fake, monkeypatch):
    f, lock = fake
    f.yield_now = True

    class Done:
        stdout = b'ok'

    monkeypatch.setattr(sga.subprocess, 'run', lambda *a, **k: Done())
    assert sga.Phone('adb', 'serial')._run('shell', 'echo') == 'ok'


def test_phone_yield_is_gift_accept_error():
    assert issubclass(sga.PhoneYield, sga.GiftAcceptError)


def test_waiting_for_lease_does_not_keep_file_lock(fake, tmp_path, monkeypatch):
    # 관제탑이 열쇠를 안 주는 동안 파일 잠금을 쥐고 있으면, 열쇠를 쥔 채우기 프로세스가 자기 파일 잠금을 못 잡는다
    f, lock = fake
    f.grant = False
    monkeypatch.setattr(sga.PhoneLock, 'LEASE_TRY_S', 0.0)
    assert lock.acquire(timeout=0.2) is False
    other = sga.PhoneLock(str(tmp_path / 'phone.lock'))
    f.grant = True
    assert other.acquire(timeout=0) is True
    other.release()
    assert sum(1 for c in f.calls if c[0] == 'acquire') >= 2  # 여러 번 다시 물었다
