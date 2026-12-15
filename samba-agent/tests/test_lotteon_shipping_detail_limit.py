"""괄호 안내문 때문에 동·호수가 20자에서 잘리지 않아야 한다."""

import pytest
from test_lotteon_set_shipping_renamed_district import run_script

from samba_agent.agents.buyer import shipping_matches


def test_remove_parenthesized_hint_before_typing_full_room():
    args = {
        'name': '테스트',
        'address': '서울특별시 예시구 예시로 123 (예시동, 예시행복아파트) 101동1234호',
    }
    results = {
        '서울특별시 예시구 예시로 123': [
            '[12345] 서울특별시 예시구 예시로 123 도로명 서울특별시 예시구 예시로 123 (예시동, 예시행복아파트)'
        ]
    }
    out = run_script(args, results)
    assert [90, '101동1234호'] in out['typed']
    assert out['result']['address_detail'] == '101동1234호'


def test_refuse_long_essential_detail_instead_of_truncating_it():
    detail = '101동123456789012345678호'
    args = {'name': '테스트', 'address': '서울특별시 예시구 예시로 123', 'address_detail': detail}
    results = {
        '서울특별시 예시구 예시로 123': [
            '[12345] 서울특별시 예시구 예시로 123 도로명 서울특별시 예시구 예시로 123'
        ]
    }
    out = run_script(args, results)
    assert out['result'].get('error') == 'detail-long'
    assert not any(x[0] == 90 for x in out['typed'])


def test_parenthesized_delivery_location_must_not_be_dropped():
    args = {
        'name': '테스트',
        'address': '서울특별시 예시구 예시로 123',
        'address_detail': '(가동) 예시물류센터서쪽전용입구 101호',
    }
    results = {
        '서울특별시 예시구 예시로 123': [
            '[12345] 서울특별시 예시구 예시로 123 도로명 서울특별시 예시구 예시로 123'
        ]
    }
    out = run_script(args, results)
    assert out['result'].get('error') == 'detail-long'
    assert not any(x[0] == 90 for x in out['typed'])


def test_hint_components_present_in_official_result_without_parentheses():
    args = {
        'name': '테스트',
        'address': '경기도 예시시 예시구 예시로111번길 100',
        'address_detail': '101동 1001호 (예시동, 예시마을행복아파트)',
    }
    line = '[12345] 경기 예시시 예시구 예시동 500 예시마을행복아파트 도로명 경기 예시시 예시구 예시로111번길 100'
    out = run_script(args, {args['address']: [line]})
    assert out['result'].get('error') is None
    assert [90, '101동 1001호'] in out['typed']


@pytest.mark.parametrize('building', ['다른마을행복아파트', '마을행복아파트'])
def test_all_hint_components_must_be_in_official_result(building):
    args = {
        'name': '테스트',
        'address': '경기도 예시시 예시구 예시로111번길 100',
        'address_detail': f'101동 1001호 (예시동, {building})',
    }
    line = '[12345] 경기 예시시 예시구 예시동 500 예시마을행복아파트 도로명 경기 예시시 예시구 예시로111번길 100'
    out = run_script(args, {args['address']: [line]})
    assert out['result'].get('error') == 'detail-long'
    assert not any(x[0] == 90 for x in out['typed'])


def test_spaced_building_hint_matches_exact_official_building_token():
    args = {
        'name': '테스트',
        'address': '경기도 예시시 예시구 예시로 123',
        'address_detail': '(예시동, 예시 행복마을아파트) 101-1001',
    }
    line = '[12345] 경기 예시시 예시구 예시동 500 예시행복마을아파트 도로명 경기 예시시 예시구 예시로 123'
    out = run_script(args, {args['address']: [line]})
    assert out['result'].get('error') is None
    assert out['result']['address_detail'] == '101-1001'
    assert [90, '101-1001'] in out['typed']


def test_spaced_building_hint_cannot_match_only_an_official_building_suffix():
    args = {
        'name': '테스트',
        'address': '경기도 예시시 예시구 예시로 123',
        'address_detail': '(예시동, 행복 마을아파트) 101-1001',
    }
    line = '[12345] 경기 예시시 예시구 예시동 500 예시행복마을아파트 도로명 경기 예시시 예시구 예시로 123'
    out = run_script(args, {args['address']: [line]})
    assert out['result'].get('error') == 'detail-long'
    assert not any(x[0] == 90 for x in out['typed'])


def test_building_name_after_jibun_is_dropped_when_official_line_has_it():
    """주문 주소 끝 건물명 + 동·호수가 20자를 넘어도 공식 검색 줄에 그 건물명이 있으면 동·호수만 친다(2026-12-05 수원 망포동)."""
    args = {
        'name': '테스트',
        'address': '경기도 예시시 예시구 예시동 683 예시마을현대2차아이파크',
        'address_detail': '205동 102호',
    }
    line = (
        '[12345] 지번 경기 예시시 예시구 예시동 683 예시마을현대2차아이파크 '
        '도로명 경기 예시시 예시구 예시로 10 (예시동, 예시마을현대2차아이파크)'
    )
    out = run_script(args, {'경기도 예시시 예시구 예시동 683': [line]})
    assert out['result'].get('error') is None
    assert [90, '205동 102호'] in out['typed']


def test_building_name_is_kept_out_of_detail_only_when_official_line_has_it():
    args = {
        'name': '테스트',
        'address': '경기도 예시시 예시구 예시동 683 예시마을현대2차아이파크',
        'address_detail': '205동 102호',
    }
    line = '[12345] 지번 경기 예시시 예시구 예시동 683 도로명 경기 예시시 예시구 예시로 10'
    out = run_script(args, {'경기도 예시시 예시구 예시동 683': [line]})
    assert out['result'].get('error') == 'detail-long'
    assert not any(x[0] == 90 for x in out['typed'])


def test_jibun_hint_and_repeated_building_are_dropped():
    """괄호 참고항목의 지번('불로동 308')은 공식 줄 낱말로, 건물명은 괄호 밖 상세주소에 이미 있으면 뗀다.

    실기 2026-12-06 3486305926 2916005319: '월드아파트 101동1301호 (불로동 308, 월드아파트)' 32자 →
    '불로동 308' 을 한 낱말로 비교하고 건물명이 공식 줄에 없어 괄호를 못 떼 detail-long 으로 멈췄다.
    """
    args = {
        'name': '테스트',
        'address': '인천 서구 예시로 836',
        'address_detail': '예시아파트 101동1301호 (예시동 308, 예시아파트)',
    }
    line = '[23458] 인천 검단구 예시동 308 도로명 인천 검단구 예시로 836'
    out = run_script(args, {args['address']: [line]})
    assert out['result'].get('error') is None, out['result']
    assert [90, '예시아파트 101동1301호'] in out['typed']


def test_hint_building_absent_everywhere_still_blocks():
    """괄호 속 건물명이 공식 줄에도 괄호 밖에도 없으면 예전처럼 멈춘다(배송 정보를 버리지 않는다)."""
    args = {
        'name': '테스트',
        'address': '인천 서구 예시로 836',
        'address_detail': '예시아파트 101동1301호 (예시동 308, 다른건물)',
    }
    line = '[23458] 인천 검단구 예시동 308 도로명 인천 검단구 예시로 836'
    out = run_script(args, {args['address']: [line]})
    assert out['result'].get('error') == 'detail-long'
    assert not any(x[0] == 90 for x in out['typed'])


def test_prefer_search_line_that_contains_building_name_from_order():
    """같은 지번 줄이 둘이면(건물명만 다름) 주문의 건물명이 들어 있는 줄을 골라야 상세주소가 20자 안에 든다.

    실기 2026-12-07 762033167171603: 첫 줄 '…2673-8 양산2차e-편한세상' 과 둘째 줄 '…2673-8 양산2차e편한세상아파트' 가
    점수가 같아 첫 줄이 뽑혔고, 건물명이 안 겹쳐 '양산2차e편한세상아파트 113동1402호'(22자)가 detail-long 이 됐다.
    """
    args = {
        'name': '테스트',
        'address': '경상남도 양산시 물금읍 범어리 2673-8 양산2차e편한세상아파트',
        'address_detail': '113동1402호',
        'postal_code': '50605',
    }
    lines = [
        '[50605] 경남 양산시 물금읍 범어리 2673-8 양산2차e-편한세상 도로명 경남 양산시 물금읍 신주로 35(물금읍, 양산2차e-편한세상)',
        '[50605] 경남 양산시 물금읍 범어리 2673-8 양산2차e편한세상아파트 도로명 경남 양산시 물금읍 신주로 35-1(물금읍, 양산2차e-편한세상아파트)',
    ]
    out = run_script(args, {'경상남도 양산시 물금읍 범어리 2673-8': lines})
    assert out['result'].get('error') is None
    assert out['picked'] == lines[1]
    assert [90, '113동1402호'] in out['typed']


def test_empty_detail_gets_placeholder_so_lotteon_accepts_use_button():
    """단독주택처럼 상세주소가 비어 오면 롯데온이 '상세주소를 입력해 주세요'로 사용을 막는다 —
    빈 값 대신 '없음'을 넣는다(실기 2026-12-07 20261207B73031:1144251006 경북 봉화군 숲터길 35-9)."""
    args = {'name': '테스트', 'address': '경북 봉화군 숲터길 35-9', 'address_detail': ''}
    line = '[36267] 경북 봉화군 봉화읍 해저리 123 도로명 경북 봉화군 숲터길 35-9'
    out = run_script(args, {args['address']: [line]})
    assert out['result'].get('error') is None, out['result']
    assert [90, '없음'] in out['typed']
    assert [90, ''] not in out['typed']
    assert out['result']['zip'] == '36267'


def test_administrative_dong_with_digit_matches_legal_dong_in_official_line():
    """주문 괄호의 행정동(휘경2동)은 공식 줄에는 법정동(휘경동)으로 적힌다 — 같은 동으로 보고 괄호를 뗀다.

    실기 2026-12-10 3487020532: 상세주소 '동일하이빌102동401호 (휘경2동 365, 동일하이빌)' 가 32자라
    괄호가 안 떼져 detail-long 으로 멈췄다. 공식 줄의 건물명은 '휘경동일하이빌' 이라 주문의 '동일하이빌'
    은 줄에 없지만 앞쪽 상세주소에 이미 들어 있어 괄호를 떼도 정보가 남는다.
    """
    args = {
        'name': '테스트',
        'address': '서울 동대문구 장안벚꽃로5길 10',
        'address_detail': '동일하이빌102동401호 (휘경2동 365, 동일하이빌)',
    }
    line = (
        '[02513] 지번 서울 동대문구 휘경동 365 '
        '도로명 서울 동대문구 장안벚꽃로5길 10 (휘경동, 휘경동일하이빌)'
    )
    out = run_script(args, {args['address']: [line]})
    assert out['result'].get('error') is None, out['result']
    assert [90, '동일하이빌102동401호'] in out['typed']


GEOMDAN_ARGS = {'name': '테스트', 'address': '인천 검단구 이음6로 33', 'postal_code': ''}


def run_geomdan(detail, building):
    args = dict(GEOMDAN_ARGS, address_detail=detail)
    line = '[22745] 인천 서구 이음6로 33 ' + building + ' 도로명 인천 서구 이음6로 33 ' + building
    return run_script(args, {args['address']: [line]})


@pytest.mark.parametrize('building', ['검단신도시 푸르지오 더베뉴', '검단신도시푸르지오더베뉴'])
def test_strip_leading_building_name_already_in_search_result(building):
    out = run_geomdan('검단신도시 푸르지오 더베뉴 3215동 1201호', building)
    assert out['result'].get('error') is None, out['result']
    assert [90, '3215동 1201호'] in out['typed']
    assert out['result']['address_detail'] == '3215동 1201호'


def test_keep_leading_building_name_missing_from_search_result():
    out = run_geomdan('다른건물이름 예시타워 3215동 1201호', '검단신도시 푸르지오 더베뉴')
    assert out['result'].get('error') == 'detail-long'
    assert not any(x[0] == 90 for x in out['typed'])


def test_stop_at_unknown_word_and_still_long_stays_detail_long():
    out = run_geomdan('푸르지오 다른이름입니다만입니다 3215동 1201호', '검단신도시 푸르지오 더베뉴')
    assert out['result'].get('error') == 'detail-long'
    assert not any(x[0] == 90 for x in out['typed'])


def test_apartment_suffix_building_name_already_in_official_line_is_dropped():
    """주문 상세의 '진접센트레빌시티아파트' 는 공식 줄에 '진접센트레빌시티1단지' 로만 있어 통째로는 안 겹쳤고
    '진접센트레빌시티아파트 101동 1001호'(23자)가 detail-long 으로 멈췄다(실기 2026-12-11 3487277468 2917005604).
    '아파트'를 뗀 건물명이 공식 줄에 있으면 건물명은 떼고 동·호수만 넣는다."""
    args = {
        'name': '테스트',
        'address': '경기 남양주시 부평로 32 (부평리 764 진접센트레빌시티1단지)',
        'address_detail': '진접센트레빌시티아파트 101동 1001호',
    }
    line = (
        '[12022] 경기 남양주시 진접읍 부평리 764 진접센트레빌시티1단지 '
        '도로명 경기 남양주시 진접읍 부평로 32(진접읍, 진접센트레빌시티1단지)'
    )
    out = run_script(args, {'경기 남양주시 부평로 32': [line]})
    assert out['result'].get('error') is None, out['result']
    assert [90, '101동 1001호'] in out['typed']


def test_apartment_suffix_name_not_in_official_line_still_refused():
    """공식 줄에 건물명이 없으면 '아파트'를 떼도 근거가 없으니 그대로 detail-long 으로 멈춘다."""
    args = {
        'name': '테스트',
        'address': '경기 남양주시 부평로 32',
        'address_detail': '엉뚱한건물이름아파트 101동 1001호',
    }
    line = '[12022] 경기 남양주시 진접읍 부평리 764 진접센트레빌시티1단지 도로명 경기 남양주시 진접읍 부평로 32(진접읍, 진접센트레빌시티1단지)'
    out = run_script(args, {'경기 남양주시 부평로 32': [line]})
    assert out['result'].get('error') == 'detail-long'
    assert not any(x[0] == 90 for x in out['typed'])


def test_trailing_building_name_already_in_official_line_is_dropped():
    """동·호수 뒤에 건물명을 괄호 밖·안에 두 번 적은 주문 — 괄호를 떼도 22자라 detail-long 이었다.

    실기 2026-12-13 764317045374984: '…동…호 ○○테크노벨리 ○○○○○ ( ○○○○○ ○○테크노밸리 )'.
    뒤쪽 건물명이 공식 검색 줄에 있으면(벨리=밸리) 떼고 동·호수만 넣는다.
    """
    args = {
        'name': '테스트',
        'address': '충청남도 예시시 예시면 예시3로 57-30',
        'address_detail': '105동804호 예시테크노벨리 고운예시마을 ( 고운예시마을 예시테크노밸리 )',
        'postal_code': '31931',
    }
    line = (
        '[31931] 충남 예시시 예시면 예시리 1089 고운예시마을예시테크노밸리 '
        '도로명 충남 예시시 예시면 예시3로 57-30(예시면, 고운예시마을예시테크노밸리)'
    )
    out = run_script(args, {args['address']: [line]})
    assert out['result'].get('error') is None, out['result']
    assert [90, '105동804호'] in out['typed']
    assert out['result']['address_detail'] == '105동804호'
    assert shipping_matches(args, out['result'])


def test_trailing_word_missing_from_official_line_is_never_dropped():
    args = {
        'name': '테스트',
        'address': '서울특별시 예시구 예시로 123',
        'address_detail': '101동 1001호 지하주차장입구 무인택배함',
    }
    line = '[12345] 서울특별시 예시구 예시로 123 도로명 서울특별시 예시구 예시로 123 (예시동, 예시행복마을)'
    out = run_script(args, {args['address']: [line]})
    assert out['result'].get('error') == 'detail-long'
    assert not any(x[0] == 90 for x in out['typed'])


def test_road_address_glued_in_front_of_detail_is_dropped_when_official_line_has_it():
    """주문 상세주소 앞에 도로명 주소가 공백 없이 붙어 와도 공식 줄에 그 도로명이 있으면 떼고 동·호수만 넣는다.

    실기 2026-12-16 765292611239948: 주소 '광주광역시 북구 문흥동 787-6 우성아파트', 상세 '광주광역시북구호동로99
    우성102동1105호'(24자) 가 detail-long 으로 멈췄다. 검색 두 줄(호동로 99·호동로 101) 중 상세의 도로명과
    같은 줄을 골라야 한다.
    """
    args = {
        'name': '테스트',
        'address': '광주광역시 예시구 예시동 787-6 예시아파트',
        'address_detail': '광주광역시예시구예시로99 예시102동1105호',
        'postal_code': '61175',
    }
    lines = [
        '[61175] 광주 예시구 예시동 787-6 예시아파트 도로명 광주 예시구 예시로 101(예시동, 예시아파트)',
        '[61175] 광주 예시구 예시동 787-6 예시아파트 도로명 광주 예시구 예시로 99(예시동, 예시아파트)',
    ]
    out = run_script(args, {'광주광역시 예시구 예시동 787-6': lines})
    assert out['result'].get('error') is None, out['result']
    assert out['picked'] == lines[1]
    assert [90, '예시102동1105호'] in out['typed']
    assert out['result']['address_detail'] == '예시102동1105호'
    assert shipping_matches(args, out['result'])


def test_road_address_glued_in_front_of_detail_not_in_official_line_still_refused():
    args = {
        'name': '테스트',
        'address': '광주광역시 예시구 예시동 787-6 예시아파트',
        'address_detail': '광주광역시예시구다른로77 예시102동1105호',
        'postal_code': '61175',
    }
    line = '[61175] 광주 예시구 예시동 787-6 예시아파트 도로명 광주 예시구 예시로 99(예시동, 예시아파트)'
    out = run_script(args, {'광주광역시 예시구 예시동 787-6': [line]})
    assert out['result'].get('error') == 'detail-long'
    assert not any(x[0] == 90 for x in out['typed'])
