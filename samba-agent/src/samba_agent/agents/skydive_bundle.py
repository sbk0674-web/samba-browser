"""렉스몬드 묶음 구매를 Skydive 비교에 잇는다.

묶음 규칙(개당 150,000원 이상 즉시, 미만은 18시 합계 150,000원, 사무실 까대기)은 ops/rexmonde_bundle 과 구매 에이전트가 맡는다.
여기서는 묶음에 든 주문을 하나씩 비교하고, 렉스몬드가 가장 싸다고 확인된 주문만 한 주문서에 담아 결제로 넘긴다.
"""

import logging
import math
import time

from samba_agent.agents import skydive_enuri as enuri
from samba_agent.agents.contracts import AgentResult, FailReason
from samba_agent.agents.skydive_sellers import seller_of
from samba_agent.queue import pay_guard

_log = logging.getLogger(__name__)
_require = enuri._require


def buy_bundle(buyer, a, members, account):
    """살 차례가 된 묶음 — 지금 작업 주문을 먼저 비교하고, 통과한 주문만 모아 결제 직전 주문서까지 만든다."""
    from samba_agent.ops import rexmonde_bundle as rb

    me = a.order.wave_key
    seen, held, rid, verified = {}, [], None, None
    for m in sorted(members, key=lambda x: x.key != me):
        one = a if m.key == me else a.model_copy(update={'order': m.order})
        try:
            got = enuri.review(buyer, one, '', trigger=a.order)
        except enuri.SkydiveNotApplicable as exc:
            got = AgentResult(status='needs_ai', reason=str(exc), fail_reason=FailReason.VERIFY_MISMATCH)
        if got.status == 'ok' and got.payload['account'] == account:
            seen[m.key] = got.payload['seen']
            if m.key == me:
                rid, verified = got.payload['skydive_request_id'], got.payload['skydive']
            continue
        why = got.reason if got.status != 'ok' else '비교에서 고른 계정이 묶음 구매 계정과 다름'
        if m.key == me:
            return got.model_copy(update={'status': 'needs_ai', 'fail_reason': FailReason.VERIFY_MISMATCH, 'reason': why})
        held.append(m)
        rb.queue_alert(f'skydive_held:{m.key}', f'렉스몬드 묶음에서 뺌(직접 확인 필요) — {m.order.order_no}: {why}'[:600])
    left = [m for m in members if m.key in seen]
    total = rb.estimate_total(left)
    if total < rb.FREE_SHIP_MIN:
        # 비교는 주문마다 한 번뿐이라 이 주문들은 내일 다시 비교하지 못한다 — 사람이 바로 알게 한다
        rb.queue_alert(
            'skydive_short:' + ','.join(sorted(seen)),
            f'렉스몬드 {len(held):,}건이 빠져 합계 {total:,.0f}원 < 150,000원 — 비교를 마친 주문도 직접 확인 필요: '
            + ', '.join(m.order.order_no for m in left),
        )
        raise rb.wait_failure(f'비교 뒤 남은 {len(left):,}건 {total:,.0f}원 < 150,000원 — 결제하지 않음')
    with enuri._checkout_tabs(buyer, rid) as keep:
        prepared = buyer._rexmonde_bundle_buy(a, left, account)
        fields = dict(prepared.payload)
        seller = seller_of('REXMONDE')
        plan = rb.plan_for(me)
        paid = fields.get('paid')
        _require(prepared.status == 'ok' and plan and type(paid) in (int, float) and math.isfinite(paid))
        _require(float(paid).is_integer() and paid == plan['total'] and fields['account'] == account)
        _require(fields.get('order_type') == 'kkadaegi' and fields.get('shipping_set') is True and fields.get('ship_key'))
        _require(str(fields.get('product_no')) == seller.product(a.order.product_url))
        rows = {r['wave_key']: r for r in plan['members']}
        _require(set(rows) == set(seen))
        dear = [r['order_no'] for k, r in rows.items() if r['alloc'] > seen[k]]
        if dear:
            raise buyer._rexmonde_bundle_stop(
                'skydive_price:' + ','.join(sorted(dear)), f'주문서 값이 Skydive 가 본 값보다 비쌈({", ".join(dear)})', left)
        keep.append(fields['order_tab'])
    fields['paid'] = int(paid)
    prepared = prepared.model_copy(update={'payload': fields})
    buyer.skydive_choice = (rid, me, account, int(paid), int(time.time()) + seller.prepare_s)
    buyer.skydive_prepared = prepared.model_copy(deep=True)
    buyer.skydive_order = a.order.model_copy(deep=True)
    buyer.skydive_bundle = frozenset(rows)
    return prepared.model_copy(update={
        'payload': dict(fields, skydive_reviewed=True, skydive_request_id=rid, skydive=verified),
        'reason': f'Skydive {rid} 렉스몬드 묶음 {len(rows):,}건 {int(paid):,}원 주문서 일치 — 결제 인계',
    })


def check_members(buyer, order, fields):
    """결제 직전 — 비교를 통과한 주문들 그대로이고, 모두 아직 안 산 주문인지 새로 확인한다."""
    from samba_agent.ops import rexmonde_bundle as rb

    approved, buyer.skydive_bundle = getattr(buyer, 'skydive_bundle', None), None
    plan = rb.plan_for(order.wave_key)
    _require(approved and plan and plan['total'] == fields['paid'])
    _require(plan['order_tab'] == fields['order_tab'] and plan['account'] == fields['account'])
    rows = {r['wave_key']: r for r in plan['members']}
    _require(set(rows) == set(approved) and order.wave_key in rows and len(rows) == fields.get('bundle_count'))
    for key, row in rows.items():
        fresh = enuri._patient(lambda key=key: buyer.wave_client.get_order(key))
        _require(fresh.status == 'pending' and not fresh.sourcing_order_number and not fresh.cost)
        ref = fresh.to_order_ref()
        _require(ref.order_no == row['order_no'] and ref.qty == row['qty'])
        _require(not pay_guard.unresolved(ref.order_no, ref.wave_id))
