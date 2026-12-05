"""주문·매입 상세가 같은 여성 사이즈인데 한쪽의 W만 제거해 불일치로 보던 사례."""

import pytest

from samba_agent.agents.order_identity import paid_option_matches


@pytest.mark.parametrize('option', ['그린 / 94(WXL)', '핑크 / 90(WM)', '블랙 / 85(WS)'])
def test_identical_womens_options_match(option):
    assert paid_option_matches(option, option)


@pytest.mark.parametrize('actual', ['그린 / 92(WL)', '블랙 / 94(WXL)', ''])
def test_different_color_or_size_stays_rejected(actual):
    assert not paid_option_matches('그린 / 94(WXL)', actual)


@pytest.mark.parametrize('text', ['상세 이미지 참조', '상세페이지 참고'])
def test_identical_placeholder_is_not_an_option(text):
    assert not paid_option_matches(text, text)
