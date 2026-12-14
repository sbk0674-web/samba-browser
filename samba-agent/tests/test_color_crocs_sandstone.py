from samba_agent.agents.order_identity import colors_in, cross_color_conflict
from samba_agent.agents.payer import order_form_mismatch

# 실기 2026-12-14 21315238610113299: 크록스 품번 211380-0LH 의 색 0LH 는 크록스 이름이 '샌드스톤'인데
# 롯데백화점은 같은 상품을 '브라운'으로 판다 — 맞는 주문서를 '색이 다르다'로 막았다
_OPTION = 'EU 샌드스톤 EU 37-38 · KR 240'
_SHEET = (
    '상품정보 (1개) 크록스 클래식 라인드 쇼티 브라운 211380-0LH 브라운 / M5W7(240mm) 수량 1 49,900원'
)


def test_sandstone_covers_brown_family() -> None:
    assert {'sand', 'brown', 'beige'} <= colors_in('EU 샌드스톤 EU 37-38')
    assert {'sand', 'brown', 'beige'} <= colors_in('Sandstone 240')
    assert cross_color_conflict(_OPTION, '브라운 / M5W7(240mm)') is None


def test_sandstone_still_blocks_other_colors() -> None:
    assert cross_color_conflict(_OPTION, '블랙 / M5W7(240mm)') is not None
    assert cross_color_conflict(_OPTION, '네이비 / M5W7(240mm)') is not None
    # 그냥 '샌드'는 그대로 — 브라운과 다른 색으로 본다
    assert colors_in('샌드 240') == {'sand'}


def test_order_sheet_passes_for_sandstone_order() -> None:
    assert (
        order_form_mismatch(
            _SHEET,
            '크록스 클래식 라이닝 앵클 부츠 남녀공용 슬립온 샌드',
            _OPTION,
            '브라운 / M5W7(240mm)',
        )
        is None
    )
