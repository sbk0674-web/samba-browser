"""렉스몬드 묶음 구매(김성준 2026-12-14) — 15만원 미만 대기 · 15만원 이상 묶음 구매 · 결제 뒤 배분 기록 · 접수기 재판정.

사고 재현: KT알파 20261213104169221:001(Rab 텍톤 후디 829571 SIZE 10)을 단독으로 사려다 배송비 4,000원 + 맞춤가 빠진
금액으로 마진 미달 자동 취소. 이제 단독으로 사지 않고 대기하며, 대기 중에는 취소·가격X 를 하지 않는다.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from samba_agent.agents.base import AgentFailure
from samba_agent.agents.buyer import BuyerAgent
from samba_agent.agents.contracts import AgentResult, Assignment, OrderRef
from samba_agent.agents.registry import Registry
from samba_agent.bridge.client import BridgeClient
from samba_agent.failures import FailReason
from samba_agent.ops import rexmonde_bundle as rb
from samba_agent.queue.db import JobQueue
from samba_agent.settings import DEFAULT_ROOT
from samba_agent.supervisor.graph import build_supervisor
from samba_agent.wave.client import WaveOrder, WaveOrderDetail

URL = 'http://127.0.0.1:47811'
TEKTON = 'https://www.rexmonde.com/products/view?no=829571'
KINETIC = 'https://www.rexmonde.com/products/view?no=900001'


@pytest.fixture(autouse=True)
def state_file(tmp_path, monkeypatch):
    monkeypatch.setattr(rb, 'now_ts', lambda: datetime(2026, 12, 21, 18, 1, tzinfo=rb.KST).timestamp())
    monkeypatch.setattr(rb, 'STATE_FILE', tmp_path / 'REXMONDE_BUNDLE.json')
    monkeypatch.setattr(rb, '_latest_pay_state', lambda order_no, wave_id: None)
    return tmp_path / 'REXMONDE_BUNDLE.json'


def row(i: int, url: str, option: str, *, qty: int = 1, sale: float = 120000, revenue: float = 106720, status: str = 'pending', **kw):
    return {
        'id': f'ord_{i}',
        'order_number': f'R{i}',
        'paid_at': datetime(2026, 12, 21, 16, tzinfo=rb.KST),
        'source_site': 'REXMONDE',
        'source_url': url,
        'product_name': f'Rab 상품 {i}',
        'product_option': option,
        'quantity': qty,
        'sale_price': sale,
        'revenue': revenue,
        'seller': 'KT알파',
        'status': status,
        **kw,
    }


class FakeWave:
    def __init__(self, rows: list[dict]) -> None:
        self.rows = {r['id']: dict(r) for r in rows}
        self.memos: list[tuple[str, str]] = []
        self.recorded: list[tuple[str, dict]] = []
        self.cancelled: list[str] = []
        self.fail_record: set[str] = set()

    def pending_orders(self, days: int = 7, limit: int = 100):
        return [WaveOrder.model_validate(r) for r in self.rows.values() if not r.get('sourcing_order_number')]

    def get_order(self, key: str, order_type=None, sourcing_order_number=None):
        return WaveOrderDetail.model_validate(self.rows[key])

    def add_memo(self, key: str, line: str) -> bool:
        self.memos.append((key, line))
        return True

    def set_cancel_requested(self, key, reason, flag=None):  # 대기 중에는 절대 불리면 안 된다
        self.cancelled.append(key)
        return True

    def record_sourcing(self, key: str, **kw):
        from samba_agent.wave.client import WaveError

        if key in self.fail_record:
            raise WaveError(FailReason.UNKNOWN, 'boom', status=500)
        self.recorded.append((key, kw))
        self.rows[key].update(sourcing_order_number=kw['sourcing_order_number'], cost=kw['cost'], shipping_fee=kw['shipping_fee'])
        return WaveOrder.model_validate(self.rows[key])

    def sourcing_account_id(self, site, username, raise_transient=False):
        return 'acc_rex'


@pytest.fixture()
def reg():
    return Registry.load(DEFAULT_ROOT)


# 상품 화면 가격(맞춤가·할인가) — 실기 829571 맞춤가 94,080 / 할인가 117,600
PRICES = {'829571': (94080, 117600), '900001': (80000, 100000)}


def price_read(prices: dict | None = None):
    table = prices or PRICES

    def run(args):
        out = []
        for ln in args['lines']:
            custom, sale = table.get(ln['sku'], (None, None))
            out.append({'key': ln['key'], 'product_no': ln['sku'], 'custom': custom, 'sale': sale})
        return {'ok': True, 'prices': out}

    return run


def make_buyer(reg, wave: FakeWave, scripts: dict) -> tuple[BuyerAgent, list]:
    scripts = {'rexmonde_price_read': price_read(), **scripts}
    spec = reg['buyer.rexmonde']
    ag = BuyerAgent(spec, BridgeClient(URL, 'a' * 64, allowed=spec.tools, busy_wait_s=0.0), lambda p, m: None)
    ag.wave_client = wave
    calls: list = []

    def json_tool(tool_name, **kw):
        args = json.loads(kw.get('args') or '{}')
        calls.append((kw.get('name'), args))
        key = kw.get('name') + (':' + args['mode'] if 'mode' in args else '')
        out = scripts[key]
        return out(args) if callable(out) else out

    ag.json_tool = json_tool  # type: ignore[method-assign]
    ag.tool = lambda name, **kw: ''  # type: ignore[method-assign]
    ag._candidate_accounts = lambda a: ['rexmode']  # type: ignore[method-assign]
    ag._login_as = lambda acc: None  # type: ignore[method-assign]
    ag._close_order_tabs = lambda acc: None  # type: ignore[method-assign]

    def set_shipping(a, snap, account):
        assert ag.order_type_of(a.order, snap) == 'kkadaegi'  # 묶음은 판매처와 상관없이 사무실
        ag._ship_key = '사무실열쇠'

    ag._set_shipping = set_shipping  # type: ignore[method-assign]
    ag.failure_shot = lambda a: (lambda reason: [])  # type: ignore[method-assign]
    return ag, calls


def assign(reg, wave: FakeWave, key: str) -> Assignment:
    spec = reg['buyer.rexmonde']
    order = wave.get_order(key).to_order_ref()
    return Assignment(order=order, allowed_tools=spec.tools, rules='', dry_run=True)


def form(items, total, ship=0, methods=('카카오페이', '네이버페이', '렉스몬드페이')):
    return {'ok': True, 'items': items, 'cnt': len(items), 'total': total, 'ship_fee': ship, 'methods': list(methods), 'order_tab': 'tab9'}


# ---------------------------------------------------------------------------
# A. 대기
# ---------------------------------------------------------------------------


def test_single_order_under_150k_waits_not_cancels(reg) -> None:
    """사고 건: 할인가 117,600원(맞춤가 94,080) 1건 — 할인가 합계 15만원 미만이라 결제·취소 없이 대기, 메모 한 번."""
    wave = FakeWave([row(1, TEKTON, 'SIZE 10', cost=94080)])
    ag, calls = make_buyer(reg, wave, {})
    r = ag(assign(reg, wave, 'ord_1'))
    assert r.status == 'needs_ai' and r.fail_reason is FailReason.REXMONDE_WAIT
    assert '맞춤가 합계 94,080' in r.reason and '150,000' in r.reason
    assert [n for n, _ in calls] == ['rexmonde_price_read']  # 가격만 읽고 장바구니는 안 건드림
    assert wave.memos == [('ord_1', rb.WAIT_MEMO)]
    assert wave.cancelled == []
    # 다시 판정해도 메모는 한 번만
    ag(assign(reg, wave, 'ord_1'))
    assert len(wave.memos) == 1


def test_unknown_price_reads_custom_price_then_waits(reg) -> None:
    wave = FakeWave([row(1, TEKTON, 'SIZE 10')])
    scripts = {'rexmonde_price_read': {'ok': True, 'prices': [{'key': 'ord_1', 'product_no': '829571', 'custom': 94080, 'sale': 117600}]}}
    ag, calls = make_buyer(reg, wave, scripts)
    r = ag(assign(reg, wave, 'ord_1'))
    assert r.fail_reason is FailReason.REXMONDE_WAIT
    assert rb.load()['prices']['829571']['custom'] == 94080
    # 맞춤가는 매 판정 때 새로 읽고 같은 날 묶음은 반복하지 않는다
    calls.clear()
    ag(assign(reg, wave, 'ord_1'))
    assert [n for n, _ in calls] == ['rexmonde_price_read']


def test_cancel_requested_order_is_excluded(reg) -> None:
    wave = FakeWave([row(1, TEKTON, 'SIZE 10', cost=94080), row(2, KINETIC, 'Black-L', cost=80000, status='cancel_requested')])
    ag, _ = make_buyer(reg, wave, {})
    r = ag(assign(reg, wave, 'ord_1'))
    assert r.fail_reason is FailReason.REXMONDE_WAIT and '1건' in r.reason


def test_graph_ends_waiting_not_needs_ai() -> None:
    reg = Registry.load(DEFAULT_ROOT)
    order = OrderRef(order_no='R1', source='REXMONDE', seller='KT알파', sku='x')

    def buyer(a):
        return AgentResult(status='needs_ai', reason='렉스몬드 묶음 대기 — x', fail_reason=FailReason.REXMONDE_WAIT)

    agents = {s.name: buyer for s in reg.of_kind('buyer')}
    out = build_supervisor(reg, agents).invoke({'order': order, 'options': {}, 'dry_run': True})
    assert out['outcome'] == 'waiting' and out['fail_reason'] is FailReason.REXMONDE_WAIT


# ---------------------------------------------------------------------------
# B. 묶음 구매
# ---------------------------------------------------------------------------

ITEMS = [
    {'name': '[Rab] 텍톤 후디 우먼', 'option': 'SIZE 10', 'qty': 1},
    {'name': '[Rab] 키네틱 재킷', 'option': 'Black-L', 'qty': 1},
]
LINES = [
    {'key': 'ord_1', 'ok': True, 'name': '[Rab] 텍톤 후디 우먼', 'label': 'SIZE 10', 'qty': 1},
    {'key': 'ord_2', 'ok': True, 'name': '[Rab] 키네틱 재킷', 'label': 'Black-L', 'qty': 1},
]


def basket(*, need_more=None, discount=43520, sale=217600, ship=0, total=None, went=None, **kw):
    """쇼핑백 판정 결과(rexmonde_basket_check) — 기본은 혜택 충족·주문서 열림."""
    ok = need_more is None and discount > 0 and ship == 0
    gone = ok if went is None else went
    return {
        'ok': True,
        'rows': 2,
        'need_more': need_more,
        'discount': discount,
        'sale': sale,
        'ship_fee': ship,
        'total': total if total is not None else sale - discount + ship,
        'went': gone,
        'order_tab': 'tab9' if gone else None,
        **kw,
    }


CART = {'ok': True, 'lines': LINES, 'in_basket': 2, 'basket_tab': 'tab8'}


def bundle_wave() -> FakeWave:
    return FakeWave(
        [
            row(1, TEKTON, 'SIZE 10', cost=94080),
            row(2, KINETIC, 'Black-L', cost=80000, sale=110000, revenue=98000, seller='포이즌'),
        ]
    )


def test_bundle_over_150k_prepares_one_payment_to_office(reg) -> None:
    wave = bundle_wave()
    scripts = {
        'rexmonde_bundle_cart:cart': CART,
        'rexmonde_basket_check': basket(),
        'rexmonde_bundle_cart:read': form(ITEMS, 174080),
    }
    ag, calls = make_buyer(reg, wave, scripts)
    r = ag(assign(reg, wave, 'ord_2'))
    assert r.status == 'ok', r.reason
    p = r.payload
    assert p['order_type'] == 'kkadaegi' and p['card'] == '렉스몬드페이' and p['paid'] == 174080
    # 배분: 합계가 결제액과 정확히 같다(끝전은 마지막 줄)
    plan = rb.plan_for('ord_2')
    assert plan is not None
    allocs = {m['wave_key']: m['alloc'] for m in plan['members']}
    assert sum(allocs.values()) == 174080
    assert allocs == {'ord_1': 94080, 'ord_2': 80000}
    assert p['cost'] == 80000
    want = [{'name': x['name'], 'option': x['label'], 'qty': 1} for x in LINES]
    assert sorted(rb.checkout_items(plan), key=lambda x: x['name']) == sorted(want, key=lambda x: x['name'])
    cart_args = next(a for n, a in calls if n == 'rexmonde_bundle_cart' and a.get('mode') == 'cart')
    assert sorted(ln['sku'] for ln in cart_args['lines']) == ['829571', '900001']
    assert wave.cancelled == []


def test_bundle_custom_price_missing_stops_and_alerts(reg) -> None:
    """맞춤가가 안 들어간 주문서(할인가 합계) — 결제하지 않고 대기 + 알림(fail-closed)."""
    wave = bundle_wave()
    scripts = {
        'rexmonde_bundle_cart:cart': CART,
        'rexmonde_basket_check': basket(),
        'rexmonde_bundle_cart:read': {**form(ITEMS, 205600), 'discount_text': '쿠폰 선택'},
    }
    ag, _ = make_buyer(reg, wave, scripts)
    r = ag(assign(reg, wave, 'ord_1'))
    assert r.fail_reason is FailReason.REXMONDE_WAIT and '맞춤가 미반영' in r.reason
    assert rb.plan_for('ord_1') is None
    alerts = rb.load()['alerts']
    assert any('맞춤가 미반영' in v['text'] for v in alerts.values())


def test_bundle_shipping_fee_stops(reg) -> None:
    wave = bundle_wave()
    scripts = {
        'rexmonde_bundle_cart:cart': CART,
        'rexmonde_basket_check': basket(),
        'rexmonde_bundle_cart:read': form(ITEMS, 174080, ship=4000),
    }
    ag, _ = make_buyer(reg, wave, scripts)
    r = ag(assign(reg, wave, 'ord_1'))
    assert r.fail_reason is FailReason.REXMONDE_WAIT and '무료배송' in r.reason


def test_bundle_margin_fail_keeps_waiting(reg) -> None:
    wave = FakeWave(
        [
            row(1, TEKTON, 'SIZE 10', cost=94080),
            row(2, KINETIC, 'Black-L', cost=80000, sale=80000, revenue=70000),
        ]
    )
    scripts = {
        'rexmonde_bundle_cart:cart': CART,
        'rexmonde_basket_check': basket(),
        'rexmonde_bundle_cart:read': form(ITEMS, 174080),
    }
    ag, _ = make_buyer(reg, wave, scripts)
    r = ag(assign(reg, wave, 'ord_1'))
    assert r.fail_reason is FailReason.REXMONDE_WAIT and '마진 미달' in r.reason and 'R2' in r.reason
    assert wave.cancelled == []


def test_bundle_form_mismatch_stops(reg) -> None:
    wave = bundle_wave()
    wrong = [ITEMS[0], {**ITEMS[1], 'qty': 2}]
    scripts = {'rexmonde_bundle_cart:cart': CART, 'rexmonde_basket_check': basket(), 'rexmonde_bundle_cart:read': form(wrong, 174080)}
    ag, _ = make_buyer(reg, wave, scripts)
    r = ag(assign(reg, wave, 'ord_1'))
    assert r.fail_reason is FailReason.REXMONDE_WAIT and '주문서 불일치' in r.reason


def test_threshold_uses_custom_price_after_discount(reg) -> None:
    """할인가 175,100원이라도 실제 매입가 140,080원이면 이월한다."""
    wave = FakeWave([row(1, TEKTON, 'SIZE 10'), row(2, KINETIC, 'Black-L')])
    scripts = {
        'rexmonde_price_read': price_read({'829571': (94080, 117600), '900001': (46000, 57500)}),
        'rexmonde_bundle_cart:cart': CART,
        'rexmonde_basket_check': basket(need_more=30000, discount=0, ship=4000),
        'rexmonde_bundle_cart:clear': {'ok': True},
    }
    ag, calls = make_buyer(reg, wave, scripts)
    r = ag(assign(reg, wave, 'ord_1'))
    assert ('rexmonde_bundle_cart', 'cart') not in [(n, a.get('mode')) for n, a in calls]
    assert r.fail_reason is FailReason.REXMONDE_WAIT


def test_basket_short_of_benefit_clears_and_waits_without_alert(reg) -> None:
    """실기 문구 "55,920원 이상의 상품 추가 시 회원 전용 할인" — 결제하지 않고 쇼핑백 비우고 계속 대기(취소·알림 없음)."""
    wave = bundle_wave()
    scripts = {
        'rexmonde_bundle_cart:cart': CART,
        'rexmonde_basket_check': basket(need_more=55920, discount=0, ship=4000),
        'rexmonde_bundle_cart:clear': {'ok': True, 'cleared': 2},
    }
    ag, calls = make_buyer(reg, wave, scripts)
    r = ag(assign(reg, wave, 'ord_1'))
    assert r.fail_reason is FailReason.REXMONDE_WAIT and '55,920' in r.reason
    modes = [a.get('mode') for n, a in calls if n == 'rexmonde_bundle_cart']
    assert modes == ['cart', 'clear']  # 주문서는 안 읽음
    check_args = next(a for n, a in calls if n == 'rexmonde_basket_check')
    assert check_args['tab'] == 'tab8' and check_args['go'] is True
    assert rb.load()['alerts'] == {} and rb.plan_for('ord_1') is None
    assert all('55,920' not in line for _, line in wave.memos)  # 모자란 금액은 메모에 남기지 않는다
    assert wave.cancelled == []


@pytest.mark.parametrize(
    'check',
    [
        basket(discount=0, went=False),  # 문구는 없는데 할인 0
        basket(ship=4000, went=False),  # 배송비 붙음
        {'ok': False, 'error': 'discount_not_applied', 'why': 'rows 2'},  # 즉시할인 '적용' 못 고름
        basket(went=False),  # 주문서로 못 감
    ],
)
def test_basket_unexpected_stops_with_alert(reg, check) -> None:
    wave = bundle_wave()
    scripts = {'rexmonde_bundle_cart:cart': CART, 'rexmonde_basket_check': check}
    ag, calls = make_buyer(reg, wave, scripts)
    r = ag(assign(reg, wave, 'ord_1'))
    assert r.fail_reason is FailReason.REXMONDE_WAIT and '묶음 결제 보류' in r.reason
    assert not any(a.get('mode') == 'read' for n, a in calls if n == 'rexmonde_bundle_cart')
    assert rb.load()['alerts'] and rb.plan_for('ord_1') is None


@pytest.mark.parametrize('cart', [{**CART, 'in_basket': 0}, {**CART, 'ok': False, 'error': 'basket_count', 'in_basket': 1}])
def test_basket_count_mismatch_waits_with_alert(reg, cart) -> None:
    """담을 줄 수와 실제 쇼핑백 줄 수가 다르면 결제하지 않고 대기 + 알림."""
    wave = bundle_wave()
    ag, calls = make_buyer(reg, wave, {'rexmonde_bundle_cart:cart': cart})
    r = ag(assign(reg, wave, 'ord_1'))
    assert r.fail_reason is FailReason.REXMONDE_WAIT and '쇼핑백 줄 수' in r.reason
    assert not any(n == 'rexmonde_basket_check' for n, _ in calls)
    assert rb.load()['alerts'] and rb.plan_for('ord_1') is None


def test_no_partial_batch_even_with_matching_basket_count(reg) -> None:
    """전체가 담기지 않으면 일부 주문으로 진행하지 않는다."""
    wave = FakeWave(
        [
            row(1, TEKTON, 'SIZE 10', cost=94080),
            row(2, KINETIC, 'Black-L', cost=80000, sale=110000, revenue=98000, seller='포이즌'),
            row(3, KINETIC, 'Black-XL', cost=50000),
        ]
    )
    cart = {
        **CART,
        'ok': False,
        'error': 'basket_count',
        'lines': [*LINES, {'key': 'ord_3', 'ok': False, 'why': 'sold out'}],
    }
    scripts = {
        'rexmonde_bundle_cart:cart': cart,
        'rexmonde_basket_check': basket(),
        'rexmonde_bundle_cart:read': form(ITEMS, 174080),
    }
    ag, _ = make_buyer(reg, wave, scripts)
    r = ag(assign(reg, wave, 'ord_1'))
    assert r.fail_reason is FailReason.REXMONDE_WAIT and '일부만' in r.reason
    assert rb.plan_for('ord_1') is None


def test_bundle_paid_total_under_150k_after_member_discount_waits(reg) -> None:
    """예상가는 기준을 넘었어도 최종 결제액이 미달이면 이월한다."""
    wave = FakeWave([row(1, TEKTON, 'SIZE 10'), row(2, KINETIC, 'Black-L', sale=60000, revenue=55000)])
    scripts = {
        'rexmonde_bundle_cart:cart': CART,
        'rexmonde_basket_check': basket(discount=31520, sale=157600),
        'rexmonde_bundle_cart:read': form(ITEMS, 126080),
    }
    ag, _ = make_buyer(reg, wave, scripts)
    r = ag(assign(reg, wave, 'ord_1'))
    assert r.fail_reason is FailReason.REXMONDE_WAIT and '할인 반영 후' in r.reason
    assert rb.plan_for('ord_1') is None


def test_custom_price_check_prefers_basket_discount() -> None:
    m = rb.Member(OrderRef(order_no='R1', wave_id='ord_1', source='REXMONDE', seller='x', sku='x'), None)
    # 예상 맞춤가를 몰라도 쇼핑백 실제 할인이 있으면 그것으로 판정
    assert rb.custom_price_check(94080, [m], {'sale': 117600, 'discount': 23520}) is None
    assert '쇼핑백 할인 반영가' in (rb.custom_price_check(117600, [m], {'sale': 117600, 'discount': 23520}) or '')
    # 쇼핑백 값이 없으면 예전 대조(맞춤가 미확인 → 막음)
    assert '맞춤가 미확인' in (rb.custom_price_check(94080, [m], None) or '')


def test_paid_previous_bundle_blocks_rebuy(reg, monkeypatch) -> None:
    """앞 묶음의 결제 시도가 결제됨/미해결이면 같은 주문을 다시 묶어 사지 않는다(중복 결제 방지)."""
    wave = bundle_wave()
    rb.save_plan('ord_1', {'trigger_order_no': 'R1', 'trigger_wave_id': 'ord_1', 'members': [{'wave_key': 'ord_1'}, {'wave_key': 'ord_2'}]})
    monkeypatch.setattr(rb, '_latest_pay_state', lambda order_no, wave_id: 'paid')
    ag, calls = make_buyer(reg, wave, {})
    r = ag(assign(reg, wave, 'ord_2'))
    assert r.fail_reason is FailReason.REXMONDE_WAIT and '재결제 금지' in r.reason
    assert calls == []


def test_unpaid_previous_plan_is_voided() -> None:
    rb.save_plan('ord_1', {'trigger_order_no': 'R1', 'members': [{'wave_key': 'ord_1'}]})
    m = rb.Member(OrderRef(order_no='R1', wave_id='ord_1', source='REXMONDE', seller='x', sku='x'), 1.0)
    assert rb.inflight_block([m]) is None
    assert rb.load()['plans']['ord_1']['state'] == 'void'


def test_allocate_exact_total_remainder_last() -> None:
    assert sum(rb.allocate(150001, [1, 1, 1])) == 150001
    assert rb.allocate(100, [1, 1, 1]) == [33, 33, 34]
    assert rb.allocate(0, []) == []


# ---------------------------------------------------------------------------
# C. 기록
# ---------------------------------------------------------------------------


class FakeRecorder:
    mark_status = True

    def __init__(self, wave):
        self._wave = wave
        self.marked: list[str] = []

    def _bought_account_id(self, a):
        return 'acc_rex'

    def _mark_waiting_ship(self, a, no):
        self.marked.append(a.order.wave_key)

    def _refresh_wave_listing(self, a):
        pass


def _plan_and_assignment(reg, wave):
    rb.save_plan(
        'ord_2',
        {
            'trigger_order_no': 'R2',
            'trigger_wave_id': 'ord_2',
            'total': 174080,
            'members': [
                {'wave_key': 'ord_1', 'order_no': 'R1', 'alloc': 94080, 'qty': 1},
                {'wave_key': 'ord_2', 'order_no': 'R2', 'alloc': 80000, 'qty': 1},
            ],
            'lines': [],
        },
    )
    a = assign(reg, wave, 'ord_2').model_copy(update={'handoff': {'account': 'rexmode', 'card': '카카오페이', 'paid': 174080.0}})
    return rb.plan_for('ord_2', max_age_s=None), a


def test_record_plan_writes_same_number_to_all(reg, monkeypatch) -> None:
    monkeypatch.setattr('samba_agent.ops.crosscheck.note_recorded', lambda *a, **k: None)
    wave = bundle_wave()
    plan, a = _plan_and_assignment(reg, wave)
    rec = FakeRecorder(wave)
    out = rb.record_plan(rec, a, {'source_order_no': 'RX123', 'account': 'rexmode'}, plan, '테스트')
    assert out.status == 'ok'
    assert [k for k, _ in wave.recorded] == ['ord_1', 'ord_2']
    assert {kw['sourcing_order_number'] for _, kw in wave.recorded} == {'RX123'}
    assert [kw['cost'] for _, kw in wave.recorded] == [94080, 80000]
    assert all(kw['order_type'] == 'kkadaegi' for _, kw in wave.recorded)
    # 까대기 배송비 규칙 그대로: KT알파 2,300 · 포이즌 0
    assert [kw['shipping_fee'] for _, kw in wave.recorded] == [2300.0, 0.0]
    assert rec.marked == ['ord_1', 'ord_2']
    assert rb.load()['plans']['ord_2']['state'] == 'recorded'


def test_record_plan_failure_stops_without_repay(reg, monkeypatch) -> None:
    monkeypatch.setattr('samba_agent.ops.crosscheck.note_recorded', lambda *a, **k: None)
    monkeypatch.setattr('samba_agent.agents.recorder.RECORD_RETRY_WAIT_S', 0)
    wave = bundle_wave()
    wave.fail_record.add('ord_1')
    plan, a = _plan_and_assignment(reg, wave)
    with pytest.raises(AgentFailure) as e:
        rb.record_plan(FakeRecorder(wave), a, {'source_order_no': 'RX123'}, plan, '테스트')
    assert e.value.fail_reason is FailReason.PAY_INTERRUPTED and '재결제 금지' in e.value.reason
    assert [k for k, _ in wave.recorded] == ['ord_2']  # 나머지는 적었다
    data = rb.load()
    assert data['plans']['ord_2']['state'] == 'record_failed'
    assert any('기록 실패' in v['text'] for v in data['alerts'].values())
    # 기록이 덜 된 묶음은 다음 판정에서 다시 사지 않는다
    m = rb.Member(OrderRef(order_no='R1', wave_id='ord_1', source='REXMONDE', seller='x', sku='x'), 1.0)
    assert '기록이 덜 됐다' in (rb.inflight_block([m]) or '')


# ---------------------------------------------------------------------------
# 접수기 — 18시 재판정 · 48시간 알림
# ---------------------------------------------------------------------------


def _waiting_job(tmp_path: Path, minutes_ago: float, created_hours_ago: float = 1):
    q = JobQueue(tmp_path / 'jobs.sqlite')
    job, _ = q.enqueue('R1', 'intake', {}, 'ts1', wave_id='ord_1')
    q.finish(job.id, 'waiting', error=rb.WAIT_ERROR)
    upd = (datetime.fromtimestamp(rb.now_ts(), UTC) - timedelta(minutes=minutes_ago)).isoformat(timespec='seconds')
    crt = (datetime.fromtimestamp(rb.now_ts(), UTC) - timedelta(hours=created_hours_ago)).isoformat(timespec='seconds')
    q._db.execute('UPDATE jobs SET updated_at=?, created_at=? WHERE id=?', (upd, crt, job.id))
    return q, q.get_by_id(job.id)


def test_intake_requeues_waiting_only_across_kst_cutoff(tmp_path) -> None:
    q, job = _waiting_job(tmp_path, 0.5)
    assert rb.intake_waiting(job, q, None) is True
    assert q.get_by_id(job.id).state == 'waiting'
    q, job = _waiting_job(tmp_path / 'b', 31) if (tmp_path / 'b').mkdir() is None else (None, None)
    rb.intake_waiting(job, q, None)
    assert q.get_by_id(job.id).state == 'queued'


def test_intake_alerts_once_after_48_hours(tmp_path) -> None:
    q, job = _waiting_job(tmp_path, 5, created_hours_ago=49)
    posted: list[str] = []
    rb.intake_waiting(job, q, posted.append)
    rb.intake_waiting(job, q, posted.append)
    assert len(posted) == 1 and '렉스몬드 묶음 대기' in posted[0] and 'R1' in posted[0]


def test_intake_class_routes_waiting_job(tmp_path, monkeypatch) -> None:
    """접수기 본체: waiting·rexmonde_wait 작업은 _already_queued 에서 rexmonde_bundle 로 넘긴다."""
    from samba_agent.queue import intake as intake_mod

    q, job = _waiting_job(tmp_path, 40)
    seen: list = []
    monkeypatch.setattr(rb, 'intake_waiting', lambda j, queue, post: seen.append(j.id) or True)
    it = intake_mod.Intake.__new__(intake_mod.Intake)
    it._queue = q
    it._post_new = lambda line: None
    assert it._requeue_safe_needs_ai(job) is True
    assert seen == [job.id]


def test_bundle_stops_when_rexmonde_pay_missing(reg) -> None:
    """[2026-12-16] 렉스몬드는 렉스몬드페이로 고정 — 주문서에 렉스몬드페이가 없으면 카카오페이로 대신 결제하지 않고 멈춘다."""
    wave = bundle_wave()
    scripts = {
        'rexmonde_bundle_cart:cart': CART,
        'rexmonde_basket_check': basket(),
        'rexmonde_bundle_cart:read': form(ITEMS, 174080, methods=('카카오페이', '네이버페이')),
    }
    ag, _calls = make_buyer(reg, wave, scripts)
    r = ag(assign(reg, wave, 'ord_2'))
    assert r.status != 'ok'
    assert '렉스몬드페이' not in str(r.payload.get('card') or '')
    assert 'site' in r.reason


def test_rexmonde_pay_is_site_password_provider() -> None:
    """[2026-12-16] 렉스몬드페이 = 사이트 결제 비밀번호(키마스터 site) — 견적·웹 키패드 모두 site 로 본다."""
    from samba_agent.agents.buyer import method_providers, source_of
    from samba_agent.agents.payer import _pay_provider, web_pay_provider

    assert method_providers('렉스몬드페이') == {'site'}
    assert web_pay_provider('렉스몬드페이') == 'site'
    assert _pay_provider('렉스몬드페이') is None  # 폰 결제 앱 아님 → 웹 결제창 경로
    assert source_of('rexmonde').pay_provider == 'site'


def test_unit_150k_is_immediate_and_does_not_pull_other_rows(reg, monkeypatch):
    monkeypatch.setattr(rb, 'now_ts', lambda: datetime(2026, 12, 21, 12, tzinfo=rb.KST).timestamp())
    wave = bundle_wave()
    ag, _ = make_buyer(reg, wave, {'rexmonde_price_read': price_read({'829571': (150000, 187500)})})
    monkeypatch.setattr(ag, '_rexmonde_bundle_buy', lambda a, members, account: [m.key for m in members])
    assert ag._rexmonde_bundle(assign(reg, wave, 'ord_1')) == ['ord_1']
    assert not rb.batch_marker(rb.cutoff(rb.now_ts())).exists()


def test_low_unit_high_quantity_waits_then_only_one_batch(reg, monkeypatch):
    t = datetime(2026, 12, 21, 18, tzinfo=rb.KST).timestamp()
    monkeypatch.setattr(rb, 'now_ts', lambda: t - 1)
    wave = FakeWave([row(1, TEKTON, 'SIZE 10', qty=2), row(2, KINETIC, 'L', paid_at=datetime.fromtimestamp(t+1, UTC))])
    ag, _ = make_buyer(reg, wave, {'rexmonde_price_read': price_read({'829571': (75000, 98000)})})
    monkeypatch.setattr(ag, '_rexmonde_bundle_buy', lambda a, members, account: [m.key for m in members])
    a = assign(reg, wave, 'ord_1')
    with pytest.raises(AgentFailure, match='18시'):
        ag._rexmonde_bundle(a)
    monkeypatch.setattr(rb, 'now_ts', lambda: t)
    assert ag._rexmonde_bundle(a) == ['ord_1']
    with pytest.raises(AgentFailure, match='오늘 묶음'):
        ag._rexmonde_bundle(a)


def test_rexmonde_carry_to_tomorrow_includes_new_rows(reg, monkeypatch):
    wave = FakeWave([row(1, TEKTON, 'SIZE 10')])
    ag, _ = make_buyer(reg, wave, {})
    a = assign(reg, wave, 'ord_1')
    with pytest.raises(AgentFailure, match='이월'):
        ag._rexmonde_bundle(a)
    tomorrow = rb.now_ts() + 86400
    monkeypatch.setattr(rb, 'now_ts', lambda: tomorrow)
    wave.rows['ord_2'] = row(2, KINETIC, 'L', paid_at=datetime.fromtimestamp(tomorrow-100, UTC))
    monkeypatch.setattr(ag, '_rexmonde_bundle_buy', lambda a, members, account: [m.key for m in members])
    assert ag._rexmonde_bundle(a) == ['ord_1', 'ord_2']


def test_old_waiter_outside_pending_window_rechecked(tmp_path):
    from samba_agent.queue.intake import Intake

    q, job = _waiting_job(tmp_path, 31)
    it = Intake.__new__(Intake)
    it._queue = q
    it._post_new = lambda line: None
    it._wave = FakeWave([row(1, TEKTON, 'SIZE 10', status='cancel_requested')])
    it._sources = {'REXMONDE'}
    it._poison_only = False
    it._wake_rexmonde_carryovers(set())
    assert q.get_by_id(job.id).state == 'waiting'
    it._wave.rows['ord_1']['status'] = 'pending'
    it._wake_rexmonde_carryovers(set())
    assert q.get_by_id(job.id).state == 'queued'
    q.finish(job.id, 'done')
    assert not q.wake_rexmonde(job)
    assert q.get_by_id(job.id).state == 'done'


def test_cancelled_stock_leaves_only_matching_unpaid_waiter(tmp_path):
    q, job = _waiting_job(tmp_path, 31)
    wave = FakeWave([row(1, TEKTON, 'SIZE 10', status='cancelling', action_tag='no_stock')])
    detail = wave.get_order(job.key)
    settle = JobQueue.settle_rexmonde_wait
    for change in ({'id': 'ord_wrong'}, {'order_number': 'R2'}, {'status': 'cancel_requested'},
                   {'action_tag': 'no_price'}, {'cost': 12000}, {'sourcing_order_number': 'existing'}):
        assert not settle(q.path, job.id, detail.model_copy(update=change))
    assert settle(q.path, job.id, detail)
    assert not settle(q.path, job.id, detail)
    assert q.get_by_id(job.id).state == 'cancelled'
    assert not q.wake_rexmonde(job)
    q2, job2 = _waiting_job(tmp_path / 'locked', 31)
    q2._db.execute("INSERT INTO pay_attempts (order_no,at) VALUES ('R1','now')")
    assert not settle(q2.path, job2.id, detail)
    assert q2.get_by_id(job2.id).state == 'waiting'


def test_local_skydive_target_cannot_fall_through_on_dry_run(reg, monkeypatch):
    wave = bundle_wave()
    ag, calls = make_buyer(reg, wave, {})
    monkeypatch.setenv('SAMBA_SKYDIVE_ENURI_ORDER','ord_1')
    result = ag._buy(assign(reg, wave, 'ord_1'))
    assert result.status == 'needs_ai' and 'Skydive' in result.reason
    assert not calls and not wave.recorded


def test_main_skydive_cannot_fall_through_without_single_order_override(reg, monkeypatch):
    from samba_agent.agents import skydive_enuri

    wave = bundle_wave()
    ag, calls = make_buyer(reg, wave, {})
    ag.skydive_required = True
    monkeypatch.delenv('SAMBA_SKYDIVE_ENURI_ORDER', raising=False)
    seen = []

    def review(buyer, assignment, model):
        seen.append(assignment.order.wave_id)
        return 'review-only'

    monkeypatch.setattr(skydive_enuri, 'review', review)
    a = assign(reg, wave, 'ord_1').model_copy(update={'dry_run': False})
    # 2026-12-22 사장님 지시: Skydive 방식으로만 주문한다 — 살 차례가 된 묶음은 Skydive 비교로만 넘어간다
    from samba_agent.agents import skydive_bundle

    ag._buy_without_skydive = lambda *_: pytest.fail('예전 구매 경로 금지')
    ag._rexmonde_bundle_buy = lambda *_: pytest.fail('Skydive 없이 묶음 구매 금지')
    bundles = []
    monkeypatch.setattr(skydive_bundle, 'buy_bundle', lambda buyer, a_, members, account: bundles.append([m.key for m in members]) or 'bundle')
    assert ag._buy(a) == 'bundle' and [sorted(b) for b in bundles] == [['ord_1', 'ord_2']] and not seen
    # 한 주문 지정 시험은 Skydive 만 — 기존 경로로 새지 않는다
    monkeypatch.setenv('SAMBA_SKYDIVE_ENURI_ORDER', 'ord_1')
    assert ag._buy(a) == 'review-only'
    monkeypatch.setenv('SAMBA_SKYDIVE_ENURI_ORDER', 'ord_wrong')
    assert ag._buy(a).status == 'needs_ai'
    assert seen == ['ord_1']
    assert {n for n, _ in calls} == {'rexmonde_price_read'} and not wave.recorded and not wave.cancelled


@pytest.mark.parametrize('case', ['ok', 'trigger_held', 'other_held', 'dear', 'other_account'])
def test_skydive_bundle_buys_only_when_every_order_is_approved(reg, monkeypatch, case):
    from contextlib import contextmanager

    from samba_agent.agents import skydive_bundle, skydive_enuri
    from samba_agent.agents.contracts import AgentResult

    wave = bundle_wave()
    for r in wave.rows.values():
        r['cost'] = None  # 안 산 주문은 원가 칸이 비어 있다(실기 2026-12-22)
    ag, calls = make_buyer(reg, wave, {
        'rexmonde_bundle_cart:cart': CART, 'rexmonde_basket_check': basket(), 'rexmonde_bundle_cart:read': form(ITEMS, 174080)})
    ag.skydive_required = True
    a = assign(reg, wave, 'ord_2').model_copy(update={'dry_run': False})
    compared, kept = [], []

    def review(buyer, one, model, *, trigger=None):
        key = one.order.wave_key
        compared.append(key)
        assert trigger.wave_key == 'ord_2' and model == ''
        if (case, key) in (('trigger_held', 'ord_2'), ('other_held', 'ord_1')):
            return AgentResult(status='needs_ai', reason='Skydive HOLD', fail_reason=FailReason.VERIFY_MISMATCH)
        seen = {'ord_1': 94080, 'ord_2': 80000}[key] - (1 if case == 'dear' else 0)
        return AgentResult(status='ok', reason='ok', payload={
            'account': 'second' if case == 'other_account' else 'rexmode', 'seen': seen, 'skydive_request_id': key[-1] * 32, 'skydive': {'id': key}})

    @contextmanager
    def lane(buyer, rid):
        assert rid == '2' * 32
        yield kept

    monkeypatch.setattr(skydive_enuri, 'review', review)
    monkeypatch.setattr(skydive_enuri, '_checkout_tabs', lane)
    carts = lambda: [n for n, _ in calls if n == 'rexmonde_bundle_cart']  # noqa: E731
    if case == 'ok':
        got = ag._buy(a)
        assert got.status == 'ok' and got.payload['skydive_request_id'] == '2' * 32 and got.payload['skydive_reviewed'] is True
        assert compared == ['ord_2', 'ord_1'] and kept == [got.payload['order_tab']]
        assert ag.skydive_choice[:4] == ('2' * 32, 'ord_2', 'rexmode', 174080) and ag.skydive_bundle == {'ord_1', 'ord_2'}
        # 결제 직전 — 묶음의 다른 주문이 그새 팔리거나 취소되면 결제하지 않는다
        skydive_bundle.check_members(ag, a.order, got.payload)
        with pytest.raises(ValueError):
            skydive_bundle.check_members(ag, a.order, got.payload)  # 승인은 한 번만 쓴다
        ag.skydive_bundle = frozenset({'ord_1', 'ord_2'})
        wave.rows['ord_1']['sourcing_order_number'] = '1342090623'
        with pytest.raises(ValueError):
            skydive_bundle.check_members(ag, a.order, got.payload)
        return
    if case in ('trigger_held', 'other_account'):
        got = ag._buy(a)
        assert got.status == 'needs_ai' and compared == ['ord_2'] and not carts()
    else:
        with pytest.raises(AgentFailure, match='150,000원' if case == 'other_held' else '비쌈'):
            ag._buy(a)
        assert bool(carts()) is (case == 'dear') and not kept
        posted = []
        rb.flush_alerts(posted.append)
        assert posted
    assert getattr(ag, 'skydive_choice', None) is None and not wave.cancelled and not wave.recorded


def test_main_skydive_keeps_small_bundle_waiting(reg, monkeypatch):
    """합계가 150,000원이 안 되면 '멈춤'으로 떨어지지 않고 다음 날로 넘어간다(2026-12-22 8906·8918)."""
    monkeypatch.delenv('SAMBA_SKYDIVE_ENURI_ORDER', raising=False)
    wave = FakeWave([row(1, TEKTON, 'SIZE 10')])
    ag, _ = make_buyer(reg, wave, {})
    ag.skydive_required = True
    with pytest.raises(AgentFailure, match='이월') as waited:
        ag._buy(assign(reg, wave, 'ord_1').model_copy(update={'dry_run': False}))
    assert waited.value.fail_reason is FailReason.REXMONDE_WAIT
