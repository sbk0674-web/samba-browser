"""옵션 AI 매칭 — 주문과 글자 사이즈가 다른 후보(L 주문에 XL)는 AI 에게 주지도, 받아 주지도 않는다.

실기 2026-12-01 20261130118416(롯데온 상·하의 세트): 상의 사이즈 선택지가 ['[품절] L', 'XL'] 이었고 주문은 L 이었다.
품절 줄을 뺀 후보 ['XL', 'XL'] 만 받은 AI 가 "사이즈가 다르다 … 원래는 '없음'이 맞다" 라면서 답 칸에는 XL 을 적었다.
하네스는 그 답으로 주문서를 XL / XL 로 다시 열었고, '재선택한 글자가 주문서에 있으면 같은 옵션' 규칙 때문에 뒤의
대조도 통과했다. 배송지 단계가 다른 까닭으로 멈춰 결제는 안 됐다(46만 원짜리 다른 사이즈를 살 뻔했다).
"""

import pytest

from samba_agent.agents.base import Decision
from samba_agent.agents.buyer import (
    _NO_MATCH_REASON_RE,
    BuyerAgent,
    size_letter_conflict,
    sold_out_option_listed,
)
from samba_agent.agents.registry import Registry
from samba_agent.bridge.client import BridgeClient
from samba_agent.settings import DEFAULT_ROOT

WANTED = '블랙(Z1)블랙(Z1) / L'
OPTIONS = ['[품절] L', 'XL', 'XL']
REAL_REASON = (
    "주문 옵션 사이즈는 L 인데 후보는 모두 XL 뿐이라 사이즈가 다르다. "
    "사이즈가 다르면 고르지 않아야 하므로 원래는 '없음'이 맞다."
)


@pytest.fixture()
def buyer():
    spec = Registry.load(DEFAULT_ROOT)['buyer.lotteon']
    agent = BuyerAgent(
        spec,
        BridgeClient('http://127.0.0.1:47811', 'a' * 64, allowed=spec.tools, busy_wait_s=0.0),
        lambda p, m: None,  # type: ignore[arg-type,return-value]
    )
    agent.note = lambda *a, **k: None  # type: ignore[method-assign]
    return agent


@pytest.mark.parametrize(
    ('wanted', 'option', 'conflict'),
    [
        (WANTED, 'XL', True),
        ('블랙 L', 'BLACK / XL', True),
        ('그레이 XXL', '2XL', False),  # 같은 사이즈의 다른 표기
        ('화이트 L', '화이트-LG', False),  # 29CM 표기
        ('블랙 L', 'L', False),
        ('블랙 L', 'BLACK', False),  # 후보에 사이즈 글자가 없으면 여기서 가리지 않는다
        ('블랙 FREE', 'BLACK / L', False),  # FREE·ONE 은 사이즈가 아니다
        ('블랙 L', 'ONE SIZE', False),
        ('블랙 100(L)', '105(XL)', False),  # 주문에 사이즈 숫자가 있으면 숫자 규칙이 맡는다
        (None, 'XL', False),
    ],
)
def test_size_letter_conflict(wanted, option, conflict):
    assert size_letter_conflict(wanted, option) is conflict


def test_ai_is_not_asked_when_every_live_option_is_another_letter_size(buyer):
    """품절 아닌 후보가 전부 다른 글자 사이즈면 AI 에게 묻지 않고 '맞는 후보 없음'이다."""
    asked: list[str] = []

    def decide(prompt, model):
        asked.append(prompt)
        return Decision(choice='XL', reason=REAL_REASON)

    buyer._decide = decide
    assert buyer._match_options(OPTIONS, WANTED) == []
    assert asked == []
    # 맞는 후보가 없고 주문 옵션이 품절 줄로 보이니 구매 단계는 '확정 품절'로 끝낸다
    assert sold_out_option_listed(OPTIONS, WANTED)


def test_ai_only_sees_options_with_the_ordered_letter_size(buyer):
    """글자 사이즈가 같은 후보만 AI 에게 간다 — 표기만 다른 같은 옵션은 그대로 고를 수 있다."""
    asked: list[str] = []

    def decide(prompt, model):
        asked.append(prompt)
        return Decision(choice='IVORY / L', reason='상아색 = IVORY, 사이즈 L 같음')

    buyer._decide = decide
    options = ['IVORY / L', 'CREAM WHITE / L', 'IVORY / XL', 'CREAM WHITE / XL']
    assert buyer._match_options(options, '상아색 L') == ['IVORY / L']
    assert len(asked) == 1
    assert 'IVORY / XL' not in asked[0]
    assert 'CREAM WHITE / L' in asked[0]


def test_reason_saying_none_is_right_discards_the_written_choice(buyer):
    """이유에 "'없음'이 맞다"·"고르지 않아야"라고 쓰고 답 칸에 후보를 적으면 그 답은 버린다."""
    assert _NO_MATCH_REASON_RE.search(REAL_REASON)
    assert _NO_MATCH_REASON_RE.search('색이 달라 고르지 말아야 한다')
    assert not _NO_MATCH_REASON_RE.search('상아색 = IVORY, 사이즈 L 같음')
    buyer._decide = lambda p, m: Decision(choice='IVORY', reason="색이 다르다. 원래는 '없음'이 맞다.")
    assert buyer._match_options(['IVORY', 'CREAM'], '남색') == []
