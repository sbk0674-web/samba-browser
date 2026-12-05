"""Run stock checks with the real GUI Python, without a console venv redirector."""
from pathlib import Path
import site
import sys
import json
import os
import time

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
site.addsitedir(str(REPO / 'samba-agent' / '.venv' / 'Lib' / 'site-packages'))
sys.path.insert(0, str(REPO / 'samba-agent' / 'src'))
sys.path.insert(0, str(HERE))

if __name__ == '__main__':
    from stock_bridge import main
    if sys.argv[1:] == ['--check-runtime']:
        import httpx
        from samba_agent.settings import load_settings
        print('stock_runtime_imports_ok')
    else:
        sys.argv = [str(HERE / 'stock_bridge.py'), '--loop', '--count', '15']
        from supervisor import pid_alive
        while True:
            result = main()
            if result != 2:
                sys.exit(result)
            # A bounded --once may own the lock while this persistent service starts.
            runtime = Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'SAMBA' / 'daangn-supervisor'
            try:
                state = json.loads((runtime / 'source-service-state.json').read_text(encoding='utf-8-sig'))
                other_pid = state.get('pid')
                if other_pid and other_pid != os.getpid() and pid_alive(other_pid):
                    sys.exit(0)  # Another persistent service is already responsible.
            except (OSError, ValueError):
                pass
            time.sleep(10)  # No browser request and no duplicate worker while waiting.
