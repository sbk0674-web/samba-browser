# 폰 관제탑 — 임성희폰 같은 공용 폰을 한 번에 한 주인만 쓰게 하는 작은 서버(표준 라이브러리만 쓴다).
#
# 왜: 하네스(선물 수락·롯데ON 송장)·SAMBA 브라우저(결제 승인·문자 읽기·AI 폰 도구)·다른 PC·andrew·사람이
#     같은 폰을 동시에 잡아 서로 화면을 망쳤다(사장님 2026-11-30 "종합 관리하는 시스템"). 열쇠(사용권)를 여기 하나로 모은다.
#
# 우선순위(숫자가 작을수록 급하다)
#   1 pay   결제 승인(카카오페이·디지로카·알리페이) — 언제 올지 모르고 몇 분 안에 끝내야 한다. 사람 쉬는 중에도 받는다.
#   2 human 사람 — 폰을 손으로 만지면 자동으로 걸린다(10분). 슬랙 "폰 쓸게" 도 이것.
#   3 gift  SSG 선물 수락처럼 늦으면 발송이 막히는 일
#   4 batch 송장·문자 조회처럼 몰아서 해도 되는 일
# 더 급한 요청이 오면 지금 주인에게 '양보(yield)' 표시를 한다. 주인은 heartbeat 로 그 표시를 보고 지금 단계만 끝내고 놓는다.
# GRACE_S 안에 안 놓으면 열쇠를 빼앗는다(revoked) — 다음 heartbeat 에서 주인이 알게 된다.
#
# API (모두 JSON, 헤더 X-Phone-Token 필요)
#   GET  /status
#   POST /acquire   {serial, owner, priority, purpose, minutes, wait_s}  → {granted, lease} | {granted:false, holder}
#   POST /heartbeat {serial, owner, minutes}                             → {ok, yield, revoked}
#   POST /release   {serial, owner}
#   POST /pause     {serial, minutes, by}   사람이 쓴다고 알림(우선순위 2 로 잡힌다)
#   POST /resume    {serial, by}
# 실행: python arbiter.py [--port 47830] [--no-touch-watch]
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# 열쇠 글(token)·로그는 기존 공용 잠금 폴더에 둔다 — phone_lock.py(클라이언트)가 같은 폴더에서 읽는다
DIR = os.environ.get('PHONE_ARBITER_DIR') or r'C:\Users\canno\workspace\phone-locks'
TOKEN_FILE = os.path.join(DIR, 'arbiter.token')
LOG_FILE = os.path.join(DIR, 'arbiter.log')
PORT = 47830

PRIORITY = {'pay': 1, 'human': 2, 'gift': 3, 'batch': 4}
NAMES = {v: k for k, v in PRIORITY.items()}
GRACE_S = 20.0  # 양보 표시 뒤 이만큼 안 놓으면 빼앗는다
HUMAN_MINUTES = 10.0  # 손으로 만지면 자동화가 쉬는 시간
MAX_MINUTES = 30.0
MAX_WAIT_S = 55.0  # 한 번의 acquire 가 기다리는 최대(클라이언트가 다시 부른다)

ADB = os.environ.get('SAMBA_ADB') or os.path.expanduser(r'~\Downloads\pt\platform-tools\adb.exe')
WATCH_SERIALS = [s for s in os.environ.get('PHONE_ARBITER_WATCH', 'R5CR30LFATY').split(',') if s]


def log(msg: str) -> None:
    line = time.strftime('%m-%d %H:%M:%S') + ' ' + msg
    try:
        with open(LOG_FILE, 'a', encoding='utf-8') as f:
            f.write(line + '\n')
    except OSError:
        pass


def load_token() -> str:
    try:
        with open(TOKEN_FILE, encoding='utf-8') as f:
            tok = f.read().strip()
        if tok:
            return tok
    except OSError:
        pass
    tok = secrets.token_hex(16)
    with open(TOKEN_FILE, 'w', encoding='utf-8') as f:
        f.write(tok)
    return tok


_PID_RE = re.compile(r'^[\w.-]+:(\d+):\d+$')


def same_holder(a: str, b: str) -> bool:
    """같은 주인인가 — 이름이 같거나, '이름:pid:스레드' 꼴이고 프로세스 번호가 같으면 같은 주인으로 본다.

    한 프로세스 안에서 바깥 공용 잠금(예: ssg-gift-followup:pid:tid)을 쥔 채 안쪽 하네스 잠금(harness-phone:pid:tid)을
    또 잡는다 — 둘을 다른 주인으로 보면 스스로를 기다리다 막힌다. 프로세스 안의 순서는 하네스 PhoneLock 이 맞춘다.
    """
    if a == b:
        return True
    ma, mb = _PID_RE.match(a), _PID_RE.match(b)
    return bool(ma and mb and ma.group(1) == mb.group(1))


def prio_of(v: object) -> int:
    if isinstance(v, int) and v in NAMES:
        return v
    return PRIORITY.get(str(v or 'batch').lower(), 4)


class Board:
    """폰별 열쇠 상태. 모든 변경은 cond 안에서 한다."""

    def __init__(self, now=time.time) -> None:
        self.now = now
        self.cond = threading.Condition()
        self.leases: dict[str, dict] = {}  # serial → {owner, priority, purpose, since, until, yield_at, ...}
        self.human_until: dict[str, float] = {}
        self.human_by: dict[str, str] = {}
        self.revoked: dict[str, dict[str, float]] = {}  # serial → {owner: at}
        self.waiters: dict[str, dict[str, int]] = {}  # serial → {owner: priority}
        self.history: list[dict] = []

    # --- 내부 ---------------------------------------------------------------
    def _note(self, serial: str, event: str, **kw) -> None:
        item = {'at': self.now(), 'serial': serial, 'event': event, **kw}
        self.history.append(item)
        del self.history[:-200]
        log(f'{serial} {event} ' + json.dumps(kw, ensure_ascii=False))

    def _expire(self, serial: str) -> None:
        lease = self.leases.get(serial)
        if lease and lease['until'] <= self.now():
            self._note(serial, 'expired', owner=lease['owner'])
            del self.leases[serial]
        if self.human_until.get(serial, 0) <= self.now():
            self.human_until.pop(serial, None)
            self.human_by.pop(serial, None)

    def _human_active(self, serial: str) -> bool:
        return self.human_until.get(serial, 0) > self.now()

    def _best_waiter(self, serial: str) -> int:
        w = self.waiters.get(serial) or {}
        return min(w.values()) if w else 99

    def _try_grant(self, serial: str, owner: str, prio: int, purpose: str, minutes: float) -> dict | None:
        now = self.now()
        self._expire(serial)
        # 사람이 쓰는 중이면 결제 승인(1)만 받는다
        if self._human_active(serial) and prio > PRIORITY['pay'] and owner != 'human':
            return None
        lease = self.leases.get(serial)
        if lease and lease['owner'] != owner and same_holder(lease['owner'], owner):
            return lease  # 같은 프로세스의 안쪽 잠금 — 그대로 나눠 쓴다(놓기는 바깥 주인이)
        if lease and lease['owner'] != owner:
            if lease['priority'] <= prio:
                return None  # 같거나 더 급한 주인 — 기다린다
            # 더 급한 요청 — 양보 표시, GRACE 지나면 빼앗는다
            if not lease.get('yield_at'):
                lease['yield_at'] = now
                lease['yield_for'] = f'{owner}({NAMES.get(prio, prio)})'
                self._note(serial, 'yield-requested', holder=lease['owner'], by=owner, priority=prio)
                return None
            if now - lease['yield_at'] < GRACE_S:
                return None
            self.revoked.setdefault(serial, {})[lease['owner']] = now
            self._note(serial, 'revoked', owner=lease['owner'], by=owner)
            del self.leases[serial]
        # 더 급한 다른 대기자가 있으면 먼저 준다
        if self._best_waiter(serial) < prio:
            return None
        new = {
            'owner': owner,
            'priority': prio,
            'purpose': purpose,
            'since': lease['since'] if lease and lease['owner'] == owner else now,
            'until': now + min(max(minutes, 0.5), MAX_MINUTES) * 60,
        }
        self.leases[serial] = new
        self.revoked.get(serial, {}).pop(owner, None)
        if not lease or lease['owner'] != owner:
            self._note(serial, 'granted', owner=owner, priority=prio, purpose=purpose)
        return new

    # --- 공개 ---------------------------------------------------------------
    def acquire(self, serial: str, owner: str, prio: int, purpose: str, minutes: float, wait_s: float) -> dict:
        deadline = self.now() + min(max(wait_s, 0.0), MAX_WAIT_S)
        with self.cond:
            self.waiters.setdefault(serial, {})[owner] = prio
            try:
                while True:
                    got = self._try_grant(serial, owner, prio, purpose, minutes)
                    if got is not None:
                        self.cond.notify_all()
                        return {'granted': True, 'lease': dict(got)}
                    left = deadline - self.now()
                    if left <= 0:
                        return {'granted': False, 'holder': self.view(serial)}
                    self.cond.wait(timeout=min(left, 1.0))
            finally:
                self.waiters.get(serial, {}).pop(owner, None)

    def heartbeat(self, serial: str, owner: str, minutes: float) -> dict:
        with self.cond:
            self._expire(serial)
            lease = self.leases.get(serial)
            if lease and same_holder(lease['owner'], owner):
                lease['until'] = self.now() + min(max(minutes, 0.5), MAX_MINUTES) * 60
                # 사람이 만지기 시작했으면 결제 승인이 아닌 주인에게 양보를 알린다
                human = self._human_active(serial) and lease['priority'] > PRIORITY['pay']
                return {'ok': True, 'yield': bool(lease.get('yield_at')) or human, 'revoked': False}
            revoked = owner in self.revoked.get(serial, {})
            return {'ok': False, 'yield': True, 'revoked': revoked}

    def release(self, serial: str, owner: str) -> dict:
        with self.cond:
            lease = self.leases.get(serial)
            if lease and lease['owner'] == owner:
                del self.leases[serial]
                self._note(serial, 'released', owner=owner)
                self.cond.notify_all()
                return {'ok': True}
            self.revoked.get(serial, {}).pop(owner, None)
            return {'ok': False}

    def human(self, serial: str, minutes: float, by: str) -> dict:
        """사람이 폰을 쓴다 — 결제 승인이 아닌 주인에게 양보 표시, 새 자동화는 minutes 동안 막는다."""
        with self.cond:
            until = self.now() + min(max(minutes, 0.5), 120) * 60
            first = not self._human_active(serial)
            self.human_until[serial] = max(self.human_until.get(serial, 0), until)
            self.human_by[serial] = by
            lease = self.leases.get(serial)
            if lease and lease['priority'] > PRIORITY['pay'] and not lease.get('yield_at'):
                lease['yield_at'] = self.now()
                lease['yield_for'] = f'human({by})'
            if first:
                self._note(serial, 'human', by=by, minutes=minutes)
            self.cond.notify_all()
            return {'ok': True, 'until': self.human_until[serial]}

    def resume(self, serial: str, by: str) -> dict:
        with self.cond:
            self.human_until.pop(serial, None)
            self.human_by.pop(serial, None)
            self._note(serial, 'resume', by=by)
            self.cond.notify_all()
            return {'ok': True}

    def view(self, serial: str) -> dict:
        self._expire(serial)
        now = self.now()
        lease = self.leases.get(serial)
        out: dict = {'serial': serial}
        if lease:
            out['holder'] = {
                'owner': lease['owner'],
                'priority': NAMES.get(lease['priority'], lease['priority']),
                'purpose': lease['purpose'],
                'held_s': round(now - lease['since']),
                'left_s': round(lease['until'] - now),
                'yield_for': lease.get('yield_for'),
            }
        if self._human_active(serial):
            out['human'] = {'by': self.human_by.get(serial), 'left_s': round(self.human_until[serial] - now)}
        w = self.waiters.get(serial) or {}
        if w:
            out['waiting'] = [{'owner': o, 'priority': NAMES.get(p, p)} for o, p in sorted(w.items(), key=lambda x: x[1])]
        return out

    def status(self) -> dict:
        with self.cond:
            serials = set(self.leases) | set(self.human_until) | set(self.waiters) | set(WATCH_SERIALS)
            return {
                'now': self.now(),
                'phones': [self.view(s) for s in sorted(serials)],
                'recent': self.history[-20:],
            }


BOARD = Board()
TOKEN = ''


class Handler(BaseHTTPRequestHandler):
    server_version = 'PhoneArbiter/1'

    def log_message(self, *a) -> None:  # 기본 접속 로그는 끈다
        pass

    def _send(self, code: int, body: dict) -> None:
        data = json.dumps(body, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _authed(self) -> bool:
        if self.headers.get('X-Phone-Token') != TOKEN:
            self._send(401, {'error': 'token'})
            return False
        return True

    def do_GET(self) -> None:
        if self.path == '/health':
            return self._send(200, {'ok': True})
        if not self._authed():
            return
        if self.path == '/status':
            return self._send(200, BOARD.status())
        self._send(404, {'error': 'not found'})

    def do_POST(self) -> None:
        if not self._authed():
            return
        try:
            n = int(self.headers.get('Content-Length') or 0)
            body = json.loads(self.rfile.read(n) or b'{}')
        except (ValueError, json.JSONDecodeError):
            return self._send(400, {'error': 'bad json'})
        serial = str(body.get('serial') or '').strip()
        owner = str(body.get('owner') or '').strip()[:120]
        if not serial:
            return self._send(400, {'error': 'serial'})
        minutes = float(body.get('minutes') or 10)
        if self.path == '/acquire':
            if not owner:
                return self._send(400, {'error': 'owner'})
            r = BOARD.acquire(
                serial, owner, prio_of(body.get('priority')), str(body.get('purpose') or '')[:200],
                minutes, float(body.get('wait_s') or 0),
            )
            return self._send(200, r)
        if self.path == '/heartbeat':
            return self._send(200, BOARD.heartbeat(serial, owner, minutes))
        if self.path == '/release':
            return self._send(200, BOARD.release(serial, owner))
        if self.path == '/pause':
            return self._send(200, BOARD.human(serial, float(body.get('minutes') or HUMAN_MINUTES), str(body.get('by') or 'manual')))
        if self.path == '/resume':
            return self._send(200, BOARD.resume(serial, str(body.get('by') or 'manual')))
        self._send(404, {'error': 'not found'})


# --- 사람 손 감지 -----------------------------------------------------------
# adb input·scrcpy 가 넣는 가짜 터치는 /dev/input 장치를 거치지 않는다. getevent 에 찍히는 것은 진짜 손(터치·버튼)뿐이다.
TOUCH_RE = re.compile(r'(BTN_TOUCH\s+DOWN|KEY_(POWER|VOLUMEUP|VOLUMEDOWN)\s+DOWN)')


def _adb_device_for(serial: str) -> str | None:
    try:
        out = subprocess.run([ADB, 'devices'], capture_output=True, text=True, timeout=15, check=False,
                             creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1] == 'device' and serial in parts[0]:
            return parts[0]
    return None


def watch_touch(serial: str) -> None:
    while True:
        dev = _adb_device_for(serial)
        if dev is None:
            time.sleep(30)
            continue
        try:
            p = subprocess.Popen([ADB, '-s', dev, 'shell', 'getevent', '-l'], stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, text=True, encoding='utf-8', errors='replace',
                                 creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            log(f'{serial} 손 감지 시작({dev})')
            last = 0.0
            assert p.stdout is not None
            for line in p.stdout:
                if TOUCH_RE.search(line) and time.time() - last > 5:
                    last = time.time()
                    BOARD.human(serial, HUMAN_MINUTES, 'touch')
            p.wait()
        except (OSError, subprocess.SubprocessError) as e:
            log(f'{serial} 손 감지 오류: {e}')
        time.sleep(10)


def main() -> None:
    global TOKEN
    ap = argparse.ArgumentParser()
    ap.add_argument('--port', type=int, default=PORT)
    ap.add_argument('--no-touch-watch', action='store_true')
    a = ap.parse_args()
    TOKEN = load_token()
    if not a.no_touch_watch:
        for s in WATCH_SERIALS:
            threading.Thread(target=watch_touch, args=(s,), name=f'touch-{s}', daemon=True).start()
    srv = ThreadingHTTPServer(('0.0.0.0', a.port), Handler)
    log(f'관제탑 시작 port={a.port} watch={WATCH_SERIALS}')
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        sys.exit(0)


if __name__ == '__main__':
    main()
