"""자동 수리는 화면 세션에서만 돈다 — andrew(SSH, 0번 세션)는 요청 파일만 쓴다(2026-12-05)."""

import ast
import datetime as dt
import json
from pathlib import Path

import pytest

SOURCE = Path(__file__).parents[1] / 'supervisor/autofix_watch.py'
NAMES = {'now_utc', 'session_reject', 'take_request', 'REQUEST_MAX_AGE_S'}


def _load():
    tree = ast.parse(SOURCE.read_text(encoding='utf-8'))
    body = [
        n
        for n in tree.body
        if (isinstance(n, ast.FunctionDef) and n.name in NAMES)
        or (isinstance(n, ast.Assign) and any(getattr(t, 'id', '') in NAMES for t in n.targets))
    ]
    ns = {'dt': dt, 'json': json, 'Path': Path}
    exec(compile(ast.Module(body=body, type_ignores=[]), str(SOURCE), 'exec'), ns)  # noqa: S102 — 저장소 함수만 시험
    return ns


def test_session_zero_is_rejected_desktop_session_allowed():
    ns = _load()
    assert '0번' in ns['session_reject'](0)
    assert ns['session_reject'](1) is None
    assert ns['session_reject'](None) is None  # 윈도우 밖(시험 환경)은 막지 않는다


def _write(tmp_path, **req):
    p = tmp_path / 'req.json'
    p.write_text(json.dumps(req), encoding='utf-8')
    return p


def test_fresh_request_returns_order_and_is_consumed(tmp_path):
    ns = _load()
    p = _write(tmp_path, order_no='761393649074217', at=dt.datetime.now(dt.UTC).isoformat())
    assert ns['take_request'](p) == '761393649074217'
    assert not p.exists()  # 한 번 쓰면 사라진다(감시자가 두 번 띄워도 두 번째는 할 일 없음)


@pytest.mark.parametrize(
    'req',
    [
        {
            'order_no': '1',
            'at': (dt.datetime.now(dt.UTC) - dt.timedelta(minutes=10)).isoformat(),
        },  # 너무 오래됨
        {
            'order_no': '1',
            'at': dt.datetime.now(dt.UTC).replace(tzinfo=None).isoformat(),
        },  # 시간대 없음
        {'order_no': '--status', 'at': dt.datetime.now(dt.UTC).isoformat()},  # 옵션처럼 보이는 값
        {'order_no': 123, 'at': dt.datetime.now(dt.UTC).isoformat()},
        {'at': dt.datetime.now(dt.UTC).isoformat()},
    ],
)
def test_bad_or_stale_request_is_rejected_and_consumed(tmp_path, req):
    ns = _load()
    p = _write(tmp_path, **req)
    out = ns['take_request'](p)
    assert isinstance(out, tuple) and out[0].startswith('거부')
    assert not p.exists()


def test_missing_request_file_is_rejected(tmp_path):
    ns = _load()
    out = ns['take_request'](tmp_path / 'none.json')
    assert isinstance(out, tuple) and out[0].startswith('거부')


def test_run_order_checks_session_before_anything_else():
    """세션 검사가 접수·잠금보다 먼저다 — 0번 세션에서는 잠금도 시도 횟수도 건드리지 않는다."""
    tree = ast.parse(SOURCE.read_text(encoding='utf-8'))
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'run_order')
    first = fn.body[1] if isinstance(fn.body[0], ast.Expr) else fn.body[0]
    assert 'session_reject' in ast.unparse(first)
