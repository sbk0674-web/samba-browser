"""수리 경로 모델·추론 강도 정책(사용자 2026-12-05).

수리는 Claude Code Sonnet 5.5 를 먼저 쓰고, 안 되면 Codex gpt-6.1-terra 로 넘긴다. 추론 강도는 high 이하.
환경변수(SAMBA_REPAIR_MODEL·SAMBA_REPAIR_CODEX_MODEL 등)로 다른 모델이 들어와도 수리 경로는 이 값으로 고정한다.
주문 처리·단순 판독용 operator 모델은 수리와 별개라 이 정책을 쓰지 않는다.
"""

import logging

log = logging.getLogger(__name__)

CLAUDE_REPAIR_MODEL = 'claude-sonnet-5-5'
CODEX_REPAIR_MODEL = 'gpt-6.1-terra'
REPAIR_EFFORT = 'high'
ALLOWED_EFFORTS = ('low', 'medium', 'high')

# 수리 제공자 이름: Claude Code(claude_agent_sdk → claude CLI) · Codex SDK(codex CLI app-server)
CLAUDE_CODE = 'claude_code'
CODEX_SDK = 'codex_sdk'


def repair_model(provider: str | None, requested: str = '') -> str:
    """제공자별 고정 수리 모델. 요청값이 다르면 무시하고 경고만 남긴다."""
    fixed = CODEX_REPAIR_MODEL if provider in (CODEX_SDK, 'openai') else CLAUDE_REPAIR_MODEL
    if requested and requested != fixed:
        log.warning('수리 모델 %s 요청을 무시하고 %s 로 고정한다', requested, fixed)
    return fixed


def repair_effort(requested: str = '') -> str:
    """추론 강도. high 를 넘는 값(xhigh·max 등)이나 모르는 값은 high 로 낮춘다."""
    if requested in ALLOWED_EFFORTS:
        return requested
    return REPAIR_EFFORT
