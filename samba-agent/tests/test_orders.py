# 주문 조회 — 정상 / 누락 필드 options 보완 / 그래도 누락 / 권한 부족 / 개인정보 미포함
import json

import httpx
import pytest
import respx
from pydantic import ValidationError

from samba_agent.agents.contracts import OrderRef
from samba_agent.bridge.client import BridgeClient, BridgeError
from samba_agent.failures import FailReason
from samba_agent.queue.orders import (
    LOOKUP_TOOLS,
    ORDERS_URL,
    focus_orders_page,
    lookup_order,
    with_overrides,
)

URL = 'http://127.0.0.1:47811'


def client() -> BridgeClient:
    return BridgeClient(URL, 'a' * 64, allowed=list(LOOKUP_TOOLS), busy_wait_s=0.0)


def ok(result: str) -> httpx.Response:
    return httpx.Response(200, json={'ok': True, 'result': result, 'steps': []})


ORDERS_TAB = {'id': 't1', 'kind': 'tab', 'url': ORDERS_URL, 'active': True}


@pytest.fixture(autouse=True)
def orders_tab():
    # 기본: 삼바웨이브 주문 탭이 이미 앞에 있다 — 조회는 list_tabs 1회 뒤 바로 스크립트다
    with respx.mock(assert_all_called=False) as m:
        m.post(f'{URL}/tool/list_tabs').mock(return_value=ok(json.dumps([ORDERS_TAB])))
        yield m


def found(body: dict) -> httpx.Response:
    return httpx.Response(200, json={'ok': True, 'result': json.dumps(body), 'steps': []})


@respx.mock
def test_정상_조회():
    respx.post(f'{URL}/tool/run_script').mock(
        return_value=found({'source': '무신사', 'seller': '포이즌', 'sku': 'SKU1', 'qty': 2})
    )
    ref = lookup_order(client(), '1001', {})
    assert ref.order_no == '1001'
    # 소싱처는 삼바웨이브 id 로 정규화된다('무신사' → 'MUSINSA')
    assert (ref.source, ref.seller, ref.sku, ref.qty) == ('MUSINSA', '포이즌', 'SKU1', 2)


@respx.mock
def test_누락_필드는_options_로_보완한다():
    respx.post(f'{URL}/tool/run_script').mock(
        return_value=found({'source': '무신사', 'sku': 'SKU1', 'qty': 1})
    )
    ref = lookup_order(client(), '1001', {'seller': '포이즌'})
    assert ref.seller == '포이즌'


def test_source_override는_실제_수집상품_소싱처로_보정한다():
    ref = OrderRef(order_no='A1', source='KREAM', seller='포이즌', sku='SKU1', qty=1)
    out = with_overrides(ref, {'source': '스니커덩크'})
    assert out.source == 'SNKRDUNK'


@respx.mock
def test_options_로도_안_채워지면_실패한다():
    respx.post(f'{URL}/tool/run_script').mock(return_value=found({'source': '무신사'}))
    with pytest.raises(ValueError, match='order lookup incomplete'):
        lookup_order(client(), '1001', {})


@respx.mock
def test_권한_부족은_BridgeError_로_전파된다():
    respx.post(f'{URL}/tool/run_script').mock(
        return_value=httpx.Response(403, json={'error': 'forbidden'})
    )
    with pytest.raises(BridgeError) as e:
        lookup_order(client(), '1001', {})
    assert e.value.reason is FailReason.PERMISSION_DENIED


def test_OrderRef_는_qty_0_을_거부한다():
    with pytest.raises(ValidationError):
        OrderRef(order_no='1001', source='무신사', seller='포이즌', sku='SKU1', qty=0)


@respx.mock
def test_qty_가_1_미만이면_실패한다():
    respx.post(f'{URL}/tool/run_script').mock(
        return_value=found({'source': '무신사', 'seller': '포이즌', 'sku': 'SKU1', 'qty': 0})
    )
    with pytest.raises(ValueError, match='qty'):
        lookup_order(client(), '1001', {})


@respx.mock
def test_결과에_개인정보가_있어도_OrderRef_에는_없다():
    respx.post(f'{URL}/tool/run_script').mock(
        return_value=found(
            {
                'source': '무신사',
                'seller': '포이즌',
                'sku': 'SKU1',
                'qty': 1,
                'customerName': '홍길동',
                'phone': '010-1234-5678',
                'address': '서울시 어딘가',
            }
        )
    )
    ref = lookup_order(client(), '1001', {})
    dumped = ref.model_dump()
    assert set(dumped) == {
        'order_no',
        'wave_id',
        'source',
        'seller',
        'sku',
        'qty',
        'option',
        'market_option',
        'product_url',
        'account',
        'account_id',
        'order_type',
        'sale_price',
        'revenue',
        'flags',
    }
    assert '홍길동' not in str(ref)


def test_스크립트가_별칭_키로_돌려줘도_OrderRef_를_만든다():
    """실기: samba_find_order 가 sourcingPlatform·sellerAccount·option 키로 돌려줬다."""
    import json

    import httpx

    from samba_agent.bridge.client import BridgeClient
    from samba_agent.queue.orders import lookup_order

    body = {
        'found': True,
        'productOrderNo': '20260922BBAE44',
        'market': 'ABCmart',
        'sellerAccount': '신세계몰(seller01)',
        'qty': 1,
        'productName': '나이키 코르테즈',
        'option': '265',
        'sourcingPlatform': 'ABC마트',
        'sourcingAccount': 'ABCmart · 사무(mjkim88)',
    }

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith('/list_tabs'):
            return ok(json.dumps([ORDERS_TAB]))
        return httpx.Response(200, json={'ok': True, 'result': json.dumps(body), 'steps': []})

    client = BridgeClient(
        'http://127.0.0.1:1',
        'x' * 64,
        allowed=list(LOOKUP_TOOLS),
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    ref = lookup_order(client, '20260922BBAE44', {})
    assert ref.source == 'ABCmart'  # 한글 이름도 id 로 정규화된다
    assert ref.seller == '신세계몰(seller01)'
    assert ref.sku == '나이키 코르테즈 [265]'
    assert ref.qty == 1


def test_주문_탭이_뒤에_있으면_앞으로_가져온다(orders_tab):
    tabs = [
        {'id': 'm', 'kind': 'tab', 'url': 'https://www.musinsa.com/p/1', 'active': True},
        {**ORDERS_TAB, 'active': False},
    ]
    orders_tab.post(f'{URL}/tool/list_tabs').mock(return_value=ok(json.dumps(tabs)))
    switch = orders_tab.post(f'{URL}/tool/switch_tab').mock(return_value=ok('ok'))
    focus_orders_page(client())
    assert json.loads(switch.calls[0].request.content)['args'] == {'id': 't1'}


def test_주문_탭이_없으면_새로_열고_기다린다(orders_tab):
    tabs = [
        {'id': 'm', 'kind': 'tab', 'url': 'https://www.musinsa.com/p/1', 'active': True},
        {'id': 'p', 'kind': 'popup', 'url': ORDERS_URL, 'active': False},  # 팝업은 후보가 아니다
    ]
    orders_tab.post(f'{URL}/tool/list_tabs').mock(return_value=ok(json.dumps(tabs)))
    new_tab = orders_tab.post(f'{URL}/tool/new_tab').mock(return_value=ok('ok: tab n1'))
    wait = orders_tab.post(f'{URL}/tool/wait').mock(return_value=ok('ok'))
    focus_orders_page(client())
    assert json.loads(new_tab.calls[0].request.content)['args'] == {'url': ORDERS_URL}
    assert wait.called


def test_조회는_탭을_앞에_둔_뒤_스크립트를_돌린다(orders_tab):
    orders_tab.post(f'{URL}/tool/run_script').mock(
        return_value=found({'source': '무신사', 'seller': '포이즌', 'sku': 'SKU1', 'qty': 1})
    )
    lookup_order(client(), '1001', {})
    names = [c.request.url.path.rsplit('/', 1)[-1] for c in orders_tab.calls]
    assert names == ['list_tabs', 'run_script']


@respx.mock
def test_원문링크와_옵션은_OrderRef_에_실린다():
    """실기: 판매 상품명으로 검색하면 못 찾는다 — 소싱처 상품 URL(sourceUrl)과 옵션을 따로 싣는다."""
    respx.post(f'{URL}/tool/run_script').mock(
        return_value=found(
            {
                'sourcingPlatform': 'ABC마트',
                'sellerAccount': '신세계몰(seller01)',
                'productName': '코르테즈',
                'option': '265',
                'qty': 1,
                'sourceUrl': 'https://abcmart.a-rt.com/product/new?prdtNo=1010118346',
            }
        )
    )
    ref = lookup_order(client(), '1001', {})
    assert ref.option == '265'
    assert ref.product_url == 'https://abcmart.a-rt.com/product/new?prdtNo=1010118346'
    assert ref.sku == '코르테즈 [265]'


@respx.mock
def test_원문링크가_없으면_OrderRef_에_None_이다():
    respx.post(f'{URL}/tool/run_script').mock(
        return_value=found({'source': '무신사', 'seller': '포이즌', 'sku': 'SKU1', 'qty': 1})
    )
    ref = lookup_order(client(), '1001', {})
    assert ref.option is None and ref.product_url is None


@respx.mock
def test_주문계정은_괄호_안_아이디만_싣는다():
    respx.post(f'{URL}/tool/run_script').mock(
        return_value=found(
            {
                'source': 'ABC마트',
                'seller': '신세계몰',
                'sku': 'SKU1',
                'qty': 1,
                'sourcingAccount': 'ABCmart · 사무(buyer01)',
            }
        )
    )
    assert lookup_order(client(), '1001', {}).account == 'buyer01'


@respx.mock
def test_괄호가_없는_주문계정은_그대로_쓴다():
    respx.post(f'{URL}/tool/run_script').mock(
        return_value=found(
            {'source': 'ABC마트', 'seller': '신세계몰', 'sku': 'SKU1', 'qty': 1, 'account': 'buyer06'}
        )
    )
    assert lookup_order(client(), '1001', {}).account == 'buyer06'


# ---- 삼바웨이브 내부 API 경로(Task C) ----

WAVE_BASE = 'https://wave.test'
WAVE_API = f'{WAVE_BASE}/api/v1/internal/harness'
WAVE_ORDER = {
    'id': 'uuid-1',
    'order_number': '1001',
    'source_site': 'ABCmart',
    'source_url': 'https://abcmart.a-rt.com/product?prdtNo=123',
    'product_name': '나이키 에어포스',
    'product_option': '옵션:250',
    'quantity': 1,
    'sale_price': 129000,
    'seller': '포이즌',
    'sourcing_account_username': 'buyer01',
    'status': 'pending',
}


def wave_client():
    from samba_agent.wave.client import WaveClient

    return WaveClient(WAVE_BASE, 'test-token', 'tenant-1')


@respx.mock
def test_api_조회는_주문을_OrderRef_로_바꾼다():
    from samba_agent.queue.orders import lookup_order_api

    respx.get(f'{WAVE_API}/orders/1001').mock(
        return_value=httpx.Response(
            200,
            json={
                **WAVE_ORDER,
                'order_type': 'kkadaegi',
                'shipping': {'name': '홍길동', 'phone': '010-1234-5678', 'address': '서울시'},
            },
        )
    )
    ref = lookup_order_api(wave_client(), '1001')
    assert (ref.source, ref.option, ref.order_type) == ('ABCmart', '250', 'kkadaegi')
    # 상세 응답의 배송지(개인정보)는 OrderRef 로 옮기지 않는다
    assert '홍길동' not in str(ref)


@respx.mock
def test_api_조회는_한글_소싱처도_삼바웨이브_id_로_맞춘다():
    from samba_agent.queue.orders import lookup_order_api

    respx.get(f'{WAVE_API}/orders/1001').mock(
        return_value=httpx.Response(200, json={**WAVE_ORDER, 'source_site': '무신사'})
    )
    assert lookup_order_api(wave_client(), '1001').source == 'MUSINSA'


@respx.mock
def test_api_가_있으면_그쪽을_먼저_본다():
    from samba_agent.queue.orders import parse_order_fn

    respx.get(f'{WAVE_API}/orders/1001').mock(return_value=httpx.Response(200, json=WAVE_ORDER))
    parse = parse_order_fn(wave_client(), client())
    order = parse('1001', {})
    assert order.source == 'ABCmart'
    assert order.wave_status == 'pending'


@respx.mock
def test_api_가_주문을_모르면_앱_스크립트로_넘어간다():
    from samba_agent.queue.orders import parse_order_fn

    respx.get(f'{WAVE_API}/orders/1001').mock(
        return_value=httpx.Response(404, json={'detail': '없음'})
    )
    respx.post(f'{URL}/tool/run_script').mock(
        return_value=found({'source': '무신사', 'seller': '포이즌', 'sku': 'SKU1', 'qty': 1})
    )
    parse = parse_order_fn(wave_client(), client())
    assert parse('1001', {}).source == 'MUSINSA'


def test_api_가_없으면_앱_스크립트만_쓴다():
    from samba_agent.queue.orders import parse_order_fn

    with respx.mock:
        respx.post(f'{URL}/tool/run_script').mock(
            return_value=found({'source': 'ABCmart', 'seller': '포이즌', 'sku': 'S1', 'qty': 1})
        )
        parse = parse_order_fn(None, client())
        assert parse('1001', {}).source == 'ABCmart'


# ---- 삼바웨이브 일시 장애 때 기다렸다 다시 조회 ----


@respx.mock
def test_삼바웨이브가_잠깐_안_되면_기다렸다_다시_조회한다():
    """실기 2026-11-30 09:46 20261129061786 — 502 가 93초 이어지는 동안 대기 작업 9건이 '주문 조회 실패'로 멈췄다."""
    from samba_agent.queue.orders import parse_order_fn

    api = respx.get(f'{WAVE_API}/orders/1001').mock(
        side_effect=[
            httpx.Response(502, text='Bad Gateway'),
            httpx.Response(504, text=''),
            httpx.Response(200, json=WAVE_ORDER),
        ]
    )
    script = respx.post(f'{URL}/tool/run_script').mock(return_value=found({}))
    slept: list[float] = []
    parse = parse_order_fn(
        wave_client(), client(), retry_waits_s=(5.0, 15.0, 30.0), sleep=slept.append
    )
    assert parse('1001', {}).source == 'ABCmart'
    assert slept == [5.0, 15.0]
    assert api.call_count == 3
    # 장애 동안 앱 스크립트로 넘어가지 않는다(같은 서버를 읽어 빈 값만 온다)
    assert not script.called


@respx.mock
def test_연결_실패도_기다렸다_다시_조회한다():
    from samba_agent.queue.orders import parse_order_fn

    respx.get(f'{WAVE_API}/orders/1001').mock(
        side_effect=[httpx.ConnectError('down'), httpx.Response(200, json=WAVE_ORDER)]
    )
    slept: list[float] = []
    parse = parse_order_fn(wave_client(), client(), retry_waits_s=(5.0, 15.0), sleep=slept.append)
    assert parse('1001', {}).source == 'ABCmart'
    assert slept == [5.0]


@respx.mock
def test_기다려도_안_되면_예전처럼_앱_스크립트로_넘어간다():
    from samba_agent.queue.orders import parse_order_fn

    api = respx.get(f'{WAVE_API}/orders/1001').mock(return_value=httpx.Response(502, text=''))
    respx.post(f'{URL}/tool/run_script').mock(
        return_value=found({'source': '무신사', 'seller': '포이즌', 'sku': 'SKU1', 'qty': 1})
    )
    slept: list[float] = []
    parse = parse_order_fn(wave_client(), client(), retry_waits_s=(5.0, 15.0), sleep=slept.append)
    assert parse('1001', {}).source == 'MUSINSA'
    assert slept == [5.0, 15.0]
    assert api.call_count == 3


@respx.mock
def test_주문을_모르는_응답은_기다리지_않고_바로_넘어간다():
    from samba_agent.queue.orders import parse_order_fn

    api = respx.get(f'{WAVE_API}/orders/1001').mock(
        return_value=httpx.Response(404, json={'detail': '없음'})
    )
    respx.post(f'{URL}/tool/run_script').mock(
        return_value=found({'source': '무신사', 'seller': '포이즌', 'sku': 'SKU1', 'qty': 1})
    )
    slept: list[float] = []
    parse = parse_order_fn(wave_client(), client(), retry_waits_s=(5.0, 15.0), sleep=slept.append)
    assert parse('1001', {}).source == 'MUSINSA'
    assert slept == []
    assert api.call_count == 1


@respx.mock
def test_기다림을_안_주면_일시_장애에도_바로_넘어간다():
    """작업 시작 조회만 기다린다 — 다른 조회(승인 요약·AI 대행 설명)는 예전처럼 바로 넘어간다."""
    from samba_agent.queue.orders import parse_order_fn

    api = respx.get(f'{WAVE_API}/orders/1001').mock(return_value=httpx.Response(502, text=''))
    respx.post(f'{URL}/tool/run_script').mock(
        return_value=found({'source': '무신사', 'seller': '포이즌', 'sku': 'SKU1', 'qty': 1})
    )
    parse = parse_order_fn(wave_client(), client())
    assert parse('1001', {}).source == 'MUSINSA'
    assert api.call_count == 1


@respx.mock
def test_행이_여럿인_주문은_기다림이_있어도_그대로_알린다():
    from samba_agent.queue.orders import AmbiguousOrder, parse_order_fn

    respx.get(f'{WAVE_API}/orders/1001').mock(
        return_value=httpx.Response(422, json={'detail': '행이 2개'})
    )
    slept: list[float] = []
    parse = parse_order_fn(wave_client(), client(), retry_waits_s=(5.0,), sleep=slept.append)
    with pytest.raises(AmbiguousOrder):
        parse('1001', {})
    assert slept == []
