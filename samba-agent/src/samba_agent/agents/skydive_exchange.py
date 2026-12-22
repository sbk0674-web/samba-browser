"""Build a single fixed Windows review. Never launch automatically on import or retry."""

import hashlib
import json
import os
import re
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from samba_agent.agents.skydive_enuri import ScreenRequest, _parse_receipt, _require, _unique

SOURCES = Path(__file__).resolve().with_name('skydive_windows')
PINS = {
    'Composer.cs': 'db0123d17ec18ed96b5b02d5a329a2603af6743a9b852e4c991b161623c96967',
    'Desktop.cs': 'ef619b1f440d1bd7f84c7dfa45156c3b584a5565b08d43986886ce8135de3522',
    'Interop.cs': '937c537f304d5edd8d038e333ba7ca0f01922cffb058502cb30874fddfebe7cf',
    'LiveBridge.cs': 'abb740c67ff8a2bbdd46028c31947f0fe09eae277834d38db2fb1044e65e9c46',
    'Receipt.cs': 'ad9e9540591820de02160b4e79886f571326fa12490bba2f93503dc165af9b30',
    'run-once.ps1': 'f11f5f182d3ffac2ffb20f01dd9ccf2eba93a9023b1ba31cb83854fdad7ac0ba',
    'Trial.cs': '00f031d543b85345a7e928322070ce8c3bec80786ed1440ac898783d2a68ddc5',
}
CSC = Path('C:/Windows/Microsoft.NET/Framework64/v4.0.30319/csc.exe')
POWERSHELL = Path('C:/Windows/System32/WindowsPowerShell/v1.0/powershell.exe')


def _valid_request(request: ScreenRequest) -> None:
    from samba_agent.agents.skydive_checkout import CheckoutRequest
    from samba_agent.agents.skydive_order import OrderRequest

    _require(type(request) in (ScreenRequest, CheckoutRequest, OrderRequest))
    _require(
        type(request.request_id) is str
        and re.fullmatch('[a-f0-9]{32}', request.request_id) is not None
    )
    now = time.time()
    _require(type(request.expires_unix) is int and now < request.expires_unix <= now + request.ttl)
    _require(len(request.instruction()) <= 850)


def _source(file: str) -> str:
    raw = (SOURCES / file).read_bytes().replace(b'\r\n', b'\n')
    _require(hashlib.sha256(raw).hexdigest() == PINS[file])
    return raw.decode('utf8')


def _run(folder: Path, *args: str | Path, timeout: int = 25) -> None:
    # PowerShell 7 can pass an incompatible module search path to Windows PowerShell.
    # Scope the Windows built-in modules to this child only.
    env = None
    if args[0] == POWERSHELL:
        env = os.environ.copy()
        env['PSModulePath'] = str(POWERSHELL.parent / 'Modules')
    subprocess.run(
        args,
        executable=args[0],
        env=env,
        cwd=folder,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW,
        timeout=timeout,
        check=True,
    )


def close_leftover_app(root: Path) -> None:
    """비교 시작 전 — 지난 실행 뒤 혼자 남은 Skydive 앱(관리자 권한)만 닫는다.

    검사기(SambaTrial·SkydiveBridge·SambaCheck)가 하나라도 돌면 진행 중인 실행이라 건드리지 않는다.
    실기 2026-12-22 00:20: 정리 뒤 Skydive 가 다시 떠 있어 다음 주문이 모두 '실행 중'으로 멈췄다.
    """
    _run(
        root,
        POWERSHELL,
        '-NoProfile',
        '-NonInteractive',
        '-Command',
        "$ErrorActionPreference='Stop'; "
        "if (@(Get-Process | Where-Object ProcessName -in 'SambaCheck01A28D24','SambaTrial','SkydiveBridge').Count) { exit 0 }; "
        "$left=@(Get-Process -Name 'Skydive' -ErrorAction SilentlyContinue); if (-not $left.Count) { exit 0 }; "
        "$ids=($left | ForEach-Object { '/PID ' + $_.Id }) -join ' '; "
        "$k=Start-Process -FilePath \"$env:SystemRoot\\System32\\taskkill.exe\" -ArgumentList ($ids + ' /F') "
        "-Verb RunAs -WindowStyle Hidden -PassThru -Wait; "
        "for ($i=0; $i -lt 20 -and @(Get-Process -Name 'Skydive' -ErrorAction SilentlyContinue).Count; $i++) { Start-Sleep -Milliseconds 250 }",
        timeout=40,
    )


def check_idle(root: Path) -> None:
    # Enumerate before opening any browser tabs. HasExited can be true while
    # Windows still lists a thread and the process handle is unsignalled.
    _run(
        root,
        POWERSHELL,
        '-NoProfile',
        '-NonInteractive',
        '-Command',
        "$ErrorActionPreference='Stop'; "
        'if (@(Get-Process | Where-Object ProcessName -in '
        "'Skydive','SambaCheck01A28D24','SambaTrial','SkydiveBridge').Count) { exit 16 }",
    )


def _compile(folder: Path, request: ScreenRequest) -> None:
    _valid_request(request)
    _require(folder.resolve() == folder and not any(folder.iterdir()))
    for name in PINS:
        if name in ('Trial.cs', 'run-once.ps1'):
            continue
        (folder / name).write_text(_source(name), encoding='utf8')
    # Only validated model, size and random hex ID may vary. No raw prompt or seller text at this boundary.
    prompt = request.instruction()
    _require(re.fullmatch(r'[A-Za-z0-9 .,\-]{1,850}', prompt) is not None)
    code = (
        _source('Trial.cs')
        .replace('__ID__', request.request_id)
        .replace('__INSTRUCTION__', prompt)
        .replace('__EXPIRES__', str(request.expires_unix))
        .replace('__SECONDS__', str(request.seconds))
        .replace('__WATCHDOG_MS__', str((request.seconds + 55) * 1000))
    )
    (folder / 'OneShot.cs').write_text(code, encoding='utf8')
    compile_args = (
        CSC,
        '/nologo',
        '/platform:x64',
        '/warnaserror+',
        '/optimize+',
        '/codepage:65001',
    )
    _run(folder, *compile_args, '/out:Interop.exe', 'Interop.cs')
    _run(folder, folder / 'Interop.exe')
    gui = ('/r:System.Windows.Forms.dll', '/r:System.Drawing.dll')
    _run(
        folder,
        *compile_args,
        *gui,
        '/target:winexe',
        '/r:System.Web.Extensions.dll',
        '/link:UIA.dll',
        '/out:SambaTrial.exe',
        'Composer.cs',
        'Desktop.cs',
        'LiveBridge.cs',
        'Receipt.cs',
        'OneShot.cs',
    )
    runner = _source('run-once.ps1').replace('__ID__', request.request_id)
    runner = runner.replace('__RECEIVER_PID__', str(os.getpid()))
    runner = runner.replace('__WAIT_MS__', str((request.seconds + 10) * 1000))
    runner = runner.replace(
        '__TRIAL_SHA__',
        hashlib.sha256((folder / 'SambaTrial.exe').read_bytes()).hexdigest().upper(),
    )
    (folder / 'run.ps1').write_text(runner, encoding='utf-8-sig')


def _read(path: Path) -> str:
    _require(not path.is_symlink() and path.is_file())
    with path.open('rb') as stream:
        buf = stream.read(32769)
    _require(len(buf) <= 32768)
    return buf.decode('utf-8-sig')


def collect(folder: Path, request: ScreenRequest) -> str:
    """Parse one run in its own newly created directory, with the single visible Skydive answer."""
    _valid_request(request)
    rid = request.request_id

    def parse(s: str) -> dict:
        row = json.loads(s, object_pairs_hook=_unique)
        _require(type(row) is dict and row.get('id') == rid)
        return row

    init = parse(_read(folder / 'reserved.json'))
    end = parse(_read(folder / 'outcome.json'))
    _require(init['activated'] is False and init['receipt'] is False and init['uac'] is False)
    for n in (init['initial'], end['initial'], end['remaining'], end['bridge_exit']):
        _require(type(n) is int and n == 0)
    _require('error' not in end and end['uac'] is True and end['activated'] is True)
    _require(end['receipt'] is True)
    _require(
        type(end['client_pid']) is int
        and end['client_pid'] > 0
        and end['client_pid'] != end['receiver_pid']
    )
    rows = [parse(line) for line in _read(folder / 'bridge.jsonl').splitlines()]
    stages = [r['stage'] for r in rows]
    _require(stages[:2] == ['armed', 'started'] and rows[0]['data'] is True)
    _require(stages[-5:] == ['order_review_v1', 'working', 'result', 'post', 'cleanup'])
    _require(len(rows) >= 8 and all(stage == 'status' for stage in stages[2:-5]))
    _require(
        all(
            r['data']
            in (
                'skydive_not_open',
                'composer_not_open',
                'controls_unavailable',
                'window_unavailable',
                'draft_present',  # waiting only, final readiness still required
                'ready',
                'collapsed',
            )
            for r in rows[2:-5]
        )
    )
    _require(
        rows[-6]['data'] in ('ready', 'collapsed')
        and rows[-5]['data'] is True
        and rows[-4]['data'] is True
    )
    start, work, post, cleanup = (rows[i]['data'] for i in (1, -3, -2, -1))
    for pid in (start['pid'], cleanup['pid'], end['receiver_pid']):
        _require(type(pid) is int and pid > 0)
    _require(start['verified'] is True and start['pid'] == cleanup['pid'] != end['receiver_pid'])
    _require(work['state'] == 'verified' and work['stop_sent'] is False)
    _require(
        post in ('ready', 'collapsed')
        and type(cleanup['remaining']) is int
        and cleanup['remaining'] == 0
    )
    _require(
        work['verified'] is True
        and work['tab_received'] is True
        and end['receiver_mode'] == 'browser_tab'
        and end['receiver_pid'] == os.getpid()
    )
    _require(end['client_pid'] != start['pid'])
    payload = json.dumps(
        {
            'kind': 'order_review_v1',
            'id': rid,
            'submitted': work['submitted'] is True and work['attempted'] is True,
            'working_observed': work['working_observed'],
            'task_finished': True,
            'process_exited': cleanup['exited'],
            'verified': work['verified'],
            'receipts': _read(folder / 'receipt.txt').splitlines(),
        }
    )
    _parse_receipt(payload, rid, request.result)
    return payload


@dataclass(frozen=True)
class WindowsDecisionExchange:
    """Only a trusted local caller may supply per-job approval for sharing and Windows UAC."""

    root: Path
    approve_once: Callable[[ScreenRequest], bool] | None = None

    open_tab: Callable | None = None
    reports: list[dict] = field(default_factory=list, init=False, repr=False, compare=False)

    def __call__(self, request: ScreenRequest) -> str:
        from samba_agent.agents.skydive_result_tab import result_tab

        _require(callable(self.open_tab))
        _valid_request(request)
        _require(self.approve_once is not None)
        root = self.root / 'decision-runs'
        root.mkdir(exist_ok=True)
        _require(root.resolve() == root and not root.is_symlink())
        folder = root / request.request_id
        folder.mkdir(exist_ok=False)
        try:
            _compile(folder, request)
            _valid_request(request)
            with result_tab(folder, request, self.open_tab, reports=self.reports) as replies:
                # Reserve once only when the receiver is ready. No launch can precede this lock.
                _require(self.approve_once(request) is True)
                _valid_request(request)
                _run(
                    folder,
                    POWERSHELL,
                    '-NoProfile',
                    '-NonInteractive',
                    '-File',
                    folder / 'run.ps1',
                    timeout=request.seconds + 85,
                )
                _require(replies == [_read(folder / 'receipt.txt')])
            return collect(folder, request)
        finally:
            for name in (
                'Interop.exe',
                'UIA.dll',
                'SambaTrial.exe',
                'OneShot.cs',
                'run.ps1',
            ):
                (folder / name).unlink(missing_ok=True)
