"""수리 대행 종료 시각이 지나면 원래 수리 제공자로 자동 복귀한다."""

import json
import subprocess
import tempfile
from datetime import UTC, datetime

from samba_agent.llm.auth import env_value


def repair_provider(now: datetime | None = None) -> str:
    baseline = env_value('SAMBA_REPAIR_PROVIDER').lower() or 'claude'
    deadline = env_value('SAMBA_CODEX_REPAIR_UNTIL')
    if not deadline:
        return baseline
    try:
        until = datetime.fromisoformat(deadline)
        if until.tzinfo is None:
            return baseline
        if (now or datetime.now(UTC)) < until:
            return 'codex'
    except ValueError:
        pass
    return baseline


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError('중복 필드')
    return fields


def _quota_refused(code: int, output: str) -> bool:
    """주문과 무관한 확인 호출에서 같은 세션의 한도 거절이 끝까지 확인됐는지 본다."""
    if code != 1:
        return False
    try:
        events = [json.loads(line, object_pairs_hook=_unique_fields) for line in output.splitlines() if line.strip()]
        if not events or not all(isinstance(e, dict) for e in events):
            return False
        session = events[-1].get('session_id')
        if not session or any(e.get('session_id') != session for e in events):
            return False
        # 시작 훅은 빈 작업 폴더에서 실행된다. 이 호출에는 주문·수리 요청이 없다.
        business = [e for e in events if not (
            e['type'] == 'system' and e.get('subtype') in {'hook_started', 'hook_response', 'api_retry'}
        )]
        if [e['type'] for e in business] != ['system', 'rate_limit_event', 'assistant', 'result']:
            return False
        init, limit, assistant, result = business
        return (
            init.get('subtype') == 'init' and init.get('tools') == []
            and limit['rate_limit_info']['status'] == 'rejected'
            and assistant.get('error') == 'rate_limit'
            and all(block['type'] == 'text' for block in assistant['message']['content'])
            and result.get('is_error') is True and result['usage']['input_tokens'] == 0
            and result['usage']['output_tokens'] == 0
        )
    except (KeyError, TypeError, ValueError):
        return False


def claude_quota_refused(model: str, env: dict[str, str]) -> bool:
    """실제 수리 전에 같은 계정과 모델에 도구 없는 짧은 확인 요청을 보낸다."""
    try:
        with tempfile.TemporaryDirectory(prefix='samba-quota-') as empty_dir:
            check = subprocess.run(
                ['claude', '-p', 'Reply only with READY.', '--tools', '', '--strict-mcp-config',
                 '--mcp-config', '{"mcpServers":{}}', '--no-session-persistence', '--max-turns', '1',
                 '--model', model, '--output-format', 'stream-json', '--verbose'],
                cwd=empty_dir, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                encoding='utf-8', errors='replace', timeout=45,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return _quota_refused(check.returncode, check.stdout)
