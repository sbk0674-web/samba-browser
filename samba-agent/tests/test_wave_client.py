# 삼바웨이브 내부 API 클라이언트 — 헤더 · 목록 · 상세(배송지) · 소싱 기입 · 오류 사유 매핑
import httpx
import pytest
import respx

from samba_agent.agents.order_identity import paid_option_matches
from samba_agent.failures import FailReason
from samba_agent.wave.client import WaveClient, WaveError, WaveOrder, wave_fields

BASE = 'https://wave.test'
API = f'{BASE}/api/v1/internal/harness'
TOKEN = 'test-token-not-a-real-secret'  # 테스트 전용 가짜 값
TENANT = 'tenant-1'

ORDER_JSON = {
    'id': 'uuid-1',
    'order_number': '2026092300001',
    'source_site': 'MUSINSA',
    'source_url': 'https://www.musinsa.com/products/123',
    'product_name': '나이키 에어포스',
    'product_option': '옵션:230',
    'quantity': 2,
    'sale_price': 129000,
    'seller': '포이즌',
    'sourcing_account_id': 'acc-1',
    'sourcing_account_username': 'buyer01',
    'sourcing_account_label': '성희',
    'sourcing_account_default': False,
    'action_tag': 'kkadaegi',
    'paid_at': '2026-09-22T05:00:00Z',
    'status': 'pending',
}


def client() -> WaveClient:
    return WaveClient(BASE, TOKEN, TENANT)


@pytest.mark.parametrize('changed,reason,expected_memo', [
    (False, 'confirmed stock unavailable', True),
    (True, 'confirmed stock unavailable', False),
    (False, '   ', False),
])
@respx.mock
def test_existing_cancel_state_appends_reason_without_counting_a_new_cancel(changed, reason, expected_memo):
    respx.put(f'{API}/orders/uuid-1/status').mock(
        return_value=httpx.Response(200, json={'ok': True, 'status': 'cancelling', 'changed': changed})
    )
    memo = respx.post(f'{API}/orders/uuid-1/memo').mock(
        return_value=httpx.Response(200, json={'rows': 1})
    )
    assert client().set_cancel_requested('uuid-1', reason, flag='no_stock') is changed
    assert memo.called is expected_memo
    if expected_memo:
        import json
        assert json.loads(memo.calls[0].request.content)['line'] == '[취소근거] ' + reason


@respx.mock
def test_목록은_헤더와_창을_붙여_부르고_주문을_돌려준다():
    route = respx.get(f'{API}/pending-orders').mock(
        return_value=httpx.Response(200, json={'items': [ORDER_JSON], 'count': 1})
    )
    orders = client().pending_orders(days=7, limit=100)
    request = route.calls[0].request
    assert request.headers['X-Internal-Token'] == TOKEN
    assert request.headers['X-Tenant-Id'] == TENANT
    assert dict(httpx.QueryParams(request.url.query.decode())) == {'days': '7', 'limit': '100'}
    assert [o.order_number for o in orders] == ['2026092300001']


def test_옵션_머리말은_떼고_OrderRef_로_옮긴다():
    ref = WaveOrder.model_validate(ORDER_JSON).to_order_ref()
    assert ref.order_no == '2026092300001'
    assert ref.source == 'MUSINSA'
    assert ref.option == '230'  # '옵션:230' 의 머리말을 뗐다
    assert ref.sku == '나이키 에어포스 [230]'
    assert ref.qty == 2
    assert ref.product_url.endswith('/products/123')
    assert ref.account == 'buyer01'
    assert ref.order_type == 'direct'  # 목록 응답에는 주문 종류가 없다


def test_옵션이_사이즈_색상_꼴이면_그대로_쓴다():
    ref = WaveOrder.model_validate({**ORDER_JSON, 'product_option': 'BLACK / 270'}).to_order_ref()
    assert ref.option == 'BLACK / 270'
    assert ref.sku == '나이키 에어포스 [BLACK / 270]'


def test_소싱계정_아이디가_없으면_계정은_비운다():
    """실기: sourcing_account_username 이 null 인 주문이 있다 — 표시 이름으로 로그인할 수는 없다."""
    ref = WaveOrder.model_validate({**ORDER_JSON, 'sourcing_account_username': None}).to_order_ref()
    assert ref.account is None


@respx.mock
def test_상세는_주문_종류와_배송지를_준다():
    respx.get(f'{API}/orders/2026092300001').mock(
        return_value=httpx.Response(
            200,
            json={
                **ORDER_JSON,
                'order_type': 'kkadaegi',
                'shipping': {
                    'name': '홍길동',
                    'phone': '010-1234-5678',
                    'address': '서울특별시 강남구 테헤란로 1',
                    'address_detail': '2층',
                    'postal_code': '06234',
                },
            },
        )
    )
    detail = client().get_order('2026092300001')
    assert detail.order_type == 'kkadaegi'
    assert detail.to_order_ref().order_type == 'kkadaegi'
    assert detail.shipping.to_script_args()['postal_code'] == '06234'
    # 고객 전화번호는 모델에도, 스크립트 인자에도 없다
    assert 'phone' not in detail.shipping.to_script_args()
    assert '5678' not in detail.model_dump_json()


@respx.mock
def test_상세에_배송지가_없어도_빈_배송지로_읽는다():
    respx.get(f'{API}/orders/A1').mock(return_value=httpx.Response(200, json=ORDER_JSON))
    detail = client().get_order('A1')
    assert detail.shipping.name == ''


@respx.mock
def test_소싱_기입은_본문을_싣고_저장된_주문을_돌려준다():
    route = respx.put(f'{API}/orders/A1/sourcing').mock(
        return_value=httpx.Response(200, json={'ok': True, 'order': ORDER_JSON})
    )
    order = client().record_sourcing(
        'A1', sourcing_order_number='M-777', cost=89000, shipping_fee=2500, notes='자동 처리'
    )
    import json as _json

    body = _json.loads(route.calls[0].request.content)
    assert body == {
        'sourcing_order_number': 'M-777',
        'cost': 89000,
        'shipping_fee': 2500,
        'notes': '자동 처리',
    }
    assert order.order_number == '2026092300001'


@respx.mock
def test_이미_다른_소싱주문번호가_있으면_중복이다():
    respx.put(f'{API}/orders/A1/sourcing').mock(
        return_value=httpx.Response(409, json={'detail': '이미 다른 소싱주문번호가 있습니다'})
    )
    with pytest.raises(WaveError) as e:
        client().record_sourcing('A1', sourcing_order_number='M-777', cost=1)
    assert e.value.reason is FailReason.DUPLICATE
    assert e.value.status == 409


@respx.mock
@pytest.mark.parametrize(
    ('status', 'reason'),
    [
        (403, FailReason.PERMISSION_DENIED),
        (503, FailReason.PERMISSION_DENIED),
        (404, FailReason.UNKNOWN),
        (400, FailReason.UNKNOWN),
    ],
)
def test_상태코드를_실패_사유로_바꾼다(status, reason):
    respx.get(f'{API}/orders/A1').mock(return_value=httpx.Response(status, json={'detail': 'x'}))
    with pytest.raises(WaveError) as e:
        client().get_order('A1')
    assert e.value.reason is reason


@respx.mock
def test_연결이_안_되면_bridge_down_이다():
    respx.get(f'{API}/pending-orders').mock(side_effect=httpx.ConnectError('nope'))
    with pytest.raises(WaveError) as e:
        client().pending_orders()
    assert e.value.reason is FailReason.BRIDGE_DOWN


@respx.mock
def test_오류_메시지에_토큰은_들어가지_않는다():
    respx.get(f'{API}/orders/A1').mock(return_value=httpx.Response(403, json={'detail': '거절'}))
    with pytest.raises(WaveError) as e:
        client().get_order('A1')
    assert TOKEN not in str(e.value)


def test_대조용_사전은_응답에_있는_값만_담는다():
    """목록 모델에 소싱주문번호·매입금액이 없으면 '같다' 가 아니라 아예 담지 않는다."""
    assert wave_fields(WaveOrder.model_validate(ORDER_JSON)) == {}
    filled = WaveOrder.model_validate(
        {**ORDER_JSON, 'sourcing_order_number': 'M-777', 'cost': 89000, 'shipping_fee': 0}
    )
    assert wave_fields(filled) == {
        'source_order_no': 'M-777',
        'real_price': 89000,
        'shipping_fee': 0,
    }


@respx.mock
def test_상세는_요청한_배송_종류를_인자로_보낸다():
    route = respx.get(f'{API}/orders/A1').mock(
        return_value=httpx.Response(
            200, json={'order_number': 'A1', 'order_type': 'kkadaegi', 'contact_phone': '02-1'}
        )
    )
    d = client().get_order('A1', order_type='kkadaegi')
    assert route.calls[0].request.url.params['order_type'] == 'kkadaegi'
    # 연락처는 하네스가 받지 않는다 — 응답에 실려 와도 버린다(배송 연락처는 앱 신원정보)
    assert 'contact_phone' not in d.model_dump()


def test_판매가를_OrderRef_로_옮긴다():
    o = WaveOrder(order_number='A1', product_name='x', sale_price=12345)
    assert o.to_order_ref().sale_price == 12345


def test_플래그는_action_tag_토큰을_소문자로_옮긴다():
    o = WaveOrder(order_number='A1', action_tag=' No_Price, staff_a ,,kkadaegi')
    assert o.to_order_ref().flags == ('no_price', 'staff_a', 'kkadaegi')
    assert WaveOrder(order_number='A1').to_order_ref().flags == ()


def test_정산금이_있으면_OrderRef_로_옮기고_없으면_0이다():
    assert WaveOrder(order_number='A1', revenue=110000).to_order_ref().revenue == 110000
    assert WaveOrder(order_number='A1').to_order_ref().revenue == 0


def test_플래그_토큰은_한글_이름으로_보여_준다():
    from samba_agent.wave.client import flag_text

    assert (
        flag_text(('no_price', 'no_stock', 'staff_a', 'staff_b', 'kkadaegi', 'direct', 'gift'))
        == '가격X, 재고X, 직원A, 직원B, 까대기, 직배, 선물'
    )
    assert flag_text(('hold',)) == 'hold'  # 모르는 토큰은 그대로
    assert flag_text(()) == ''


@respx.mock
def test_record_sourcing_은_판정한_배송_종류를_함께_보낸다():
    import json

    route = respx.put(f'{API}/orders/A1/sourcing').mock(
        return_value=httpx.Response(200, json={'ok': True, 'order': ORDER_JSON})
    )
    client().record_sourcing('A1', sourcing_order_number='M-777', cost=1, order_type='kkadaegi')
    body = json.loads(route.calls.last.request.content)
    assert body['order_type'] == 'kkadaegi'
    # 판정이 없으면 필드를 아예 보내지 않는다
    client().record_sourcing('A1', sourcing_order_number='M-777', cost=1)
    assert 'order_type' not in json.loads(route.calls.last.request.content)


@respx.mock
def test_소싱_계정_id_를_소싱처와_아이디로_찾는다():
    respx.get(f'{API}/sourcing-accounts').mock(
        return_value=httpx.Response(
            200,
            json={
                'items': [
                    {'id': 'sa_1', 'source_site': 'MUSINSA', 'username': 'buyer02'},
                    {'id': 'sa_2', 'source_site': 'MUSINSA', 'username': 'buyer01'},
                ]
            },
        )
    )
    assert client().sourcing_account_id('MUSINSA', 'buyer01') == 'sa_2'
    assert client().sourcing_account_id('MUSINSA', 'nobody') is None


@respx.mock
def test_되읽기는_소싱주문번호로_행을_고른다():
    """한 상품주문번호에 행이 여럿(20260927C5313B 240·260) — 방금 적은 행을 되읽는다."""
    route = respx.get(f'{API}/orders/A1').mock(
        return_value=httpx.Response(200, json={'order_number': 'A1'})
    )
    client().get_order('A1', sourcing_order_number='S-9')
    assert route.calls[0].request.url.params['sourcing_order_number'] == 'S-9'
    client().get_order('A1')
    assert 'sourcing_order_number' not in route.calls[1].request.url.params


def test_옵션_머리말이_여럿이면_모두_뗀다():
    """무신사 292: '옵션1:DEEP PEACH(H25)/옵션2:095' — 가운데 '옵션2:' 가 남아 선택지와 못 맞췄다."""
    o = WaveOrder(order_number='A1', product_option='옵션1:DEEP PEACH(H25)/옵션2:095')
    assert o.option == 'DEEP PEACH(H25)/095'
    assert WaveOrder(order_number='A1', product_option='옵션:230').option == '230'
    assert WaveOrder(order_number='A1', product_option='BLACK / 270').option == 'BLACK / 270'


def test_주문_옵션은_등록_매칭된_소싱처_옵션_이름으로_바꾼다():
    from samba_agent.wave.client import WaveOrderDetail

    base = {
        'order_number': 'N1',
        'source_site': 'MUSINSA',
        'seller': 'KT알파쇼핑',
        'product_name': '티셔츠',
    }
    # 마켓 옵션 '01올리브/L' 은 등록 옵션 '01올리브 / L' 로 만든 것이다
    d = WaveOrderDetail(
        **base,
        product_option='01올리브/L',
        source_options=[{'name': '01올리브 / M'}, {'name': '01올리브 / L', 'stock': 0}],
    )
    ref = d.to_order_ref()
    assert ref.option == '01올리브 / L' and ref.market_option == '01올리브/L'
    # 포이즌: 입찰번호로 찾은 등록 옵션이 있으면 그것
    p = WaveOrderDetail(**base, product_option='블랙 S', registered_option='085(WS)')
    assert p.to_order_ref().option == '085(WS)'
    # 매칭이 없거나 둘 이상이면 원래 옵션 그대로
    n = WaveOrderDetail(**base, product_option='블랙 S', source_options=[{'name': '090'}])
    assert n.to_order_ref().option == '블랙 S' and n.to_order_ref().market_option is None


def test_OrderRef_는_삼바웨이브_행_id_를_들고_다닌다():
    ref = WaveOrder.model_validate(ORDER_JSON).to_order_ref()
    assert ref.wave_id == 'uuid-1'
    assert ref.wave_key == 'uuid-1'
    blank = WaveOrder.model_validate({**ORDER_JSON, 'id': ''}).to_order_ref()
    assert blank.wave_id is None and blank.wave_key == '2026092300001'


def test_판매처는_sales_channel_alias_로도_읽는다():
    ref = WaveOrder.model_validate(
        {
            'order_number': 'A1',
            'source_site': 'MUSINSA',
            'sales_channel_alias': 'KT알파쇼핑(E441399)',
            'product_name': '운동화',
        }
    ).to_order_ref()
    assert ref.seller == 'KT알파쇼핑(E441399)'


@respx.mock
def test_행_id_로_조회하고_기입한다():
    """같은 상품주문번호의 다른 행(다른 사이즈)에 적히지 않게 행 id 경로를 쓴다."""
    get = respx.get(f'{API}/orders/ord_B').mock(
        return_value=httpx.Response(200, json={'id': 'ord_B', 'order_number': 'X'})
    )
    put = respx.put(f'{API}/orders/ord_B/sourcing').mock(
        return_value=httpx.Response(
            200, json={'ok': True, 'order': {'id': 'ord_B', 'order_number': 'X'}}
        )
    )
    detail = client().get_order('ord_B')
    assert (detail.id, detail.order_number) == ('ord_B', 'X')
    saved = client().record_sourcing('ord_B', sourcing_order_number='S-1', cost=1000)
    assert saved.id == 'ord_B'
    assert get.called and put.called


@respx.mock
def test_행이_여럿인_번호_조회는_422_로_막힌다():
    respx.get(f'{API}/orders/X').mock(
        return_value=httpx.Response(
            422,
            json={
                'detail': '상품주문번호 X 에 행이 2개입니다 — 행 id 로 지정하세요: ord_A(230), ord_B(210)'
            },
        )
    )
    with pytest.raises(WaveError) as e:
        client().get_order('X')
    assert e.value.status == 422
    assert 'ord_A' in str(e.value)


def test_선택안함은_옵션이_없는_것으로_본다():
    # 실기 2026-10-15: 옵션 '선택안함' 주문이 상품 목록 ['black'] 과 불일치로 막혔다
    assert WaveOrder(order_number='A1', product_option='옵션:선택안함').option is None
    assert WaveOrder(order_number='A1', product_option='선택 안함').option is None
    assert WaveOrder(order_number='A1', product_option='옵션:230').option == '230'


@pytest.mark.parametrize(
    'memo,code',
    [
        ('공동현관 #1234 부재시 문앞', '#1234'),
        ('공현 1234*', '1234*'),
        ('현관 비번은 0000# 입니다', '0000#'),
        ('출입번호 *5678', '*5678'),
        ('문 앞에 놔주세요', ''),
        ('공동현관 자유출입', ''),
        ('', ''),
    ],
)
def test_entrance_code_from_delivery_memo(memo, code):
    from samba_agent.wave.client import WaveShipping, entrance_code

    assert entrance_code(memo) == code
    assert WaveShipping(name='a', address='b', memo=memo).to_script_args()['entrance'] == code


@pytest.mark.parametrize(
    'raw,clean',
    [
        ('홍길동 ', '홍길동'),
        (' 홍길동', '홍길동'),
        ('홍길동 ', '홍길동'),
        ('Mike  Jackson ', 'Mike Jackson'),
        ('홍길동', '홍길동'),
    ],
)
def test_shipping_name_edge_spaces_are_dropped(raw, clean):
    """판매처가 받는 분 이름 끝에 공백을 붙여 보내도 떼고 쓴다.

    실기 2026-11-29 KT알파 20261129103173493:001: 이름이 '○○○ '(끝 공백)로 와서 무신사 배송지 확정 스크립트가
    방금 저장한 '○○○' 줄을 못 골랐다(되읽기 불일치).
    """
    from samba_agent.wave.client import WaveShipping

    shipping = WaveShipping(name=raw, address='서울 중구 시험로 47')
    assert shipping.name == clean
    assert shipping.to_script_args()['name'] == clean


def test_shipping_address_edge_spaces_are_dropped():
    """주소·상세주소·우편번호도 앞뒤 공백을 뗀다(안쪽 띄어쓰기는 한 칸으로)."""
    from samba_agent.wave.client import WaveShipping

    shipping = WaveShipping(
        name='홍길동',
        address=' 전남 시험군 시험읍  시험중앙로 37 (시험 아파트) 107동103호 ',
        address_detail='  ',
        postal_code=' 06234 ',
        memo=' 문 앞 ',
    )
    assert shipping.address == '전남 시험군 시험읍 시험중앙로 37 (시험 아파트) 107동103호'
    assert shipping.address_detail == ''
    assert shipping.postal_code == '06234'
    assert shipping.memo == '문 앞'


def test_shipping_from_detail_response_is_tidied():
    """상세 응답으로 받아도 공백을 뗀다 — 빠진 칸은 빈 글자 그대로, 전화번호는 여전히 버린다."""
    from samba_agent.wave.client import WaveOrderDetail

    detail = WaveOrderDetail.model_validate(
        {
            'order_number': 'T-1',
            'shipping': {'name': '홍길동 ', 'address': '서울 중구 시험로 47 ', 'phone': '010-0000-0000'},
        }
    )
    assert detail.shipping.name == '홍길동'
    assert detail.shipping.address == '서울 중구 시험로 47'
    assert 'phone' not in detail.shipping.to_script_args()


def test_rockfish_brown_boots_resolves_to_chestnut():
    """무신사 4457111 은 색이 CHESTNUT·COCOA 뿐 — 주문 '브라운'은 CHESTNUT(앞선 구매 2건, 2026-12-14 8218)."""
    ref = WaveOrder(
        order_number='A1',
        source_url='https://www.musinsa.com/products/4457111',
        product_option='EU 브라운 EU 38 · KR 240',
    ).to_order_ref()
    assert ref.option == 'EU 브라운 CHESTNUT EU 38 · KR 240'
    assert paid_option_matches(ref.option, 'CHESTNUT · 240')


@pytest.mark.parametrize(
    ('url', 'option'),
    [
        # 다른 상품의 '브라운'은 건드리지 않는다
        ('https://www.musinsa.com/products/4457181', 'EU 브라운 EU 38 · KR 240'),
        ('https://www.musinsa.com/products/44571110', 'EU 브라운 EU 38 · KR 240'),
        # 색 낱말이 '브라운' 하나가 아니면 다른 색일 수 있다
        ('https://www.musinsa.com/products/4457111', 'EU 다크 브라운 EU 38 · KR 240'),
        ('https://www.musinsa.com/products/4457111', 'EU 코코아 EU 38 · KR 240'),
    ],
)
def test_color_alias_leaves_other_options_alone(url, option):
    ref = WaveOrder(order_number='A1', source_url=url, product_option=option).to_order_ref()
    assert ref.option == option


@respx.mock
def test_주문_읽기는_잠깐_늦을_때만_다시_묻는다(monkeypatch):
    """2026-12-22 8924: 시간 초과 한 번으로 결제 전·기록 전에 멈췄다."""
    from samba_agent.wave import client as mod

    monkeypatch.setattr(mod.time, 'sleep', lambda *_: None)
    slow = httpx.ReadTimeout('slow')
    route = respx.get(f'{API}/orders/A1').mock(side_effect=[slow, slow, httpx.Response(200, json=ORDER_JSON)])
    assert client().get_order('A1').id == 'uuid-1'
    assert route.call_count == 3
    route = respx.get(f'{API}/orders/A2').mock(side_effect=slow)
    with pytest.raises(WaveError):
        client().get_order('A2')
    assert route.call_count == 3
    route = respx.get(f'{API}/orders/A3').mock(return_value=httpx.Response(403, json={'detail': 'x'}))
    with pytest.raises(WaveError):
        client().get_order('A3')
    assert route.call_count == 1
