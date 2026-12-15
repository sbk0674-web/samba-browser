"""사이즈 범위(S-M·M-L)를 사이트가 'SM'·'ML' 로 붙여 적는 경우.

실기 2026-12-15 무신사 뉴에라 21315238943353299: 주문 '마린 블루 S-M 미국 버전' 에 맞게 담긴 '네이비 / SM' 을
'SM' = S(29CM 표기)로 읽어 "['M','S'] 주문인데 ['S']" 로 결제를 막았다.
"""

from samba_agent.agents.buyer import join_size_range
from samba_agent.agents.payer import order_form_mismatch

NAME = '뉴에라 코튼 플라워 볼캡 남녀공용'
OPTION = '마린 블루 S-M 미국 버전'
PAGE = '뉴에라 MLB 쿠퍼스타운 뉴욕 양키스 레트로 크라운 스트랩백 네이비 / {} / 1개'


def test_joined_range_on_sheet_is_same_size() -> None:
    assert order_form_mismatch(PAGE.format('SM'), NAME, OPTION, 'SM') is None


def test_other_joined_range_is_blocked() -> None:
    assert order_form_mismatch(PAGE.format('ML'), NAME, OPTION, 'ML') is not None


def test_single_size_is_blocked_for_range_order() -> None:
    assert order_form_mismatch(PAGE.format('S'), NAME, OPTION, 'S') is not None


def test_ml_range() -> None:
    assert order_form_mismatch(PAGE.format('ML'), NAME, '네이비 M-L', 'ML') is None
    assert order_form_mismatch(PAGE.format('SM'), NAME, '네이비 M-L', 'SM') is not None


def test_sm_alone_is_still_small_without_range_order() -> None:
    # 29CM 의 'SM' 은 S 다 — 주문에 범위가 없으면 그대로 둔다
    assert join_size_range('블랙 S', 'Brown-SM') == 'Brown-SM'
    assert order_form_mismatch(PAGE.format('SM'), NAME, '브라운 S', 'Brown-SM') is None
    assert order_form_mismatch(PAGE.format('SM'), NAME, '브라운 M', 'Brown-SM') is not None
