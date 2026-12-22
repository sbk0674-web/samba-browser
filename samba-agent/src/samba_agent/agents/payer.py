"""결제 에이전트 — 코드와 도구만 쓴다. LLM 판단이 없고, 재시도도 없다(등록부 payer 행 retry: 0).

비밀번호·카드번호는 여기를 지나가지 않는다. 앱의 fill_secret 과 phone_approve_payment 가
값을 직접 채우고 우리에게는 돌려주지 않는다(docs/bridge.md). 이 파일과 결과 payload 에는
카드 브랜드명만 남고, 실제 결제 성공 문구를 화면에서 확인하기 전에는 ok 를 내지 않는다.
"""

import json
import logging
import re
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse, urlsplit

from samba_agent import local_aliases
from samba_agent.agents.base import AgentBase, AgentFailure, run_agent, split_page_dialogs
from samba_agent.agents.buyer import (
    DIRECT_CARD_METHODS,
    OFFICE_SHIPPING,
    POINTS_ONLY_METHOD,
    address_districts,
    join_size_range,
    key_in_text,
    product_no_of,
    road_key,
    size_letters,
    size_range_conflict,
)
from samba_agent.agents.contracts import AgentResult, Assignment
from samba_agent.agents.order_identity import (
    _LETTER_KR_SIZES,
    color_code_conflict,
    cross_color_conflict,
)
from samba_agent.export.desktop import toast
from samba_agent.failures import FailReason
from samba_agent.ops.masking import mask_text
from samba_agent.profiles import profile_of, same_profile
from samba_agent.queue import pay_guard
from samba_agent.settings import DEFAULT_ROOT
from samba_agent.sources import default_sources
from samba_agent.wave.client import WaveClient, WaveError

# 결제 성공을 확인하는 문구. 이걸 보기 전에는 ok 를 내지 않는다(브리프 §완료조건)
# a-rt.com 주문내역 첫 주문(번호·일시·금액)을 읽는 run_js 본문 — 탭 열기 다음에 붙인다
_ART_RECENT_ORDER_JS = (
    'await sleep(4000)\n'
    "const t = ((await page.get({})).tree.split('PAGE TEXT:')[1] || '').replace(/\\s+/g, ' ')\n"
    "const end = t.indexOf('꼭 읽어', Math.max(0, t.indexOf('주문번호')))\n"
    'const rows = (end > 0 ? t.slice(0, end) : t).split(/(?=주문번호 \\d{10,} 주문일시)/).map(b => {\n'
    '  const m = b.match(/^주문번호 (\\d{10,}) 주문일시 (\\d{4}-\\d\\d-\\d\\d \\d\\d:\\d\\d:\\d\\d) 총 결제금액 ([\\d,]+) 원/)\n'
    '  return m ? { no: m[1], at: m[2], amount: m[3], cancelled: /취소완료|취소접수/.test(b) } : null\n'
    '}).filter(Boolean)\n'
    'const out = JSON.stringify({ rows })\n'
)
# 주문 상세 한 건의 상품 줄 — abc_order_detail 저장 스크립트와 같은 읽기 규칙(상품번호·옵션·수량, 읽기만)
_ART_ORDER_ITEM_JS = (
    'await sleep(4000)\n'
    'const tree = (await page.get({})).tree\n'
    "const t = (tree.split('PAGE TEXT:')[1] || '').replace(/\\s+/g, ' ')\n"
    "const area = (t.match(/상품 주문정보\\s+(.+?)(?:주문자 정보|배송지 정보|결제 정보)/) || [])[1] || ''\n"
    'const opts = [...area.matchAll(/([^\\s/]{1,30})\\s*\\/\\s*(\\d+)\\s*개/g)]\n'
    'const name = (area.match(/^(.{1,200}?)\\s+[^\\s/]{1,30}\\s*\\/\\s*\\d+\\s*개/) || [])[1] || null\n'
    "const ids = [...tree.matchAll(/href=javascript:abc\\.goProductDetail\\(['\"](\\d+)['\"]\\)/g)].map(m => m[1])\n"
    'const one = opts.length === 1 ? opts[0] : null\n'
    'const out = JSON.stringify({ found: t.includes(NO), lines: opts.length, name,\n'
    '  option: one && one[1], qty: one && Number(one[2]), product_nos: [...new Set(ids)] })\n'
)
# 주문내역 후보가 이보다 많으면 상세를 다 열어 보지 않고 사람에게 넘긴다
ART_CANDIDATES_MAX = 5
# 결제를 시작한 시각(주문 행 id → KST). 이보다 먼저 생긴 주문은 이번 결제의 것이 아니다.
# 기록 단계도 같은 프로세스에서 주문내역을 읽을 때 이 값을 쓴다 — 값이 없으면 번호를 고르지 않는다
_PAY_STARTED: dict[str, datetime] = {}
# 소싱처 화면의 주문 시각과 이 PC 시계의 차이 여유
PAY_CLOCK_SKEW_S = 60
# 29CM 결제 확인 폴백 — 주문내역에서 방금 생긴 결제완료 주문을 찾는 앱 저장 스크립트(읽기만)
CM29_RECENT_ORDER_SCRIPT = 'cm29_recent_order'
# 한국 시간(윈도에 tzdata 가 없어 고정 오프셋)
_KST = timezone(timedelta(hours=9))

# 롯데카드 결제창(통합 일반/간편서비스) 호스트 — 롯데온 신용카드 → 롯데카드 선택 → 결제하기 뒤 뜨는 팝업(실기 2026-10-06)
LOTTECARD_HOST = 'lottecard.co.kr'
# 롯데카드 결제창에서 로카페이(앱카드) [결제하기]를 눌러 7자리 숫자코드를 읽는 run_js 본문.
# 첫 화면: "로카페이(앱카드) 추천 … 결제하기 / 다른 결제" → 누르면 "숫자코드 입력 NNNNNNN 잔여시간 09:59 … [결제 완료]"
_LOTTECARD_CODE_JS = (
    'const L = await tabs.list()\n'
    "const p = L.filter(t => /lottecard\\.co\\.kr/.test(t.url || '')).pop()\n"
    "if (!p) return JSON.stringify({ code: null, note: 'no lottecard window' })\n"
    'await tabs.switch(p.id)\n'
    "let T = String((await page.get({})).tree || '')\n"
    'if (!/숫자코드/.test(T)) {\n'
    '  const b = T.match(/^\\[(\\d+)\\] button "결제하기"/m)\n'
    "  if (!b) return JSON.stringify({ code: null, note: 'no appcard button', text: (T.split('PAGE TEXT')[1] || '').slice(0, 200) })\n"
    '  await page.click(parseInt(b[1]))\n'
    "  for (let i = 0; i < 10 && !/숫자코드/.test(T); i++) { await sleep(1500); T = String((await page.get({})).tree || '') }\n"
    '}\n'
    "const txt = (T.split('PAGE TEXT')[1] || T).replace(/\\s+/g, ' ')\n"
    'const m = txt.match(/숫자코드 ?입력 ?(\\d{4,12})/)\n'
    'const left = (txt.match(/잔여시간 ?(\\d{1,2}:\\d{2})/) || [])[1] || null\n'
    'return JSON.stringify({ code: m ? m[1] : null, left, note: m ? null : txt.slice(0, 200) })'
)
# 폰 승인 뒤 롯데카드 결제창의 [결제 완료](payCheck)를 누르는 run_js 본문 — 눌러야 주문서가 주문 완료로 넘어간다
_LOTTECARD_DONE_JS = (
    'const L = await tabs.list()\n'
    "const p = L.filter(t => /lottecard\\.co\\.kr/.test(t.url || '')).pop()\n"
    "if (!p) return JSON.stringify({ clicked: false, note: 'window already closed' })\n"
    'await tabs.switch(p.id)\n'
    "const T = String((await page.get({})).tree || '')\n"
    'const b = T.match(/^\\[(\\d+)\\] (?:link|button|clickable) "결제 ?완료"/m)\n'
    "if (!b) return JSON.stringify({ clicked: false, note: (T.split('PAGE TEXT')[1] || '').slice(0, 160) })\n"
    'await page.click(parseInt(b[1])); await sleep(4000)\n'
    'return JSON.stringify({ clicked: true })'
)
# 페이코 PC 결제창: 정보제공동의 체크박스를 켜고 '결제' 링크를 누르는 run_js 본문(탭 전환 다음에 붙인다)
_PAYCO_AGREE_PAY_JS = (
    # 동의 체크박스는 숨어 있어 요소 목록에 없다 — 앱의 page.check 가 라벨 글자로 켠다(실기 2026-09-25).
    # 동의가 켜진 게 확인될 때만 '결제'를 누른다
    # 카드 고르기 — 결제창은 마지막에 쓴 카드를 띄운다(실기 2026-09-28: 떠 있던 삼성카드로 2건 결제, 청구할인 없음).
    # 견적이 고른 카드(WANT, 차이 없으면 현대카드)가 보일 때까지 '다음'으로 넘기고, 못 찾으면 결제를 누르지 않는다
    'let picked = null; const seen = []\n'
    'for (let k = 0; k < 12 && !picked; k++) {\n'
    '  const t0 = (await page.get({})).tree\n'
    '  const cards = [...new Set([...t0.matchAll(/([가-힣A-Za-z]+카드)\\s*\\(\\d{4}\\)/g)].map(m => m[1]))]\n'
    "  seen.push(cards.join('|'))\n"
    '  if (cards.length === 1 && WANT.some(w => cards[0].includes(w))) { picked = cards[0]; break }\n'
    '  const nx = (await page.get({ interactive: true })).tree.match(/\\[(\\d+)\\] (?:link|clickable|button) "다음"/)\n'
    '  if (!nx) break\n'
    '  await page.click(parseInt(nx[1])); await sleep(900)\n'
    '}\n'
    "if (!picked) return JSON.stringify({ clicked: false, agreed: null, note: 'card-not-found', seen })\n"
    "const agreed = await page.check('전체 동의')\n"
    "if (agreed !== 'checked' && agreed !== 'already') return JSON.stringify({ clicked: false, agreed })\n"
    'await sleep(500)\n'
    'const tr = (await page.get({ interactive: true })).tree\n'
    'const pay = tr.match(/\\[(\\d+)\\] (?:link|clickable|button) "결제"/)\n'
    "if (!pay) return JSON.stringify({ clicked: false, agreed, note: 'no pay link' })\n"
    'await page.click(parseInt(pay[1])); await sleep(1500)\n'
    'return JSON.stringify({ clicked: true, agreed, card: picked })'
)
# 페이코 결제창 카드 이름 조각 — 견적 카드 글자에서 카드사를 찾는다(농협은 'NH농협카드'·'농축협카드' 둘 다)
_PAYCO_ISSUERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ('현대', ('현대',)),
    ('삼성', ('삼성',)),
    ('롯데', ('롯데',)),
    ('국민', ('국민', 'KB')),
    ('KB', ('국민', 'KB')),
    ('신한', ('신한',)),
    ('농협', ('농협', '농축협')),
    ('NH', ('농협', '농축협')),
    ('우리', ('우리',)),
    ('BC', ('BC',)),
    ('비씨', ('BC',)),
    ('하나', ('하나',)),
)


def payco_card_names(card: str) -> tuple[str, ...]:
    """견적이 고른 카드 글자에서 페이코 결제창에서 찾을 카드 이름 조각. 카드사가 없으면 현대카드(사용자 2026-09-28)."""
    for key, names in _PAYCO_ISSUERS:
        if key.lower() in card.lower():
            return names
    return ('현대',)


# 롯데온 선물 주문 완료 화면은 '…님께 선물을 보냈어요' 뿐이다 — 결제·주문 완료 글자가 없다(실기 2026-11-04 750185764110345)
PAY_SUCCESS_MARKERS = (
    '결제 완료',
    '결제완료',
    '주문완료',
    '주문 완료',
    '주문이 완료',
    'approved',
    '선물을 보냈어요',
)
# 주문 완료 페이지 주소(무신사 /order/result/…, 롯데온 /order/complete/… 등) — 키패드 없이 끝난 결제를 알아보는 데 쓴다
ORDER_DONE_URL_RE = re.compile(
    r'/order/(?:result|complete)/\d|orderComplete|order_complete|/order/done', re.IGNORECASE
)
# _press_keypad 가 키패드 없이 결제 완료 화면을 본 경우 돌려주는 값(앱 응답처럼 'ok' 로 시작한다)
NO_KEYPAD_PAID = 'ok: paid without keypad (order complete page)'
# 키패드가 없을 때 주문 완료 화면을 몇 번, 얼마 간격으로 더 볼지
NO_KEYPAD_DONE_CHECKS = 4
NO_KEYPAD_DONE_WAIT_MS = 3000
# 결제 "전" 검사용 — 결제창·주문서에도 흔한 '결제 완료 시 적립' 같은 글자로 멈추지 않게 좁힌다
# (실기: 무신사페이 결제창 문구에 걸려 결제 전 pay_interrupted). 주문 완료 주소의 탭이 있거나,
# 화면에 주문 완료 문구와 주문번호가 함께 있어야 이미 결제된 것으로 본다
# 29CM 완료 주소는 /order/confirmed/<상세번호>?order_serial=ORD… 다(실기 2026-09-25 무신사머니 결제 근거)
_PAID_URL_RE = re.compile(
    r'order/result|order/complete|order-complete|orderComplete|order_complete|order/confirmed'
)
_PAID_TEXT = ('주문이 완료', '주문완료', '주문 완료')


def looks_already_paid(list_tabs_output: str, page: str, host: str | None = None) -> bool:
    """재진입 때 이미 결제가 끝났는지(재결제 금지). 주문 완료 탭이 있거나 완료 문구+주문번호가 함께 보이면 True.

    host 가 있으면 그 사이트의 주문 완료 탭만 본다 — 다른 사이트의 지난 주문 완료 탭이 남아 있으면
    모든 결제가 멈췄다(실기 2026-09-27: ABC 주문 완료 탭 하나로 무신사 5건 pay_interrupted).
    """
    urls = re.findall(r'https?://[^\s"<>]+', list_tabs_output or '')
    try:
        tabs = json.loads(list_tabs_output or '')
    except ValueError:
        tabs = None
    if isinstance(tabs, list):
        # 다른 레인(사람·다른 세션·진단)이 연 탭은 보지 않는다 — 사람이 열어 둔 지난 주문 완료 탭 때문에 결제 전 카카오페이
        # QR 화면을 '이미 결제됨'으로 오판해 멈췄다(실기 2026-11-29 3485200516 2914928204, 주문내역엔 없음)
        urls = [
            str(t.get('url') or '')
            for t in tabs
            if isinstance(t, dict) and not t.get('lane') and re.match(r'https?://', str(t.get('url') or ''))
        ]  # 주소가 비었거나 about:blank 인 탭은 뺀다(host 비교가 IndexError 로 죽지 않게)
    if host:
        urls = [u for u in urls if host in u.split('/')[2]]
    if any(_PAID_URL_RE.search(u) for u in urls):
        return True
    return any(t in page for t in _PAID_TEXT) and '주문번호' in page


# 'refused: <reason>' 응답은 공통 껍데기(agents/base.tool)가 사유로 옮긴다(리뷰 지적 — I5).
# 여기서는 접두사 없이 오는 과거 형식만 한 번 더 본다
DECLINED_MARKERS = ('declined', '거절')

# 결제창의 신원정보(주문자) 입력칸을 찾는 검색어 — find_elements 로 elementId 를 얻는다
IDENTITY_QUERY = '주문자'

# 웹 결제 비밀번호 키패드 화면에서 요소 번호를 얻는 검색어. 키패드 경로에서는 앱이 번호를 쓰지
# 않지만(숫자 버튼을 앱이 직접 누른다) fill_secret 스키마가 정수를 요구한다
KEYPAD_QUERY = '비밀번호'

# 시험 입력(dry-run) 응답 표시. 앱은 'refused: dry-run …'(폰) · 'refused: DRY_RUN …'(웹 키패드)로
# 돌려준다 — refusal.py 가 거절로 분류하지 않고 그대로 넘겨 준다
DRY_RUN_MARKERS = ('dry-run', 'dry_run')

# find_elements 응답 한 줄 형식: `[12] textbox "주문자 이름"`(src/shared/snapshot.ts)
ELEMENT_ID_RE = re.compile(r'^\[(\d+)\]', re.MULTILINE)

# 결제수단 이름 → 폰 결제 앱(provider enum, src/main/phone/pay.ts PAY_PROVIDERS)
PAY_PROVIDER_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ('toss', ('토스', 'toss')),
    ('payco', ('페이코', 'payco')),
    ('kakaopay', ('카카오', 'kakao')),
    ('naverpay', ('네이버', 'naver')),
)

# 결제창(팝업) 호스트 → 결제 앱. 결제 앱은 사람이 지정하지 않는다 — 사이트 결제 흐름에서
# 열리는 결제창을 보고 정한다(브리프 §결제앱 자동판별). 앱의 판단표(src/main/agent/tools.ts
# PAY_HOST_PROVIDERS)와 같은 호스트를 쓰되, 값은 이 저장소의 PayProvider(src/main/phone/pay.ts)로
# 맞춘다 — kakao→kakaopay, naver→naverpay
PAY_HOST_PROVIDERS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r'(^|\.)toss\.im$|(^|\.)tosspayments\.com$'), 'toss'),
    (re.compile(r'(^|\.)payco\.com$'), 'payco'),
    (re.compile(r'(^|\.)kakaopay\.com$|(^|\.)kakao\.com$'), 'kakaopay'),
    (re.compile(r'(^|\.)pay\.naver\.com$'), 'naverpay'),
)

# 네이버페이 창 계정 불일치로 멈춘 사유의 표식 — 작업 실행기가 이 표식을 보고 다른 계정으로 한 번 다시 산다
NAVERPAY_MISMATCH_MARK = '네이버페이 창 계정 불일치'
_NAVERPAY_MISMATCH_RE = re.compile(
    r'NAVERPAY_ACCOUNT_MISMATCH.*?signed in as (\S+?), but the KeyMaster account to pay with is ([^\s.]+)'
)


def naverpay_mismatch(out: str) -> tuple[str, str] | None:
    """앱의 네이버페이 계정 불일치 거절이면 (창에 보인 계정, 키마스터 연결 계정). 아니면 None."""
    if 'NAVERPAY_ACCOUNT_MISMATCH' not in out:
        return None
    m = _NAVERPAY_MISMATCH_RE.search(out)
    return (m.group(1), m.group(2)) if m else ('?', '?')


# 키패드 입력 뒤 주문 완료 화면이 뜰 때까지 기다리는 시간(ms)
PAY_RESULT_WAIT_MS = 4000
# 완료 문구가 아직 없으면 다시 보는 횟수·간격(최대 약 15초 더)
PAY_RESULT_POLL_TRIES = 5
PAY_RESULT_POLL_WAIT_MS = 3000
# 키패드가 뜰 때까지 팝업을 다시 보는 횟수·간격(최대 약 20초)
KEYPAD_POLL_TRIES = 10
KEYPAD_POLL_WAIT_MS = 2000
# fill_secret 을 부르는 총 횟수 상한(키패드 한 번 입력 기준) — 탭 여럿을 돌아도 이것을 넘지 않는다.
# 실기 2026-09-27 ABC 214·218: 키패드가 아닌 창에 10회씩 불렀다(모두 거절, 입력 없음)
KEYPAD_FILL_MAX_CALLS = 10
# 아직 키패드·비밀번호 칸이 아닌 화면에서 앱이 돌려주는 거절 — 아무것도 누르지 않은 응답만 다시 본다
_KEYPAD_NOT_READY = ('target is not a secret input', 'no active tab', 'element not found')
# 'not found' 중에서도 계정·저장 비밀번호가 없다는 응답은 기다려도 바뀌지 않는다 — 다시 부르지 않는다
_KEYPAD_NOT_FOUND_FINAL = ('password', 'account')


def _keypad_not_ready(out: str) -> bool:
    """키패드가 아직 없어 앱이 아무것도 누르지 않은 응답인가(이때만 다시 부른다).

    그 밖의 응답(ok·handoff·이미 입력함·모르는 문구)은 앱이 숫자를 눌렀을 수 있으므로 다시 부르지 않는다 —
    결과를 모른 채 다시 넣으면 이중결제·결제 수단 잠금 위험이다."""
    low = out.lower()
    if any(k in low for k in _KEYPAD_NOT_READY):
        return True
    return 'not found' in low and not any(k in low for k in _KEYPAD_NOT_FOUND_FINAL)


# 결제창이 결제 대신 로그인 화면을 띄운 경우(네이버페이 창인데 프로필의 네이버 로그인이 풀림 — 실기 2026-09-27
# ABC 214·218). 여기엔 결제 비밀번호를 넣지 않고 바로 사람에게 넘긴다
_LOGIN_HOST_RE = re.compile(
    r'(^|\.)nid\.naver\.com$|(^|\.)id\.payco\.com$|(^|\.)accounts\.kakao\.com$'
)
_LOGIN_PATH_RE = re.compile(r'login', re.IGNORECASE)


def _is_login_url(url: str) -> bool:
    """결제창 주소가 로그인 화면인가(네이버·페이코·카카오 로그인 호스트, 또는 경로에 login)."""
    host = _host_of(url)
    if not host:
        return False
    if _LOGIN_HOST_RE.search(host):
        return True
    try:
        path = urlparse(url).path
    except ValueError:
        return False
    return bool(_LOGIN_PATH_RE.search(path))


# PC(웹) 결제창에서 비밀번호 키패드로 끝나는 간편결제 — 폰 승인을 쓰지 않는다(사용자 2026-09-25: 페이코는 PC 결제,
# 폰 결제는 안정화 전까지 쓰지 않는다)
# PC 결제창에서 비밀번호 키패드로 끝내는 결제 — 폰 승인으로 보내지 않는다(모바일 결제는 안정화 전까지 쓰지 않음, 사용자).
# 네이버페이도 PC 결제창(pay.naver.com 비밀번호 키패드, 앱이 글자 인식으로 누름)으로 간다 — 폰 승인 도구로 보내면
# 휴대폰 네이버 앱 경로라 폰이 없어 시간 초과로 끊겼다(실기 2026-09-25 ABC 반스)
PC_PAY_PROVIDERS = frozenset({'payco', 'naverpay'})

# 결제창 로그인 화면에서 앱 login 뒤 결제창이 다시 그려질 때까지 기다리는 시간(ms)
POPUP_LOGIN_SETTLE_MS = 5000
POPUP_LOGIN_SETTLE_TRIES = 4
# 네이버 비밀번호 뒤 결제창·주문 완료 화면을 기다리는 횟수(PAY_POPUP_WAIT_MS 간격)
NAVER_AFTER_PASSWORD_TRIES = 8


# 상품명에서 대조에 쓰지 않는 흔한 말(브랜드·계절·분류) — 이것만 겹쳐서는 같은 상품이라고 보지 않는다
_GENERIC_WORDS = frozenset(
    [
        '매장정품',
        '정품',
        '봄신발',
        '가을신발',
        '여름신발',
        '겨울신발',
        '신발',
        '운동화',
        '스니커즈',
        '스니커',
        '남성',
        '여성',
        '남녀공용',
        '공용',
        '커플',
        '키즈',
        '아동',
        '나이키',
        '아디다스',
        '뉴발란스',
        '푸마',
        '반스',
        '컨버스',
        '리복',
        '아식스',
        '휠라',
        '스케쳐스',
        '크록스',
        '머렐',
        '노스페이스',
        'NIKE',
        'ADIDAS',
        'PUMA',
        'VANS',
        'CONVERSE',
        'REEBOK',
        'ASICS',
        'FILA',
        'SKECHERS',
        'CROCS',
        'MERRELL',
        '캐주얼화',
        '스포츠화',
        '조깅화',
        '러닝화',
        '슬리퍼',
        '샌들',
        '모자',
        '가방',
        '티셔츠',
        '의류',
        '블랙',
        '화이트',
        '그레이',
        '네이비',
        'BLACK',
        'WHITE',
        'GREY',
        'GRAY',
        'NAVY',
    ]
)


# 마켓 상품명과 사이트 상품명이 같은 물건을 다른 말로 부른다(실기 2026-11-08 롯데온 마켓 '조끼' ↔ 주문서 '베스트')
_NAME_SYNONYMS: dict[str, tuple[str, ...]] = {
    '조끼': ('베스트', 'vest'),
    '베스트': ('조끼', 'vest'),
}


def _name_words(product_name: str) -> list[str]:
    """상품명 고유 단어 — 한글 2자 이상 또는 영숫자 4자 이상, 흔한 말·순수 숫자 제외."""
    out = []
    for w in re.split(r'[\s/()\[\],·_:-]+', product_name):
        if (
            w.isdigit()
            or w in _GENERIC_WORDS
            or w.upper() in _GENERIC_WORDS
            or w.startswith('옵션')
        ):
            continue
        if (re.search(r'[가-힣]', w) and len(w) >= 2) or len(w) >= 4:
            out.append(w)
    return out


def _sizes(option: str | None, selected: str) -> list[str]:
    return re.findall(r'(?<![\d.])(\d{2,3}(?:\.5)?)(?![\d.])', f'{option or ""} {selected}')


def _shoe_mm(text: str | None) -> set[int]:
    """글자 속 신발 mm 사이즈(220~329 중 5 의 배수). 가격('127,250')은 먼저 뺀다."""
    plain = re.sub(r'\d{1,3}(?:,\d{3})+', ' ', text or '')
    return {
        int(n)
        for n in re.findall(r'(?<![\d.])(2[2-9]\d|3[0-2]\d)(?![\d.])', plain)
        if int(n) % 5 == 0
    }


def order_form_keys(product_name: str, option: str | None, selected: str = '') -> bool:
    """대조할 근거(고유 단어·사이즈)가 있는가."""
    return bool(_name_words(product_name) or _sizes(option, selected))


def _found_ratio(words: list[str], hay: str) -> tuple[int, int]:
    """고유 단어 중 hay 에 든 개수와 전체 개수(대소문자 무시)."""
    low = hay.lower()
    return sum(1 for w in words if w.lower() in low), len(words)


def _mostly_found(words: list[str], hay: str) -> bool:
    """고유 단어의 절반 이상(올림)이 hay 에 있는가. 한글·영문 단어를 따로 세어 한쪽이라도 넘으면 된다.

    사이트 상품명은 한글·영문을 같이 쓰고(예: '데이즈 런 키즈 DAZE RUN KD') 주문서는 한쪽만 보여 주기도 해서
    (ABC 주문서: '휠라 DAZE RUN KD') 문자 종류별로 본다.
    """
    groups = (
        [w for w in words if re.search(r'[가-힣]', w)],
        [w for w in words if not re.search(r'[가-힣]', w)],
    )
    for g in groups:
        hit, total = _found_ratio(g, hay)
        if total and hit * 2 >= total:
            return True
    return False


def _has_number(text: str, number: str) -> bool:
    return bool(re.search(rf'(?<!\d){re.escape(number)}(?!\d)', text))


def order_form_mismatch(
    page: str,
    product_name: str,
    option: str | None,
    selected: str = '',
    *,
    site_name: str = '',
    product_no: str = '',
    trust_site: bool = False,
) -> str | None:
    """주문서 글자에 이 주문의 옵션·상품이 맞는가. 다르면 그 사유, 같으면 None(순수 함수).

    - 옵션: 주문 옵션(또는 구매가 고른 selected)에 든 숫자 사이즈 하나라도 주문서에 있어야 한다(숫자가 없으면 건너뜀)
    - 상품: 아래 중 하나면 같은 상품이다
      1) 상품번호(product_no, 6자리 이상)가 주문서 글자·탭 주소(get_page 의 URL 줄)에 있다
      2) 주문 상품명의 고유 단어(흔한 말·순수 숫자 제외) 하나라도 주문서에 있다(고유 단어가 없으면 건너뜀)
      3) 구매가 산 사이트 상품 페이지에서 읽은 상품명(site_name)이 주문 상품명과 같은 상품이고(주문 고유 단어 절반 이상이
         site_name 에 있다) 주문서에 site_name 고유 단어가 절반 이상(한글·영문 따로) 있다 — 주문서가 영문명만 보이고
         모델코드를 안 보이는 사이트(ABC: 삼바 '우먼스 에어 맥스 인비고' ↔ 주문서 'WMNS NIKE AIR MAX INVIGOR')
    진짜 다른 상품(2026-09-26: 나이키 코르테즈 주문에 아디다스 아디스타 주문서)은 어느 쪽도 맞지 않아 막힌다.
    """
    # 슈마커의 같은 상품 표기: 판매 주문 '스트리트톡' ↔ 지정 상품 '스트릿톡'(JR4700).
    product_name = product_name.replace('스트리트톡', '스트릿톡')
    site_name = site_name.replace('스트리트톡', '스트릿톡')
    text = re.sub(r'\s+', ' ', page or '').replace('스트리트톡', '스트릿톡')
    # 범위 사이즈 주문(S-M)은 사이트가 'SM' 으로 붙여 적는다 — 다른 범위(ML)면 막고, 같으면 'S-M' 으로 펴서 대조한다
    if size_range_conflict(option, selected):
        return f'옵션 사이즈 [{option}] 주문인데 주문서엔 {selected.strip()} 이 담겼다'
    selected = join_size_range(option, selected)
    text = join_size_range(option, text)
    low = text.lower()
    if color_code_conflict(option, selected):
        return '주문 옵션과 선택된 색상 코드가 다르다 — 결제하지 않음'
    # 주문 옵션 색(BLACK)과 주문서에 담긴 옵션 색(CRE(CREAM))이 둘 다 있고 안 겹치면 다른 색이다 — 결제하지 않음
    # (실기 2026-11-23 6276 노스페이스 토트 'BLACK ONE' 주문에 'CRE(CREAM) ONE' 이 담겨 결제·사무실 도착)
    if cross_color_conflict(option, selected):
        return '주문 옵션 색과 주문서에 담긴 색이 다르다 — 결제하지 않음'
    # 주문 옵션의 색 코드(라코스테 'SKB/초콜릿향 3')가 주문서에 없고 주문서엔 다른 색 코드('XFJ(크림)')가 보이면 다른 색이다.
    # 색·사이즈 2단 선택에서 사이즈만 골라 첫 색으로 결제했다(실기 2026-11-15 롯데온 21315226309723299)
    # 'ONE'(원사이즈)·'XXL' 같은 사이즈 글자는 색 코드가 아니다 — 'BLACK ONE' 의 ONE 이 색 코드로 잡혀 이 검사를 건너뛰고 통과했다
    order_codes = [
        c
        for c in re.findall(r'(?<![A-Za-z0-9])([A-Z]{3})(?=/|\s|$)', option or '')
        if c not in {'ONE', 'XXL', 'XXS', 'ALL', 'FRE'}
    ]
    sheet_codes = set(re.findall(r'(?<![A-Za-z0-9])([A-Z]{3})\(', text))
    if (
        order_codes
        and sheet_codes
        and not any(
            c in sheet_codes or re.search(rf'(?<![A-Z]){c}(?![A-Z])', text) for c in order_codes
        )
    ):
        return f'주문 색 코드 {order_codes} 대신 주문서엔 {sorted(sheet_codes)} 가 담겼다 — 결제하지 않음'
    # 주문서에 '사이즈 : AS' 처럼 담긴 사이즈 줄이 있으면, 주문 옵션 끝 조각(A3XL)과 정확히 같아야 한다
    # (실기 2026-11-22 SSG 선물 아디다스 '블랙 / A3XL' 주문인데 AS 가 담겨 결제됐다 — 'A' 붙은 사이즈를 아래 글자 대조가 몰랐다)
    chosen_line = re.search(r'사이즈\s*:\s*([A-Za-z0-9()./]+)', text)
    ordered_tail = [t for t in re.split(r'[\s/,·]+', (option or '').strip()) if t][-1:]
    if chosen_line and ordered_tail:
        tail = ordered_tail[0].upper()
        chosen_size = chosen_line.group(1).upper()
        size_pat = r'[AJ]?(?:\d?X{0,3}[SML]|XS|XL|\d?XL)'
        if (
            re.fullmatch(size_pat, tail)
            and re.fullmatch(size_pat, chosen_size)
            and tail != chosen_size
        ):
            return f'옵션 사이즈 [{tail}] 주문인데 주문서엔 [{chosen_size}] 이 담겼다'
    # 신발 mm 사이즈(220~329, 5 단위) — 주문 옵션과 주문서에 담긴 옵션의 mm 가 다르면 결제하지 않는다
    # (실기 2026-11-22 롯데온 노스페이스 270 주문인데 260 이 담겨 결제됐다 — 품번 'NS94R72L' 속 숫자가 주문서에 있어 아래 대조를 통과했다)
    ordered_mm = _shoe_mm(option)
    chosen_mm = _shoe_mm(selected)
    if ordered_mm and chosen_mm and not (ordered_mm & chosen_mm):
        return f'옵션 신발 사이즈 {sorted(ordered_mm)} 주문인데 주문서엔 {sorted(chosen_mm)} 이 담겼다'
    sizes = _sizes(option, selected)
    if sizes and not any(re.search(rf'(?<![\d.]){re.escape(x)}(?![\d.])', text) for x in sizes):
        return f'옵션 {sorted(set(sizes))} 이 주문서에 없다'
    # 글자 사이즈(S·M·L…) — 구매가 고른 옵션(selected)의 사이즈 글자가 주문과 다르면 결제하지 않는다
    # (실기 2026-10-18 무신사 지오다노 2건: 주문 M 인데 S 로 담겨 결제됐다 — 숫자 사이즈만 대조해 통과했다)
    ordered_letters = size_letters(option or '')
    # 주문 옵션에 진짜 사이즈 글자와 FREE·ONE 이 같이 있으면(무신사 'XL_105 FREE 품번') FREE·ONE 은 품번 쪽 글자라 뺀다
    # (실기 2026-10-24 무신사 3060: 주문서 XL 이 맞는데 ['FREE','XL'] 주문이라며 결제를 막았다)
    if len(ordered_letters) > 1:
        ordered_letters = ordered_letters - {'FREE', 'ONE'} or ordered_letters
    # 노스페이스 여성 표기 '085(WS)'·'090(WM)' 의 W 는 여성(Women) 표시다 — WS 는 S
    # (실기 2026-11-15 롯데온 21315226315593299 '핑크 S' ↔ '085(WS)' 가 'FREE·L·M 만 보인다'로 멈췄다)
    chosen_letters = size_letters(re.sub(r'(?<=\()W(?=(?:XS|S|M|L|XL|XXL)\))', '', selected or ''))
    # 선택 글자에 상품명 속 글자(예: 'M Logo' 의 M)가 섞여 들어온 경우 — 주문 사이즈가 그 안에 있으면 상품명 글자는 뺀다
    # (실기 2026-10-21 무신사 지프 맨투맨: 주문 S, 상품명 'M Logo' → ['M','S'] 로 읽혀 멈췄다)
    if ordered_letters and ordered_letters < chosen_letters:
        chosen_letters = chosen_letters - (size_letters(product_name or '') - ordered_letters)
    # 주문이 숫자 사이즈 + FREE 뿐이면(양말 '260MM FREE') FREE 는 사이즈 글자가 아니다 — 숫자 사이즈는 위에서 이미 맞췄다.
    # 사이트가 '260MM(L)' 처럼 글자를 덧붙여도 같은 옵션이다(실기 2026-11-05 롯데온 노스페이스 양말 4250)
    # 주문서 쪽에만 FREE 가 덧붙은 경우 — 선택 상자가 둘(사이즈 + FREE 하나뿐인 둘째 상자)인 상품이다
    # (실기 2026-11-16 무신사 아이더 20261113101933879:001 '02(XS)' 주문 ↔ 주문서 '02(XS) · FREE' 가 ['FREE','XS'] 로 막혔다)
    if len(chosen_letters) > 1 and ordered_letters and not (ordered_letters & {'FREE', 'ONE'}):
        chosen_letters = chosen_letters - {'FREE', 'ONE'} or chosen_letters
    numeric_free = bool(sizes) and ordered_letters <= {'FREE', 'ONE'}
    if (
        ordered_letters
        and chosen_letters
        and ordered_letters != chosen_letters
        and not numeric_free
    ):
        return f'옵션 사이즈 {sorted(ordered_letters)} 주문인데 주문서엔 {sorted(chosen_letters)} 이 담겼다'
    # 구매가 글자 사이즈를 한국 숫자 사이즈로 골랐다(나이키 여성 S → '085') — 글자↔숫자 표로 맞는지 본다.
    # 주문서 화면 전체 글자(검색어·L.POINT 등)에서 S·M·L 을 줍는 아래 대조는 이 경우 엉뚱한 글자로 막는다
    # (실기 2026-11-14 롯데온 나이키 맨투맨 S→085·XS→080 이 'FREE·L·M 만 보인다'로 멈췄다)
    # 고른 옵션 글자에 가격·재고가 붙어 온다('090 41,480 7개 남음') — 맨 앞 숫자 사이즈만 본다
    # (실기 2026-11-15 롯데온 나이키 남성 팬츠 XL→090 이 'FREE·L·M 만 보인다'로 멈췄다)
    # 주문서에서 되읽은 값은 '상품명 … CZ8831-010 080' 처럼 상품명 뒤에 사이즈가 붙는다 — 끝의 숫자 사이즈를 본다
    picked_num = re.search(
        r'(?<![\w-])0?(\d{2,3})(?:\s+[\d,]+\s*(?:원)?(?:\s.*)?)?\s*$', selected or ''
    )
    if ordered_letters and not chosen_letters and picked_num:
        num = int(picked_num.group(1))
        # 주문 옵션에 그 숫자 사이즈가 직접 적혀 있으면('M · KR 70' ↔ '070') 표보다 주문 글자가 우선이다
        # (실기 2026-11-14 롯데온 나이키 여성 요가 팬츠 21315225767713299: 허리 치수 70 을 M 표로 막았다)
        order_nums = {int(n) for n in re.findall(r'(?<![\d.])0?(\d{2,3})(?![\d.])', option or '')}
        allowed = set(order_nums)
        # 나이키는 상품 사이즈표가 정해져 있다 — 그 표의 한 값만 허용한다(넓은 표로는 080 이 M 으로 통과했다:
        # 실기 2026-11-15 롯데온 21315225766753299 여성 M(085)인데 주문서 080 으로 결제됨)
        from samba_agent.agents.buyer import nike_size_table

        table = nike_size_table(product_name)
        if table is not None and not order_nums:
            allowed = {int(table[letter]) for letter in ordered_letters if letter in table}
        else:
            for letter in ordered_letters:
                allowed |= _LETTER_KR_SIZES.get(letter, set())
        if num not in allowed:
            return f'옵션 사이즈 {sorted(ordered_letters)} 주문인데 주문서엔 {selected.strip()} 이 담겼다'
    elif (
        ordered_letters
        and not chosen_letters
        and not (ordered_letters <= {'FREE', 'ONE'})
        # 고른 옵션의 세 자리 코드가 주문 옵션에 그대로 있으면('006(110)' ↔ 주문 '… 006/XL') 같은 사이즈다
        # (실기 2026-11-15 롯데온 라코스테 21315226153063299 가 'FREE·L·M 만 보인다'로 멈췄다)
        and not (
            (code := re.search(r'(?<![\w-])(\d{3})\(', selected or ''))
            and re.search(rf'(?<!\d){code.group(1)}(?!\d)', option or '')
        )
    ):
        # 구매가 담긴 옵션을 못 넘긴 경우 — 주문서 화면에 사이즈 글자가 보이는데 주문 사이즈 글자가 하나도 없으면 다른 사이즈다
        page_letters = size_letters(text)
        if page_letters and not (ordered_letters & page_letters):
            return f'옵션 사이즈 {sorted(ordered_letters)} 주문인데 주문서엔 {sorted(page_letters)} 만 보인다'
    # 품번 대조 — 주문 상품명의 모델코드(NN2PS07J)와 주문서의 모델코드(NN2PR80B_CRE)가 앞 네 글자(같은 브랜드 라인)는
    # 같은데 코드 자체가 다르면 다른 상품이다. 이름 단어 하나('토트')만 겹쳐도 같은 상품으로 통과해, 삼바에 잘못 연결된
    # 다른 상품(크림 어반 패딩 토트)을 'BLACK 린덴 토트백' 주문으로 샀다(실기 2026-11-23 6276, 사용자 "블랙인데 왜 크림")
    base_for_code = re.sub(r'\[[^\]]*\]', ' ', product_name or '')
    order_models = {
        m.upper() for m in re.findall(r'(?<![A-Za-z0-9])([A-Za-z]{2,4}\d[A-Za-z0-9]{4,})(?![A-Za-z0-9])', base_for_code)
    }
    sheet_models = {
        m.upper() for m in re.findall(r'(?<![A-Za-z0-9])([A-Za-z]{2,4}\d[A-Za-z0-9]{4,})', text)
    }
    if order_models and sheet_models and not (order_models & sheet_models):
        near = [(o, s) for o in order_models for s in sheet_models if o[:4] == s[:4] and o != s]
        if near and not any(o in text.upper() for o in order_models):
            return f'상품 품번 {sorted(order_models)} 주문인데 주문서엔 {sorted(sheet_models)} 가 담겼다 — 결제하지 않음'
    pno = re.sub(r'\D', '', product_no or '')
    if len(pno) >= 6 and _has_number(text, pno):
        return None
    words = _name_words(product_name)
    if not words or any(
        w.lower() in low or any(x in low for x in _NAME_SYNONYMS.get(w, ())) for w in words
    ):
        return None
    site_words = _name_words(site_name)
    # 주문 단어가 사이트 단어를 품은 경우('리틀에샤페' ⊃ '에샤페')도 사이트 상품명에 있는 것으로 본다
    # (실기 2026-12-21 ABC 휠라 20261221003249:1: 마켓 '리틀에샤페' ↔ 사이트 '에샤페 토들러 ECHAPPE', 주문서는 영문만 보임)
    covered = [
        w for w in words if any(len(s) >= 3 and s.lower() in w.lower() for s in site_words)
    ]
    if (
        site_words
        and _mostly_found(words, f'{site_name} {" ".join(covered)}')
        and _mostly_found(site_words, text)
    ):
        return None
    # 4) 사이트 상품명의 모델 토큰(기호 뺀 영숫자 5자 이상, 예: 'P-6000' → 'p6000')이 주문서 글자에 있다 —
    #    ABC 주문서는 스타일코드 없이 'NIKE P-6000' 만 보인다(실기 2026-09-28 B07648: CN0149 로 못 맞춰 결제 안 됨)
    compact_text = re.sub(r'[^0-9a-z가-힣]', '', low)
    compact_name = re.sub(r'[^0-9a-z가-힣]', '', product_name.lower())
    # 띄어쓰기만 다른 고유 단어(주문 '트래퍼햇' ↔ 주문서 '트래퍼 햇') — 세 자 이상 단어가 공백 없는 주문서에 있다
    # (실기 2026-09-30 롯데온 포이즌: 색상·상품 모두 맞는데 상품명 단어 대조로 결제를 막았다)
    if any(len(w) >= 3 and re.sub(r'[^0-9a-z가-힣]', '', w.lower()) in compact_text for w in words):
        return None
    # 마켓 상품명의 모델 코드는 앞에 숫자(사이즈·색 코드 '1200')가 붙기도 한다 — 숫자 접두를 뗀 코드(영문 섞인 8자 이상)가
    # 주문서에 있으면 같은 상품이다(실기 2026-10-21 무신사 휠라 키즈 '1200FK261CD01X042100' ↔ 주문서 'FK261CD01X042100':
    # 마켓명 '다이아나핑'(티니핑 오타)이라 단어로 못 맞춰 결제가 두 번 막혔다)
    for tok in re.split(r'\s+', product_name.lower()):
        core = re.sub(r'^\d+', '', re.sub(r'[^0-9a-z]', '', tok))
        if (
            len(core) >= 8
            and re.search(r'[a-z]', core)
            and re.search(r'\d', core)
            and core in compact_text
        ):
            return None
    site_tokens = [
        re.sub(r'[^0-9a-z가-힣]', '', tok)
        for tok in re.split(r'\s+', (site_name or '').lower())
        if tok.upper() not in _GENERIC_WORDS and tok not in _GENERIC_WORDS
    ]
    for c in site_tokens:
        if len(c) >= 5 and not c.isdigit() and c in compact_name and c in compact_text:
            return None
    # 5) 구매가 상품번호로 확인한 상품 페이지에서 만든 주문서(trust_site)면 — 주문서에 사이트 상품명 토큰(3자 이상,
    #    흔한 말 제외)이 대부분 있으면 같은 상품이다. 삼바 상품명은 한글 설명('통기성 커플샌들 빅 로우'), ABC 주문서는
    #    영문명('BIG NIKE LOW')뿐이라 단어로는 못 맞춘다(실기 2026-09-28 B15960)
    if trust_site:
        # 한글은 두 글자도 고유 단어다('반팔') — 영문은 세 글자부터(실기 2026-11-15 무신사 21315226263283299
        # 'THE NORTH FACE NT7US00A 메라피크 반팔 티' 주문서인데 반팔을 빼 2/5 로 막았다)
        toks = [
            c
            for c in site_tokens
            if not c.isdigit() and (len(c) >= 3 or (len(c) >= 2 and re.search(r'[가-힣]', c)))
        ]
        if toks and sum(1 for c in toks if c in compact_text) >= max(1, (len(toks) + 1) // 2):
            return None
    # 6) 삼바 상품명의 영문·숫자 낱말(모델명 'ZX 500 RS')이 두 개 이상이고 모두 주문서에 따로 보이면 같은 상품이다 — 한글
    #    수식어('오리지널스')만 사이트 이름에 빠졌다(실기 2026-11-12 롯데온 21315225181143299 '아디다스 오리지널스 ZX 500 …
    #    RS' ↔ 주문서 '아디다스 ZX 500 RS KJ2598')
    # 주문 이름 뒤에 붙은 옵션 괄호('[EU 블랙/화이트 EU 42 · KR 265]')·옵션 글자는 모델명이 아니다 — 빼고 본다
    opt_toks = set(re.findall(r'[a-z0-9]+', f'{option or ""} {selected or ""}'.lower()))
    base_name = re.sub(r'\[[^\]]*\]', ' ', product_name.lower())
    latin = [t for t in re.findall(r'[a-z0-9]+', base_name) if len(t) >= 2 and t not in opt_toks]
    if len(latin) >= 2 and all(
        re.search(rf'(?<![a-z0-9]){re.escape(t)}(?![a-z0-9])', low) for t in latin
    ):
        return None
    return f'상품명 단어 {words[:6]} 가 주문서에 없다' + (
        f'(사이트 상품명 {site_words[:6]} 로도 못 맞춤)' if site_words else ''
    )


# 도착예정일 — '10/03(토) 도착'·'10.03(토) 도착 예정'·'10월 3일(토) 도착'. 3일을 넘으면 메모에 남긴다(사용자 2026-09-30)
ARRIVAL_MEMO_DAYS = 3
_ARRIVAL_RE = re.compile(
    r'(\d{1,2})\s*(?:[./]|월\s*)\s*(\d{1,2})\s*일?\s*\(?([월화수목금토일])?\)?\s*(?:까지\s*|이내\s*)?(?:도착|배송\s*완료)'
)


def arrival_eta(page: str, today: date) -> tuple[date, int] | None:
    """주문서 글자에서 도착예정일과 오늘부터 며칠 뒤인지. 여럿이면 가장 늦은 날, 못 읽으면 None."""
    found: list[date] = []
    for m in _ARRIVAL_RE.finditer(re.sub(r'\s+', ' ', page or '')):
        month, day = int(m.group(1)), int(m.group(2))
        try:
            d = date(today.year, month, day)
        except ValueError:
            continue
        if d < today - timedelta(days=30):
            d = date(today.year + 1, month, day)  # 연말에 본 1월 날짜
        if today <= d <= today + timedelta(days=60):
            found.append(d)
    if not found:
        return None
    d = max(found)
    return d, (d - today).days


def arrival_memo(page: str, today: date) -> str | None:
    """도착예정일이 3일을 넘으면 메모 한 줄, 아니면 None."""
    eta = arrival_eta(page, today)
    if eta is None or eta[1] <= ARRIVAL_MEMO_DAYS:
        return None
    d, days = eta
    wd = '월화수목금토일'[d.weekday()]
    return f'[도착예정] {d.month:02d}/{d.day:02d}({wd}) — 결제일 기준 {days}일'


def is_cross_buy(a: Assignment) -> bool:
    """교차 비교로 주문 소싱처가 아닌 사이트에서 샀는가."""
    bought = a.handoff.get('buy_source')
    if not bought:
        return False
    src = default_sources()
    return src.normalize(str(bought)) != src.normalize(str(a.order.source or ''))


def expect_name(a: Assignment) -> str:
    """주문서 대조에 쓸 상품명. 교차 구매면 산 사이트 상품명(스냅샷 product_name), 아니면 삼바웨이브 sku."""
    if is_cross_buy(a) and a.handoff.get('product_name'):
        return str(a.handoff.get('product_name'))
    return a.order.sku or ''


# 카드 직접 결제(H몰 롯데카드) — 결제하기 뒤 뜨는 카드사 결제창(KSNET 안심클릭 kspay.ksnet.to → 롯데카드 앱카드·간편결제·
# 일반결제)은 에이전트가 누르지 않는다. 사람이 폰(카드사 앱)으로 승인하는 동안 주문 완료를 기다린다(사용자 2026-09-27:
# 모르면 사람 승인 경로). 기다리는 총 시간 = 횟수 × 간격(약 3분)
DIRECT_CARD_WAIT_TRIES = 36
DIRECT_CARD_POLL_MS = 5000
# 주문 완료 화면 글자(카드 직접 결제 대기 중 확인) — 결제 성공 문구와 같다(주문서 글자에는 없다)
_DIRECT_CARD_DONE = PAY_SUCCESS_MARKERS


def direct_card_of(a: Assignment) -> str | None:
    """이 결제가 소싱처 direct_card(주문서 '카드' 탭 직접 결제)면 카드사 이름, 아니면 None."""
    src = default_sources().by_id(str(a.handoff.get('buy_source') or a.order.source or ''))
    card = str(a.options.get('card') or a.handoff.get('card') or '').strip()
    if src is None or not src.direct_card or card not in DIRECT_CARD_METHODS:
        return None
    return str(a.handoff.get('card_issuer') or src.direct_card)


def web_pay_provider(card: str) -> str | None:
    """웹 결제 비밀번호의 제공자 — 무신사페이는 musinsapay, 페이코는 payco, 사이트 머니(무신사머니·SSG PAY…)는 site, 모르면 None."""
    if '무신사페이' in card or 'musinsapay' in card.lower():
        return 'musinsapay'
    if '페이코' in card or 'payco' in card.lower():
        return 'payco'
    if '네이버' in card or 'naver' in card.lower():
        return 'naver'
    # 슈마커 '간편결제'(슈마커PAY)는 사이트 결제 비밀번호다(키마스터 site 항목, 실기 2026-09-26)
    # 렉스몬드페이 = 렉스몬드 등록 카드 + 사이트 결제 비밀번호(키마스터 site 항목, 사용자 2026-12-16)
    if any(
        k in card
        for k in ('머니', 'SSG PAY', 'L.pay', '충전결제', '스마일', '간편결제', '렉스몬드페이', '렉스몬드 페이')
    ):
        return 'site'
    return None


def _host_of(url: str) -> str:
    try:
        return (urlparse(url).hostname or '').lower()
    except ValueError:
        return ''


def _profile_label(account: str) -> str:
    """사람에게 보여 줄 프로필 이름 = 브릿지가 실제로 여는 프로필 이름(profiles.profile_of).

    브릿지(client.call)는 이메일형 계정('edelvise06@naver.com')도 아이디 프로필(ws1-edelvise06)로 연다
    (한 계정 = 프로필 하나, 이메일형 폴더 ws1-<아이디>@<도메인> 은 12-12 삭제). 그런데 이 라벨만
    '아이디 @도메인' 으로 남아 사장님께 '프로필 edelvise06 @naver.com 에서 인증' 이라고 지워진 이메일형
    프로필을 가리켰다(실기 2026-12-12 29CM K2 집업 3487309886 — 사장님 "그 프로필 다 지우라고 했잖아").
    아이디는 가리개에 안 걸린다."""
    return profile_of(account)


def _pay_host_provider(url: str) -> str | None:
    """결제창 URL 의 호스트가 폰 결제 앱(토스·페이코·카카오·네이버)이면 그 이름, 아니면 None(웹 결제창)."""
    host = _host_of(url)
    for pattern, provider in PAY_HOST_PROVIDERS:
        if pattern.search(host):
            return provider
    return None


# run_script checkout_enter_* 직후 결제창(팝업)이 아직 하나도 없을 때 한 번 더 보기 전 기다리는
# 시간(ms) — 사이트가 팝업을 띄우는 타이밍과 어긋나 곧장 웹 결제 경로로 새지 않게 한다(리뷰 지적 — Minor 4)
PAY_POPUP_WAIT_MS = 2000
# 결제창 '결제하기' 버튼이 뜰 때까지 다시 보는 횟수·간격(중간 bridge 페이지를 지나는 시간)
PAY_BUTTON_POLL_TRIES = 12
PAY_BUTTON_POLL_WAIT_MS = 700

# list_tabs 응답에서 팝업 kind 만 그물망으로 건질 때 쓰는 보조 정규식.
# 정상 응답은 JSON 배열(id·kind·title·url·…)이지만, 형식이 바뀌어도 최소한
# "kind":"popup" 옆의 url 값은 이걸로 건진다(문자열 형식 대비)
POPUP_URL_FALLBACK_RE = re.compile(r'"kind"\s*:\s*"popup"[^{}]*?"url"\s*:\s*"([^"]*)"')

# 소싱처별 "결제창 진입" 저장 스크립트 이름은 소싱처 표(sources.yaml)가 준다 —
# checkout_enter_<key>(29CM 만 checkout_enter_29cm 으로 표에 적어 둔 예외).
# 표에 없는 소싱처는 기본 checkout_enter 로 진입한다
DEFAULT_CHECKOUT_SCRIPT = 'checkout_enter'


def checkout_script_for(source: str) -> str:
    """소싱처(한글 이름·id 어느 쪽이든) → 결제창 진입 스크립트 이름."""
    found = default_sources().by_id(source)
    return found.checkout_script_name if found else DEFAULT_CHECKOUT_SCRIPT


# dry_run 이면 결제 에이전트가 절대 부르지 않는 부수효과 도구(허용 목록에 있어도 막는다).
# 코드 흐름상 dry_run 은 결제창 진입 뒤 곧바로 끝나 이 도구들을 호출하지 않지만, buyer.py 처럼
# tool() 에서도 한 번 더 막아 이중으로 지킨다(불변조건)
DRY_RUN_BLOCKED_TOOLS = frozenset({'fill_secret', 'phone_approve_payment'})

# 사업자등록번호의 가명 열쇠 — 실제 값은 local-aliases.json 의 같은 열쇠에 'biz:<번호>' 로 둔다
BIZ_NO_ALIAS = 'biz:0000000000'

# 결제 직전 재조회에서 '아직 미처리' 로 보는 삼바웨이브 상태(플레이북 §5-1)
WAVE_PENDING_STATUS = 'pending'

# 결제 성공 화면에서 소싱처 주문번호를 뽑는 표현 — 기록·검증이 이 값으로 대조한다(리뷰 지적 — I2)
SOURCE_ORDER_NO_RE = re.compile(r'주문\s?번호[^0-9A-Za-z]{0,4}([A-Za-z0-9][A-Za-z0-9-]{4,31})')


# 결제 앱 안에서 고를 카드의 검색어(플레이북 §0) — 카드사 이름 조각 → phone_approve_payment 의 card 값
CARD_APP_CODES: tuple[tuple[tuple[str, ...], str], ...] = (
    (('현대',), '현대'),
    (('KB', '국민'), 'Smart'),
    (('롯데',), 'LOCA'),
    (('신한',), '11번가'),
    (('농협', 'NH'), 'zgm'),
)


def card_app_code(issuer: object) -> str | None:
    """카드사 이름('농협카드') → 결제 앱 검색어('zgm'). 표에 없으면 이름 그대로, 비어 있으면 None"""
    text = str(issuer or '').strip()
    if not text:
        return None
    for names, code in CARD_APP_CODES:
        if any(n in text for n in names):
            return code
    return text


def _pay_provider(*candidates: object) -> str | None:
    """결제수단 이름에서 폰 결제 앱을 고른다. 못 고르면 None — 결제하지 않는다."""
    for candidate in candidates:
        text = str(candidate or '').lower()
        if not text:
            continue
        for provider, keywords in PAY_PROVIDER_KEYWORDS:
            if any(k in text for k in keywords):
                return provider
    return None


def _popups_and_active_tabs(list_tabs_output: str) -> tuple[list[dict[str, object]], set[str]]:
    """list_tabs 출력(list_tabs, src/main/agent/tools.ts)에서 팝업 창 목록과 활성 탭 id 집합을
    뽑는다. 결제창은 kind가 popup 인 창이다(주소 검색창 등 다른 팝업도 섞일 수 있어 호스트로
    다시 거른다). 팝업이 여럿일 때 우선순위를 매기려면 openerId(팝업을 연 탭)와 active(그 탭이
    지금 활성 탭인지)가 있어야 하므로, 정상 JSON 응답에서만 그 값을 함께 돌려준다 — 형식이 바뀌어
    문자열만 훑는 예비 경로에서는 URL만 남고 우선순위 정보는 없다."""
    try:
        targets = json.loads(list_tabs_output)
    except (json.JSONDecodeError, TypeError):
        targets = None
    if isinstance(targets, list):
        popups = [
            t for t in targets if isinstance(t, dict) and t.get('kind') == 'popup' and t.get('url')
        ]
        active_tab_ids = {
            str(t['id'])
            for t in targets
            if isinstance(t, dict)
            and t.get('kind') == 'tab'
            and t.get('active') is True
            and t.get('id')
        }
        return popups, active_tab_ids
    fallback = [
        {'url': m.group(1)} for m in POPUP_URL_FALLBACK_RE.finditer(list_tabs_output) if m.group(1)
    ]
    return fallback, set()


_ORDER_FORM_URL_RE = re.compile(
    r'order/order-form|order/checkout|order/orderform|pay\.ssg\.com/order|fashionplus\.co\.kr/order/\d+|hmall\.com/mo/oda/order'
)


def single_order_tab(
    list_tabs_output: str, profile: str | None = None, host: str | None = None
) -> str | None:
    """list_tabs 출력에서 주문서(checkout) 주소의 일반 탭이 정확히 하나면 그 id. 없거나 여럿이면 None.

    여럿이면 이 계정 프로필(profile) 탭만 남겨 다시 본다 — 다른 계정·앞 작업 주문서가 열려 있으면
    29CM 결제가 'no tab' 으로 계속 멈췄다(실기 2026-11-11 4988·4994).
    host 를 주면(예: '29cm.co.kr') 그 사이트 주문서 탭만 먼저 남긴다 — 같은 계정의 다른 사이트(무신사) 주문서 잔여 탭이
    이메일형·아이디형 프로필 정규화로 같은 프로필이 되어 둘로 보였다(실기 2026-12-09 29CM 21315236311793299: no tab 반복).
    """
    try:
        targets = json.loads(list_tabs_output)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(targets, list):
        return None
    forms = [
        t
        for t in targets
        if isinstance(t, dict)
        and t.get('kind') == 'tab'
        and t.get('id')
        and _ORDER_FORM_URL_RE.search(str(t.get('url') or ''))
    ]
    if len(forms) > 1 and host:
        on_host = [t for t in forms if host in _host_of(str(t.get('url') or ''))]
        if on_host:
            forms = on_host
    if len(forms) > 1 and profile:
        forms = [t for t in forms if same_profile(t.get('profile'), profile)]
    return str(forms[0]['id']) if len(forms) == 1 else None


def payco_page_host(page: str) -> str | None:
    """get_page 출력의 URL 줄이 페이코 호스트(id.payco.com 등)면 그 호스트, 아니면 None(순수 함수).

    무신사 구매는 주문서 탭 id 를 안 넘겨 활성 탭을 주문서로 읽는다 — 앞 시도의 페이코 인증·오류 탭이 활성이면
    주문서가 아닌 페이코 오류 화면을 상품명 대조해 '주문서가 다르다'로 틀리게 멈췄다(실기 2026-12-08 21315235765213299)."""
    m = re.search(r'^URL:\s*(\S+)', page, re.M)
    if not m:
        return None
    host = _host_of(m.group(1))
    return host if host and re.search(r'(^|\.)payco\.com$', host) else None


def _pay_provider_from_host(url: str) -> str | None:
    """팝업 URL 호스트로 결제 앱을 고른다. 앱의 payProviderOfUrl(tools.ts)과 같은 표를 쓴다."""
    try:
        host = (urlsplit(url).hostname or '').lower()
    except ValueError:
        return None
    if not host:
        return None
    for pattern, provider in PAY_HOST_PROVIDERS:
        if pattern.search(host):
            return provider
    return None


def _element_id(found: str) -> int | None:
    """find_elements 응답에서 첫 요소 번호를 뽑는다. 없으면 None."""
    m = ELEMENT_ID_RE.search(found)
    return int(m.group(1)) if m else None


def _element_id_of(page: str, pattern: str) -> int | None:
    """get_page 요소 목록에서 `[N] <pattern>` 으로 시작하는 첫 줄의 번호. 없으면 None."""
    m = re.search(r'^\[(\d+)\] ' + pattern, page, re.MULTILINE)
    return int(m.group(1)) if m else None


# 카카오페이 카톡결제 탭을 누른 뒤·결제요청을 누른 뒤 기다리는 시간(ms)
KAKAO_TAB_WAIT_MS = 1500
KAKAO_REQUEST_WAIT_MS = 2500
# 토스페이 PC 결제창: 탭을 누른 뒤·생년월일을 채워 알림 대기 화면으로 넘어가기를 기다리는 시간(ms)
TOSS_TAB_WAIT_MS = 1000
TOSS_POPUP_POLL_TRIES = 12
TOSS_PUSH_WAIT_MS = 4000
# 카카오페이 폰 키패드를 앱이 못 읽었을 때(보안 키패드) 사람 입력을 기다리는 응답·횟수·간격 — 약 3분
KAKAO_HUMAN_FALLBACK_WORDS = (
    'layout-incomplete',
    'password-failed',
    'tool timeout',
    'stuck',
    'verify-failed',
)
KAKAO_HUMAN_WAIT_TRIES = 36
# 카카오페이 결제창(팝업)이 카카오 주소로 바뀔 때까지 찾는 횟수(1.5초 간격)
KAKAO_POPUP_TRIES = 12


def _tabs_list(raw: object) -> list[dict[str, object]]:
    """list_tabs 원문을 탭 사전 목록으로(못 읽으면 빈 목록)."""
    try:
        v = json.loads(str(raw or '[]'))
    except ValueError:
        return []
    return [t for t in v if isinstance(t, dict)] if isinstance(v, list) else []


# 사람 승인 요청 횟수 — 2번 요청 뒤에도 안 되면 삼바웨이브 메모 후 멈춘다. 1시간 뒤 큐가 다시 넣는다
# (사용자 규칙 2026-11-04 3번 → 2026-11-28 "최대 2번, 결제 없으면 1시간 후 큐에 다시" — intake KAKAO_REQUEUE_AFTER)
KAKAO_HUMAN_ROUNDS = 2
# 카카오페이 승인 PC 알림은 주문마다 처음 한 번만 띄운다(사용자 2026-12-14 "최초 1회만 — 자리에 없을 때 계속 쌓여만 있다").
# 1시간마다 다시 시도하고 한 번에 2회 요청해 알림이 쌓였다. 알림을 보낸 주문번호를 이 파일에 남겨 재시작 뒤에도 기억한다
KAKAO_TOAST_SENT_FILE = DEFAULT_ROOT / 'kakao_toast_sent.json'
KAKAO_TOAST_KEEP_DAYS = 14


def kakao_toast_first_time(order_no: str, path: Path | None = None, now: datetime | None = None) -> bool:
    """이 주문에 카카오페이 승인 알림을 아직 안 띄웠으면 기록하고 True. 이미 띄웠으면 False.

    파일을 못 읽거나 못 써도 결제 흐름은 막지 않는다 — 읽기 실패면 처음으로 보고 알린다(알림이 빠지는 것보다 낫다).
    """
    key = str(order_no or '').strip()
    if not key:
        return True
    target = path or KAKAO_TOAST_SENT_FILE
    stamp = now or datetime.now(UTC)
    try:
        sent = json.loads(target.read_text(encoding='utf-8'))
        if not isinstance(sent, dict):
            sent = {}
    except (OSError, ValueError):
        sent = {}
    if key in sent:
        return False
    cutoff = stamp - timedelta(days=KAKAO_TOAST_KEEP_DAYS)
    kept: dict[str, str] = {}
    for k, v in sent.items():
        try:
            if datetime.fromisoformat(str(v)) >= cutoff:
                kept[str(k)] = str(v)
        except ValueError:
            continue
    kept[key] = stamp.isoformat()
    try:
        target.write_text(json.dumps(kept, ensure_ascii=False), encoding='utf-8')
    except OSError:
        logging.getLogger(__name__).warning('카카오 알림 기록 실패(무시): %s', target)
    return True

# 카카오페이 사람 승인 요청 시간(KST). 2026-11-04 업무시간(8~18시)만 → 2026-11-05 사용자 "야근 많으니 그냥 요청해" 로 종일
# → 2026-12-20 사용자 "카카오페이 요청은 오전 9시부터 오후 6시 사이에만, 주중에 한해서" (밤·주말 승인 대기로 1건 10분씩 줄이 막혔다)
KAKAO_WORK_HOURS = (9, 18)
# 요청하는 요일(월=0 … 금=4). 토·일은 요청하지 않는다
KAKAO_WORK_WEEKDAYS = frozenset({0, 1, 2, 3, 4})


def kakao_request_allowed(now: datetime | None = None) -> bool:
    """지금(KST) 카카오페이 사람 승인을 요청해도 되는가 — 평일 9~18시만."""
    # 윈도우에는 tz 데이터베이스가 없다(ZoneInfo('Asia/Seoul') 실패 2026-11-04) — KST 는 고정 +9
    kst = timezone(timedelta(hours=9))
    t = (now or datetime.now(kst)).astimezone(kst)
    return t.weekday() in KAKAO_WORK_WEEKDAYS and KAKAO_WORK_HOURS[0] <= t.hour < KAKAO_WORK_HOURS[1]

# 롯데온 L.PAY: 결제하기 뒤 '주문할인혜택을 적용해 보세요!' 덮개 창이 키패드를 가린다(실기 2026-11-08 4570·4585).
# 창이 있으면 할인율 가장 큰 칸(간편결제=롯데카드 우선)을 고르고 '할인혜택 받기'를 누른다. 결제 확정 버튼은 누르지 않는다
LOTTEON_DISCOUNT_OVERLAY_JS = r"""
const T=String((await page.get({})).tree||'');
// 배송지 고를 때 연 '배송지 선택' 창이 닫히지 않고 남아 비밀번호 키패드를 가린다(실기 2026-11-09 4658) — 닫기만 누른다
const bc=T.match(/OVERLAY: "배송지 선택"[^\n]*close ids: \[(\d+)/);
if(bc){await page.click(+bc[1]);await sleep(1200);return 'closed-address';}
if(!/(?:OVERLAY: |dialog )"[^"]*주문할인혜택/.test(T))return 'none';
const P=l=>+(l.match(/(\d+)%/)||[0,0])[1]+(/롯데카드/.test(l)?99:0);
const q=String((await page.get({query:'%'})).tree||'').split(String.fromCharCode(10)).filter(l=>/^\[\d+\] radio "[^"]*\d+%/.test(l)).sort((x,y)=>P(y)-P(x));
if(q.length){const i=parseInt(q[0].slice(1));await page.click(i+1);await sleep(800);await page.click(i);await sleep(1200);}
const g=String((await page.get({query:'할인혜택 받기'})).tree||'').split(String.fromCharCode(10)).filter(l=>/button "[\d,]+원 할인혜택 받기"/.test(l)).map(l=>parseInt(l.slice(1)));
if(g.length){await page.click(g[0]);await sleep(2500);return 'applied';}
return 'no-button';
"""


def _as_won(value: object) -> str:
    """알림·메모용 금액 글자. 모르면 '금액 미확인'."""
    try:
        amount = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return '금액 미확인'
    return f'{amount:,.0f}원' if amount > 0 else '금액 미확인'


KAKAO_HUMAN_WAIT_MS = 5000


def _other_tab_on_host(listed: str, host: str, skip: str, profile: str = '') -> str | None:
    """list_tabs 응답에서 그 호스트·그 프로필의 일반 탭(skip 제외) 하나의 id. 없으면 None.

    폰 승인은 앞 탭의 프로필 이름으로 사이트 계정을 고른다 — 프로필이 다른 탭(기본 프로필)을 앞에 두면
    계정이 여럿인 사이트에서 계정을 못 정해 no-account 로 거절된다(실기 2026-09-30)."""
    try:
        rows = json.loads(listed)
    except ValueError:
        return None
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or str(row.get('id') or '') == skip:
            continue
        if profile and not same_profile(row.get('profile'), profile):
            continue
        if row.get('kind', 'tab') == 'tab' and host in _host_of(str(row.get('url') or '')):
            return str(row['id'])
    return None


def _active_tab_id(listed: str) -> str | None:
    """list_tabs 응답(JSON 배열)에서 활성 탭 id. 형식이 아니면 None."""
    try:
        rows = json.loads(listed)
    except ValueError:
        return None
    if not isinstance(rows, list):
        return None
    for row in rows:
        if isinstance(row, dict) and row.get('active') and row.get('id'):
            return str(row['id'])
    return None


def _amount_krw(value: object) -> int | None:
    """결제 금액(원 단위 양의 정수). 모르거나 0 이하면 None — 앱 스키마가 거절한다."""
    try:
        amount = round(float(value))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return amount if amount > 0 else None


# 주문 완료 주소 속 주문번호(무신사 …/order/result/202609241804480002)
# 29CM 완료 주소의 경로 번호는 주문상세 번호라 쓰지 않고 order_serial(주문번호 ORD…)을 읽는다
RESULT_URL_ORDER_NO_RE = re.compile(
    r'order/(?:result|complete)/([A-Za-z0-9-]{6,32})'
    r'|order/confirmed/[^\s"]*?[?&]order_serial=([A-Za-z0-9-]{6,32})'
    # 롯데온은 결제 뒤 주문 상세(…/claim/orderDetail?odNo=2026111310653999)로 바로 가기도 한다(실기 2026-11-13 20261112055238)
    r'|claim/orderDetail\?odNo=(\d{12,20})'
)


# a-rt.com(ABC마트·그랜드스테이지) 완료·상세 주소의 orderNo. 상세는 지난 주문 화면일 수 있어
# 결제 성공 화면 주소에서만 읽고, 남아 있는 다른 탭에서는 완료 주소만 읽는다
_ART_DONE_URL_RE = re.compile(
    r'^https://(?:abcmart|grandstage)\.a-rt\.com/order/complete\?(?:[^#\s]*&)?orderNo=(\d{8,20})'
)
_ART_DETAIL_URL_RE = re.compile(
    r'^https://(?:abcmart|grandstage)\.a-rt\.com/mypage/order/read-order-detail\?'
    r'(?:[^#\s]*&)?orderNo=(\d{8,20})'
)


def _buy_host(a: Assignment) -> str:
    """이번에 산 소싱처의 호스트(a-rt.com 등). 소싱처 표에 없으면 빈 글자."""
    src = default_sources().by_id(str(a.handoff.get('buy_source') or a.order.source or ''))
    return (src.login_host or '') if src else ''


def _on_host(url: str, host: str) -> bool:
    """주소의 호스트가 host 자신이거나 그 하위 도메인인가(evil-a-rt.com·a-rt.com.evil.com 은 아니다)."""
    found = _host_of(url)
    return bool(host) and (found == host or found.endswith(f'.{host}'))


def _url_order_no(url: str, *patterns: re.Pattern[str]) -> str | None:
    for pattern in (RESULT_URL_ORDER_NO_RE, *patterns):
        m = pattern.search(url)
        if m:
            return next((g for g in m.groups() if g), None)
    return None


def _done_number(url: str) -> str | None:
    """완료·상세 주소 속 주문번호. 없으면 None."""
    return _url_order_no(url, _ART_DONE_URL_RE, _ART_DETAIL_URL_RE)


def _is_done_url(url: str) -> bool:
    """주문 완료·상세 화면의 주소인가."""
    return (
        bool(_PAID_URL_RE.search(url) or ORDER_DONE_URL_RE.search(url))
        or _done_number(url) is not None
    )


def _page_url(page: str) -> str:
    """get_page 출력의 'URL:' 줄 주소. 없으면 빈 글자."""
    head = page.split('PAGE TEXT:', 1)[0].splitlines()
    line = next((ln for ln in head if ln.startswith('URL:')), '')
    return line.removeprefix('URL:').strip()


def _source_order_no(page: str, tabs: str = '', host: str = '', account: str = '') -> str | None:
    """결제 성공 화면(없으면 주문 완료 탭 주소)에서 소싱처 주문번호를 뽑는다. 못 찾으면 None.

    실기: 무신사페이 완료 화면 글자에 '주문번호' 표기가 없어 기록이 멈췄다 — 완료 탭 주소에는 번호가 있다.

    host(산 소싱처)·account(구매 계정)로 확인된 것만 쓴다 — 탭 목록 전체를 훑다가 29CM 완료 탭의 번호를
    ABC 주문에 기입했다(실기 2026-12-16 20261216J36756). 확인된 번호가 없거나 여럿이면 고르지 않는다.
    """
    # 완료 화면 주소의 번호가 가장 확실하다 — 화면 글자의 '주문번호'는 다른 주문(추천·최근 주문·다른 탭)일 수 있다
    # (실기 2026-09-28 무신사 3474468594: 주소는 …/order/result/202609281237190008 인데 글자에서
    # 2026092815965556 을 읽어 기입했다). 화면 첫 줄(URL: …)을 먼저 본다
    # 화면 주소 줄은 'URL:' 로 시작한다. 그 위에 광고 덮개 줄(OVERLAY: …)이 먼저 올 수 있어 첫 줄만 보면 놓친다
    # (실기 2026-12-05 KT알파 20261205103593000:001: 래플 덮개 줄 탓에 본문 속 다른 번호 2026120216262411 을 기입)
    head = page.split('PAGE TEXT:', 1)[0].splitlines() if page.strip() else []
    url_line = next((ln for ln in head if ln.startswith('URL:')), head[0] if head else '')
    page_url = url_line.removeprefix('URL:').strip()
    # 화면 주소가 다른 사이트면 그 화면의 주소·글자 모두 쓰지 않는다(지난 탭·타 계정은 호출부가 먼저 거른다)
    if not (host and url_line.startswith('URL:') and not _on_host(page_url, host)):
        found = _done_number(page_url)
        if found:
            return found
        m = SOURCE_ORDER_NO_RE.search(page)
        if m:
            return m.group(1)
    numbers: set[str] = set()
    for t in _tabs_list(tabs):
        url = str(t.get('url') or '')
        if t.get('lane') == 'user' or not _on_host(url, host):
            continue
        if not account or not same_profile(t.get('profile'), account):
            continue
        found = _url_order_no(url, _ART_DONE_URL_RE)
        if found:
            numbers.add(found)
    return numbers.pop() if len(numbers) == 1 else None


def _read_art_page(agent: AgentBase, url: str, account: str, body: str) -> dict[str, object] | None:
    """a-rt.com 마이페이지 한 화면을 계정 프로필로 열어 읽고 닫는다. 못 읽으면 None."""
    code = (
        f'const opened = await tabs.open({{ url: {json.dumps(url)}, '
        f'profile: {json.dumps(account)} }})\n'
        'const id = (String(opened).match(/tab (\\S+)/) || [])[1]\n'
        'if (id) await tabs.switch(id)\n'
        + body
        + 'if (id) await tabs.close(id).catch(() => {})\n'
        'return out'
    )
    try:
        raw = agent.tool('run_js', code=code, safety='no_pay')
        found = json.loads(raw[raw.index('{') :]) if '{' in raw else None
    except (AgentFailure, ValueError):
        return None
    return found if isinstance(found, dict) else None


def _squash(value: object) -> str:
    return re.sub(r'\s+', '', str(value or '')).lower()


def _won(value: object) -> int:
    """'41,800'·41800.0 → 41800. 못 읽으면 0."""
    try:
        return round(float(str(value).replace(',', '')))
    except ValueError:
        return 0


def recent_art_order(agent: AgentBase, a: Assignment) -> str | None:
    """a-rt.com(ABC마트·그랜드스테이지) 주문내역에서 이번 결제와 모두 맞는 주문 하나의 번호. 아니면 None.

    결제 시작 뒤 10분 안 주문 중 총 결제금액(결제액 + 사용 포인트)이 같은 것을 고르고, 상세에서 상품번호(없으면
    상품명)·옵션·수량을 대조한다. 대조할 값이 없거나, 상세를 못 읽거나, 맞는 주문이 둘 이상이면 고르지 않는다 —
    첫 주문을 이번 것으로 보면 같은 계정의 다른 주문 번호가 기입된다.
    """
    source = str(a.handoff.get('buy_source') or a.order.source or '')
    host = {'ABCmart': 'abcmart.a-rt.com', 'GrandStage': 'grandstage.a-rt.com'}.get(source)
    account = str(a.handoff.get('account') or a.order.account or '')
    if not host or not account:
        return None

    def give_up(why: str) -> None:
        agent.note('결제 확인(주문내역)', f'번호를 고르지 않음: {why}')

    started = _PAY_STARTED.get(a.order.wave_key)
    product_url = str(a.order.product_url or '')
    product_no = str(a.handoff.get('product_no') or '') or (
        product_no_of(product_url) if _on_host(product_url, 'a-rt.com') else ''
    )
    name = _squash(a.handoff.get('product_name'))
    option = _squash(a.handoff.get('selected'))
    paid = _won(a.handoff.get('paid'))
    total = paid + _won(a.handoff.get('points_used') or 0)
    points_only = str(a.options.get('card') or a.handoff.get('card') or '') == POINTS_ONLY_METHOD
    if (
        started is None
        or not option
        or not (product_no or name)
        or total <= 0
        or (paid <= 0 and not points_only)
    ):
        give_up('결제 시각·상품·옵션·금액 중 대조할 값이 없다')
        return None
    base = f'https://{host}/mypage'
    listed = _read_art_page(agent, f'{base}/claim/claim-order-main', account, _ART_RECENT_ORDER_JS)
    rows = (listed or {}).get('rows')
    if not isinstance(rows, list):
        give_up('주문내역을 읽지 못했다')
        return None
    now = datetime.now(_KST)
    skew = timedelta(seconds=PAY_CLOCK_SKEW_S)
    candidates: list[str] = []
    for row in rows:
        if not isinstance(row, dict) or row.get('cancelled') or _won(row.get('amount')) != total:
            continue
        try:
            at = datetime.strptime(str(row.get('at')), '%Y-%m-%d %H:%M:%S').replace(tzinfo=_KST)
        except ValueError:
            continue
        if started - skew <= at <= now + skew and (now - at).total_seconds() <= 600:
            candidates.append(str(row.get('no') or ''))
    if len(candidates) > ART_CANDIDATES_MAX:
        give_up(f'시각·금액이 맞는 주문이 {len(candidates)}건')
        return None
    matched: list[str] = []
    for no in candidates:
        if not re.fullmatch(r'\d{10,20}', no):
            continue
        item = _read_art_page(
            agent,
            f'{base}/order/read-order-detail?orderNo={no}',
            account,
            f'const NO = {json.dumps(no)}\n' + _ART_ORDER_ITEM_JS,
        )
        if item is None or item.get('found') is not True:
            # 이 후보가 이번 주문인지 모른다 — 남은 후보가 맞아도 하나라고 할 수 없다
            give_up(f'{no} 상세를 읽지 못했다')
            return None
        same_product = (
            item.get('product_nos') == [product_no]
            if product_no
            else _squash(item.get('name')) == name
        )
        if (
            same_product
            and item.get('lines') == 1
            and _squash(item.get('option')) == option
            and _won(item.get('qty')) == a.order.qty
        ):
            matched.append(no)
    if len(matched) != 1:
        give_up(f'상품·옵션·수량·금액이 맞는 주문 {len(matched)}건')
        return None
    agent.note('결제 확인(주문내역)', f'{matched[0]} {total:,}원 — 상품·옵션·수량 일치')
    return matched[0]


def recent_cm29_order(agent: AgentBase, a: Assignment) -> str | None:
    """29CM 주문내역에서 10분 안 결제완료 주문 중 이번 상품명·옵션이 맞는 하나의 주문번호. 아니면 None.

    앱 저장 스크립트 cm29_recent_order(읽기만)가 목록·상세를 읽는다. 이름·옵션이 안 맞거나 여러 건이면
    스크립트가 order_no 를 비워 돌려주고, 그러면 사람에게 넘긴다(재결제 금지).
    """
    if str(a.handoff.get('buy_source') or a.order.source or '') != '29CM':
        return None
    account = str(a.handoff.get('account') or a.order.account or '')
    name = str(a.handoff.get('product_name') or '') or expect_name(a)
    option = str(a.handoff.get('selected') or '') or (a.order.option or '')
    started = _PAY_STARTED.get(a.order.wave_key)
    if not account or not name or started is None:
        return None
    args = {'profile': account, 'name': name, 'option': option, 'withinMin': 10}
    try:
        raw = agent.tool(
            'run_script',
            name=CM29_RECENT_ORDER_SCRIPT,
            args=json.dumps(args, ensure_ascii=False),
        )
        found = json.loads(raw[raw.index('{') :]) if '{' in raw else {}
    except (AgentFailure, ValueError):
        return None
    if not isinstance(found, dict):
        return None
    no, at = str(found.get('order_no') or ''), str(found.get('at') or '')
    if not no.startswith('ORD') or not at:
        why = str(found.get('note') or '')[:120]
        agent.note('결제 확인(주문내역)', mask_text(f'29CM 못 찾음: {why}'))
        return None
    try:
        placed = datetime.strptime(at, '%Y-%m-%d %H:%M').replace(tzinfo=_KST)
    except ValueError:
        return None
    # 스크립트도 보지만 여기서 한 번 더 — 분 단위 표기라 1분 여유를 둔다
    if abs((datetime.now(_KST) - placed).total_seconds()) > 660:
        return None
    # 결제를 시작하기 전에 생긴 주문(같은 상품을 방금 산 지난 주문)은 이번 것이 아니다
    if placed < started.replace(second=0, microsecond=0) - timedelta(minutes=1):
        return None
    method = str(found.get('method') or '')
    agent.note('결제 확인(주문내역)', f'{no} {at} {found.get("paid")}원 {method}'.strip())
    return no


class PayerAgent(AgentBase):
    """모든 소싱처의 결제를 맡는다. 등록부에서 retry: 0 이다 — 여기서도 다시 부르지 않는다."""

    _dry_run: bool = True
    gift_only: bool = False
    # 삼바웨이브 내부 API 클라이언트. factory 가 꽂는다(없으면 결제 직전 재조회를 건너뛴다)
    _wave: 'WaveClient | None' = None
    money_balance_alert: Callable[[str, list[object]], object] | None = None
    # 카톡결제 요청 전에 폰 카카오톡이 알림을 받을 수 있게 하는 함수(ops.kakao_wake.make_kakao_wake).
    # __main__ 이 꽂는다 — 없으면(시험 등) 건너뛴다
    kakao_wake: Callable[[], str] | None = None
    # 이번 결제의 근거를 가려내는 값 — 결제 진입 직전의 탭(id → 주소)·구매 탭·이미 보이던 주문번호.
    # __call__ 마다 비운다. 스냅샷이 없으면 어떤 완료 탭도 근거로 쓰지 않는다
    _tab_baseline: dict[str, str] | None = None
    _purchase_tabs: frozenset[str] = frozenset()
    _seen_numbers: frozenset[str] = frozenset()

    def _capture_purchase(self, a: Assignment, sheet_tab: str) -> None:
        """결제 진입 직전 — 지금 열려 있는 탭을 적어 둔다. 이 뒤에 생기거나 바뀐 완료 화면만 이번 것이다."""
        why, reason = '', FailReason.UNKNOWN
        try:
            rows = json.loads(self.tool('list_tabs'))
        except AgentFailure as e:
            rows, why, reason = None, f': {e.reason[:80]}', e.fail_reason
        except ValueError:
            rows = None
        if not isinstance(rows, list):
            # 아직 결제 전이다. 도구 실패 사유(권한 등)는 그대로 남긴다
            raise AgentFailure(
                'needs_ai',
                f'결제 전 탭 목록을 읽지 못해 결제하지 않는다 — 이번 결제의 완료 화면을 가려낼 수 없다{why}',
                reason,
            )
        baseline = {
            str(t['id']): str(t.get('url') or '')
            for t in rows
            if isinstance(t, dict) and t.get('id')
        }
        purchase = frozenset(x for x in (str(a.handoff.get('order_tab') or ''), sheet_tab) if x)
        if any(_is_done_url(baseline.get(x, '')) for x in purchase):
            raise AgentFailure(
                'needs_ai',
                '구매 탭이 결제 전부터 주문 완료 화면이다 — 사람이 확인한다(재결제 금지)',
                FailReason.PAY_INTERRUPTED,
            )
        self._tab_baseline = baseline
        self._purchase_tabs = purchase
        self._seen_numbers = frozenset(
            no for url in baseline.values() if (no := _done_number(url))
        )
        _PAY_STARTED[a.order.wave_key] = datetime.now(_KST)

    def _current_tab(self, row: dict[str, object], account: str) -> bool:
        """이번 결제로 생기거나 바뀐, 구매 계정의 탭·팝업인가. 근거가 하나라도 없으면 False."""
        baseline = self._tab_baseline
        tab_id, url = str(row.get('id') or ''), str(row.get('url') or '')
        if baseline is None or not tab_id or not account:
            return False
        if not same_profile(row.get('profile'), account):
            return False
        lane = row.get('lane')
        if lane == 'user' or (lane and tab_id not in self._purchase_tabs):
            return False
        if _done_number(url) in self._seen_numbers:
            return False
        if tab_id not in baseline:
            return True
        if baseline[tab_id] == url:
            return False
        if self._purchase_tabs:
            return tab_id in self._purchase_tabs
        return not _is_done_url(baseline[tab_id])

    def _done_tab(self, a: Assignment, rows: object, account: str) -> bool:
        """rows 중에 이번 결제의 주문 완료 탭이 있는가(산 소싱처·구매 계정·결제 뒤 변화)."""
        host = _buy_host(a)
        return isinstance(rows, list) and any(
            isinstance(t, dict)
            and ORDER_DONE_URL_RE.search(str(t.get('url') or ''))
            and _on_host(str(t.get('url') or ''), host)
            and self._current_tab(t, account)
            for t in rows
        )

    def _foreign_page(self, a: Assignment, page: str, rows: list[dict[str, object]]) -> bool:
        """읽은 화면이 이번 결제의 것이 아닌가 — 지난 완료 화면·타 계정·사람 탭."""
        url = _page_url(page)
        if not url:
            return False
        account = str(a.handoff.get('account') or a.order.account or '')
        owners = [t for t in rows if str(t.get('url') or '') == url]
        if _is_done_url(url):
            return not (
                _on_host(url, _buy_host(a)) and any(self._current_tab(t, account) for t in owners)
            )

        def may_be_ours(row: dict[str, object]) -> bool:
            profile = row.get('profile')
            if row.get('lane') == 'user':
                return False
            if account and profile and not same_profile(profile, account):
                return False
            if self._tab_baseline is None or not self._purchase_tabs:
                return True
            tab_id = str(row.get('id') or '')
            return tab_id in self._purchase_tabs or self._tab_baseline.get(tab_id) != url

        return bool(owners) and not any(may_be_ours(t) for t in owners)

    def _paid_screen(self, a: Assignment, page: str) -> bool:
        """_success_page 가 돌려준 화면이 결제 성공인가.

        a-rt.com 은 주문서(/order)의 버튼·안내에도 '결제 완료' 글자가 있어 완료 주소만 본다(실기 2026-12-16)."""
        if _buy_host(a) == 'a-rt.com':
            url = _page_url(page)
            return _on_host(url, 'a-rt.com') and _is_done_url(url)
        return any(m in page for m in PAY_SUCCESS_MARKERS)

    def _ensure_kakaotalk_reachable(self) -> None:
        """카톡결제 요청을 보내기 전에 폰 카카오톡이 알림을 받을 수 있는지 보고, 강제 종료 상태면 깨운다.

        롯데ON 선물 송장 읽기가 끝날 때 카카오톡을 강제 종료해 두면 결제요청이 폰에 울리지 않는다
        (실기 2026-11-30 20261130103259271:001 — 요청 5번 동안 폰 알림 0건, 사람 승인 2회 미승인으로 멈춤).
        여기서 결제·승인은 하지 않는다. 실패해도 결제 흐름은 그대로 간다 — 근거만 남긴다.
        """
        if self.kakao_wake is None:
            return
        self.step('payer: 폰 카카오톡 알림 수신 확인')
        try:
            state = self.kakao_wake()
        except Exception as e:  # noqa: BLE001 — 폰 확인 실패가 결제를 막으면 안 된다
            state = f'확인 실패({type(e).__name__})'
        from samba_agent.ops.kakao_wake import LABELS

        self.note('카카오페이', f'폰 카카오톡 알림 수신: {LABELS.get(state, state)}')

    def set_wave(self, wave: 'WaveClient | None') -> None:
        """삼바웨이브 클라이언트를 꽂는다. 배선은 factory 가 한다."""
        self._wave = wave
        import hashlib

        from samba_agent.agents.naverpay import NAVER_PREPARE_JS

        logging.getLogger(__name__).info(
            '네이버 결제 검사판 로드: %s',
            hashlib.sha256(NAVER_PREPARE_JS.encode()).hexdigest()[:12],
        )

    def __call__(self, assignment: Assignment) -> AgentResult:
        self._dry_run = assignment.dry_run
        self._naver_payment = None
        self._popup_login_tried = False
        # 앞 작업의 탭 스냅샷·결제 시각이 남지 않게 비운다(에이전트 재사용)
        self._tab_baseline = None
        self._purchase_tabs = self._seen_numbers = frozenset()
        _PAY_STARTED.pop(assignment.order.wave_key, None)
        self.reset_repairs()
        result = run_agent(
            lambda: self._pay(assignment), lambda: self.evidence, self.failure_shot(assignment)
        )
        self._notify_money_balance(assignment, result)
        return result

    def _notify_money_balance(self, a: Assignment, result: AgentResult) -> None:
        from samba_agent.ops.money_alerts import ACCOUNTS, MUSINSA_BALANCE_JS, money_value

        source = default_sources().by_id(str(a.handoff.get('buy_source') or a.order.source))
        account = str(a.handoff.get('account') or a.order.account or '')
        if (
            a.dry_run
            or result.status != 'ok'
            or result.payload.get('paid') is not True
            or str(result.payload.get('card') or '').strip() != '무신사머니'
            or source is None
            or source.id != 'MUSINSA'
            or account not in ACCOUNTS
            or self.money_balance_alert is None
        ):
            return
        try:
            raw = self.tool(
                'run_js', code='const PROFILE=' + json.dumps(account) + ';\n' + MUSINSA_BALANCE_JS
            )
            value = json.loads(split_page_dialogs(raw)[0])
            if not isinstance(value, dict) or value.get('verified') is not True:
                return
            balance = money_value(value.get('balance'))
            if balance is not None:
                self.money_balance_alert(account, [{'method': '무신사머니', 'balance': balance}])
        except Exception as exc:
            # 이미 결제 성공. 알림 장애가 성공 결과를 실패로 바꾸거나 재결제를 유발하면 안 된다.
            logging.getLogger(__name__).warning(
                '결제 후 무신사머니 알림 확인 실패: %s', type(exc).__name__
            )

    def _recheck_wave(self, a: Assignment) -> None:
        """결제창 진입 전 SAMBA 재조회(플레이북 §5-1) — 그사이 누가 샀거나 상태가 바뀌었는지 본다.

        소싱주문번호가 이미 있으면 중복 구매라 끝내고, 상태가 미처리(pending)가 아니면
        (취소·반품·다른 작업자 처리 등) 사람에게 넘긴다. 조회 자체가 실패해도 확인 못 한 채
        결제하지 않는다. 삼바웨이브가 없으면 건너뛴다(앱 저장 스크립트 경로).
        """
        if self._wave is None:
            return
        self.step('payer: 결제 직전 SAMBA 재조회')
        try:
            current = self._wave.get_order(a.order.wave_key)
        except WaveError as e:
            raise AgentFailure(
                'needs_ai', f'결제 직전 SAMBA 재조회 실패(결제하지 않음): {e}', e.reason
            ) from e
        sourcing_no = (current.sourcing_order_number or '').strip()
        # 재구매 — 소싱처에서 취소한 주문을 다시 사는 경우(작업 옵션 rebuy_of = 취소한 소싱주문번호).
        # 삼바웨이브에 남은 번호가 그 번호와 같을 때만 통과한다(실기 2026-09-28: 카드 잘못 결제 2건 취소 뒤 재구매)
        rebuy_of = str(a.options.get('rebuy_of') or '').strip()
        if rebuy_of and sourcing_no == rebuy_of:
            self.note(
                '결제 직전 재조회', f'재구매 — 취소한 소싱주문 {rebuy_of} 을 새 주문으로 바꾼다'
            )
            return
        if sourcing_no:
            raise AgentFailure(
                'fail', f'이미 소싱주문번호가 있다: {sourcing_no}', FailReason.DUPLICATE
            )
        status = (current.status or '').strip()
        if status.lower() != WAVE_PENDING_STATUS:
            raise AgentFailure(
                'needs_ai', f'상태 변경: {status or "(비어 있음)"}', FailReason.UNKNOWN
            )
        self.note('결제 직전 재조회', f'상태 {status} · 소싱주문번호 없음')

    def tool(self, name: str, /, **args: object) -> str:
        """dry_run 이면 부수효과 도구는 허용 목록에 있어도 아예 부르지 않는다(불변조건).

        딱 하나의 예외가 시험 입력이다 — `dryRunDigits` 를 실어 부르면 앱이 결제 비밀번호를
        그 자리수만 누르고 취소한다(결제는 끝나지 않는다). 그 인자가 없으면 여전히 막는다.
        """
        dry_digits = args.get('dryRunDigits')
        allowed_dry_call = isinstance(dry_digits, int) and dry_digits > 0
        if self._dry_run and name in DRY_RUN_BLOCKED_TOOLS and not allowed_dry_call:
            raise AgentFailure(
                'fail',
                f'dry_run 에서는 부수효과 도구를 부르지 않는다: {name}',
                FailReason.PERMISSION_DENIED,
            )
        return super().tool(name, **args)

    def _list_tabs_popups(self) -> tuple[list[dict[str, object]], set[str]]:
        """list_tabs 를 불러 팝업 목록과 활성 탭 id 집합을 돌려준다. list_tabs 자체가 실패하면
        (브릿지 오류 등) 결제창을 못 본 채로 찍어 승인하면 안 되므로 바로 사람에게 넘긴다 —
        이때 사유를 UNKNOWN 으로 뭉개지 않고 브릿지가 준 fail_reason 을 그대로 살린다(리뷰 지적 — Minor 3)."""
        try:
            listed = self.tool('list_tabs')
        except AgentFailure as e:
            raise AgentFailure(
                'needs_ai',
                f'결제창 목록을 확인할 수 없다: {e.reason}',
                e.fail_reason,
            ) from e
        self._last_listed = listed
        return _popups_and_active_tabs(listed)

    def _wait_human_kakao(self, a: Assignment, card: str, why: str) -> AgentResult:
        """사람이 폰에서 카카오페이 비밀번호를 넣을 때까지 결제창을 열어 두고 완료 화면을 기다린다."""
        self.step('payer: 카카오페이 — 폰에서 결제 비밀번호를 직접 넣어 주세요(결제창 열어 둠)')
        self.note('카카오페이', mask_text(f'폰 키패드 자동 입력 실패({why[:60]}) — 사람 입력 대기'))
        # 사람이 바로 알 수 있게 PC 알림을 띄운다(사용자 2026-10-01 "결제 시도하고 알람 준 뒤 안 되면 삼바 메모")
        amount = _as_won(a.handoff.get('paid'))
        # 사람에게 3번 요청한다(사용자 규칙 2026-11-04) — 회차마다 알림을 다시 띄우고 3분씩 기다린다
        for round_no in range(1, KAKAO_HUMAN_ROUNDS + 1):
            # PC 알림은 이 주문의 첫 요청 한 번만(사용자 2026-12-14) — 재요청·1시간 재시도는 메모만 남긴다
            if round_no == 1 and kakao_toast_first_time(a.order.order_no):
                toast.show(
                    '카카오페이 결제 승인 요청',
                    f'{a.order.order_no} {amount} — 업무폰 카카오페이 결제요청을 승인해 주세요',
                )
            self.note('카카오페이', f'사람 승인 요청 {round_no}/{KAKAO_HUMAN_ROUNDS} — {amount}')
            for _ in range(KAKAO_HUMAN_WAIT_TRIES):
                page = self._success_page(a)
                if self._paid_screen(a, page):
                    return self._confirm_paid(a, card, paid_by='human')
                self.tool('wait', ms=KAKAO_HUMAN_WAIT_MS)
        # 승인이 끝내 안 오면 방치하지 않는다(사용자 2026-11-05) — 카카오페이 결제창을 닫아 늦은 승인을 막고,
        # 결제 완료 화면이 정말 없는지 한 번 더 본 뒤 카카오페이를 뺀 다른 수단으로 다시 사게 넘긴다
        try:
            popups, _active = self._list_tabs_popups()
            for q in popups:
                if re.search(r'kakao|kakaopay', str(q.get('url') or ''), re.I) and q.get('id'):
                    self.tool('close_tab', id=str(q['id']))
        except AgentFailure:
            pass
        self.tool('wait', ms=8000)
        page = self._success_page(a)
        if self._paid_screen(a, page):
            return self._confirm_paid(a, card, paid_by='human')
        if self._wave is not None:
            try:
                self._wave.add_memo(
                    a.order.wave_key,
                    f'카카오페이 승인 {KAKAO_HUMAN_ROUNDS}회 미승인 [카카오페이 {amount}] — 결제창 닫음·결제 안 됨 확인, 결제 멈춤(사람 확인 필요)',
                )
            except Exception:  # noqa: BLE001
                self.note('카카오페이', '삼바웨이브 메모 남기기 실패')
        raise AgentFailure(
            'needs_ai',
            f'카카오페이 승인 {KAKAO_HUMAN_ROUNDS}회 미승인 — 결제창 닫음, 결제 완료 화면 없음. 결제 멈춤(다른 수단·재요청 안 함)',
            FailReason.KAKAO_UNAPPROVED,
        )
        memo = (
            f'카카오페이 결제 사람 승인 {KAKAO_HUMAN_ROUNDS}회 요청했으나 완료 안 됨 [카카오페이 {amount}] '
            '— 소싱처 주문내역 확인 전 재결제 금지'
        )
        if self._wave is not None:
            try:
                self._wave.add_memo(a.order.wave_key, memo)
            except Exception:  # noqa: BLE001 — 메모 실패가 결제 판정을 바꾸지 않는다
                self.note('카카오페이', '삼바웨이브 메모 남기기 실패')
        raise AgentFailure('needs_ai', memo, FailReason.PAY_INTERRUPTED)

    def _restore_kakao_tab(self, kakao_tab: str, helper_tab: str | None) -> None:
        """폰 승인 뒤 — 앞에 띄웠던 소싱처 탭을 닫고 카카오페이 결제창 탭으로 돌아간다(실패해도 확인 단계가 다시 본다)."""
        try:
            if helper_tab:
                self.tool('close_tab', id=helper_tab)
            self.tool('switch_tab', id=kakao_tab)
        except AgentFailure as e:
            self.note('카카오페이', mask_text(f'결제창 탭으로 못 돌아감({e.reason[:80]})'))

    def _toss_phone_request(self, a: Assignment) -> bool:
        """토스페이 PC 결제창(pay.toss.im)의 '휴대폰번호' 탭에 휴대폰·생년월일을 앱(fill_secret)이 채워 폰으로 결제 알림을 보낸다.

        생년월일까지 채우면 창이 알림 대기 화면(/app-payment/push)으로 넘어가며 알림이 간다(실기 2026-10-06).
        번호·생년월일은 하네스를 지나가지 않는다. 토스 결제 항목에 값이 없으면 같은 사람의 카카오페이 항목 값을 쓴다
        (같은 휴대폰·생년월일). 창이 로그인 화면이 아니면(이미 알림 대기 등) 아무것도 하지 않고 False.
        """
        # 결제창은 주문서 탭과 별개의 팝업으로 뜬다(실기 2026-10-06: 앞 탭만 읽어 알림 없이 폰 승인으로 넘어가 92초 뒤 끊겼다) —
        # 토스 팝업이 뜰 때까지 기다려 그 탭으로 옮기고, 알림을 보낸 뒤 원래 탭으로 돌아온다
        front = _active_tab_id(self.tool('list_tabs'))
        labels: list[str] = []
        try:
            labels = re.findall(r'"label":"([^"]+)"', self.tool('list_accounts'))
        except AgentFailure:
            labels = []
        toss_tab: str | None = None
        for _ in range(TOSS_POPUP_POLL_TRIES):
            popups, _active = self._list_tabs_popups()
            toss = [p for p in popups if p.get('id') and 'toss.im' in str(p.get('url') or '')]
            if not toss:
                # 롯데온은 토스 결제창을 팝업이 아니라 탭으로 연다 — 탭 목록도 본다(실기 2026-11-12 21315224845173299:
                # 팝업만 봐서 휴대폰·생년월일을 안 넣고 폰 승인으로 넘어가 no-account 로 거절)
                try:
                    toss = [
                        t
                        for t in json.loads(self.tool('list_tabs'))
                        if isinstance(t, dict)
                        and t.get('id')
                        and 'toss.im' in str(t.get('url') or '')
                    ]
                except (AgentFailure, ValueError):
                    toss = []
            if toss:
                toss_tab = str(toss[-1]['id'])
                break
            self.tool('wait', ms=TOSS_TAB_WAIT_MS)
        if toss_tab is None:
            return False
        self.tool('switch_tab', id=toss_tab)
        # 팝업은 about:blank 로 뜬 뒤 토스 화면이 그려진다 — 로그인 화면(휴대폰번호 칸)이 보일 때까지 기다린다
        page = self.tool('get_page')
        for _ in range(TOSS_POPUP_POLL_TRIES):
            head = page.split('\n', 1)[0]
            if 'pay.toss.im' in head and ('/login' in head or 'app-payment' in head):
                break
            self.tool('wait', ms=TOSS_TAB_WAIT_MS)
            page = self.tool('get_page')
        head = page.split('\n', 1)[0]
        if 'pay.toss.im' not in head or '/login' not in head:
            if front:
                self.tool('switch_tab', id=front)
            return False
        self.step('payer: 토스페이 알림 보내기')
        tab = _element_id_of(page, r'clickable "휴대폰번호"')
        if tab is not None:
            self.tool('click', id=tab)
            self.tool('wait', ms=TOSS_TAB_WAIT_MS)
            page = self.tool('get_page')
        fields = (
            (r'textbox "휴대폰번호"', 'payment.phone', 'digits'),
            (r'textbox "생년월일', 'payment.birth', 'yymmdd'),
        )
        attempts: list[tuple[str, str | None]] = [
            ('toss', None),
            *[('toss', lab) for lab in labels],
            ('kakao', None),
        ]
        for pattern, field, fmt in fields:
            element_id = _element_id_of(page, pattern)
            if element_id is None:
                raise AgentFailure(
                    'needs_ai', f'토스페이 알림 요청 칸 없음({field})', FailReason.UNKNOWN
                )
            out = ''
            # 휴대폰·생년월일은 같은 사람의 값이다 — 이 구매 계정의 토스 항목에 없으면 같은 사이트의 다른 계정 토스 항목,
            # 그래도 없으면 카카오페이 항목 값을 쓴다(계정마다 따로 넣지 않게, 사용자 2026-10-06)
            for provider, label in attempts:
                out = self.tool(
                    'fill_secret',
                    elementId=element_id,
                    itemType='password',
                    provider=provider,
                    field=field,
                    format=fmt,
                    **({'accountLabel': label} if label else {}),
                )
                if out.strip().lower().startswith('ok'):
                    break
            if not out.strip().lower().startswith('ok'):
                raise AgentFailure(
                    'needs_ai',
                    f'토스페이 알림 요청 입력 실패({field}): {mask_text(out[:100])}',
                    FailReason.UNKNOWN,
                )
        self.tool('wait', ms=TOSS_PUSH_WAIT_MS)
        now = self.tool('get_page')
        if 'app-payment/push' not in now.split('\n', 1)[0]:
            raise AgentFailure(
                'needs_ai',
                '토스페이 알림 대기 화면으로 안 넘어갔다 — 알림이 갔는지 사람이 확인',
                FailReason.UNKNOWN,
            )
        self.note('토스페이', '결제 알림 보냄(휴대폰·생년월일은 키마스터 값)')
        if front:
            # 폰 승인은 앞 탭의 사이트 계정으로 결제 계정을 고른다 — 토스 창이 앞이면 계정을 못 찾는다
            self.tool('switch_tab', id=front)
        return True

    def _kakao_talk_request(self, a: Assignment) -> tuple[str, str | None] | None:
        """카카오페이 결제창의 '카톡결제' 탭에서 휴대폰·생년월일을 앱(fill_secret)이 채우고 결제요청을 누른다.

        번호·생년월일은 하네스를 지나가지 않는다. 결제창이 카톡결제 화면이 아니면(이미 요청됨 등) 아무것도 하지 않는다.
        키마스터에 값이 없으면(not found) 결제하지 않고 사람에게 넘긴다."""
        self.step('payer: 카카오페이 카톡결제 요청')
        # 카카오페이 결제창은 따로 뜬 팝업이다 — 앞 탭(주문서)만 보고 '카카오 화면 아님'으로 넘겨, 폰에 요청을 안 보낸 채
        # 승인 알림만 띄웠다(실기 2026-11-13 21315225235983299 29CM: 결제창 about:blank → 사용자 '승인요청 실제로 안 옴').
        # 결제창이 카카오 주소로 바뀔 때까지 찾아 그 창으로 옮긴다
        page = self.tool('get_page')
        for _ in range(KAKAO_POPUP_TRIES):
            if 'kakaopay.com' in page.splitlines()[0] if page else False:
                break
            popups, _active = self._list_tabs_popups()
            kp = [q for q in popups if 'kakaopay.com' in str(q.get('url') or '')] or [
                q
                for q in _tabs_list(getattr(self, '_last_listed', ''))
                if 'kakaopay.com' in str(q.get('url') or '')
            ]
            if kp:
                self.tool('switch_tab', id=str(kp[-1]['id']))
                page = self.tool('get_page')
                continue
            self.tool('wait', ms=1500)
            page = self.tool('get_page')
        if not page or 'kakaopay.com' not in page.splitlines()[0]:
            # 결제창을 못 찾았는데 '승인해 주세요' 알림만 띄우면 사람이 헛기다린다 — 결제창 없음으로 멈춘다
            raise AgentFailure(
                'needs_ai',
                '카카오페이 결제창이 안 떠 폰으로 결제요청을 못 보냈다 — 결제 안 됨(재결제 전 주문내역 확인)',
                FailReason.PAY_INTERRUPTED,
            )
        # 결제창 주소는 떴는데 화면이 아직 안 그려진 때가 있다 — 요소가 하나도 없고 글은 스크립트뿐이었다
        # (실기 2026-11-16 29CM 21315226677313299 4회: 창을 읽은 지 7초 만에 '칸 없음'으로 멈춤). 탭이나 입력칸이 보일 때까지 기다린다
        for _ in range(12):
            if (
                _element_id_of(page, r'tab "카톡결제"') is not None
                or _element_id_of(page, r'textbox "휴대폰번호"') is not None
            ):
                break
            self.tool('wait', ms=1500)
            page = self.tool('get_page')
        tab = _element_id_of(page, r'tab "카톡결제"')
        if tab is not None:
            # 탭을 눌러도 QR 화면이 그대로일 때가 있다(창이 늦게 뜸) — 휴대폰번호 칸이 보일 때까지 세 번까지 다시 누른다
            # (실기 2026-11-16 29CM 21315226677313299: 'QR결제' 글자만 남아 '카톡결제 칸 없음'으로 멈춤)
            for _try in range(4):
                # 탭 요소를 눌러도 안 넘어가는 창이 있다(29CM 결제창) — 한 번 걸러 안쪽 글자 요소를 누른다
                inner = _element_id_of(page, r'clickable "카톡결제"')
                clicked = str(
                    self.tool('click', id=inner if (_try % 2 and inner is not None) else tab)
                )
                # 눌러도 안 넘어가는 이유를 남긴다(29CM 21315226677313299: 두 번 고쳐도 원인 불명 — 추측 수리 금지, 사실부터)
                self.note('카톡결제 탭', mask_text(f'{_try + 1}회 누름 결과: {clicked[:140]}'))
                self.tool('wait', ms=KAKAO_TAB_WAIT_MS)
                page = self.tool('get_page')
                if _element_id_of(page, r'textbox "휴대폰번호"') is not None:
                    break
                tab = _element_id_of(page, r'tab "카톡결제"') or tab
        fields = (
            (r'textbox "휴대폰번호"', 'payment.phone', 'digits'),
            (r'textbox "생년월일', 'payment.birth', 'yymmdd'),
        )
        for pattern, field, fmt in fields:
            element_id = _element_id_of(page, pattern)
            if element_id is None:
                try:
                    self.note('카톡결제 창 목록', mask_text(str(self.tool('list_tabs'))[:400]))
                    self.note('카톡결제 창 글', mask_text(re.sub(r'\s+', ' ', str(page))[:500]))
                except AgentFailure:
                    pass
                raise AgentFailure(
                    'needs_ai', f'카카오페이 카톡결제 칸 없음({field})', FailReason.UNKNOWN
                )
            out = self.tool(
                'fill_secret',
                elementId=element_id,
                itemType='password',
                provider='kakao',
                field=field,
                format=fmt,
            )
            if not out.strip().lower().startswith('ok'):
                raise AgentFailure(
                    'needs_ai',
                    f'카카오페이 카톡결제 입력 실패({field}): {mask_text(out[:100])}',
                    FailReason.UNKNOWN,
                )
        button = _element_id_of(self.tool('get_page'), r'button "결제요청"')
        if button is None:
            raise AgentFailure('needs_ai', '카카오페이 결제요청 버튼 없음', FailReason.UNKNOWN)
        self.tool('click', id=button)
        self.tool('wait', ms=KAKAO_REQUEST_WAIT_MS)
        # 요청을 눌렀다고 폰에 푸시가 간 것은 아니다 — 눌러도 창이 오류 글을 띄우는지 사실부터 남긴다
        # (사용자 2026-11-18 "카카오로 결제요청 실제로 안옴": 로그는 '요청 보냄'인데 폰엔 요청 알림이 없었다)
        try:
            after = re.sub(r'\s+', ' ', str(self.tool('get_page')).split('PAGE TEXT')[-1])
            self.note('카톡결제 요청 뒤 창 글', mask_text(after[:300]))
        except AgentFailure:
            pass
        self.note('카카오페이', '카톡결제 요청 보냄(휴대폰·생년월일은 키마스터 값)')
        # 폰 승인은 지금 앞 탭의 사이트 계정으로 결제 계정을 고른다 — 카카오페이 화면이 앞이면 계정을 못 찾아
        # 'no-account' 로 거절된다(실기 2026-09-30). 승인 동안 구매 계정 프로필로 소싱처 첫 화면을 앞에 둔다
        listed = self.tool('list_tabs')
        kakao_tab = _active_tab_id(listed)
        if not kakao_tab:
            return None
        src = default_sources().by_id(str(a.handoff.get('buy_source') or a.order.source or ''))
        host = (src.login_host if src else '') or ''
        profile = str(a.handoff.get('account') or a.order.account or '')
        # 같은 프로필로 이미 열린 소싱처 탭(주문서 등)이 있으면 그것을 앞에 둔다 — 결제 도구 허용 목록에 new_tab 이 없다
        other = _other_tab_on_host(listed, host, kakao_tab, profile) if host else None
        if other:
            self.tool('switch_tab', id=other)
            return kakao_tab, None
        if src is None or not src.home:
            return kakao_tab, None
        opened = self.tool(
            'run_js',
            code=(
                f'const t = await tabs.open({json.dumps({"url": src.home, **({"profile": profile_of(profile)} if profile else {})})}); '
                'return (t && t.id) || ""'
            ),
        )
        self.tool('wait', ms=KAKAO_TAB_WAIT_MS)
        m = re.search(r'[0-9a-fA-F-]{8,}', opened)
        return kakao_tab, (m.group(0) if m else None)

    def _provider_from_payment_popup(self) -> str | None:
        """지금 열린 결제창(팝업)의 호스트로 결제 앱을 고른다. 결제창이 없거나 아는 결제
        앱의 호스트가 아니면 None — 그때는 phone_approve_payment 를 부르지 않고 웹 결제
        경로로 간다.

        결제창이 하나도 없으면(팝업 0개) 사이트가 아직 못 띄웠을 수 있으니 wait 로 한 번만
        기다렸다 다시 본다(리뷰 지적 — Minor 4). 그래도 없으면 웹 결제 경로다.

        결제 호스트에 매칭되는 팝업이 여럿이면 그 팝업을 연 탭(openerId)이 지금 활성 탭인
        것을 우선 쓴다 — 지금 사람이 보고 있는 흐름에서 뜬 결제창이라는 뜻이라 다른 팝업과
        provider 가 갈려도 그것을 쓴다. 활성 탭이 연 팝업이 하나도 없으면, 모두 같은 결제
        앱이면 목록의 마지막(가장 최근에 뜬 것)을 쓰지만 서로 다른 결제 앱을 가리키면 어느
        쪽인지 코드가 짐작하지 않고 사람에게 넘긴다(근거에 호스트를 남긴다, 리뷰 지적 — Important 2)."""
        popups, active_tab_ids = self._list_tabs_popups()
        if not popups:
            self.tool('wait', ms=PAY_POPUP_WAIT_MS)
            popups, active_tab_ids = self._list_tabs_popups()
        if not popups:
            return None

        matches = [
            (str(p['url']), _pay_provider_from_host(str(p['url'])), p.get('openerId'))
            for p in popups
        ]
        matches = [
            (url, provider, opener) for url, provider, opener in matches if provider is not None
        ]
        if not matches:
            return None

        for url, provider, opener in matches:
            if opener is not None and str(opener) in active_tab_ids:
                return provider

        providers = {provider for _, provider, _ in matches}
        if len(providers) > 1:
            hosts = ', '.join(url for url, _, _ in matches)
            raise AgentFailure(
                'needs_ai',
                f'결제창이 여럿이고 서로 다른 결제 앱을 가리킨다 — 사람이 확인한다: {hosts}',
                FailReason.UNKNOWN,
            )
        return matches[-1][1]

    def _check_order_form(self, a: Assignment) -> None:
        """지금 화면(주문서)에 이 주문의 옵션과 상품명 고유 단어가 있는지 본다. 없으면 결제하지 않고 멈춘다."""
        # sku 는 삼바웨이브 상품명(+[옵션])이다(queue/orders._normalize). 교차 구매면 산 사이트의 상품명
        name, option, selected = (
            expect_name(a),
            a.order.option,
            str(a.handoff.get('selected') or ''),
        )
        self._arrival_memo: str | None = None
        if not order_form_keys(name, option, selected):
            return  # 대조할 단어·사이즈가 없다(시험 표본 등)
        # 구매가 만든 주문서 탭을 먼저 앞으로 — 활성 탭이 다른 페이지면 엉뚱한 화면을 대조한다
        # (결제 진입 스크립트도 같은 tab 을 받아 그 탭에서 따로 대조한다)
        order_tab = a.handoff.get('order_tab')
        if (
            not order_tab
            and str(a.handoff.get('buy_source') or a.order.source or '').upper() == 'LOTTEON'
        ):
            # 롯데온 구매는 주문서 탭 id 를 안 넘긴다 — 활성 탭이 상품·매장 페이지면 엉뚱한 화면을 대조해 맞는 주문서를
            # 다르다고 막았다(실기 2026-11-14 21315225604823299 컨버스). 이 계정의 주문서 탭이 하나면 그것을 본다
            try:
                profile = str(a.handoff.get('account') or a.order.account or '')
                sheets = [
                    t
                    for t in json.loads(self.tool('list_tabs'))
                    if isinstance(t, dict)
                    and 'orderSheet' in str(t.get('url') or '')
                    and (not profile or same_profile(t.get('profile'), profile))
                ]
                if len(sheets) == 1:
                    self.tool('switch_tab', id=str(sheets[0].get('id')))
            except (AgentFailure, ValueError):
                pass
        if order_tab:
            self.tool('switch_tab', id=str(order_tab))
        page = self.tool('get_page')
        if not order_tab and payco_page_host(page):
            # 활성 탭이 페이코 화면(앞 시도의 인증·오류 탭)이면 이 계정의 주문서 탭이 하나일 때 그 탭으로 돌아가 대조한다
            try:
                profile = str(a.handoff.get('account') or a.order.account or '')
                found = single_order_tab(self.tool('list_tabs'), profile or None)
                if found:
                    self.tool('switch_tab', id=found)
                    page = self.tool('get_page')
            except AgentFailure:
                pass
        blocked_host = payco_page_host(page)
        if blocked_host:
            # 주문서가 아니라 페이코 인증·오류 화면이다 — 상품 대조 이전의 문제이니 사유를 정확히 남긴다(결제 안 됨)
            raise AgentFailure(
                'needs_ai',
                f'결제 앱 화면이 열려 있어 주문서를 읽지 못했다({blocked_host}) — 프로필 '
                f'{a.handoff.get("account") or a.order.account or "-"} 의 페이코 휴대폰 인증·로그인을 사람이 한 번 해야 한다. '
                '결제 비밀번호는 넣지 않았다(결제 안 됨)',
                FailReason.PERMISSION_DENIED,
            )
        # 도착예정일이 3일을 넘으면 기록 단계가 삼바웨이브 메모·샵마인 추가메모에 남긴다(사용자 2026-09-30)
        self._arrival_memo = arrival_memo(page, datetime.now(_KST).date())
        if self._arrival_memo:
            self.note('도착예정', self._arrival_memo)
        # 사이트 상품명(구매 스냅샷이 상품 페이지에서 읽은 이름)·상품번호로도 본다 — 주문서가 영문명만 보이고
        # 모델코드를 안 보이는 사이트에서 같은 상품을 막던 오탐(실기 2026-09-26 ABC job 198·204)
        site_name = str(a.handoff.get('product_name') or '')
        product_no = str(a.handoff.get('product_no') or '') or product_no_of(a.order.product_url)
        problem = order_form_mismatch(
            page,
            name,
            option,
            selected,
            site_name=site_name if site_name != name else '',
            product_no=product_no,
            # 구매가 상품번호로 확인한 상품 페이지에서 연 주문서 탭이면 사이트 상품명으로 대조해도 된다
            # 무신사는 주문서 탭 id 를 안 넘긴다 — 주문 상품번호 페이지에서 읽은 이름이면 같이 믿는다. 다른 상품의 주문서면
            # 그 이름 토큰이 주문서에 없어 막힌다(실기 2026-11-05 무신사 '카라 셔츠' ↔ 주문서 '와플 롱 슬리브 폴로 티 KQ6866')
            # 롯데온은 주문서 탭 id 도, 숫자 상품번호(LE…)도 없어 늘 False 였다 — 구매 스냅샷이 준 사이트 상품명이면 믿는다.
            # 다른 상품의 주문서면 그 이름 토큰이 주문서에 없어 여전히 막힌다(실기 2026-11-14 21315225604823299 재현으로 확인)
            trust_site=bool(site_name),
        )
        if problem:
            raise AgentFailure(
                'needs_ai',
                f'주문서가 이 주문과 다르다 — 결제하지 않음: {mask_text(problem)}',
                FailReason.VERIFY_MISMATCH,
            )
        # 받는 분 주소 — 구매가 넣은 도로명+번호(handoff ship_key)가 주문서에 보여야 한다. 주문서에 다른 도로명 주소만
        # 보이면 배송지가 엉뚱하게 들어간 것(실기 2026-10-02 롯데온 선물: 주소 검색이 다른 도시 '화전남1길 10'을 골라 경주로 감)
        ship_key = str(a.handoff.get('ship_key') or '')
        if ship_key:
            flat = re.sub(r'\s+', '', page)
            # 주문서 전체가 아니라 '배송정보' 칸(실제로 보낼 주소)만 본다 — 전체에서 찾으면 주소록 목록에 남은 고객 주소
            # 때문에 통과했다. 실제 배송지는 사무실이었다(실기 2026-11-10 752400788766783, 사용자 2026-11-12)
            m = re.search(r'배송정보(.{0,160}?)(?:휴대전화|연락처|배송요청|요청사항)', flat)
            if m:
                flat = m.group(1)
            roads = re.findall(r'[가-힣A-Za-z0-9.]+(?:로|길)\d+(?:-\d+)?', flat)
            if (roads or m) and not key_in_text(ship_key, flat):
                raise AgentFailure(
                    'needs_ai',
                    '주문서의 받는 분 주소가 주문 주소와 다르다 — 결제하지 않음(배송지 다시 확인)',
                    FailReason.VERIFY_MISMATCH,
                )
        # 받는 분 주소의 시·군·구 — 동 이름과 번지만 같은 다른 도시(실기 2026-10-23: '부산 금정구 남산동 262-4' 주문이
        # '여수시 남산동 262-4' 로 저장돼 여수로 배송)를 결제 직전에 걸러낸다. 주문서에 시·군·구가 하나도 안 보이면 건너뛴다
        districts = {str(d) for d in (a.handoff.get('ship_districts') or []) if d}
        if districts:
            page_districts = address_districts(page)
            if page_districts and not (districts & page_districts):
                raise AgentFailure(
                    'needs_ai',
                    '주문서의 받는 분 주소 시·군·구가 주문 주소와 다르다 — 결제하지 않음(배송지 다시 확인)',
                    FailReason.VERIFY_MISMATCH,
                )
        self.note(
            '주문서 대조',
            '상품·옵션 일치 확인'
            + (' · 받는 분 주소 일치' if ship_key else '')
            + (' · 시군구 일치' if districts else ''),
        )

    def _web_pay(self, a: Assignment) -> None:
        """사이트 결제창(팝업)의 '결제하기' → 웹 키패드에 fill_secret(password) — 플레이북 §7 무신사머니 흐름.

        결제창이 뜨면 그 창으로 옮겨 '결제하기'를 한 번 누른다(무신사머니 금액 확인창). 이어 뜨는 비밀번호
        키패드는 앱이 배치를 읽어 누른다(fill_secret, provider 는 앱이 결제창으로 고른다). 결제창이 없으면
        지금 화면의 키패드를 바로 찾는다. 비밀번호 값은 어디서도 다루지 않는다.
        """
        # 결제창 로그인 시도는 주문(작업)마다 한 번 — 에이전트 객체는 작업을 넘어 재사용되므로 여기서 초기화한다
        if web_pay_provider(
            str(a.handoff.get('card') or a.options.get('card') or '')
        ) == 'naver' and not getattr(self, '_naver_payment', None):
            self._prepare_naver_card(a)
        # 결제창은 중간 창(money.musinsapayments.com/bridge)이 닫히고 /payment 창이 새로 뜬다 — 그 사이엔
        # '결제하기'가 없고, 처음 본 창은 사라진다. 매번 결제창 목록을 다시 읽어 가장 최근 창에서 버튼을 찾는다
        # (실기 2026-09-25: 첫 창만 보다 버튼을 못 눌러 결제 미완료 3건)
        pay_btn = None
        seen_popup = False
        for _ in range(PAY_BUTTON_POLL_TRIES):
            popups, _active = self._list_tabs_popups()
            self._stop_if_login_popup(popups, a)
            # 웹 결제창 — 사이트 결제창과 PC 에서 끝내는 간편결제 창(네이버페이·페이코)의 '결제하기'를 누른다
            web = [
                p
                for p in popups
                if p.get('id')
                and _host_of(str(p.get('url') or ''))
                and _pay_host_provider(str(p.get('url') or '')) in (None, *PC_PAY_PROVIDERS)
            ]
            if web:
                seen_popup = True
                self.tool('switch_tab', id=str(web[-1]['id']))
                pay_btn = _element_id(self.tool('find_elements', query='결제하기'))
                if pay_btn is not None:
                    break
            self.tool('wait', ms=PAY_BUTTON_POLL_WAIT_MS)
        # 무신사머니 결제창(money.musinsapayments.com)이 about:blank 뒤 9초 넘게 걸려 뜨는 날이 있다 — 버튼을 못 보고
        # 키패드로 넘어가 결제 미확정으로 멈췄다(실기 2026-11-10 202611106D7339 2회). 그 창이면 15초 더 기다린다
        if (
            pay_btn is None
            and str(a.handoff.get('buy_source') or a.order.source).upper() == 'MUSINSA'
        ):
            for _ in range(20):
                popups, _active = self._list_tabs_popups()
                mm = [
                    p
                    for p in popups
                    if p.get('id') and 'musinsapayments' in str(p.get('url') or '')
                ]
                if mm:
                    seen_popup = True
                    self.tool('switch_tab', id=str(mm[-1]['id']))
                    pay_btn = _element_id(self.tool('find_elements', query='결제하기'))
                    if pay_btn is not None:
                        break
                self.tool('wait', ms=PAY_BUTTON_POLL_WAIT_MS)
        if pay_btn is None and self._payco_agree_and_pay(
            str(a.handoff.get('card') or a.options.get('card') or '')
        ):
            seen_popup = True
            pay_btn = -1  # 페이코 창의 '결제'는 위에서 눌렀다
        if seen_popup and pay_btn is None:
            self.note('결제창', '결제하기 버튼이 뜨지 않음 — 키패드를 바로 찾는다')
        if pay_btn is not None and pay_btn >= 0:
            self.step('payer: 결제창 결제하기')
            self.tool('click', id=pay_btn, label='결제하기')
            self.tool('wait', ms=PAY_POPUP_WAIT_MS)
        # 결제 비밀번호 종류 — 무신사페이는 무신사머니와 비밀번호가 따로다(musinsapay), 사이트 머니는 'site'.
        # 계정에 비밀번호가 여럿이면 없을 때 모호하다(실기)
        card = str(a.handoff.get('card') or a.options.get('card') or '')
        provider = web_pay_provider(card)
        account = str(a.handoff.get('account') or a.order.account or '')
        self.step('payer: 결제 비밀번호(앱 입력)')
        out = self._press_keypad(a, provider, account)
        self.note('키패드 입력', mask_text(out[:200]))
        low = out.lower()
        mismatch = naverpay_mismatch(out)
        if mismatch is not None:
            # 네이버페이 창이 키마스터 연결 계정이 아닌 네이버 계정으로 로그인돼 있다 — 앱이 비밀번호를 넣지 않았으니
            # 결제는 안 됐다. '결제 확인'으로 넘기면 "결제 여부 불명(재결제 금지)"으로 오판한다(실기 2026-10-01)
            shown, expected = mismatch
            raise AgentFailure(
                'needs_ai',
                f'{NAVERPAY_MISMATCH_MARK}: 프로필 {account} 의 네이버페이 창은 {shown} 로 로그인돼 있고 키마스터 연결 계정은 '
                f'{expected} 다 — 그 프로필에서 네이버를 {expected} 로 로그인해야 한다. 결제 비밀번호는 넣지 않았다(결제 안 됨)',
                FailReason.PERMISSION_DENIED,
            )
        if (
            low.startswith('refused')
            or '거절: refused' in low
            or 'not found' in low
            or 'ambiguous' in low
        ):
            raise AgentFailure(
                'needs_ai',
                f'결제 비밀번호를 앱이 넣지 못했다 — 사람이 직접 누른다: {mask_text(out[:100])}',
                FailReason.PERMISSION_DENIED,
            )
        self.tool('wait', ms=PAY_RESULT_WAIT_MS)

    # 결제창 로그인 화면에서 앱 login 을 시도했는가 — 작업당 한 번만(반복하면 계정 잠김·캡차)
    _popup_login_tried: bool = False

    def _stop_if_login_popup(self, popups: list[dict[str, object]], a: Assignment) -> None:
        """결제창이 로그인 화면이면 멈춘다 — 결제 비밀번호를 로그인 칸에 넣거나 헛되이 반복하지 않는다.

        실기 2026-09-27 ABC 214·218: 프로필의 네이버 로그인이 풀려 네이버페이 창이 nid.naver.com 로그인으로 갔고,
        payer 는 '결제하기'·키패드를 못 찾은 채 fill_secret 을 10회씩 부른 뒤 '결제 확인 안 됨'으로 멈췄다.

        롯데온처럼 결제창이 팝업이 아니라 같은 탭에서 넘어가는 경우(keypad_in_tab)도 활성 탭이 로그인 화면이면 같게 본다
        (실기 2026-09-30: 같은 탭 nid.naver.com 로그인의 '비밀번호' 글자를 키패드로 착각해 fill_secret 거절 10회)."""
        same_tab: list[dict[str, object]] = []
        try:
            listed = json.loads(str(getattr(self, '_last_listed', '') or '[]'))
            if isinstance(listed, list):
                same_tab = [
                    t
                    for t in listed
                    if isinstance(t, dict)
                    and t.get('active')
                    and _is_login_url(str(t.get('url') or ''))
                ]
        except ValueError:
            same_tab = []
        for p in [*popups, *[t for t in same_tab if t not in popups]]:
            url = str(p.get('url') or '')
            if _is_login_url(url):
                profile = _profile_label(str(a.handoff.get('account') or a.order.account or ''))
                self.note('결제창', mask_text(f'로그인 화면: {_host_of(url)}'))
                # 앱의 login 은 결제창을 연 쇼핑몰 계정에 연결된 앱 계정(네이버 등)으로 로그인한다 — 한 번만 시도하고
                # (2단계 인증·캡차면 그대로 사람 확인), 로그인 화면이 사라졌으면 결제를 이어 간다(실기 2026-09-28
                # ABC 5계정 비교: buyer02·buyer04 프로필의 네이버 세션이 풀려 있었다)
                if p.get('id') and not self._popup_login_tried:
                    self._popup_login_tried = True
                    try:
                        self.tool('switch_tab', id=str(p['id']))
                        out = self.tool('login').strip()
                    except AgentFailure as e:
                        out = f'error: {e.reason}'
                    self.note('결제창 로그인', mask_text(out[:80]))
                    if out.lower().startswith(('submitted', 'ok', 'filled')):
                        # 로그인 뒤 결제창으로 돌아오는 데 5초를 넘기는 결제 앱이 있다 — 한 번 보고 포기하지 않는다
                        for _ in range(POPUP_LOGIN_SETTLE_TRIES):
                            self.tool('wait', ms=POPUP_LOGIN_SETTLE_MS)
                            popups_now, _active = self._list_tabs_popups()
                            try:
                                now = json.loads(str(getattr(self, '_last_listed', '') or '[]'))
                            except ValueError:
                                now = []
                            tab_login = any(
                                isinstance(t, dict)
                                and t.get('active')
                                and _is_login_url(str(t.get('url') or ''))
                                for t in (now if isinstance(now, list) else [])
                            )
                            if not tab_login and not any(
                                _is_login_url(str(q.get('url') or '')) for q in popups_now
                            ):
                                return
                            if any('/certificate/' in str(q.get('url') or '') for q in popups_now):
                                # 로그인은 됐고 결제 앱이 새 기기 휴대폰 인증을 요구한다 — 사람이 그 프로필에서 한 번 인증한다
                                raise AgentFailure(
                                    'needs_ai',
                                    f'결제 앱 새 기기 인증 필요({_host_of(url)}) — 프로필 {profile or "-"} 에서 휴대폰 인증을 '
                                    '한 번 해야 한다. 결제 비밀번호는 넣지 않았다(결제 안 됨)',
                                    FailReason.PERMISSION_DENIED,
                                )
                raise AgentFailure(
                    'needs_ai',
                    f'결제창이 로그인 화면이다({_host_of(url)}) — 프로필 {profile or "-"} 에서 결제 앱(네이버 등)에 '
                    '먼저 로그인해야 한다. 결제 비밀번호는 넣지 않았다(결제 안 됨)',
                    FailReason.PERMISSION_DENIED,
                )

    def _sheet_final_total(self) -> int | None:
        """결제 진입에 쓴 주문서 탭의 최종 결제금액('총1건 27,460'). 못 읽으면 None."""
        tab = getattr(self, '_sheet_tab', '')
        if not tab:
            return None
        try:
            self.tool('switch_tab', id=tab)
            flat = re.sub(r'\s+', ' ', self.tool('get_page').split('PAGE TEXT')[-1])
        except AgentFailure:
            return None
        m = re.search(r'총 결제금액.{0,200}?총\s*\d+\s*건\s*([\d,]+)', flat)
        return int(m.group(1).replace(',', '')) if m else None

    def _read_naver_card(self, amount: int) -> dict[str, object] | None:
        """네이버 결제창의 카드·금액·적립을 읽는다. 읽기만 하고 동의 버튼은 누르지 않는다."""
        from samba_agent.agents.naverpay import NAVER_PREPARE_JS

        raw = self.tool('run_js', code=f'const EXPECTED_AMOUNT={amount};\n' + NAVER_PREPARE_JS)
        try:
            parsed = json.loads(split_page_dialogs(raw)[0])
        except (TypeError, ValueError):
            return None
        return parsed if isinstance(parsed, dict) else None

    def _prepare_naver_card(self, a: Assignment) -> bool:
        """네이버 결제창에서 현대카드를 확인하고 동의 버튼을 누른다. 비밀번호만으로 결제가 끝났으면 True."""
        import hashlib

        from samba_agent.agents.naverpay import NAVER_PREPARE_JS

        self.note('네이버 카드 검사판', hashlib.sha256(NAVER_PREPARE_JS.encode()).hexdigest()[:12])

        amount = _amount_krw(a.handoff.get('paid'))
        if amount is None:
            raise AgentFailure(
                'needs_ai', '네이버 결제액 미확인 — 결제하지 않음', FailReason.VERIFY_MISMATCH
            )
        popups, _active = self._list_tabs_popups()
        self._stop_if_login_popup(popups, a)
        naver = [
            popup
            for popup in popups
            if _pay_host_provider(str(popup.get('url') or '')) == 'naverpay'
        ]
        if naver:
            self.tool('switch_tab', id=str(naver[-1]['id']))
        else:
            # 네이버 결제창이 팝업이 아니라 주문서 탭 안에서 열리면 그 탭은 뒤에 가려져 그려지지 않는다 —
            # 금액 숫자가 굴러가는 그림이 멈춰 '37112' 같은 엉뚱한 금액을 읽었다(실기 2026-11-12 21315224845173299).
            # 앞으로 올려 그리게 한 뒤 읽는다
            try:
                tabs = json.loads(self.tool('list_tabs'))
                pay_tabs = [
                    t
                    for t in tabs
                    if isinstance(t, dict)
                    and t.get('kind') == 'tab'
                    and _pay_host_provider(str(t.get('url') or '')) == 'naverpay'
                ]
                if pay_tabs:
                    self.tool('reveal_tab', id=str(pay_tabs[-1]['id']))
                    self.tool('wait', ms=2500)
            except (AgentFailure, ValueError) as e:
                self.note('네이버 결제창', f'탭 앞으로 올리기 실패: {str(e)[:60]}')
        prepared = self._read_naver_card(amount)
        # 금액은 숫자가 굴러가는 그림이라 다 멈추기 전에 읽으면 숫자가 섞인다(실기 2026-11-12: 37,112·36,738 로 읽힘).
        # 결제액 불일치면 조금 기다렸다 다시 읽는다 — 그래도 다르면 그대로 멈춘다
        for _ in range(6):
            if not (
                isinstance(prepared, dict) and '결제액 불일치' in str(prepared.get('error') or '')
            ):
                break
            self.tool('wait', ms=2000)
            prepared = self._read_naver_card(amount)
        if isinstance(prepared, dict) and '결제액 불일치' in str(prepared.get('error') or ''):
            # 롯데온 결제 진입이 L.POINT '전액사용'을 눌러 포인트만큼 덜 낸다(실기 2026-11-13 21315225308403299: 주문서 37,260 ·
            # L.POINT 9,800P → 네이버 27,460). 주문서의 최종 결제금액('총N건 금액')을 다시 읽어 그 값으로 한 번 더 본다
            sheet_total = self._sheet_final_total()
            lpoint = int(getattr(self, '_lpoint', 0) or 0)
            if not sheet_total and 0 < lpoint < amount:
                sheet_total = amount - lpoint
            if sheet_total and sheet_total != amount and 0 < sheet_total < amount:
                self.note(
                    '네이버 결제액',
                    f'주문서 최종 결제금액 {sheet_total:,}원(포인트 사용 반영)으로 다시 대조 — 견적 {amount:,}원',
                )
                naver = [
                    p
                    for p in self._list_tabs_popups()[0]
                    if _pay_host_provider(str(p.get('url') or '')) == 'naverpay'
                ]
                if naver:
                    self.tool('switch_tab', id=str(naver[-1]['id']))
                prepared = self._read_naver_card(sheet_total)
        if isinstance(prepared, dict) and prepared.get('auth_required'):
            # 결제창 앞에 네이버페이 비밀번호 창이 먼저 뜬다 — 앱이 키마스터 값을 한 번만 넣고 결제창을 다시 본다
            account = str(a.handoff.get('account') or a.order.account or '')
            self.step('payer: 네이버페이 비밀번호(앱 입력)')
            out = self._press_keypad(a, 'naver', account)
            self.note('네이버 비밀번호 입력', mask_text(out[:200]))
            if (
                out.lstrip().lower().startswith(('handoff', 'refused'))
                or naverpay_mismatch(out) is not None
            ):
                raise AgentFailure(
                    'needs_ai',
                    f'네이버페이 비밀번호를 앱이 넣지 못했다 — 결제하지 않음: {mask_text(out[:100])}',
                    FailReason.PERMISSION_DENIED,
                )
            # 비밀번호 뒤 결제창으로 돌아오거나, 그 자체로 결제가 끝나 주문 완료 화면이 뜬다 — 완료 화면은 2초 안에
            # 안 뜨기도 한다(실기 2026-11-03 4062·4071: 결제됐는데 결제창 미확인으로 멈춤). 어느 쪽인지 보일 때까지 본다
            prepared = None
            for _ in range(NAVER_AFTER_PASSWORD_TRIES):
                self.tool('wait', ms=PAY_POPUP_WAIT_MS)
                popups, _active = self._list_tabs_popups()
                try:
                    listed = json.loads(str(getattr(self, '_last_listed', '') or '[]'))
                except ValueError:
                    listed = []
                if self._done_tab(a, listed, account):
                    self.note(
                        '네이버 비밀번호 입력', '비밀번호 뒤 주문 완료 화면 — 결제 확인으로 간다'
                    )
                    self._naver_payment = {'paid_after_password': True}
                    return True
                naver = [
                    popup
                    for popup in popups
                    if _pay_host_provider(str(popup.get('url') or '')) == 'naverpay'
                ]
                if naver:
                    self.tool('switch_tab', id=str(naver[-1]['id']))
                prepared = self._read_naver_card(amount)
                if isinstance(prepared, dict) and prepared.get('ok') is True:
                    break
            if not isinstance(prepared, dict) or prepared.get('ok') is not True:
                # 비밀번호가 들어간 뒤라 결제가 끝났을 수 있다 — '결제하지 않음'으로 적으면 재구매로 이어진다
                reason = prepared.get('error') if isinstance(prepared, dict) else '검증 응답 없음'
                raise AgentFailure(
                    'needs_ai',
                    f'네이버페이 비밀번호 입력 뒤 결제창 미확인: {reason} — 결제 여부 미확정·주문내역 확인 전 재결제 금지',
                    FailReason.PAY_INTERRUPTED,
                )
        if (
            not isinstance(prepared, dict)
            or prepared.get('ok') is not True
            or prepared.get('card_issuer') != '현대카드'
            or prepared.get('payment_kind') != 'card'
            or prepared.get('payment_verified') is not True
            or not isinstance(prepared.get('agree'), int)
            or isinstance(prepared.get('agree'), bool)
            or prepared['agree'] <= 0
            or not isinstance(prepared.get('naver_reward'), int | float)
            or prepared['naver_reward'] < 0
        ):
            reason = prepared.get('error') if isinstance(prepared, dict) else '검증 응답 없음'
            raise AgentFailure(
                'needs_ai',
                f'네이버 현대카드 검증 실패: {reason} — 결제하지 않음',
                FailReason.VERIFY_MISMATCH,
            )
        self._naver_payment = {
            k: prepared[k]
            for k in ('card_issuer', 'payment_kind', 'naver_reward', 'payment_verified')
        }
        self.note('네이버 결제수단 검증', '현대카드 선택·금액·네이버 적립 확인, 머니 결제 차단')
        self.tool('click', id=int(prepared['agree']), label='동의하고 결제하기')
        self.tool('wait', ms=PAY_POPUP_WAIT_MS)
        return False

    def _press_keypad(
        self, a: Assignment, provider: str | None, account: str, dry_run_digits: int | None = None
    ) -> str:
        """웹 결제 키패드에 앱이 결제 비밀번호를 넣게 한다(fill_secret). 앱 응답 문구를 돌려준다.

        키패드는 결제하기 뒤 늦게, 다른 팝업에 뜰 수 있다 — 최근 팝업부터 돌며 뜰 때까지 기다렸다 다시 부른다.
        다시 부르는 것은 앱이 '아직 키패드 아님'(아무것도 누르지 않음)으로 답한 때뿐이다. 그 밖의 응답이 한 번이라도
        오면 결과가 무엇이든 다시 부르지 않는다(이중결제·결제 수단 잠금 방지). 부르는 총 횟수는
        KEYPAD_FILL_MAX_CALLS 를 넘지 않고, 끝까지 키패드가 없으면 결제 확인으로 가지 않고 바로 멈춘다."""
        out = ''
        calls = 0
        entered = (
            False  # 앱이 '아직 아님'이 아닌 답을 한 번이라도 했다 — 이후 절대 다시 부르지 않는다
        )
        for attempt in range(KEYPAD_POLL_TRIES):
            popups, _active = self._list_tabs_popups()
            if dry_run_digits is None:
                try:
                    listed = json.loads(str(getattr(self, '_last_listed', '') or '[]'))
                except ValueError:
                    listed = []
                active = [
                    t for t in listed if isinstance(t, dict) and t.get('active')
                ] if isinstance(listed, list) else []
                if self._done_tab(a, active, account):
                    self.note(
                        '키패드 입력', '현재 계정 탭이 주문 완료 화면 — 기존 결제 검증으로 진행'
                    )
                    return NO_KEYPAD_PAID
            self._stop_if_login_popup(popups, a)
            if str(a.handoff.get('buy_source') or a.order.source).upper() == 'LOTTEON':
                # 남은 '배송지 선택' 창이 키패드를 가린다 — run_js 화면 글에는 덮개 줄이 없어 찾기 도구의 덮개 안내로 닫는다
                # (실기 2026-11-09 4658: '[키패드 없음 창] OVERLAY: "배송지 선택" ... close ids: [326, …]')
                try:
                    box = str(self.tool('find_elements', query='배송지 선택'))
                    hit = re.search(r'OVERLAY: "배송지 선택".*?close ids: \[(\d+)', box)
                    if hit:
                        self.tool('click', id=int(hit.group(1)))
                        self.tool('wait', ms=1200)
                        self.note('배송지 선택 창', f'키패드를 가려 닫음({hit.group(1)})')
                    elif 'OVERLAY: "배송지 선택 완료' in box or re.search(
                        r'dialog "배송지 관리', box
                    ):
                        # '배송지 선택 완료되었습니다' 덮개만 남고 '배송지 관리' 창이 열린 채 닫기 단추가 안내되지 않는다
                        # (실기 2026-11-16 754370006007813 라코스테 2회: 키패드 10회 못 찾음). 선택은 이미 주문서에 반영됐다 —
                        # 고른 줄을 바꾸지 않도록 '선택완료'가 아니라 창의 '닫기'만 누른다
                        # 창 안 단추를 잘림 없이 본다(찾기 도구는 덮개 밖 '닫기'(6795)를 줘 10번 눌러도 안 닫혔다 — 11-16 3회차)
                        try:
                            # 창 안 주소 줄이 수백 개라 150개 목록이 잘린다 — 창 범위(selector) + 글자(query)로 좁혀 읽는다
                            inner = ' '.join(
                                str(self.tool('get_page', selector='[role=dialog]', query=q))
                                for q in ('닫기', '취소', '이전', '선택완료')
                            )
                            btns = [
                                (int(m.group(1)), m.group(2))
                                for m in re.finditer(r'\[(\d+)\] button "([^"]{1,12})"', inner)
                                if m.group(2) not in ('수정', '삭제')
                            ]
                            self.note('배송지 관리 창 단추', mask_text(str(btns[-12:])[:300]))
                            shut = [
                                i
                                for i, t in btns
                                if re.fullmatch(
                                    r'닫기|레이어 닫기|팝업 닫기|close|X|취소|이전',
                                    t,
                                    re.IGNORECASE,
                                )
                            ]
                            if shut:
                                self.tool('click', id=shut[-1])
                                self.tool('wait', ms=1500)
                                self.note('배송지 관리 창', f'창 안 닫기 단추 누름({shut[-1]})')
                        except AgentFailure as e:
                            self.note(
                                '배송지 관리 창', mask_text(f'창 단추 읽기 실패: {e.reason}'[:120])
                            )
                        if attempt == 1:
                            # 창을 닫아도 '결제하기'가 키패드를 못 띄웠다(11-16 3회) — 결제하기를 한 번 더 누르고 결과를 남긴다.
                            # 비밀번호 없이는 결제가 끝나지 않으니 다시 눌러도 이중 결제가 아니다. 덮개에 막히면 진짜 마우스 클릭으로
                            try:
                                pay_id = _element_id(self.tool('find_elements', query='결제하기'))
                                if pay_id is not None:
                                    r1 = str(self.tool('click', id=pay_id, label='결제하기'))
                                    self.note('결제하기 재클릭', mask_text(r1[:160]))
                                    self.tool('wait', ms=3000)
                                    if not re.search(
                                        r'L\.PAY 비밀번호',
                                        str(self.tool('find_elements', query='비밀번호')),
                                    ):
                                        r2 = str(
                                            self.tool(
                                                'run_js',
                                                code=f'return String(await page.clickNative({pay_id}))',
                                            )
                                        )
                                        self.note('결제하기 마우스클릭', mask_text(r2[:160]))
                                        self.tool('wait', ms=3000)
                            except AgentFailure as e:
                                self.note('결제하기 재클릭', mask_text(f'실패: {e.reason}'[:120]))
                        dlg = re.search(r'\[(\d+)\] dialog "배송지 관리', box)
                        closes = [
                            int(m.group(1))
                            for m in re.finditer(
                                r'\[(\d+)\] button "닫기"',
                                str(self.tool('find_elements', query='닫기')),
                            )
                        ]
                        if dlg:
                            closes = [c for c in closes if c > int(dlg.group(1))] or closes
                        if closes:
                            self.tool('click', id=closes[0])
                            self.tool('wait', ms=1200)
                            self.note('배송지 관리 창', f'키패드를 가려 닫기 누름({closes[0]})')
                        else:
                            self.note('배송지 관리 창', '닫기 단추 없음')
                except AgentFailure as e:
                    self.note('배송지 선택 창', mask_text(f'닫기 실패: {e.reason}'[:120]))
                try:
                    cleared = str(self.tool('run_js', code=LOTTEON_DISCOUNT_OVERLAY_JS))
                    if attempt == 0 or 'none' not in cleared:
                        self.note('주문할인 창', mask_text(cleared[:80]))
                except AgentFailure as e:
                    self.note('주문할인 창', mask_text(f'처리 실패: {e.reason}'[:120]))
            targets = [str(p['id']) for p in reversed(popups) if p.get('id')] or ['']
            for tab_id in targets:
                if calls >= KEYPAD_FILL_MAX_CALLS:
                    break
                if tab_id:
                    self.tool('switch_tab', id=tab_id)
                found = self.tool('find_elements', query=KEYPAD_QUERY)
                calls += 1
                try:
                    out = self.tool(
                        'fill_secret',
                        elementId=_element_id(found) or 0,
                        itemType='password',
                        **({'dryRunDigits': dry_run_digits} if dry_run_digits else {}),
                        **({'provider': provider} if provider else {}),
                        **({'accountLabel': account} if account else {}),
                    )
                except AgentFailure as e:
                    # 앱 거절은 예외로 온다 — 문구로 바꿔 '아직 키패드 아님'이면 다시 본다
                    out = e.reason
                if not _keypad_not_ready(out):
                    entered = True
                    if out.lstrip().startswith('handoff'):
                        # 앱이 사람에게 넘겼다 — 왜 못 눌렀는지(배치 인식·금고 잠김)는 단계 기록에만 있다
                        failed = [label for label, ok in getattr(self, 'last_steps', ()) if not ok]
                        self.note(
                            '키패드 넘김 사유', mask_text(' / '.join(failed)[:300]) or '기록 없음'
                        )
                        try:
                            # 어떤 화면에서 넘겼는지(키패드가 아닌 안내·오류 화면일 수 있다) 앞부분만 남긴다
                            seen = self.tool('get_page')
                            text = seen[seen.find('PAGE TEXT') :] if 'PAGE TEXT' in seen else seen
                            self.note(
                                '키패드 넘김 화면', mask_text(seen[:120] + ' … ' + text[:400])
                            )
                            # 요소 종류·이름 앞부분만(값은 없다) — 버튼을 왜 못 찾았는지 본다
                            kinds = [ln[:48] for ln in seen.splitlines() if ln.startswith('[')]
                            self.note(
                                '키패드 넘김 요소', f'{len(kinds)}개: ' + ' ; '.join(kinds[:40])
                            )
                        except AgentFailure as e:
                            self.note('키패드 넘김 화면', mask_text(f'못 읽음: {e.reason}'[:160]))
                    break
            if entered or calls >= KEYPAD_FILL_MAX_CALLS:
                break
            if attempt + 1 < KEYPAD_POLL_TRIES:
                self.tool('wait', ms=KEYPAD_POLL_WAIT_MS)
        if not entered:
            # 키패드가 끝내 없었다 — 앱은 아무것도 누르지 않았다. 결제 확인으로 넘기면 '결제 여부 불명'으로 오판한다
            self.note('키패드 입력', mask_text(f'키패드 없음({calls}회 확인): {out[:160]}'))
            # 그때 화면(주소·제목·앞 글자)을 남긴다 — 로그인 창·확인 버튼 창 등 원인을 바로 알 수 있게(실기 2026-09-30)
            try:
                listed = json.loads(str(self.tool('list_tabs')))
                seen = [
                    f'{t.get("kind")}{"*" if t.get("active") else ""}:{str(t.get("url") or "").split("//")[-1][:50]}'
                    f'|{str(t.get("title") or "")[:14]}'
                    for t in (listed if isinstance(listed, list) else [])
                    if isinstance(t, dict) and (t.get('kind') == 'popup' or t.get('active'))
                ]
                self.note('키패드 없음 화면', mask_text(' , '.join(seen))[:280])
                # 같은 탭에 뜬 창·덮개 이름을 남긴다 — 롯데온 L.PAY 는 하네스로 열 때만 비밀번호 창이 없다(실기 2026-11-04 4139, 직접 열면 뜸)
                # 결제 확인(get_page)으로 넘어가지 않게 찾기 도구만 쓴다
                boxes = [str(self.tool('find_elements', query=q))[:200] for q in ('L.PAY', '혜택')]
                self.note('키패드 없음 창', mask_text(' | '.join(boxes))[:400])
            except (AgentFailure, ValueError):
                pass
            # 비밀번호 없이 결제가 끝나는 수단(무신사페이 등록 카드 등)은 키패드 대신 주문 완료 화면이 뜬다 —
            # 그걸 '결제 안 됨'으로 멈추면 산 주문이 주문접수로 남아 재주문 위험이다(실기 2026-09-30 챔피온 후드).
            # 완료 화면이면 키패드 없이 성공으로 넘긴다(확인 단계가 주문번호를 읽는다)
            if dry_run_digits is None:
                # 결제창 글자('결제 완료 시 적립')로 오판하지 않게 주문 완료 주소의 탭이 있을 때만 본다
                # 완료 화면은 결제 뒤 몇 초 늦게 뜬다 — 한 번만 보고 '결제 안 됨'으로 끝내면, 실제로는 결제된 주문이
                # 다시 돌며 한 번 더 결제된다(실기 2026-09-29 탑텐키즈·09-30 크록스키즈: 무신사페이가 비밀번호 없이
                # 결제됐는데 키패드 없음으로 끝나 재시도에서 중복 구매). 몇 번 더 기다리며 본다
                for wait_i in range(NO_KEYPAD_DONE_CHECKS):
                    try:
                        done_tabs = str(self.tool('list_tabs'))
                    except AgentFailure:
                        done_tabs = ''
                    if self._done_tab(a, _tabs_list(done_tabs), account):
                        self.note(
                            '키패드 입력', '키패드 없이 결제 완료 화면 — 비밀번호 없는 결제로 본다'
                        )
                        return NO_KEYPAD_PAID
                    if wait_i + 1 < NO_KEYPAD_DONE_CHECKS:
                        self.tool('wait', ms=NO_KEYPAD_DONE_WAIT_MS)
            raise AgentFailure(
                'needs_ai',
                f'결제 비밀번호 키패드가 뜨지 않았다({calls}회 확인) — '
                f'{"결제 여부 미확정·주문내역 확인 전 재결제 금지" if dry_run_digits is None else "시험 입력 중단·비밀번호를 넣지 않았다"}: '
                f'{mask_text(out[:100])}',
                FailReason.PAY_INTERRUPTED if dry_run_digits is None else FailReason.UNKNOWN,
            )
        return out

    def _confirm_paid(self, a: Assignment, card: str, paid_by: str = 'agent') -> AgentResult:
        """결제 뒤 성공 확인 — 완료 화면 문구, 없으면(ABC·그랜드스테이지) 주문내역의 방금 생긴 주문으로."""
        self._naver_fds_done = False
        self.step('payer: 성공 확인')
        page = self._success_page(a)

        def failed_page(text: str) -> bool:
            # 결제 실패 화면(롯데온 /p/order/fail)에도 메뉴 등에 '결제완료' 글자가 있어 성공으로 읽었다
            # (실기 2026-11-12 21315224977733299: URL …/p/order/fail 을 결제 성공으로 기록 → 주문번호 없음)
            return bool(
                re.search(r'/order/fail|orderFail|payFail', text.split('\n', 1)[0], re.IGNORECASE)
            )

        if failed_page(page):
            raise AgentFailure(
                'needs_ai',
                f'결제 실패 화면 — 결제 안 됨({mask_text(page.split(chr(10), 1)[0][:80])})',
                FailReason.PAY_INTERRUPTED,
            )
        # 탭 안 키패드(네이버페이 → 롯데온) 는 승인 뒤 주문 완료로 돌아오는 데 4초보다 오래 걸린다
        # (실기 2026-09-28 컬럼비아: 결제됐는데 '확인되지 않는다') — 완료 문구가 뜰 때까지 몇 번 더 본다
        for _ in range(PAY_RESULT_POLL_TRIES):
            if any(m in page for m in PAY_SUCCESS_MARKERS):
                break
            self.tool('wait', ms=PAY_RESULT_POLL_WAIT_MS)
            page = self._success_page(a)
        recent_no = None
        if not self._paid_screen(a, page):
            # ABC마트·그랜드스테이지는 네이버페이 뒤 완료 화면을 못 잡는 일이 있다 — 주문내역에서 방금(10분 안) 생긴
            # 결제완료 주문을 찾아 확인한다(실기 2026-09-25 반스: 결제됐는데 '확인되지 않는다'로 멈춤)
            # 29CM 도 페이코 뒤 완료 화면을 못 잡는 일이 있다(실기 2026-09-27 job 244: 결제됐는데 멈춤)
            recent_no = self._recent_art_order(a) or self._recent_cm29_order(a)
            if recent_no:
                page = f'결제완료 주문번호 {recent_no}'
        if (
            not recent_no
            and not self._paid_screen(a, page)
            and not getattr(self, '_naver_fds_done', False)
        ):
            # 네이버페이가 결제하기 뒤 이상거래 확인(FDS)으로 비밀번호를 한 번 더 묻는다 — 주소 'authentication/pw/check …
            # order_fds_failed'. 결제는 아직 안 끝났다. 그 탭을 앞으로 올려 앱이 키마스터 비밀번호를 한 번 넣게 하고
            # 완료 화면을 다시 본다(실기 2026-11-12 롯데온 20261112738095·21315225160483299·753123710615576 세 건 멈춤)
            fds = None
            try:
                listed = json.loads(self.tool('list_tabs'))
                fds = next(
                    (
                        t
                        for t in listed
                        if isinstance(t, dict)
                        and 'pay.naver.com/authentication/pw/check' in str(t.get('url') or '')
                    ),
                    None,
                )
            except (AgentFailure, ValueError):
                fds = None
            if fds is not None:
                self._naver_fds_done = True
                self.note(
                    '네이버 재인증', '결제하기 뒤 네이버페이 비밀번호 재확인 창 — 앱이 한 번 넣는다'
                )
                try:
                    self.tool('reveal_tab', id=str(fds['id']))
                except AgentFailure:
                    self.tool('switch_tab', id=str(fds['id']))
                self.tool('wait', ms=1500)
                # 원인 확인용 — 재인증 창 키패드를 앱이 못 읽는다(OCR 후보 0개, 2026-11-12 4건). 화면 상태·버튼 크기만 남긴다
                try:
                    probe = self.tool(
                        'run_js',
                        code=(
                            'JSON.stringify({vis:document.visibilityState,focus:document.hasFocus(),w:innerWidth,h:innerHeight,'
                            "frames:document.querySelectorAll('iframe').length,"
                            "btn:[...document.querySelectorAll('button')].slice(0,18).map(b=>{const r=b.getBoundingClientRect();"
                            "const st=getComputedStyle(b);return [Math.round(r.width),Math.round(r.height),(b.innerText||'').trim().slice(0,4),"
                            "st.backgroundImage.slice(0,25),b.querySelector('img,svg,canvas')?b.querySelector('img,svg,canvas').tagName:'']})})"
                        ),
                        safety='no_pay',
                    )
                    self.note('네이버 재인증 화면', mask_text(str(probe)[:900]))
                except AgentFailure as e:
                    self.note('네이버 재인증 화면', f'읽기 실패: {e.reason[:80]}')
                account = str(a.handoff.get('account') or a.order.account or '')
                out = self._press_keypad(a, 'naver', account)
                self.note('네이버 재인증 입력', mask_text(out[:160]))
                for _ in range(PAY_RESULT_POLL_TRIES):
                    self.tool('wait', ms=PAY_RESULT_POLL_WAIT_MS)
                    page = self._success_page(a)
                    if self._paid_screen(a, page) or failed_page(page):
                        break
                if failed_page(page):
                    raise AgentFailure(
                        'needs_ai',
                        f'네이버 재인증 뒤 결제 실패 화면 — 결제 안 됨({mask_text(page.split(chr(10), 1)[0][:80])})',
                        FailReason.PAY_INTERRUPTED,
                    )
        if not recent_no and not self._paid_screen(a, page):
            why = (
                ' — ABC·그랜드스테이지는 이번 완료 화면이나 상품·옵션·금액이 맞는 주문내역이 있어야 한다'
                if _buy_host(a) == 'a-rt.com'
                else ''
            )
            raise AgentFailure(
                'needs_ai',
                f'결제됐는지 화면에서 확인되지 않는다 — 사람이 봐야 한다(재결제 금지){why}',
                FailReason.VERIFY_MISMATCH,
            )
        self.note('결제 성공', mask_text(page[:200]))
        # 주문완료 화면의 배송지와 고객 주소를 맞대 본다(사용자 2026-11-12: 마지막 완료 화면에서 비교하면 끝).
        # 고객 주소(도로명+번호)가 완료 화면에 없고 사무실 주소가 보이면(까대기 제외) 오배송 — 바로 알리고 멈추게 표시한다
        ship_mismatch = False
        try:
            done_page = self.tool('get_page')
            flat_done = re.sub(r'\s+', '', done_page)
            want = str(a.handoff.get('ship_key') or '')
            office = road_key(OFFICE_SHIPPING.get('address'))
            kind = str(a.handoff.get('order_type') or a.order.order_type or '')
            if kind != 'kkadaegi' and want and want != office:
                if office and office in flat_done and not key_in_text(want, flat_done):
                    ship_mismatch = True
            if ship_mismatch:
                self.note('완료 화면 배송지', '고객 주소 없음·사무실 주소 보임 — 오배송 의심')
                toast(
                    '오배송 의심',
                    f'{a.order.order_no}: 주문완료 화면 배송지가 고객 주소가 아니다(사무실)',
                )
            elif want and key_in_text(want, flat_done):
                self.note('완료 화면 배송지', '고객 주소 일치')
        except AgentFailure as e:
            self.note('완료 화면 배송지', f'읽기 실패: {e.reason[:60]}')
        # 누가 결제했는지(플레이북 §5-4) — 이 경로는 에이전트가 결제를 끝낸 것이다
        payload: dict[str, object] = {
            'dry_run': False,
            'paid': True,
            'paid_by': paid_by,
            'card': card,
        }
        if ship_mismatch:
            payload['ship_mismatch'] = True
        if getattr(self, '_arrival_memo', None):
            payload['arrival_memo'] = self._arrival_memo
        if getattr(self, '_naver_payment', None):
            payload['naver_payment'] = self._naver_payment
        try:
            tabs_now = self.tool('list_tabs')
        except AgentFailure:
            tabs_now = ''
        account = str(a.handoff.get('account') or a.order.account or '')
        current = [t for t in _tabs_list(tabs_now) if self._current_tab(t, account)]
        source_order_no = recent_no or _source_order_no(
            page, json.dumps(current), host=_buy_host(a), account=account
        )
        if source_order_no in self._seen_numbers:
            source_order_no = None  # 결제 전부터 보이던 번호는 이번 주문이 아니다
        if source_order_no is None:
            # 완료 문구는 봤는데 화면에서 번호를 못 뽑았다 — 주문내역 폴백으로 채운다
            # (실기 2026-09-27 job 262 ABC 네이버페이: 결제됐는데 recorder 가 '기입할 소싱주문번호가 없다'로 멈춤)
            source_order_no = self._recent_art_order(a) or self._recent_cm29_order(a)
        if source_order_no is not None:
            payload['source_order_no'] = source_order_no
            self.note('소싱 주문번호', source_order_no)
        return AgentResult(
            status='ok',
            reason=f'{card} 로 결제 완료를 화면에서 확인했다',
            payload=payload,
            evidence=tuple(self.evidence),
        )

    def _wait_direct_card(
        self, a: Assignment, card: str, issuer: str, entered: dict[str, object]
    ) -> AgentResult:
        """카드 직접 결제(H몰 롯데카드) — 결제창이 뜬 뒤 사람이 카드사 앱으로 승인할 때까지 주문 완료를 기다린다.

        에이전트는 결제창(KSNET 안심클릭 → 롯데카드 앱카드·간편결제·일반결제)에서 아무것도 누르지 않는다 — 결제창 종류와
        비밀번호 키패드 제공자를 모른다(키마스터 H몰 'other' 항목은 이름이 '기타'뿐이라 무엇인지 확정 못 함). 주문 완료가
        보이면 사람이 결제한 것으로 기록하고, 시간 안에 안 보이면 멈춘다(재결제 금지).
        """
        window = str(entered.get('popup_url') or '')
        if '롯데' in issuer and LOTTECARD_HOST in _host_of(window):
            return self._lottecard_appcard(a, card, issuer, window)
        self.note(
            '카드 직접 결제',
            mask_text(
                f'{issuer} 결제창({entered.get("pay_window") or "-"} {window[:80]}) — 사람이 폰으로 승인한다. 에이전트는 누르지 않는다'
            ),
        )
        self.step(f'payer: {issuer} 결제창 — 사람 승인(폰) 대기')
        order_tab = str(a.handoff.get('order_tab') or '')
        for _ in range(DIRECT_CARD_WAIT_TRIES):
            self.tool('wait', ms=DIRECT_CARD_POLL_MS)
            try:
                if order_tab:
                    self.tool('switch_tab', id=order_tab)
                page = self.tool('get_page')
            except AgentFailure:
                continue
            if any(m in page for m in _DIRECT_CARD_DONE):
                self.note('카드 직접 결제', '주문 완료 화면 확인 — 사람이 승인했다')
                return self._confirm_paid(a, card, paid_by='human')
        raise AgentFailure(
            'needs_ai',
            f'{issuer} 결제창 승인을 기다렸지만 주문 완료가 보이지 않는다 — 사람이 결제 여부를 확인한다(재결제 금지)',
            FailReason.PAY_INTERRUPTED,
        )

    def _lottecard_appcard(self, a: Assignment, card: str, issuer: str, window: str) -> AgentResult:
        """롯데카드 앱카드(로카페이) 결제 — 롯데카드 결제창(sps.lottecard.co.kr)은 푸시 없이 7자리 숫자코드를 보여 준다.

        결제창의 [결제하기](로카페이 추천)를 눌러 숫자코드를 읽고, 앱의 phone_approve_payment(provider lottecard, code)가
        폰 디지로카 앱에서 로카페이 → 코드 입력 → 결제 비밀번호(키마스터)까지 끝내면, 결제창의 [결제 완료]를 눌러
        주문 완료로 넘어간다(실기 2026-10-06 롯데온). 폰 승인이 거절되면 결제는 안 된 것이다 — 재시도 없이 사람에게.
        """
        self.step(f'payer: {issuer} 앱카드 — 결제창 숫자코드 읽기')
        try:
            out = self.tool('run_js', code=_LOTTECARD_CODE_JS)
        except AgentFailure as e:
            raise AgentFailure(
                'needs_ai',
                mask_text(
                    f'{issuer} 결제창에서 앱카드 숫자코드를 못 읽었다({e.reason[:80]}) — 결제하지 않았다'
                ),
                FailReason.PAY_INTERRUPTED,
            ) from e
        self.note('롯데카드 앱카드', mask_text(out[:160]))
        m = re.search(r'"code"\s*:\s*"(\d{4,12})"', out)
        if m is None:
            raise AgentFailure(
                'needs_ai',
                mask_text(
                    f'{issuer} 결제창에 앱카드 숫자코드가 안 보인다 — 결제하지 않았다: {out[:120]}'
                ),
                FailReason.PAY_INTERRUPTED,
            )
        amount = _amount_krw(a.handoff.get('cost'))
        if amount is None:
            raise AgentFailure(
                'needs_ai', '결제 금액을 모른다 — 폰 승인을 부르지 않는다', FailReason.UNKNOWN
            )
        self.step('payer: 폰 승인(롯데카드 앱카드)')
        approved = self.tool(
            'phone_approve_payment',
            provider='lottecard',
            amountKrw=amount,
            merchant=a.order.source,
            methodLabel=f'{card}/{issuer}',
            code=m.group(1),
        )
        self.note('폰 승인', mask_text(approved[:200]))
        low = approved.lower()
        if low.startswith(('refused', 'error')) or any(k in approved for k in DECLINED_MARKERS):
            raise AgentFailure(
                'needs_ai',
                mask_text(
                    f'롯데카드 앱카드 폰 승인 실패: {approved[:120]} — 결제창은 열어 둔다(재결제 금지)'
                ),
                FailReason.PAY_INTERRUPTED,
            )
        # 앱에서 본인인증이 끝났으면 결제창의 [결제 완료]를 눌러야 주문이 완료된다
        self.step('payer: 롯데카드 결제창 [결제 완료]')
        try:
            done = self.tool('run_js', code=_LOTTECARD_DONE_JS)
            self.note('롯데카드 앱카드', mask_text(done[:160]))
        except AgentFailure as e:
            self.note(
                '롯데카드 앱카드',
                mask_text(
                    f'[결제 완료] 누르기 실패({e.reason[:80]}) — 주문 완료 화면을 그대로 본다'
                ),
            )
        return self._confirm_paid(a, card)

    def _payco_agree_and_pay(self, card: str = '') -> bool:
        """페이코 PC 결제창(bill.payco.com) — 버튼이 '결제하기'가 아니라 '결제' 링크이고 정보제공동의를 켜야 한다.

        동의를 켜고 '결제'를 누르면 페이코 결제 비밀번호 키패드가 뜬다(비밀번호 없이는 결제되지 않는다).
        실기 2026-09-25 르무통: '결제하기'만 찾다 못 찾아 키패드 없이 멈췄다. 페이코 창이 아니면 False.
        """
        popups, _active = self._list_tabs_popups()
        payco = [
            p
            for p in popups
            if p.get('id') and _host_of(str(p.get('url') or '')).endswith('bill.payco.com')
        ]
        if not payco:
            return False
        want = json.dumps(list(payco_card_names(card)), ensure_ascii=False)
        code = (
            f'await tabs.switch({json.dumps(str(payco[-1]["id"]))})\n'
            f'const WANT = {want}\n' + _PAYCO_AGREE_PAY_JS
        )
        try:
            out = self.tool('run_js', code=code)
        except AgentFailure as e:
            self.note('페이코 결제', mask_text(f'동의·결제 누르기 실패({e.reason[:80]})'))
            return False
        self.note('페이코 결제', mask_text(out[:160]))
        if 'card-not-found' in out:
            # 결제는 누르지 않았다 — 다른 카드로 내면 청구할인이 없어 견적과 원가가 달라진다
            raise AgentFailure(
                'needs_ai',
                mask_text(
                    f'페이코 결제창에서 견적 카드를 못 찾았다 — 결제하지 않았다: {out[:120]}'
                ),
                FailReason.CARD_MISSING,
            )
        return '"clicked":true' in out.replace(' ', '')

    def _recent_art_order(self, a: Assignment) -> str | None:
        return recent_art_order(self, a)

    def _recent_cm29_order(self, a: Assignment) -> str | None:
        return recent_cm29_order(self, a)

    def _success_page(self, a: Assignment) -> str:
        """결제 뒤 화면 — 이번 결제의 주문 완료 탭(…/order/result/…, 29CM …/order/confirmed/…)이 있으면 거기서 읽는다.

        다른 레인(사람·다른 세션)이 연 탭, 결제 전부터 있던 완료 탭, 다른 계정 탭은 보지 않는다 — 실기 2026-09-28:
        검수용 레인의 무신사 주문 상세 탭을 ABC 결제 성공 화면으로 읽어 엉뚱한 소싱주문번호(무신사)를 기입했다.
        읽은 화면이 이번 결제의 것이 아니면 빈 글자를 돌려준다(성공·번호의 근거로 쓰지 않는다).
        """
        account = str(a.handoff.get('account') or a.order.account or '')
        host = _buy_host(a)
        rows: list[dict[str, object]] = []
        try:
            rows = _tabs_list(self.tool('list_tabs'))
            for t in rows:
                url = str(t.get('url') or '')
                # 롯데온 완료 탭은 /p/order/complete/… — 빠져 있어 폰 승인 뒤에도 완료를 못 보고 요청을 3번 다 보냈다
                # (실기 2026-11-04 750185764110345)
                if not re.search(r'order/(?:result|confirmed|complete)', url):
                    continue
                if not (_on_host(url, host) and self._current_tab(t, account)):
                    continue
                self.tool('switch_tab', id=str(t.get('id')))
                break
        except AgentFailure:
            pass
        page = self.tool('get_page')
        return '' if self._foreign_page(a, page, rows) else page

    def _dry_run_keypad(self, a: Assignment, card: str, digits: int) -> AgentResult:
        """결제창까지 간 뒤 결제 비밀번호를 `digits` 자리만 눌러 보고 취소한다.

        실기에서 키패드 자동 입력이 되는지만 보는 길이다 — 결제는 어느 경로에서도 끝나지
        않는다. 결제 앱이 정해지면 폰 승인 도구로, 아니면 웹 키패드(fill_secret)로 간다.
        비밀번호 값은 앱 안에만 있고 여기로는 자리수조차 오지 않는다(돌아오는 것은 문구뿐)."""
        self.step(f'payer: 시험 입력 — 결제 비밀번호 {digits}자리만 누르고 취소')
        provider = _pay_provider(card) or self._provider_from_payment_popup()
        if provider is not None:
            amount = _amount_krw(a.handoff.get('cost'))
            if amount is None:
                raise AgentFailure(
                    'needs_ai',
                    '결제 금액을 모른다 — 시험 입력도 하지 않는다',
                    FailReason.UNKNOWN,
                )
            # 카드사(card_issuer)가 있으면 결제 앱 검색어로, 없고 카드 이름 자체가 결제 앱(예: 토스페이)이면 카드 아님
            card_hint = card_app_code(a.handoff.get('card_issuer')) or (
                None if _pay_provider(card) else card
            )
            out = self.tool(
                'phone_approve_payment',
                provider=provider,
                amountKrw=amount,
                merchant=a.order.source,
                methodLabel=card,
                dryRunDigits=digits,
                **({'card': card_hint} if card_hint else {}),
            )
        else:
            # 결제 앱이 없다 — 사이트 결제창의 웹 키패드다. 요소 번호는 스키마가 요구해서 찾는다
            # 키패드는 결제하기 뒤 늦게·다른 팝업에 뜬다 — 실결제 경로(_web_pay)처럼 최근 팝업부터 다시 본다
            # (실기: 29CM 무신사페이 시험 입력이 키패드 전에 눌려 'target is not a secret input')
            label = str(a.handoff.get('account') or a.order.account or '')
            out = self._press_keypad(a, web_pay_provider(card), label, dry_run_digits=digits)
        self.note('시험 입력', mask_text(out[:200]))
        if not any(m in out.lower() for m in DRY_RUN_MARKERS):
            # 시험 입력이라고 했는데 시험 입력 응답이 아니다 — 결제가 진행됐을 수 있다
            raise AgentFailure(
                'needs_ai',
                f'시험 입력 응답이 아니다 — 사람이 결제 상태를 확인한다: {mask_text(out[:100])}',
                FailReason.PAY_INTERRUPTED,
            )
        return AgentResult(
            status='ok',
            reason=f'dry-run: 결제 비밀번호 {digits}자리만 눌러 보고 취소했다(결제 안 함)',
            payload={'dry_run': True, 'paid': False, 'keypad_tested': True, 'digits': digits},
            evidence=tuple(self.evidence),
        )

    # 결제를 시작하기 전에 실패했다고 아는 사유 — 이 글이 보이면 시도 기록을 '미결제 확정'으로 바로 푼다(그 밖의 실패는 잠금을 유지한다)
    _UNPAID_REASON_WORDS = (
        '결제창을 열지 못했다',
        'order form mismatch',
        'no checkout tab',
        'multiple checkout tabs',
        '카카오페이 승인',
        '결제 가능한 수단이 없다',
        '주문서가 이 주문과 다르다',
        '주문서의 받는 분 주소가 주문 주소와 다르다',
        # 결제 앱(네이버·페이코) 로그인 화면에서 멈췄고 결제 비밀번호를 넣지 않았다 — 돈이 나가지 않았다(2026-11-29 ABC 나이키 P-6000 rbf15)
        '결제 비밀번호는 넣지 않았다',
        '결제창이 로그인 화면이다',
    )

    def _pay(self, a: Assignment) -> AgentResult:
        """결제 단계 — 결제 시도 기록(pay_guard)으로 중복 결제를 구조적으로 막는다."""
        self._pay_attempt_id = 0
        self._skydive_single_submit = False
        buyer = getattr(self, 'skydive_buyers', {}).get(a.order.source)
        if not a.dry_run and (
            getattr(self, 'skydive_required', False) or 'skydive_reviewed' in a.handoff
            or 'skydive_request_id' in a.handoff
            or getattr(buyer, 'skydive_required', False)
        ):
            from samba_agent.agents.skydive_enuri import check_payment_handoff

            return check_payment_handoff(self, buyer, a)
        # 클릭 가능 시점 이후의 실패 문구만으로는 미결제를 확정할 수 없다.
        result = self._pay_unguarded(a)
        attempt = int(getattr(self, '_pay_attempt_id', 0) or 0)
        if attempt:
            number = result.payload.get('source_order_no')
            if (result.status != 'ok' or not isinstance(number, str) or not number.strip()
                    or result.payload.get('paid') is not True
                    or result.payload.get('ship_mismatch')):
                raise AgentFailure('needs_ai', '결제 영수증 미확인 — 재시도 금지', FailReason.VERIFY_MISMATCH)
            try:
                pay_guard.resolve(
                    attempt,
                    'paid',
                    source_order_no=number,
                    expected_order=(a.order.order_no, a.order.wave_id),
                    note='결제 완료 화면 확인',
                )
            except Exception as exc:  # noqa: BLE001 — 제출 후 모든 기록 실패는 불명으로 둔다.
                raise AgentFailure('needs_ai', '영수증 귀속 실패 — 재시도 금지', FailReason.VERIFY_MISMATCH) from exc
        return result

    def _record_pay_attempt(self, a: Assignment) -> None:
        """결제 버튼을 누르는 스크립트를 부르기 직전 — 주문번호 단위로 시도를 남긴다(실제 결제만, dry_run 제외)."""
        if a.dry_run:
            return
        try:
            self._pay_attempt_id = pay_guard.record_attempt(
                a.order.order_no,
                a.order.wave_id,
                require_new=True,
                review_id=a.handoff.get('skydive_request_id'),
                account=a.handoff.get('account'),
                source=a.handoff.get('buy_source') or a.order.source,
                product=a.order.sku,
                option=a.order.option,
                amount=a.handoff.get('paid') or a.handoff.get('pay_amount') or a.handoff.get('cost'),
            )
            if not self._pay_attempt_id:
                raise RuntimeError('시도 번호 없음')
        except Exception as exc:
            raise AgentFailure('needs_ai', '새 결제 시도 기록 실패 — 제출 금지', FailReason.VERIFY_MISMATCH) from exc

    def _pay_unguarded(self, a: Assignment) -> AgentResult:
        self.evidence = []
        if self.gift_only and a.handoff.get('order_type') != 'gift':
            raise AgentFailure(
                'needs_ai',
                '사무실 확인 대기 범위 — 실제 선물 배송이 아닌 결제 차단',
                FailReason.UNKNOWN,
            )
        # 요청자가 지정한 카드가 먼저, 없으면 구매 에이전트가 고른 카드다(리뷰 지적 — C3)
        card = a.options.get('card') or a.handoff.get('card')
        card = str(card) if card else None
        if not card:
            # 감독자가 이미 검사하지만, 결제 직전에 한 번 더 막는다
            raise AgentFailure('fail', '결제할 카드가 없다', FailReason.CARD_MISSING)

        self._recheck_wave(a)

        if a.dry_run and card == POINTS_ONLY_METHOD:
            # 포인트 전액 결제는 결제하기 한 번에 주문이 끝난다 — 시험에서는 결제창 진입 스크립트도 부르지 않는다
            self.step('payer: dry-run — 포인트 전액 결제라 결제하기를 누르지 않고 끝낸다')
            return AgentResult(
                status='ok',
                reason='dry-run: 포인트 전액 결제 — 결제하기를 누르지 않았다(결제 안 함)',
                payload={'dry_run': True, 'paid': False, 'points_only': True},
                evidence=tuple(self.evidence),
            )

        # 결제 직전 — 지금 주문서가 이 주문의 상품·옵션인가. 다른 작업이 남긴 주문서를 결제하면 안 된다
        # (실기 2026-09-26: 197 이 앞 작업 196 의 아디다스 210 주문서를 결제했다)
        self._check_order_form(a)

        self.step('payer: 결제창 진입')
        # 실제로 산 사이트(교차 비교) 기준으로 결제창에 들어간다
        script = checkout_script_for(str(a.handoff.get('buy_source') or a.order.source))
        if str(card or '').startswith('카카오페이') and not a.dry_run and not kakao_request_allowed():
            raise AgentFailure(
                'needs_ai',
                f'카카오페이 사람 승인은 평일 {KAKAO_WORK_HOURS[0]}~{KAKAO_WORK_HOURS[1]}시에만 요청 — 결제하지 않고 대기',
                FailReason.AFTER_HOURS,
            )
        payload: dict[str, object] = {'card': card}
        # 현금영수증은 항상 지출증빙용(사용자 2026-09-29 롯데온) — 사업자등록번호는 이 PC 의 local-aliases.json 에만 둔다.
        # 주문서 칸이 비어 있을 때만 스크립트가 넣는다
        biz_no = local_aliases.apply(BIZ_NO_ALIAS).removeprefix('biz:')
        if biz_no.isdigit() and set(biz_no) != {'0'}:
            payload['biz_no'] = biz_no
        profile = a.handoff.get('account') or a.order.account
        if profile:
            payload['profile'] = profile  # 구매가 연 계정 프로필의 주문서에서 결제창을 연다
        # 결제 진입 스크립트가 스스로 막게 넘긴다(2026-09-26 재작성 계약):
        # - dryRun: 시험 실행이면 결제 버튼 직전에서 멈춘다(예전엔 dry-run 에서도 {card, profile} 만 넘겨 버튼이 눌렸다)
        # - expect: 이 주문의 상품명·옵션·상품번호 — 주문서가 다르면 결제하지 않는다
        # - amount: 주문서 총액(견적) — 결제창 금액이 이보다 크면 멈춘다
        # - tab: 구매가 만든 주문서 탭 id(있으면 '가장 최근 탭' 대신 이것)
        if a.dry_run:
            payload['dryRun'] = True
        if getattr(self, '_skydive_single_submit', False):
            # Skydive 가 만든 주문서는 결제하기를 한 번만 누른다 — 결제창이 늦어도 다시 누르지 않는다
            payload['noRetry'] = True
        payload['expect'] = {
            # 결제 진입 스크립트는 사이트 주문서 글자만 본다 — 삼바 상품명(모델코드·한글명)이 아니라 구매 스냅샷이
            # 이 사이트에서 읽은 상품명으로 대조하게 한다(실기 2026-09-27: ABC 주문서엔 영문명만 있어 198 이 막힘).
            # 삼바 상품명과의 연결은 바로 위 _check_order_form 이 따로 본다
            'name': str(a.handoff.get('product_name') or '') or expect_name(a),
            'option': a.order.option or '',
            # 신세계백화점 상품은 되읽은 옵션 앞에 상품명이 붙는다('… 옵션 : 245') — 옵션 값만 대조한다(실기 2026-11-03 SSG 4059)
            'selected': re.sub(
                r'^.*옵션\s*[:：]\s*', '', str(a.handoff.get('selected') or '')
            ).strip(),
            # 구매가 스냅샷에서 읽은 번호 우선 — 교차 비교로 다른 사이트에서 사면 주문 URL 번호는 다른 사이트 것이다
            'product_no': str(a.handoff.get('product_no') or '')
            or product_no_of(a.order.product_url),
            # 구매 스냅샷이 도착한 상품 주소(SSG 처럼 지정 몰 상품으로 바꿔 사는 소싱처만 준다)
            **(
                {'product_url': str(a.handoff.get('product_url'))}
                if a.handoff.get('product_url')
                else {}
            ),
        }
        # 렉스몬드 묶음 구매 — 주문서에 여러 품목이 담긴다. 묶음 계획의 품목 전부를 결제 진입 스크립트가 대조한다
        # (계획이 없거나 오래됐으면 넘기지 않는다 — 스크립트는 여러 품목 주문서를 품목 목록 없이 결제하지 않는다)
        from samba_agent.ops import rexmonde_bundle

        if rexmonde_bundle.is_rexmonde(str(a.handoff.get('buy_source') or a.order.source)):
            plan = rexmonde_bundle.plan_for(a.order.wave_key)
            if (
                not plan or plan.get('policy') not in ('unit', 'kst18')
                or a.handoff.get('order_type') != 'kkadaegi' or a.handoff.get('shipping_set') is not True
                or type(plan.get('minimum')) is not int or type(plan.get('total')) is not int
                or not plan['total'] >= plan['minimum'] >= rexmonde_bundle.FREE_SHIP_MIN
                or plan['total'] != a.handoff.get('paid')
                or not plan.get('members') or len(plan['members']) != a.handoff.get('bundle_count')
            ):
                raise rexmonde_bundle.wait_failure('구매 기준·사무실 배송·결제 계획 미확인')
            payload['expect']['items'] = rexmonde_bundle.checkout_items(plan)  # type: ignore[index]
        # 결제수단 견적이 고른 카드사(SSGPAY 안의 '현대카드' 등) — 결제 진입 스크립트가 등록 카드를 고른다.
        # 카드사를 모르면 스크립트가 추측하지 않고 멈춘다(checkout_enter_ssg)
        if a.handoff.get('card_issuer'):
            payload['issuer'] = str(a.handoff.get('card_issuer'))
            if str(card or '').startswith('카카오페이'):
                # 카카오페이 + 카드사 = '카카오페이 카드' 즉시할인(머니 아님) — 롯데온 할인창에서 카드 할인을 고른다
                payload['kakao_card'] = True
        bought = default_sources().by_id(str(a.handoff.get('buy_source') or a.order.source or ''))
        if bought is not None and bought.allow_department:
            payload['allow_department'] = (
                True  # SSG: 신세계백화점(6009) 상품도 결제한다(사용자 2026-09-27)
            )
        amount = a.handoff.get('paid')
        if isinstance(amount, int | float) and not isinstance(amount, bool) and amount > 0:
            payload['amount'] = amount
        if script == 'checkout_enter_lotteon' and a.handoff.get('order_type') == 'gift':
            # 선물 주문은 '받는 분 주소로 보내기'가 켜진 선물 주문서에서만 결제한다 — 일반 주문서로 결제해
            # 고객 이름으로 사무실에 배송됐다(실기 2026-11-10 752400788766783, 사용자 2026-11-12)
            payload['gift'] = True
        if a.handoff.get('order_tab'):
            payload['tab'] = str(a.handoff.get('order_tab'))
        elif script == 'checkout_enter_lotteon' and profile:
            # 롯데온 구매는 주문서 탭 id 를 넘기지 않는다 — 활성 탭이 사람이 열어 둔 다른 계정 주문서(나이키 덩크 230)여서
            # 그 주문서로 L.PAY 결제를 시도했다(실기 2026-11-04). 이 계정 프로필의 주문서 탭이 하나일 때만 그것을 쓴다
            try:
                sheets = [
                    t
                    for t in json.loads(self.tool('list_tabs'))
                    if isinstance(t, dict)
                    and 'orderSheet' in str(t.get('url') or '')
                    and same_profile(t.get('profile'), profile)
                ]
            except (AgentFailure, ValueError):
                sheets = []
            if len(sheets) > 1:
                # 같은 계정 주문서가 여럿이면 화면 글자로 이 주문(상품·옵션)과 맞는 것만 남긴다 — 구매 진입(샵백)이 같은 상품
                # 주문서를 두 번 열어 결제를 멈췄다(실기 2026-11-14 21315225767713299 나이키 요가 팬츠).
                # 맞는 주문서가 여럿이면 모두 같은 상품·옵션이라 어느 것을 결제해도 이 주문이다 — 마지막 것을 쓴다
                fitting = []
                for sheet in sheets:
                    try:
                        self.tool('switch_tab', id=str(sheet.get('id')))
                        text = self.tool('get_page')
                    except AgentFailure:
                        continue
                    if (
                        order_form_mismatch(
                            text,
                            expect_name(a),
                            a.order.option,
                            str(a.handoff.get('selected') or ''),
                            site_name=str(a.handoff.get('product_name') or ''),
                            product_no=str(a.handoff.get('product_no') or '')
                            or product_no_of(a.order.product_url),
                            trust_site=bool(a.handoff.get('product_name')),
                        )
                        is None
                    ):
                        fitting.append(sheet)
                if fitting:
                    self.note(
                        '결제창',
                        f'같은 계정 주문서 {len(sheets)}개 중 이 주문과 맞는 {len(fitting)}개 — 마지막 것을 쓴다',
                    )
                    sheets = fitting[-1:]
            if len(sheets) != 1:
                raise AgentFailure(
                    'needs_ai',
                    f'이 계정({profile}) 롯데온 주문서 탭이 {len(sheets)}개 — 어느 주문서인지 몰라 결제하지 않는다',
                    FailReason.UNKNOWN,
                )
            payload['tab'] = str(sheets[0].get('id'))
        elif script == 'checkout_enter_29cm' and not a.dry_run:
            # 구매 핸드오프에 주문서 탭 id 가 빠진 경우(실기 2026-10-20 29CM 2770: no tab 4회) — 열린 탭 중
            # 주문서(checkout) 주소가 하나뿐이면 그것을 쓴다. 여럿이면 짐작하지 않는다
            try:
                listed_tabs = self.tool('list_tabs')
            except AgentFailure:
                listed_tabs = '[]'
            found_tab = single_order_tab(listed_tabs, profile or None, host='29cm.co.kr')
            if found_tab:
                payload['tab'] = found_tab
                self.note('결제창', f'핸드오프에 주문서 탭이 없어 열린 탭에서 찾았다({found_tab})')
            else:
                # 왜 못 찾았는지 남긴다 — 주문서 탭 수·종류·프로필(주소는 경로만)
                try:
                    seen = [
                        f'{t.get("kind")}:{t.get("profile")}:{urlsplit(str(t.get("url") or "")).path[:30]}'
                        for t in json.loads(listed_tabs)
                        if isinstance(t, dict)
                        and _ORDER_FORM_URL_RE.search(str(t.get('url') or ''))
                    ]
                except ValueError:
                    seen = []
                self.note('결제창', f'주문서 탭 못 고름 — 후보 {len(seen)}개 {seen[:4]}')
        if script == 'checkout_enter_lotteon' and payload.get('tab') and not a.dry_run:
            # 뒤에 가려진 탭은 화면을 그리지 않아 L.PAY 비밀번호 창이 투명한 채 멈추고 숫자판 크기가 0 이 된다
            # (실기 2026-11-11 21315224549733299: 'target is not a secret input' 10회). 결제 직전에 앞으로 올린다.
            # 구매 핸드오프가 준 탭이든 찾은 탭이든 같게 올린다(처음엔 찾은 탭 분기에만 넣어 실행되지 않았다)
            try:
                self.note('결제창', self.tool('reveal_tab', id=str(payload['tab']))[:80])
            except AgentFailure as e:
                self.note('결제창', f'주문서 탭 앞으로 올리기 실패: {e.reason[:60]}')
        # 결제창 진입은 AI 수리 대상이 아니다 — 비밀번호 없는 간편결제(무신사페이 카드 등)는 '결제하기' 한 번에
        # 결제가 끝난다(실기 2026-09-24: 수리 시험 중 결제하기 클릭으로 실결제 발생). 실패하면 사람에게 넘긴다
        self._sheet_tab = str(payload.get('tab') or '')
        # 롯데온 결제 진입은 L.POINT '전액사용'을 누른다 — 네이버 창이 같은 탭에서 열려 나중엔 주문서를 못 읽으니 지금 잔액을 적어 둔다
        self._lpoint = 0
        if script == 'checkout_enter_lotteon' and self._sheet_tab:
            try:
                self.tool('switch_tab', id=self._sheet_tab)
                lp = re.search(
                    r'L\.?POINT\s*([\d,]+)\s*P\s*전액사용',
                    re.sub(r'\s+', ' ', self.tool('get_page')),
                )
                self._lpoint = int(lp.group(1).replace(',', '')) if lp else 0
                if self._lpoint and str(payload.get('card') or '').startswith(('카카오', '간편')):
                    # 카드 즉시할인은 주문금액 최소 조건이 있어 포인트를 쓰면 10%가 5%로 내려가거나 없어진다 — 결제 진입이
                    # 이때는 '전액사용'을 누르지 않는다(실기 2026-11-17 롯데온 컨버스·아디다스: 카카오페이 카드 할인없음·결제액>견적)
                    self.note(
                        'L.POINT',
                        f'주문서 보유 {self._lpoint:,}P — 카드 즉시할인 유지를 위해 쓰지 않는다',
                    )
                    self._lpoint = 0
                if self._lpoint:
                    self.note(
                        'L.POINT', f'주문서 보유 {self._lpoint:,}P — 결제 진입이 전액 사용한다'
                    )
            except AgentFailure:
                self._lpoint = 0
        if not a.dry_run:
            self._capture_purchase(a, self._sheet_tab)
        self._record_pay_attempt(a)  # 결제 버튼을 누르는 스크립트 직전 — 이 뒤로는 돈이 나갈 수 있다
        raw_enter = self.tool(
            'run_script', name=script, args=json.dumps(payload, ensure_ascii=False)
        )
        body_enter, enter_dialogs = split_page_dialogs(raw_enter)
        if enter_dialogs:
            # 결제하기 뒤 뜬 경고창 — 결제창이 안 뜬 이유인 경우가 많다(예전엔 버려서 원인을 몰랐다)
            self.note('결제창 경고', mask_text(' | '.join(enter_dialogs)[:300]))
        try:
            parsed_enter = json.loads(body_enter)
        except ValueError:
            parsed_enter = None
        entered: dict[str, object] = (
            parsed_enter
            if isinstance(parsed_enter, dict)
            else {'ok': False, 'note': raw_enter[:120]}
        )
        self.note('결제창', mask_text(json.dumps(entered, ensure_ascii=False)[:400]))
        if entered.get('naver_card_required') and not a.dry_run:
            if self._prepare_naver_card(a):
                return self._confirm_paid(a, card)
            entered['ok'] = True
        if not entered.get('ok') and 'timed out' in str(entered.get('note') or ''):
            # 결제창 스크립트가 시간 초과로 끊겨도 앱 안에서는 계속 돌아 결제가 끝날 수 있다(실기 2026-11-04 롯데온
            # 4065·4070: '시간 초과' 로 기록한 뒤 L.PAY 결제 완료 → 재시도가 같은 상품을 또 사려 했다). 완료 화면을 찾아보고,
            # 없으면 결제 여부 미확정으로 멈춘다 — 자동 재시도 금지
            for _ in range(12):
                try:
                    listed = json.loads(self.tool('list_tabs'))
                except (AgentFailure, ValueError):
                    listed = []
                if self._done_tab(a, listed, str(profile or '')):
                    self.note(
                        '결제창', '스크립트 시간 초과 뒤 주문 완료 화면 확인 — 결제 확인으로 간다'
                    )
                    return self._confirm_paid(a, card)
                self.tool('wait', ms=5000)
            raise AgentFailure(
                'needs_ai',
                '결제창 스크립트 시간 초과 — 결제 여부 미확정(소싱처 주문내역 확인 전 재결제 금지)',
                FailReason.PAY_INTERRUPTED,
            )
        if not entered.get('ok'):
            # 결제하기를 못 눌렀다 — 비밀번호 단계로 가지 않는다(실기: 수단을 못 찾고도 키패드를 찾다 거절)
            raise AgentFailure(
                'needs_ai',
                f'결제창을 열지 못했다: {mask_text(str(entered.get("error") or entered.get("note"))[:80])}'
                + (f' — {mask_text(str(entered.get("why"))[:160])}' if entered.get('why') else '')
                + (
                    f' — 경고창: {mask_text(" | ".join(enter_dialogs)[:120])}'
                    if enter_dialogs
                    else ''
                )
                + (
                    f' — 화면: {mask_text(str(entered.get("note"))[:160])}'
                    if entered.get('error') and entered.get('note')
                    else ''
                ),
                FailReason.UNKNOWN,
            )

        if entered.get('points_only') and not a.dry_run:
            # 포인트로 전액 결제 — 결제하기 한 번에 주문이 끝나 결제창·비밀번호가 없다(ABC 포인트 최대 사용, 사용자 2026-09-25).
            # 이미 결제된 화면 검사를 거치면 방금 끝난 주문을 재진입으로 오판하므로 바로 성공 확인으로 간다
            self.step('payer: 포인트 전액 결제 — 결제창 없음')
            return self._confirm_paid(a, card)

        issuer = direct_card_of(a)
        if a.dry_run and a.dry_run_digits > 0 and issuer:
            # 카드 직접 결제는 에이전트가 넣을 비밀번호 키패드가 없다(카드사 결제창은 사람이 승인) — 시험 입력도 없다
            self.step('payer: dry-run — 카드 직접 결제라 키패드 시험 없음')
            return AgentResult(
                status='ok',
                reason=f'dry-run: {issuer} 직접 결제 — 결제창 직전까지만 확인했다(키패드 시험 없음, 결제 안 함)',
                payload={'dry_run': True, 'paid': False, 'direct_card': issuer},
                evidence=tuple(self.evidence),
            )

        if a.dry_run and a.dry_run_digits > 0:
            # 키패드 시험 입력: 결제 비밀번호를 절반만 누르고 취소한다(결제는 하지 않는다)
            return self._dry_run_keypad(a, card, a.dry_run_digits)

        if a.dry_run:
            # 사용자 검토 전에는 여기까지만 한다(스펙 §10-1) — 부수효과 도구는 부르지 않는다
            self.step('payer: dry-run — 결제하지 않고 끝낸다')
            return AgentResult(
                status='ok',
                reason=f'dry-run: {card} 로 결제창까지만 확인했다',
                payload={'dry_run': True, 'paid': False},
                evidence=tuple(self.evidence),
            )

        # 폰 승인 전에 주문 상세를 딱 한 번 읽어 이미 결제됐는지 본다 — 재시작·재진입으로
        # 여기까지 다시 왔을 때 결제를 두 번 하지 않는다(리뷰 지적 — Critical 2 ③)
        self.step('payer: 이미 결제됐는지 확인')
        before = self.tool('get_page')
        try:
            listed = self.tool('list_tabs')
        except AgentFailure:
            listed = ''
        buy_src = default_sources().by_id(str(a.handoff.get('buy_source') or a.order.source))
        if looks_already_paid(listed, before, buy_src.login_host if buy_src else None):
            self.note('결제 전 확인', mask_text(before[:200]))
            raise AgentFailure(
                'needs_ai',
                '이미 결제된 화면이다 — 사람이 확인한다(재결제 금지)',
                FailReason.PAY_INTERRUPTED,
            )

        # 결제 금액이 없으면 무엇을 결제하는지도 모르는 것이다 — 시작 자체를 하지 않는다.
        # 앱 스키마(tools-phone.ts)가 양의 정수 amountKrw 를 요구한다(I7)
        amount = _amount_krw(a.handoff.get('cost'))
        if amount is None:
            raise AgentFailure(
                'needs_ai',
                '결제 금액을 모른다 — 확인 전에는 결제하지 않는다',
                FailReason.UNKNOWN,
            )

        if issuer:
            # 카드 직접 결제 — 카드사 결제창에서는 아무것도 누르지 않고 사람 승인(폰)을 기다린다
            return self._wait_direct_card(a, card, issuer, entered)

        # 신원정보 칸(주문자 연락처 등)은 사이트에 따라 있을 때만 채운다 — 무신사머니 결제창에는 없다(플레이북 §7)
        # 값은 앱이 직접 채운다 — 여기서는 어떤 비밀값도 보내거나 받지 않는다.
        found = self.tool('find_elements', query=IDENTITY_QUERY)
        element_id = _element_id(found)
        if element_id is not None:
            self.step('payer: 신원정보 입력')
            try:
                self.tool('fill_secret', elementId=element_id, itemType='identity')
            except AgentFailure as e:
                # 신원정보 칸이 아닌 요소가 잡힌 경우(실기: 무신사 주문서 "주문자" 글자) — 결제를 막지 않는다
                self.note('신원정보 입력', mask_text(f'건너뜀({e.reason[:80]})'))

        # 결제 앱은 사람이 지정하지 않는다 — 카드 이름 자체가 앱을 가리키면(예: 토스페이) 그것을,
        # 아니면 지금 뜬 결제창(팝업)의 호스트를 보고 정한다. phone_approve_payment 를 부르기
        # 직전에 판단해야 그사이 열린 결제창까지 본다
        self.step('payer: 결제 앱 확인')
        provider = _pay_provider(card)
        if provider is None:
            provider = self._provider_from_payment_popup()
        if provider in PC_PAY_PROVIDERS:
            # PC 결제창에서 비밀번호를 받는 결제(페이코) — 폰 승인이 아니라 웹 키패드 경로로 간다
            provider = None

        if provider == 'kakaopay' and _pay_provider(card) == 'kakaopay':
            # 카카오페이 PC 결제창은 QR/카톡결제 탭이다 — 카톡결제에 휴대폰·생년월일(키마스터 카카오페이 결제 항목)을 넣고
            # 결제요청을 눌러야 폰으로 결제 요청이 간다(사용자 2026-09-30 롯데온 카카오페이 머니)
            # 요청은 카카오톡 메시지로 온다 — 폰 카카오톡이 강제 종료 상태면 알림이 안 울리니 먼저 깨운다(2026-11-30)
            self._ensure_kakaotalk_reachable()
            kakao_front = self._kakao_talk_request(a)
            # 카카오페이 폰 화면은 하네스가 못 읽는다 — 자동 승인을 시도하지 않고 바로 사람에게 승인을 요청한다(사용자 규칙)
            if kakao_front:
                self._restore_kakao_tab(*kakao_front)
            return self._wait_human_kakao(a, card, '사람 승인 방식')
        else:
            kakao_front = None

        if provider == 'toss' and _pay_provider(card) == 'toss':
            # 토스페이 PC 결제창은 휴대폰번호·생년월일을 넣어야 폰으로 알림이 간다 — 알림 없이 폰에서 토스 앱만 열지 않는다
            self._toss_phone_request(a)

        if provider is not None:
            self.step('payer: 폰 승인')
            # 카드사(card_issuer)가 있으면 결제 앱 검색어로, 없고 카드 이름 자체가 결제 앱(예: 토스페이)이면 카드 아님
            card_hint = card_app_code(a.handoff.get('card_issuer')) or (
                None if _pay_provider(card) else card
            )
            # payAccount 는 앱 스키마상 네이버페이 전용이다. 사용자 결정 — 결제 앱이 쇼핑몰
            # 계정에 연결된 네이버 계정으로 스스로 고르게 두고, 어떤 provider 에도 payAccount 를
            # 넘기지 않는다(리뷰 지적 — Critical 1)
            try:
                approved = self.tool(
                    'phone_approve_payment',
                    provider=provider,
                    amountKrw=amount,
                    merchant=a.order.source,
                    methodLabel=card,
                    **({'card': card_hint} if card_hint else {}),
                )
            except AgentFailure as e:
                if not (kakao_front and any(w in e.reason for w in KAKAO_HUMAN_FALLBACK_WORDS)):
                    raise
                # 카카오페이 비밀번호 키패드를 앱이 못 읽었다(보안 키패드) — 결제창을 연 채 사람이 폰에서 비밀번호를
                # 넣기를 기다린다. 창을 닫고 멈추면 폰에서 승인해도 주문이 안 생긴다(실기 2026-09-30)
                self._restore_kakao_tab(*kakao_front)
                return self._wait_human_kakao(a, card, e.reason)
            self.note('폰 승인', mask_text(approved[:200]))
            if kakao_front:
                # 승인 동안 앞에 둔 소싱처 탭을 닫고, 카카오페이 결제창(승인 뒤 주문 완료로 넘어간다)으로 돌아간다
                self._restore_kakao_tab(*kakao_front)
            if any(m in approved for m in DECLINED_MARKERS):
                # 'refused:' 접두사 없는 과거 형식. 재시도 없음 — 그대로 사람에게 넘긴다(재결제 위험)
                raise AgentFailure(
                    'needs_ai',
                    f'폰 승인 실패: {mask_text(approved[:100])}',
                    FailReason.UNKNOWN,
                )
        else:
            # 결제 앱이 없다 — 사이트 자체 결제창(무신사머니 등)의 웹 키패드 경로. 비밀번호는 앱(fill_secret)이 누른다
            self.step('payer: 결제 앱 없음 — 웹 결제창 경로')
            self._web_pay(a)

        return self._confirm_paid(a, card)
