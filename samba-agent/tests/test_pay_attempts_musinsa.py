"""무신사 결제 여부 자동 판정 — 주문번호 앞 14자리(KST 주문 시각)와 상품번호로 결제 시도와 맞춘다(2026-12-05).

KT알파쇼핑 20261205103593000:001: 무신사머니 결제 비밀번호 창에서 멈춰 '결제 확인 실패'로 남았고,
자동 판정이 29CM 만 읽어 andrew 가 보고만 했다. 실제 주문내역에는 그 시각 주문이 없었다(미결제).
"""

import ast
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

SOURCE = Path(__file__).parents[1] / 'supervisor/pay_attempts.py'
NAMES = {
    '_musinsa_order_time',
    'parse_musinsa_order_list',
    'decide_musinsa',
    'MUSINSA_MIN_AGE_MIN',
    'MUSINSA_BEFORE_MIN',
    'MUSINSA_AFTER_MIN',
    '_KST_OFFSET',
}


def _load():
    tree = ast.parse(SOURCE.read_text(encoding='utf-8'))
    body = [
        n
        for n in tree.body
        if (isinstance(n, ast.FunctionDef) and n.name in NAMES)
        or (isinstance(n, ast.Assign) and any(getattr(t, 'id', '') in NAMES for t in n.targets))
    ]
    ns = {'UTC': UTC, 'datetime': datetime, 're': re, 'sqlite3': sqlite3}
    exec(compile(ast.Module(body=body, type_ignores=[]), str(SOURCE), 'exec'), ns)  # noqa: S102 — 저장소 함수만 시험
    return ns


def _page(*orders, logged_in=True):
    lines = ['[1] button "로그아웃"' if logged_in else '[1] button "로그인"']
    for i, (no, pid) in enumerate(orders):
        lines.append(f'[{i}0] link "주문 상세" href=/order/order-detail/{no}')
        lines.append(f'[{i}1] link href=https://www.musinsa.com/products/{pid}')
    return '\n'.join(lines)


# 12-05 cannonfort 주문내역(주문번호·상품번호만): 17:32·11:33·11:26·09:21·03:12·00:52 KST
REAL = _page(
    ('202612051732290001', '5944766'),
    ('202612051133420001', '5314541'),
    ('202612051126290002', '6815191'),
    ('202612050921470001', '5931121'),
    ('202612050312160002', '6165383'),
    ('202612050052530002', '7120280'),
)
KT_AT = datetime(2026, 12, 5, 5, 23, 37, tzinfo=UTC)  # 14:23:37 KST
NOW = datetime(2026, 12, 5, 10, 10, tzinfo=UTC)


def test_order_number_is_kst_time():
    ns = _load()
    assert ns['_musinsa_order_time']('202612051732290001') == datetime(
        2026, 12, 5, 8, 32, 29, tzinfo=UTC
    )
    assert ns['_musinsa_order_time']('ORD123') is None


def test_kt_order_without_matching_order_is_unpaid():
    verdict, why = _load()['decide_musinsa'](REAL, KT_AT, '7391477', set(), NOW)
    assert verdict == 'unpaid', why


def test_real_paid_attempt_finds_its_order():
    """실제 결제된 시도(12-05 02:34:38 UTC, 상품 5314541) → 주문 202612051133420001."""
    at = datetime(2026, 12, 5, 2, 34, 38, tzinfo=UTC)
    assert _load()['decide_musinsa'](REAL, at, '5314541', set(), NOW) == (
        'paid',
        '202612051133420001',
    )


def test_order_taken_by_other_attempt_is_not_reused():
    at = datetime(2026, 12, 5, 2, 34, 38, tzinfo=UTC)
    verdict, _ = _load()['decide_musinsa'](REAL, at, '5314541', {'202612051133420001'}, NOW)
    assert verdict == 'unpaid'  # 구간에 남은 같은 상품 주문이 없다


def test_too_early_not_logged_in_or_short_list_stays_unknown():
    ns = _load()
    early = KT_AT + timedelta(minutes=10)
    assert ns['decide_musinsa'](REAL, KT_AT, '7391477', set(), early)[0] == 'unknown'
    out = _page(('202612051732290001', '5944766'), logged_in=False)
    assert ns['decide_musinsa'](out, KT_AT, '7391477', set(), NOW)[0] == 'unknown'
    # 목록이 시도 시각 이후 주문만 보여 주면(앞 구간을 못 봄) 미결제라고 못 한다
    short = _page(('202612051732290001', '5944766'))
    assert ns['decide_musinsa'](short, KT_AT, '7391477', set(), NOW)[0] == 'unknown'
    assert ns['decide_musinsa'](REAL, KT_AT, '', set(), NOW)[0] == 'unknown'


def test_two_matching_orders_need_a_human():
    page = _page(
        ('202612051425000001', '7391477'),
        ('202612051430000001', '7391477'),
        ('202612050052530002', '1'),
    )
    assert _load()['decide_musinsa'](page, KT_AT, '7391477', set(), NOW)[0] == 'unknown'
