"""제조사 색상 이름은 실제 주문 상품번호·품번까지 확인된 경우에만 인정한다."""
from types import SimpleNamespace

import pytest

from samba_agent.agents.contracts import Assignment, OrderRef
from samba_agent.agents.verifier import VerifierAgent


def check(*, wanted='Ultimate 블랙 레드 XL', url='https://www.musinsa.com/products/6790724', **updates):
    ship = {'name': '시험수취인', 'address': '서울 중구 시험로 47', 'address_detail': '703호'}
    agent = object.__new__(VerifierAgent)
    agent._wave = SimpleNamespace(get_order=lambda *a, **k: SimpleNamespace(
        order_type='direct', shipping=SimpleNamespace(to_script_args=lambda: ship)))
    assignment = Assignment(order=OrderRef(order_no='COLOR-TEST', source='MUSINSA', seller='test',
        sku='shirt', option=wanted, product_url=url), allowed_tools=(), rules='', dry_run=False)
    source = {'selected': 'Black-XL', 'qty': 1, 'shipping': ship,
              'product_no': '6790724', 'product_name': '언더아머 HeatGear 엘리트6015382-011'}
    source.update(updates)
    return agent._identity_check(assignment, source)


def test_official_style_and_same_product_confirm_short_color_label():
    assert check() == ([], [])


@pytest.mark.parametrize('updates', [
    {'product_no': None}, {'product_no': '6790725'}, {'product_name': ''},
    {'product_name': '언더아머 6015382-008'}, {'product_name': '언더아머 6015382-0110'},
    {'selected': 'Black-LG'}, {'selected': 'White-XL'},
])
def test_incomplete_product_identity_wrong_size_or_color_stays_blocked(updates):
    assert 'option' in check(**updates)[0]


def test_other_wanted_color_or_other_source_does_not_get_alias():
    assert 'option' in check(wanted='Ultimate 블랙 블루 XL')[0]
    assert 'option' in check(url='https://other.example/products/6790724')[0]
    assert 'option' in check(url=None)[0]


def test_confirmed_color_never_bypasses_quantity():
    assert 'qty' in check(qty=2)[0]
