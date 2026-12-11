"""나이키 남성 하의 — 주문 상품명에 '남성' 이 없어도 판매 페이지 제목에 있으면 남성 하의 사이즈표로 맞춘다.

실기 2026-12-12 21315237246593299(롯데온 LE1218023771): 주문 상품명 '나이키 니트 스웨트팬츠 … 그레이 [그레이 S]' 에는
성별이 없고, 롯데온 페이지 제목은 '테크 남성 플리스 조거'. 선택지는 075(재고)·080~095(품절). 남성 하의 표 S=075 인데
하네스는 주문 상품명만 봐서 표를 못 골라 '선택지에 없다(품절 미확인)' 로 멈췄다.
"""

import pytest

from samba_agent.agents.buyer import BuyerAgent
from samba_agent.agents.registry import Registry
from samba_agent.bridge.client import BridgeClient
from samba_agent.settings import DEFAULT_ROOT

SKU = '나이키 니트 스웨트팬츠 로고 프린트 끈 미드라이즈 그레이 [그레이 S]'
OPTIONS = [
    '075 58,000',
    '075',
    '58,000',
    '[품절] 080 58,000 품절',
    '[품절] 085 58,000 품절',
    '[품절] 090 58,000 품절',
    '[품절] 095 58,000 품절',
]


@pytest.fixture()
def buyer():
    spec = Registry.load(DEFAULT_ROOT)['buyer.lotteon']
    agent = BuyerAgent(
        spec,
        BridgeClient('http://127.0.0.1:47811', 'a' * 64, allowed=spec.tools, busy_wait_s=0.0),
        lambda p, m: None,  # type: ignore[arg-type,return-value]
    )
    agent.note = lambda *a, **k: None  # type: ignore[method-assign]
    agent.decide_once = lambda *a, **k: (_ for _ in ()).throw(AssertionError('AI 를 부르면 안 된다'))  # type: ignore[method-assign]
    return agent


def test_page_title_with_men_picks_075_for_s(buyer):
    buyer._sku_name = SKU
    buyer._product_title = '테크 남성 플리스 조거 HV0960-063'
    got = buyer._match_options(OPTIONS, '그레이 S')
    assert got and all(o.startswith('075') for o in got)


def test_order_name_alone_has_no_gender_so_table_not_guessed():
    from samba_agent.agents.buyer import nike_women_size_options

    assert nike_women_size_options(OPTIONS, '그레이 S', SKU) == []
    assert nike_women_size_options(OPTIONS, '그레이 S', SKU + ' 테크 남성 플리스 조거') == ['075 58,000', '075']
