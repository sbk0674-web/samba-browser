"""29CM 로그인 쿠키를 삼바 서버로 옮겨 둔다 — 오토튠 29CM 원가 갱신용(자동로그인 계정 쿠키).

배경(2026-12-09):
  - 서버 오토튠은 29CM 자동로그인 계정(성희·edelvise06)의 쿠키로 회원 혜택가를 읽는다.
  - 29CM 접근 토큰 수명은 1시간(실측 iat 18:44 → exp 19:44). 계정 쿠키는 10-06 것 그대로라 401 이었다.
  - 삼바브라우저 프로필(edelvise06)은 29CM 에 로그인돼 있다.
그래서 작업 사이 틈에 30분마다:
  1) 그 프로필로 29CM 마이페이지를 새로 연다(사이트가 토큰을 새로 받는다)
  2) 앱 브릿지 /cookies/site 로 그 프로필의 29CM 쿠키를 꺼낸다(29cm.co.kr 만 허용)
  3) 서버 /internal/harness/29cm/cookie 로 보낸다 — 서버가 29CM 회원 정보로 계정을 직접 고르고,
     로그인 안 되는 쿠키는 저장하지 않는다(422)
  4) 422(로그아웃)면 키마스터 login 으로 한 번 로그인하고 다시 보낸다. 비밀번호는 앱 키마스터가 넣는다 —
     하네스는 값을 보지 않는다. 자동 로그인은 6시간에 한 번까지(계정 잠김 방지)
쿠키 값은 로그·예외 메시지에 남기지 않는다. 끄려면 SAMBA_29CM_COOKIE=0.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from typing import Any

_log = logging.getLogger(__name__)

INTERVAL_S = 30 * 60
RETRY_S = 10 * 60
LOGIN_GAP_S = 6 * 60 * 60
HOST = '29cm.co.kr'
MYPAGE = 'https://www.29cm.co.kr/mypage'

# 프로필로 마이페이지를 새로 열고(앞 탭은 기억), 주소가 자리 잡을 때까지 기다린 뒤 탭 번호와 주소를 돌려준다.
# 아무것도 누르지 않는다. 탭은 파이썬 쪽이 다 쓴 뒤 닫는다
VISIT_JS = r"""
const profile=__PROFILE__;
const before=await tabs.list();
const previous=before.find(t=>t.active);
const opened=String(await tabs.open({url:__URL__,profile}));
const tab=(opened.match(/^ok: tab (\S+)/)||[])[1];
if(!tab)return {tab:null,why:'open'};
if(!String(await tabs.switch(tab)).startsWith('ok:'))return {tab,why:'switch',previous:previous&&previous.id};
let u='';
for(let n=0;n<16;n++){u=String(await page.url());if(/29cm\.co\.kr/i.test(u)&&n>=6)break;await sleep(500);}
return {tab,url:u.split('?')[0],previous:previous&&previous.id};
"""


def _parse(raw: str) -> dict[str, Any]:
    from samba_agent.agents.base import split_page_dialogs

    body, _ = split_page_dialogs(str(raw))
    out = json.loads(body)
    if not isinstance(out, dict):
        raise TypeError('run_js 결과가 객체가 아니다')
    return out


def pick_login_label(raw: str, username: str) -> str | None:
    """키마스터 list_accounts 결과에서 이 아이디의 라벨 하나. 아이디 정확 일치 → '아이디@…' 순. 여럿·없음이면 None."""
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    # 키마스터는 탭 사이트에 따라 {'accounts': [...]} 또는 목록 그대로를 준다(실측 2026-12-09 둘 다)
    rows = (
        data
        if isinstance(data, list)
        else (data.get('accounts') if isinstance(data, dict) else None)
    )
    labels = [str(a.get('label') or '') for a in (rows or []) if isinstance(a, dict)]
    key = username.strip().lower()
    exact = [x for x in labels if x.lower() == key]
    if len(exact) == 1:
        return exact[0]
    local = [x for x in labels if x.lower().split('@', 1)[0] == key]
    return local[0] if len(local) == 1 else None


class Cm29CookieKeeper:
    """워커가 큐를 집기 직전에 부른다(구매 작업과 같은 스레드). 때가 아니면 바로 돌아온다."""

    def __init__(
        self,
        *,
        status: Callable[[], dict[str, Any]],
        save: Callable[[str], dict[str, Any]],
        export: Callable[[str], str | None],
        tool: Callable[..., str],
        interval_s: float = INTERVAL_S,
        retry_s: float = RETRY_S,
        login_gap_s: float = LOGIN_GAP_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._status = status
        self._save = save
        self._export = export
        self._tool = tool
        self._interval_s = interval_s
        self._retry_s = retry_s
        self._login_gap_s = login_gap_s
        self._clock = clock
        self._due = clock()
        self._last_login: float | None = None
        # 마지막 결과 — 'saved' · 'signed_out' · 'skip' · 'error'
        self.last: str | None = None

    def __call__(self) -> None:
        now = self._clock()
        if now < self._due:
            return
        self._due = now + self._retry_s
        try:
            self.last = self._run(now)
        except Exception as e:  # noqa: BLE001 — 쿠키 갱신 실패가 구매 큐를 멈추면 안 된다
            self.last = 'error'
            _log.warning(
                '[29CM 쿠키] 갱신 못 함(%s) — %d분 뒤 다시', type(e).__name__, self._retry_s // 60
            )
            return
        if self.last in ('saved', 'skip'):
            self._due = now + self._interval_s

    def _run(self, now: float) -> str:
        from samba_agent.profiles import profile_of

        st = self._status()
        acc = st.get('account') if isinstance(st, dict) else None
        username = str((acc or {}).get('username') or '').strip()
        if not username:
            _log.info('[29CM 쿠키] 자동로그인 계정 없음 — 건너뜀')
            return 'skip'
        profile = profile_of(username)
        visit = self._visit(profile)
        tab = visit.get('tab')
        if not tab:
            raise RuntimeError('tab')
        try:
            if self._push(profile):
                return 'saved'
            if self._last_login is not None and now - self._last_login < self._login_gap_s:
                _log.warning(
                    '[29CM 쿠키] %s 로그아웃 — 자동 로그인은 6시간에 한 번까지, 기다린다', profile
                )
                return 'signed_out'
            self._last_login = now
            if not self._login(profile, str(tab)):
                return 'signed_out'
            self._tool('wait', ms=4000)
            # 로그인 뒤 마이페이지를 한 번 더 새로 열어 토큰을 받게 한다(그 탭도 닫는다)
            again = self._visit(profile).get('tab')
            if again:
                self._tool('close_tab', id=str(again))
            if self._push(profile):
                _log.info('[29CM 쿠키] %s 자동 로그인 뒤 저장', profile)
                return 'saved'
            _log.warning(
                '[29CM 쿠키] %s 자동 로그인 뒤에도 로그인 안 됨 — 사람이 확인해야 한다', profile
            )
            return 'signed_out'
        finally:
            try:
                self._tool('close_tab', id=str(tab))
                if visit.get('previous'):
                    self._tool('switch_tab', id=str(visit['previous']))
            except Exception as e:  # noqa: BLE001 — 탭 정리 실패는 다음 정리(TabJanitor)가 맡는다
                _log.info('[29CM 쿠키] 탭 정리 못 함(%s)', type(e).__name__)

    def _visit(self, profile: str) -> dict[str, Any]:
        code = VISIT_JS.replace('__PROFILE__', json.dumps(profile), 1).replace(
            '__URL__', json.dumps(MYPAGE), 1
        )
        return _parse(self._tool('run_js', code=code, safety='no_pay'))

    def _push(self, profile: str) -> bool:
        """프로필 쿠키를 꺼내 서버에 보낸다. 저장되면 True, 로그아웃(422)이면 False. 그 밖의 실패는 예외."""
        from samba_agent.wave.client import WaveError

        cookie = self._export(profile)
        if not cookie:
            return False
        try:
            out = self._save(cookie)
        except WaveError as e:
            if e.status == 422:
                return False
            raise
        _log.info('[29CM 쿠키] %s → %s 저장', profile, out.get('account_label') or '-')
        return True

    def _login(self, profile: str, tab: str) -> bool:
        self._tool('switch_tab', id=tab)
        label = pick_login_label(self._tool('list_accounts'), profile)
        if not label:
            _log.warning(
                '[29CM 쿠키] %s 로그아웃 — 키마스터에 맞는 29CM 계정이 하나로 안 정해져 로그인 안 함',
                profile,
            )
            return False
        out = self._tool('login', accountLabel=label).strip()
        if out.startswith(('submitted', 'already signed in')):
            _log.info('[29CM 쿠키] %s 키마스터 로그인 제출', profile)
            return True
        _log.warning('[29CM 쿠키] %s 키마스터 로그인 안 됨: %s', profile, out[:80])
        return False


def export_site_cookie(bridge_url: str, token: str, profile: str, host: str = HOST) -> str | None:
    """앱 브릿지에서 프로필의 사이트 쿠키 한 줄. 프로필이 안 열려 있으면 None."""
    import httpx

    r = httpx.post(
        f'{bridge_url.rstrip("/")}/cookies/site',
        headers={'X-Samba-Token': token, 'content-type': 'application/json'},
        json={'profile': profile, 'host': host},
        timeout=15.0,
    )
    if r.status_code == 404:
        return None
    r.raise_for_status()
    body = r.json()
    cookie = body.get('cookie') if isinstance(body, dict) else None
    return str(cookie) if cookie else None


def make_cm29_cookie_keeper(
    bridge_url: str, bridge_token: str, wave: Any
) -> Cm29CookieKeeper | None:
    """운영용 조립. 서버 클라이언트가 없으면 None."""
    if wave is None:
        return None
    from samba_agent.bridge.client import BridgeClient

    bridge = BridgeClient(
        bridge_url,
        bridge_token,
        allowed=('run_js', 'wait', 'switch_tab', 'close_tab', 'list_accounts', 'login'),
        timeout_s=60.0,
        busy_retries=2,
        busy_wait_s=1.0,
    ).with_lane('cm29-cookie')
    return Cm29CookieKeeper(
        status=wave.cm29_cookie_status,
        save=wave.cm29_cookie_save,
        export=lambda profile: export_site_cookie(bridge_url, bridge_token, profile),
        tool=lambda name, **kw: bridge.call(name, **kw).result,
    )
