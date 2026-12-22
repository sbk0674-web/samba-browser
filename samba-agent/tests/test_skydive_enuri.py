"""외부 앱을 실행하지 않는 메인 하네스의 검증 계약."""

import json
import time

import pytest

from samba_agent.agents.skydive_enuri import ScreenRequest, _enuri, _parse_receipt
from samba_agent.agents.skydive_exchange import PINS, _source, _valid_request

RID = 'a' * 32


def test_active_desktop_allows_profile_checks_in_background_only(monkeypatch):
    from types import SimpleNamespace
    from samba_agent.agents import skydive_enuri as main
    from samba_agent.agents.skydive_login import signed_musinsa
    from samba_agent.export import idle

    product = 'https://www.musinsa.com/products/1234'
    calls = []
    tabs = []
    lanes = []

    def call(tool, **args):
        calls.append(tool)
        if tool == 'list_tabs':
            result = json.dumps(tabs)
        elif tool == 'new_tab':
            assert not tabs
            tabs.append(dict(args, id='abcd1234', active=True))
            result = 'ok: tab abcd1234'
        elif tool in ('switch_tab', 'close_tab'):
            assert args['id'] == tabs[0]['id']
            if tool == 'close_tab':
                tabs.clear()
            result = 'ok'
        elif tool == 'list_accounts':
            result = json.dumps([{'label': 'first'}, {'label': 'second'}])
        elif tool == 'get_page':
            status = '로그아웃' if tabs[0]['profile'] == 'first' else '로그인'
            result = f'URL {product}\nPAGE TEXT\n{status}\n품번 AB1234'
        else:
            pytest.fail(tool)
        return SimpleNamespace(result=result)

    def lane(name):
        lanes.append(name)
        return SimpleNamespace(call=call)

    client = SimpleNamespace(_url='http://localhost', supports_lanes=lambda: True,
                             with_lane=lane, allowed={'list_tabs', 'new_tab', 'switch_tab',
                                                     'close_tab', 'get_page', 'list_accounts'})
    monkeypatch.setattr(idle, 'user_idle_seconds', lambda: 0)
    monkeypatch.setattr(main.time, 'sleep', lambda _: None)
    monkeypatch.setattr(main.skydive_desktop, 'visible_windows', lambda: pytest.fail('foreground'))
    assert signed_musinsa(client, product) == ('first',)
    assert main._musinsa_model(client, product, 'first') == 'AB1234'
    assert not tabs and len(set(lanes)) == 2
    assert calls.count('new_tab') == calls.count('close_tab') == 4
    assert 'reveal_tab' not in calls


@pytest.mark.parametrize(('title', 'expected'), [('아디다스 SL 72 / KK3074 | 무신사', 'KK3074'), ('다른 상품 / ZZ9999 | 무신사', None)])
def test_model_below_recommendations_needs_same_code_in_title(monkeypatch, title, expected):
    from contextlib import contextmanager

    from samba_agent.agents import skydive_enuri as main

    product = 'https://www.musinsa.com/products/1234'
    page = (f'URL: {product}\nTITLE: {title}\n\nINTERACTIVE ELEMENTS:\n' + '[1] link "추천"\n' * 80
            + 'PAGE TEXT:\n' + '추천 상품 / KI9843 88,990원 ' * 80 + '품번 KK3074 성별 공용')
    row = {'id': 'abcd1234', 'active': True, 'profile': 'first', 'url': product}

    @contextmanager
    def fake_tabs(_):
        yield (lambda tool, **kw: 'ok: tab abcd1234' if tool == 'new_tab' else page), (lambda: [dict(row)])

    monkeypatch.setattr(main, '_profile_tabs', fake_tabs)
    monkeypatch.setattr(main.time, 'sleep', lambda _: None)
    if expected:
        assert main._musinsa_model(None, product, 'first') == expected
    else:
        with pytest.raises(ValueError):
            main._musinsa_model(None, product, 'first')


@pytest.mark.parametrize('source,product', [
    ('MUSINSA', 'https://www.musinsa.com/products/1234'),
    ('29CM', 'https://www.29cm.co.kr/products/1234'),
    ('SSG', 'https://department.ssg.com/item/itemView.ssg?itemId=1234'),
    ('LOTTEON', 'https://www.lotteon.com/p/product/AB1234'),
])
def test_comparison_entry_points_are_source_enuri_and_only_musinsa_gets_29cm(monkeypatch, source, product):
    from contextlib import contextmanager

    from samba_agent.agents import skydive_enuri as main

    rows, opened = [], []

    def call(tool, **kw):
        if tool == 'new_tab':
            tid = f'tab-{len(opened):05}'
            opened.append(kw['url'])
            for row in rows:
                row['active'] = False
            rows.append(dict(kw, id=tid, active=True))
            return 'ok: tab ' + tid
        if tool == 'switch_tab':
            for row in rows:
                row['active'] = row['id'] == kw['id']
        elif tool == 'close_tab':
            rows[:] = [t for t in rows if t['id'] != kw['id']]
        else:
            pytest.fail(tool)

    def merchant(tool, **kw):
        assert source == 'MUSINSA'
        if tool == 'list_accounts':
            assert kw['host'] == 'musinsa.com'
            return {'result': '[{"label":"first"}]'}
        assert tool == 'get_page'
        return {'result': f'URL {product}\nPAGE TEXT\n로그아웃'}

    @contextmanager
    def window(*args, **kw):
        yield call, lambda: rows, merchant, set(), None

    monkeypatch.setattr(main, '_comparison_window', window)
    monkeypatch.setattr(main.time, 'sleep', lambda _: None)
    with main._search_window(None, RID, product=product, source=source, model='AB1234') as ctx:
        checked, _, _, profiles, ref = ctx
        main._check_affiliates(checked(), ref, {})
        musinsa = source == 'MUSINSA'
        assert profiles == (('first',) if musinsa else ())
        expected = [product, product, 'https://www.29cm.co.kr/store/search?keyword=AB1234'] if musinsa else [product]
        assert opened == expected + ['https://www.enuri.com/']
        next(t for t in rows if t['id'] == ref)['url'] = 'https://example.invalid/'
        with pytest.raises(ValueError):
            checked()


def test_comparison_requires_29cm_only_for_musinsa_and_affiliate_login():
    import re

    from samba_agent.agents.skydive_result_tab import parse_review

    req = ScreenRequest(RID, int(time.time()) + 120, 'A' * 28, 'B' * 15, profiles=16)
    _valid_request(req)
    assert re.fullmatch('[A-Za-z0-9 .,\\-]{1,850}', req.instruction())
    assert '29CM' in req.instruction() and 'No other searches' in req.instruction()
    plain = ScreenRequest(RID, req.expires_unix, 'AB1234', 'ONE')
    assert '29CM' not in plain.instruction()
    assert parse_review(f'{RID} E HOLD STOCK SOURCE=OUT ENURI=NORESULT', plain)[1]['quotes']['SOURCE']
    with pytest.raises(ValueError):
        parse_review(f'{RID} E HOLD STOCK SOURCE=OUT 29CM=OUT ENURI=NORESULT', plain)
    req = ScreenRequest(RID, req.expires_unix, 'AB1234', 'ONE', profiles=1)
    prefix = f'{RID} E BRAND 39000 M1 BEST M1=39000 ENURI=53000'
    for tail in ('', ' SOURCE=OUT', ' 29CM=HIGHER', ' 29CM=38000', ' 29CM=LOGIN',
                 ' 29CM=OUT LOTTE=52000', ' 29CM=OUT SSG=53000', ' 29CM=OUT LOTTEON=45000'):
        with pytest.raises(ValueError):
            parse_review(prefix + tail, req)
    assert parse_review(prefix + ' 29CM=HIGHER SKIP29CM=39000', req)[1]['selected'] == 'M1'
    answer = f'{RID} E BRAND 35000 29CM BEST M1=39000 29CM=35000 ENURI=53000'
    assert parse_review(answer, req)[1]['selected'] == '29CM'


@pytest.mark.parametrize('site,url', [
    ('LOTTE', 'https://www.lotteon.com/p/product/AB1234'),
    ('SSG', 'https://department.ssg.com/item/itemView.ssg?itemId=1234'),
])
def test_marketplace_must_be_original_or_verified_landing(site, url):
    from samba_agent.agents.skydive_enuri import _check_affiliates
    from samba_agent.agents.skydive_login import _product

    row = {'id': 'affiliate', 'url': url, 'profile': 'default', 'lane': 'sky-view-test'}
    with pytest.raises(ValueError):
        _check_affiliates([row], 'original', {})
    proof = {site: ('affiliate', 'default', 'sky-view-test', _product(site, url))}
    _check_affiliates([row], 'original', proof)
    for change in ({'id': 'other'}, {'profile': 'other'}, {'url': url + '9'}):
        with pytest.raises(ValueError):
            _check_affiliates([dict(row, **change)], 'original', proof)


@pytest.mark.parametrize('site,url,department', [
    ('LOTTE', 'https://www.lotteon.com/p/product/AB1234?refer=enuri', '롯데백화점'),
    ('SSG', 'https://department.ssg.com/item/itemView.ssg?itemId=1234', '신세계백화점'),
])
def test_login_on_affiliate_requires_enuri_display(site, url, department):
    from samba_agent.agents.skydive_login import check_landing

    row = {'id': 'm', 'url': url, 'profile': 'default', 'lane': 'sky-view-test', 'active': True, 'kind': 'tab'}

    def tool(name, **kw):
        assert name == 'get_page'
        return {'result': f'URL {url}\n[1] link "로그아웃"\nPAGE TEXT\n{body}'}

    for body in [department + ' 제휴가', '에누리 일반판매자', '일반회원']:
        with pytest.raises(ValueError):
            check_landing(lambda: [row], tool, site, allow_login=True)
    body = department + ' 에누리 제휴할인'
    assert check_landing(lambda: [row], tool, site, allow_login=False)[0] == 'm'


@pytest.mark.parametrize('query,ok', [
    ('&ckwhere=s_enuri&appPopYn=n&utm_medium=PCS&utm_source=enuri', True),
    ('&ckwhere=s_enuri', True),
    ('&utm_source=enuri', True),
    ('&utm_source=danawa&ckwhere=s_danawa', False),
    ('&refer=enuri', False),
    ('', False),
])
def test_ssg_landing_accepts_enuri_link_marker(query, ok):
    # SSG 상품 본문엔 '에누리' 글자가 없다(2026-12-22 실측) — 에누리에서 온 주소 표지로 확인
    from samba_agent.agents.skydive_login import check_landing

    url = 'https://www.ssg.com/item/itemView.ssg?itemId=1000894726785&siteNo=6009' + query
    row = {'id': 'm', 'url': url, 'profile': 'default', 'lane': 'sky-view-test', 'active': True, 'kind': 'tab'}

    def tool(name, **kw):
        assert name == 'get_page'
        return {'result': f'URL {url}\n[1] link "로그아웃"\nPAGE TEXT\n신세계백화점 아디다스오리지널스'}

    if ok:
        assert check_landing(lambda: [row], tool, 'SSG', allow_login=False)[0] == 'm'
    else:
        with pytest.raises(ValueError):
            check_landing(lambda: [row], tool, 'SSG', allow_login=False)

    def no_dept(name, **kw):
        return {'result': f'URL {url}\n[1] link "로그아웃"\nPAGE TEXT\n아디다스오리지널스'}

    with pytest.raises(ValueError):
        check_landing(lambda: [row], no_dept, 'SSG', allow_login=False)


def test_unscoped_or_foreign_tab_never_used_for_profiles():
    from types import SimpleNamespace
    from samba_agent.agents.skydive_enuri import _profile_tabs

    calls = []

    def call(tool, **args):
        calls.append(tool)
        return SimpleNamespace(result='[{"id":"other","lane":"user"}]')

    client = SimpleNamespace(_url='http://localhost', supports_lanes=lambda: False,
                             with_lane=lambda _: SimpleNamespace(call=call))
    with pytest.raises(ValueError), _profile_tabs(client):
        pytest.fail('unscoped')
    assert not calls
    client.supports_lanes = lambda: True
    with pytest.raises(ValueError), _profile_tabs(client):
        pytest.fail('foreign')
    assert calls == ['list_tabs']


@pytest.mark.parametrize('send', [False, True])
def test_receiver_counts_empty_invalid_and_duplicate_without_input(tmp_path, send):
    from contextlib import contextmanager, nullcontext
    from http.client import HTTPConnection
    from urllib.parse import urlencode, urlsplit
    from samba_agent.agents.skydive_result_tab import result_tab

    request = ScreenRequest(RID, int(time.time()) + 120, 'AB1234', 'ONE', profiles=1)
    (tmp_path / 'bridge.jsonl').write_text(json.dumps(dict(id=RID, stage='working', data=True)))

    @contextmanager
    def open_tab(url):
        nonlocal endpoint
        endpoint = urlsplit(url)
        assert endpoint.hostname == '127.0.0.1'
        assert visit() == 200
        yield 123, 45

    def visit(value=None, origin=None):
        client = HTTPConnection(endpoint.hostname, endpoint.port, timeout=3)
        try:
            if value is None:
                client.request('GET', endpoint.path)
            elif origin == 'null':
                # Exercise a delayed body after headers, even for a rejected origin.
                body = urlencode({'result': value}).encode('ascii')
                client.putrequest('POST', endpoint.path)
                client.putheader('Origin', origin)
                client.putheader('Content-Length', str(len(body)))
                client.putheader('Content-Type', 'application/x-www-form-urlencoded')
                client.endheaders()
                time.sleep(0.05)
                client.send(body)
            else:
                client.request('POST', endpoint.path, urlencode({'result': value}), {
                    'Content-Type': 'application/x-www-form-urlencoded',
                    'Origin': origin or 'http://' + endpoint.netloc})
            response = client.getresponse()
            response.read()
            assert response.getheader('Referrer-Policy') == 'same-origin'
            return response.status
        finally:
            client.close()

    endpoint = None
    reports = []
    with nullcontext() if send else pytest.raises(ValueError):
        with result_tab(tmp_path, request, open_tab, reports=reports):
            if send:
                assert visit(f'{RID} E HOLD PRICE') == 400
                valid = f'{RID} E HOLD PRICE M1=119610 29CM=NORESULT ENURI=120000'
                assert visit(valid, 'null') == 403
                assert visit(valid, 'https://example.invalid') == 403
                assert visit(valid) == 200
                assert visit(valid) == 409
    assert len(reports) == int(send)
    assert json.loads((tmp_path / 'receiver-stats.json').read_text()) == dict(
        id=RID, accepted=int(send), posts=5 * int(send), loaded=True,
        wrong_context=2 * int(send), bad_form=0, bad_evidence=int(send),
        late_or_duplicate=int(send), server_failed=False)


def test_background_comparison_never_uses_or_changes_foreground(monkeypatch):
    from types import SimpleNamespace
    from samba_agent.agents import skydive_desktop as screen

    def title(hwnd, buf, length):
        buf.value = 'comparison'

    owners = {12: 10, 21: 15}

    def identify(hwnd, pid):
        pid._obj.value = owners[hwnd.value]

    # No foreground APIs on the stub. A foreground read or activation fails this test.
    user = SimpleNamespace(GetWindowTextW=title, GetWindowThreadProcessId=identify)
    monkeypatch.setattr(screen.ctypes, 'windll', SimpleNamespace(user32=user), raising=False)
    monkeypatch.setattr(screen, 'visible_windows', lambda: {9, 12, 21})
    assert screen.bind_window({9}, 'comparison', 10) == (12, 10)
    for before, caption, pid in (({9, 12}, 'comparison', 10), ({9}, 'wrong', 10), ({9}, 'comparison', 77)):
        with pytest.raises(RuntimeError):
            screen.bind_window(before, caption, pid)
    owners[21] = 10
    with pytest.raises(RuntimeError):
        screen.bind_window({9}, 'comparison', 10)
    windows = iter([{9, 12}, {9}])
    monkeypatch.setattr(screen, 'visible_windows', lambda: next(windows))
    with pytest.raises(RuntimeError):
        screen.bind_window({9}, 'comparison', 10)


def test_native_input_requires_own_focused_editor():
    desktop = _source('Desktop.cs')
    composer = _source('Composer.cs')
    assert 'SetForegroundWindow' not in desktop and 'Desktop.Activate' not in composer
    assert 'GetForegroundWindow()!=comparison' not in desktop
    assert 'StillVisible(comparison,comparisonPid)' in desktop
    assert 'InputTick()!=checkedAt || GetForegroundWindow() != window' in desktop
    assert 'view.Editor.CurrentHasKeyboardFocus == 0' in composer
    assert 'Desktop.CheckInputSite(window, info.Focus, pid)' in composer


def test_comparison_must_have_one_new_matching_handle():
    from samba_agent.agents.skydive_desktop import _choose_comparison
    candidates = [(1, 12, 'page'), (2, 22, 'page'), (3, 12, 'other'), (4, 12, 'page')]
    assert _choose_comparison({1}, 'page', 12, candidates) == 4
    for old in (set(), {1, 4}):
        with pytest.raises(RuntimeError):
            _choose_comparison(old, 'page', 12, candidates)


def test_prelaunch_resume_rejects_any_activation_trace(tmp_path):
    from samba_agent.agents.skydive_enuri import _before_receiver_ready
    reservation = tmp_path / 'original'
    reservation.write_text(RID)
    folder = tmp_path / 'decision-runs' / RID
    folder.mkdir(parents=True)
    for name in ('Composer.cs', 'Desktop.cs', 'Interop.cs', 'LiveBridge.cs', 'Receipt.cs'):
        (folder / name).touch()
    stats = dict(id=RID, loaded=True, server_failed=False, accepted=0, posts=0, wrong_context=0,
                 bad_form=0, bad_evidence=0, late_or_duplicate=0)
    path = folder / 'receiver-stats.json'
    for override in (dict(id='b'*32), dict(posts=1), dict(accepted=1), dict(server_failed=True)):
        path.write_text(json.dumps(dict(stats, **override)))
        with pytest.raises(ValueError):
            _before_receiver_ready(tmp_path, reservation, RID)
    path.write_text(json.dumps(stats))
    assert _before_receiver_ready(tmp_path, reservation, RID) != reservation
    for trace in ('receiver.ready', 'foreground.txt', 'outcome.json', 'bridge.jsonl', 'receipt.txt'):
        (folder / trace).touch()
        with pytest.raises(ValueError):
            _before_receiver_ready(tmp_path, reservation, RID)
        (folder / trace).unlink()


def test_queue_resume_bound_to_unsent_traces_and_one_target(tmp_path, monkeypatch):
    import hashlib
    from pathlib import Path
    from types import SimpleNamespace

    from samba_agent.queue import pay_guard
    from samba_agent.queue.db import JobQueue

    db = tmp_path / 'jobs.sqlite'
    monkeypatch.setattr(pay_guard, 'DEFAULT_DB', db)
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    q = JobQueue(db)
    order = SimpleNamespace(order_no='test', wave_id='ord_test', wave_key='ord_test')
    job, _ = q.enqueue('test', 'intake', {}, None, wave_id=order.wave_id)
    q.target_job_id = job.id
    q.claim()
    q.finish(job.id, 'needs_ai')
    q.retry(job.id)
    q.claim()
    q.finish(job.id, 'needs_ai')
    runs = tmp_path / 'workspace' / '_작업중' / 'Samba-Skydive' / 'decision-runs'
    key = hashlib.sha256(order.wave_key.encode()).hexdigest()
    ledger = tmp_path / '.skydive-once'
    ledger.mkdir()
    ids = (RID, 'b' * 32)
    for i, rid in enumerate(ids):
        (ledger / (key if not i else key + '.before-ready-' + RID)).write_text(rid)
        folder = runs / rid
        folder.mkdir(parents=True)
        for name in ('Composer.cs', 'Desktop.cs', 'Interop.cs', 'LiveBridge.cs', 'Receipt.cs'):
            (folder / name).touch()
        (folder / 'receiver-stats.json').write_text(json.dumps(dict(
            id=rid, loaded=True, server_failed=False, accepted=0, posts=0, wrong_context=0,
            bad_form=0, bad_evidence=0, late_or_duplicate=0)))
    marker = folder / 'receiver.ready'
    marker.touch()
    with pytest.raises(ValueError):
        q.resume_unsubmitted_comparison(job.id, order, ids)
    marker.unlink()
    assert q.resume_unsubmitted_comparison(job.id, order, ids).state == 'queued'
    with pytest.raises(ValueError):
        q.resume_unsubmitted_comparison(job.id, order, ids)


def test_rejected_response_must_have_one_rejection_no_result_and_verified_exit(tmp_path):
    from samba_agent.agents.skydive_enuri import _rejected_response

    original = tmp_path / 'key.before-ready'
    original.write_text(RID)
    folder = tmp_path / 'decision-runs' / RID
    folder.mkdir(parents=True)
    stats = dict(id=RID, loaded=True, server_failed=False, posts=1, wrong_context=1, accepted=0)
    outcome = dict(id=RID, receipt=False, remaining=0, bridge_exit=20)
    result = dict(state='finished_unverified', submitted=True, attempted=True, working_observed=True,
                  tab_received=False, verified=False)
    rows = [('armed', True), ('started', {}), ('order_review_v1', True), ('working', True),
            ('result', result), ('post', 'collapsed'), ('cleanup', dict(exited=True, remaining=0))]

    def check():
        (folder / 'receiver-stats.json').write_text(json.dumps(stats))
        (folder / 'outcome.json').write_text(json.dumps(outcome))
        (folder / 'bridge.jsonl').write_text('\n'.join(
            json.dumps(dict(id=RID, stage=stage, data=data)) for stage, data in rows))
        return _rejected_response(tmp_path, original, RID)

    assert check().name == 'key.after-rejection-' + RID
    for item, field, value in ((stats, 'accepted', 1), (stats, 'id', 'b'*32),
                               (stats, 'posts', 2), (stats, 'wrong_context', 0),
                               (outcome, 'remaining', 1), (outcome, 'receipt', True),
                               (result, 'verified', True), (result, 'tab_received', True)):
        old, item[field] = item[field], value
        with pytest.raises(ValueError):
            check()
        item[field] = old
    (folder / 'receipt.pending').touch()
    with pytest.raises(ValueError):
        check()


def test_previous_launch_cannot_be_reused_after_submission(tmp_path):
    from samba_agent.agents.skydive_enuri import _unsent_launch

    reservation = tmp_path / 'reservation'
    reservation.write_text(RID)
    folder = tmp_path / 'decision-runs' / RID
    folder.mkdir(parents=True)
    (folder / 'outcome.json').write_text(json.dumps(dict(
        id=RID, activated=True, bridge_exit=20, receipt=False, remaining=0)))
    work = dict(state='not_ready', attempted=False, submitted=False, working_observed=False,
                verified=False, stop_sent=False, tab_received=False)
    rows = [('armed', True), ('started', dict(verified=True, pid=1)), ('status', 'ready'),
            ('order_review_v1', True), ('result', work), ('post', 'collapsed'),
            ('cleanup', dict(pid=1, remaining=0, exited=True))]

    def resume():
        (folder / 'bridge.jsonl').write_text('\n'.join(
            json.dumps(dict(id=RID, stage=k, data=v)) for k, v in rows))
        return _unsent_launch(tmp_path, reservation, RID)

    assert resume() != reservation
    for key in ('attempted', 'submitted', 'working_observed', 'verified', 'tab_received'):
        work[key] = True
        with pytest.raises(ValueError):
            resume()
        work[key] = False
    (folder / 'receipt.txt').touch()
    with pytest.raises(ValueError):
        resume()


def test_intake_order_binding_is_exact_and_exclusive(monkeypatch):
    import sqlite3
    from types import SimpleNamespace

    from samba_agent.agents.skydive_enuri import _bound_job

    monkeypatch.delenv('SAMBA_SKYDIVE_ENURI_ORDER', raising=False)
    db = sqlite3.connect(':memory:')
    db.execute('CREATE TABLE jobs(wave_id,order_no,requester,state)')
    order = SimpleNamespace(wave_id='ord_a', order_no='A:1')
    assert not _bound_job(db, order, True)
    db.execute("INSERT INTO jobs VALUES ('ord_a','A:1','intake','running')")
    assert _bound_job(db, order, True)
    assert not _bound_job(db, order, False)
    db.execute("INSERT INTO jobs VALUES ('ord_b','B:1','intake','running')")
    assert not _bound_job(db, order, True)
    db.execute("DELETE FROM jobs WHERE wave_id='ord_a'")
    assert not _bound_job(db, order, True)
    monkeypatch.setenv('SAMBA_SKYDIVE_ENURI_ORDER', 'ord_b')
    assert not _bound_job(db, order, True)
    db.close()


@pytest.mark.parametrize('answer,details', [
    ('E HOLD', 'PRICE M1=119610 29CM=NORESULT ENURI=120000'),
    ('E NONE', 'STOCK M1=OUT 29CM=OUT ENURI=NORESULT'),
    ('E BRAND 38930 M1', 'BEST M1=38930 29CM=41000 ENURI=49900 SKIPLOTTE=49900'),
])
def test_decision_requires_received_evidence_and_exact_order(tmp_path, answer, details):
    from types import SimpleNamespace

    from samba_agent.agents.skydive_enuri import _save_decision
    from samba_agent.agents.skydive_result_tab import parse_review

    req = ScreenRequest(RID, int(time.time()) + 180, 'AB1234', 'ONE', profiles=1)
    order = SimpleNamespace(order_no='A:1', wave_id='ord_a')
    _, data = parse_review(f'{RID} {answer} {details}', req)
    folder = tmp_path / RID
    folder.mkdir()
    path = folder / 'comparison.json'
    path.write_text(json.dumps(data), encoding='utf8')
    for reports in ([], [data, data], [dict(data, reason='변경')], [dict(data, id='b'*32)]):
        with pytest.raises(ValueError):
            _save_decision(folder, req, answer, order, reports)
    assert not (folder / 'decision.json').exists()
    _save_decision(folder, req, answer, order, [data])
    saved = json.loads((folder / 'decision.json').read_text(encoding='utf8'))
    assert saved['order_no'] == 'A:1' and saved['provider'] == 'Skydive'
    assert all(saved[k] == v for k, v in data.items())
    with pytest.raises(FileExistsError):
        _save_decision(folder, req, answer, order, [data])


def test_color_model_and_numeric_size_must_be_bound():
    for option in ('(15)GRAY/AB1234 / 090', '(15)GRAY/AB1235 / 090', '(15)GRAY/AB1234 / 090 095'):
        req = ScreenRequest(RID, int(time.time()) + 180, 'AB1234', option, profiles=16)
        if option == '(15)GRAY/AB1234 / 090':
            _valid_request(req)
            assert 'AB1234 15-GRAY-090' in req.instruction()
            assert req.size == option
        else:
            with pytest.raises(ValueError):
                _valid_request(req)


@pytest.mark.parametrize('fault', [
    'expired', 'wrong_account', 'changed_price', 'valid', 'missing_buyer',
    'bad_margin', 'different_product', 'other_lane', 'tab_changed', 'removed_review', 'other_review',
    'missing_ledger', 'wrong_ledger', 'prior_merchant_order', 'no_number', 'other_order', 'fresh_option',
])
def test_payer_receives_bound_review_once_and_never_falls_back(monkeypatch, tmp_path, fault):
    from types import SimpleNamespace as NS
    from samba_agent.agents.contracts import AgentResult
    from samba_agent.agents.payer import PayerAgent
    from samba_agent.queue import pay_guard
    from samba_agent.supervisor.assign import _handoff

    from samba_agent.agents.contracts import OrderRef

    order = OrderRef(wave_id='ord_test', order_no='test', qty=1, source='MUSINSA', sku='test',
                     order_type='direct', seller='test', sale_price=200, revenue=120,
                     product_url='https://www.musinsa.com/products/1234')
    fields = dict(account='first', paid=100, buy_source='MUSINSA', card='card', order_tab='tab',
                  selected='090', product_no='1234', option='090', order_type='direct',
                  cost=100, margin_pct=10, margin_won=20, ship_key='address', shipping_set=True,
                  skydive_reviewed=True, skydive_request_id=RID)
    if fault == 'bad_margin':
        order.revenue = 99
    if fault == 'different_product':
        order.product_url = 'https://www.musinsa.com/products/1235'
    prepared = AgentResult(status='ok', reason='verified', payload=fields)
    handoff = _handoff({'results': {'buyer.musinsa': prepared}}, 'payer')
    assert handoff['skydive_reviewed'] is True
    if fault == 'wrong_account':
        handoff['account'] = 'second'
    if fault == 'changed_price':
        handoff['paid'] = 101
    if fault in ('missing_buyer', 'removed_review'):
        del handoff['skydive_reviewed']
        del handoff['skydive_request_id']
    if fault == 'other_review':
        handoff['skydive_request_id'] = 'b' * 32
    expiry = time.time() + (-30 if fault == 'expired' else 120)
    fresh = NS(status='pending', sourcing_order_number=None, cost=0, source_inferred=False,
               # 실기 2026-12-22: 구매 때·재조회 주문엔 상태가 있고, 저장을 거친 배정 주문(order)엔 비어 있다
               to_order_ref=lambda: order.model_copy(
                   update={'wave_status': 'pending', **({'option': '100'} if fault == 'fresh_option' else {})}))
    bought = order.model_copy(update={'wave_status': 'pending', **({'option': '100'} if fault == 'other_order' else {})})
    buyer = NS(skydive_required=True, skydive_order=bought, skydive_prepared=prepared,
               skydive_choice=(RID, order.wave_key, 'first', 100, expiry),
               wave_client=NS(get_order=lambda key: fresh))
    a = NS(order=order, handoff=handoff, dry_run=False, options={})
    from samba_agent.ops import crosscheck

    monkeypatch.setattr(pay_guard, 'DEFAULT_DB', tmp_path / 'jobs.sqlite')
    ledger = crosscheck.Ledger(tmp_path / 'ledger.sqlite')
    monkeypatch.setattr(crosscheck, '_default', ledger)
    if fault == 'missing_ledger':
        monkeypatch.setattr(crosscheck, '_default', None)
    if fault == 'wrong_ledger':
        monkeypatch.setattr(crosscheck, '_default', crosscheck.Ledger(tmp_path / 'other.sqlite'))
    if fault == 'prior_merchant_order':
        ledger.put('test', 'previous', 100, wave_id='ord_test')
    payer = object.__new__(PayerAgent)
    payer.skydive_required = True
    payer.skydive_buyers = {} if fault == 'missing_buyer' else {'MUSINSA': buyer}
    payer.bridge = NS(with_lane=lambda name: name)
    submits = []

    def pay_once(a_):
        # 검증을 모두 통과한 한 건만 결제하기를 한 번 누른다(시도 기록 → 완료 화면 번호)
        assert fault in ('valid', 'no_number') and payer._skydive_single_submit is True
        payer._pay_attempt_id = pay_guard.record_attempt(
            order.order_no, order.wave_id, require_new=True, review_id=RID, account='first',
            source='MUSINSA', product=None, option=None, amount=100,
        )
        submits.append(a_)
        return AgentResult(status='ok', reason='paid',
                           payload={'paid': True, **({} if fault == 'no_number' else {'source_order_no': '202612212200000001'})})

    payer._pay_unguarded = pay_once
    checked = []
    payer._recheck_wave = lambda *_: checked.append('wave')
    payer._check_order_form = lambda *_: checked.append('form')
    def tool(name):
        assert name == 'list_tabs'
        return json.dumps([{
            'kind': 'tab', 'id': 'other' if checked and fault == 'tab_changed' else 'tab',
            # 레인 목록엔 lane 이름이 없다(실기 2026-12-22). 사람 탭 표시가 있으면 거절
            'profile': 'first', **({'lane': 'user'} if fault == 'other_lane' else {}),
            'url': 'https://www.musinsa.com/order/order-form',
        }])

    payer.tool = tool
    for _ in range(2):
        result = payer._pay(a)
        if fault == 'valid' and _ == 0:
            # 결제는 한 번 — 완료 화면 번호로 원장 확정
            assert result.status == 'ok' and result.payload['source_order_no'] == '202612212200000001'
            assert pay_guard.unresolved(order.order_no, order.wave_id) is None
        else:
            # 판단은 한 번만 쓴다 — 두 번째 호출이나 불일치는 결제 없이 보류
            assert result.status == 'needs_ai'
    assert len(submits) == (1 if fault in ('valid', 'no_number') else 0)
    if fault == 'no_number':
        # 결제하기 뒤 번호를 못 읽었다 — 결제 여부 불명, 잠금 유지(재결제 금지)
        assert pay_guard.unresolved(order.order_no, order.wave_id) is not None
    assert payer._skydive_single_submit is False
    assert checked == (['wave', 'form'] if fault in ('valid', 'tab_changed', 'no_number') else [])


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


def test_korean_option_becomes_ascii_instruction_but_mixed_ascii_still_rejected():
    from samba_agent.agents.skydive_enuri import ascii_option

    assert ascii_option('블랙 XXL') == 'BLACK-XXL'
    assert ascii_option('웜 바닐라 L') == 'WARM-VANILLA-L'
    assert ascii_option('화이트 XL · KR 105') == 'WHITE-XL-KR-105'
    assert ascii_option('글로리 그레이 M') == 'GLORY-GRAY-M'  # 실기 2026-12-22 8921
    assert ascii_option('무지개 L') == 'MUJIGAE-L'  # 낱말장에 없는 한글은 소리 나는 대로
    assert ascii_option('ブラック L') is None  # 한글·영문·숫자가 아니면 맡지 않는다
    req = ScreenRequest(RID, int(time.time()) + 180, '1384642-001', '블랙 XXL', profiles=5)
    assert '1384642-001 BLACK-XXL' in req.instruction()
    assert req.size == '블랙 XXL'  # 원래 옵션은 근거·인계에 그대로 남는다
    with pytest.raises(ValueError):
        ScreenRequest(RID, int(time.time()) + 180, '1384642-001', '무지개 ブ XXL', profiles=5).instruction()


def test_orders_skydive_cannot_take_are_never_bought_the_old_way(monkeypatch):
    """사장님 지시 2026-12-22: Skydive 방식으로만 주문한다. 맡을 수 없으면 사지 않고 멈춘다."""
    from types import SimpleNamespace as NS
    from samba_agent.agents import skydive_enuri
    from samba_agent.agents.buyer import BuyerAgent
    from samba_agent.agents.contracts import AgentResult, FailReason

    def run(source, reviewer):
        b = object.__new__(BuyerAgent)
        b.skydive_required = True
        b._buy_without_skydive = lambda *_: pytest.fail('예전 구매 경로 금지')
        monkeypatch.setattr(skydive_enuri, 'review', reviewer)
        order = NS(order_no='o1', wave_id='w1', source=source, sku='언더아머 조끼 [블랙 XXL]')
        return b._buy(NS(order=order, options={}))

    for source in ('HMALL', 'FashionPlus', 'GSShop'):
        result = run(source, lambda *_: pytest.fail('Skydive 에 보내면 안 된다'))
        assert result.status == 'needs_ai' and '연결되지 않은 소싱처' in result.reason

    def not_applicable(*_):
        raise skydive_enuri.SkydiveNotApplicable('품번을 읽지 못함')

    held = AgentResult(status='needs_ai', reason='Skydive 결제 보류', payload={}, fail_reason=FailReason.VERIFY_MISMATCH)
    for source in ('MUSINSA', 'LOTTEON', 'ABCmart', 'GrandStage'):
        result = run(source, not_applicable)
        assert result.status == 'needs_ai' and '품번을 읽지 못함' in result.reason
        assert run(source, lambda *_: held) is held


def test_payment_without_skydive_review_is_refused(monkeypatch, tmp_path):
    from types import SimpleNamespace as NS
    from samba_agent.agents.payer import PayerAgent
    from samba_agent.queue import pay_guard

    monkeypatch.setattr(pay_guard, 'DEFAULT_DB', tmp_path / 'jobs.sqlite')
    payer = object.__new__(PayerAgent)
    payer.skydive_required = True
    payer.skydive_buyers = {}
    payer.bridge = None
    payer._pay_unguarded = lambda *_: pytest.fail('결제 금지')
    order = NS(order_no='o1', wave_id='w1', source='LOTTEON', sku='s', option='')
    # 예전 실행이 남긴 표시가 있어도 Skydive 검토가 없으면 결제하지 않는다
    for handoff in ({'account': 'a'}, {'account': 'a', 'skydive_fallback': '무신사만'}):
        assert payer._pay(NS(order=order, handoff=handoff, dry_run=False, options={})).status == 'needs_ai'
    assert pay_guard.unresolved('o1', 'w1') is None


@pytest.mark.parametrize(('line', 'expected'), [('SC26A110FLCH', 'SC26A110FLCH'), ('w-jkt26-043', 'W-JKT26-043')])
def test_top_model_line_is_enough_without_title(monkeypatch, line, expected):
    """실기 2026-12-22 8940(제목에 품번 없음)·8941(소문자 품번)."""
    from contextlib import contextmanager

    from samba_agent.agents import skydive_enuri as main

    product = 'https://www.musinsa.com/products/1234'
    page = (f'URL: {product}\nTITLE: 자켓 | 무신사\n\n' + '[1] link "메뉴"\n' * 80
            + f'PAGE TEXT:\n메뉴 브랜드 자켓 품번 {line} 성별 여성 ' + '추천 KI9843 ' * 200)
    row = {'id': 'abcd1234', 'active': True, 'profile': 'first', 'url': product}

    @contextmanager
    def fake_tabs(_):
        yield (lambda tool, **kw: 'ok: tab abcd1234' if tool == 'new_tab' else page), (lambda: [dict(row)])

    monkeypatch.setattr(main, '_profile_tabs', fake_tabs)
    monkeypatch.setattr(main.time, 'sleep', lambda _: None)
    assert main._musinsa_model(None, product, 'first') == expected


def test_29cm_search_tab_with_sort_param_is_same_reference():
    from samba_agent.agents.skydive_enuri import _is_reference

    ref = 'https://www.29cm.co.kr/store/search?keyword=213861-90H'
    assert _is_reference(ref + '&sort=RECOMMENDED', ref)
    assert _is_reference(ref + '&sort=RECOMMENDED&page=1', ref)
    assert not _is_reference(ref + '&sort=RECOMMENDED&page=x', ref)
    assert _is_reference(ref, ref)
    assert not _is_reference('https://www.29cm.co.kr/store/search?keyword=OTHER&sort=RECOMMENDED', ref)
    assert not _is_reference(ref + '&sort=RECOMMENDED&redirect=x', ref)
    assert not _is_reference('https://evil.example/store/search?keyword=213861-90H&sort=RECOMMENDED', ref)
    other = 'https://grandstage.a-rt.com/product/new?prdtNo=1'
    assert not _is_reference(other + '&sort=X', other)


def test_release_unsent_reservation_only_when_nothing_was_typed_or_sent(tmp_path):
    from samba_agent.agents.skydive_enuri import _release_unsent

    def run(rid, result, extra_stage=None, receipt=False):
        folder = tmp_path / 'decision-runs' / rid
        folder.mkdir(parents=True)
        (folder / 'outcome.json').write_text(json.dumps(
            {'id': rid, 'receipt': False, 'remaining': 0, 'bridge_exit': 20}), 'utf8')
        (folder / 'receiver-stats.json').write_text(json.dumps(
            {'id': rid, 'posts': 0, 'accepted': 0}), 'utf8')
        rows = [{'id': rid, 'stage': 'armed', 'data': True},
                {'id': rid, 'stage': 'started', 'data': {'pid': 1, 'verified': True}},
                {'id': rid, 'stage': 'order_review_v1', 'data': True}]
        if extra_stage:
            rows.append({'id': rid, 'stage': extra_stage, 'data': {}})
        rows += [{'id': rid, 'stage': 'result', 'data': result},
                 {'id': rid, 'stage': 'post', 'data': 'draft_present'},
                 {'id': rid, 'stage': 'cleanup', 'data': {'pid': 1, 'exited': True, 'remaining': 0}}]
        (folder / 'bridge.jsonl').write_text('\n'.join(json.dumps(r) for r in rows), 'utf8')
        if receipt:
            (folder / 'receipt.txt').write_text('x', 'utf8')
        once = tmp_path / 'once'
        once.mkdir(exist_ok=True)
        res = once / ('k' * 64)
        res.write_text(rid, 'ascii')
        return res

    quiet = dict(state='saved_draft_visible', attempted=False, submitted=False, working_observed=False,
                 verified=False, tab_received=False)
    res = run('1' * 32, quiet)
    assert _release_unsent(tmp_path, res) and not res.exists()
    for rid, result, stage, receipt in (
        ('2' * 32, dict(quiet, attempted=True), None, False),   # 엔터를 눌렀을 수 있다
        ('3' * 32, quiet, 'working', False),                    # Skydive 가 일을 시작했다
        ('4' * 32, quiet, None, True),                          # 영수증이 있다
    ):
        res.unlink(missing_ok=True)
        res = run(rid, result, stage, receipt)
        assert not _release_unsent(tmp_path, res) and res.exists()


def test_result_accepts_digit_leading_merchant_like_11st_and_notes_rejection(tmp_path):
    """2026-12-22 실기: Skydive 가 M1 79,520원 BRAND 답에 SKIP11ST 를 적어 '근거 불량'으로 버려졌다."""
    from samba_agent.agents.skydive_result_tab import _note_rejection, parse_review

    req = ScreenRequest(RID, int(time.time()) + 120, 'AB1234', 'ONE', profiles=5)
    ok = (RID + ' E BRAND 79520 M1 BEST M1=79520 M2=80000 M3=80000 M4=80000 M5=80000 '
          '29CM=HIGHER SKIP29CM=90000 ENURI=70000 SKIPLOTTE=85000 SKIP11ST=82000')
    receipt, evidence = parse_review(ok, req)
    assert receipt == RID + ' E BRAND 79520 M1'
    assert evidence['skipped_list_prices']['11ST'] == 82000
    assert parse_review(RID + ' E HOLD PRICE M1=1 M2=1 M3=1 M4=1 M5=1 29CM=1 ENURI=1 11ST=1', req)
    # 숫자만인 이름·비무신사의 29CM 은 여전히 거절
    with pytest.raises(ValueError):
        parse_review(RID + ' E HOLD PRICE M1=1 M2=1 M3=1 M4=1 M5=1 29CM=1 ENURI=1 SKIP123=1', req)
    plain = ScreenRequest(RID, req.expires_unix, 'AB1234', 'ONE')
    with pytest.raises(ValueError) as error:
        parse_review(RID + ' E HOLD PRICE SOURCE=1 ENURI=1 29CM=5', plain)
    # 거절 기록에는 걸린 규칙 줄과 금액을 지운 모양만 남는다
    _note_rejection(tmp_path, RID, RID + ' E HOLD PRICE SOURCE=1 ENURI=1 29CM=5', error.value)
    row = json.loads((tmp_path / 'rejected.jsonl').read_text('ascii'))
    assert row['rule_line'] > 0 and row['shape'] == 'E HOLD PRICE SOURCE=N ENURI=N 29CM=N'


def test_signed_products_compares_only_top_four_by_pay_priority(monkeypatch):
    """사장님 지시(2026-12-22): 무신사는 결제 우선순위 4순위까지만 비교 — 5번째 계정은 탭도 열지 않는다."""
    from samba_agent.agents import skydive_enuri as main
    from samba_agent.agents.skydive_login import signed_products

    product = 'https://www.musinsa.com/products/1234'
    tabs = []
    opened = []

    def call(tool, **args):
        if tool == 'new_tab':
            tabs.clear()
            tabs.append(dict(args, id='abcd1234', active=True))
            opened.append(args['profile'])
            return 'ok: tab abcd1234'
        if tool in ('switch_tab', 'close_tab'):
            if tool == 'close_tab':
                tabs.clear()
            return 'ok'
        if tool == 'list_accounts':
            return json.dumps([
                {'label': 'e5', 'priority': 5}, {'label': 'a3', 'priority': 3},
                {'label': 'b1', 'priority': 1}, {'label': 'c4', 'priority': 4},
                {'label': 'd2', 'priority': 2},
            ])
        if tool == 'get_page':
            return f'URL {product}\nPAGE TEXT\n로그아웃'
        pytest.fail(tool)

    monkeypatch.setattr(main.time, 'sleep', lambda _: None)
    assert signed_products(call, lambda: list(tabs), product) == ('b1', 'd2', 'a3', 'c4')
    assert 'e5' not in opened


@pytest.mark.parametrize('option,expected', [
    ('진한갈색 / F', 'DARK-BROWN-F'),
    ('검정색 L', 'BLACK-L'),
    ('남색 · 260', 'NAVY-260'),
    ('갈색빛 F', 'GALSAEKBIT-F'),
])
def test_ascii_option_korean_compound_colors(option, expected):
    from samba_agent.agents.skydive_enuri import ascii_option

    assert ascii_option(option) == expected


@pytest.mark.parametrize(('option', 'sent'), [
    ('(36)Light Beige / S(090)', '36-LIGHT-BEIGE-S-090'),
    ('(60)Charcoal / L(100)', '60-CHARCOAL-L-100'),
])
def test_numbered_color_and_size_option_is_sent(option, sent):
    req = ScreenRequest(RID, int(time.time()) + 180, 'JX1234', option.upper(), profiles=4)
    assert f'JX1234 {sent} compare' in req.instruction()


@pytest.mark.parametrize('option', ['(36)JX9999 / S(090)', '(36)LIGHT BEIGE JX9999 / S(090)', '(36)GRAY / S(090) / M'])
def test_numbered_option_with_other_code_is_rejected(option):
    with pytest.raises(ValueError):
        ScreenRequest(RID, int(time.time()) + 180, 'JX1234', option, profiles=4).instruction()


def test_brand_winner_not_blocked_by_ignored_enuri_stores():
    """2026-12-22 실기: M1 10,630원 BRAND 답에 옥션·지마켓 건너뜀 가격이 더 싸서 버려졌다 — 무시하라 한 가게다."""
    from samba_agent.agents.skydive_result_tab import parse_review

    req = ScreenRequest(RID, int(time.time()) + 120, 'AB1234', 'ONE', profiles=4)
    head = RID + ' E BRAND 10630 M1 BEST M1=10630 M2=10630 M3=10630 M4=10630 29CM=HIGHER SKIP29CM=12000 ENURI=9000'
    ok = head + ' SKIPAUCTION=9000 SKIPGMARKET=9500 SKIPLOTTE=11000 SKIPSSG=12000'
    assert parse_review(ok, req)[1]['selected'] == 'M1'
    # 빈칸이 두 번 들어간 답도 같은 영수증으로 읽는다(실기 2026-12-22 30e5ae52)
    assert parse_review(ok.replace(' E BRAND', '  E  BRAND') + ' ', req) == parse_review(ok, req)
    for cheaper in (' SKIPSSG=9000', ' SKIPLOTTE=9000', ' SKIPLOTTEON=9000'):
        with pytest.raises(ValueError):
            parse_review(head + cheaper, req)
    with pytest.raises(ValueError):
        parse_review(head.replace('SKIP29CM=12000', 'SKIP29CM=9000'), req)


def test_random_ids_survive_phone_masking():
    """2026-12-22 8924: 요청 ID 가운데 숫자가 전화번호 꼴이라 가려져 결제 인계가 멈췄다."""
    from samba_agent.supervisor.state import sanitize_payload

    rid = 'c5d0e0bba8164218b0179763705e780e'
    tab = '814e5af2-6f26-4294-bff0-01012345678a'
    out = sanitize_payload({'skydive_request_id': rid, 'order_tab': tab, 'note': '01012345678'})
    assert out['skydive_request_id'] == rid and out['order_tab'] == tab
    assert '01012345678' not in out['note']
    # 무작위 번호 모양이 아니면 예전처럼 가린다
    assert '01012345678' not in sanitize_payload({'skydive_request_id': '01012345678'})['skydive_request_id']


@pytest.mark.parametrize('fault', ['valid', 'wrong_item', 'not_bound', 'other_option'])
def test_cheaper_ssg_item_is_paid_for_a_lotteon_order(monkeypatch, tmp_path, fault):
    """롯데온 주문을 SSG 에서 산다 — 삼바 주문은 그대로, 산 상품은 Skydive 가 고른 SSG 상품이어야만 결제한다."""
    from types import SimpleNamespace as NS

    from samba_agent.agents.contracts import AgentResult, OrderRef
    from samba_agent.agents.payer import PayerAgent
    from samba_agent.agents.skydive_receipt import check_record
    from samba_agent.ops import crosscheck
    from samba_agent.queue import pay_guard
    from samba_agent.supervisor.assign import _handoff

    number = '20261222ABCDEF'
    order = OrderRef(wave_id='w', order_no='o', qty=1, source='LOTTEON', sku='sample', order_type='direct', seller='test',
                     option='090', sale_price=200, revenue=120, product_url='https://www.lotteon.com/p/product/LE1221978017')
    link = 'https://www.ssg.com/item/itemView.ssg?itemId=1000871676389&siteNo=6009'
    bought = order.model_copy(update={'source': 'SSG', 'product_url': link,
                                      **({'option': '100'} if fault == 'other_option' else {})})
    fields = dict(account='first', paid=100, buy_source='SSG', card='card', order_tab='tab', selected='090',
                  product_no='1000871676380' if fault == 'wrong_item' else '1000871676389', option='090', order_type='gift',
                  cost=100, margin_pct=10, margin_won=20, shipping_set=True, product_url=link,
                  skydive_reviewed=True, skydive_request_id=RID)
    prepared = AgentResult(status='ok', reason='verified', payload=fields)
    handoff = _handoff({'results': {'buyer.lotteon': prepared}}, 'payer')
    fresh = NS(status='pending', sourcing_order_number=None, cost=0, source_inferred=False, to_order_ref=lambda: order)
    buyer = NS(skydive_required=True, skydive_order=order, skydive_prepared=prepared,
               skydive_bought=None if fault == 'not_bound' else bought,
               skydive_choice=(RID, 'w', 'first', 100, time.time() + 120), wave_client=NS(get_order=lambda key: fresh))
    monkeypatch.setattr(pay_guard, 'DEFAULT_DB', tmp_path / 'jobs.sqlite')
    monkeypatch.setattr(crosscheck, '_default', crosscheck.Ledger(tmp_path / 'ledger.sqlite'))
    payer = object.__new__(PayerAgent)
    payer.skydive_required = True
    payer.skydive_buyers = {'LOTTEON': buyer}
    payer.bridge = NS(with_lane=lambda name: name)
    payer._recheck_wave = payer._check_order_form = lambda *_: None
    payer.tool = lambda name: json.dumps([{'kind': 'tab', 'id': 'tab', 'profile': 'first',
                                           'url': 'https://pay.ssg.com/order/ordPage.ssg'}])

    def pay_once(a_):
        payer._pay_attempt_id = pay_guard.record_attempt(
            'o', 'w', require_new=True, review_id=RID, account='first', source='SSG', product='sample', option='090', amount=100)
        return AgentResult(status='ok', reason='paid', payload={'paid': True, 'source_order_no': number})

    payer._pay_unguarded = pay_once
    result = payer._pay(NS(order=order, handoff=handoff, dry_run=False, options={}))
    assert result.status == ('ok' if fault == 'valid' else 'needs_ai')
    if fault == 'valid':
        paid = dict(handoff, source_order_no=number)
        record = NS(order=order, handoff=paid, options={}, expected={'source_order_no': number})
        check_record(record, object(), object(), object())
        from samba_agent.agents.base import AgentFailure

        for change in ({'product_url': order.product_url}, {'buy_source': 'MUSINSA'}, {'product_no': '1'}):
            with pytest.raises(AgentFailure):
                check_record(NS(order=order, handoff=dict(paid, **change), options={}, expected=record.expected),
                             object(), object(), object())
