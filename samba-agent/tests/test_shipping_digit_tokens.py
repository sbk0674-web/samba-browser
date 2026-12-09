from samba_agent.agents.buyer import shipping_matches

# 실기 2026-12-09 롯데온 202612057DCC94 — 주문 주소는 도로명까지만, 건물번호는 상세주소 앞('19, 304-1405 (…)')에 있다.
# 사이트는 건물번호를 주소 줄에 붙이고 동호수를 상세 칸에 나눠 되읽으며 주소 줄은 글자 수 제한으로 잘린다.
EXPECTED = {
  'name': '홍길동',
  'address': '경기도 용인시 수지구 만현로67번길',
  'address_detail': '19, 304-1405 (상현동, 만현마을성원상떼빌아파트)',
  'postal_code': '',
}


def test_building_number_split_from_detail_matches() -> None:
  applied = {
    'name': '홍길동',
    'address': '경기 용인시 수지구 만현로67번길 19(상현동,만현마을성원상떼빌아',
    'address_detail': '304-1405',
    'zip': '16928',
  }
  assert shipping_matches(EXPECTED, applied)


def test_missing_unit_number_still_fails() -> None:
  applied = {
    'name': '홍길동',
    'address': '경기 용인시 수지구 만현로67번길 19(상현동,만현마을성원상떼빌아',
    'address_detail': '',
    'zip': '16928',
  }
  assert not shipping_matches(EXPECTED, applied)


def test_other_unit_number_fails() -> None:
  applied = {
    'name': '홍길동',
    'address': '경기 용인시 수지구 만현로67번길 19(상현동,만현마을성원상떼빌아',
    'address_detail': '304-1406',
    'zip': '16928',
  }
  assert not shipping_matches(EXPECTED, applied)
