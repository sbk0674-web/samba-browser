# 폰 공유 잠금 — 여러 세션·하네스·SAMBA 브라우저가 같은 폰을 번갈아 쓰기 위한 잠금
# 2026-11-30: 폰 관제탑(samba-agent/tools/phone_arbiter/arbiter.py, 127.0.0.1:47830)에 열쇠를 받는다.
#   관제탑이 꺼져 있으면 예전처럼 이 폴더의 <serial>.lock 파일로 잠근다(자동화가 멈추지 않게).
# 사용: python phone_lock.py acquire <serial> <owner> [minutes] [priority]  → 빈 때까지 기다렸다 잠금
#       python phone_lock.py release <serial> <owner>
#       python phone_lock.py status
#       python phone_lock.py pause <serial> [minutes] [by]   사람이 폰을 쓴다(자동화 쉼)
#       python phone_lock.py resume <serial> [by]
# 또는 import: with PhoneLock('R5CR30LFATY', 'daangn', 30, priority='batch'): ...
#   priority: pay(결제 승인) > human(사람) > gift(선물 수락) > batch(조회)
import json, os, sys, time, urllib.request, urllib.error
DIR = os.path.dirname(os.path.abspath(__file__))
ARBITER = os.environ.get('PHONE_ARBITER_URL', 'http://127.0.0.1:47830')
TOKEN_FILE = os.path.join(DIR, 'arbiter.token')

def _token():
  t = os.environ.get('PHONE_ARBITER_TOKEN')
  if t: return t
  try: return open(TOKEN_FILE, encoding='utf-8').read().strip()
  except OSError: return ''

def _call(path, body=None, timeout=65):
  """관제탑 호출. 꺼져 있거나 열쇠 글이 틀리면 None."""
  data = None if body is None else json.dumps(body).encode('utf-8')
  req = urllib.request.Request(ARBITER + path, data=data, method='GET' if body is None else 'POST',
                               headers={'X-Phone-Token': _token(), 'Content-Type': 'application/json'})
  try:
    with urllib.request.urlopen(req, timeout=timeout) as r:
      return json.loads(r.read().decode('utf-8'))
  except (urllib.error.URLError, OSError, ValueError):
    return None

def arbiter_up():
  return _call('/status', timeout=3) is not None

# --- 예전 파일 잠금(관제탑이 꺼졌을 때만) ------------------------------------
def _path(serial): return os.path.join(DIR, serial.replace(':', '_') + '.lock')

def _read(serial):
  p = _path(serial)
  try: return json.load(open(p, encoding='utf-8'))
  except Exception: return None

def _pid_alive(pid):
  """Windows 프로세스가 살아 있는가(확인 못 하면 살아 있다고 본다)."""
  try:
    import ctypes
    k = ctypes.windll.kernel32
    h = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h: return False
    code = ctypes.c_ulong()
    ok = k.GetExitCodeProcess(h, ctypes.byref(code)); k.CloseHandle(h)
    return not ok or code.value == 259  # STILL_ACTIVE
  except Exception:
    return True

def _file_holder(serial):
  d = _read(serial)
  if d and d.get('until', 0) > time.time():
    import re
    m = re.match(r'^[\w.-]+:(\d+):\d+$', str(d.get('owner') or ''))
    if m and not _pid_alive(int(m.group(1))): return None
    return d.get('owner')
  return None

def _file_acquire(serial, owner, minutes, wait, note):
  t0 = time.time()
  while True:
    h = _file_holder(serial)
    if h is None or h == owner:
      json.dump({'owner': owner, 'since': time.time(), 'until': time.time() + minutes * 60, 'note': note}, open(_path(serial), 'w', encoding='utf-8'))
      return True
    if time.time() - t0 > wait: return False
    time.sleep(10)

# --- 공개 -------------------------------------------------------------------
def holder(serial):
  """지금 열쇠를 쥔 주인 이름(사람이 쓰는 중이면 'human:<누가>'), 없으면 None."""
  st = _call('/status', timeout=5)
  if st is None: return _file_holder(serial)
  for p in st.get('phones', []):
    if serial in p.get('serial', ''):
      if p.get('holder'): return p['holder']['owner']
      if p.get('human'): return 'human:' + str(p['human'].get('by'))
  return None

def acquire(serial, owner, minutes=30, wait=1800, note='', priority='batch'):
  """빈 때까지 최대 wait 초 기다린 뒤 열쇠를 받는다. 같은 owner 면 연장."""
  t0 = time.time()
  while True:
    left = max(0.0, wait - (time.time() - t0))
    r = _call('/acquire', {'serial': serial, 'owner': owner, 'priority': priority, 'purpose': note,
                           'minutes': minutes, 'wait_s': min(left, 55)})
    if r is None:
      return _file_acquire(serial, owner, minutes, left, note)
    if r.get('granted'): return True
    if time.time() - t0 >= wait: return False

def heartbeat(serial, owner, minutes=10):
  """열쇠 연장 + 양보 요청 확인. {'ok','yield','revoked'}. 관제탑이 꺼져 있으면 ok 로 본다."""
  r = _call('/heartbeat', {'serial': serial, 'owner': owner, 'minutes': minutes}, timeout=5)
  return r if r is not None else {'ok': True, 'yield': False, 'revoked': False}

def should_yield(serial, owner):
  """더 급한 일(결제 승인·사람)이 폰을 기다리면 True — 지금 단계를 끝내고 놓아야 한다."""
  r = heartbeat(serial, owner)
  return bool(r.get('yield') or r.get('revoked') or not r.get('ok'))

def release(serial, owner):
  if _call('/release', {'serial': serial, 'owner': owner}, timeout=5) is None:
    d = _read(serial)
    if d and d.get('owner') == owner:
      try: os.remove(_path(serial))
      except FileNotFoundError: pass

def pause(serial, minutes=10, by='manual'):
  return _call('/pause', {'serial': serial, 'minutes': minutes, 'by': by}, timeout=5)

def resume(serial, by='manual'):
  return _call('/resume', {'serial': serial, 'by': by}, timeout=5)

class PhoneLock:
  def __init__(self, serial, owner, minutes=30, wait=1800, note='', priority='batch'):
    self.serial, self.owner, self.minutes, self.wait, self.note, self.priority = serial, owner, minutes, wait, note, priority
  def __enter__(self):
    if not acquire(self.serial, self.owner, self.minutes, self.wait, self.note, self.priority):
      raise RuntimeError(f'{self.serial} 잠금 못 얻음(점유: {holder(self.serial)})')
    return self
  def __exit__(self, *a): release(self.serial, self.owner)

if __name__ == '__main__':
  cmd = sys.argv[1] if len(sys.argv) > 1 else 'status'
  if cmd == 'acquire':
    ok = acquire(sys.argv[2], sys.argv[3], int(sys.argv[4]) if len(sys.argv) > 4 else 30,
                 priority=sys.argv[5] if len(sys.argv) > 5 else 'batch')
    print('locked' if ok else 'busy:' + str(holder(sys.argv[2]))); sys.exit(0 if ok else 1)
  elif cmd == 'release':
    release(sys.argv[2], sys.argv[3]); print('released')
  elif cmd == 'pause':
    print(pause(sys.argv[2], float(sys.argv[3]) if len(sys.argv) > 3 else 10, sys.argv[4] if len(sys.argv) > 4 else 'manual'))
  elif cmd == 'resume':
    print(resume(sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else 'manual'))
  else:
    st = _call('/status', timeout=5)
    if st is not None:
      print(json.dumps(st, ensure_ascii=False, indent=1))
    else:
      print('관제탑 꺼짐 — 파일 잠금:')
      for f in os.listdir(DIR):
        if f.endswith('.lock'):
          d = json.load(open(os.path.join(DIR, f), encoding='utf-8')); left = int(d['until'] - time.time())
          print(f, d['owner'], '남은', left, '초', d.get('note', ''))
