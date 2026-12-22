"""에누리에서 열린 판매처 탭의 로그인만 돕는다. 상품 탐색이나 가격 결정은 하지 않는다."""

import logging
import re
import time
from urllib.parse import parse_qs, urlencode, urlsplit

from samba_agent.agents.skydive_enuri import _require
from samba_agent.ops.masking import mask_text
from samba_agent.profiles import profile_of


_log = logging.getLogger(__name__)

# 무신사 계정 비교 상한 — 결제 우선순위 앞에서부터 4개
MUSINSA_COMPARE_MAX = 4


def signed_musinsa(client, product):
    """가격은 읽지 않고 상품 화면에서 로그인 표시가 확인된 프로필만 넘긴다."""
    from samba_agent.agents.skydive_enuri import _profile_tabs

    _require(re.fullmatch(r'https://www\.musinsa\.com/products/[0-9]+', product))
    _require({'list_tabs', 'new_tab', 'switch_tab', 'close_tab', 'get_page', 'list_accounts'} <= set(client.allowed))
    with _profile_tabs(client) as (call, tabs):
        return signed_products(call, tabs, product)


def signed_products(call, tabs, product, keep=None):
    """실제로 로그인된 계정만 순서대로 남겨 비교 화면을 재사용한다."""
    from samba_agent.agents.buyer import parse_account_labels, parse_account_priorities

    _require(re.fullmatch(r'https://www\.musinsa\.com/products/[0-9]+', product))
    def active(tid, profile):
        rows = [r for r in tabs() if r.get('active')]
        _require(len(rows) == 1 and rows[0]['id'] == tid and rows[0]['url'] == product)
        _require(rows[0]['profile'] == profile)

    def open_product(profile):
        opened = call('new_tab', url=product, profile=profile)
        tid = re.search(r'tab ([a-z0-9-]{8,})', opened)[1]
        call('switch_tab', id=tid)
        for delay in (2, 0.5, 1, 2, 3, 4, 4):
            time.sleep(delay)
            rows = [r for r in tabs() if r.get('active')]
            _require(len(rows) == 1 and rows[0]['id'] == tid and rows[0]['profile'] == profile)
            if rows[0]['url'] == product:
                return tid
            _require(rows[0]['url'] in ('', 'about:blank'))
        raise ValueError('무신사 상품 화면 로딩 미완료')

    seed = open_product('default')
    listed = call('list_accounts', host='musinsa.com')
    labels, locked = parse_account_labels(listed)
    # 사장님 지시(2026-12-22): 무신사는 키마스터 결제 우선순위 4순위까지만 비교한다
    ranks = parse_account_priorities(listed)
    if ranks:
        labels = sorted(labels, key=lambda acc: (ranks.get(acc, 10**6), labels.index(acc)))
    labels = labels[:MUSINSA_COMPARE_MAX]
    active(seed, 'default')
    call('close_tab', id=seed)
    _require(labels and not locked)
    profiles = [profile_of(label) for label in labels]
    _require(len(set(profiles)) == len(labels) and not {'', 'default'}.intersection(profiles))
    signed = []
    for label, profile in zip(labels, profiles, strict=True):
        tid = open_product(profile)
        page = call('get_page')
        active(tid, profile)
        _require(any(line.strip().endswith(product) for line in page.splitlines()[:3]))
        body = page.partition('PAGE TEXT')[2]
        _require(not re.search('captcha|접근이 제한|본인인증|비밀번호 변경', page, re.I))
        _require(('로그아웃' in body) != ('로그인' in body))
        if '로그아웃' in body:
            signed.append(label)
            if keep is not None:
                keep[tid] = profile
                continue
        call('close_tab', id=tid)
    _require(0 < len(signed) <= 16)
    return tuple(signed)


def signed_accounts(call, tabs, product, seller, labels, keep=None, known=False):
    """무신사 밖 소싱처 — 정해 둔 구매 계정 가운데 상품 화면에 로그인 표시가 있는 계정만 순서대로 남긴다.

    가격은 읽지 않는다. (로그인된 계정들, 그중 첫 화면 글자) 를 돌려준다. 품번은 부르는 쪽이 그 화면에서 읽는다.
    known 은 방금 로그인을 확인한 계정을 작은 비교창에 다시 여는 경우다 — 좁은 창에서는 29CM 이 '로그아웃' 버튼을
    아예 숨긴다(실기 2026-12-22 8971). 화면이 다 떴고 '로그인 안 됨' 표시가 없으면 그대로 쓴다.
    """
    _require(seller.product(product) and 0 < len(labels) <= 16)
    profiles = [profile_of(label) for label in labels]
    _require(len(set(profiles)) == len(labels) and not {'', 'default'}.intersection(profiles))
    signed, first = [], ''
    guest_seen = ''
    for label, profile in zip(labels, profiles, strict=True):
        opened = call('new_tab', url=seller.view(product), profile=profile)
        tid = re.search(r'tab ([a-z0-9-]{8,})', opened)[1]
        call('switch_tab', id=tid)

        def here():
            rows = [r for r in tabs() if r.get('active')]
            _require(len(rows) == 1 and rows[0]['id'] == tid and rows[0]['profile'] == profile)
            return rows[0]['url']

        state, page, blank = None, '', 0
        for delay in (2, 1, 1, 2, 3, 4, 4, 6, 8, 10):
            time.sleep(delay)
            url = here()
            if not seller.same_product(url, product):
                _require(url in ('', 'about:blank'))
                continue
            page = call('get_page')
            # 읽는 사이 화면이 바뀌었으면 그 글자는 쓰지 않는다
            if here() != url or not any(line.strip().endswith(url) for line in page.splitlines()[:3]):
                continue
            state = seller.login_state(page)
            if state is None and known and len(page.partition('PAGE TEXT')[2]) > 800:
                blank += 1
                state = True if blank >= 2 and not re.search(seller.guest, page.partition('PAGE TEXT')[0]) else None
            # 로그인 표시는 화면이 뜨고 조금 뒤에 바뀐다 — '로그인 안 됨'은 두 번 이어서 보일 때만 믿는다
            if state or (state is False and guest_seen == tid):
                break
            guest_seen = tid if state is False else ''
        else:
            u = urlsplit(url)
            raise ValueError(f'소싱처 상품 화면 로딩 미완료 {u.hostname}{u.path} 글자 {len(page):,}')
        if state:
            signed.append(label)
            first = first or page
            if keep is not None:
                keep[tid] = profile
                continue
        call('close_tab', id=tid)
    return tuple(signed), first


def _vault_accounts(bridge, spec):
    """구매 계정을 따로 정해 두지 않은 소싱처(29CM) — 키마스터 계정을 결제 우선순위 순으로 앞 4개까지."""
    from samba_agent.agents.buyer import parse_account_labels, parse_account_priorities
    from samba_agent.agents.skydive_enuri import _profile_tabs

    _require(spec.home and spec.login_host)
    with _profile_tabs(bridge) as (call, _):
        tid = re.search(r'tab ([a-z0-9-]{8,})', call('new_tab', url=spec.home, profile='default'))[1]
        call('switch_tab', id=tid)
        time.sleep(2)
        listed = call('list_accounts', host=spec.login_host)
    labels, locked = parse_account_labels(listed)
    _require(labels and not locked)
    ranks = parse_account_priorities(listed)
    return tuple(sorted(labels, key=lambda x: (ranks.get(x, 10**6), labels.index(x)))[:MUSINSA_COMPARE_MAX])


def ready_accounts(buyer, order, seller):
    """구매 계정의 로그인을 확인하고, 풀린 계정은 삼바 브라우저 자동 로그인으로 한 번만 다시 넣는다.

    사람 확인(캡차)이 뜨면 풀지 않는다 — 그 계정은 비교에서 빠지고, 남은 계정이 없으면 부르는 쪽이 멈춘다.
    """
    from samba_agent.agents.base import AgentFailure
    from samba_agent.agents.skydive_enuri import _profile_tabs
    from samba_agent.sources import default_sources

    spec = default_sources().by_id(order.source)
    _require(spec)
    labels = tuple(spec.buy_accounts or ()) or _vault_accounts(buyer.bridge, spec)
    _require(labels)

    def check():
        with _profile_tabs(buyer.bridge) as (call, tabs):
            return signed_accounts(call, tabs, order.product_url, seller, labels)

    signed, page = check()
    missing = [label for label in labels if label not in signed]
    if not missing:
        return signed, page
    done = False
    tried = getattr(buyer, 'skydive_login_tried', set())
    for label in missing:
        if label in tried:
            continue  # 같은 주문을 다시 볼 때 비밀번호를 거듭 넣지 않는다(계정 잠김)
        tried.add(label)
        try:
            buyer._login_as(label)
            done = True
        except AgentFailure as e:
            buyer.note('로그인', f'{label}: 자동 로그인 실패 — 비교에서 뺀다({e.reason[:80]})')
    return check() if done else (signed, page)


def prepare_ssg(call, tabs, tool):
    """공유 전에 보관함의 단일 SSG 프로필에서 MY SSG를 확인한다."""
    from samba_agent.agents.buyer import parse_account_labels

    def current(tid, profile=None):
        rows = [t for t in tabs() if t.get('active')]
        _require(len(rows) == 1 and rows[0]['id'] == tid and rows[0]['kind'] == 'tab')
        t = rows[0]
        _require(t.get('lane', '').startswith('sky-view-'))
        _require(profile is None or t['profile'] == profile)
        u = urlsplit(t['url'])
        _require(u.scheme == 'https' and not u.username and u.port in (443, None))
        return u

    def open_one(url, **kwargs):
        opened = call('new_tab', url=url, **kwargs)
        tid = re.search(r'tab ([a-z0-9-]{8,})', opened)[1]
        call('switch_tab', id=tid)
        time.sleep(2)
        return tid

    # list_accounts is scoped to the active registrable domain.
    seed = open_one('https://www.ssg.com/')
    try:
        _require(current(seed).hostname == 'www.ssg.com')
        labels, locked = parse_account_labels(tool('list_accounts', host='ssg.com')['result'])
        _require(len(labels) == 1 and not locked)
        profile = profile_of(labels[0])
        _require(profile and profile != 'default')
    finally:
        call('close_tab', id=seed)

    tid = open_one('https://pay.ssg.com/myssg/orderInfo.ssg?viewType=Ssg', profile=profile)
    submitted = False
    try:
        for _ in range(15):
            time.sleep(0.8)
            u = current(tid, profile)
            login = u.hostname == 'member.ssg.com' and u.path.startswith('/member/login')
            _require(login or (u.hostname == 'pay.ssg.com' and u.path == '/myssg/orderInfo.ssg'))
            page = tool('get_page')['result']
            _require(current(tid, profile) == u)
            _require(
                not re.search(
                    'captcha|자동입력|접근이 제한|비밀번호 변경|본인인증|추가 인증|비밀번호가 일치|로그인 실패',
                    page,
                    re.IGNORECASE,
                )
            )
            if not any(u.geturl() in line for line in page.splitlines()[:3]):
                continue
            if login:
                if not submitted and '아이디' in page and '비밀번호' in page:
                    submitted = True
                    result = tool('login', accountLabel=labels[0])
                    _require(result['result'].strip().startswith('submitted:'))
                continue
            body = page.partition('PAGE TEXT')[2]
            if (
                '주문배송 조회' in body
                and '주문내역' in body
                and 'MY SSG' in page
                and not re.search(
                    '비회원|로그인 해주세요|회원 로그인|(?:button|link) "로그인"', page
                )
            ):
                return profile
        raise ValueError('SSG 회원 세션 확인 실패')
    finally:
        call('close_tab', id=tid)


# 비교용 로그인이 실패한 제휴 판매처 — 이 프로세스에서는 다시 로그인하지 않는다
LOGIN_FAILED: set[str] = set()


class NotDepartment(ValueError):
    """에누리에서 열린 상품이 백화점 판매가 아니다 — 비밀번호를 넣기 전에만 난다."""


def _product(site, url):
    u = urlsplit(url)
    _require(u.scheme == 'https' and not u.username and u.port in (443, None))
    if site == 'LOTTE':
        _require(u.hostname == 'www.lotteon.com' and re.fullmatch('/p/product/[A-Z0-9]+', u.path))
        return u.hostname, u.path
    _require(site == 'SSG' and u.hostname in ('department.ssg.com', 'www.ssg.com'))
    q = parse_qs(u.query)
    _require(u.hostname == 'department.ssg.com' or q.get('siteNo') == ['6009'])
    _require(u.path == '/item/itemView.ssg' and len(q.get('itemId', [])) == 1)
    _require(re.fullmatch('[0-9]+', q['itemId'][0]))
    # 신세계백화점(6009) 같은 상품은 department·www 두 주소로 열린다 — 상품번호로 묶는다
    return 'ssg.com', q['itemId'][0]


def _enuri_landing(url):
    # SSG 상품 화면 본문에는 '에누리' 글자가 없다(2026-12-22 auto-pc 실측, 로그인·비로그인 모두).
    # 에누리에서 눌러 온 주소의 제휴 표지(utm_source=enuri 또는 ckwhere=..._enuri)로 대신 확인한다
    q = parse_qs(urlsplit(url).query)
    return q.get('utm_source') == ['enuri'] or any(
        v.lower().endswith('_enuri') for v in q.get('ckwhere', [])
    )


# 로그인 표시가 있는 가벼운 화면(실측 2026-12-22 4~5초) — 비교 전에 한 번만 본다
_SIGN_PAGES = {
    'SSG': 'https://www.ssg.com/search.ssg?query=IU7230',
    'LOTTE': 'https://www.lotteon.com/p/display/main/lotteon',
}
_GUEST = r'(?:button|link) "로그인(?:/회원가입)?"'
_SIGNED_S = 600
_signed_until: dict[str, float] = {}


def presigned(bridge):
    """비교 탭이 쓰는 기본 프로필에 이미 로그인된 제휴 판매처. 비교 도중 'E LOGIN' 으로 처음부터 다시 비교하는 것을 없앤다.

    사장님 지적(2026-12-22): 로그인 확인 때문에 같은 비교를 2~3번 되풀이해 느렸다. 못 읽으면 빼고 예전처럼 진행한다.
    """
    from samba_agent.agents.skydive_enuri import _profile_tabs

    for site, url in _SIGN_PAGES.items():
        if _signed_until.get(site, 0) > time.time():
            continue
        _signed_until.pop(site, None)
        try:
            with _profile_tabs(bridge) as (call, _):
                tid = re.search(r'tab ([a-z0-9-]{8,})', call('new_tab', url=url, profile='default'))[1]
                call('switch_tab', id=tid)
                for _ in range(6):
                    time.sleep(1)
                    page = call('get_page')
                    signed = bool(re.search(r'(?:button|link) "로그아웃"', page))
                    if signed != bool(re.search(_GUEST, page)):
                        if signed:
                            _signed_until[site] = time.time() + _SIGNED_S
                        break
        except Exception as exc:  # noqa: BLE001 - 미리 보는 확인이 실패해도 비교는 예전처럼 한다
            _log.warning('제휴 로그인 미리 보기 실패 %s: %s', site, type(exc).__name__)
    return frozenset(site for site, until in _signed_until.items() if until > time.time())


def check_landing(tabs, tool, site, *, allow_login):
    from samba_agent.agents.buyer import parse_account_labels

    _require(site in ('LOTTE', 'SSG'))
    active = [t for t in tabs() if t.get('active')]
    _require(len(active) == 1 and active[0]['kind'] == 'tab')
    target = active[0]
    _require(target.get('lane') and target['lane'] != 'user' and target.get('profile'))
    try:
        identity = _product(site, target['url'])
    except ValueError as exc:
        u = urlsplit(target['url'])
        raise NotDepartment(f'백화점 상품 주소가 아님({u.scheme}://{u.hostname}{u.path})') from exc
    department = '롯데백화점' if site == 'LOTTE' else '신세계백화점'
    # 로그인 뒤 돌아온 주소엔 제휴 표지가 빠질 수 있어 처음 묶은 탭 주소로 한 번만 판단한다
    landing_url = target['url']
    via_enuri = _enuri_landing(landing_url)

    submitted = False

    def bound():
        rows = [t for t in tabs() if t.get('active')]
        _require(len(rows) == 1 and rows[0]['id'] == target['id'] and rows[0]['kind'] == 'tab')
        t = rows[0]
        _require(t.get('profile') == target['profile'] and t.get('lane') == target.get('lane'))
        _require(_product(site, t['url']) == identity)
        return t['url']

    def inspect():
        url = bound()
        page = tool('get_page')['result']
        _require(url == bound() and any(url in line for line in page.splitlines()[:3]))
        _require(
            not re.search(
                'captcha|자동입력|접근이 제한|비밀번호 변경|본인인증|추가 인증', page, re.IGNORECASE
            )
        )
        # 일반 제휴 문구만으로는 에누리를 확인할 수 없다 — 본문 '에누리' 또는 처음 탭 주소의 에누리 제휴 표지
        body = page.partition('PAGE TEXT')[2]
        if department not in body and len(body) > 1000 and not submitted:
            raise NotDepartment(f'화면에 {department} 표시 없음')
        _require(
            department in body
            and (via_enuri or re.search(r'에누리|\benuri\b', body, re.IGNORECASE))
        )
        signed = bool(re.search(r'(?:button|link) "로그아웃"', page))
        return None if signed == bool(re.search(_GUEST, page)) else signed

    binding = (target['id'], target['profile'], target['lane'], identity)
    state = inspect()
    if state is None and urlsplit(landing_url).hostname == 'department.ssg.com':
        # 신세계백화점 화면에는 로그인 표시가 아예 없다(실기 2026-12-22) — 같은 상품을 www.ssg.com 으로 열어 확인한다
        q = parse_qs(urlsplit(landing_url).query)
        landing_url = 'https://www.ssg.com/item/itemView.ssg?' + urlencode(dict(q, siteNo=['6009']), doseq=True)
        tool('navigate', url=landing_url)
        problem = None
        for _ in range(20):
            time.sleep(0.5)
            try:
                state, problem = inspect(), None
            except ValueError as exc:  # 화면이 뜨는 중에는 글자가 비어 있다
                problem = exc
            if state is not None:
                break
        if problem:
            raise problem
    if state:
        return binding
    _require(state is False and allow_login)
    labels, locked = parse_account_labels(tool('list_accounts')['result'])
    _require(not locked)
    matches = [label for label in labels if profile_of(label) == target['profile']]
    if target['profile'] == 'default' and len(labels) == 1:
        matches = labels
    _require(len(matches) == 1 and inspect() is False)
    submitted = True
    # The browser vault resolves the label locally. No credential value leaves it.
    result = tool('login', accountLabel=matches[0])
    said = result['result'].strip()
    if not said.startswith('submitted:'):
        # 비교하러 연 곳이라 로그인이 안 돼도 주문은 원소싱처로 산다 — 그 판매처만 뺀다(실기 2026-12-22 8973·8977).
        # 비밀번호가 틀렸을 수도 있어 이 하네스가 도는 동안 다시 로그인하지 않는다(되풀이하면 계정이 잠긴다)
        LOGIN_FAILED.add(site)
        raise NotDepartment(f'로그인 안 됨({mask_text(said)[:160]})')
    hosts = (
        ('www.lotteon.com', 'lotteon.com', 'login.lotteon.com')
        if site == 'LOTTE'
        else ('ssg.com', 'member.ssg.com', 'department.ssg.com', 'www.ssg.com')
    )
    try:
        _require(
            any(
                step.get('ok') is True and step.get('label') == f'로그인: {host} ({matches[0]})'
                for step in result.get('steps', [])
                for host in hosts
            )
        )
        returned = False
        for _ in range(20):
            time.sleep(0.5)
            rows = [t for t in tabs() if t.get('active')]
            _require(
                len(rows) == 1
                and rows[0]['id'] == target['id']
                and rows[0].get('profile') == target['profile']
            )
            u = urlsplit(rows[0]['url'])
            _require(u.scheme == 'https' and u.hostname in hosts)
            if 'login' in u.path.lower():
                continue
            try:
                same = _product(site, rows[0]['url']) == identity
            except ValueError:
                same = False
            if not same:
                # SSG 는 로그인 뒤 상품이 아닌 화면으로 간다(실기 2026-12-22 8977) — 제휴 표지가 든 처음 주소로 한 번만 돌아간다
                _require(not returned)
                returned = True
                tool('navigate', url=landing_url)
                continue
            if inspect():
                return binding
        raise ValueError('제휴 상품 탭 로그인 미확인')
    except ValueError as exc:
        # 비교하러 연 곳이다 — 로그인 뒤 확인이 안 되면 되풀이하지 않고 그 판매처만 뺀다
        LOGIN_FAILED.add(site)
        raise NotDepartment(f'로그인 뒤 상품 확인 안 됨({exc})') from exc
