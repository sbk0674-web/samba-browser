from samba_agent.agents.payer import order_form_mismatch

# ABC 주문서는 영문 상품명만 보인다(실기 2026-12-21 20261221003249:1)
SHEET = (
    '주문서작성/결제 A-RT 배송 1개 A-RT 배송 상품 휠라 FILA ECHAPPE MS TD 160/ 1 개 '
    '1,450P 89,900 원 72,500 원 이름 임성희'
)
ORDER_NAME = '매장정품 휠라 FILA FK253CD01X016 리틀에샤페 실버문 1010117310 [160]'


def test_order_word_containing_site_word_matches() -> None:
    assert (
        order_form_mismatch(
            SHEET,
            ORDER_NAME,
            '160',
            '160',
            site_name='휠라 에샤페 토들러 FILA ECHAPPE TD',
            trust_site=True,
        )
        is None
    )


def test_other_product_still_blocked() -> None:
    other = '주문서작성/결제 A-RT 배송 상품 나이키 NIKE AIR MAX 160/ 1 개 89,900 원'
    assert (
        order_form_mismatch(
            other,
            ORDER_NAME,
            '160',
            '160',
            site_name='휠라 에샤페 토들러 FILA ECHAPPE TD',
            trust_site=True,
        )
        is not None
    )
