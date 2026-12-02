"""무신사 세 글자 사이즈 코드('0XS'·'00S'·'00M'·'00L'·'0XL') — 앞의 0 은 자릿수 채움이고 XS·S·M·L·XL 과 같은 사이즈다.

실기 2026-12-02 21315233390503299(무신사 던스트 맨투맨 7414567 — 색은 CREAM 하나, 사이즈 선택지 0XS·00S·00M·00L·0XL,
실측표도 총장 60.5 < 62 < 65 < 67 < 69 로 XS~XL 다섯 칸): 포이즌 주문 옵션은 '크림 S'. 스냅샷 스크립트는 앞의 0 을 떼고
00S 를 맞게 골라 주문서에 'CREAM · 00S' 가 담겼는데, 하네스는 '00S' 의 S 를 사이즈 글자로 읽지 못해
'주문서 옵션 불일치(CREAM · 00S)' 로 두 번 멈췄다(결제 전). 규칙 매칭도 못 해 옵션을 AI 에게 물었고(답이 흔들릴 수 있다),
그대로 통과했더라도 결제 뒤 검증(verifier)이 같은 까닭으로 '불일치 option' 으로 멈췄을 것이다.
"""

import pytest

from samba_agent.agents.base import Decision
from samba_agent.agents.buyer import (
    BuyerAgent,
    size_letter_conflict,
    size_letter_options,
    size_letters,
)
from samba_agent.agents.order_identity import paid_option_matches
from samba_agent.agents.payer import order_form_mismatch
from samba_agent.agents.registry import Registry
from samba_agent.bridge.client import BridgeClient
from samba_agent.settings import DEFAULT_ROOT

WANTED = '크림 S'
OPTIONS = ['0XS', '00S', '00M', '00L', '0XL']
SHEET = 'CREAM · 00S'


@pytest.fixture()
def buyer():
    spec = Registry.load(DEFAULT_ROOT)['buyer.musinsa']
    agent = BuyerAgent(
        spec,
        BridgeClient('http://127.0.0.1:47811', 'a' * 64, allowed=spec.tools, busy_wait_s=0.0),
        lambda p, m: None,  # type: ignore[arg-type,return-value]
    )
    agent.note = lambda *a, **k: None  # type: ignore[method-assign]
    return agent


@pytest.mark.parametrize(
    ('text', 'letters'),
    [
        ('0XS', {'XS'}),
        ('00S', {'S'}),
        ('00M', {'M'}),
        ('00L', {'L'}),
        ('0XL', {'XL'}),
        (SHEET, {'S'}),
        ('BLACK(C01) / 00S', {'S'}),
        ('00M FREE', {'M', 'FREE'}),
    ],
)
def test_size_letters_reads_zero_padded_size_code(text, letters):
    assert size_letters(text) == letters


@pytest.mark.parametrize(
    'text',
    [
        '100L',  # 숫자 100 뒤의 L(용량·치수) — 사이즈 코드가 아니다
        '500M',
        '1.00L',
        '2.0L',
        'A00S',  # 품번 조각
        '00SX',
        '000S',
        '0S',  # 세 글자 코드가 아니다
        '0M',
        'BLACK 095',
        # 대문자 코드만 사이즈다 — 상품명 '캠퍼스 00s'(2000년대)는 사이즈가 아니다
        '아디다스 오리지널스 캠퍼스 00s 기본',
        'Campus 00s Core Black',
        'cream · 00m',
    ],
)
def test_other_zero_digit_text_is_not_a_letter_size(text):
    assert size_letters(text) == set()


def test_letter_size_order_finds_the_padded_option_by_rule():
    assert size_letter_options(OPTIONS, WANTED) == ['00S']
    assert size_letter_options(OPTIONS, '크림 XL') == ['0XL']
    assert size_letter_options(OPTIONS, '크림 XS') == ['0XS']
    # 품절 표시가 붙은 칸은 고르지 않는다
    assert size_letter_options(['0XS', '00S (품절)', '00M'], WANTED) == []


def test_order_option_with_code_and_free_keeps_matching_the_same_size(buyer):
    """둘째 옵션 칸이 FREE 하나뿐인 상품의 주문('00M FREE')은 주문서 'BLACK · 00M' 과 같다 — 예전에도 통과하던 꼴이다.

    다른 칸(00L·00S)은 막는다. 주문 사이즈가 품절이면 남은 다른 사이즈를 후보로 내놓지 않는다
    (예전엔 숫자 '00' 만 같다고 00M·00L 이 '00S FREE' 주문의 후보가 됐다).
    """
    from samba_agent.agents.buyer import matching_options, sold_out_option_listed

    buyer._decide = lambda p, m: Decision(choice='없음', reason='일치하는 후보가 없다')
    for wanted in ('00M FREE', '00M FREE GH9216-56G525', '00M'):
        assert buyer._selected_matches('BLACK · 00M', wanted), wanted
        assert not buyer._selected_matches('BLACK · 00L', wanted), wanted
        assert not buyer._selected_matches('BLACK · 00S', wanted), wanted
    assert buyer._selected_matches('CHARCOAL GRAY · 00M', '차콜 그레이 00M')
    assert not buyer._selected_matches('BLACK · 00M', '차콜 그레이 00M')  # 색이 다르면 여전히 다른 옵션
    assert matching_options(['00S', '00M', '00L'], '00M FREE') == ['00M']
    sold = ['00S (품절)', '00M', '00L']
    assert matching_options(sold, '00S FREE') == []
    assert sold_out_option_listed(sold, '00S FREE')
    assert matching_options(['00M'], '00L') == []


def test_other_padded_sizes_conflict_with_the_ordered_letter():
    assert size_letter_conflict(WANTED, '00S') is False
    for other in ('0XS', '00M', '00L', '0XL'):
        assert size_letter_conflict(WANTED, other) is True, other


def test_buyer_matches_padded_option_without_asking_ai(buyer):
    """규칙으로 하나가 정해진다 — AI 에게 묻지 않는다(같은 입력에 답이 바뀌지 않게)."""
    asked: list[str] = []

    def decide(prompt, model):
        asked.append(prompt)
        return Decision(choice='00M', reason='(불려서는 안 된다)')

    buyer._decide = decide
    assert buyer._match_options(OPTIONS, WANTED) == ['00S']
    assert asked == []


def test_buyer_accepts_order_sheet_with_padded_size(buyer):
    """주문서에 담긴 'CREAM · 00S' 는 주문 '크림 S' 와 같은 옵션이다. 다른 칸(00M)·다른 색은 여전히 막는다."""
    buyer._decide = lambda p, m: Decision(choice='없음', reason='(불려서는 안 된다)')
    assert buyer._selected_matches(SHEET, WANTED)
    assert not buyer._selected_matches('CREAM · 00M', WANTED)
    assert not buyer._selected_matches('CREAM · 0XS', WANTED)
    assert not buyer._selected_matches('BLACK · 00S', WANTED)


def test_payer_order_form_check_reads_padded_size():
    name = '던스트 크림 타입 남녀공용 맨투맨 [크림 S]'
    page = '주문 상품 1개 던스트 UNISEX CREAM TYPE SWEATSHIRT CREAM · 00S / 1개 총 결제 금액 73,540원'
    assert order_form_mismatch(page, name, WANTED, SHEET) is None
    wrong = page.replace('00S', '00M')
    why = order_form_mismatch(wrong, name, WANTED, 'CREAM · 00M')
    assert why and "['S']" in why and "['M']" in why


@pytest.mark.parametrize(
    ('wanted', 'actual', 'same'),
    [
        (WANTED, SHEET, True),
        ('크림 XL', 'CREAM · 0XL', True),
        ('크림 XS', 'CREAM / 0XS', True),
        ('BLACK(C01) / 00S', 'BLACK(C01) · 00S', True),  # 주문 옵션에도 코드가 그대로 적힌 경우(네파 장갑)
        (WANTED, 'CREAM · 00M', False),
        (WANTED, 'CREAM · 0XS', False),
        ('크림 M', SHEET, False),
        (WANTED, 'BLACK · 00S', False),
    ],
)
def test_verifier_paid_option_reads_padded_size(wanted, actual, same):
    assert paid_option_matches(wanted, actual) is same
