"""자동 수리는 같은 원인 주문을 다시 고치지 않는다(사장님 2026-12-07). 하루 원인 수 한도는 없다(사장님 2026-12-08 —
'하루 3가지'는 마감 후 미이행 분석용이고, 하네스 주문처리 수리는 필요할 때마다 돈다).

같은 원인(예: 롯데온 판매자 읽기 실패)으로 멈춘 주문 여러 건이 각각 수리로 들어가 같은 수정을 반복하던 문제 —
원인 하나는 한 번만 고치고 나머지는 재큐로 처리하게 한다.
"""

import ast
import datetime as dt
import re
from pathlib import Path

SOURCE = Path(__file__).parents[1] / 'supervisor/autofix_watch.py'
NAMES = {
    'now_utc',
    '_today_kst',
    'cause_key',
    'cause_reject',
    '_cause_running_stale',
    'record_cause',
    '_CAUSE_DONE_REJECT',
    'RUN_TIMEOUT_S',
    'KILL_WAIT_S',
}


def _load():
    tree = ast.parse(SOURCE.read_text(encoding='utf-8'))
    body = [
        n
        for n in tree.body
        if (isinstance(n, ast.FunctionDef) and n.name in NAMES)
        or (isinstance(n, ast.Assign) and any(getattr(t, 'id', '') in NAMES for t in n.targets))
    ]
    ns = {'dt': dt, 're': re}
    exec(compile(ast.Module(body=body, type_ignores=[]), str(SOURCE), 'exec'), ns)  # noqa: S102 — 저장소 함수만 시험
    return ns


def _cand(order_no, reason, agent='buyer', category='OTHER'):
    return (order_no, 'job_' + order_no, agent, reason, category)


def test_same_cause_with_different_numbers_is_one_cause():
    ns = _load()
    a = ns['cause_key']('buyer', 'OTHER', '롯데온 판매자 읽기 실패 1144129453 https://www.lotteon.com/p/product/LE1')
    b = ns['cause_key']('buyer', 'OTHER', '롯데온 판매자 읽기 실패 2299001 https://www.lotteon.com/p/product/LE9')
    assert a == b
    assert a != ns['cause_key']('payer', 'OTHER', '롯데온 판매자 읽기 실패 1')  # 에이전트가 다르면 다른 원인


def test_duplicate_cause_rejected_while_running_and_after_fix():
    ns = _load()
    state = {'day': ns['_today_kst'](), 'causes': {}}
    first = _cand('A1', '롯데온 판매자 읽기 실패 111')
    assert ns['cause_reject'](state, first) is None
    ns['record_cause'](state, first, 'running')
    second = _cand('B2', '롯데온 판매자 읽기 실패 222')
    assert '고치는 중' in ns['cause_reject'](state, second)
    ns['record_cause'](state, first, 'fixed_requeued')
    msg = ns['cause_reject'](state, second)
    assert '재큐' in msg and 'A1' in msg


def test_genuine_cancel_cause_needs_no_repair():
    ns = _load()
    state = {'day': ns['_today_kst'](), 'causes': {}}
    ns['record_cause'](state, _cand('A1', '마진 미달 12,000원', category='MARGIN'), 'genuine_cancel')
    assert '수리 불필요' in ns['cause_reject'](state, _cand('B2', '마진 미달 9,000원', category='MARGIN'))


def test_new_causes_have_no_daily_cap_and_runner_failed_cause_retried():
    ns = _load()
    state = {'day': ns['_today_kst'](), 'causes': {}}
    for i, reason in enumerate(['쿠폰 읽기 실패', '옵션 못 찾음', '주소 입력 실패', '배송지 칸 없음', '결제창 안 뜸']):
        ns['record_cause'](state, _cand(f'O{i}', reason), 'runner_failed' if i == 0 else 'not_fixed')
    # 새 원인은 몇 번째든 받는다 — 하네스 수리에는 하루 원인 수 한도가 없다
    assert ns['cause_reject'](state, _cand('N1', '로그인 화면 멈춤')) is None
    assert 'MAX_CAUSES_PER_DAY' not in ns
    # 명령을 하나도 못 돌린 수리(runner_failed)는 시도로 치지 않으니 같은 원인은 다시 받는다
    assert ns['cause_reject'](state, _cand('R1', '쿠폰 읽기 실패')) is None


def test_new_day_resets_causes():
    ns = _load()
    state = {'day': '2000-01-01', 'causes': {'x': {}, 'y': {}, 'z': {}}}
    assert ns['cause_reject'](state, _cand('N1', '로그인 화면 멈춤')) is None


def test_stale_running_record_does_not_block_all_day():
    ns = _load()
    state = {'day': ns['_today_kst'](), 'causes': {}}
    c = _cand('A1', '옵션 못 찾음')
    ns['record_cause'](state, c, 'running')
    old = dt.datetime.now(dt.UTC) - dt.timedelta(hours=3)
    next(iter(state['causes'].values()))['at'] = old.isoformat()
    assert ns['cause_reject'](state, _cand('B2', '옵션 못 찾음')) is None


def test_broken_causes_fail_closed():
    ns = _load()
    state = {'day': ns['_today_kst'](), 'causes': ['깨짐']}
    assert '깨졌다' in ns['cause_reject'](state, _cand('A1', '옵션 못 찾음'))
