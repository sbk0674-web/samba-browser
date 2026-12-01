"""무신사 주문 보류(ops/musinsa_hold.py) — 채우기 중 무신사·29CM 주문을 비켜 두고, 끝나면 다시 넣는다."""

from __future__ import annotations

import json
import os
import sqlite3
import time

from samba_agent.ops import musinsa_hold as mh


def test_hold_writes_and_removes_file(tmp_path):
    f = tmp_path / 'hold.json'
    with mh.hold('채우기', f):
        assert f.exists()
        assert mh.active(f) == '채우기'
    assert not f.exists()
    assert mh.active(f) is None


def test_blocks_only_musinsa_and_29cm(tmp_path):
    f = tmp_path / 'hold.json'
    with mh.hold('채우기', f):
        assert mh.blocks('MUSINSA', f) == '채우기'
        assert mh.blocks('musinsa', f) == '채우기'
        assert mh.blocks('29CM', f) == '채우기'
        assert mh.blocks('LOTTEON', f) is None
        assert mh.blocks('SSG', f) is None
    assert mh.blocks('MUSINSA', f) is None


def test_dead_owner_or_old_file_is_cleaned(tmp_path):
    f = tmp_path / 'hold.json'
    f.write_text(json.dumps({'pid': 999999, 'since': time.time(), 'reason': 'x'}), encoding='utf-8')
    assert mh.active(f, alive=lambda pid: False) is None
    assert not f.exists()
    f.write_text(json.dumps({'pid': os.getpid(), 'since': time.time() - mh.MAX_AGE_S - 1, 'reason': 'x'}), encoding='utf-8')
    assert mh.active(f) is None
    assert not f.exists()


def test_broken_file_does_not_block(tmp_path):
    f = tmp_path / 'hold.json'
    f.write_text('{not json', encoding='utf-8')
    assert mh.active(f) is None


def test_wait_harness_idle(tmp_path):
    db = tmp_path / 'jobs.sqlite'
    con = sqlite3.connect(db)
    con.execute('CREATE TABLE jobs (order_no TEXT, state TEXT)')
    con.execute("INSERT INTO jobs VALUES ('A1', 'running')")
    con.commit()
    calls = []

    def sleep(s):
        calls.append(s)
        con.execute("UPDATE jobs SET state='done'")
        con.commit()

    assert mh.wait_harness_idle(60, db=db, sleep=sleep) is None
    assert calls  # 기다렸다
    con.execute("UPDATE jobs SET state='running'")
    con.commit()
    assert mh.wait_harness_idle(0, db=db, sleep=lambda s: None) == 'A1'
    con.close()


def test_phone_campaign_holds_pay_lease_and_releases(monkeypatch):
    from samba_agent.ops import money_topup_fill as fill

    calls = []

    class Lock:
        def acquire(self, serial, owner, minutes, wait, note, priority):
            calls.append(('acquire', owner.split(':')[0], priority))
            return True

        def heartbeat(self, serial, owner, minutes):
            calls.append(('beat',))

        def release(self, serial, owner):
            calls.append(('release', owner.split(':')[0]))

    class Note:
        def __init__(self):
            self.lines = []

        def post(self, t):
            self.lines.append(t)

    note = Note()
    with fill.phone_campaign(note, lock_mod=Lock(), wake=lambda: 'woke'):
        assert calls[0] == ('acquire', 'money-topup-fill', 'pay')
    assert calls[-1] == ('release', 'money-topup-fill')
    assert any('woke' in t for t in note.lines)


def test_phone_campaign_refuses_to_start_without_lease():
    import pytest

    from samba_agent.ops import money_topup_fill as fill

    class Lock:
        def acquire(self, *a, **k):
            return False

    with pytest.raises(RuntimeError), fill.phone_campaign(None, lock_mod=Lock(), wake=lambda: ''):
        pass
