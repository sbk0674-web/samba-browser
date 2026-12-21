"""eBay 신발 주문의 US 사이즈 → 한국 mm 사이즈 변환(아디다스 공식 표).

[왜] eBay 판매 상품은 백엔드가 한국 mm 를 아디다스 표(남녀 구분)로 US 로 바꿔 올린다.
     그래서 주문 옵션이 'US 8.5' 로 오고, 소싱처 옵션('220'~'260')과 그대로는 대조가 안 된다.
[출처] samba-wave 백엔드 `backend/domain/samba/ebay_listing/adidas_shoe_chart.py`
       (원본: 아디다스 공식 사이즈 차트 성인 신발, 2026-11-19). `_JP_MM`·`_US_MEN`·`_US_WOMEN` 열을 그대로 복사했다.
       원본이 바뀌면 이 파일도 같이 맞춘다.
[원칙] 모르면 바꾸지 않는다(None) — 다른 브랜드·성별 불명·표에 없는 값·한 US 가 mm 두 개에 걸친 값은 사람에게 넘긴다.
"""

import re

# 표의 열 순서 그대로(원본 복사)
_JP_MM = [
    220, 225, 230, 235, 240, 245, 250, 255, 260, 265, 270,
    275, 280, 285, 290, 295, 300, 305, 310, 315, 320, 325,
]  # fmt: skip
_US_MEN = [
    '4', '4.5', '5', '5.5', '6', '6.5', '7', '7.5', '8', '8.5', '9',
    '9.5', '10', '10.5', '11', '11.5', '12', '12.5', '13', '13.5', '14', '14.5',
]  # fmt: skip
_US_WOMEN = [
    '5', '5.5', '6', '6.5', '7', '7.5', '8', '8.5', '9', '9.5', '10', '10.5', '11',
    '11.5', '12', '12.5', '13', '13.5', '14', '14.5', '15', '15.5',
]  # fmt: skip

assert len(_JP_MM) == len(_US_MEN) == len(_US_WOMEN) == 22


def _reverse(us_list: list[str]) -> dict[str, int]:
    """US → mm 역표. 한 US 값이 mm 두 개 이상에 걸치면 그 값은 뺀다(추측 금지)."""
    seen: dict[str, list[int]] = {}
    for mm, us in zip(_JP_MM, us_list):
        seen.setdefault(us, []).append(mm)
    return {us: mms[0] for us, mms in seen.items() if len(mms) == 1}


ADIDAS_US_TO_MM_MEN: dict[str, int] = _reverse(_US_MEN)
ADIDAS_US_TO_MM_WOMEN: dict[str, int] = _reverse(_US_WOMEN)

_US_OPTION = re.compile(r'(?i)^\s*US\s*(\d{1,2}(?:\.5)?)\s*$')
_ADIDAS = re.compile(r'(?i)adidas|아디다스')
_WOMEN = re.compile(r"(?i)\bwomen(?:['’]?s)?\b")
_MEN = re.compile(r"(?i)\bmen(?:['’]?s)?\b")
_NOT_ADULT = re.compile(
    r'(?i)\b(?:unisex|kids?|youth|junior|jr|toddler|baby|infant|boys?|girls?|child|children)\b'
)


def _is_ebay_seller(seller: str | None) -> bool:
    """buyer.is_ebay_seller 와 같은 판정(순환 import 를 피해 여기에 둔다)."""
    s = str(seller or '').strip()
    return 'ebay' in s.lower() or '이베이' in s


def _gender(product_name: str) -> str | None:
    """상품명에서 성별 — 'women' / 'men' / None(불명·둘 다·유니섹스·아동)."""
    if _NOT_ADULT.search(product_name):
        return None
    is_women = bool(_WOMEN.search(product_name))
    is_men = bool(_MEN.search(product_name))
    if is_women == is_men:
        return None
    return 'women' if is_women else 'men'


def ebay_us_shoe_mm(option: str | None, product_name: str | None, seller: str | None) -> str | None:
    """eBay 아디다스 신발 옵션 'US 8.5' → 한국 mm '255'. 근거가 없으면 None."""
    if not _is_ebay_seller(seller):
        return None
    m = _US_OPTION.match(option or '')
    if not m:
        return None
    name = product_name or ''
    if not _ADIDAS.search(name):
        return None
    gender = _gender(name)
    if gender is None:
        return None
    table = ADIDAS_US_TO_MM_WOMEN if gender == 'women' else ADIDAS_US_TO_MM_MEN
    mm = table.get(m.group(1))
    return str(mm) if mm is not None else None
