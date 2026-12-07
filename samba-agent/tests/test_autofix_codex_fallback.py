"""자동 수리: PC Claude Code 가 오류로 끝나면 PC Codex CLI 가 이어서 고친다(사용자 2026-12-07)."""

import ast
import re
from pathlib import Path

SOURCE = Path(__file__).parents[1] / 'supervisor/autofix_watch.py'


def _load():
    tree = ast.parse(SOURCE.read_text(encoding='utf-8'))
    body = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'claude_needs_codex']
    ns = {'re': re}
    exec(compile(ast.Module(body=body, type_ignores=[]), str(SOURCE), 'exec'), ns)  # noqa: S102 — 저장소 함수만 시험
    return ns['claude_needs_codex']


def test_error_without_result_goes_to_codex():
    f = _load()
    # 로그인·한도·실행 오류: 결과 줄 없이 실패 코드로 끝남
    assert f(1, 'Invalid API key · Please run /login')
    assert f(1, '')
    assert f(2, 'Claude AI usage limit reached')


def test_finished_or_timeout_stays_with_claude():
    f = _load()
    # Claude 가 결론을 냈으면(못 고쳤어도) Codex 로 다시 돌리지 않는다
    assert not f(0, 'RESULT: fixed_requeued\nSUMMARY: 고침')
    assert not f(1, '...\nRESULT: not_fixed\nSUMMARY: 원인 못 찾음')
    assert not f(0, '')
    # 시간 초과는 Claude 하위 프로세스가 남아 있을 수 있어 넘기지 않는다
    assert not f(124, '[시간 초과]')


def test_fallback_wired_after_claude_run():
    src = SOURCE.read_text(encoding='utf-8')
    i = src.index('def run_claude(')
    block = src[i : src.index('def _run_codex_repair(', i)]
    assert 'claude_needs_codex(*last)' in block
    assert '_run_codex_repair(prompt)' in block
