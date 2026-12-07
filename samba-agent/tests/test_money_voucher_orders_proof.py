"""Registrar.voucher_orders_proof — 계정은 관측값, 이상 응답은 fail closed."""

from __future__ import annotations

import json
from typing import Any

from samba_agent.ops import money_voucher_redeem as redeem

NO = '202612010000000001'


class _Res:
    def __init__(self, result: str) -> None:
        self.result = result


class _Bridge:
    def __init__(self, payload: Any) -> None:
        self.payload = payload
        self.codes: list[str] = []

    def call(self, tool: str, **kw: Any) -> _Res:
        self.codes.append(kw.get('code', ''))
        return _Res(self.payload if isinstance(self.payload, str) else json.dumps(self.payload))


def _proof(payload: Any) -> dict[str, Any] | None:
    return redeem.Registrar(_Bridge(payload)).voucher_orders_proof()  # type: ignore[arg-type]


def test_정상_읽기는_nos_account_fresh() -> None:
    v = _proof({'ok': True, 'fresh': True, 'profile': redeem.BUYER, 'nos': [NO, NO]})
    assert v == {'nos': [NO], 'account': redeem.BUYER, 'fresh': True}


def test_프로필을_관측하지_못하면_계정_없음() -> None:
    v = _proof({'ok': True, 'fresh': True, 'profile': None, 'nos': [NO]})
    assert v is not None and v['account'] is None


def test_다른_프로필이면_계정_없음() -> None:
    v = _proof({'ok': True, 'fresh': True, 'profile': 'other', 'nos': []})
    assert v is not None and v['account'] is None


def test_새로고침_증거_없으면_fresh_아님() -> None:
    v = _proof({'ok': True, 'fresh': False, 'profile': redeem.BUYER, 'nos': []})
    assert v is not None and v['fresh'] is False


def test_이상_응답은_None() -> None:
    assert _proof({'ok': False, 'nos': [NO]}) is None
    assert _proof({'ok': True, 'nos': 'x'}) is None
    assert _proof({'ok': True, 'nos': ['abc']}) is None
    assert _proof('not json') is None


def test_js_는_읽기만_하고_구매_프로필로_연다() -> None:
    js = redeem.buy._js(redeem._ORDERS_PROOF_JS, URL=redeem.buy.VOUCHER_LIST_URL, BUYER=redeem.BUYER)
    assert json.dumps(redeem.BUYER) in js
    assert 'page.click' not in js and 'page.type' not in js
