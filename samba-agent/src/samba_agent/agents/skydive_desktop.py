"""전용 비교창만 사용한다. 입력 내용이나 개인 창 제목은 기록하지 않는다."""

import ctypes
from ctypes import wintypes


def visible_windows():
    handles = set()
    user = ctypes.windll.user32
    user.IsWindowVisible.argtypes = [wintypes.HWND]

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def visit(hwnd, _):
        if user.IsWindowVisible(hwnd):
            handles.add(hwnd)
        return True

    if not user.EnumWindows(visit, 0):
        raise RuntimeError('window_inventory_failed')
    return handles


def _choose_comparison(before, title, pid, windows):
    matches = [h for h, owner, caption in windows
               if h not in before and owner == pid and caption == title and title]
    if not pid or len(matches) != 1:
        raise RuntimeError('comparison_window_ambiguous')
    return matches[0]


def bridge_owner(port):
    """로컬 브리지 리스너를 소유한 현재 세션의 브라우저만 허용한다.

    Get-NetTCPConnection 은 5~20초가 걸려 메모리가 빠듯하면 시간 초과가 난다(2026-12-22) —
    netstat(0.2초)으로 듣는 프로세스를 찾고, 세션 비교는 ProcessIdToSessionId 로 한다.
    """
    import re
    import subprocess

    if type(port) is not int or not 1 <= port <= 65535:
        raise RuntimeError('comparison_owner_unknown')
    result = subprocess.run(
        ['netstat.exe', '-ano', '-p', 'TCP'],
        creationflags=subprocess.CREATE_NO_WINDOW, timeout=18, capture_output=True, check=True,
    )
    owners = set()
    for line in result.stdout.decode('ascii', 'replace').splitlines():
        cols = line.split()
        if len(cols) == 5 and cols[0] == 'TCP' and cols[3] == 'LISTENING' \
                and re.fullmatch(r'.*:' + str(port), cols[1]) and cols[4].isdecimal():
            owners.add(int(cols[4]))
    if len(owners) != 1:
        raise RuntimeError('comparison_owner_unknown')
    (owner,) = owners
    kernel = ctypes.windll.kernel32
    mine, theirs = wintypes.DWORD(), wintypes.DWORD()
    if not kernel.ProcessIdToSessionId(kernel.GetCurrentProcessId(), ctypes.byref(mine)) \
            or not kernel.ProcessIdToSessionId(owner, ctypes.byref(theirs)) \
            or mine.value != theirs.value or owner <= 0:
        raise RuntimeError('comparison_owner_unknown')
    return owner


def bind_window(before, title, bridge_pid):
    """새 전용창의 소유자·제목·유일성을 확인한다. 현재 사용자의 창을 바꾸지 않는다."""
    user = ctypes.windll.user32
    candidates = []
    for handle in visible_windows() - before:
        owner = wintypes.DWORD()
        user.GetWindowThreadProcessId(wintypes.HWND(handle), ctypes.byref(owner))
        if owner.value != bridge_pid:
            continue
        caption = ctypes.create_unicode_buffer(1024)
        user.GetWindowTextW(wintypes.HWND(handle), caption, len(caption))
        candidates.append((handle, owner.value, caption.value))
    hwnd = _choose_comparison(before, title, bridge_pid, candidates)
    buf = ctypes.create_unicode_buffer(1024)
    pid = wintypes.DWORD()
    user.GetWindowTextW(wintypes.HWND(hwnd), buf, len(buf))
    user.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
    if pid.value != bridge_pid or buf.value != title or hwnd not in visible_windows():
        raise RuntimeError('comparison_window_changed')
    return hwnd, pid.value
