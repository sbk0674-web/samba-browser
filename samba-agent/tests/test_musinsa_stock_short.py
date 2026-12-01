# 무신사 재고 부족 판별 — 수량 2개 주문인데 그 옵션이 1개만 남았으면 사유를 '재고 부족'으로 남긴다
# (실기 2026-12-01 20261130083877 반스 슬립온 235 '마지막 1개': 사유가 '주문서 수량 1개 ≠ 주문 수량 2개' 뿐이었다)
import urllib.error

import pytest

from samba_agent.agents.base import AgentFailure
from samba_agent.agents.buyer import STOCK_SHORT, BuyerAgent, stock_short_reason
from samba_agent.agents.contracts import Assignment, OrderRef
from samba_agent.agents.registry import Registry
from samba_agent.bridge.client import BridgeClient
from samba_agent.failures import FailReason
from samba_agent.ops import musinsa_stock
from samba_agent.settings import DEFAULT_ROOT

URL = 'http://127.0.0.1:47811'

# 옵션 API 응답 모양(2026-12-01 상품 6012620 에서 본 것을 줄인 것)
OPTIONS = {
    'meta': {'result': 'SUCCESS'},
    'data': {
        'basic': [
            {
                'no': 9241866,
                'name': '사이즈',
                'isDeleted': False,
                'optionValues': [
                    {'no': 22104309, 'name': '230', 'isDeleted': False},
                    {'no': 22104310, 'name': '235', 'isDeleted': False},
                    {'no': 22104315, 'name': '260', 'isDeleted': False},
                ],
            }
        ],
        'extra': [],
        'optionItems': [],
    },
}


def inventory(remain, sold_out=False):
    return {
        'meta': {'result': 'SUCCESS'},
        'data': [{'productVariantId': 28879547, 'remainQuantity': remain, 'outOfStock': sold_out}],
    }


def test_상품번호는_주소나_숫자에서_뽑는다():
    assert musinsa_stock.product_no('https://www.musinsa.com/products/6012620') == '6012620'
    assert musinsa_stock.product_no(None, '6012620') == '6012620'
    assert musinsa_stock.product_no('반스 슬립온 [235]', '') is None


def test_옵션_번호는_이름이_같은_값_하나일_때만():
    assert musinsa_stock.option_value_no(OPTIONS, ['235']) == 22104310
    # 스크립트가 고른 글자가 자리표시('(옵션3)')면 다음 이름(주문 옵션)으로 찾는다
    assert musinsa_stock.option_value_no(OPTIONS, ['(옵션3)', '', ' 235 ']) == 22104310
    assert musinsa_stock.option_value_no(OPTIONS, ['240']) is None
    # 옵션 축이 둘(색상·사이즈)이거나 추가 옵션이 있으면 값 하나로 재고를 못 가린다 — 고르지 않는다
    two_axis = {'data': {'basic': OPTIONS['data']['basic'] * 2, 'extra': []}}
    assert musinsa_stock.option_value_no(two_axis, ['235']) is None
    with_extra = {'data': {'basic': OPTIONS['data']['basic'], 'extra': [{'no': 1}]}}
    assert musinsa_stock.option_value_no(with_extra, ['235']) is None
    assert musinsa_stock.option_value_no({'data': None}, ['235']) is None
    assert musinsa_stock.option_value_no('오류 화면', ['235']) is None


def test_남은_수량은_준_값만_믿는다():
    assert musinsa_stock.remain_quantity(inventory(1)) == 1
    assert musinsa_stock.remain_quantity(inventory(None, sold_out=True)) == 0
    # 재고가 넉넉한 옵션은 수량을 안 준다 — 모름
    assert musinsa_stock.remain_quantity(inventory(None)) is None
    assert musinsa_stock.remain_quantity({'data': []}) is None
    assert musinsa_stock.remain_quantity({'data': inventory(1)['data'] * 2}) is None
    assert musinsa_stock.remain_quantity(inventory(True)) is None


def test_재고_조회는_옵션_번호로_한_번씩_부른다():
    calls = []

    def fetch(url, body):
        calls.append((url, body))
        return OPTIONS if body is None else inventory(1)

    left = musinsa_stock.stock_left(
        'https://www.musinsa.com/products/6012620', ['235'], fetch=fetch
    )
    assert left == 1
    assert calls[0] == (f'{musinsa_stock.API}/6012620/options?goodsSaleType=SALE', None)
    assert calls[1][1] == {'optionValueNos': [22104310]}


def test_재고_조회가_실패하면_모름으로_둔다():
    def boom(url, body):
        raise urllib.error.URLError('끊김')

    assert musinsa_stock.stock_left('6012620', ['235'], fetch=boom) is None
    # 상품번호를 모르면 부르지도 않는다
    assert musinsa_stock.stock_left('반스 슬립온', ['235'], fetch=boom) is None
    # 옵션을 못 찾으면 재고 API 를 부르지 않는다
    seen = []

    def fetch(url, body):
        seen.append(body)
        return OPTIONS

    assert musinsa_stock.stock_left('6012620', ['999'], fetch=fetch) is None
    assert seen == [None]


def test_사유_문구는_잘려도_수량이_남는다():
    reason = stock_short_reason(1, 2, '235')
    assert reason.startswith(f'{STOCK_SHORT}: 남은 1개 < 주문 2개')
    assert '남은 1개 < 주문 2개 [235]' in reason[:60]
    assert '결제하지 않는다' in reason


@pytest.fixture()
def reg():
    return Registry.load(DEFAULT_ROOT)


def buyer(reg, name, monkeypatch, snap):
    spec = reg[name]
    b = BuyerAgent(spec, BridgeClient(URL, 'a' * 64, allowed=spec.tools), lambda *_: None)
    notes = []
    monkeypatch.setattr(b, 'note', lambda *a: notes.append(a))
    monkeypatch.setattr(b, '_snapshot_any', lambda a, account: dict(snap))
    return b, notes


def job(reg, name, qty):
    spec = reg[name]
    order = OrderRef(
        order_no='A1', source='무신사', seller='현대H몰', sku='반스 슬립온 [235]', qty=qty,
        option='235', product_url='https://www.musinsa.com/products/6012620',
    )  # fmt: skip
    return Assignment(order=order, allowed_tools=spec.tools, rules='')


SNAP_ONE = {'order_tab': 't', 'cost': 101990, 'qty': 1, 'chosen': '235', 'selected': '235'}


def test_재고가_주문_수량보다_적으면_재고_부족으로_남긴다(reg, monkeypatch):
    b, notes = buyer(reg, 'buyer.musinsa', monkeypatch, SNAP_ONE)
    asked = []

    def stock_left(product, names, **_):
        asked.append((product, list(names)))
        return 1

    monkeypatch.setattr(musinsa_stock, 'stock_left', stock_left)
    with pytest.raises(AgentFailure) as e:
        b._snapshot(job(reg, 'buyer.musinsa', 2), 'acc')
    assert e.value.reason.startswith('재고 부족: 남은 1개 < 주문 2개 [235]')
    # 품절(재고X·취소중)로 넘기지 않는다 — 남은 1개를 살지·취소할지는 사람이 정한다
    assert e.value.fail_reason is FailReason.UNKNOWN
    assert asked == [('https://www.musinsa.com/products/6012620', ['235', '235', '235'])]
    assert notes and notes[0][0] == '재고 부족'


@pytest.mark.parametrize('left', [None, 2, 5])
def test_재고가_충분하거나_모르면_원래_사유_그대로(reg, monkeypatch, left):
    b, notes = buyer(reg, 'buyer.musinsa', monkeypatch, SNAP_ONE)
    monkeypatch.setattr(musinsa_stock, 'stock_left', lambda *a, **k: left)
    with pytest.raises(AgentFailure) as e:
        b._snapshot(job(reg, 'buyer.musinsa', 2), 'acc')
    assert e.value.reason.startswith('주문서 수량 1개 ≠ 주문 수량 2개')
    assert notes == []


def test_수량이_맞으면_재고를_조회하지_않는다(reg, monkeypatch):
    b, _ = buyer(reg, 'buyer.musinsa', monkeypatch, {**SNAP_ONE, 'qty': 2})

    def never(*a, **k):
        raise AssertionError('재고 조회를 부르면 안 된다')

    monkeypatch.setattr(musinsa_stock, 'stock_left', never)
    assert b._snapshot(job(reg, 'buyer.musinsa', 2), 'acc')['qty'] == 2


def test_무신사가_아니면_재고를_조회하지_않는다(reg, monkeypatch):
    b, _ = buyer(reg, 'buyer.lotteon', monkeypatch, SNAP_ONE)

    def never(*a, **k):
        raise AssertionError('재고 조회를 부르면 안 된다')

    monkeypatch.setattr(musinsa_stock, 'stock_left', never)
    with pytest.raises(AgentFailure) as e:
        b._snapshot(job(reg, 'buyer.lotteon', 2), 'acc')
    assert e.value.reason.startswith('주문서 수량 1개 ≠ 주문 수량 2개')
