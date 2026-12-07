import json
from datetime import datetime

import pytest

from samba_agent.llm import auth
from samba_agent.ops.repair_provider import _quota_refused, repair_provider


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setattr(auth, '_dotenv', dict)
    monkeypatch.setenv('SAMBA_REPAIR_PROVIDER', 'claude')
    monkeypatch.delenv('SAMBA_CODEX_REPAIR_UNTIL', raising=False)


@pytest.mark.parametrize(
    ('moment', 'expected'),
    [
        ('2026-12-05T12:59:59+09:00', 'codex'),
        ('2026-12-05T13:00:00+09:00', 'claude'),
        ('2026-12-05T04:00:01+00:00', 'claude'),
    ],
)
def test_takeover_expires_at_exact_kst_deadline(monkeypatch, moment, expected):
    monkeypatch.setenv('SAMBA_CODEX_REPAIR_UNTIL', '2026-12-05T13:00:00+09:00')
    assert repair_provider(datetime.fromisoformat(moment)) == expected


@pytest.mark.parametrize('deadline', ['', 'bad', '2026-12-05T13:00:00'])
def test_missing_invalid_or_naive_deadline_keeps_baseline(monkeypatch, deadline):
    monkeypatch.setenv('SAMBA_CODEX_REPAIR_UNTIL', deadline)
    assert repair_provider() == 'claude'


def test_explicit_legacy_provider_without_deadline_still_works(monkeypatch):
    monkeypatch.setenv('SAMBA_REPAIR_PROVIDER', 'codex')
    assert repair_provider() == 'codex'


def quota_events():
    return [dict(session_id='probe', **event) for event in [
        dict(type='system', subtype='hook_started'),
        dict(type='system', subtype='hook_response'),
        dict(type='system', subtype='init', tools=[]),
        dict(type='rate_limit_event', rate_limit_info={'status': 'rejected'}),
        dict(type='assistant', error='rate_limit', message={'content': [{'type': 'text'}]}),
        dict(type='result', is_error=True, usage={'input_tokens': 0, 'output_tokens': 0}),
    ]]


@pytest.mark.parametrize('case', ['limit', 'ok', 'partial', 'tool', 'session', 'usage', 'other', 'broken', 'duplicate'])
def test_quota_requires_complete_structured_refusal(case):
    events = quota_events()
    if case == 'partial':
        events.pop()
    elif case == 'tool':
        events[4]['message']['content'][0]['type'] = 'tool_use'
    elif case == 'session':
        events[3]['session_id'] = 'other'
    elif case == 'usage':
        events[-1]['usage']['output_tokens'] = 2
    elif case == 'other':
        events[4]['error'] = 'authentication_failed'
    output = '\n'.join(json.dumps(e) for e in events)
    if case == 'broken':
        output += '\nnot-json'
    if case == 'duplicate':
        output = output.replace('"tools": []', '"tools": ["Bash"], "tools": []')
    assert _quota_refused(0 if case == 'ok' else 1, output) == (case == 'limit')


@pytest.mark.parametrize(('case', 'expected'), [
    ('limit', ['probe', 'codex']), ('normal', ['probe', 'claude']),
    # Claude 가 결과 줄 없이 오류로 끝나면 Codex 가 이어서 고친다(사용자 2026-12-07). 시간 초과는 넘기지 않는다
    ('actual_failed', ['probe', 'claude', 'codex']), ('timeout', ['probe', 'claude']),
    # 수리 순서는 1순위 Claude Code, 2순위 Codex(사용자 2026-12-05) — Codex 대행 기한이 걸려 있어도 Claude 부터
    ('lock_changed', ['probe']), ('off', ['probe']), ('override', ['probe', 'claude']),
])
def test_repair_sent_once_after_probe(monkeypatch, tmp_path, case, expected):
    import ast
    import os
    import subprocess
    from pathlib import Path
    from samba_agent.ops import repair_provider as provider

    source = Path(__file__).parents[1] / 'supervisor/autofix_watch.py'
    tree = ast.parse(source.read_text(encoding='utf-8')).body
    function = next(n for n in tree if getattr(n, 'name', '') == 'run_claude')
    helper = next(n for n in tree if getattr(n, 'name', '') == 'claude_needs_codex')
    calls = []
    lock = tmp_path / 'lock'
    own = f'{os.getpid()}|test'
    lock.write_text(own)
    off = tmp_path / 'off'

    def probe(model, env):
        calls.append('probe')
        assert model == 'same-model' and env['CLAUDE_CODE_OAUTH_TOKEN'] == 'test-token'
        if case == 'lock_changed':
            lock.write_text('other')
        elif case == 'off':
            off.touch()
        return case in {'limit', 'lock_changed', 'off'}

    def claude(cmd, **kwargs):
        calls.append('claude')
        if case == 'timeout':
            raise subprocess.TimeoutExpired(cmd, 1)
        return subprocess.CompletedProcess(cmd, 1 if case == 'actual_failed' else 0, 'weekly limit', '')

    def codex(prompt):
        calls.append('codex')
        assert prompt == 'real test'
        return 0, 'done'

    monkeypatch.setattr(provider, 'repair_provider', lambda: 'codex' if case == 'override' else 'claude')
    monkeypatch.setattr(provider, 'claude_quota_refused', probe)
    monkeypatch.setattr(auth, 'fallback_tokens', lambda: ['test-token'])
    monkeypatch.setattr(subprocess, 'run', claude)
    ns = dict(os=os, subprocess=subprocess, PROMPT='real {order_no}', _lock_content=own, OFF_FILE=off,
              LOCK_FILE=lock, MAX_ATTEMPTS_PER_ORDER=1, ROOT=tmp_path, RUN_TIMEOUT_S=1,
              REPAIR_MODEL='same-model', REPAIR_EFFORT='high', REPAIR_FALLBACK_MODEL='same-model',
              _run_codex_repair=codex, re=__import__('re'))
    exec(compile(ast.Module(body=[helper, function], type_ignores=[]), str(source), 'exec'), ns)
    ns['run_claude']('test', '', '', '', 1)
    assert calls == expected
