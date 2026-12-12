"""한 계정 = 브라우저 프로필 하나(실기 2026-12-09 29CM 이메일형 프로필 중복)."""

import httpx

from samba_agent.bridge.client import BridgeClient
from samba_agent.profiles import profile_of, same_profile


def test_이메일형_계정은_아이디_프로필로_맞춘다():
    assert profile_of('hwangnol06@naver.com') == 'hwangnol06'
    assert profile_of(' cannonfort ') == 'cannonfort'
    assert profile_of('') == ''
    assert profile_of(None) == ''
    # 앞부분이 비면 원래 값을 그대로 둔다(엉뚱한 빈 프로필 금지)
    assert profile_of('@naver.com') == '@naver.com'


def test_이메일형과_아이디형은_같은_프로필이다():
    assert same_profile('hwangnol06', 'hwangnol06@naver.com')
    assert same_profile('Edelvise06@naver.com', 'edelvise06')
    assert not same_profile('roasterydg', 'roaterydg')
    assert not same_profile('hwangnol06', '')


def test_브릿지는_프로필_인자를_아이디로_바꿔_보낸다():
    seen: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        import json as _json

        seen.append(_json.loads(request.content)['args'])
        return httpx.Response(200, json={'ok': True, 'result': 'tab 1', 'steps': []})

    client = BridgeClient(
        'http://bridge',
        'tok',
        allowed=['new_tab', 'login'],
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    client.call('new_tab', url='https://www.29cm.co.kr/', profile='hwangnol06@naver.com')
    client.call('login', accountLabel='hwangnol06@naver.com')
    assert seen[0]['profile'] == 'hwangnol06'
    # 비밀번호 조회용 키마스터 이름은 그대로 둔다
    assert seen[1]['accountLabel'] == 'hwangnol06@naver.com'


def test_브릿지는_저장_스크립트_인자_속_프로필도_아이디로_바꿔_보낸다():
    # 실기 2026-12-12 21315237697083299: run_script 의 args(JSON 문자열) 속 'edelvise06@naver.com' 이 그대로 나가
    # 로그아웃 상태의 이메일형 프로필이 열렸고, 모든 계정이 주문서로 못 넘어갔다
    import json

    seen: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content)['args'])
        return httpx.Response(200, json={'ok': True, 'result': '{}', 'steps': []})

    client = BridgeClient(
        'http://bridge',
        'tok',
        allowed=['run_script'],
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    args = {'sku': '4335318', 'account': 'edelvise06@naver.com', 'profile': 'edelvise06@naver.com'}
    client.call('run_script', name='cm29_product_snapshot', args=json.dumps(args))
    sent = json.loads(str(seen[0]['args']))
    assert sent['profile'] == 'edelvise06'
    # 계정 이름(근거·결과 대조에 쓰는 값)은 그대로 둔다
    assert sent['account'] == 'edelvise06@naver.com'
    assert seen[0]['name'] == 'cm29_product_snapshot'
