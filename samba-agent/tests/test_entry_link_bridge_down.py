"""진입 링크(롯데온 = 샵백, H몰 = 다나와)를 받는 중 앱이 꺼지면 '모름'이 아니라 앱 꺼짐(bridge_down)으로 남는가.

실기 2026-11-30 20261130103243287:001: 샵백 링크 스크립트가 도는 15:26:12~20 사이에 삼바 브라우저가 다시 켜졌다.
브릿지 호출이 읽는 도중 끊겼는데(ReadError) 진입 링크 단계가 그 실패를 needs_ai·unknown 으로 바꿔, 감독자의 재시도도
'앱이 죽어 멈춘 작업 5분 뒤 다시 넣기'(intake)도 걸리지 않고 사람·자동 수리에게 넘어갔다.
"""

import pytest

from samba_agent.agents import buyer as buyer_mod
from samba_agent.agents.base import AgentFailure
from samba_agent.agents.buyer import BuyerAgent
from samba_agent.agents.contracts import Assignment, OrderRef
from samba_agent.agents.registry import Registry
from samba_agent.bridge.client import BridgeClient
from samba_agent.failures import FailReason
from samba_agent.settings import DEFAULT_ROOT
from samba_agent.sources import default_sources

URL = 'http://127.0.0.1:47811'
PRODUCT = 'https://www.lotteon.com/p/product/LE0000000001'


@pytest.fixture()
def lotteon(monkeypatch) -> BuyerAgent:
    row = default_sources().by_id('LOTTEON')
    assert row is not None and row.entry_route == 'shopback'
    monkeypatch.setattr(buyer_mod, 'source_of', lambda name: row)
    spec = Registry.load(DEFAULT_ROOT)['buyer.lotteon']
    agent = BuyerAgent(spec, BridgeClient(URL, 'a' * 64, allowed=spec.tools, busy_wait_s=0.0), lambda p, m: None)  # type: ignore[arg-type,return-value]
    agent._dry_run = False
    agent.evidence = []
    monkeypatch.setattr(BuyerAgent, 'step', lambda self, *a, **k: None)
    return agent


def _assignment() -> Assignment:
    order = OrderRef(order_no='O1', source='LOTTEON', seller='x', sku='지오다노 치노 팬츠 AB1234', option='32', product_url=PRODUCT)
    return Assignment(order=order, allowed_tools=('run_script', 'progress'), rules='', dry_run=False)


def _fail_with(monkeypatch, failure: AgentFailure) -> None:
    def json_tool(self, name, /, **args):
        raise failure

    monkeypatch.setattr(BuyerAgent, 'json_tool', json_tool)


def test_앱이_꺼져_끊긴_것은_bridge_down_으로_남는다(lotteon, monkeypatch):
    """브릿지 끊김은 링크 스크립트 고장이 아니다 — 사유·상태를 지켜 재시도와 자동 재접수가 걸리게 한다."""
    _fail_with(monkeypatch, AgentFailure('fail', '브릿지 연결 실패: ReadError', FailReason.BRIDGE_DOWN))
    with pytest.raises(AgentFailure) as caught:
        lotteon._entry_extra(_assignment(), 'edelvise06')
    e = caught.value
    assert e.fail_reason is FailReason.BRIDGE_DOWN
    assert e.status == 'fail'
    # 어느 단계였는지는 문구에 남긴다(직접 진입하지 않는 것은 그대로다)
    assert 'shopback 진입 링크를 못 받았다' in e.reason and 'ReadError' in e.reason


def test_링크_스크립트_고장은_예전처럼_사람에게_넘긴다(lotteon, monkeypatch):
    """스크립트가 깨진 결과를 낸 것은 다시 해도 같다 — needs_ai·unknown 그대로(직접 진입·AI 수리 없음)."""
    _fail_with(monkeypatch, AgentFailure('fail', 'run_script 결과가 JSON 이 아니다: Error', FailReason.UNKNOWN))
    with pytest.raises(AgentFailure) as caught:
        lotteon._entry_extra(_assignment(), 'edelvise06')
    e = caught.value
    assert e.fail_reason is FailReason.UNKNOWN
    assert e.status == 'needs_ai'
    assert 'shopback 진입 링크를 못 받았다' in e.reason


def test_링크가_없다는_답도_예전처럼_사람에게_넘긴다(lotteon, monkeypatch):
    monkeypatch.setattr(BuyerAgent, 'json_tool', lambda self, name, /, **args: {'ok': False, 'error': 'no-link'})
    with pytest.raises(AgentFailure) as caught:
        lotteon._entry_extra(_assignment(), 'edelvise06')
    assert caught.value.status == 'needs_ai' and caught.value.fail_reason is FailReason.UNKNOWN
