"""29CM 쿠키 옮기기 — 로그인돼 있으면 저장만, 로그아웃이면 키마스터 로그인 1회(6시간 간격), 탭은 닫는다."""

import json

from samba_agent.failures import FailReason
from samba_agent.ops.cm29_cookie import Cm29CookieKeeper, pick_login_label
from samba_agent.wave.client import WaveError


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def make(saves, *, accounts=None, login_out='submitted: check the page'):
    calls = []
    clock = Clock()
    opened = iter(['t1', 't2', 't3', 't4', 't5', 't6'])

    def tool(name, **kw):
        calls.append((name, kw.get('id') or kw.get('accountLabel')))
        if name == 'run_js':
            return json.dumps(
                {'tab': next(opened), 'url': 'https://www.29cm.co.kr/mypage', 'previous': 'p0'}
            )
        if name == 'list_accounts':
            return json.dumps({'accounts': accounts or []})
        if name == 'login':
            return login_out
        return 'ok'

    def save(cookie):
        ok = saves.pop(0)
        if not ok:
            raise WaveError(FailReason.UNKNOWN, '삼바웨이브 422', 422)
        return {'account_label': '성희'}

    k = Cm29CookieKeeper(
        status=lambda: {'account': {'username': 'edelvise06'}, 'valid': False},
        save=save,
        export=lambda profile: 'access_token=x' if profile == 'edelvise06' else None,
        tool=tool,
        clock=clock,
    )
    return k, calls, clock


def test_로그인돼_있으면_저장하고_탭을_닫고_30분_뒤에_다시():
    k, calls, clock = make([True])
    k()
    assert k.last == 'saved'
    assert ('close_tab', 't1') in calls and ('switch_tab', 'p0') in calls
    assert not any(c[0] == 'login' for c in calls)
    calls.clear()
    clock.t += 29 * 60
    k()
    assert calls == []


def test_로그아웃이면_키마스터_로그인_한번_뒤_저장():
    k, calls, _ = make(
        [False, True], accounts=[{'label': 'buyer02@naver.com'}, {'label': 'edelvise06@naver.com'}]
    )
    k()
    assert k.last == 'saved'
    assert ('login', 'edelvise06@naver.com') in calls
    assert ('close_tab', 't2') in calls and ('close_tab', 't1') in calls


def test_자동_로그인은_6시간에_한번까지():
    k, calls, clock = make([False, False, False], accounts=[{'label': 'edelvise06@naver.com'}])
    k()
    assert k.last == 'signed_out'
    calls.clear()
    clock.t += 11 * 60
    k()
    assert k.last == 'signed_out'
    assert not any(c[0] == 'login' for c in calls)


def test_계정_라벨이_하나로_안_정해지면_로그인_안함():
    k, calls, _ = make(
        [False], accounts=[{'label': 'edelvise06@naver.com'}, {'label': 'edelvise06@daum.net'}]
    )
    k()
    assert k.last == 'signed_out'
    assert not any(c[0] == 'login' for c in calls)
    assert ('close_tab', 't1') in calls


def test_pick_login_label():
    raw = json.dumps({'accounts': [{'label': 'edelvise06'}, {'label': 'edelvise06@naver.com'}]})
    assert pick_login_label(raw, 'edelvise06') == 'edelvise06'
    assert pick_login_label(json.dumps({'accounts': []}), 'edelvise06') is None
    assert pick_login_label('not json', 'edelvise06') is None


def test_예외는_삼키고_10분_뒤_다시():
    k, calls, clock = make([])
    k._status = lambda: (_ for _ in ()).throw(RuntimeError('boom'))
    k()
    assert k.last == 'error'
    clock.t += 9 * 60
    calls.clear()
    k()
    assert calls == []


def test_pick_login_label_accepts_bare_list():
    import json

    from samba_agent.ops.cm29_cookie import pick_login_label

    raw = json.dumps([{'label': 'edelvise06'}, {'label': 'other'}])
    assert pick_login_label(raw, 'edelvise06') == 'edelvise06'
    assert pick_login_label(json.dumps({'accounts': []}), 'edelvise06') is None
