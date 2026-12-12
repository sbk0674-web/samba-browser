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


def test_롯데온_가격_재고_조각이_붙은_같은_옵션은_하나로_합친다():
  got = collapse_same_option_candidates(['004(100) 159,500 3개 남음 (품절임박)', '004(100)'])
  assert got == ['004(100)']


def test_롯데온_사이즈가_다른_후보는_합치지_않는다():
  cands = ['004(100) 159,500 3개 남음 (품절임박)', '005(105) 159,500 4개 남음 (품절임박)']
  assert collapse_same_option_candidates(cands) == cands


def test_롯데온_단일_상품의_합친_표기와_조각은_하나로_합친다():
  # 주문 옵션이 없고 선택란도 없는 단일 상품 — 스냅샷이 [색+크기, 색, 크기] 세 줄로 준다
  got = collapse_same_option_candidates(['BLK(BLACK) ONE', 'BLK(BLACK)', 'ONE'])
  assert got == ['BLK(BLACK) ONE']


def test_색_두_개와_크기_한_개는_합치지_않는다():
  cands = ['BLK ONE', 'WHT', 'ONE']
  assert collapse_same_option_candidates(cands) == cands
