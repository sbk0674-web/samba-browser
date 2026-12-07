"""충전 우선순위와 확인된 구매 제한에 따라 다음 상품권을 선택한다."""

from collections.abc import Collection, Mapping, Sequence

DENOMINATIONS = (500_000, 300_000, 200_000, 100_000, 70_000, 50_000, 30_000, 20_000, 10_000)
_PRODUCT_IDS = {
    500_000: 4762773, 300_000: 4762770, 200_000: 4762767,
    100_000: 4762764, 70_000: 4762611, 50_000: 4762593,
    30_000: 4762552, 20_000: 4762541, 10_000: 4756090,
}


def product_for(amount: int) -> tuple[str, str] | None:
    """상품 목록에서 확인한 금액권만 주문 후보로 반환한다."""
    product_id = _PRODUCT_IDS.get(amount)
    if product_id is None:
        return None
    return f'무신사머니 {amount // 10_000}만원 상품권', f'https://www.musinsa.com/products/{product_id}'


def choose_voucher(
    *,
    balances: Mapping[str, int | None],
    targets: Sequence[str],
    buyers: Sequence[str],
    exhausted: Collection[tuple[str, int]],
    target_amount: int = 2_000_000,
    max_amount: int = 500_000,
    min_amount: int = 10_000,
) -> tuple[str, str, int] | None:
    """명시적 상품 구매 제한을 확인한 계정·금액만 제외한다."""
    if not buyers:
        return None
    for target in targets:
        balance = balances.get(target)
        if type(balance) is not int or balance < 0:
            return None
        room = target_amount - balance
        if room < DENOMINATIONS[-1]:
            continue
        for buyer in buyers:
            for amount in DENOMINATIONS:
                if amount > room or amount > max_amount or amount < min_amount:
                    continue
                if (buyer, amount) not in exhausted:
                    return target, buyer, amount
        return None
    return None
