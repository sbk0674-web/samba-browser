"""스냅샷이 준 '블랙 M 95' 가 구매·결제 대조를 통과하고, S 를 담은 주문서는 막히는지."""

from samba_agent.agents.payer import order_form_mismatch

NAME = '뉴에라 바시티 자켓 로스앤젤레스 다저스 재킷 검정 [블랙 M · KR 95]'
SHEET = '주문 상품 1개 뉴에라 MLB LA다저스 스타디움 재킷 블랙 M / 1개 [95] clickable'


def test_matching_sheet_passes() -> None:
    assert order_form_mismatch(SHEET, NAME, '블랙 M · KR 95', '블랙 M 95') is None


def test_wrong_letter_is_blocked() -> None:
    problem = order_form_mismatch(SHEET, NAME, '블랙 M · KR 95', '블랙 S')
    assert problem is not None
