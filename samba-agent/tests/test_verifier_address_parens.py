"""검증기 주소 열쇠 — 괄호 속 참고 글자를 겹괄호까지 통째로 지운다.

실기 2026-11-30 20261129061786: 삼바 상세주소가 '…101호 ((○○동 123-4))' 였다. 괄호 지우기가 첫 ')' 까지만 지워
')' 한 글자가 남았고, 롯데온에 맞게 들어간 상세주소('…101호')를 불일치(address_detail)로 봐 결제·기입 뒤 멈췄다.
"""

from samba_agent.agents.verifier import _detail_found, _identity_address_key


def test_nested_parens_are_dropped_whole():
    plain = _identity_address_key('한빛마을아파트단지 101호')
    assert _identity_address_key('한빛마을아파트단지 101호 ((가나동 123-4))') == plain
    assert _identity_address_key('한빛마을아파트단지 101호 (가나동 (상가))') == plain
    assert _identity_address_key('한빛마을아파트단지 101호 (((가나동)))') == plain


def test_unbalanced_paren_character_is_dropped():
    assert _identity_address_key('한빛아파트 101호 가나동)') == _identity_address_key('한빛아파트 101호 가나동')


def test_single_parens_work_as_before():
    assert _identity_address_key('판교로12번길 34 (삼평동)') == _identity_address_key('판교로12번길 34')


def test_detail_found_for_nested_paren_order():
    actual = '|'.join(
        _identity_address_key(x)
        for x in ('경기 성남시 분당구 판교로12번길 34 한빛마을아파트단지 101호', '')
    )
    want = _identity_address_key('한빛마을아파트단지 101호 ((가나동 123-4))')
    assert want
    assert _detail_found(actual, want, 'direct')
    # 호수가 다르면 여전히 다른 곳이다
    other = _identity_address_key('한빛마을아파트단지 102호 ((가나동 123-4))')
    assert not _detail_found(actual, other, 'direct')
