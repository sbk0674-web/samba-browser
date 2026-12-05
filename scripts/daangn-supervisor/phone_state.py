"""Read-only Android keyguard check. Unknown or conflicting evidence means locked."""
import argparse
import json
import re
import shutil
import subprocess
import sys

_SECTION = re.compile(r'\b(KeyguardServiceDelegate|KeyguardStateMonitor)\b')
_FIELD = re.compile(r'\b(showing|inputRestricted|mIsShowing|mInputRestricted)\s*=\s*(true|false)\b', re.I)
_KEYS = {
    'KeyguardServiceDelegate': {'showing', 'inputrestricted'},
    'KeyguardStateMonitor': {'misshowing', 'minputrestricted'},
}


def parse_unlock_state(policy):
    """True only with complete false keyguard pairs and no contradictory true field.

    Scope is indentation-delimited; unrelated window-manager flags cannot unlock it.
    Either supported section is sufficient, while every present section must contain
    its complete authoritative pair. Missing output fails closed.
    """
    if not isinstance(policy, str) or not policy.strip():
        return False
    active = []
    sections = []
    for line in policy.expandtabs(4).splitlines():
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip())
        while active and indent <= active[-1][0]:
            active.pop()
        match = _SECTION.search(line)
        if match:
            entry = {'name': match.group(1), 'fields': {}}
            sections.append(entry)
            active.append((indent, entry))
        if not active:
            continue
        entry = active[-1][1]
        for key, value in _FIELD.findall(line):
            key = key.lower()
            if key not in _KEYS[entry['name']]:
                continue
            entry['fields'].setdefault(key, []).append(value.lower() == 'true')
    if not sections:
        return False
    for entry in sections:
        if set(entry['fields']) != _KEYS[entry['name']]:
            return False
        if any(any(values) for values in entry['fields'].values()):
            return False
    return True


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--transport', required=True, help='ADB transport serial; used only for read-only dumpsys')
    parser.add_argument('--adb', default=None, help='Optional adb executable path')
    args = parser.parse_args(argv)
    unlocked = False
    adb = args.adb or shutil.which('adb')
    if adb:
        try:
            result = subprocess.run([adb, '-s', args.transport, 'shell', 'dumpsys', 'window', 'policy'],
                                    capture_output=True, timeout=20, check=False,
                                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            if result.returncode == 0:
                unlocked = parse_unlock_state(result.stdout.decode('utf-8', errors='replace'))
        except (OSError, subprocess.TimeoutExpired):
            pass
    print(json.dumps({'unlocked': unlocked}))
    return 0 if unlocked else 1


if __name__ == '__main__':
    sys.exit(main())
