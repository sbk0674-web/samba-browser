"""SSG 직배: 가려진 받는 분('김*수')은 'ㅇ' 으로 입력돼 주문 상세에도 'ㅇ' 로 보인다(실기 2026-12-08 20261207046804)."""

from types import SimpleNamespace

from samba_agent.agents.contracts import Assignment, OrderRef
from samba_agent.agents.verifier import VerifierAgent

ADDR = '경기도 시험시 시험로 47'
DETAIL = '401동 703호'


def check(name, shown_name):
    shipping = {'name': name, 'address': ADDR, 'address_detail': DETAIL}
    verifier = object.__new__(VerifierAgent)
    verifier._wave = SimpleNamespace(
        get_order=lambda *a, **kw: SimpleNamespace(
            order_type='direct', shipping=SimpleNamespace(to_script_args=lambda: shipping)
        )
    )
    a = Assignment(
        order=OrderRef(order_no='SSGM1', source='SSG', seller='test', sku='T', option='235'),
        allowed_tools=(),
        rules='',
        dry_run=False,
    )
    source = {
        'option': '235',
        'qty': 1,
        'shipping_text': f'받으시는 분 성함 {shown_name} 휴대폰 010-1234-5678 배송지 {ADDR} {DETAIL}',
    }
    return verifier._identity_check(a, source)


def test_가려진_이름은_ㅇ으로_보여도_같은_사람이다():
    assert check('김*수', '김ㅇ수') == ([], [])
    assert check('홍길동', '홍길동') == ([], [])


def test_다른_이름이면_여전히_미확인이다():
    _bad, missing = check('김*수', '박ㅇ수')
    assert 'recipient' in missing
