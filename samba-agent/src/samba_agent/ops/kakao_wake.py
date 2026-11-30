"""카카오페이 결제요청(카톡결제)을 보내기 전에, 폰 카카오톡이 알림을 받을 수 있는 상태인지 보고 아니면 깨운다.

실기 2026-11-30 (20261130103259271:001·20261130045733, 롯데온 카카오페이 미승인 5번):
롯데ON 선물 송장 읽기는 끝날 때 카카오톡을 `am force-stop` 한다(뒤에 남은 카카오톡이 다른 앱의 화면 덤프를 가로채서).
강제 종료된 앱은 안드로이드가 '멈춤(stopped)'으로 표시하고, 누가 다시 열기 전까지 알림(FCM)을 전달하지 않는다.
카톡결제 요청은 카카오톡 메시지로 오므로, 그 상태에서는 결제요청이 폰에 울리지 않는다 — 그날 저녁 요청 5번 동안
폰 알림 기록은 0건이었고 `dumpsys package com.kakao.talk` 는 stopped=true 였다. 사람이 미리 카카오톡을 열어 둔
아침 요청만 승인됐다.

여기서는 결제하지 않는다. 카카오톡을 한 번 열었다가 홈으로 보낼 뿐이다(멈춤 표시만 푼다) — 승인은 사람이 한다.
"""

from __future__ import annotations

import logging
import os
import re
import time
from collections.abc import Callable

from samba_agent.ops.ssg_gift_accept import (
    DEFAULT_ADB,
    DEFAULT_PHONE,
    KAKAO,
    PHONE_BUSY,
    Phone,
    find_phone_serial,
    wait_foreground,
)

log = logging.getLogger(__name__)

# 열쇠(폰 자물쇠·관제탑)를 기다리는 최대 시간 — 못 받으면 깨우지 않고 결제요청은 그대로 보낸다
LOCK_TIMEOUT_S = 40.0
# 카카오톡이 앞으로 나온 뒤 서버에 붙을 때까지 두는 시간(실기: 켠 뒤 3~5초에 밀린 알림이 온다)
SETTLE_S = 4.0
KEY_HOME = '3'

# `dumpsys package <패키지>` 의 사용자 0 줄: 'User 0: ceDataInode=… stopped=true notLaunched=false …'
_STOPPED = re.compile(r'^\s*User 0:.*\bstopped=(true|false)\b', re.MULTILINE)

# 결과 글자 → 결제 근거에 남길 말
LABELS = {
    'alive': '받을 수 있음(그대로 둠)',
    'woken': '강제 종료 상태였다 — 카카오톡을 깨웠다',
    'still-stopped': '강제 종료 상태 — 깨우지 못했다(결제요청이 폰에 안 울릴 수 있다)',
    'no-phone': '폰 연결 없음 — 확인 못 함',
    'busy': '폰을 다른 작업이 쓰는 중 — 확인 못 함',
}


def kakaotalk_stopped(dump: str) -> bool | None:
    """`dumpsys package com.kakao.talk` 글에서 멈춤(강제 종료) 표시를 읽는다. 못 읽으면 None."""
    m = _STOPPED.search(dump or '')
    return None if m is None else m.group(1) == 'true'


def needs_wake(phone: Phone) -> bool:
    """카카오톡이 알림을 못 받는 상태인가. 화면은 만지지 않는다(읽기만).

    멈춤 표시를 못 읽으면 프로세스가 있는지로 본다 — 프로세스도 없으면 깨운다(여는 것은 해가 없다).
    """
    stopped = kakaotalk_stopped(phone._run('shell', 'dumpsys', 'package', KAKAO))
    if stopped is not None:
        return stopped
    return not phone._run('shell', 'pidof', KAKAO).strip()


def wake_kakaotalk(phone: Phone, *, sleep: Callable[[float], None] = time.sleep) -> str:
    """카카오톡을 열어 멈춤 표시를 풀고 홈으로 보낸다. 결과 'woken'·'still-stopped'."""
    phone.launch(KAKAO)
    wait_foreground(phone, KAKAO, 20, sleep)
    sleep(SETTLE_S)
    # 홈으로 — 카카오톡은 뒤에서 알림을 받는다(결제요청이 평소처럼 알림으로 울린다)
    phone.key(KEY_HOME)
    sleep(1.0)
    return 'still-stopped' if needs_wake(phone) else 'woken'


def make_kakao_wake(
    adb: str | None = None,
    phone_serial: str | None = None,
    *,
    lock_timeout: float = LOCK_TIMEOUT_S,
    sleep: Callable[[float], None] = time.sleep,
) -> Callable[[], str]:
    """결제 에이전트에 꽂는 함수를 만든다 — 부르면 카카오톡 상태를 보고 필요할 때만 깨운다. 결과 글자는 LABELS 의 키."""
    adb_path = adb or os.environ.get('SAMBA_ADB') or DEFAULT_ADB
    want = phone_serial or os.environ.get('SAMBA_PAY_PHONE') or DEFAULT_PHONE

    def wake() -> str:
        serial = find_phone_serial(adb_path, want)
        if serial is None:
            return 'no-phone'
        phone = Phone(adb_path, serial)
        # 먼저 읽기만 한다 — 카카오톡이 살아 있으면(사람·SSG 선물 수락이 쓰는 중 포함) 열쇠도 화면도 건드리지 않는다
        if not needs_wake(phone):
            return 'alive'
        # 결제 승인 준비라 가장 급한 등급으로 받는다(사람 손 쉼 중에도 받는다). 못 받으면 깨우지 않는다
        with PHONE_BUSY.priority('pay', '카카오페이 결제요청 전 카카오톡 깨우기'):
            if not PHONE_BUSY.acquire(timeout=lock_timeout):
                return 'busy'
            try:
                state = wake_kakaotalk(phone, sleep=sleep)
            finally:
                PHONE_BUSY.release()
        log.info('[카카오톡 깨우기] 강제 종료 상태 → %s', state)
        return state

    return wake
