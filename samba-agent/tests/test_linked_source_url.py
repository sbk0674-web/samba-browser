from datetime import timedelta

import pytest

from samba_agent.queue import intake as intake_mod
from samba_agent.queue.db import JobQueue
from samba_agent.queue.intake import Intake
from samba_agent.wave.client import WaveOrder


@pytest.mark.parametrize('seller', ['번개장터', '당근마켓'])
def test_연결된_무신사_주소로_소싱처를_확인한다(seller):
    order = WaveOrder(order_number='105386510', seller=seller, source_site='',
                      source_url='https://www.musinsa.com/products/7773763',
                      product_name='코스 차콜 그레이 원피스 34')
    assert order.source_site == 'MUSINSA'
    assert not order.source_inferred
    assert order.source_url.endswith('/7773763')


def test_주소가_있지만_소싱처를_모르면_자동취소하지_않는다(tmp_path, monkeypatch):
    class Wave:
        def set_cancel_requested(self, *args):
            pytest.fail('원본 주소가 있는 주문을 매칭 실패만으로 취소했다')

    monkeypatch.setattr(intake_mod, 'UNLINKED_CANCEL_AFTER', timedelta(0))
    order = WaveOrder(id='ord_test', order_number='105386510', seller='번개장터',
                      source_url='https://example.com/product/1', product_name='상품')
    intake = Intake(Wave(), JobQueue(tmp_path / 'jobs.sqlite'), object(), lambda _: None,
                    lambda *_: True, days=7)
    assert not intake._cancel_unlinked(order)


def test_무신사_주소를_흉내낸_다른_도메인은_인정하지_않는다():
    order = WaveOrder(order_number='1', source_url='https://musinsa.com.evil.test/products/7773763',
                      product_name='상품 7773763')
    assert not order.source_site
