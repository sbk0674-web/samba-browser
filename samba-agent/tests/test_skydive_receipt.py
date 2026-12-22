"""실제 결제·고객정보·운영 원장 없이 영수증 조회부터 기록까지 통과시킨다."""

import json
from types import SimpleNamespace as NS

import pytest

from samba_agent.agents import recorder, skydive_receipt
from samba_agent.agents.base import AgentFailure
from samba_agent.agents.contracts import Assignment, OrderRef
from samba_agent.agents.verifier import VerifierAgent
from samba_agent.ops import crosscheck
from samba_agent.queue import pay_guard

NUMBER = '202601010101010001'
REVIEW = 'a' * 32
OTHER = '202601010101010002'
PRODUCT = 'https://www.musinsa.com/products/1234'
URL = skydive_receipt.DETAIL + NUMBER
PAGE = f"""URL: {URL}
[1] link "sample" href={PRODUCT}
PAGE TEXT: 주문번호 {NUMBER} 예시수령인 가상로 11 시험동 302호
주문 상품 1개 결제 완료 sample BLUE M / 1개 42,000원 결제 정보 무신사머니 결제 금액 42,000원"""


class Reader:
    _url = 'http://127.0.0.1'

    def __init__(self):
        self.pages = [PAGE]
        self.rows = []
        self.opens = 0

    def supports_lanes(self):
        return True

    def with_lane(self, lane):
        self.lane = lane
        return self

    def call(self, name, **args):
        if name == 'new_tab':
            assert args == {'url': URL, 'profile': 'first'}
            self.opens += 1
            self.rows.append({**args, 'active': True, 'id': 'abcdefgh', 'kind': 'tab'})
            return NS(result='opened tab abcdefgh')
        if name == 'list_tabs':
            return NS(result=json.dumps(self.rows))
        if name == 'get_page':
            return NS(result=self.pages.pop(0) if len(self.pages) > 1 else self.pages[0])
        if name in ('switch_tab', 'close_tab'):
            assert args['id'] == 'abcdefgh'
            if name == 'close_tab':
                self.rows.clear()
            return NS(result='ok')
        pytest.fail(name)


@pytest.fixture()
def purchase(tmp_path, monkeypatch):
    monkeypatch.setattr(pay_guard, 'DEFAULT_DB', tmp_path / 'orders.sqlite')
    monkeypatch.setattr(skydive_receipt.time, 'sleep', lambda _: None)
    order = OrderRef(order_no='A', wave_id='row', source='MUSINSA', seller='test', sku='sample',
                     qty=1, option='BLUE M', order_type='direct', product_url=PRODUCT)
    handoff = {'skydive_reviewed': True, 'skydive_request_id': REVIEW, 'buy_source': 'MUSINSA', 'account': 'first',
               'source_order_no': NUMBER, 'paid': 42000, 'product_no': '1234', 'selected': 'BLUE M',
               'card': '무신사머니', 'order_type': 'direct', 'cost': 42000}
    assignment = Assignment(order=order, allowed_tools=(), rules='', dry_run=False, handoff=handoff,
                            expected={'source_order_no': NUMBER, 'real_price': 42000,
                                      'shipping_fee': 0, 'order_type': 'direct'})
    attempt = pay_guard.record_attempt('A', 'row', account='first', amount=42000, product='sample',
                                       option='BLUE M', source='MUSINSA', require_new=True, review_id=REVIEW)
    current = NS(to_order_ref=lambda: order, order_type='direct', sourcing_order_number=None, cost=0,
                 sourcing_account_id=None, shipping_fee=0, source_inferred=False, status='pending',
                 shipping=NS(to_script_args=lambda: {
                     'name': '예시수령인', 'address': '가상로 11', 'address_detail': '시험동 302호',
                 }))
    writes = []

    def put(key, **kw):
        assert key == 'row' and kw['replace'] is False
        writes.append(key)
        current.sourcing_order_number = kw['sourcing_order_number']
        current.sourcing_account_id = kw['sourcing_account_id']
        current.cost = kw['cost']

    wave = NS(get_order=lambda *args, **kw: current, sourcing_account_id=lambda *args, **kw: 'acct-id',
              record_sourcing=put)
    agent = object.__new__(recorder.RecorderAgent)
    agent.skydive_required = True
    agent.receipt_reader = Reader()
    agent.receipt_verifier = object.__new__(VerifierAgent)
    agent.receipt_verifier.set_wave(wave)
    agent.set_wave(wave)
    agent._estimate_gap = None
    agent.step = lambda *_: None
    agent.note = lambda *_: None
    agent.mark_status = False
    agent.decide_once = lambda *_: pytest.fail('판단 재호출')
    agent.script_json = lambda *args, **kw: {
        'source_order_no': NUMBER, 'paid': 42000, 'product_no': '1234', 'qty': 1, 'selected': 'BLUE M',
        'card': '무신사머니', 'status': '결제 완료', 'shipping_text': '예시수령인 가상로 11 시험동 302호',
    }
    monkeypatch.setattr(crosscheck, '_default', crosscheck.Ledger(tmp_path / 'ledger.sqlite'))
    monkeypatch.setattr(recorder, 'note_recorded', lambda *args, **kw: pytest.fail('legacy ledger'))
    return agent, assignment, current, writes, attempt


def test_record_checked_receipt_without_rewriting(purchase):
    agent, a, row, writes, attempt = purchase
    pay_guard.resolve(attempt, 'paid', source_order_no=NUMBER, expected_order=('A', 'row'), review_id=REVIEW)
    assert agent._record(a).status == 'ok'
    before = crosscheck._default.recent()
    assert len(before) == 1 and before[0].wave_id == 'row' and before[0].source_order_no == NUMBER
    assert before[0].account == 'first' and before[0].cost == 42000
    assert agent._record(a).status == 'ok'
    assert crosscheck._default.recent() == before
    assert row.sourcing_account_id == 'acct-id' and row.cost == 42000
    assert writes == ['row'] and not agent.receipt_reader.rows


@pytest.mark.parametrize('fault', ['account', 'site_receipt', 'price', 'wave', 'missing'])
def test_ledger_conflict_before_wave_write(purchase, fault):
    agent, a, _, writes, attempt = purchase
    pay_guard.resolve(attempt, 'paid', source_order_no=NUMBER, expected_order=('A', 'row'), review_id=REVIEW)
    ledger = crosscheck._default
    if fault == 'missing':
        pay_guard.DEFAULT_DB.with_name('ledger.sqlite').unlink()
    else:
        ledger.put('B' if fault == 'site_receipt' else 'A', NUMBER, 44000 if fault == 'price' else 42000,
                   account='second' if fault == 'account' else 'first', site='MUSINSA',
                   wave_id='other' if fault in ('site_receipt', 'wave') else 'row')
        before = ledger.recent()
    with pytest.raises(AgentFailure):
        agent._record(a)
    assert not writes
    if fault == 'missing':
        assert not pay_guard.DEFAULT_DB.with_name('ledger.sqlite').exists()
    else:
        assert ledger.recent() == before


def test_ledger_failure_after_wave_write_stops_fulfilment_and_does_not_resubmit(purchase):
    agent, a, _, writes, attempt = purchase
    pay_guard.resolve(attempt, 'paid', source_order_no=NUMBER, expected_order=('A', 'row'), review_id=REVIEW)
    ledger = crosscheck._default
    with ledger._open() as db:
        db.execute("CREATE TRIGGER deny BEFORE INSERT ON ledger BEGIN SELECT RAISE(ABORT, 'offline error'); END")
    agent.mark_status = True
    agent._mark_waiting_ship = lambda *_: pytest.fail('unverified ledger')
    with pytest.raises(AgentFailure):
        agent._record(a)
    assert writes == ['row'] and not ledger.recent()
    with pytest.raises(RuntimeError):
        pay_guard.record_attempt('A', 'row', require_new=True)
    with ledger._open() as db:
        db.execute('DROP TRIGGER deny')
    agent.mark_status = False
    assert agent._record(a).status == 'ok'
    assert writes == ['row'] and len(ledger.recent()) == 1


@pytest.mark.parametrize('bad', [
    PAGE.replace(NUMBER, OTHER, 1), PAGE.replace('번호 ' + NUMBER, '번호 ' + OTHER),
    PAGE.replace('주문번호', '비고'), PAGE.replace('1234', '2345'), PAGE.replace('M /', 'S /'),
    PAGE.replace('1개 42', '2개 42'), PAGE.replace('302호', '303호'), PAGE.replace('예시수령인', '다른이름'),
    PAGE.replace('금액 42', '금액 45'), PAGE.replace('결제 완료', '취소 완료'), PAGE.replace('무신사머니', '다른수단'),
    f'URL: {URL}\nPAGE TEXT: 주문번호 {OTHER} 로딩 중', 'PAGE TEXT: 확인 불가',
])
def test_conflicts_never_replaced_by_later_valid_detail(purchase, bad):
    agent, a, _, writes, attempt = purchase
    pay_guard.resolve(attempt, 'paid', source_order_no=NUMBER, expected_order=('A', 'row'), review_id=REVIEW)
    agent.receipt_reader.pages = [bad, PAGE]
    with pytest.raises(AgentFailure):
        agent._record(a)
    assert not writes and not agent.receipt_reader.rows and agent.receipt_reader.pages == [PAGE]
    with pytest.raises(RuntimeError):
        pay_guard.record_attempt('A', 'row', require_new=True)


@pytest.mark.parametrize('fault', ['attempted', 'other_account', 'other_amount', 'missing_number',
                                    'no_wave_account', 'wave_conflict', 'partial_readback', 'no_detail', 'wrong_review',
                                    'removed_review', 'cancelled'])
def test_record_failures_do_not_trigger_payment(purchase, fault):
    agent, a, row, writes, attempt = purchase
    if fault != 'attempted':
        pay_guard.resolve(attempt, 'paid', source_order_no=NUMBER, expected_order=('A', 'row'), review_id=REVIEW)
    if fault == 'wrong_review':
        a.handoff['skydive_request_id'] = 'b' * 32
    if fault == 'removed_review':
        del a.handoff['skydive_request_id']
        del a.handoff['skydive_reviewed']
    if fault == 'cancelled':
        row.status = 'cancelled'
    if fault == 'other_account':
        a.handoff['account'] = 'second'
    if fault == 'other_amount':
        a.handoff['paid'] = 40000
    if fault == 'missing_number':
        a.expected.pop('source_order_no')
    if fault == 'no_wave_account':
        agent._wave.sourcing_account_id = lambda *args, **kw: None
    if fault == 'wave_conflict':
        row.sourcing_order_number = OTHER
    if fault == 'partial_readback':
        agent._wave.record_sourcing = lambda *args, **kw: writes.append('partial')
    if fault == 'no_detail':
        agent.script_json = lambda *args, **kw: {}
    with pytest.raises(AgentFailure):
        agent._record(a)
    assert writes == (['partial'] if fault == 'partial_readback' else [])
    with pytest.raises(RuntimeError):
        pay_guard.record_attempt('A', 'row', require_new=True)


def test_request_is_consumed_even_if_payment_released(purchase):
    _, _, _, _, attempt = purchase
    for review in (None, 'b' * 32):
        with pytest.raises(RuntimeError):
            pay_guard.resolve(attempt, 'paid', source_order_no=NUMBER, expected_order=('A', 'row'), review_id=review)
    with pytest.raises(RuntimeError):
        pay_guard.resolve(attempt, 'unpaid_confirmed', automatic=True, expected_order=('A', 'row'))
    assert pay_guard.unresolved('A', 'row')['source_order_no'] is None
    pay_guard.resolve(attempt, 'unpaid_confirmed', expected_order=('A', 'row'),
                      confirmed_unpaid=True, note='시험 미결제 직접 확인')
    for number in ('A', 'B'):
        with pytest.raises(RuntimeError):
            pay_guard.record_attempt(number, 'row2', require_new=True, review_id=REVIEW)
