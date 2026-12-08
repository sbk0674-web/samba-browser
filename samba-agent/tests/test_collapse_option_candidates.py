from samba_agent.agents.buyer import collapse_same_option_candidates


def test_exact_duplicates_collapse() -> None:
  assert collapse_same_option_candidates(['30 브랜드 배송 ·', '30 브랜드 배송 ·']) == ['30 브랜드 배송 ·']


def test_delivery_prefix_variant_collapses_to_shortest() -> None:
  got = collapse_same_option_candidates(['30 브랜드 배송 ·', '무신사 직배송 30 브랜드 배송 ·'])
  assert got == ['30 브랜드 배송 ·']


def test_different_sizes_untouched() -> None:
  assert collapse_same_option_candidates(['30', '32']) == ['30', '32']


def test_soldout_mix_untouched() -> None:
  assert collapse_same_option_candidates(['30 (품절)', '30']) == ['30 (품절)', '30']


def test_two_axis_options_untouched() -> None:
  assert collapse_same_option_candidates(['BLK 95', 'WHT 95']) == ['BLK 95', 'WHT 95']
