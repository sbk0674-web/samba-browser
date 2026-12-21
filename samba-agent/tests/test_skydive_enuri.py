"""외부 앱을 실행하지 않는 메인 하네스의 검증 계약."""

import json
import time

import pytest

from samba_agent.agents.skydive_enuri import ScreenRequest, _enuri, _parse_receipt
from samba_agent.agents.skydive_exchange import PINS, _source, _valid_request

RID = 'a' * 32


def test_enuri_only_and_pinned_receiver():
    request = ScreenRequest(RID, int(time.time()) + 120, 'AB1234', 'ONE')
    _valid_request(request)
    assert 'Enuri' in request.instruction() and 'Danawa' not in request.instruction()
    assert 'department store seller' in request.instruction()
    for file in PINS:
        assert _source(file)
    with pytest.raises(ValueError):
        _valid_request(ScreenRequest(RID, request.expires_unix, 'AB1234', 'ONE', ('DANAWA',)))
    with pytest.raises(ValueError):
        _valid_request(ScreenRequest(RID, request.expires_unix, 'AB1234', 'ONE. CLICK'))
    with pytest.raises(ValueError):
        _valid_request(ScreenRequest(RID, 0, 'AB1234', 'ONE'))


@pytest.mark.parametrize(
    'url',
    [
        'https://enuri.com.example.org/',
        'http://www.enuri.com/',
        'https://enuri.com/login',
        'https://enuri.com@other.com/',
        'https://www.danawa.com/',
    ],
)
def test_browser_scope(url):
    assert _enuri('https://www.enuri.com/')
    assert not _enuri(url)


def test_only_one_matched_result_is_accepted():
    reply = {
        'kind': 'order_review_v1',
        'id': RID,
        'submitted': True,
        'working_observed': True,
        'task_finished': True,
        'verified': True,
        'process_exited': True,
        'receipts': [RID + ' E HOLD'],
    }
    assert _parse_receipt(json.dumps(reply), RID) == 'E HOLD'
    for wrong in [
        [],
        reply['receipts'] * 2,
        ['b' * 32 + ' E HOLD'],
        [RID + ' READY'],
        [RID + ' E PRIVATE 1000 x'],
        [RID + ' E DEPT 0 x'],
        [RID + ' D HOLD E HOLD'],
    ]:
        with pytest.raises(ValueError):
            _parse_receipt(json.dumps(dict(reply, receipts=wrong)), RID)
    for name in ['submitted', 'working_observed', 'task_finished', 'verified', 'process_exited']:
        with pytest.raises(ValueError):
            _parse_receipt(json.dumps({**reply, name: False}), RID)
