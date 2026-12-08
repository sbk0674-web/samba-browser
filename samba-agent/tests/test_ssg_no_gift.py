"""SSG 상품 화면에 '선물' 버튼이 없으면 그 상품은 직배로 산다(실기 2026-12-08 20261207046804)."""

import pytest

from samba_agent.agents import buyer as b
from samba_agent.agents.buyer import BuyerAgent
from samba_agent.agents.contracts import OrderRef
from samba_agent.agents.registry import Registry
from samba_agent.bridge.client import BridgeClient
from samba_agent.settings import DEFAULT_ROOT

URL = 'http://127.0.0.1:47811'
ITEM = 'https://shinsegaemall.ssg.com/item/itemView.ssg?itemId=1000901248141&siteNo=6004&salestrNo=6005'


@pytest.fixture()
def known_file(tmp_path, monkeypatch):
    monkeypatch.setattr(b, 'SSG_NO_GIFT_FILE', tmp_path / 'ssg_no_gift_items.json')
    return tmp_path / 'ssg_no_gift_items.json'


def test_선물_없는_상품번호를_기억하고_두_번_넣어도_한_줄이다(known_file):
    assert b.ssg_item_id(ITEM) == '1000901248141'
    assert b.ssg_item_id('https://www.ssg.com/') is None
    assert not b.ssg_no_gift(ITEM)
    assert b.learn_ssg_no_gift(ITEM) == '1000901248141'
    assert b.learn_ssg_no_gift(ITEM) == '1000901248141'
    assert b.ssg_no_gift(ITEM)
    assert b.ssg_no_gift(None, ITEM.replace('shinsegaemall', 'pay'))
    assert b.ssg_no_gift('https://x/y?itemId=999') is False
    assert known_file.read_text(encoding='utf-8').count('1000901248141') == 1


def test_선물_없는_SSG_상품은_직배로_정해진다(known_file):
    reg = Registry.load(DEFAULT_ROOT)
    spec = reg['buyer.ssg']
    a = BuyerAgent(
        spec, BridgeClient(URL, 'a' * 64, allowed=spec.tools, busy_wait_s=0.0), lambda _p, _m: '{}'
    )
    order = OrderRef(
        order_no='G1',
        source='SSG',
        seller='KT알파',
        sku='S',
        sale_price=90000,
        order_type='direct',
        product_url=ITEM,
    )
    assert a.order_type_of(order, None) == 'gift'
    b.learn_ssg_no_gift(ITEM)
    assert a.order_type_of(order, None) == 'direct'
