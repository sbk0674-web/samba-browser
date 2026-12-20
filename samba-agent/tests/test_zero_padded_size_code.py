"""무신사 '색 약자 + 앞에 0 붙은 세 자리 사이즈' 선택지('DG095') — 주문 '다크 그린 95' 의 95 와 같은 사이즈다.

실기 2026-12-20 21315241169173299(무신사 요넥스 플리스 재킷 5523519, 색 하나): 주문 옵션 '다크 그린 95' ↔ 선택지
['DG085', 'DG090', 'DG095', 'DG100', 'DG105', 'DG110']. 하네스는 '095' 와 '95' 를 다른 숫자로 봐 규칙 매칭이
비었고, AI 후보(numeric_overlap_options)도 비어 '옵션 불일치' 로 needs_ai 에 멈췄다.
"""

from samba_agent.agents.buyer import matching_options, numeric_overlap_options

OPTIONS = ['DG085', 'DG090', 'DG095', 'DG100', 'DG105', 'DG110']


def test_zero_padded_size_with_color_code_prefix() -> None:
    assert matching_options(OPTIONS, '다크 그린 95') == ['DG095']
    assert matching_options(OPTIONS, '다크 그린 100') == ['DG100']


def test_sold_out_candidate_is_not_picked() -> None:
    opts = ['DG085', 'DG090', 'DG095 (품절)', 'DG100']
    assert matching_options(opts, '다크 그린 95') == []


def test_missing_size_is_not_replaced_by_near_size() -> None:
    assert matching_options(['DG085', 'DG090', 'DG100'], '다크 그린 95') == []


def test_plain_padded_number_option() -> None:
    assert matching_options(['085', '090', '095'], '95') == ['095']


def test_letter_size_conflict_is_not_matched() -> None:
    # 주문이 'M 95' 인데 선택지 글자가 L 이면 다른 사이즈다
    assert matching_options(['DG095(L)', 'DG100(XL)'], '그레이 M 95') == []


def test_existing_exact_rules_are_unchanged() -> None:
    assert matching_options(['095', '100'], '095') == ['095']
    assert matching_options(['M', 'L'], '블랙 L') == ['L']
    assert numeric_overlap_options(['230', '240'], '230') == ['230']
