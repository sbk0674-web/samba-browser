"""기존 수리 보호 검사 뒤, 사용자가 승인한 Codex 수리를 한 번 실행한다."""

import json
import os
import shutil
import signal
import subprocess
import tempfile
import tomllib
from pathlib import Path

from samba_agent.llm.auth import env_value
from samba_agent.repair.policy import CODEX_REPAIR_MODEL, REPAIR_EFFORT


class RepairProcessUncertain(RuntimeError):
    """실행 종료가 확인되지 않음 — 감독자는 수리 잠금을 유지해야 한다."""


# 셸 명령을 하나도 끝까지 못 돌린 실행 — 원인을 볼 수 없었으니 주문 수리 시도로 치지 않는다(autofix_watch 가 시도를 돌려준다).
RUNNER_FAILED = 'runner_failed'


def _ran_any_command(stdout: str) -> bool:
    """--json 기록에 끝까지 돈 셸 명령(종료코드가 숫자)이 하나라도 있는가.

    2026-12-04: 하네스(andrew SSH 세션)가 띄운 Codex 는 elevated 샌드박스 명령 실행기가 아예 뜨지 않아
    `cat` 같은 명령도 전부 멈췄고(샌드박스 로그에 실행기 기록 0건), Codex 는 '명령 실행기 시간 초과'로 not_fixed 를 냈다.
    """
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        item = event.get('item') if isinstance(event, dict) else None
        if (
            event.get('type') == 'item.completed'
            and isinstance(item, dict)
            and item.get('type') == 'command_execution'
            and isinstance(item.get('exit_code'), int)
            and not isinstance(item.get('exit_code'), bool)
        ):
            return True
    return False


def _mark_runner_failed(answer: str) -> str:
    """Codex 원래 답은 남기고, 맨 끝 RESULT/SUMMARY 를 runner_failed 로 덮는다(감독자는 마지막 줄을 읽는다)."""
    return (
        answer.rstrip()
        + f'\n\nRESULT: {RUNNER_FAILED}\n'
        + 'SUMMARY: Codex 명령 실행기가 명령을 하나도 못 돌려 원인을 못 봤다 — 수리 시도로 치지 않는다\n'
    )


def _windows_sandbox_config() -> list[str]:
    """전체 사용자 설정 대신, 이 PC에 이미 설정된 Windows 샌드박스 방식만 보존한다."""
    home = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex')
    try:
        saved = tomllib.loads((home / 'config.toml').read_text(encoding='utf-8-sig'))
    except (OSError, ValueError):
        return []
    mode = saved.get('windows', {}).get('sandbox')
    if mode not in ('elevated', 'unelevated'):
        return []
    return ['-c', f'windows.sandbox="{mode}"']


def _stop_owned_process(process: subprocess.Popen) -> None:
    """시간이 초과된 이 실행기의 자식만 종료한다."""
    if os.name == 'nt':
        subprocess.run(
            ['taskkill', '/PID', str(process.pid), '/T', '/F'],
            capture_output=True,
            check=False,
            timeout=20,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
    else:
        os.killpg(process.pid, signal.SIGTERM)


def run_repair(prompt: str, root: Path, timeout_s: int) -> tuple[int, str]:
    """원문은 stdin, 결과는 임시 파일. 주문당 한도·결제 보호는 호출 전 supervisor가 검사한다."""
    configured = env_value('SAMBA_CODEX_EXECUTABLE')
    if configured and os.name == 'nt':
        path = Path(configured)
        if not path.is_absolute() or path.suffix.lower() != '.exe':
            return 1, 'RESULT: not_fixed\nSUMMARY: Codex 실행 경로는 절대경로 native exe여야 함'
    executable = configured or shutil.which('codex.exe' if os.name == 'nt' else 'codex')
    if not executable:
        return 1, 'RESULT: not_fixed\nSUMMARY: Codex 실행 파일 없음'
    with tempfile.TemporaryDirectory(prefix='samba-repair-') as directory:
        output = Path(directory) / 'result.txt'
        cmd = [
            executable,
            'exec',
            '--ignore-user-config',
            '--ephemeral',
            '-C',
            str(root),
            '-s',
            'workspace-write',
            '-m',
            CODEX_REPAIR_MODEL,
            '-c',
            f'model_reasoning_effort="{REPAIR_EFFORT}"',
            '-c',
            'approval_policy="never"',
            '-c',
            'sandbox_workspace_write.network_access=true',
            '-c',
            'web_search="disabled"',
            '-o',
            str(output),
            '--json',
        ]
        if os.name == 'nt':
            cmd += _windows_sandbox_config()
        for feature in (
            'apps',
            'multi_agent',
            'hooks',
            'plugins',
            'remote_plugin',
            'memories',
            'browser_use',
            'computer_use',
        ):
            cmd += ['--disable', feature]
        cmd += ['-']
        prompt = '\n'.join(
            line for line in prompt.splitlines() if not line.startswith('7. 고친 파일은')
        )
        instruction = (
            '사용자가 2026-12-03 Codex가 이 하네스의 막힌 수리를 직접 해결하라고 명시했다. '
            '이번 작업은 AGENTS.md의 Codex 제외 규칙에 대한 사용자 지시 예외다. '
            '다른 세션의 변경을 보존하고 이번 주문 원인만 고쳐라. 커밋·푸시·배포하지 마라. '
            '결제·주소·옵션 보호를 약화하지 마라. 결제 미확정은 재결제하지 마라. '
            '소싱처 결제는 하네스만 수행하며 수리 실행기가 직접 결제하지 않는다. '
            '마지막 답은 반드시 RESULT: 상태와 SUMMARY: 한 줄 형식을 지켜라.\n\n' + prompt
        )
        process = None
        try:
            process = subprocess.Popen(
                cmd,
                cwd=str(root),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding='utf-8',
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
                start_new_session=os.name != 'nt',
            )
            stdout, _ = process.communicate(input=instruction, timeout=timeout_s)
        except subprocess.TimeoutExpired:
            if process is not None:
                try:
                    _stop_owned_process(process)
                except (OSError, subprocess.TimeoutExpired):
                    pass
                try:
                    process.communicate(timeout=20)
                except subprocess.TimeoutExpired:
                    raise RepairProcessUncertain('Codex 수리 종료 미확인 — 잠금 유지') from None
                if process.returncode is None:
                    raise RepairProcessUncertain('Codex 수리 종료 미확인 — 잠금 유지')
            return 124, 'RESULT: not_fixed\nSUMMARY: Codex 수리 시간 초과'
        except OSError as exc:
            return 1, f'RESULT: not_fixed\nSUMMARY: Codex 실행 실패({type(exc).__name__})'
        if output.exists():
            answer = output.read_text(encoding='utf-8')
            if not _ran_any_command(stdout or ''):
                return process.returncode, _mark_runner_failed(answer)
            return process.returncode, answer
        return process.returncode or 1, 'RESULT: not_fixed\nSUMMARY: Codex 수리 결과 없음'
