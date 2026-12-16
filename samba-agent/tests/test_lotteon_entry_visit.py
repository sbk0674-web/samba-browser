# 롯데온 — 샵백 경유를 스냅샷 스크립트 밖에서 먼저 지난다
# 실기 2026-12-16 3487999214 2917682422 (아디다스 삼바 B75807 250): 경유(약 15초) + 옵션 2단 + 바로구매·주문서가
# 저장 스크립트 제한 75초를 넘겨 6번 연속 시간 초과. 경유를 빼면 62.4초에 주문서까지 갔다
from samba_agent.agents.base import AgentFailure
from samba_agent.agents.buyer import BuyerAgent
from samba_agent.failures import FailReason
from tests.test_lotteon_dept_mall_only import PLAIN, SHEET, lotteon_buyer

ENTRY = {'route': 'shopback', 'entry_url': 'https://www.shopback.co.kr/redirect/alink/8075'}


def buyer_with_scripts(monkeypatch, tool_result: object):
    """스냅샷 인자와 도구 호출을 기록하는 롯데온 구매 에이전트."""
    b, a = lotteon_buyer(monkeypatch, {PLAIN: SHEET})
    seen: list[dict[str, object]] = []
    calls: list[tuple[str, str]] = []

    def script_json(_script, args, **_kwargs):
        seen.append(dict(args))
        return {**SHEET, 'product_url': PLAIN}

    def tool(name, **kwargs):
        calls.append((name, str(kwargs.get('code') or '')))
        if isinstance(tool_result, Exception):
            raise tool_result
        return tool_result

    monkeypatch.setattr(b, 'script_json', script_json)
    monkeypatch.setattr(b, 'tool', tool)
    # 빌려 온 도우미는 경유를 가짜로 바꿔 둔다 — 여기서는 진짜 함수를 시험한다
    monkeypatch.setattr(b, '_visit_lotteon_entry', BuyerAgent._visit_lotteon_entry.__get__(b))
    return b, a, seen, calls


def test_경유에_도착하면_스냅샷에는_경유_주소를_주지_않는다(monkeypatch):
    b, a, seen, calls = buyer_with_scripts(monkeypatch, 'entry-ok')

    b._snapshot_once(a, 'edelvise06', ENTRY)

    assert [name for name, _ in calls] == ['run_js']
    assert ENTRY['entry_url'] in calls[0][1] and 'edelvise06' in calls[0][1]
    assert 'entry_url' not in seen[0]
    assert seen[0]['route'] == 'shopback'


def test_경유에_못_닿으면_예전처럼_스냅샷이_경유한다(monkeypatch):
    for result in ('entry-wait', AgentFailure('fail', '브릿지 오류', FailReason.BRIDGE_DOWN)):
        b, a, seen, _ = buyer_with_scripts(monkeypatch, result)

        b._snapshot_once(a, 'edelvise06', ENTRY)

        assert seen[0]['entry_url'] == ENTRY['entry_url']


def test_경유가_없으면_탭을_열지_않는다(monkeypatch):
    b, a, seen, calls = buyer_with_scripts(monkeypatch, 'entry-ok')

    b._snapshot_once(a, 'edelvise06')

    assert calls == []
    assert 'entry_url' not in seen[0]
