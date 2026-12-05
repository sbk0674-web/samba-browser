"""Codex 판단은 도구 없이 실행하고 원문을 오류에 노출하지 않는다."""

import json
import os
import subprocess
from pathlib import Path

import pytest

from samba_agent.agents.base import Decision
from samba_agent.llm import auth
from samba_agent.llm.decide import make_decide


@pytest.fixture(autouse=True)
def isolate(monkeypatch):
    monkeypatch.setattr(auth, '_dotenv', dict)
    monkeypatch.delenv('SAMBA_DECIDE_PROVIDER', raising=False)
    monkeypatch.delenv('SAMBA_CODEX_EXECUTABLE', raising=False)


def runner_result(cmd, **kwargs):
    out = Path(cmd[cmd.index('-o') + 1])
    out.write_text(
        json.dumps({'json': '{"choice":"S","reason":"표시 옵션과 일치"}'}), encoding='utf-8'
    )
    return subprocess.CompletedProcess(cmd, 0, '{"type":"turn.completed"}\n', '')


def test_codex_uses_stdin_ephemeral_and_disables_tools(monkeypatch):
    from samba_agent.llm.codex_decide import ask_codex

    seen = {}

    def run(cmd, **kwargs):
        seen.update(cmd=cmd, **kwargs)
        return runner_result(cmd, **kwargs)

    monkeypatch.setattr('shutil.which', lambda name: 'codex.cmd')
    monkeypatch.setattr(subprocess, 'run', run)
    got = ask_codex('개인정보가 있는 판단 입력', Decision)
    assert got.choice == 'S'
    assert '개인정보가 있는 판단 입력' in seen['input']
    assert '개인정보가 있는 판단 입력' not in ' '.join(seen['cmd'])
    assert '--ephemeral' in seen['cmd']
    assert '--ignore-user-config' in seen['cmd']
    assert 'web_search="disabled"' in seen['cmd']
    assert seen['cmd'][seen['cmd'].index('-s') + 1] == 'read-only'
    for feature in (
        'shell_tool',
        'apps',
        'multi_agent',
        'hooks',
        'browser_use',
        'computer_use',
        'view_image',
    ):
        i = seen['cmd'].index(feature)
        assert seen['cmd'][i - 1] == '--disable'
    assert not Path(seen['cmd'][seen['cmd'].index('-C') + 1]).exists()


@pytest.mark.parametrize('failure', ['nonzero', 'timeout', 'bad_schema', 'tool_call'])
def test_codex_rejects_failures_without_exposing_prompt(monkeypatch, failure):
    from samba_agent.llm.codex_decide import ask_codex

    private = '010-1234-5678'

    def run(cmd, **kwargs):
        if failure == 'timeout':
            raise subprocess.TimeoutExpired(cmd, 1, output=private)
        result = runner_result(cmd, **kwargs)
        if failure == 'nonzero':
            return subprocess.CompletedProcess(cmd, 1, private, private)
        if failure == 'bad_schema':
            Path(cmd[cmd.index('-o') + 1]).write_text(
                json.dumps({'json': '{"choice":"' + private + '"}'}), encoding='utf-8'
            )
        if failure == 'tool_call':
            result.stdout = '{"type":"item.completed","item":{"type":"command_execution"}}\n'
        return result

    monkeypatch.setattr('shutil.which', lambda name: 'codex.cmd')
    monkeypatch.setattr(subprocess, 'run', run)
    with pytest.raises(ValueError) as e:
        ask_codex(private, Decision)
    assert private not in str(e.value)


def test_selected_codex_provider_does_not_call_claude(monkeypatch):
    monkeypatch.setenv('SAMBA_DECIDE_PROVIDER', 'codex')
    monkeypatch.setattr(
        'samba_agent.llm.codex_decide.ask_codex', lambda p, s: Decision(choice='M', reason='일치')
    )

    async def forbidden(**kwargs):
        raise AssertionError('Claude를 부르면 안 됨')
        yield

    assert make_decide(query_fn=forbidden)('옵션 판단', Decision).choice == 'M'


def test_codex_uses_configured_native_executable_when_watchdog_path_is_missing(monkeypatch):
    from samba_agent.llm.codex_decide import ask_codex

    native = r'C:\Program Files\Codex\codex.exe'
    monkeypatch.setenv('SAMBA_CODEX_EXECUTABLE', native)
    monkeypatch.setattr('shutil.which', lambda name: None)
    seen = []

    def run(cmd, **kwargs):
        seen.append(cmd[0])
        return runner_result(cmd, **kwargs)

    monkeypatch.setattr(subprocess, 'run', run)
    assert ask_codex('S만 선택', Decision).choice == 'S'
    assert seen == [native]


@pytest.mark.skipif(os.name != 'nt', reason='Windows native exe 보호')
@pytest.mark.parametrize('configured', [r'C:\tools\codex.cmd', 'codex.exe'])
def test_codex_rejects_non_native_or_relative_configured_path(monkeypatch, configured):
    from samba_agent.llm.codex_decide import ask_codex

    monkeypatch.setenv('SAMBA_CODEX_EXECUTABLE', configured)

    def forbidden(*args, **kwargs):
        raise AssertionError('잘못된 실행 경로는 실행하지 않는다')

    monkeypatch.setattr(subprocess, 'run', forbidden)
    with pytest.raises(ValueError, match='절대경로 native exe'):
        ask_codex('S만 선택', Decision)
