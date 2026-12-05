"""롯데카드 승인 도구의 일반 거절(refused: verify-failed/stuck/declined)에 발급사 월한도 증거를 붙이는 읽기 전용 판정.

실 pay.ts fail(reason, screen) 은 디지로카 화면 오류문구를 빼고 일반 사유만 돌려준다 — 응답 전체에 월/일반 한도 라벨이 없다.
그래서 같은 결제(주문서 탭)의 롯데카드 호스트 팝업(sps.lottecard.co.kr)에 남은 발급사 거절 문구를 읽어 분류만 남긴다.

범위·한계:
- 읽는 곳은 이 결제 탭의 롯데카드 호스트 팝업뿐이다. phone_get_screen 은 인자 {} 라 다른 기기를 읽을 수 있고 TOOLS 에도 없어 쓰지 않는다.
- 비밀번호·PIN·보안 키패드 화면이면 그 팝업은 읽지 않은 것으로 친다. 원문·화면은 저장·로그하지 않고 분류 문자열만 돌려준다.
- 이미 닫힌 팝업이면 증거가 없다(None) — 오탐보다 누락을 택한다.
- 결제 재시도·판정·폰 전환은 건드리지 않는다. 호출하는 쪽이 summary 에 분류만 적는다.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

from samba_agent.ops.money_pay_phone import LIMIT_MONTHLY, LIMIT_UNSPECIFIED, card_limit_class

LOTTECARD_PREFIX = 'https://sps.lottecard.co.kr/'
# 승인 도구가 돌려주는 일반 거절 사유
_GENERIC_REFUSAL = re.compile(r'^\s*refused\s*:\s*(verify-failed|stuck|declined)\b', re.IGNORECASE)
# 승인 도구 진행 로그의 카드 선택 성공 줄 — 'SKYPASS' 카드를 실제 골랐다는 증거
_CARD_CONFIRMED = re.compile(r'(카드\s*확인|card\s*confirmed)\s*:\s*skypass', re.IGNORECASE)
# 이 말이 보이면 비밀번호·보안 화면 — 읽지 않는다
_SECURE_WORDS = ('비밀번호', '보안', '키패드', 'pin', 'otp', '인증번호', '보안카드')
ALLOWED_CLASSES = (LIMIT_MONTHLY, LIMIT_UNSPECIFIED)


def is_generic_refusal(reply: str) -> bool:
    """한도 라벨 없는 일반 거절(refused: verify-failed/stuck/declined)인가."""
    return bool(_GENERIC_REFUSAL.match(reply or ''))


def skypass_confirmed(steps: Iterable[tuple[str, bool]]) -> bool:
    """승인 도구가 SKYPASS 카드를 실제로 골랐다는 성공 로그가 있는가."""
    return any(ok and _CARD_CONFIRMED.search(str(lbl)) for lbl, ok in steps)


def _secure(text: str) -> bool:
    low = text.lower()
    return any(w in low for w in _SECURE_WORDS)


def popup_limit_class(popups: Iterable[dict[str, Any]]) -> str | None:
    """이 결제의 롯데카드 호스트 팝업에서 발급사 한도 거절 분류(monthly|unspecified)만 뽑는다. 헥토·다른 창은 보지 않는다."""
    ps = [p for p in popups if isinstance(p, dict)]
    lotte = [p for p in ps if str(p.get('url') or '').startswith(LOTTECARD_PREFIX)]
    if not lotte or len(lotte) != len(ps):  # 다른 창이 섞이면 이 거래 것인지 못 가린다
        return None
    texts: list[str] = []
    for p in lotte:
        t = f'{p.get("title") or ""} {p.get("text") or ""}'
        if _secure(t):
            return None  # 비밀번호·보안 화면 — 중단
        texts.append(t)
    cls = card_limit_class(texts)
    return cls if cls in ALLOWED_CLASSES else None


def issuer_limit_class(
    *,
    reply: str,
    steps: Iterable[tuple[str, bool]],
    phone_serial: str | None,
    dry: bool,
    existing_class: str | None,
    read_popups: Any,
) -> str | None:
    """일반 거절 + SKYPASS 선택 성공 + 시리얼 귀속 승인 시도일 때만 read_popups() 로 팝업을 읽어 분류한다.

    read_popups: 인자 없이 팝업 dict 목록을 돌려주는 읽기 전용 호출(오류는 예외 대신 None/빈 목록으로).
    """
    if dry or existing_class or not phone_serial:
        return None
    if not is_generic_refusal(reply) or not skypass_confirmed(list(steps)):
        return None
    try:
        popups = read_popups()
    except Exception:  # noqa: BLE001 — 읽기 실패는 증거 없음
        return None
    return popup_limit_class(popups or [])
