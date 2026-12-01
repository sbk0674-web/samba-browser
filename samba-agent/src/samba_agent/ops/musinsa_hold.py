"""무신사 주문 보류 — 무신사머니 상품권 채우기 중에는 하네스가 무신사(·29CM) 주문을 사지 않고 기다린다.

사장님 2026-12-01 "상품권 채우기 도중에는 무신사 주문이 멈춰야지": 채우기가 같은 무신사 계정(edelvise06·cannonfort)으로
결제·상품권 등록·잔액 확인을 하는 동안 하네스가 같은 계정으로 주문하면 잔액이 엇갈리고 화면을 서로 가로챈다
(실기 08:24: 2장째 결제 뒤 '등록 전 잔액을 못 읽음'으로 채우기가 멈췄다).

채우기 프로세스가 hold() 동안 samba-agent/MUSINSA_HOLD.json 을 쥔다. 하네스는 active() 로 보고, 무신사 주문은
needs_ai·musinsa_hold 로 비켜 두었다가 보류가 풀리면 접수기(intake)가 다시 큐에 넣는다(시도 횟수 안 늘림).
쥔 프로세스가 죽었거나 6시간이 지난 파일은 남은 찌꺼기로 보고 지운다 — 하네스가 영영 멈추지 않게.
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

log = logging.getLogger(__name__)

_AGENT_ROOT = Path(__file__).resolve().parents[3]
HOLD_FILE = Path(os.environ.get('SAMBA_MUSINSA_HOLD_FILE') or _AGENT_ROOT / 'MUSINSA_HOLD.json')
# 무신사머니를 같이 쓰는 소싱처 — 29CM 주문서도 무신사머니로 결제한다
HOLD_SOURCES = frozenset({'MUSINSA', '29CM', '무신사'})
HOLD_ERROR = 'musinsa_hold'
_REAL_HOLD_FILE = HOLD_FILE
MAX_AGE_S = 6 * 60 * 60


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == 'nt':
        import ctypes

        k = ctypes.windll.kernel32  # type: ignore[attr-defined]
        h = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        ok = k.GetExitCodeProcess(h, ctypes.byref(code))
        k.CloseHandle(h)
        return not ok or code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def active(path: Path | None = None, *, now: float | None = None, alive=_pid_alive) -> str | None:
    """보류 중이면 이유 글, 아니면 None. 주인이 죽었거나 너무 오래된 파일은 지운다."""
    p = path or HOLD_FILE
    # 시험(pytest) 중에는 진짜 보류 파일을 보지 않는다 — 실제 채우기가 도는 중이면 하네스 시험이 전부 멈춘다(2026-12-01)
    if os.environ.get('PYTEST_CURRENT_TEST') and p == _REAL_HOLD_FILE:
        return None
    try:
        data = json.loads(p.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return None
    t = time.time() if now is None else now
    pid = int(data.get('pid') or 0)
    since = float(data.get('since') or 0)
    if not alive(pid) or t - since > MAX_AGE_S:
        try:
            p.unlink()
            log.info('무신사 보류 파일 정리(주인 없음·오래됨): %s', data)
        except OSError:
            pass
        return None
    return str(data.get('reason') or '무신사 보류')


def blocks(source: str, path: Path | None = None) -> str | None:
    """이 소싱처 주문을 지금 사면 안 되면 이유 글."""
    if (source or '').upper() not in HOLD_SOURCES:
        return None
    return active(path)


@contextmanager
def hold(reason: str, path: Path | None = None) -> Iterator[None]:
    """이 블록 동안 하네스의 무신사·29CM 주문을 보류시킨다."""
    p = path or HOLD_FILE
    p.write_text(
        json.dumps({'pid': os.getpid(), 'since': time.time(), 'reason': reason}, ensure_ascii=False),
        encoding='utf-8',
    )
    log.info('무신사 주문 보류 시작: %s', reason)
    try:
        yield
    finally:
        try:
            data = json.loads(p.read_text(encoding='utf-8'))
            if int(data.get('pid') or 0) == os.getpid():
                p.unlink()
        except (OSError, ValueError):
            pass
        log.info('무신사 주문 보류 끝: %s', reason)


JOBS_DB = _AGENT_ROOT / 'jobs.sqlite'


def wait_harness_idle(max_s: float = 600.0, *, db: Path | None = None, sleep=time.sleep) -> str | None:
    """하네스가 지금 사는 주문(running)이 끝날 때까지 기다린다. 끝나면 None, max_s 안에 안 끝나면 그 주문번호."""
    import sqlite3

    end = time.monotonic() + max_s
    while True:
        try:
            con = sqlite3.connect(f'file:{db or JOBS_DB}?mode=ro', uri=True, timeout=10)
            try:
                row = con.execute("SELECT order_no FROM jobs WHERE state='running' LIMIT 1").fetchone()
            finally:
                con.close()
        except sqlite3.Error:
            return None
        if row is None:
            return None
        if time.monotonic() >= end:
            return str(row[0])
        sleep(5)
