"""One temporary loopback result page, inside the comparison window only."""

import json
import os
import re
import secrets
import threading
import time
import traceback
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl

from samba_agent.agents.skydive_enuri import SCREEN_RESULT, ScreenRequest, _require, _unique
from samba_agent.agents.skydive_sellers import seller_of


class _LocalServer(ThreadingHTTPServer):
    allow_reuse_address = False

    def handle_error(self, request, client_address):
        # Never log a local URL, request ID or result.
        self.failed = True


_REASONS = {
    'STOCK': '재고',
    'PRICE': '가격',
    'OPTION': '옵션',
    'SELLER': '판매자',
    'LOGIN': '로그인',
    'COUPON': '쿠폰',
    'DELIVERY': '배송비',
    'ACCESS': '화면 접근',
    'IDENTITY': '상품 일치',
    'CONFLICT': '표시 충돌',
    'UNKNOWN': '판단 근거 부족',
    'BEST': '동일 상품·옵션의 구매 가능한 최저가',
}
_STATUS = {
    'HIGHER': '최저가 이상으로 건너뜀',
    'OUT': '품절 표시',
    'UNVERIFIED': '미확인',
    'EXCLUDED': '대상 제외',
    'MISMATCH': '불일치',
    'LOGIN': '로그인 필요',
    'BLOCKED': '접근 불가',
    'NORESULT': '검색 결과 없음',
}


def parse_review(value, request):
    """Evidence is a comparison record only. Never infer confirmed nonfulfillment from HOLD."""
    # 손으로 치듯 넣은 답이라 빈칸이 두 번 들어갈 수 있다(실기 2026-12-22 30e5ae52) — 빈칸 수만 정리하고 내용은 그대로 본다
    value = re.sub(' +', ' ', value).strip(' ')
    # 'SKIP=LOTTEON:95200' 는 'SKIPLOTTEON=95200' 과 같은 말이다(실기 2026-12-22 2651cf7d)
    value = re.sub(r'(?<= )SKIP=([A-Z0-9]{2,15}):([0-9]+)(?= |$)', r'SKIP\1=\2', value)
    prefix = request.request_id + ' '
    _require(value.startswith(prefix))
    answer = value[len(prefix) :]
    signed = {'SSG': request.signed_ssg, 'LOTTE': request.signed_lotte}
    if re.fullmatch('E LOGIN (SSG|LOTTE)', answer):
        _require(not signed[answer.split()[-1]])
        return value, None
    e, action, *tail = answer.split(' ')
    winner = None
    if action in ('BRAND', 'DEPT'):
        price, winner, cause, *entries = tail
        _require(cause == 'BEST')
        if entries and entries[0] == 'PRICE':
            entries = entries[1:]  # 'BEST PRICE' — 최저가라는 같은 말이다(실기 2026-12-22 48,650원·33,433원 두 번 버림)
        if action == 'DEPT' and signed.get(winner) is False:
            # 로그인 전 값으로 제휴 백화점을 골랐다 — 사지 않고 로그인·백화점 확인부터 거쳐 다시 비교하게 한다
            _require(winner not in request.excluded and re.fullmatch('[1-9][0-9]{0,9}', price))
            return f'{prefix}E LOGIN {winner}', None
        receipt = f'E {action} {price} {winner}'
    else:
        cause, *entries = tail
        _require(action in ('HOLD', 'NONE') and cause in _REASONS and cause != 'BEST')
        receipt = f'E {action}'
    _require(e == 'E' and re.fullmatch(SCREEN_RESULT, receipt))
    slots = {f'M{i}' for i in range(1, request.profiles + 1)}
    reference = request.reference
    _require(1 <= len(entries) <= 32)
    quotes = {}
    for entry in entries:
        site, amount = entry.split('=')
        _require(
            site not in quotes
            and (
                site in slots or site == reference
                # 11ST 처럼 숫자로 시작하는 판매처 이름도 받는다(영문 한 글자 이상). 29CM 은 위 기준 탭 자리로만
                or re.fullmatch('(?=[A-Z0-9]*[A-Z])[A-Z0-9]{2,20}', site)
                and not re.fullmatch('M[0-9]+|SOURCE|CM29|29CM', site)
            )
        )
        if amount in _STATUS:
            quotes[site] = _STATUS[amount]
        else:
            _require(re.fullmatch('[1-9][0-9]{0,9}', amount))
            if site.startswith(('LOTTE', 'SSG')):
                _require(site in signed)
            quotes[site] = int(amount)
    _require((slots | ({reference} if reference else set()) | {'ENURI'}) <= quotes.keys())
    _require(cause != 'PRICE' or any(type(v) is int for v in quotes.values()))
    _require(cause != 'STOCK' or _STATUS['OUT'] in quotes.values())
    for site, verified in signed.items():
        _require(quotes.get(site) != _STATUS['LOGIN'])
        if type(quotes.get(site)) is int:
            _require(verified)
    skipped = {}
    for key in list(quotes):
        if key.startswith('SKIP'):
            merchant = key[4:]
            _require((re.fullmatch('(?=[A-Z0-9]*[A-Z])[A-Z0-9]{2,15}', merchant) and merchant != '29CM'
                      or (merchant == '29CM' and reference == '29CM')) and merchant not in slots)
            amount = quotes.pop(key)
            _require(type(amount) is int and merchant not in skipped)
            skipped[merchant] = amount
    if winner:
        # 사장님 지시(2026-12-22): 에누리에서는 SSG·롯데온만 본다 — 옥션·지마켓 등 무시하라 한 가게의 건너뜀 가격은
        # 승자보다 싸도 막지 않는다. 29CM·SSG·롯데온 건너뜀만 '같거나 비쌈'이어야 한다(2026-12-22 실기 SKIPAUCTION)
        _require(all(v >= int(price) for m, v in skipped.items() if m == '29CM' or m.startswith(('SSG', 'LOTTE'))))
        _require(
            (action == 'BRAND' and (winner in slots or winner == reference))
            or (action == 'DEPT' and winner in ('SSG', 'LOTTE'))
        )
        _require(quotes.get(winner) == int(price))
        if reference:
            _require(quotes[reference] not in {
                _STATUS['UNVERIFIED'], _STATUS['BLOCKED'], _STATUS['LOGIN']
            })
            if quotes[reference] == _STATUS['HIGHER']:
                _require(reference in skipped)
        _require(
            not any(v < int(price) for k, v in quotes.items() if k != 'ENURI' and type(v) is int)
        )
    return prefix + receipt, {
        'selected': winner,
        'id': request.request_id,
        'decision': action,
        'reason': _REASONS[cause],
        'model': request.model,
        'size': request.size,
        'quotes': quotes,
        'skipped_list_prices': skipped,
        'reported_at': int(time.time()),
    }


def _note_rejection(folder, rid, value, error):
    """거부 이유만 남긴다 — 금액 숫자는 N 으로 지우고 사이트 이름·상태 글자·걸린 규칙 줄만 기록."""
    try:
        line = next((f.lineno for f in reversed(traceback.extract_tb(error.__traceback__))
                     if f.name == 'parse_review'), 0)
        body = value[len(rid) + 1:] if value.startswith(rid + ' ') else value
        shape = re.sub('=[0-9]+', '=N', re.sub('[^A-Za-z0-9=_ ]', '?', body))[:600]
        with (folder / 'rejected.jsonl').open('a', encoding='ascii') as f:
            f.write(json.dumps({'rule_line': line, 'shape': shape}) + '\n')
    except Exception:  # noqa: BLE001 - 기록 실패가 수신을 막으면 안 된다
        pass


def _review_page(request):
    """비교용 결과 탭 — 답 쓰는 규칙."""
    rid = request.request_id
    page = (
        b'<!doctype html><meta charset="utf-8"><title>Samba Result</title>'
        b'<h1>Samba Result</h1><form method="post" autocomplete="off">'
        b'<label>Result <input name="result" required maxlength="1024" size="70" spellcheck="false"></label>'
        b'<button>Verify</button></form>'
        b'<p>End each result with a reason and prices. Use spaces. BRAND price M1 BEST or DEPT price SSG BEST or HOLD cause or NONE cause, then M1=value M2=value and so on, ENURI=value, and merchant values.</p>'
        b'<p>Cause: STOCK PRICE OPTION SELLER LOGIN COUPON DELIVERY ACCESS IDENTITY CONFLICT UNKNOWN.</p>'
        b'<p>Report required tabs plus merchants actually reached via Enuri only. '
        b'Use only confirmed eligible totals in integer won with shipping. Otherwise use OUT UNVERIFIED EXCLUDED MISMATCH LOGIN BLOCKED NORESULT. '
        b'Use OUT only for explicit sold out. Do not guess prices.</p>'
    )

    slots = ' '.join(f'M{i}=value' for i in range(1, request.profiles + 1))
    slots = ' '.join(x for x in (slots, f'{request.reference}=value' if request.reference else '') if x)
    skip_rule = 'Use HIGHER with SKIP29CM=price for a skipped 29CM listing. ' if request.reference == '29CM' else ''
    # 실기 2026-12-22 8948: '88,680원 86,680원 나의 할인가' 를 쿠폰 확정가로 못 읽어 네 계정 모두 미확인으로 보류했다.
    # 이 값이 실제 주문서보다 싸면 하네스가 결제 전에 멈춘다
    label = seller_of(request.source).benefit if request.profiles else ''
    benefit = (f'On tabs M1 to M{request.profiles} the amount next to the label {label} is the signed total with coupons '
               'already applied, so report it when the option is in stock and never answer COUPON for those tabs. ') if label else ''
    if request.source == 'REXMONDE' and request.profiles:
        # 렉스몬드는 150,000원 이상 묶어 사무실로 무료배송 받는다(상품 하나만 보면 배송비가 붙어 보인다)
        benefit += 'Rexmonde items ship free in one bundle, so use 0 for M1 delivery. '
    verified = ' '.join(k for k, ok in (('SSG', request.signed_ssg), ('LOTTE', request.signed_lotte)) if ok)
    unsigned = [k for k, ok in (('SSG', request.signed_ssg), ('LOTTE', request.signed_lotte))
                if not ok and k not in request.excluded]
    login_rule = (
        'For a cheaper Enuri department listing only, before pricing send the ID followed by '
        + ' or '.join(f'E LOGIN {k}' for k in unsigned) + ' and return to that affiliate product tab. '
    ) if unsigned else ''
    if verified:
        login_rule += f'Already signed in: {verified}. Price those tabs directly and never send E LOGIN for them. '
    page += (
        f'<p>Start with {rid} E then decision. Required quotes {slots} ENURI=value. '
        'Only compare the specified tabs and cheaper offers found through Enuri. No separate store searches. '
        'ENURI is lowest exact listing or status. For skipped listings give SKIPSHOP=price using the shop name. '
        'Omit ignored stores and non-department sellers from SKIP values. '
        f'Never count a list price as a signed offer. {skip_rule}{benefit}'
        f'{login_rule}Never write SSG=LOGIN or LOTTE=LOGIN.</p>'
    ).encode('utf-8')
    return page


@contextmanager
def result_tab(folder, request, open_tab, *, reports=None):
    rid = request.request_id
    _require(re.fullmatch('[a-f0-9]{32}', rid))
    path = '/' + secrets.token_hex(24)
    loaded = threading.Event()
    lock = threading.Lock()
    responses = []
    counts = {'posts': 0, 'wrong_context': 0, 'bad_form': 0, 'bad_evidence': 0, 'late_or_duplicate': 0}

    def count(key):
        with lock:
            counts[key] += 1
    page = _review_page(request) if type(request) is ScreenRequest else request.page()

    def working():
        try:
            lines = (folder / 'bridge.jsonl').read_text('utf-8-sig').splitlines()
            row = json.loads(lines[-1], object_pairs_hook=_unique)
            return row['id'] == rid and row['stage'] == 'working' and row['data'] is True
        except (OSError, ValueError, KeyError, IndexError):
            return False

    class Handler(BaseHTTPRequestHandler):
        timeout = 3

        def log_message(self, *args):
            pass

        def reply(self, code, body=b''):
            self.send_response(code)
            self.send_header('Cache-Control', 'no-store')
            # Chromium sends Origin: null for form POST under no-referrer.
            # Preserve the exact local origin, never send this URL off origin.
            self.send_header('Referrer-Policy', 'same-origin')
            self.send_header(
                'Content-Security-Policy',
                "default-src 'none'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
            )
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def valid(self):
            return (
                self.headers.get_all('Host') == [host]
                and self.path == path
                and time.time() < request.expires_unix
                and not self.server.failed
            )

        def do_GET(self):
            if not self.valid() or responses:
                return self.reply(404)
            self.reply(200, page)
            loaded.set()

        def do_POST(self):
            count('posts')
            if (
                not self.valid()
                or self.headers.get_all('Origin') != ['http://' + host]
                or self.headers.get_content_type() != 'application/x-www-form-urlencoded'
                or self.headers.get('Transfer-Encoding')
                or not loaded.is_set()
                or not working()
            ):
                count('wrong_context')
                # Windows can reset the socket before the client sees 403 if a
                # separate POST body is still unread. Discard only bounded,
                # unambiguously framed bodies. Never parse rejected input.
                lengths = self.headers.get_all('Content-Length', [])
                if (not self.headers.get_all('Transfer-Encoding') and len(lengths) == 1
                        and re.fullmatch(r'[0-9]{1,4}', lengths[0]) and 0 < int(lengths[0]) <= 4096):
                    self.rfile.read(int(lengths[0]))
                return self.reply(403)
            try:
                (length,) = self.headers.get_all('Content-Length', [])
                if not length.isdecimal() or not 0 < int(length) <= 4096:
                    count('bad_form')
                    return self.reply(400)
                body = self.rfile.read(int(length))
                if len(body) != int(length):
                    count('bad_form')
                    return self.reply(400)
                ((key, value),) = parse_qsl(
                    body.decode('ascii'), strict_parsing=True, errors='strict', max_num_fields=1
                )
            except ValueError:
                count('bad_form')
                return self.reply(400)
            try:
                _require(key == 'result' and len(value) <= 1024)
                value, evidence = request.parse(value)
            except ValueError as error:
                count('bad_evidence')
                _note_rejection(folder, rid, value if key == 'result' else '', error)
                asked = re.search('E LOGIN (SSG|LOTTE)$', value.strip()) if key == 'result' else None
                return self.reply(400, (
                    f'{asked[1]} is already signed in. Use Back, price that tab now and send the final decision.'
                    if asked else 'Incomplete result. Use Back and include the cause and all site values.'
                ).encode('ascii'))
            with lock:
                if responses or not working() or not self.valid():
                    counts['late_or_duplicate'] += 1
                    return self.reply(409)
                if evidence is not None:
                    with (folder / 'comparison.json').open('x', encoding='utf8') as f:
                        json.dump(evidence, f, ensure_ascii=False)
                        f.flush()
                        os.fsync(f.fileno())
                with (folder / 'receipt.pending').open('x', encoding='utf8') as stream:
                    stream.write(value)
                    stream.flush()
                    os.fsync(stream.fileno())
                # On Windows rename refuses to overwrite an existing receipt.
                (folder / 'receipt.pending').rename(folder / 'receipt.txt')
                if reports is not None and evidence is not None:
                    reports.append(evidence)
                responses.append(value)
            self.reply(200, b'<title>Samba Result</title>Received')

    with _LocalServer(('127.0.0.1', 0), Handler) as server:
        server.failed = False
        host = '127.0.0.1:' + str(server.server_port)
        worker = threading.Thread(target=server.serve_forever, args=(0.1,), daemon=True)
        worker.start()
        try:
            with open_tab('http://' + host + path) as (hwnd, pid):
                _require(loaded.wait(6))
                _require(type(hwnd) is int and hwnd > 0 and type(pid) is int and pid > 0)
                with (folder / 'foreground.txt').open('x', encoding='ascii') as f:
                    f.write(f'{rid} {hwnd} {pid}')
                with (folder / 'receiver.ready').open('x', encoding='ascii') as f:
                    f.write(rid)
                yield responses
                _require(not server.failed and len(responses) == 1)
        finally:
            server.shutdown()
            worker.join(2)
            # 건수만 남긴다. 고객 화면·입력값·수신 주소는 저장하지 않는다.
            with lock, (folder / 'receiver-stats.json').open('x', encoding='utf8') as f:
                json.dump(dict(counts, id=rid, accepted=len(responses), loaded=loaded.is_set(),
                               server_failed=server.failed), f)
