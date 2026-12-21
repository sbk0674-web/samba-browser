"""eBay 아디다스 신발 'US 8.5' → 한국 mm 변환(실주문 eBay 21-15568-72486)."""

import pytest

from samba_agent.wave.client import WaveOrder, WaveOrderDetail
from samba_agent.wave.shoe_sizes import (
    ADIDAS_US_TO_MM_MEN,
    ADIDAS_US_TO_MM_WOMEN,
    ebay_us_shoe_mm,
)

SAMBA_WOMEN = "Adidas Samba OG Mule Women's Shoes HP5052"
SAMBA_MEN = "Adidas Samba OG Men's Shoes IE3437"


@pytest.mark.parametrize(
    ('option', 'name', 'expected'),
    [
        ('US 8.5', SAMBA_WOMEN, '255'),
        ('US8.5', SAMBA_WOMEN, '255'),
        ('us 8.5', SAMBA_WOMEN, '255'),
        ('US 5', SAMBA_WOMEN, '220'),
        ('US 9', SAMBA_MEN, '270'),
        ('US 10', 'adidas Ultraboost Mens Running Shoes', '280'),
        ('US 14.5', SAMBA_MEN, '325'),
        ('US 7', '아디다스 삼바 Women 슈즈', '240'),
    ],
)
def test_변환_성공(option: str, name: str, expected: str) -> None:
    assert ebay_us_shoe_mm(option, name, 'eBay') == expected


@pytest.mark.parametrize(
    ('option', 'name', 'seller'),
    [
        ('US 8.5', 'Adidas Samba Unisex Shoes', 'eBay'),  # 유니섹스
        ('US 8.5', 'Adidas Samba Shoes', 'eBay'),  # 성별 없음
        ('US 8.5', "Adidas Men's Women's Shoes", 'eBay'),  # 성별 둘 다
        ('US 8.5', "Adidas Samba Kids Women's Shoes", 'eBay'),  # 아동
        ('US 8.5', "Nike Air Max Women's Shoes", 'eBay'),  # 다른 브랜드
        ('US 8.5', SAMBA_WOMEN, '쿠팡'),  # eBay 아님
        ('8.5', SAMBA_WOMEN, 'eBay'),  # US 없음
        ('US M 8 / W 9.5', SAMBA_WOMEN, 'eBay'),
        ('UK 8.5', SAMBA_WOMEN, 'eBay'),
        ('US 16', SAMBA_WOMEN, 'eBay'),  # 표에 없는 값(여성 최대 15.5 이나 mm 없음)
        ('US 8.3', SAMBA_WOMEN, 'eBay'),
        (None, SAMBA_WOMEN, 'eBay'),
        ('US 8.5', None, 'eBay'),
    ],
)
def test_근거_없으면_None(option: str | None, name: str | None, seller: str) -> None:
    assert ebay_us_shoe_mm(option, name, seller) is None


def test_이베이_한글_판매처도_인정한다() -> None:
    assert ebay_us_shoe_mm('US 8.5', SAMBA_WOMEN, '이베이 미국') == '255'


def test_표_역변환은_중복_US_를_뺀다() -> None:
    # 현재 표는 남녀 모두 US 값이 겹치지 않는다
    assert len(ADIDAS_US_TO_MM_MEN) == 22 and len(ADIDAS_US_TO_MM_WOMEN) == 22
    assert ADIDAS_US_TO_MM_WOMEN['8.5'] == 255 and ADIDAS_US_TO_MM_MEN['8.5'] == 265


def _order(option: str, name: str = SAMBA_WOMEN, seller: str = 'eBay') -> dict[str, str]:
    return {
        'order_number': '21-15568-72486',
        'source_site': 'ABCMART',
        'seller': seller,
        'product_name': name,
        'product_option': option,
    }


def test_OrderRef_변환에서_mm_로_바꾼다() -> None:
    ref = WaveOrder(**_order('US 8.5')).to_order_ref()
    assert ref.option == '255'
    assert ref.market_option == 'US 8.5'
    assert ref.sku == f'{SAMBA_WOMEN} [255]'
    # 상세 경로(하네스가 쓰는 경로)도 같다
    d = WaveOrderDetail(**_order('US 8.5')).to_order_ref()
    assert d.option == '255' and d.market_option == 'US 8.5'


def test_변환_못_하면_지금_동작_그대로() -> None:
    ref = WaveOrder(**_order('US 8.5', name='Adidas Samba Unisex Shoes')).to_order_ref()
    assert ref.option == 'US 8.5' and ref.market_option is None
    other = WaveOrder(**_order('US 8.5', seller='쿠팡')).to_order_ref()
    assert other.option == 'US 8.5' and other.market_option is None


def test_등록_매칭이_있으면_그것이_우선() -> None:
    d = WaveOrderDetail(**_order('US 8.5'), registered_option='255(W)')
    ref = d.to_order_ref()
    assert ref.option == '255(W)' and ref.market_option == 'US 8.5'
    # 등록 옵션 이름이 'US 8.5' 와 같은 소싱처 옵션이면 그것을 쓴다
    d2 = WaveOrderDetail(**_order('US 8.5'), source_options=[{'name': 'US 8.5'}, {'name': '260'}])
    r2 = d2.to_order_ref()
    assert r2.option == 'US 8.5' and r2.market_option == 'US 8.5'
