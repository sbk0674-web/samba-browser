"""상품 페이지의 명시적인 구매 수량 초과 안내만 분류한다."""

import re
from datetime import date

_PAYMENT_CONTEXT = re.compile(r'카드|카드사|결제\s*(?:한도|수단|승인)|승인\s*한도|가맹점')
_PRODUCT_LIMIT = re.compile(r'(?:구매\s*(?:가능\s*)?(?:한도|수량)|최대\s*구매\s*수량)')
_EXCEEDED = re.compile(r'초과|넘(?:었|습|어)|이미\s*구매하셨으므로\s*더\s*이상\s*구매하실\s*수\s*없')


def is_purchase_limit_dialog(message: str, *, source: str) -> bool:
    """출처·대상·초과가 모두 명확하지 않으면 다른 상품으로 넘기지 않는다."""
    if source != 'product_dialog' or not isinstance(message, str):
        return False
    text = re.sub(r'\s+', ' ', message).strip()
    return bool(
        not _PAYMENT_CONTEXT.search(text)
        and _PRODUCT_LIMIT.search(text)
        and _EXCEEDED.search(text)
    )


def purchase_available_date(message: str, *, source: str) -> str | None:
    """상품 구매 제한 팝업에 명시된 구매 가능일만 반환한다."""
    if not is_purchase_limit_dialog(message, source=source):
        return None
    found = re.findall(r'구매\s*가능\s*일\s*[:：]\s*(\d{4}-\d{2}-\d{2})', message)
    if len(set(found)) != 1:
        return None
    try:
        return date.fromisoformat(found[0]).isoformat()
    except ValueError:
        return None
