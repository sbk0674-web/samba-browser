"""폰 관제탑 연결 — 공용 잠금 모듈(phone-locks/phone_lock.py)을 경로로 읽어 관제탑 열쇠를 받고 놓는다.

관제탑(tools/phone_arbiter/arbiter.py)이 꺼져 있거나 모듈이 없으면 아무것도 하지 않는다(예전처럼 파일 잠금만으로 돈다).
"""

from __future__ import annotations

import importlib.util
import logging
import os
import threading
from types import ModuleType

log = logging.getLogger(__name__)

SHARED_PATH = os.environ.get('PHONE_LOCK_MODULE') or r'C:\Users\canno\workspace\phone-locks\phone_lock.py'
_mod: ModuleType | None = None
_loaded = False
_load_lock = threading.Lock()


def shared() -> ModuleType | None:
    """공용 잠금 모듈. 못 읽으면 None(한 번만 시도)."""
    global _mod, _loaded
    # 시험(pytest) 중에는 진짜 관제탑에 열쇠를 받지 않는다 — 실기 작업을 막거나 양보시키면 안 된다(2026-11-30 실측)
    if os.environ.get('PYTEST_CURRENT_TEST') and not os.environ.get('PHONE_ARBITER_IN_TESTS'):
        return None
    with _load_lock:
        if _loaded:
            return _mod
        _loaded = True
        try:
            spec = importlib.util.spec_from_file_location('samba_shared_phone_lock', SHARED_PATH)
            if spec is None or spec.loader is None:
                return None
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            if not hasattr(mod, 'heartbeat'):
                return None  # 관제탑 이전 판 — 파일 잠금만 쓴다
            _mod = mod
        except Exception:
            log.warning('폰 관제탑 모듈을 못 읽음 — 파일 잠금만 쓴다', exc_info=True)
            _mod = None
        return _mod


def acquire(serial: str, owner: str, *, priority: str, purpose: str, wait_s: float) -> bool:
    mod = shared()
    if mod is None:
        return True
    return bool(mod.acquire(serial, owner, minutes=10, wait=wait_s, note=purpose, priority=priority))


def release(serial: str, owner: str) -> None:
    mod = shared()
    if mod is not None:
        mod.release(serial, owner)


def must_yield(serial: str, owner: str) -> bool:
    """더 급한 일(결제 승인·사람 손)이 폰을 기다리거나 열쇠를 빼앗겼으면 True. 관제탑이 꺼져 있으면 False."""
    mod = shared()
    if mod is None:
        return False
    return bool(mod.should_yield(serial, owner))
