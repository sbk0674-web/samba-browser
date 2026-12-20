"""롯데온 포이즌 수령지 — 주소록에 포이즌 줄이 없어 덮어쓰기로 갈 때 롯데온이 받는 모양으로 바꾼다.

실기 2026-12-20 21315241320153299: 옛 지번 '서구 원창동 488' + 상세 '로지스허브 9층910호' 가
'표준화 지번 및 도로명 주소가 존재하지 않습니다' 로 거절돼 옛 주소가 남은 채 저장돼 멈췄다.
"""

from samba_agent.agents.buyer import (
    address_districts,
    is_poizon_destination,
    road_key,
    road_key_variants,
    shipping_for_source,
    shipping_matches,
)

ORDER = {
    'name': 'POIZON KR',
    'address': '인천광역시 서구 원창동',
    'address_detail': '인천광역시 서구 원창동 488 로지스허브 9층910호',
}


def test_poizon_is_converted_to_new_road_without_building_name() -> None:
    out = shipping_for_source(dict(ORDER), 'lotteon')
    assert out['name'] == 'POIZONKR'
    assert out['address'] == '인천광역시 서해구 원석로 196'
    assert out['address_detail'] == '9층910호'


def test_converted_poizon_still_identified_and_matches_sheet_readback() -> None:
    out = shipping_for_source(dict(ORDER), 'lotteon')
    assert is_poizon_destination(out)
    key = road_key(out['address'])
    assert len(road_key_variants(key)) == 2  # 주소록 포이즌 줄 고르기(_select_lotteon_poizon)가 계속 돈다
    readback = {'name': 'POIZONKR', 'address': '인천광역시 서해구 원석로 196(원창동, 로지스허브) 9층910호'}
    assert shipping_matches(out, readback)
    assert address_districts(out['address']) & address_districts(readback['address'])


def test_new_road_form_order_is_kept_and_building_name_dropped() -> None:
    order = {
        'name': 'POIZON KR',
        'address': '인천광역시 서해구 원석로 196',
        'address_detail': '로지스허브 9층910호',
    }
    out = shipping_for_source(order, 'lotteon')
    assert out['address'] == '인천광역시 서해구 원석로 196'
    assert out['address_detail'] == '9층910호'


def test_customer_with_same_name_elsewhere_is_untouched() -> None:
    order = {'name': 'POIZON KR', 'address': '서울특별시 강남구 테헤란로 507', 'address_detail': '7층'}
    out = shipping_for_source(order, 'lotteon')
    assert out['address'] == '서울특별시 강남구 테헤란로 507'
    assert out['address_detail'] == '7층'


def test_other_customer_at_poizon_building_name_is_untouched() -> None:
    order = {'name': '홍길동', 'address': '인천광역시 서구 원창동', 'address_detail': '인천광역시 서구 원창동 488 로지스허브 9층910호'}
    out = shipping_for_source(order, 'lotteon')
    assert out['address_detail'].endswith('로지스허브 9층910호')
