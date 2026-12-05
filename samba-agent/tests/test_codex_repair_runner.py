"""수리 실행기는 기존 큐 보호를 유지하고 Codex 프로세스만 관리한다."""

import ast
import json
import subprocess
from pathlib import Path

import pytest

from samba_agent.ops import codex_repair


@pytest.fixture(autouse=True)
def isolate_executable(monkeypatch):
    monkeypatch.setattr(codex_repair, 'env_value', lambda _: '')


def test_repair_uses_configured_native_executable_without_path(monkeypatch, tmp_path):
    seen = []
    native = r'C:\Program Files\Codex\codex.exe'
    monkeypatch.setattr(codex_repair, 'env_value', lambda _: native)
    monkeypatch.setattr(codex_repair.shutil, 'which', lambda _: None)

    class Process:
        returncode = 0
        pid = 123

        def __init__(self, cmd, **kwargs):
            seen.append(cmd[0])
            Path(cmd[cmd.index('-o') + 1]).write_text('RESULT: not_fixed', encoding='utf-8')

        def communicate(self, **kwargs):
            return ('', '')

    monkeypatch.setattr(codex_repair.subprocess, 'Popen', Process)
    assert codex_repair.run_repair('p', tmp_path, 60)[0] == 0
    assert seen == [native]


def test_repair_preserves_configured_windows_sandbox(monkeypatch, tmp_path):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path))
    (tmp_path / 'config.toml').write_text('[windows]\nsandbox = "elevated"\n', encoding='utf-8')
    assert codex_repair._windows_sandbox_config() == ['-c', 'windows.sandbox="elevated"']
    (tmp_path / 'config.toml').write_text('[windows]\nsandbox = "unelevated"\n', encoding='utf-8')
    assert codex_repair._windows_sandbox_config() == ['-c', 'windows.sandbox="unelevated"']
    (tmp_path / 'config.toml').unlink()
    assert codex_repair._windows_sandbox_config() == []


def test_uncertain_process_retains_supervisor_lock(monkeypatch, tmp_path):
    source = Path(__file__).parents[1] / 'supervisor/autofix_watch.py'
    tree = ast.parse(source.read_text(encoding='utf-8'))
    selected = [
        n
        for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name in {'_run_codex_repair', 'release_lock'}
    ]
    lock = tmp_path / 'autofix.lock'
    lock.write_text('123|order', encoding='utf-8')
    ns = {'ROOT': tmp_path, 'RUN_TIMEOUT_S': 1, 'LOCK_FILE': lock, '_lock_content': '123|order'}
    exec(compile(ast.Module(body=selected, type_ignores=[]), str(source), 'exec'), ns)  # noqa: S102 — 저장소의 두 함수만 시험

    def uncertain(*args):
        raise codex_repair.RepairProcessUncertain()

    monkeypatch.setattr(codex_repair, 'run_repair', uncertain)
    assert ns['_run_codex_repair']('p')[0] == 124
    ns['release_lock']()
    assert lock.read_text() == '123|order'


def test_repair_uses_native_cli_stdin_and_high_effort(monkeypatch, tmp_path):
    seen = {}

    class Process:
        returncode = 0
        pid = 123

        def __init__(self, cmd, **kwargs):
            seen.update(cmd=cmd, kwargs=kwargs)
            Path(cmd[cmd.index('-o') + 1]).write_text(
                'RESULT: not_fixed\nSUMMARY: 시험 결과', encoding='utf-8'
            )

        def communicate(self, input=None, timeout=None):
            seen.update(input=input, timeout=timeout)
            return ('', '')

    monkeypatch.setattr(codex_repair.shutil, 'which', lambda _: 'codex.exe')
    monkeypatch.setattr(codex_repair.subprocess, 'Popen', Process)
    rc, output = codex_repair.run_repair(
        '수리 근거\n7. 고친 파일은 git add 후 커밋한다 Co-Authored-By: Claude', tmp_path, 60
    )
    assert rc == 0 and 'RESULT: not_fixed' in output
    assert '수리 근거' in seen['input'] and '수리 근거' not in seen['cmd']
    assert 'model_reasoning_effort="high"' in seen['cmd']
    assert seen['cmd'][seen['cmd'].index('-m') + 1] == 'gpt-6.1-terra'
    assert seen['cmd'][seen['cmd'].index('-s') + 1] == 'workspace-write'
    assert seen['kwargs']['cwd'] == str(tmp_path)
    assert seen['timeout'] == 60
    assert 'Co-Authored-By: Claude' not in seen['input']


def test_unconfirmed_timeout_cannot_be_reported_as_stopped(monkeypatch, tmp_path):
    class Process:
        pid = 999
        returncode = None

        def __init__(self, *args, **kwargs):
            pass

        def communicate(self, **kwargs):
            raise subprocess.TimeoutExpired(['codex.exe'], 1)

    monkeypatch.setattr(codex_repair.shutil, 'which', lambda _: 'codex.exe')
    monkeypatch.setattr(codex_repair.subprocess, 'Popen', Process)
    monkeypatch.setattr(
        codex_repair, '_stop_owned_process', lambda p: (_ for _ in ()).throw(OSError())
    )
    with pytest.raises(codex_repair.RepairProcessUncertain):
        codex_repair.run_repair('p', tmp_path, 1)


def test_timeout_terminates_only_the_created_process_tree(monkeypatch, tmp_path):
    killed = []

    class Process:
        pid = 98765
        returncode = 1
        calls = 0

        def __init__(self, *args, **kwargs):
            pass

        def communicate(self, input=None, timeout=None):
            self.calls += 1
            if self.calls == 1:
                raise subprocess.TimeoutExpired(['codex.exe'], timeout)
            return ('', '')

    monkeypatch.setattr(codex_repair.shutil, 'which', lambda _: 'codex.exe')
    monkeypatch.setattr(codex_repair.subprocess, 'Popen', Process)
    monkeypatch.setattr(codex_repair, '_stop_owned_process', lambda p: killed.append(p.pid))
    rc, output = codex_repair.run_repair('p', tmp_path, 1)
    assert rc == 124 and killed == [98765]
    assert '時間' not in output and '시간 초과' in output


def _fake_codex(
    monkeypatch, stdout: str, answer: str = 'RESULT: not_fixed\nSUMMARY: 명령 실행기 시간 초과'
):
    class Process:
        returncode = 0
        pid = 123

        def __init__(self, cmd, **kwargs):
            Path(cmd[cmd.index('-o') + 1]).write_text(answer, encoding='utf-8')

        def communicate(self, input=None, timeout=None):
            return (stdout, '')

    monkeypatch.setattr(codex_repair.shutil, 'which', lambda _: 'codex.exe')
    monkeypatch.setattr(codex_repair.subprocess, 'Popen', Process)


def _last(field: str, text: str) -> str:
    import re

    return re.findall(rf'^{field}:\s*(.+)$', text, re.MULTILINE)[-1].strip()


def _cmd(event: str, exit_code, status: str) -> str:
    item = {
        'id': 'item_0',
        'type': 'command_execution',
        'command': 'cat a',
        'exit_code': exit_code,
        'status': status,
    }
    return json.dumps({'type': event, 'item': item})


HUNG = (
    _cmd('item.started', None, 'in_progress')
    + '\n'
    + _cmd('item.completed', None, 'failed')
    + '\n{"type":"item.completed","item":{"id":"item_1","type":"agent_message","text":"RESULT: not_fixed"}}'
)
WORKED = _cmd('item.completed', 0, 'completed')
FAILED_EXIT = _cmd('item.completed', 1, 'failed')


@pytest.mark.parametrize('stdout', [HUNG, '', 'not json'])
def test_runner_that_never_ran_a_command_is_reported_separately(monkeypatch, tmp_path, stdout):
    """12-04 하네스 수리: 셸 명령이 하나도 끝나지 않았는데 not_fixed 로 남아 주문의 1회 시도를 써 버렸다."""
    _fake_codex(monkeypatch, stdout)
    _, output = codex_repair.run_repair('p', tmp_path, 60)
    assert _last('RESULT', output) == 'runner_failed'
    assert '명령 실행기 시간 초과' in output  # Codex 원래 답도 남긴다


@pytest.mark.parametrize('stdout', [WORKED, FAILED_EXIT])
def test_runner_that_ran_commands_keeps_codex_result(monkeypatch, tmp_path, stdout):
    """명령이 한 번이라도 끝까지 돌았으면(종료코드가 0 이 아니어도) Codex 판정을 그대로 쓴다."""
    _fake_codex(monkeypatch, stdout)
    _, output = codex_repair.run_repair('p', tmp_path, 60)
    assert _last('RESULT', output) == 'not_fixed'


def _settle_attempt():
    source = Path(__file__).parents[1] / 'supervisor/autofix_watch.py'
    tree = ast.parse(source.read_text(encoding='utf-8'))
    body = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'settle_attempt']
    consts = [
        n
        for n in tree.body
        if isinstance(n, ast.Assign)
        and any(getattr(t, 'id', '') == 'MAX_RUNNER_REFUNDS' for t in n.targets)
    ]
    ns: dict = {}
    exec(compile(ast.Module(body=consts + body, type_ignores=[]), str(source), 'exec'), ns)  # noqa: S102 — 저장소 함수만 시험
    return ns['settle_attempt'], ns['MAX_RUNNER_REFUNDS']


def test_runner_failure_refunds_the_single_attempt_but_not_forever():
    settle, cap = _settle_attempt()
    rec = {'attempts': 1}
    for _ in range(cap):
        settle(rec, 'runner_failed')
        assert rec['attempts'] == 0  # 다음 점검 때 Claude 가 다시 볼 수 있다
        rec['attempts'] += 1  # 다시 시작
    settle(rec, 'runner_failed')
    assert rec['attempts'] == 1  # 한도 넘으면 더 안 돌려준다(무한 반복 방지)


@pytest.mark.parametrize('result', ['not_fixed', 'fixed_requeued', 'needs_user', 'unknown'])
def test_real_results_still_count_as_the_attempt(result):
    settle, _ = _settle_attempt()
    rec = {'attempts': 1}
    settle(rec, result)
    assert rec == {'attempts': 1}
