"""SAMBA Browser 브릿지 클라이언트.

규약은 docs/bridge.md — 127.0.0.1:47811, 헤더 X-Samba-Token,
POST /tool/{name} 본문 {"args": {...}} → {"ok", "result", "steps"}.

이 클라이언트가 지키는 두 가지:
1. 허용 목록 — 감독자가 에이전트마다 준 도구 이름 밖은 HTTP 로 나가지도 않는다(스펙 §4.4).
2. 오류를 FailReason 으로 바꾼다 — 진단 표가 이 enum 으로만 집계된다.
"""

import json
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Self

import httpx

from samba_agent.failures import FailReason
from samba_agent.profiles import profile_of

DEFAULT_TIMEOUT_S = 95.0  # 앱 쪽 도구 제한 90초보다 조금 길게
# 폰을 기다리는 긴 도구(결제 승인·인증번호) — 앱 쪽 제한 7분(LONG_TOOL_TIMEOUT_MS)보다 조금 길게.
# 실기 2026-10-06: 폰에서는 토스 결제가 됐는데 95초에 끊겨 bridge_down 으로 접고 결제창을 닫아 PC 주문이 안 끝났다
LONG_TOOL_TIMEOUT_S = 7 * 60.0 + 10.0
LONG_TOOLS = frozenset({'phone_approve_payment', 'wait_for_sms_code'})
DEFAULT_BUSY_RETRIES = 3
DEFAULT_BUSY_WAIT_S = 1.0
# 409 busy 로 기다린 초를 받는 곳 — 작업 시간 상한에서 빼 준다(agents.base 가 등록한다)
_BUSY_LISTENERS: list[Callable[[float], None]] = []


def on_busy_wait(listener: Callable[[float], None]) -> None:
    _BUSY_LISTENERS.append(listener)


def notify_busy_wait(seconds: float) -> None:
    for listener in _BUSY_LISTENERS:
        listener(seconds)

# HTTP 상태 → 실패 사유. 409 는 재시도 뒤에 따로 정한다
_STATUS_REASON = {
    401: FailReason.PERMISSION_DENIED,
    403: FailReason.PERMISSION_DENIED,
    # 404 는 권한이 아니라 그 이름의 도구가 앱에 없다는 뜻이다 — 구현 누락으로 센다
    404: FailReason.UNKNOWN,
    504: FailReason.BRIDGE_DOWN,
}


class BridgeError(Exception):
    """브릿지 호출 실패. 사유는 FailReason 으로 고정한다."""

    def __init__(self, reason: FailReason, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.reason = reason
        self.status = status


@dataclass(frozen=True)
class BridgeResult:
    """도구 호출 결과. result 는 채팅 AI 가 보는 것과 같은 본문 문자열이다."""

    result: str
    steps: tuple[tuple[str, bool], ...]


# 이 프로세스가 with_lane 으로 만든 레인 이름 — 탭 정리(queue/tabs.TabJanitor)가 "하네스 탭" 을 가리는 기준.
# 실기 2026-10-26: buyer 레인(musinsa-edelvise06·-q-·-cross)·operator 탭이 소유 목록에 없어 한 번도 안 닫혀 44개까지 쌓였다
_HARNESS_LANES: set[str] = set()


def harness_lanes() -> frozenset[str]:
    """이 프로세스가 지금까지 만든 레인 이름들."""
    return frozenset(_HARNESS_LANES)


def _script_args(raw: str) -> str:
    """run_script 의 args(JSON 문자열) 속 profile 도 아이디로 맞춘다. 바꿀 것이 없으면 그대로.

    저장 스크립트는 이 값으로 탭을 연다 — 이메일형이 그대로 가면 로그아웃 상태의 다른 프로필이 열린다
    (실기 2026-12-12 21315237697083299: 29CM 3계정 모두 주문서로 못 넘어감).
    """
    try:
        data = json.loads(raw)
    except ValueError:
        return raw
    if not isinstance(data, dict) or not isinstance(data.get('profile'), str):
        return raw
    profile = profile_of(data['profile'])
    if profile == data['profile']:
        return raw
    return json.dumps({**data, 'profile': profile}, ensure_ascii=False)


class BridgeClient:
    """도구 1건을 부르는 클라이언트. 에이전트마다 scoped() 로 좁혀서 쓴다."""

    def __init__(
        self,
        url: str,
        token: str,
        *,
        allowed: Sequence[str],
        timeout_s: float = DEFAULT_TIMEOUT_S,
        busy_retries: int = DEFAULT_BUSY_RETRIES,
        busy_wait_s: float = DEFAULT_BUSY_WAIT_S,
        client: httpx.Client | None = None,
        lane: str | None = None,
        window: int | None = None,
    ) -> None:
        self._url = url.rstrip('/')
        # 레인(X-Samba-Lane) — 레인이 다르면 앱이 동시에 받는다(계정 동시 비교)
        self._lane = lane
        # 창 번호(X-Samba-Window) — 없으면 기본 창. Skydive 가 주문서를 만든 창에서 그대로 결제할 때 쓴다
        self._window = window
        self._token = token
        self._allowed = tuple(allowed)
        self._timeout_s = timeout_s
        self._busy_retries = busy_retries
        self._busy_wait_s = busy_wait_s
        self._client = client or httpx.Client(timeout=timeout_s)

    def scoped(self, allowed: Sequence[str]) -> 'BridgeClient':
        """허용 목록만 좁힌 사본. 감독자가 에이전트마다 만들어 넘긴다."""
        return BridgeClient(
            self._url,
            self._token,
            allowed=allowed,
            timeout_s=self._timeout_s,
            busy_retries=self._busy_retries,
            busy_wait_s=self._busy_wait_s,
            client=self._client,
            lane=self._lane,
            window=self._window,
        )

    def with_window(self, window: int | None) -> 'BridgeClient':
        """같은 레인·허용 목록으로 창만 바꾼 사본."""
        copy = self.scoped(self._allowed)
        copy._window = window
        return copy

    def with_lane(self, lane: str | None) -> 'BridgeClient':
        """같은 허용 목록으로 레인만 바꾼 사본. 만든 레인 이름은 등록부에 남긴다(탭 정리가 소유 레인으로 본다)."""
        if lane:
            _HARNESS_LANES.add(lane)
        return BridgeClient(
            self._url,
            self._token,
            allowed=self._allowed,
            timeout_s=self._timeout_s,
            busy_retries=self._busy_retries,
            busy_wait_s=self._busy_wait_s,
            client=self._client,
            lane=lane,
            window=self._window,
        )

    def supports_lanes(self) -> bool:
        """앱이 레인을 아는가 — 레인을 붙여 부르면 응답에 레인 이름이 돌아와야 한다(예전 앱은 무시한다)."""
        try:
            r = self._client.post(
                f'{self._url}/tool/list_tabs',
                headers={**self._headers(), 'X-Samba-Lane': 'lane-probe'},
                json={'args': {}},
            )
            return r.status_code == 200 and r.json().get('lane') == 'lane-probe'
        except (httpx.HTTPError, ValueError):
            return False

    @property
    def allowed(self) -> tuple[str, ...]:
        return self._allowed

    def timeout_for(self, name: str) -> float:
        """도구별 HTTP 제한 시간 — 폰을 기다리는 긴 도구만 길게, 나머지는 기본값."""
        if name in LONG_TOOLS:
            return max(self._timeout_s, LONG_TOOL_TIMEOUT_S)
        return self._timeout_s

    def health(self) -> list[str]:
        """앱이 살아 있는지 + 부를 수 있는 도구 이름."""
        try:
            r = self._client.get(f'{self._url}/health', headers=self._headers())
        except httpx.HTTPError as e:
            raise BridgeError(
                FailReason.BRIDGE_DOWN, f'브릿지 연결 실패: {type(e).__name__}'
            ) from e
        if r.status_code != 200:
            raise BridgeError(*self._fail(r))
        tools = r.json().get('tools', [])
        return [str(t) for t in tools]

    def call(self, name: str, /, **args: object) -> BridgeResult:
        """도구 1건 호출. 허용 목록 밖이면 나가지 않고 바로 권한 부족이다.

        도구 이름은 위치 전용(`/`)이다 — args 안에 `name` 키를 넣는 도구
        호출(예: run_script)과 충돌하지 않게.
        """
        if name not in self._allowed:
            raise BridgeError(
                FailReason.PERMISSION_DENIED,
                f'허용 목록 밖 도구: {name} (허용: {", ".join(self._allowed)})',
            )
        # 이메일형 계정 이름이 새 프로필 폴더를 만들지 않게 한 계정 = 프로필 하나로 맞춘다(profiles.py)
        if isinstance(args.get('profile'), str):
            args = {**args, 'profile': profile_of(args['profile'])}
        if name == 'run_script' and isinstance(args.get('args'), str):
            args = {**args, 'args': _script_args(args['args'])}
        attempts = self._busy_retries + 1
        for i in range(attempts):
            try:
                r = self._client.post(
                    f'{self._url}/tool/{name}',
                    headers=self._headers(),
                    json={'args': args},
                    timeout=self.timeout_for(name),
                )
            except httpx.TimeoutException as e:
                raise BridgeError(FailReason.BRIDGE_DOWN, f'도구 시간 초과: {name}') from e
            except httpx.HTTPError as e:
                raise BridgeError(
                    FailReason.BRIDGE_DOWN, f'브릿지 연결 실패: {type(e).__name__}'
                ) from e
            if r.status_code == 200:
                body = r.json()
                steps = tuple(
                    (str(s.get('label', '')), bool(s.get('ok'))) for s in body.get('steps', [])
                )
                return BridgeResult(result=str(body.get('result', '')), steps=steps)
            if r.status_code == 409:
                if i < attempts - 1:
                    time.sleep(self._busy_wait_s)
                    notify_busy_wait(self._busy_wait_s)
                    continue
                # 채팅 실행 중이거나 앱이 읽기 전용 모드라 세션을 못 연다
                raise BridgeError(
                    FailReason.BRIDGE_DOWN, f'브릿지가 계속 busy 다({attempts}회 시도)', 409
                )
            raise BridgeError(*self._fail(r))
        # 고리는 항상 return 이나 raise 로 끝난다(409 마지막 시도도 raise) — 여기는 닿지 않는다

    def close(self) -> None:
        """HTTP 연결을 닫는다. scoped() 사본은 같은 커넥션을 공유하니 한 번만 닫는다."""
        self._client.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _headers(self) -> dict[str, str]:
        headers = {'X-Samba-Token': self._token, 'content-type': 'application/json'}
        if self._lane:
            headers['X-Samba-Lane'] = self._lane
        if self._window is not None:
            headers['X-Samba-Window'] = str(self._window)
        return headers

    @staticmethod
    def _fail(r: httpx.Response) -> tuple[FailReason, str, int]:
        """응답 → (사유, 메시지, 상태). 메시지에 토큰은 들어가지 않는다(응답 본문만 쓴다)."""
        reason = _STATUS_REASON.get(r.status_code, FailReason.UNKNOWN)
        try:
            detail = str(r.json().get('error', ''))
        except ValueError:
            detail = ''
        return reason, f'브릿지 {r.status_code}: {detail}'.strip(), r.status_code
