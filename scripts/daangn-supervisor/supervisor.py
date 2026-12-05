"""Serial Daangn worker. Never terminates a worker, including after a timeout."""
import argparse
import ctypes
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
KST = timezone(timedelta(hours=9))


def stamp():
    return datetime.now(KST).isoformat(timespec='seconds')


def atomic_json(path, data):
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    for attempt in range(4):
        temp = None
        try:
            fd, name = tempfile.mkstemp(prefix=f'.{path.name}.', suffix='.tmp', dir=path.parent)
            temp = Path(name)
            with os.fdopen(fd, 'w', encoding='utf-8') as file:
                file.write(payload)
            os.replace(temp, path)
            return
        except OSError as exc:
            # 일시적인 접근 거부·공유 위반만 총 4회, 대기 합계 0.35초까지 재시도한다.
            if not (isinstance(exc, PermissionError) or getattr(exc, 'winerror', None) in (32, 33)) or attempt == 3:
                raise
            time.sleep(0.05 * 2 ** attempt)
        finally:
            if temp is not None:
                try:
                    temp.unlink(missing_ok=True)
                except OSError:
                    pass  # 자기 임시 파일 정리 실패가 원래 예외를 덮지 않게 한다.


def record_exception(runtime, exc):
    # 예외 문구·로컬 변수·대상 파일 경로에는 비밀이 섞일 수 있어 기록하지 않는다.
    frames = []
    trace = exc.__traceback__
    while trace is not None:
        frames.append({'file': Path(trace.tb_frame.f_code.co_filename).name, 'line': trace.tb_lineno})
        trace = trace.tb_next
    data = {'type': type(exc).__name__,
            'errno': exc.errno if type(getattr(exc, 'errno', None)) is int else None,
            'winerror': exc.winerror if type(getattr(exc, 'winerror', None)) is int else None,
            'frames': frames}
    try:
        with (runtime / 'supervisor-errors.jsonl').open('a', encoding='utf-8') as file:
            file.write(json.dumps(data, ensure_ascii=False) + '\n')
    except OSError:
        pass  # 진단 기록 실패로 기존 종료 코드·예외 흐름을 바꾸지 않는다.


class AlreadyRunning(Exception):
    pass


class ProcessLock:
    def __init__(self, path): self.path = path
    def __enter__(self):
        self.file = self.path.open('a+b')
        if self.path.stat().st_size == 0:
            self.file.write(b'0'); self.file.flush()
        self.file.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.file.close()
            raise AlreadyRunning('Another supervisor holds the OS lock') from None
        return self
    def __exit__(self, *args):
        self.file.seek(0)
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(self.file.fileno(), msvcrt.LK_UNLCK, 1)
        self.file.close()


def pid_alive(pid):
    if os.name == 'nt':
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.OpenProcess.restype = ctypes.c_void_p
        kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return ctypes.get_last_error() != 87  # access denied/unknown: fail closed
        code = ctypes.c_ulong()
        kernel.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
        ok = kernel.GetExitCodeProcess(handle, ctypes.byref(code))
        kernel.CloseHandle(handle)
        return not ok or code.value == 259
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError: return False
    except PermissionError: return True


def protect_runtime(path):
    path.mkdir(parents=True, exist_ok=True)
    if os.name == 'nt':
        info = subprocess.run(['whoami', '/user', '/fo', 'csv', '/nh'], capture_output=True,
                              text=True, check=True, creationflags=subprocess.CREATE_NO_WINDOW)
        import csv
        sid = next(csv.reader([info.stdout.strip()]))[1]
        subprocess.run(['icacls', str(path), '/inheritance:r', '/grant:r',
                        f'*{sid}:(OI)(CI)F', '*S-1-5-18:(OI)(CI)F'],
                       capture_output=True, check=True, creationflags=subprocess.CREATE_NO_WINDOW)
    else: path.chmod(0o700)


class Supervisor:
    def __init__(self, runtime, config, tick=5):
        self.runtime, self.config, self.tick = runtime, config, tick
        self.state_path = runtime / 'state.json'
        self.result_path = runtime / 'last-result.json'
        self.stop = runtime / 'STOP'
        self.active_child = None
        self.state = {}
        if self.state_path.exists():
            self.state = json.loads(self.state_path.read_text(encoding='utf-8'))

    def save(self, phase, **data):
        self.state.update(data)
        self.state.update(phase=phase, supervisor_pid=os.getpid(), heartbeat_kst=stamp())
        atomic_json(self.state_path, self.state)

    def drain(self, stream):
        # Private bounded logs: up to 3 MiB total. No raw worker output reaches console.
        log = self.runtime / 'worker.log'
        logging_enabled = True
        with stream:
            while True:
                try:
                    chunk = stream.read(4096)
                except (OSError, ValueError):
                    break
                if not chunk: break
                if not logging_enabled: continue
                try:
                    if log.exists() and log.stat().st_size + len(chunk) > 1024 * 1024:
                        oldest = self.runtime / 'worker.2.log'
                        if oldest.exists(): oldest.unlink()
                        previous = self.runtime / 'worker.1.log'
                        if previous.exists(): previous.rename(oldest)
                        log.rename(previous)
                    with log.open('ab') as file: file.write(chunk)
                except OSError:
                    # Keep pipe open and drain to EOF even if the log disk fails.
                    logging_enabled = False

    def launch(self):
        codex = self.config.get('codex_path') or shutil.which('codex.cmd' if os.name == 'nt' else 'codex')
        if not codex: raise FileNotFoundError('Codex CLI missing')
        if Path(codex).suffix.lower() == '.ps1': raise ValueError('Use codex.cmd or executable')
        if self.result_path.exists(): self.result_path.unlink()
        prompt = (HERE / 'worker-prompt.txt').read_text(encoding='utf-8-sig')
        prompt += '\n이번 회차 시작 KST: ' + stamp() + '\n'
        prompt += '최종 응답은 JSON 객체 하나만 출력하세요. 개인정보와 채팅 내용을 결과에 넣지 마세요.'
        self.save('launching', child_pid=None, cycle_started_kst=stamp(), last_error=None)
        model = self.config.get('model')
        if model and (not isinstance(model, str) or not all(c.isalnum() or c in '-._' for c in model)):
            raise ValueError('Invalid model name')
        model_args = ['--model', model] if model else []
        child = subprocess.Popen([str(codex), 'exec', '-C', str(REPO), '-s', 'danger-full-access',
                                  '--skip-git-repo-check', '--ephemeral', '--output-schema', str(HERE/'result-schema.json'),
                                  '-o', str(self.result_path), *model_args, '-'],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
        self.active_child = child
        self.save('running', child_pid=child.pid)
        thread = threading.Thread(target=self.drain, args=(child.stdout,), daemon=True)
        thread.start()
        try:
            child.stdin.write(prompt.encode('utf-8')); child.stdin.close()
        except (OSError, ValueError):
            self.save('running', last_error='prompt_delivery_failed')
        return child

    def watch(self, child):
        started = time.monotonic()
        stalled = False
        while True:
            code = child.poll()
            if code is not None: return code
            stalled = stalled or time.monotonic() - started >= self.config['timeout_seconds']
            self.save('stalled' if stalled else ('stopping' if self.stop.exists() else 'running'),
                      child_pid=child.pid, stop_requested=self.stop.exists())
            time.sleep(self.tick)  # Timeout only alerts. Never kill or launch another worker.

    def finish(self, code):
        summary = None
        phase = 'worker_failed' if code else 'invalid_result'
        if code == 0:
            try:
                if self.result_path.stat().st_size > 65536: raise ValueError('Result too large')
                result = json.loads(self.result_path.read_text(encoding='utf-8-sig'))
                names = ('registered', 'hidden', 'badges', 'pending_submissions_checked')
                allowed = ('completed', 'partial', 'blocked', 'needs_assets', 'no_work')
                if not isinstance(result, dict) or result.get('status') not in allowed: raise ValueError()
                if not all(type(result.get(n)) is int and result[n] >= 0 for n in names): raise ValueError()
                if not isinstance(result.get('problems'), list): raise ValueError()
                # Expose counters only; raw evidence remains in the private result file.
                summary = {n: result[n] for n in names}
                for name in ('bumped', 'converted'):
                    value = result.get(name, 0)  # Older in-flight workers use the original schema.
                    if type(value) is not int or value < 0: raise ValueError()
                    summary[name] = value
                summary['status'] = result['status']
                summary['problem_count'] = len(result['problems'])
                phase = 'cycle_complete'
            except (OSError, ValueError, TypeError): pass
        self.save(phase, child_pid=None, exit_code=code, result=summary, cycle_finished_kst=stamp())
        return phase == 'cycle_complete'

    def run(self, once=False):
        with ProcessLock(self.runtime / 'supervisor.lock'):
            previous = self.state.get('child_pid')
            # An interrupted launch may have spawned an unrecorded child. Human review required.
            if self.state.get('review_required') or self.state.get('phase') == 'launching' or (previous and pid_alive(previous)):
                self.save('orphan_review_required', previous_child_pid=previous, review_required=True)
                return 3
            failures = 0
            while not self.stop.exists():
                try:
                    child = self.launch()
                except Exception as exc:
                    if self.active_child is not None or self.state.get('child_pid'):
                        # A post-spawn error must never permit another launch.
                        self.save('orphan_review_required', last_error=type(exc).__name__, review_required=True)
                        return 3
                    self.save('launch_failed', child_pid=None, last_error=type(exc).__name__)
                    good = False
                else:
                    good = self.finish(self.watch(child))
                    self.active_child = None
                failures = 0 if good else failures + 1
                if once: return 0 if good else 1
                delay = max(180, self.config['interval_seconds']) * min(2 ** min(failures, 5), 16)
                deadline = time.monotonic() + delay
                self.save('waiting', next_delay_seconds=delay, failures=failures)
                while not self.stop.exists() and time.monotonic() < deadline:
                    self.save('waiting')
                    time.sleep(min(self.tick, max(0, deadline-time.monotonic())))
            self.save('stopped', child_pid=None)
            return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--once', action='store_true')
    parser.add_argument('--status', action='store_true')
    parser.add_argument('--stop', action='store_true')
    args = parser.parse_args()
    runtime = Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'SAMBA' / 'daangn-supervisor'
    protect_runtime(runtime)
    if args.stop:
        (runtime/'STOP').touch()
        print('Stop requested; active worker will finish safely.')
        return 0
    if args.status:
        state = runtime/'state.json'
        print(state.read_text(encoding='utf-8') if state.exists() else '{"phase":"not_started"}')
        print('STOP=' + str((runtime/'STOP').exists()))
        return 0
    config = json.loads((HERE/'config.json').read_text(encoding='utf-8-sig'))
    config['interval_seconds'] = max(180, int(config.get('interval_seconds', 180)))
    config['timeout_seconds'] = max(60, int(config.get('timeout_seconds', 1800)))
    try:
        return Supervisor(runtime, config).run(once=args.once)
    except AlreadyRunning:
        print('Already running; no new worker started.')
        return 2
    except KeyboardInterrupt:
        print('Supervisor interrupted. Existing worker is never terminated; inspect status before restart.')
        return 130


def entrypoint():
    try:
        return main()
    except Exception as exc:
        runtime = Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'SAMBA' / 'daangn-supervisor'
        record_exception(runtime, exc)
        raise


if __name__ == '__main__': sys.exit(entrypoint())
