from samba_agent.agents.buyer import size_letter_options


def test_size_letter_options_collapses_identical_duplicate() -> None:
  # 실기 2026-12-20 무신사 스노우피크 패딩 21315241030243299: 선택지에 'L(100)' 이 두 줄이라 '카키 L' 이 불일치로 멈췄다
  options = ['M(95)', 'L(100)', 'XL(105) (품절)', '2XL(110) (품절)', 'L(100)']
  assert size_letter_options(options, '카키 L') == ['L(100)']


def test_size_letter_options_different_rows_still_ambiguous() -> None:
  # 글자가 다른 두 줄은 여전히 하나로 못 정한다
  assert size_letter_options(['BROWN · 00S', 'BLACK · 00S'], '브라운 S') == []
