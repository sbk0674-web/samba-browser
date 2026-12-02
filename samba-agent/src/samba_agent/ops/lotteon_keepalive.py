"""롯데온 주문 프로필의 로그인 세션 유지 — 작업 사이에 롯데온 홈을 한 번 열어 로그인이 살아 있는지 보고 남긴다.

배경(2026-12-02, 주문 760223811616771 · 20261202103356775:001 수리에서 확인한 것):
롯데온은 비밀번호를 넣지 않고, 사용자가 주문 프로필에 로그인해 둔 세션을 그대로 쓴다. 그 세션이
11-26·11-28·12-02 세 번 밤사이에 끊겼다.
  - 세 번 모두 롯데온을 6.5시간 넘게 안 쓴 뒤였다(8.3·11.0·6.5시간). 11-28 로그인 뒤 나흘 동안
    5시간 미만 간격으로 137번 쓰는 사이에는 한 번도 안 끊겼다.
  - 끊긴 뒤에도 프로필의 로그인 쿠키(11-28 15:17 발급, 만료 14일)는 그대로 있었다 — 서버 쪽 세션만 끝났다.
  - PC 로그인 화면에는 '자동 로그인' 선택지가 없다('아이디 저장'뿐, 쿠키 fo_at_yn=N).
  - 앱은 그 사이 꺼진 적이 없고, 롯데온 로그아웃·로그인 화면으로 간 기록도 없다.
그래서 '오래 안 쓰면 서버가 세션을 끝낸다'로 보고, 큐가 작업을 집기 직전 틈에 90분마다 홈을 한 번 연다.
까닭이 달라 또 끊기더라도 이 로그로 '언제 끊겼는지'를 90분 단위로 알 수 있다(지금까지는 다음 주문이 올 때야 알았다).

비밀번호는 넣지 않는다. 끊겨 있으면 로그만 남긴다 — 다시 로그인하는 것은 사용자다.
끄려면 SAMBA_LOTTEON_KEEPALIVE=0.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable, Sequence

_log = logging.getLogger(__name__)

# 홈을 여는 간격. 끊긴 세 번 중 가장 짧은 공백(6.5시간)·버틴 가장 긴 공백(약 6시간)보다 넉넉히 짧게 둔다
INTERVAL_S = 90 * 60
# 브릿지가 바쁘거나 화면이 안 떠 판정을 못 했을 때 다시 볼 간격
RETRY_S = 10 * 60

# 주문 프로필로 홈을 새로 연다(이미 떠 있는 탭은 서버에 요청이 안 가니 쓰지 않는다). 아무것도 누르지 않는다.
# '로그아웃' 이 보이면 로그인됨, 8초 넘게 '로그인/회원가입' 만 보이면 끊김, 둘 다 못 보면 판정 안 함(null).
# 내가 연 탭만 닫고, 앞에 있던 탭으로 돌아간다(구매 단계의 로그인 확인과 같은 방식)
KEEPALIVE_JS = r"""
const profile=__PROFILE__;
const before=await tabs.list();
const previous=before.find(t=>t.active);
const lotto=(u)=>/^https:\/\/www\.lotteon\.com(?:[/?#]|$)/i.test(u||'');
const t0=Date.now();
let owned;
try {
  const opened=String(await tabs.open({url:'https://www.lotteon.com/',profile}));
  owned=(opened.match(/^ok: tab (\S+)/)||[])[1];
  if(!owned)return {signed_in:null,why:'open'};
  if(!String(await tabs.switch(owned)).startsWith('ok:'))return {signed_in:null,why:'switch'};
  let link=false;
  for(let n=0;n<20;n++){
    const u=String(await page.url());
    if(lotto(u)&&!/login/i.test(u)){
      const id=await page.idOf('로그아웃');
      if(typeof id==='number'&&id>=0)return {signed_in:true,ms:Date.now()-t0};
      const li=await page.idOf('로그인/회원가입');
      link=typeof li==='number'&&li>=0;
      if(link&&Date.now()-t0>8000)return {signed_in:false,ms:Date.now()-t0};
    }
    await sleep(500);
  }
  return {signed_in:null,why:link?'link-only':'no-header',ms:Date.now()-t0};
}finally{if(owned)await tabs.close(owned).catch(()=>{});if(previous)await tabs.switch(previous.id).catch(()=>{});}
"""


class LotteonKeepalive:
    """워커가 큐를 집기 직전에 부른다(구매 작업과 같은 스레드라 겹치지 않는다). 때가 아니면 바로 돌아온다."""

    def __init__(
        self,
        run_js: Callable[[str], str],
        profiles: Sequence[str],
        *,
        interval_s: float = INTERVAL_S,
        retry_s: float = RETRY_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._run_js = run_js
        self._profiles = tuple(p for p in profiles if p)
        self._interval_s = interval_s
        self._retry_s = retry_s
        self._clock = clock
        # 기동 뒤 첫 틈에 한 번 본다
        self._due = clock()
        # 프로필별 마지막 판정(True 유지 · False 끊김 · None 판정 못 함)
        self.last: dict[str, bool | None] = {}

    def __call__(self) -> None:
        if not self._profiles:
            return
        now = self._clock()
        if now < self._due:
            return
        # 판정을 못 해도 매 주기(2초) 두드리지 않게 먼저 미뤄 둔다
        self._due = now + self._retry_s
        answered = True
        for profile in self._profiles:
            state = self._check(profile)
            self.last[profile] = state
            answered = answered and state is not None
        if answered:
            self._due = now + self._interval_s

    def _check(self, profile: str) -> bool | None:
        code = KEEPALIVE_JS.replace('__PROFILE__', json.dumps(profile), 1)
        retry_min = int(self._retry_s // 60)
        try:
            out = _parse(self._run_js(code))
        except Exception as e:  # noqa: BLE001 — 세션 유지 실패가 구매 큐를 멈추면 안 된다
            _log.warning(
                '[롯데온 세션 유지] %s 확인 못 함(%s) — %d분 뒤 다시',
                profile,
                type(e).__name__,
                retry_min,
            )
            return None
        signed = out.get('signed_in')
        ms = out.get('ms')
        sec = f'{ms / 1000:.1f}초' if isinstance(ms, (int, float)) else '-'
        if signed is True:
            _log.info('[롯데온 세션 유지] %s 로그인 유지 확인(%s)', profile, sec)
            return True
        if signed is False:
            _log.warning(
                '[롯데온 세션 유지] %s 로그인 끊김(%s) — 사용자가 이 프로필 탭에서 롯데온에 로그인해야 한다'
                '(비밀번호는 넣지 않는다)',
                profile,
                sec,
            )
            return False
        _log.warning(
            '[롯데온 세션 유지] %s 화면이 안 떠 판정 못 함(%s) — %d분 뒤 다시',
            profile,
            str(out.get('why') or '-')[:40],
            retry_min,
        )
        return None


def _parse(raw: str) -> dict[str, object]:
    """run_js 결과 → dict. 앱이 앞에 붙이는 `page dialog: "…"` 줄은 떼고 읽는다. 형식이 다르면 예외."""
    # 순환 import 를 피해 늦게 부른다
    from samba_agent.agents.base import split_page_dialogs

    body, _ = split_page_dialogs(str(raw))
    out = json.loads(body)
    if not isinstance(out, dict):
        raise TypeError('run_js 결과가 객체가 아니다')
    return out


def lotteon_profiles() -> list[str]:
    """롯데온 주문 프로필 = sources.yaml 의 롯데온 buy_accounts(구매 단계가 로그인 확인에 쓰는 것과 같은 값)."""
    from samba_agent.sources import default_sources

    source = default_sources().by_id('LOTTEON')
    if source is None or source.status != 'active':
        return []
    return [str(a) for a in source.buy_accounts if a]


def make_lotteon_keepalive(bridge_url: str, bridge_token: str) -> LotteonKeepalive | None:
    """운영용 조립. 주문 프로필이 없으면 None(안 돈다).

    브릿지가 바쁘면(409) 오래 기다리지 않고 포기한다 — 구매 클라이언트처럼 10분씩 기다리면 큐가 그만큼 선다.
    """
    from samba_agent.bridge.client import BridgeClient

    profiles = lotteon_profiles()
    if not profiles:
        return None
    bridge = BridgeClient(
        bridge_url,
        bridge_token,
        allowed=('run_js',),
        timeout_s=40.0,
        busy_retries=2,
        busy_wait_s=1.0,
    )
    return LotteonKeepalive(
        lambda code: bridge.call('run_js', code=code, safety='no_pay').result, profiles
    )
