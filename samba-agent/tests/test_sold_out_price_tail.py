"""품절 줄에 값이 붙어 오는 선택지('[품절] L 43,600 품절')의 품절 확증.

실기 2026-11-30 롯데온 다이나핏 후드티(3485440400 2915195818): 주문 옵션 '블랙(Z1) / L', 상품 화면 사이즈 칸에
L·XL·2XL·3XL 이 모두 [품절] 로 떠 있는데 하네스는 '선택지에 없다(품절 미확인)'로 멈췄다.
"""

from samba_agent.agents.buyer import (
    matching_options,
    sold_out_option_listed,
    sold_out_option_matches,
)

# 롯데온 스냅샷이 준 선택지 그대로 — 살 수 있는 줄은 세 조각, 품절 줄은 한 덩이
LOTTEON_OPTIONS = [
    'XS 43,600',
    'XS',
    '43,600',
    'S 43,600',
    'S',
    '43,600',
    'M 43,600',
    'M',
    '43,600',
    '[품절] L 43,600 품절',
    '[품절] XL 43,600 품절',
    '[품절] 2XL 43,600 품절',
    '[품절] 3XL 43,600 품절',
]


def test_색과_같이_적힌_한_글자_사이즈도_값_붙은_품절_줄과_맞는다() -> None:
    assert matching_options(LOTTEON_OPTIONS, '블랙(Z1) / L') == []
    assert sold_out_option_matches(LOTTEON_OPTIONS, '블랙(Z1) / L') == ['[품절] L 43,600 품절']
    assert sold_out_option_listed(LOTTEON_OPTIONS, '블랙(Z1) / L')


def test_두_글자_넘는_사이즈는_예전처럼_맞는다() -> None:
    assert sold_out_option_matches(LOTTEON_OPTIONS, '블랙(Z1) / XL') == ['[품절] XL 43,600 품절']
    assert sold_out_option_matches(LOTTEON_OPTIONS, '블랙(Z1) / 2XL') == ['[품절] 2XL 43,600 품절']
    assert sold_out_option_matches(LOTTEON_OPTIONS, 'L') == ['[품절] L 43,600 품절']


def test_살_수_있는_사이즈는_품절로_보지_않는다() -> None:
    assert matching_options(LOTTEON_OPTIONS, '블랙(Z1) / M') == ['M']
    assert sold_out_option_matches(LOTTEON_OPTIONS, '블랙(Z1) / M') == []


def test_목록에_아예_없는_사이즈는_품절_확증이_아니다() -> None:
    assert sold_out_option_matches(LOTTEON_OPTIONS, '블랙(Z1) / 4XL') == []
    # 품절 줄이 XS 뿐인데 주문은 S — 글자가 다르면 아니다
    assert sold_out_option_matches(['M', '[품절] XS 43,600 품절'], '블랙(Z1) / S') == []
    # 품절 줄이 XL 뿐인데 주문은 L
    assert sold_out_option_matches(['M', '[품절] XL 43,600 품절'], '블랙(Z1) / L') == []


def test_값을_뗀_이름이_주문_조각과_똑같을_때만_품절이다() -> None:
    # 270 주문에 품절 '27' 을 걸면 엉뚱한 주문이 취소된다 — 포함이 아니라 같아야 한다
    assert sold_out_option_matches(['260', '[품절] 27 43,600 품절'], '화이트 / 270') == []
    assert sold_out_option_matches(['260', '[품절] 270 139,000 품절'], '화이트 / 27') == []
    assert sold_out_option_matches(['260', '[품절] 270 139,000 품절'], '화이트 / 270') == [
        '[품절] 270 139,000 품절'
    ]


def test_색_코드가_다른_품절_줄은_아니다() -> None:
    assert sold_out_option_matches(['[품절] 블랙(H24) 43,600 품절'], '블랙(Z1) / L') == []


def test_값_없는_품절_줄은_예전과_같다() -> None:
    assert sold_out_option_matches(['M (품절)', 'L (품절)', 'XL'], '01올리브/L') == ['L (품절)']
    assert sold_out_option_matches(['240', '250', '260 품절'], '260') == ['260 품절']
    assert sold_out_option_matches(['240', '250 품절'], '260') == []
    assert not sold_out_option_listed(['250', '260'], '240')
