"""Build a single fixed Windows review. Never launch automatically on import or retry."""

import hashlib
import json
import os
import re
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from samba_agent.agents.skydive_enuri import TTL, ScreenRequest, _parse_receipt, _require, _unique

SOURCES = Path(__file__).resolve().with_name('skydive_windows')
PINS = {
    'Composer.cs': '0c22bb5ae7bf73e5c9665a6bf9bd0fea7ad1e25cdfe4b61fe3a6d1180dbc2d59',
    'Desktop.cs': 'd62d8eaabc3b9f04c014e33c2194f935c7e98321a9293e1d65962ffd2152d581',
    'Interop.cs': '937c537f304d5edd8d038e333ba7ca0f01922cffb058502cb30874fddfebe7cf',
    'LiveBridge.cs': 'a356b573aebae1b6c28ad6fb35653be3fbcb00d593a889f92cb1ad934fb0a901',
    'Receipt.cs': 'a354836dedc5829de9f39a699c9cf73d76a91cbecf4e11ebd878e302ce1dc27a',
    'run-once.ps1': '0d01b4bce997e6b8acd8e6de02d96545bb7ad49a472d39fe52f30a7f4fe070d5',
    'Trial.cs': '2b85b24bdb584a27c4ea48ca9049c2e6c7f11fd100abd05287b52c7776991577',
}
CSC = Path('C:/Windows/Microsoft.NET/Framework64/v4.0.30319/csc.exe')
POWERSHELL = Path('C:/Windows/System32/WindowsPowerShell/v1.0/powershell.exe')


def _valid_request(request: ScreenRequest) -> None:
    _require(type(request) is ScreenRequest)
    _require(
        type(request.request_id) is str
        and re.fullmatch('[a-f0-9]{32}', request.request_id) is not None
    )
    now = time.time()
    _require(type(request.expires_unix) is int and now < request.expires_unix <= now + TTL)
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
    _run(folder, *compile_args, *gui, '/out:SambaCheck01A28D24.exe', 'Receipt.cs')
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
        'OneShot.cs',
    )
    runner = _source('run-once.ps1').replace('__ID__', request.request_id)
    for template, binary in [
        ('__FORM_SHA__', 'SambaCheck01A28D24.exe'),
        ('__TRIAL_SHA__', 'SambaTrial.exe'),
    ]:
        runner = runner.replace(
            template, hashlib.sha256((folder / binary).read_bytes()).hexdigest().upper()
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
    _require(stages[-4:] == ['order_review_v1', 'result', 'post', 'cleanup'])
    _require(len(rows) >= 7 and all(stage == 'status' for stage in stages[2:-4]))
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
            for r in rows[2:-4]
        )
    )
    _require(rows[-5]['data'] in ('ready', 'collapsed') and rows[-4]['data'] is True)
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
    _require(work['verified'] is True)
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
    _parse_receipt(payload, rid)
    return payload


@dataclass(frozen=True)
class WindowsDecisionExchange:
    """Only a trusted local caller may supply per-job approval for sharing and Windows UAC."""

    root: Path
    approve_once: Callable[[ScreenRequest], bool] | None = None

    def __call__(self, request: ScreenRequest) -> str:
        _valid_request(request)
        _require(self.approve_once is not None)
        root = self.root / 'decision-runs'
        root.mkdir(exist_ok=True)
        _require(root.resolve() == root and not root.is_symlink())
        folder = root / request.request_id
        folder.mkdir(exist_ok=False)
        # A veto, timeout, crash or lost response consumes this ID too.
        _require(self.approve_once(request) is True)
        _valid_request(request)
        try:
            _compile(folder, request)
            _valid_request(request)
            _run(
                folder,
                POWERSHELL,
                '-NoProfile',
                '-NonInteractive',
                '-File',
                folder / 'run.ps1',
                timeout=155,
            )
            return collect(folder, request)
        finally:
            for name in (
                'Interop.exe',
                'UIA.dll',
                'SambaCheck01A28D24.exe',
                'SambaTrial.exe',
                'OneShot.cs',
                'run.ps1',
            ):
                (folder / name).unlink(missing_ok=True)
