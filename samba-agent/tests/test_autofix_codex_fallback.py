"""자동 수리: Claude Code 가 한도 거절·시작 실패·오류 종료면 Codex CLI 가 한 번 이어서 고친다(사용자 2026-12-07).

오류 종료(정상 종료했지만 종료코드 0 아님·RESULT 줄 없음)는 Claude 의 자식 트리까지 끝났다고 입증될 때만(Windows Job Object
살아 있는 프로세스 0) 넘긴다.
잠금: Claude 가 한 번이라도 떴으면 자식 트리 종료가 입증될 때만 푼다. 입증 못 하면(윈도우 아님·Job 생성·배정 실패·조회 실패·
자식 생존·예외·시간 초과) 결과가 무엇이든(종료코드 0·RESULT 줄 있음 포함) 잠금 유지·needs_user·Codex 금지 — Windows 에서는 부모 claude 가
끝나도 자식 트리(node·bash·python·git)가 살아 코드를 계속 고칠 수 있어, 잠금을 풀면 다음 수리와 겹친다(중복 수리).

실제 Claude·Codex·주문·결제는 하나도 돌리지 않는다 — 저장소 함수만 AST 로 꺼내 가짜 subprocess·가짜 Codex 로 시험한다.
OS 는 실제 플랫폼에 기대지 않고 시험마다 POSIX/Windows 로 명시 모킹한다. 예외: 윈도우에서만 도는 진짜 Job Object 시험은
무해한 python 자식·손자(파일 하나 쓰고 끝남)만 띄운다.
비밀(토큰)은 읽지 않는다 — 가짜 모듈이 빈 목록을 준다.
"""

import ast
import datetime
import json
import ntpath
import os
import re
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

SOURCE = Path(__file__).parents[1] / 'supervisor/autofix_watch.py'
# run_claude 와 그 도우미, 그리고 잠금을 푸는 유일한 호출자 run_order 와 그 잠금 함수들
FUNCS = (
    'run_claude', '_owns_order_lock', '_wait_claude', '_kill_process_tree', '_keep_lock',
    'run_order', 'acquire_lock', 'release_lock', 'lock_is_stale', 'settle_attempt', 'session_reject', 'now_utc',
    '_start_claude', '_claude_tree_exited', '_job_open', '_job_adopt', '_job_active_processes', '_job_close',
    'record_cause', 'cause_key',
)
CONSTS = (
    'REPAIR_MODEL', 'REPAIR_FALLBACK_MODEL', 'REPAIR_EFFORT', 'MAX_ATTEMPTS_PER_ORDER', 'KILL_WAIT_S', 'TASKKILL_WAIT_S',
    'MAX_RUNNER_REFUNDS', 'CREATE_SUSPENDED', 'JOB_EXIT_WAIT_S',
)
ORDER = '2026120700001'


def _load_ns(extra=None, funcs=FUNCS):
    tree = ast.parse(SOURCE.read_text(encoding='utf-8'))
    body = []
    for n in tree.body:
        if isinstance(n, ast.FunctionDef) and n.name in funcs:
            body.append(n)
        elif isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id in CONSTS for t in n.targets):
            body.append(n)
    ns = {
        're': re, 'os': os, 'json': json, 'dt': datetime, 'subprocess': subprocess, 'time': time, '_lock_content': None,
        **(extra or {}),
    }
    exec(compile(ast.Module(body=body, type_ignores=[]), str(SOURCE), 'exec'), ns)  # noqa: S102 — 저장소 함수만 시험
    return ns


# ---- 가짜 프로세스 ------------------------------------------------------------------------


class FakeProc:
    """가짜 Claude 프로세스(실제로 아무것도 띄우지 않는다).

    mode:
      exit       — 정상 종료(rc, out, err)
      timeout    — 시간 초과. kill 하면 부모는 끝나고 남은 출력이 돌아온다. 하지만 자식(child_alive)은 살아 있다
                   (Windows: TerminateProcess 는 부모만 끊고, 자식이 파이프를 물려받지 않았으면 communicate 가 돌아온다)
      hang       — kill 해도 communicate 가 계속 시간 초과(자식이 파이프를 쥐고 있음)
      oserror    — 띄운 뒤 파이프 오류
      interrupt  — 기다리는 중 KeyboardInterrupt
    """

    def __init__(self, mode, rc=0, out='', err='', events=None):
        self.mode, self._rc, self._out, self._err = mode, rc, out, err
        self.killed = False
        self.child_alive = mode != 'exit'  # 시간 초과·오류 때 남은 손자 프로세스(우리가 볼 수 없다)
        self.returncode = None
        self.pid = 424242
        self.events = events if events is not None else []

    def communicate(self, input=None, timeout=None):  # noqa: A002, ARG002
        self.events.append(('communicate', timeout))
        if self.mode == 'exit':
            self.returncode = self._rc
            return self._out, self._err
        if self.mode == 'timeout':
            if not self.killed:
                raise subprocess.TimeoutExpired('claude', timeout)
            self.returncode = 1  # 부모만 끝남
            return 'partial\nRESULT: fixed_requeued\nSUMMARY: 중간 출력', ''
        if self.mode == 'hang':
            raise subprocess.TimeoutExpired('claude', timeout)
        if self.mode == 'oserror':
            raise OSError('pipe broken')
        if self.mode == 'interrupt':
            raise KeyboardInterrupt
        raise AssertionError(self.mode)

    def kill(self):
        self.events.append(('kill', self.pid))
        self.killed = True

    def poll(self):
        return self.returncode


class _OsAs:
    """진짜 os 를 그대로 쓰되 name·environ 만 정한 값으로 보인다 — 시험이 돌아가는 실제 OS 와 무관하게 한쪽 경로를 시험한다."""

    def __init__(self, name, environ):
        self.name, self.environ = name, environ

    def __getattr__(self, attr):
        return getattr(os, attr)


def _no_job_api(*args):
    """POSIX 경로에서는 Job API 가 불리면 안 된다. _job_close(None) 만 허용(아무 일도 안 함)."""
    if args == (None,):
        return None
    raise AssertionError(f'POSIX 경로에서 Windows Job API 호출: {args!r}')


class Harness:
    """run_claude·run_order 를 가짜 환경에서 부른다. 실제 프로세스는 절대 띄우지 않는다.

    nt_job 이 없으면 POSIX, 있으면 Windows 로 os 를 명시적으로 모킹한다(실제 플랫폼에 기대지 않는다).
    """

    def __init__(self, tmp_path, monkeypatch, popen_effect, refused=False, prelock=True, codex_effect=None, nt_job=None):
        self.tmp = tmp_path
        self.lock = tmp_path / 'autofix.lock'
        self.off = tmp_path / 'AUTOFIX_OFF'
        self.content = f'{os.getpid()}|{ORDER}'
        if prelock:
            self.lock.write_text(self.content, encoding='utf-8')
        self.popen_calls = []
        self.run_calls = []
        self.codex_calls = []
        self.procs = []
        self.logs = []
        self.popen_effect = popen_effect

        def fake_popen(cmd, **kw):
            self.popen_calls.append((cmd, kw))
            proc = self.popen_effect(self)  # OSError 를 던지거나 FakeProc 을 준다
            self.procs.append(proc)
            return proc

        def fake_run(cmd, **kw):  # taskkill 등 — 기록만 한다(POSIX 모킹에서는 불리면 안 된다)
            self.run_calls.append((cmd, kw))
            return subprocess.CompletedProcess(cmd, 0, b'', b'')

        fake_sub = types.SimpleNamespace(
            PIPE=subprocess.PIPE,
            DEVNULL=subprocess.DEVNULL,
            TimeoutExpired=subprocess.TimeoutExpired,
            SubprocessError=subprocess.SubprocessError,
            CompletedProcess=subprocess.CompletedProcess,
            Popen=fake_popen,
            run=fake_run,
        )

        def fake_codex(prompt):
            self.codex_calls.append(prompt)
            if codex_effect:
                return codex_effect(self)
            return 0, 'RESULT: not_fixed\nSUMMARY: 모의 Codex'

        auth = types.ModuleType('samba_agent.llm.auth')
        auth.fallback_tokens = lambda: []
        provider = types.ModuleType('samba_agent.ops.repair_provider')
        provider.claude_quota_refused = lambda model, env: refused
        for name in ('samba_agent', 'samba_agent.llm', 'samba_agent.ops'):
            monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
        monkeypatch.setitem(sys.modules, 'samba_agent.llm.auth', auth)
        monkeypatch.setitem(sys.modules, 'samba_agent.ops.repair_provider', provider)

        cand = (ORDER, 'job-1', 'buyer', '옵션 못 찾음', 'OPTION')
        self.ns = _load_ns({
            'subprocess': fake_sub,
            'PROMPT': '{order_no}{agent}{category}{reason}{attempt}{previous}{max_attempts}',
            'LOCK_FILE': self.lock,
            'OFF_FILE': self.off,
            'ROOT': tmp_path,
            'RUN_DIR': tmp_path / 'runs',
            'STATE_FILE': tmp_path / 'autofix_state.json',
            'RUN_TIMEOUT_S': 5,
            '_lock_content': self.content if prelock else None,
            '_run_codex_repair': fake_codex,
            # run_order 앞단(세션·접수 판정·코드 편집 감시)은 통과시킨다 — 여기서 보는 것은 잠금과 수리 경로뿐이다
            'current_session_id': lambda: None,
            '_admission_reject': lambda order_no: None,
            'code_recently_edited': lambda: False,
            '_admit_locked': lambda order_no: ({}, cand),
            'log': self.logs.append,
        })
        self.job = nt_job
        if nt_job is not None:
            # Windows 처럼: os.name 만 'nt', 파일·잠금 함수는 진짜. Job API 는 가짜(FakeJob), 시계도 가짜(실제로 기다리지 않는다)
            self.ns['os'] = _OsAs('nt', environ={'SystemRoot': r'C:\Windows'})
            self.ns['time'] = nt_job.clock
            self.ns['_job_open'] = nt_job.open
            self.ns['_job_adopt'] = nt_job.adopt
            self.ns['_job_active_processes'] = nt_job.active_processes
            self.ns['_job_close'] = nt_job.close
        else:
            # POSIX 처럼: 실제 플랫폼(Windows 포함)과 무관하게 os.name 을 'posix' 로 고정한다 — 진짜 kernel32 Job API 는
            # 절대 부르지 않는다(불리면 시험 실패). 파일·잠금 함수는 진짜.
            self.ns['os'] = _OsAs('posix', environ={})
            self.ns['_job_open'] = self.ns['_job_adopt'] = self.ns['_job_active_processes'] = _no_job_api
            self.ns['_job_close'] = _no_job_api

    def run(self):
        return self.ns['run_claude'](ORDER, 'buyer', '옵션 못 찾음', 'OPTION', 1)

    def run_order(self):
        return self.ns['run_order'](ORDER)

    def state(self):
        return json.loads((self.tmp / 'autofix_state.json').read_text(encoding='utf-8'))


def _start_fails(h):
    raise FileNotFoundError(2, 'No such file or directory', 'claude')


# ---- 시작 OSError 에서만 Codex ---------------------------------------------------------------


def test_claude_start_oserror_falls_back_to_codex_once(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, _start_fails)
    rc, out = h.run()
    assert len(h.popen_calls) == 1  # Claude 는 다시 띄우지 않는다
    assert len(h.codex_calls) == 1  # Codex 는 정확히 한 번
    assert rc == 0
    assert out.startswith('[Claude 시작 실패 → Codex 수리]')
    assert 'FileNotFoundError' in out
    assert re.findall(r'^RESULT:\s*(\S+)', out, re.M)[-1] == 'not_fixed'  # Codex 결과가 최종 결과
    assert h.ns['_lock_content'] == h.content  # 잠금은 평소처럼 run_order 가 푼다


def test_claude_start_permission_error_also_falls_back(tmp_path, monkeypatch):
    def deny(h):
        raise PermissionError(13, 'Permission denied', 'claude')

    h = Harness(tmp_path, monkeypatch, deny)
    h.run()
    assert len(h.codex_calls) == 1


def test_start_oserror_with_off_switch_does_not_run_codex(tmp_path, monkeypatch):
    def off_then_fail(h):
        h.off.write_text('', encoding='utf-8')  # 시작 중에 사용자가 껐다
        raise FileNotFoundError(2, 'No such file or directory', 'claude')

    h = Harness(tmp_path, monkeypatch, off_then_fail)
    rc, out = h.run()
    assert h.codex_calls == []
    assert rc == 1 and re.findall(r'^RESULT:\s*(\S+)', out, re.M)[-1] == 'needs_user'


def test_start_oserror_with_changed_lock_does_not_run_codex(tmp_path, monkeypatch):
    def steal_then_fail(h):
        h.lock.write_text(f'{os.getpid() + 1}|{ORDER}', encoding='utf-8')  # 잠금이 바뀌었다
        raise FileNotFoundError(2, 'No such file or directory', 'claude')

    h = Harness(tmp_path, monkeypatch, steal_then_fail)
    h.run()
    assert h.codex_calls == []


def test_start_oserror_with_replaced_lock_file_does_not_run_codex(tmp_path, monkeypatch):
    def replace_then_fail(h):
        # 같은 내용의 다른 잠금 파일 — 처음 본 그 파일이 아니다(원본이 살아 있을 때 만들어 inode 재사용을 피한다)
        (h.tmp / 'other').write_text(h.content, encoding='utf-8')
        (h.tmp / 'other').replace(h.lock)
        raise FileNotFoundError(2, 'No such file or directory', 'claude')

    h = Harness(tmp_path, monkeypatch, replace_then_fail)
    h.run()
    assert h.codex_calls == []


def test_start_oserror_with_removed_lock_does_not_run_codex(tmp_path, monkeypatch):
    def remove_then_fail(h):
        h.lock.unlink()
        raise FileNotFoundError(2, 'No such file or directory', 'claude')

    h = Harness(tmp_path, monkeypatch, remove_then_fail)
    h.run()
    assert h.codex_calls == []


def test_off_switch_before_start_blocks_everything(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, _start_fails)
    h.off.write_text('', encoding='utf-8')
    rc, out = h.run()
    assert h.popen_calls == [] and h.codex_calls == []
    assert rc == 1 and 'RESULT: needs_user' in out


def test_lock_not_owned_before_start_blocks_everything(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, _start_fails)
    h.lock.write_text('999999|other', encoding='utf-8')
    rc, out = h.run()
    assert h.popen_calls == [] and h.codex_calls == []
    assert 'RESULT: needs_user' in out


def test_quota_refused_runs_codex_without_starting_claude(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, _start_fails, refused=True)
    rc, out = h.run()
    assert h.popen_calls == []
    assert len(h.codex_calls) == 1
    assert out.startswith('[Claude 한도 거절 → Codex 수리]')


# ---- Claude 가 떴으면 Codex 금지 ------------------------------------------------------------


@pytest.mark.parametrize('rc,out,err', [
    (1, '', 'Invalid API key · Please run /login'),
    (2, 'Claude AI usage limit reached', ''),
    (1, 'RESULT: not_fixed\nSUMMARY: 못 고침', ''),
    (0, '작업 끝(결과 줄 없음)', ''),
    (124, '', ''),
])
def test_claude_started_and_exited_never_runs_codex(tmp_path, monkeypatch, rc, out, err):
    """POSIX: 부모가 끝났어도 자식 트리 종료를 입증할 길이 없다 — 결과 줄·종료코드 0 이어도 잠금 유지·needs_user."""
    h = Harness(tmp_path, monkeypatch, lambda h: FakeProc('exit', rc=rc, out=out, err=err))
    got_rc, got = h.run()
    assert h.codex_calls == []  # 오류 종료여도 Claude 가 이미 손댔을 수 있다
    assert len(h.popen_calls) == 1
    assert got_rc == rc and got.startswith(out)
    assert _result(got) == 'needs_user' and '윈도우가 아님' in got
    assert h.ns['_lock_content'] is None  # 자식 0 을 추측하지 않는다 — release_lock 이 지우지 않는다


def test_normal_exit_releases_lock_through_run_order(tmp_path, monkeypatch):
    """Windows·Job 살아 있는 프로세스 0 으로 입증된 정상 종료만 잠금을 푼다."""
    job = FakeJob(active=(0,))
    h = Harness(
        tmp_path, monkeypatch, lambda h: FakeProc('exit', rc=0, out='RESULT: fixed_requeued\nSUMMARY: 고침', events=h.job.events),
        prelock=False, nt_job=job,
    )
    rc, msg = h.run_order()
    assert rc == 0 and 'fixed_requeued' in msg
    assert not h.lock.exists() and job.queries >= 1
    assert h.logs[-1]['event'] == 'done' and h.logs[-1]['lock_kept'] is False


def test_posix_normal_exit_keeps_lock_through_run_order(tmp_path, monkeypatch):
    """POSIX 정상 종료(fixed_requeued)도 자식 종료 입증이 없으니 잠금이 남고 결과는 needs_user 다."""
    h = Harness(tmp_path, monkeypatch, lambda h: FakeProc('exit', rc=0, out='RESULT: fixed_requeued\nSUMMARY: 고침'), prelock=False)
    rc, msg = h.run_order()
    assert rc == 0 and '잠금 유지' in msg
    assert h.lock.read_text(encoding='utf-8') == h.content
    assert h.logs[-1]['result'] == 'needs_user' and h.logs[-1]['lock_kept'] is True


# ---- 시간 초과·종료 미확인: 잠금 유지, Codex 금지 ----------------------------------------------


@pytest.mark.parametrize('mode', ['timeout', 'hang', 'oserror'])
def test_unconfirmed_exit_keeps_lock_and_skips_codex(tmp_path, monkeypatch, mode):
    h = Harness(tmp_path, monkeypatch, lambda h: FakeProc(mode))
    rc, out = h.run()
    assert h.codex_calls == []
    assert len(h.popen_calls) == 1  # 두 번째 Claude 도 띄우지 않는다
    assert h.procs[0].killed  # 끊어는 본다(최선)
    assert rc == 124
    # 중간 출력의 RESULT 줄(fixed_requeued)이 아니라 마지막의 needs_user 가 결과로 읽혀야 한다
    assert re.findall(r'^RESULT:\s*(\S+)', out, re.M)[-1] == 'needs_user'
    assert h.ns['_lock_content'] is None  # release_lock 이 잠금을 지우지 않는다
    assert h.lock.read_text(encoding='utf-8') == h.content


def test_timeout_parent_exit_is_not_proof_child_tree_exited(tmp_path, monkeypatch):
    """시간 초과로 끊은 부모는 끝났지만(communicate 가 돌아옴) 자식은 살아 있다 — run_order 뒤에도 잠금이 남아야 한다."""
    h = Harness(tmp_path, monkeypatch, lambda h: FakeProc('timeout'), prelock=False)
    rc, msg = h.run_order()
    proc = h.procs[0]
    assert proc.killed and proc.returncode is not None  # 부모 종료는 확인됐다
    assert proc.child_alive  # 그래도 자식은 살아 있을 수 있다(우리는 볼 수 없다)
    assert h.codex_calls == []
    assert h.lock.exists() and h.lock.read_text(encoding='utf-8') == h.content  # 잠금 유지
    assert '잠금 유지' in msg
    done = h.logs[-1]
    assert done['event'] == 'done' and done['result'] == 'needs_user' and done['lock_kept'] is True
    rec = h.state()['orders'][ORDER]
    assert rec['attempts'] == 1 and rec['result'] == 'needs_user'  # 시도 횟수를 돌려주지 않는다(재시도 금지)


def test_kept_lock_blocks_second_repair(tmp_path, monkeypatch):
    """중복 수리 방지: 종료 미확인으로 남은 잠금 때문에 다음 수리는 시작조차 못 한다."""
    h = Harness(tmp_path, monkeypatch, lambda h: FakeProc('timeout'), prelock=False)
    h.run_order()
    rc, msg = h.run_order()
    assert rc == 3 and '다른 자동 수리가 돌고 있다' in msg
    assert len(h.popen_calls) == 1 and h.codex_calls == []
    assert h.lock.read_text(encoding='utf-8') == h.content


@pytest.mark.parametrize('mode', ['hang', 'oserror'])
def test_unconfirmed_exit_keeps_lock_through_run_order(tmp_path, monkeypatch, mode):
    h = Harness(tmp_path, monkeypatch, lambda h, m=mode: FakeProc(m), prelock=False)
    h.run_order()
    assert h.lock.exists() and h.codex_calls == []
    assert h.logs[-1]['lock_kept'] is True


def test_interrupt_while_waiting_keeps_lock(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, lambda h: FakeProc('interrupt'), prelock=False)
    with pytest.raises(KeyboardInterrupt):
        h.run_order()
    assert h.procs[0].killed
    assert h.lock.exists() and h.lock.read_text(encoding='utf-8') == h.content  # finally: release_lock 이 지우지 않았다
    assert h.codex_calls == []


def test_timeout_on_posix_does_not_call_taskkill(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, lambda h: FakeProc('timeout'))
    assert h.ns['os'].name == 'posix'  # 실제 OS 가 Windows 여도 POSIX 로 모킹됐다
    rc, out = h.run()
    assert h.run_calls == []  # taskkill 없음
    assert h.procs[0].killed and rc == 124 and _result(out) == 'needs_user'
    assert h.popen_calls[0][1]['creationflags'] & h.ns['CREATE_SUSPENDED'] == 0  # Job 없음 → 멈춘 채 만들지 않는다
    assert h.ns['_lock_content'] is None  # 잠금 유지


# ---- Windows 자식 트리 끊기(최선) — 성공해도 잠금 유지 -------------------------------------------


def _windows_ns(run_effect, events):
    fake_os = types.SimpleNamespace(name='nt', path=ntpath, environ={'SystemRoot': r'C:\Windows'})

    def fake_run(cmd, **kw):
        events.append(('run', cmd, kw.get('timeout')))
        return run_effect(cmd)

    fake_sub = types.SimpleNamespace(
        TimeoutExpired=subprocess.TimeoutExpired, SubprocessError=subprocess.SubprocessError, run=fake_run,
    )
    return _load_ns({'os': fake_os, 'subprocess': fake_sub, 'RUN_TIMEOUT_S': 5}, funcs=('_wait_claude', '_kill_process_tree'))


def test_windows_timeout_kills_tree_before_parent_and_stays_unconfirmed():
    events = []
    ns = _windows_ns(lambda cmd: subprocess.CompletedProcess(cmd, 0, b'', b''), events)
    proc = FakeProc('timeout', events=events)
    exited, rc, out = ns['_wait_claude'](proc)
    runs = [e for e in events if e[0] == 'run']
    assert len(runs) == 1
    cmd = runs[0][1]
    assert cmd[0].lower().endswith('taskkill.exe') and cmd[1:] == ['/T', '/F', '/PID', '424242']
    assert runs[0][2] == ns['TASKKILL_WAIT_S']
    kinds = [e[0] for e in events]
    assert kinds.index('run') < kinds.index('kill')  # 부모가 살아 있을 때 트리를 먼저 끊는다
    assert exited is False and rc == 124  # taskkill 이 성공해도 종료 증거가 아니다
    assert out.endswith('[시간 초과]')


@pytest.mark.parametrize('exc', [OSError('no taskkill'), subprocess.TimeoutExpired('taskkill', 30)])
def test_windows_taskkill_failure_still_kills_parent_and_stays_unconfirmed(exc):
    events = []

    def boom(cmd):
        raise exc

    ns = _windows_ns(boom, events)
    proc = FakeProc('hang', events=events)
    exited, rc, _ = ns['_wait_claude'](proc)
    assert proc.killed
    assert exited is False and rc == 124


# ---- Codex 쪽 종료 미확인도 잠금 유지 ------------------------------------------------------------


def _codex_ns(monkeypatch, run_repair):
    mod = types.ModuleType('samba_agent.ops.codex_repair')

    class RepairProcessUncertain(Exception):
        pass

    mod.RepairProcessUncertain = RepairProcessUncertain
    mod.run_repair = lambda prompt, root, timeout: run_repair(RepairProcessUncertain)
    for name in ('samba_agent', 'samba_agent.ops'):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    monkeypatch.setitem(sys.modules, 'samba_agent.ops.codex_repair', mod)
    return _load_ns({'ROOT': Path('.'), 'RUN_TIMEOUT_S': 5, '_lock_content': 'mine'}, funcs=('_run_codex_repair', '_keep_lock'))


def test_codex_normal_return_keeps_lock_ownership(monkeypatch):
    ns = _codex_ns(monkeypatch, lambda U: (0, 'RESULT: fixed_requeued\nSUMMARY: ok'))
    assert ns['_run_codex_repair']('p')[0] == 0
    assert ns['_lock_content'] == 'mine'


def test_codex_uncertain_keeps_lock(monkeypatch):
    def uncertain(U):
        raise U('still running')

    ns = _codex_ns(monkeypatch, uncertain)
    rc, out = ns['_run_codex_repair']('p')
    assert rc == 124 and 'RESULT: needs_user' in out
    assert ns['_lock_content'] is None


def test_codex_unexpected_error_keeps_lock(monkeypatch):
    def broken(U):
        raise RuntimeError('pipe')

    ns = _codex_ns(monkeypatch, broken)
    rc, out = ns['_run_codex_repair']('p')
    assert rc == 124 and re.findall(r'^RESULT:\s*(\S+)', out, re.M)[-1] == 'needs_user'
    assert ns['_lock_content'] is None


def test_codex_interrupt_keeps_lock(monkeypatch):
    def interrupted(U):
        raise KeyboardInterrupt

    ns = _codex_ns(monkeypatch, interrupted)
    with pytest.raises(KeyboardInterrupt):
        ns['_run_codex_repair']('p')
    assert ns['_lock_content'] is None


# ---- 설정 보존 -----------------------------------------------------------------------------


def test_repair_settings_unchanged():
    ns = _load_ns(funcs=())
    assert ns['REPAIR_MODEL'] == 'claude-sonnet-5-5'
    assert ns['REPAIR_FALLBACK_MODEL'] == 'claude-sonnet-5-5'
    assert ns['REPAIR_EFFORT'] == 'high'
    assert ns['MAX_ATTEMPTS_PER_ORDER'] == 1


def test_claude_command_unchanged(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, lambda h: FakeProc('exit', rc=0, out='RESULT: not_fixed'))
    h.run()
    cmd, kw = h.popen_calls[0]
    assert cmd[:2] == ['claude', '-p']
    tail = cmd[3:]
    assert tail == [
        '--permission-mode', 'acceptEdits', '--allowedTools', 'Read', 'Edit', 'Write', 'Grep', 'Glob', 'Bash',
        '--model', 'claude-sonnet-5-5', '--effort', 'high', '--fallback-model', 'claude-sonnet-5-5', '--max-turns', '150',
    ]
    assert kw['cwd'] == str(tmp_path)


# ---- Claude 오류 종료 → 자식 트리 종료 입증 시에만 Codex 한 번(사용자 2026-12-07) ----------------------


class FakeClock:
    """가짜 시계 — 실제로 기다리지 않는다."""

    def __init__(self):
        self.t = 0.0
        self.sleeps = []

    def monotonic(self):
        return self.t

    def sleep(self, s):
        self.sleeps.append(s)
        self.t += s


class FakeJob:
    """가짜 Windows Job Object. active: 조회마다 차례로 돌려줄 살아 있는 프로세스 수(마지막 값은 계속, 예외면 던진다).

    adopt_exc: Job 배정 중 던질 예외(Popen 은 이미 성공 — Claude 는 떴다).
    """

    def __init__(self, open_ok=True, adopt_ok=True, active=(0,), adopt_exc=None):
        self.open_ok, self.adopt_ok, self.adopt_exc = open_ok, adopt_ok, adopt_exc
        self.active = list(active)
        self.events = []
        self.clock = FakeClock()
        self.queries = 0
        self.closed = []

    def open(self):
        self.events.append(('open',))
        return 'JOB-H' if self.open_ok else None

    def adopt(self, job, proc):
        self.events.append(('adopt', job, proc.pid))
        if self.adopt_exc is not None:
            raise self.adopt_exc
        return self.adopt_ok

    def active_processes(self, job):
        assert job == 'JOB-H'
        self.queries += 1
        v = self.active.pop(0) if len(self.active) > 1 else self.active[0]
        if isinstance(v, BaseException):
            raise v
        return v

    def close(self, job):
        if job is not None:
            self.closed.append(job)


def _err_exit(rc=1, out='', err='Invalid API key · Please run /login'):
    return lambda h: FakeProc('exit', rc=rc, out=out, err=err, events=h.job.events if h.job else None)


def _result(out):
    return re.findall(r'^RESULT:\s*(\S+)', out, re.M)[-1]


@pytest.mark.parametrize('rc,out,err', [
    (1, '', 'Invalid API key · Please run /login'),  # 로그인 오류
    (2, 'Claude AI usage limit reached', ''),  # 한도
    (1, '', 'Error: Reached max turns'),  # 실행 오류
    (124, '', ''),
])
def test_windows_error_exit_with_tree_proven_runs_codex_once(tmp_path, monkeypatch, rc, out, err):
    job = FakeJob(active=(0,))
    h = Harness(tmp_path, monkeypatch, _err_exit(rc, out, err), nt_job=job)
    got_rc, got = h.run()
    assert len(h.popen_calls) == 1  # Claude 는 다시 띄우지 않는다
    assert len(h.codex_calls) == 1  # Codex 는 정확히 한 번
    assert got.startswith(f'[Claude 오류 종료(종료코드 {rc}) · 자식 트리 종료 확인 → Codex 수리]')
    assert got_rc == 0 and _result(got) == 'not_fixed'  # Codex 결과가 최종 결과
    _, kw = h.popen_calls[0]
    assert kw['creationflags'] == h.ns['CREATE_SUSPENDED']  # 멈춘 채 만들어 Job 에 넣는다
    kinds = [e[0] for e in job.events]
    assert kinds.index('open') < kinds.index('adopt') < kinds.index('communicate')  # 돌기 전에 Job 에 들었다
    assert job.queries >= 1 and job.closed == ['JOB-H']
    assert h.ns['_lock_content'] == h.content  # 잠금은 평소처럼 run_order 가 푼다


def test_windows_children_exit_within_grace_then_codex(tmp_path, monkeypatch):
    job = FakeJob(active=(2, 1, 0))
    h = Harness(tmp_path, monkeypatch, _err_exit(), nt_job=job)
    h.run()
    assert len(h.codex_calls) == 1
    assert job.queries == 3 and sum(job.clock.sleeps) < h.ns['JOB_EXIT_WAIT_S']


def test_windows_error_exit_with_live_children_holds_and_keeps_lock(tmp_path, monkeypatch):
    job = FakeJob(active=(2,))
    h = Harness(tmp_path, monkeypatch, _err_exit(), nt_job=job, prelock=False)
    h.run_order()
    assert h.codex_calls == []
    assert job.clock.t >= h.ns['JOB_EXIT_WAIT_S']  # 정해진 시간만큼 기다려 봤다
    assert job.closed == ['JOB-H']
    done = h.logs[-1]
    assert done['result'] == 'needs_user' and '살아 있다' in done['summary'] and '잠금 유지' in done['summary']
    assert done['lock_kept'] is True  # 자식이 살아 있다고 확인됐다 — 다음 수리와 겹치지 않게 잠금 유지
    assert h.lock.read_text(encoding='utf-8') == h.content
    rc2, msg2 = h.run_order()
    assert rc2 == 3 and '다른 자동 수리가 돌고 있다' in msg2
    assert len(h.popen_calls) == 1 and h.codex_calls == []


@pytest.mark.parametrize('job_kw,why', [
    ({'active': (None,)}, 'Job Object 조회 실패'),
    ({'adopt_ok': False}, 'Job Object 에 넣지 못함'),
    ({'open_ok': False}, 'Job Object 에 넣지 못함'),
])
def test_windows_unprovable_exit_holds_with_reason(tmp_path, monkeypatch, job_kw, why):
    job = FakeJob(**job_kw)
    h = Harness(tmp_path, monkeypatch, _err_exit(rc=1), nt_job=job)
    rc, out = h.run()
    assert h.codex_calls == [] and len(h.popen_calls) == 1
    assert rc == 1 and _result(out) == 'needs_user'
    assert 'Codex 전환 보류' in out and why in out
    if not job.open_ok:
        assert h.popen_calls[0][1]['creationflags'] == 0  # Job 이 없으면 멈춘 채 만들지 않는다(재개할 길이 없다)
        assert not any(e[0] == 'adopt' for e in job.events)
    if not job.adopt_ok:
        assert job.closed == ['JOB-H']
    assert h.ns['_lock_content'] is None  # 자식 트리 종료 미입증 — 잠금 유지(자식이 0 이라고 추측하지 않는다)


def test_posix_error_exit_holds_with_reason(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, lambda h: FakeProc('exit', rc=1, err='Please run /login'))
    assert h.ns['os'].name == 'posix'  # 실제 OS 가 Windows 여도 POSIX 로 모킹됐다
    rc, out = h.run()
    assert h.codex_calls == [] and h.run_calls == []
    assert rc == 1 and _result(out) == 'needs_user' and '윈도우가 아님' in out
    assert h.ns['_lock_content'] is None  # 부모 종료만 확인됐다 — 자식 종료 미입증이라 잠금 유지


@pytest.mark.parametrize('rc,out', [
    (0, '작업 끝(결과 줄 없음)'),  # 성공 종료 — 오류가 아니다
    (1, 'RESULT: not_fixed\nSUMMARY: 못 고침'),  # Claude 가 결과를 보고했다
    (2, 'RESULT: needs_user\nSUMMARY: 사람 필요'),
])
def test_windows_success_or_reported_result_never_runs_codex(tmp_path, monkeypatch, rc, out):
    job = FakeJob(active=(0,))
    h = Harness(tmp_path, monkeypatch, _err_exit(rc, out, ''), nt_job=job)
    got_rc, got = h.run()
    assert h.codex_calls == [] and job.queries >= 1  # 결과가 있어도 자식 트리 종료를 먼저 입증한다
    assert got_rc == rc and got == out
    assert job.closed == ['JOB-H']
    assert h.ns['_lock_content'] == h.content  # 입증됐다 — run_order 가 평소처럼 푼다


@pytest.mark.parametrize('mode', ['timeout', 'hang', 'oserror'])
def test_windows_timeout_always_keeps_lock_even_if_job_empty(tmp_path, monkeypatch, mode):
    """시간 초과·종료 미확인은 Job 이 비었다고 나와도 잠금 유지·Codex 금지(조회조차 하지 않는다)."""
    job = FakeJob(active=(0,))
    h = Harness(tmp_path, monkeypatch, lambda h, m=mode: FakeProc(m, events=h.job.events), nt_job=job, prelock=False)
    h.run_order()
    assert h.codex_calls == [] and job.queries == 0
    assert h.lock.read_text(encoding='utf-8') == h.content
    assert h.logs[-1]['lock_kept'] is True and h.logs[-1]['result'] == 'needs_user'
    assert job.closed == ['JOB-H']
    assert h.run_calls and h.run_calls[0][0][1:] == ['/T', '/F', '/PID', '424242']  # 트리 끊기는 그대로


def test_windows_interrupt_keeps_lock_and_closes_job(tmp_path, monkeypatch):
    job = FakeJob(active=(0,))
    h = Harness(tmp_path, monkeypatch, lambda h: FakeProc('interrupt', events=h.job.events), nt_job=job, prelock=False)
    with pytest.raises(KeyboardInterrupt):
        h.run_order()
    assert h.lock.read_text(encoding='utf-8') == h.content
    assert h.codex_calls == [] and job.queries == 0 and job.closed == ['JOB-H']


def test_windows_off_switch_after_error_exit_blocks_codex(tmp_path, monkeypatch):
    def start_then_off(h):
        h.off.write_text('', encoding='utf-8')  # Claude 가 도는 중에 사용자가 껐다
        return FakeProc('exit', rc=1, err='Please run /login', events=h.job.events)

    h = Harness(tmp_path, monkeypatch, start_then_off, nt_job=FakeJob(active=(0,)))
    _, out = h.run()
    assert h.codex_calls == []
    assert _result(out) == 'needs_user' and 'Codex 전환 중단' in out


def test_windows_lock_changed_after_error_exit_blocks_codex(tmp_path, monkeypatch):
    def start_then_steal(h):
        h.lock.write_text(f'{os.getpid() + 1}|{ORDER}', encoding='utf-8')
        return FakeProc('exit', rc=1, err='Please run /login', events=h.job.events)

    h = Harness(tmp_path, monkeypatch, start_then_steal, nt_job=FakeJob(active=(0,)))
    h.run()
    assert h.codex_calls == []


def test_windows_error_exit_codex_through_run_order(tmp_path, monkeypatch):
    h = Harness(
        tmp_path, monkeypatch, _err_exit(rc=1, err='Claude AI usage limit reached'), nt_job=FakeJob(active=(0,)), prelock=False,
        codex_effect=lambda h: (0, 'RESULT: fixed_requeued\nSUMMARY: Codex 가 고침'),
    )
    rc, msg = h.run_order()
    assert rc == 0 and 'fixed_requeued' in msg
    assert len(h.popen_calls) == 1 and len(h.codex_calls) == 1
    assert not h.lock.exists()  # 둘 다 끝났다 — 평소처럼 푼다
    done = h.logs[-1]
    assert done['result'] == 'fixed_requeued' and done['lock_kept'] is False
    assert h.state()['orders'][ORDER]['attempts'] == 1  # 전환해도 시도는 1번으로 센다


def test_windows_codex_unconfirmed_after_fallback_keeps_lock(tmp_path, monkeypatch):
    def codex_uncertain(h):
        h.ns['_keep_lock']()  # 진짜 _run_codex_repair 가 종료 미확인일 때 하는 일
        return 124, 'RESULT: needs_user\nSUMMARY: Codex 수리 종료 미확인'

    h = Harness(tmp_path, monkeypatch, _err_exit(), nt_job=FakeJob(active=(0,)), prelock=False, codex_effect=codex_uncertain)
    h.run_order()
    assert len(h.codex_calls) == 1
    assert h.lock.read_text(encoding='utf-8') == h.content and h.logs[-1]['lock_kept'] is True


def test_windows_start_oserror_closes_job_and_falls_back(tmp_path, monkeypatch):
    job = FakeJob()
    h = Harness(tmp_path, monkeypatch, _start_fails, nt_job=job)
    _, out = h.run()
    assert len(h.codex_calls) == 1 and out.startswith('[Claude 시작 실패 → Codex 수리]')
    assert job.closed == ['JOB-H'] and not any(e[0] == 'adopt' for e in job.events)


# ---- run_order 전체 회귀: Claude 가 떴으면 자식 트리 종료가 입증될 때만 잠금 해제(사용자 2026-12-07) ----------------


def _exit(rc=0, out='RESULT: fixed_requeued\nSUMMARY: 고침', err=''):
    return lambda h: FakeProc('exit', rc=rc, out=out, err=err, events=h.job.events if h.job else None)


def _mode(mode):
    return lambda h: FakeProc(mode, events=h.job.events if h.job else None)


def _popen_raises(exc):
    def effect(h):
        raise exc

    return effect


# (Claude 쪽 동작, Job(None 이면 POSIX), 마지막 SUMMARY 에 있어야 할 말)
_KEPT = {
    # 결과 줄 있는 정상 종료 + 자식 생존·입증 불가
    'result_children_alive': (_exit(), lambda: FakeJob(active=(2,)), '살아 있다'),
    'rc0_no_result_children_alive': (_exit(out='작업 끝(결과 줄 없음)'), lambda: FakeJob(active=(1,)), '살아 있다'),
    'result_rc1_children_alive': (_exit(rc=1, out='RESULT: not_fixed\nSUMMARY: 못 고침'), lambda: FakeJob(active=(4,)), '살아 있다'),
    'result_query_none': (_exit(), lambda: FakeJob(active=(None,)), 'Job Object 조회 실패'),
    'result_query_raises': (_exit(), lambda: FakeJob(active=(RuntimeError('query boom'),)), '조회 실패(RuntimeError)'),
    'result_query_garbage': (_exit(), lambda: FakeJob(active=(-1,)), 'Job Object 조회 실패'),
    'result_job_open_fail': (_exit(), lambda: FakeJob(open_ok=False), 'Job Object 에 넣지 못함'),
    'result_job_adopt_fail': (_exit(), lambda: FakeJob(adopt_ok=False), 'Job Object 에 넣지 못함'),
    'result_posix': (_exit(), None, '윈도우가 아님'),
    # 실패(오류 종료, 결과 줄 없음) + 입증 불가 — Codex 도 금지
    'error_children_alive': (_exit(rc=1, out='', err='Please run /login'), lambda: FakeJob(active=(3,)), '살아 있다'),
    'error_query_none': (_exit(rc=2, out='Claude AI usage limit reached'), lambda: FakeJob(active=(None,)), '조회 실패'),
    'error_job_open_fail': (_exit(rc=1, out='', err='boom'), lambda: FakeJob(open_ok=False), 'Job Object 에 넣지 못함'),
    'error_posix': (_exit(rc=1, out='', err='Please run /login'), None, '윈도우가 아님'),
    # 시간 초과·대기 오류 — Job 이 비었다고 나와도 잠금 유지
    'timeout_win': (_mode('timeout'), lambda: FakeJob(active=(0,)), '시간 초과'),
    'timeout_posix': (_mode('timeout'), None, '시간 초과'),
    'hang_win': (_mode('hang'), lambda: FakeJob(active=(0,)), '시간 초과'),
    'wait_oserror_win': (_mode('oserror'), lambda: FakeJob(active=(0,)), '종료 미확인'),
    # 떴는지 모르는 시작 오류 — OSError 가 아니거나 Popen 뒤에 난 오류
    'job_adopt_raises_oserror': (_exit(), lambda: FakeJob(adopt_exc=OSError('assign boom')), '시작 중 오류'),
    'job_adopt_raises_runtime': (_exit(), lambda: FakeJob(adopt_exc=RuntimeError('assign boom')), '시작 중 오류'),
    'popen_non_oserror_win': (_popen_raises(ValueError('bad arg')), lambda: FakeJob(), '시작 중 오류'),
    'popen_non_oserror_posix': (_popen_raises(TypeError('bad arg')), None, '시작 중 오류'),
}


@pytest.mark.parametrize('case', sorted(_KEPT))
def test_run_order_keeps_lock_unless_tree_exit_proven(tmp_path, monkeypatch, case):
    """잠금 해제 회귀(run_order 전체): 입증 못 하면 결과 줄·종료코드 0 이어도 잠금 유지·needs_user·Codex 금지, 다음 수리 거부."""
    effect, make_job, why = _KEPT[case]
    job = make_job() if make_job else None
    h = Harness(tmp_path, monkeypatch, effect, nt_job=job, prelock=False)
    rc, msg = h.run_order()
    assert rc == 0 and '잠금 유지' in msg
    assert h.codex_calls == []  # Claude 가 떴을 수 있다 — Codex 전환 금지
    assert len(h.popen_calls) == 1
    assert h.lock.read_text(encoding='utf-8') == h.content  # finally: release_lock 이 지우지 않았다
    done = h.logs[-1]
    assert done['event'] == 'done' and done['lock_kept'] is True
    assert done['result'] == 'needs_user' and why in done['summary'], done['summary']
    out = next((h.tmp / 'runs').iterdir()).read_text(encoding='utf-8')
    assert _result(out) == 'needs_user'  # 중간의 fixed_requeued 가 아니라 needs_user 가 최종
    if job is not None:
        assert job.closed == ['JOB-H'] or not job.open_ok
    if case.startswith('job_adopt_raises'):
        assert h.procs[0].killed and h.run_calls  # 떠 버린 Claude 는 트리째 끊어 본다(최선, 종료 증거 아님)
    rec = h.state()['orders'][ORDER]
    assert rec['attempts'] == 1 and rec['result'] == 'needs_user'
    # 중복 실행 거부: 남은 잠금 때문에 다음 수리는 시작조차 못 한다
    rc2, msg2 = h.run_order()
    assert rc2 == 3 and '다른 자동 수리가 돌고 있다' in msg2
    assert len(h.popen_calls) == 1 and h.codex_calls == []
    assert h.lock.read_text(encoding='utf-8') == h.content
    assert h.state()['orders'][ORDER]['attempts'] == 1


_INTERRUPTS = {
    'wait': (_mode('interrupt'), lambda: FakeJob(active=(0,))),
    'wait_posix': (_mode('interrupt'), None),
    'job_query': (_exit(), lambda: FakeJob(active=(KeyboardInterrupt(),))),
    'job_adopt': (_exit(), lambda: FakeJob(adopt_exc=KeyboardInterrupt())),
    'popen': (_popen_raises(KeyboardInterrupt()), lambda: FakeJob()),
}


@pytest.mark.parametrize('case', sorted(_INTERRUPTS))
def test_run_order_interrupt_anywhere_after_start_keeps_lock(tmp_path, monkeypatch, case):
    effect, make_job = _INTERRUPTS[case]
    job = make_job() if make_job else None
    h = Harness(tmp_path, monkeypatch, effect, nt_job=job, prelock=False)
    with pytest.raises(KeyboardInterrupt):
        h.run_order()
    assert h.codex_calls == []
    assert h.lock.read_text(encoding='utf-8') == h.content
    if job is not None:
        assert job.closed == ['JOB-H']
    rc2, msg2 = h.run_order()
    assert rc2 == 3 and '다른 자동 수리가 돌고 있다' in msg2
    assert len(h.popen_calls) == 1


# (Claude 쪽 동작, Job, Codex 가 불릴 횟수(실행 1번당), Claude 가 떴는가)
_RELEASED = {
    'result_proven': (_exit(), lambda: FakeJob(active=(0,)), 0, True),
    'rc0_no_result_proven': (_exit(out='작업 끝(결과 줄 없음)'), lambda: FakeJob(active=(0,)), 0, True),
    'result_rc1_proven': (_exit(rc=1, out='RESULT: not_fixed\nSUMMARY: 못 고침'), lambda: FakeJob(active=(0,)), 0, True),
    'children_exit_within_grace': (_exit(), lambda: FakeJob(active=(2, 1, 0)), 0, True),
    'error_proven_codex': (_exit(rc=1, out='', err='Please run /login'), lambda: FakeJob(active=(0,)), 1, True),
    'start_oserror_win_codex': (_start_fails, lambda: FakeJob(), 1, False),
    'start_oserror_posix_codex': (_start_fails, None, 1, False),
}


@pytest.mark.parametrize('case', sorted(_RELEASED))
def test_run_order_releases_lock_only_when_proven_or_never_started(tmp_path, monkeypatch, case):
    """입증된 종료(또는 Popen 자체가 OSError 로 실패해 아무것도 안 뜬 경우)만 잠금을 풀고, 다음 수리가 실제로 다시 돈다."""
    effect, make_job, codex_per_run, started = _RELEASED[case]
    job = make_job() if make_job else None
    h = Harness(tmp_path, monkeypatch, effect, nt_job=job, prelock=False)
    rc, msg = h.run_order()
    assert rc == 0 and '잠금 유지' not in msg
    assert not h.lock.exists()
    assert h.logs[-1]['lock_kept'] is False
    assert len(h.codex_calls) == codex_per_run
    if started:
        assert job.queries >= 1  # 정상 결과여도 Job 조회로 트리 종료를 입증했다
    # 잠금이 정말 풀렸다 — 두 번째 수리가 거부되지 않고 다시 돈다
    rc2, msg2 = h.run_order()
    assert rc2 == 0 and '다른 자동 수리가 돌고 있다' not in msg2
    assert len(h.popen_calls) == 2 and len(h.codex_calls) == 2 * codex_per_run
    assert not h.lock.exists()


# ---- Job API 자체(가짜 kernel32·ntdll — 실제 Windows 호출 없음) -------------------------------------


class FakeK32:
    def __init__(self, assign=1, query_ok=1, active=0):
        self.assign, self.query_ok, self.active = assign, query_ok, active
        self.calls = []

    def CreateJobObjectW(self, sa, name):  # noqa: N802
        self.calls.append(('create', sa, name))
        return 1234

    def AssignProcessToJobObject(self, job, h):  # noqa: N802
        self.calls.append(('assign', job, h))
        return self.assign

    def QueryInformationJobObject(self, job, cls, ref, size, ret):  # noqa: N802
        self.calls.append(('query', job, cls, size, ret))
        ref._obj.TotalProcesses = 5
        ref._obj.ActiveProcesses = self.active
        return self.query_ok

    def CloseHandle(self, h):  # noqa: N802
        self.calls.append(('close', h))
        return 1


class FakeNtdll:
    def __init__(self, status=0, calls=None):
        self.status, self.calls = status, calls if calls is not None else []

    def NtResumeProcess(self, h):  # noqa: N802
        self.calls.append(('resume', h))
        return self.status


def _job_api_ns(k, nt):
    return _load_ns({'_win_job_api': lambda: (k, nt)}, funcs=('_job_open', '_job_adopt', '_job_active_processes', '_job_close'))


def _suspended_proc():
    proc = FakeProc('exit')
    proc._handle = 777
    return proc


def test_job_adopt_assigns_before_resume():
    k = FakeK32()
    nt = FakeNtdll(calls=k.calls)
    proc = _suspended_proc()
    assert _job_api_ns(k, nt)['_job_adopt'](1234, proc) is True
    assert k.calls == [('assign', 1234, 777), ('resume', 777)]
    assert not proc.killed


def test_job_adopt_resume_failure_kills_suspended_proc():
    proc = _suspended_proc()
    assert _job_api_ns(FakeK32(), FakeNtdll(status=-1073741823))['_job_adopt'](1234, proc) is False
    assert proc.killed  # 한 줄도 돌지 않은 채 멈춰 있는 Claude — 끊는다


def test_job_adopt_assign_failure_still_resumes_without_proof():
    k = FakeK32(assign=0)
    nt = FakeNtdll(calls=k.calls)
    proc = _suspended_proc()
    assert _job_api_ns(k, nt)['_job_adopt'](1234, proc) is False
    assert ('resume', 777) in k.calls and not proc.killed  # Claude 는 평소처럼 돈다(증명만 없다)


def test_job_active_processes_reads_accounting_struct():
    k = FakeK32(active=3)
    ns = _job_api_ns(k, FakeNtdll())
    assert ns['_job_active_processes'](1234) == 3
    _, job, cls, size, ret = k.calls[-1]
    assert (job, cls, size, ret) == (1234, 1, 48, None)  # JobObjectBasicAccountingInformation, 48바이트


def test_job_active_processes_failure_is_none():
    assert _job_api_ns(FakeK32(query_ok=0), FakeNtdll())['_job_active_processes'](1234) is None

    def broken():
        raise OSError('no kernel32')

    ns = _load_ns({'_win_job_api': broken}, funcs=('_job_open', '_job_active_processes', '_job_close'))
    assert ns['_job_open']() is None and ns['_job_active_processes'](1) is None
    ns['_job_close'](1)  # 예외를 내지 않는다


def test_job_open_and_close():
    k = FakeK32()
    ns = _job_api_ns(k, FakeNtdll())
    assert ns['_job_open']() == 1234
    ns['_job_close'](1234)
    ns['_job_close'](None)
    assert k.calls == [('create', None, None), ('close', 1234)]


def test_real_job_api_fails_soft_off_windows():
    """윈도우가 아니면 진짜 _win_job_api 는 실패한다 — Job 도우미는 예외 없이 '증명 없음'을 돌려준다."""
    if os.name == 'nt':
        pytest.skip('윈도우에서는 진짜 Job 을 만든다')
    ns = _load_ns(funcs=('_win_job_api', '_job_open', '_job_active_processes', '_job_close'))
    assert ns['_job_open']() is None
    assert ns['_job_active_processes'](1) is None
    ns['_job_close'](1)


# ---- 진짜 Windows Job Object(무해한 python 자식·손자만 — Claude·Codex·주문·결제 없음) ----------------------

_GRANDCHILD = r'''
import os, sys, time
d = sys.argv[1]
with open(os.path.join(d, 'grand.pid'), 'w') as f:
    f.write(str(os.getpid()))
end = time.monotonic() + 60  # 시험이 어떻게 끝나든 60초 안에 스스로 끝난다
while not os.path.exists(os.path.join(d, 'release')) and time.monotonic() < end:
    time.sleep(0.1)
'''

_PARENT = r'''
import os, subprocess, sys
d, grand = sys.argv[1], sys.argv[2]
quiet = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
# 손자는 파이프를 물려받지 않는다 — 부모만 끝나도 communicate 가 돌아온다(진짜 Claude 의 node·bash 자식과 같은 상황)
subprocess.Popen([sys.executable, '-c', grand, d], creationflags=0x08000000, **quiet)
try:  # Job 빠져나가기(CREATE_BREAKAWAY_FROM_JOB) 시도 — 허락하지 않았으니 막혀야 한다. 이것도 곧바로 끝나는 무해한 프로세스
    child = subprocess.Popen([sys._base_executable, '-c', grand, d], creationflags=0x01000000 | 0x08000000, **quiet)
    verdict = str(child.pid)
except OSError:
    verdict = 'blocked'
with open(os.path.join(d, 'breakaway'), 'w') as f:
    f.write(verdict)
print('PARENT_DONE')
'''


@pytest.mark.skipif(os.name != 'nt', reason='진짜 Windows Job Object 시험 — 윈도우에서만')
def test_real_windows_job_tracks_grandchild_until_it_exits(tmp_path):
    """진짜 _start_claude 로 무해한 python 부모를 Job 에 넣고, 부모가 띄운 손자가 끝날 때까지 Job 이 센다."""
    ns = _load_ns(
        {'ROOT': tmp_path},
        funcs=(
            '_start_claude', '_claude_tree_exited', '_win_job_api', '_job_open', '_job_adopt', '_job_active_processes', '_job_close',
            '_keep_lock', '_kill_process_tree',
        ),
    )
    cmd = [sys.executable, '-c', _PARENT, str(tmp_path), _GRANDCHILD]
    proc, job = ns['_start_claude'](cmd, dict(os.environ))
    release = tmp_path / 'release'
    try:
        assert job is not None  # 멈춘 채 만들어 Job 에 넣고 재개까지 성공
        out, _ = proc.communicate(timeout=60)
        assert proc.returncode == 0 and 'PARENT_DONE' in out  # 재개돼 끝까지 돌았다
        verdict = (tmp_path / 'breakaway').read_text()
        if verdict != 'blocked':
            # 생성 성공만으로 Job 탈출이라고 판단하지 않는다. 해당 Job 소속을 직접 검사한다.
            import ctypes
            from ctypes import wintypes

            kernel = ctypes.WinDLL('kernel32', use_last_error=True)
            kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
            kernel.OpenProcess.restype = wintypes.HANDLE
            kernel.IsProcessInJob.argtypes = (wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL))
            kernel.IsProcessInJob.restype = wintypes.BOOL
            kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
            handle = kernel.OpenProcess(0x1000, False, int(verdict))
            assert handle, f'자식 프로세스를 열지 못함: {ctypes.get_last_error()}'
            try:
                member = wintypes.BOOL()
                assert kernel.IsProcessInJob(handle, job, ctypes.byref(member)), ctypes.get_last_error()
                assert member.value, 'breakaway 자식이 수리 Job 밖에서 실행됨'
            finally:
                kernel.CloseHandle(handle)
        # 부모는 끝났지만 손자가 살아 있다 — 부모 종료는 트리 종료 증거가 아니다
        assert ns['_job_active_processes'](job) >= 1
        ns['JOB_EXIT_WAIT_S'] = 1
        why = ns['_claude_tree_exited'](job)
        assert why and '살아 있다' in why
        # 손자를 끝내면 Job 이 0 이 된다 — 그때만 종료 입증
        release.write_text('', encoding='utf-8')
        ns['JOB_EXIT_WAIT_S'] = 30
        assert ns['_claude_tree_exited'](job) is None
        assert ns['_job_active_processes'](job) == 0
    finally:
        release.write_text('', encoding='utf-8')  # 손자는 이걸 보고 스스로 끝난다(아니어도 60초 안에 끝난다)
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=30)
        ns['_job_close'](job)
