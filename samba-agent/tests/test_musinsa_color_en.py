from samba_agent.agents.buyer import musinsa_color_en


def test_색_낱말_뒤에_한글이_이어지면_낱말_끝에_영문을_붙인다() -> None:
    """실기 2026-12-08 20261207102229: '차콜그레이 / 55' 가 '차콜 CHARCOAL그레이 / 55' 로 쪼개져 색을 못 골랐다."""
    assert musinsa_color_en('차콜그레이 / 55') == '차콜그레이 CHARCOAL / 55'
    assert musinsa_color_en('카키베이지 M') == '카키베이지 KHAKI M'


def test_기존_표기는_그대로() -> None:
    assert musinsa_color_en('EU 코코아 EU 36 · KR 230') == 'EU 코코아 COCOA EU 36 · KR 230'
    assert musinsa_color_en('03브라운 / S') == '03브라운 BROWN / S'
    assert musinsa_color_en('02코코아브라운 / L') == '02코코아브라운 BROWN / L'
    assert musinsa_color_en('블랙 270') == '블랙 270'
