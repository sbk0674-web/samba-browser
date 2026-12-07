"""무신사머니 상품권 번호를 카카오톡 알림톡에서 읽어 지정 계정(edelvise06·cannonfort)에 등록한다.

사장님 지시(2026-12-01). 실행: `bash tmp/mvb/py.sh -m samba_agent.ops.money_voucher_redeem --stage <read|form|redeem>`

- (a) 임성희폰 카카오톡 '무신사스토어' 채팅방 → 알림톡 본문 끝 '■ 상품권 번호 : XXXX-XXXX-XXXX-XXXX' 를 uiautomator 로 읽는다.
  폰 잠금은 money_voucher_buy.PhoneLocks(하네스 phone.lock → 관제탑 열쇠, 급 'gift')를 잡고 읽는다.
  번호는 stdout·상태 파일·슬랙에 남기지 않는다(끝 4자리만). 이미 쓴 번호(끝 4자리)는 건너뛰고 가장 아래(최신) 번호를 쓴다.
- (b) PC 삼바브라우저 전용 창·레인(money-topup)에서 대상 계정 프로필로 무신사 마이페이지 → [무신사머니] →
  [등록/내역] → [상품권/포인트 교환권 등록하기](https://money.musinsapayments.com/voucher) → 번호 입력 → [등록하기].
  money.musinsapayments.com 은 직접 열면 계정에 따라 '로그인 세션을 찾을 수 없습니다'가 떠서(실기 2026-12-01 cannonfort)
  반드시 마이페이지 [무신사머니] 버튼으로 들어간다.
- (c) 대상 계정 등록내역의 상품권 번호 전체와 70,000원 충전 행을 대조한다. 잔액은 다음 장의 구매 여력을 정한다.

단계: read(번호 끝 4자리만 출력) / form(등록 화면까지 열고 닫음, 입력 안 함) / redeem(--account 필수).

링크로 보내기(사장님 지시 2026-12-01 — 알림톡이 9분 늦게 와 멈춘 뒤 기본 방식):
- 주문 상세의 [링크 공유하기]는 주문 상세 API(get_order_view)의 voucherLink(AppsFlyer onelink)를 줄여 클립보드에 넣을
  뿐이라(PC 앱에서는 클립보드에도 안 들어감, 실기 2026-12-01) 구매 계정 edelvise06 프로필로 주문 상세를 연 탭에서
  fetch_url 로 그 API 를 받아 af_web_dp(= https://www.musinsa.com/member/gate-payment/voucher/<토큰>)를 쓴다.
- 그 링크를 대상 계정 프로필로 열면 money.musinsapayments.com/voucher/external?transactionKey=… 등록 화면으로 넘어가고
  번호가 채워진 입력칸 + [등록하기] 가 나온다 → [등록하기] → 해당 계정의 상품권 상세에서 충전 내역을 확인한다.
- 링크(토큰)·transactionKey·번호 전체는 stdout·상태 파일·슬랙에 남기지 않는다(호스트·경로 앞부분, 끝 4자리만).
단계: link(--order, 링크 얻기만) / redeem-link(--order·--account 필수).
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import re
import sys
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import parse_qs, urlsplit

import httpx

from samba_agent.bridge.client import BridgeClient, BridgeError
from samba_agent.ops import money_voucher_buy as buy
from samba_agent.ops.masking import mask_text

log = logging.getLogger(__name__)

ROOT = buy.ROOT
STATE_PATH = ROOT / 'output' / 'money_voucher_redeem_state.json'
STATE_KEEP = 300

ACCOUNTS = ('edelvise06', 'cannonfort')
AMOUNT_KRW = buy.AMOUNT_KRW
TARGET_KRW = 2_000_000
CHANNEL = '무신사스토어'
REDEEM_URL = 'https://money.musinsapayments.com/voucher'
MYPAGE_URL = 'https://www.musinsa.com/mypage'
ORDER_DETAIL_URL = 'https://www.musinsa.com/order/order-detail/{no}'
ORDER_VIEW_URL = 'https://www.musinsa.com/order-service/my/order/get_order_view/{no}'
BUYER = buy.PROFILE  # 상품권은 항상 edelvise06 가 산다 — 주문 상세·링크는 이 프로필로 읽는다
TOOLS = ('run_js', 'list_tabs', 'close_tab', 'fetch_url')

# 선물 링크 — 무신사 게이트 주소(토큰 포함). 이 꼴이 아니면 쓰지 않는다
GATE_PREFIX = 'https://www.musinsa.com/member/gate-payment/voucher/'
GATE_RE = re.compile(r'^https://www\.musinsa\.com/member/gate-payment/voucher/[A-Za-z0-9_-]{8,}$')
ORDER_NO_RE = re.compile(r'^20\d{16}$')
LINK_TRIES = 4  # 결제 직후 링크가 아직 없을 수 있어 몇 번 다시 읽는다
LINK_GAP_S = 10.0
# 문구에 섞일 수 있는 링크 토큰·transactionKey — 가린다
_GATE_TOKEN_RE = re.compile(r'(gate-payment/voucher/)[^\s"\'?#&]+')
_TX_KEY_RE = re.compile(r'(transactionKey=)[^\s"\'&#]+')
_ONELINK_RE = re.compile(r'https?://musinsa\.onelink\.me/\S+')

# 알림톡 본문의 상품권 번호 — '■ 상품권 번호 :  XXXX-XXXX-XXXX-XXXX'
VOUCHER_RE = re.compile(r'상품권\s*번호\s*:?\s*([0-9A-Za-z]{4}(?:\s*-\s*[0-9A-Za-z]{4}){3})')
# 로그·화면 문구에 섞여 나올 수 있는 번호 꼴(하이픈 있든 없든) — 가린다
_ANY_NUMBER_RE = re.compile(r'\b[0-9A-Za-z]{4}(?:-?[0-9A-Za-z]{4}){3}\b')
ALIMTALK_RID = ':id/alimtalk_title'

# 폰 화면 — 720×1600(ssg_gift_accept 와 같은 기준)
TAB_BAR_MIN_Y = 1350
LIST_TRIES = 10
MAX_LIST_SWIPES = 4
DEFAULT_WAIT_S = 180.0
POLL_S = 10.0
BALANCE_TRIES = 3
BALANCE_GAP_S = 5.0

# 결과
R_READ = '읽음'
R_LINK = '링크 얻음'
R_FORM = '등록 화면 확인'
R_REDEEMED = '등록됨'
R_FAIL = '실패'
R_MISMATCH = '잔액 불일치'
R_ATTEMPT = '등록 시도중'  # 등록 버튼 누르기 직전 의도 기록(최종 기록이 이어 붙기 전까지 '눌렀는지 모름')
PHASE_INTENT = 'intent'
PHASE_FINAL = 'final'


class RedeemError(Exception):
    """이 실행을 멈출 사유(사람에게 넘길 한 줄, 번호 전체 없음)."""


# ───────────────────────── 순수 함수(단위 테스트 대상) ─────────────────────────


def normalize(number: str) -> str:
    """번호에서 하이픈·공백을 빼고 대문자로."""
    return re.sub(r'[^0-9A-Za-z]', '', number).upper()


def last4(number: str) -> str:
    return normalize(number)[-4:]


def mask_voucher(number: str) -> str:
    """'****-****-****-ABCD' — 끝 4자리만 보인다."""
    return '****-****-****-' + last4(number)


def scrub(text: str, numbers: Iterable[str] = ()) -> str:
    """문구에서 번호(넘긴 번호·번호 꼴)를 끝 4자리만 남기고 가린 뒤 개인정보도 가린다."""
    out = _ONELINK_RE.sub('https://musinsa.onelink.me/…', text)
    out = _GATE_TOKEN_RE.sub(r'\1…', out)
    out = _TX_KEY_RE.sub(r'\1…', out)
    for n in numbers:
        if not n:
            continue
        out = out.replace(n, mask_voucher(n)).replace(normalize(n), mask_voucher(n))
    out = _ANY_NUMBER_RE.sub(lambda m: mask_voucher(m.group(0)), out)
    return mask_text(out)


@dataclass(frozen=True)
class VoucherLink:
    """주문의 선물 링크. repr·str 에는 호스트·경로 앞부분만 나온다(토큰 없음)."""

    url: str = field(repr=False)
    order_no: str = ''
    state_text: str = ''
    share_enabled: bool = False

    @property
    def masked(self) -> str:
        return mask_link(self.url)

    def __str__(self) -> str:
        return self.masked

    def __repr__(self) -> str:
        return f'VoucherLink({self.masked}, order={self.order_no}, state={self.state_text!r})'


def mask_link(url: str) -> str:
    """'https://www.musinsa.com/member/gate-payment/voucher/…' — 토큰·쿼리는 뺀다."""
    s = urlsplit(url)
    if not s.scheme or not s.netloc:
        return '<링크 아님>'
    path = s.path
    if path.startswith('/member/gate-payment/voucher/'):
        path = '/member/gate-payment/voucher/'
    else:
        path = path[:20]
    return f'{s.scheme}://{s.netloc}{path}…'


def gate_url_from(raw: str) -> str | None:
    """voucherLink(onelink 또는 게이트 주소)에서 게이트 주소. 꼴이 다르면 None."""
    raw = (raw or '').strip()
    if GATE_RE.match(raw):
        return raw
    try:
        q = parse_qs(urlsplit(raw).query)
    except ValueError:
        return None
    for key in ('af_web_dp', 'af_ios_url'):
        for v in q.get(key, []):
            if GATE_RE.match(v.strip()):
                return v.strip()
    return None


def parse_order_view(data: dict[str, Any], order_no: str) -> VoucherLink:
    """주문 상세 API(get_order_view) JSON → 선물 링크. 링크가 없거나 꼴이 다르면 RedeemError(링크 없이)."""
    ol = data.get('orderList') if isinstance(data, dict) else None
    if not isinstance(ol, dict):
        raise RedeemError('주문 상세 응답에 orderList 없음(로그인·주문번호 확인)')
    if str(ol.get('orderNo') or '') != order_no:
        raise RedeemError('주문 상세 응답의 주문번호가 다름')
    opts = [o for o in ol.get('orderOptionList') or [] if isinstance(o, dict) and o.get('isDigitalVoucher')]
    if not opts:
        raise RedeemError('상품권 주문이 아님(isDigitalVoucher 없음)')
    o = opts[0]
    state = str(o.get('orderStateText') or '')
    btn = o.get('buttonStatus') if isinstance(o.get('buttonStatus'), dict) else {}
    share = bool(btn.get('digitalVoucherShareEnabled'))
    raw = str(o.get('voucherLink') or '')
    if not raw:
        raise RedeemError(f'선물 링크 없음(상태 {state or "?"}, 공유 방식 확인)')
    url = gate_url_from(raw)
    if url is None:
        raise RedeemError(f'선물 링크 꼴이 다름({mask_link(raw)})')
    return VoucherLink(url, order_no, state, share)


def decode_fetch(raw: str) -> dict[str, Any]:
    """fetch_url 응답({ok,b64,...} 또는 'HTTP 401' 같은 한 줄) → JSON dict. 실패는 RedeemError(본문 없이)."""
    import base64

    try:
        v = json.loads(raw)
    except ValueError:
        raise RedeemError(f'주문 상세 API 받기 실패: {scrub(raw)[:60]}') from None
    if not isinstance(v, dict) or not v.get('b64'):
        raise RedeemError('주문 상세 API 응답이 비었음')
    try:
        data = json.loads(base64.b64decode(str(v['b64'])).decode('utf-8'))
    except (ValueError, UnicodeDecodeError):
        raise RedeemError('주문 상세 API 응답이 JSON 이 아님(로그인 확인)') from None
    if not isinstance(data, dict):
        raise RedeemError('주문 상세 API 응답 꼴이 다름')
    return data


@dataclass(frozen=True)
class Voucher:
    """읽은 상품권 번호. repr·str 에는 끝 4자리만 나온다."""

    number: str = field(repr=False)
    y: int = 0

    @property
    def last4(self) -> str:
        return last4(self.number)

    @property
    def masked(self) -> str:
        return mask_voucher(self.number)

    def __str__(self) -> str:
        return self.masked

    def __repr__(self) -> str:
        return f'Voucher({self.masked}, y={self.y})'


class _NodeLike(Protocol):
    text: str
    desc: str
    rid: str
    x: int
    y: int


def find_vouchers(nodes: Iterable[_NodeLike]) -> list[Voucher]:
    """화면 요소에서 상품권 번호들 — 위(오래된 것)부터 아래(최신) 순. 같은 번호는 가장 아래 것 하나."""
    best: dict[str, Voucher] = {}
    for n in nodes:
        if n.y <= 0:
            continue
        for src in (n.text, n.desc):
            for m in VOUCHER_RE.finditer(src or ''):
                num = re.sub(r'\s+', '', m.group(1))
                key = normalize(num)
                if key not in best or best[key].y < n.y:
                    best[key] = Voucher(num, n.y)
    return sorted(best.values(), key=lambda v: v.y)


def pick_voucher(vouchers: Iterable[Voucher], used_last4: Iterable[str]) -> Voucher | None:
    """이미 쓴 번호(끝 4자리)에 없는 가장 아래(최신) 번호. 없으면 None."""
    used = {u.upper() for u in used_last4}
    fresh = [v for v in vouchers if v.last4 not in used]
    return max(fresh, key=lambda v: v.y) if fresh else None


def in_room(nodes: list[_NodeLike]) -> bool:
    """무신사스토어 채팅방 안인가 — 방 이름이 보이고 알림톡(제목 id 또는 상품권 번호)이 보인다. 아래 탭 막대는 없다."""
    if not any(n.text == CHANNEL for n in nodes):
        return False
    if chat_tab(nodes) is not None:
        return False
    return any(n.rid.endswith(ALIMTALK_RID) for n in nodes) or bool(find_vouchers(nodes))


def room_item(nodes: list[_NodeLike]) -> _NodeLike | None:
    """채팅 목록의 무신사스토어 줄(화면 안)."""
    from samba_agent.ops.ssg_gift_accept import SCREEN_BOTTOM, SCREEN_TOP

    return next((n for n in nodes if n.text == CHANNEL and SCREEN_TOP < n.y < SCREEN_BOTTOM), None)


def chat_tab(nodes: list[_NodeLike]) -> _NodeLike | None:
    """카카오톡 아래 탭 막대의 '채팅' 탭(설명·글자가 '채팅'으로 시작, 화면 아래쪽)."""
    for n in nodes:
        label = n.desc or n.text
        if n.y >= TAB_BAR_MIN_Y and label.startswith('채팅') and '오픈' not in label:
            return n
    return None


def judge_balance(
    before: int | None, after: int | None, amount: int = AMOUNT_KRW
) -> tuple[bool, str]:
    """등록 전·후 잔액으로 성공 판정 → (성공, 사유). 정확히 amount 만큼 늘어야 성공."""
    if before is None or after is None:
        return False, f'잔액을 못 읽음(전 {before}, 후 {after})'
    diff = after - before
    if diff == amount:
        return True, f'잔액 {before:,} → {after:,} (+{amount:,})'
    if diff == 0:
        return False, f'잔액 그대로 {before:,}원'
    return False, f'잔액 차이 {diff:+,}원(전 {before:,}, 후 {after:,}) ≠ +{amount:,}'


# ─── 상태 파일(쓴 번호 끝 4자리) ───


def registration_result(
    sub: dict, before: int, after: int | None, *, amount: int = AMOUNT_KRW
) -> tuple[bool, str]:
    if sub.get('clicked') is not True or sub.get('history_verified') is not True:
        return False, f'대상 계정의 상품권 등록내역에서 번호·충전 {amount:,}원을 확인하지 못함'
    if after is None:
        return True, f'상품권 등록내역 {amount:,}원 확인 · 현재 잔액 조회 실패'
    return True, f'상품권 등록내역 {amount:,}원 확인 · 잔액 {before:,} → {after:,}원'


def load_state(path: Path) -> dict[str, Any]:
    try:
        v = json.loads(path.read_text(encoding='utf-8'))
        if isinstance(v, dict) and isinstance(v.get('redeemed'), list):
            return v
    except (OSError, ValueError):
        pass
    return {'redeemed': []}


def record(path: Path, entry: dict[str, Any]) -> None:
    """등록 시도 한 건(끝 4자리·계정·결과)을 붙인다. 번호 전체는 넣지 않는다."""
    if 'last4' in entry and len(str(entry['last4'])) != 4:
        raise ValueError('상태 파일에는 끝 4자리만 남긴다')
    state = load_state(path)
    state['redeemed'] = [*state['redeemed'], dict(entry)][-STATE_KEEP:]
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding='utf-8')
    tmp.replace(path)


def used_from_state(state: dict[str, Any]) -> set[str]:
    """한 번이라도 등록을 눌러 본 번호(끝 4자리) — 다시 넣지 않는다."""
    return {
        str(r.get('last4')).upper()
        for r in state.get('redeemed', [])
        if r.get('submitted') and r.get('last4')
    }


def open_intents(state: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """등록 버튼을 누르기 직전에 남긴 '시도 의도'(phase=intent) 중 결과가 이어 붙지 않은 것 → {주문번호: 의도 항목}.

    누른 뒤 프로세스가 죽으면 최종 기록이 없어 여기 남는다 — 눌렀는지 모르는 상태라 같은 주문을 다시 제출하지 않는다.
    같은 주문의 뒤 항목(최종 기록·phase 없는 예전 항목)이 오면 그 의도는 닫힌 것이다.
    """
    open_: dict[str, dict[str, Any]] = {}
    for r in state.get('redeemed', []):
        no = str(r.get('order_no') or '')
        if not no:
            continue
        if r.get('phase') == PHASE_INTENT:
            open_[no] = r
        else:
            open_.pop(no, None)
    return open_


def orders_from_state(state: dict[str, Any]) -> set[str]:
    """링크로 한 번이라도 등록을 눌러 본(또는 누른 건지 모르는) 주문번호 — 같은 주문 링크로 다시 등록하지 않는다."""
    done = {
        str(r.get('order_no'))
        for r in state.get('redeemed', [])
        if r.get('submitted') and r.get('order_no')
    }
    return done | set(open_intents(state))


def discard_intent(path: Path, order_no: str) -> None:
    """등록 버튼을 안 눌렀음이 확인된 의도 항목만 지운다(그 주문의 열린 의도 하나). 못 지우면 열린 채 남아 안전하게 막는다."""
    state = load_state(path)
    rows = list(state['redeemed'])
    for i in range(len(rows) - 1, -1, -1):
        if str(rows[i].get('order_no') or '') == order_no and rows[i].get('phase') == PHASE_INTENT:
            del rows[i]
            break
    state['redeemed'] = rows
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding='utf-8')
    tmp.replace(path)


# ───────────────────────── 폰(카카오톡) ─────────────────────────


class _PhoneLike(Protocol):
    def nodes(self) -> list[Any]: ...
    def tap(self, x: int, y: int) -> None: ...
    def swipe_up(self) -> None: ...
    def key(self, code: str) -> None: ...
    def launch(self, package: str) -> None: ...


@dataclass
class KakaoReader:
    """카카오톡 무신사스토어 방에서 상품권 번호를 읽는다. 폰 잠금은 바깥(hold)에서 잡는다."""

    phone: _PhoneLike
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic

    def open_room(self) -> list[Any]:
        from samba_agent.ops.ssg_gift_accept import KAKAO

        self.phone.launch(KAKAO)
        self.sleep(3)
        # 새로 뜰 때 목록이 나오기까지 10~20초(ssg_gift_accept 실기 2026-10-06) — 방·목록·탭 막대가 보일 때까지 기다린다
        end = self.clock() + 30
        nodes = self.phone.nodes()
        while not (in_room(nodes) or room_item(nodes) or chat_tab(nodes)) and self.clock() < end:
            self.sleep(2)
            nodes = self.phone.nodes()
        tapped_tab = False
        swipes = 0
        for _ in range(LIST_TRIES):
            if in_room(nodes):
                return nodes
            item = room_item(nodes)
            tab = chat_tab(nodes)
            if item is not None and tab is not None:
                # 목록(아래 탭 막대가 있다)에서 방 줄을 찾았다
                self.phone.tap(item.x, item.y)
                self.sleep(3)
            elif tab is not None and not tapped_tab:
                # 친구 탭 등에 있으면 채팅 탭으로(친구 목록의 채널 줄을 누르면 프로필이 열린다)
                self.phone.tap(tab.x, tab.y)
                tapped_tab = True
                self.sleep(2)
            elif tab is not None:
                if swipes >= MAX_LIST_SWIPES:
                    raise RedeemError(
                        f'카카오톡 채팅 목록에서 {CHANNEL} 방을 {swipes}번 내려도 못 찾음'
                    )
                self.phone.swipe_up()
                swipes += 1
                self.sleep(1.5)
            else:
                # 다른 방·인앱 브라우저 — 뒤로 가서 목록을 찾는다
                self.phone.key('4')
                self.sleep(1.5)
            nodes = self.phone.nodes()
        if in_room(nodes):
            return nodes
        raise RedeemError(f'카카오톡 {CHANNEL} 방을 못 엶')

    def read_all(self) -> list[Voucher]:
        """방을 열고 지금 화면의 번호들(기다리지 않음)."""
        try:
            return find_vouchers(self.open_room())
        finally:
            self.leave()

    def wait_new(self, used_last4: Iterable[str], wait_s: float = DEFAULT_WAIT_S) -> Voucher:
        """방을 열고, 쓴 번호에 없는 가장 아래 번호가 보일 때까지(최대 wait_s) 기다린다."""
        used = {u.upper() for u in used_last4}
        try:
            nodes = self.open_room()
            end = self.clock() + wait_s
            v = pick_voucher(find_vouchers(nodes), used)
            while v is None and self.clock() < end:
                self.sleep(POLL_S)
                v = pick_voucher(find_vouchers(self.phone.nodes()), used)
            if v is None:
                raise RedeemError(
                    f'{int(wait_s)}초 안에 새 상품권 번호 알림톡이 안 보임(쓴 번호 {len(used)}개 제외)'
                )
            return v
        finally:
            self.leave()

    def leave(self) -> None:
        """카카오톡을 홈으로 내린다 — 다음 결제 승인이 이 화면에 막히지 않게."""
        with contextlib.suppress(Exception):
            self.phone.key('3')  # HOME


def make_phone_locks(note: str) -> buy.PhoneLocks:
    from samba_agent.ops.ssg_gift_accept import PHONE_BUSY, pay_phone

    return buy.PhoneLocks(
        shared=buy._load_shared_lock(),
        harness=PHONE_BUSY,
        serial=pay_phone(),
        owner=f'money-voucher-redeem:{os.getpid()}:0',
        note=note,
        priority='gift',
    )


def make_kakao_reader() -> KakaoReader:
    from samba_agent.ops.ssg_gift_accept import DEFAULT_ADB, DEFAULT_PHONE, Phone, find_phone_serial

    adb = os.environ.get('SAMBA_ADB') or DEFAULT_ADB
    serial = find_phone_serial(adb, os.environ.get('SAMBA_PAY_PHONE') or DEFAULT_PHONE)
    if serial is None:
        raise RedeemError('임성희폰을 adb 에서 못 찾음')
    return KakaoReader(Phone(adb, serial))


@dataclass
class PhoneSide:
    """잠금 → 카카오톡 읽기. 테스트는 reader_factory·locks 를 가짜로 넣는다."""

    reader_factory: Callable[[], KakaoReader] = make_kakao_reader
    locks: buy.PhoneLocks | None = None

    def _hold(self) -> contextlib.AbstractContextManager[None]:
        return self.locks.hold() if self.locks is not None else contextlib.nullcontext()

    def read_all(self) -> list[Voucher]:
        try:
            with self._hold():
                return self.reader_factory().read_all()
        except buy.Abort as e:
            raise RedeemError(str(e)) from e

    def wait_new(self, used_last4: Iterable[str], wait_s: float = DEFAULT_WAIT_S) -> Voucher:
        from samba_agent.ops.ssg_gift_accept import GiftAcceptError

        try:
            with self._hold():
                return self.reader_factory().wait_new(used_last4, wait_s)
        except buy.Abort as e:
            raise RedeemError(str(e)) from e
        except GiftAcceptError as e:  # 폰 관제탑 양보(PhoneYield) 등
            raise RedeemError(f'폰 작업 중단: {e}') from e


# ───────────────────────── PC 등록 화면(run_js) ─────────────────────────

# 마이페이지 → [무신사머니 N원] → [등록/내역] → [상품권/포인트 교환권 등록하기]. 개인정보·번호는 돌려주지 않는다
_OPEN_FORM_JS = r"""
const id = (String(await tabs.open({url:__URL__, profile:__PROFILE__})).match(/tab (\S+)/)||[])[1]
if (!id) return JSON.stringify({ok:false, why:'탭 열기 실패'})
await tabs.switch(id)
try { await page.waitFor('무신사머니', 12000) } catch(e) {}
await sleep(800)
const T = async () => String((await page.get({interactive:1})).tree||'')
const waitUrl = async (re, ms) => { const end = Date.now() + ms; while (Date.now() < end) { if (re.test(String(await page.url()))) return true; await sleep(700) } return re.test(String(await page.url())) }
let tr = await T()
if (!/로그아웃/.test(tr)) return JSON.stringify({ok:false, tab:id, why:'로그인 안 됨(로그아웃 링크 없음)'})
const steps = [
  [/^\[(\d+)\] button "무신사머니\s+[\d,]+\s*원"/m, '마이페이지 무신사머니 버튼', /money\.musinsapayments\.com\/?(\?|#|$)/],
  [/^\[(\d+)\] link "등록\/내역"/m, '등록/내역 링크', /money\.musinsapayments\.com\/voucher\/history/],
  [/^\[(\d+)\] (?:link|button) "무신사머니 상품권\/포인트 교환권 등록하기"/m, '등록하기 화면 링크', /money\.musinsapayments\.com\/voucher\/?(\?|#|$)/],
]
for (const [re, label, urlRe] of steps) {
  let m = null
  for (let k = 0; k < 8 && !m; k++) { tr = await T(); m = tr.match(re); if (!m) await sleep(1000) }
  if (!m) return JSON.stringify({ok:false, tab:id, why:label + ' 없음', url:String(await page.url())})
  await page.click(parseInt(m[1]))
  if (!(await waitUrl(urlRe, 15000))) return JSON.stringify({ok:false, tab:id, why:label + ' 뒤 주소가 다름', url:String(await page.url())})
  await sleep(1500)
}
let box = null, btn = null
for (let k = 0; k < 8 && !(box && btn); k++) {
  tr = await T()
  box = tr.match(/^\[(\d+)\] textbox "상품권\/포인트 교환권 번호를 입력해주세요"/m)
  btn = tr.match(/^\[(\d+)\] button "등록하기"/m)
  if (!(box && btn)) await sleep(1000)
}
const url = String(await page.url())
if (/\/error\//.test(url)) return JSON.stringify({ok:false, tab:id, why:'무신사머니 오류 화면', url})
return JSON.stringify({ok: !!(box && btn), tab:id, url, box: !!box, button: !!btn, why: (box && btn) ? '' : '입력칸·등록하기 버튼 없음'})
"""

# 대상 프로필 등록내역의 상품권 상세에서 번호 전체·액면·실제 충전 행을 대조한다.
# 번호는 브릿지 안에서만 비교하고 확인 여부만 돌려준다.
_HISTORY_JS = r"""
async function historyVerified(profile, number) {
  const norm = s => String(s).replace(/-/g, '').toUpperCase()
  if (!/^[A-Z0-9]{16}$/.test(norm(number))) return false
  const history = 'https://money.musinsapayments.com/voucher/history'
  const tree = async () => String((await page.get({})).tree || '')
  // 최신 등록은 맨 앞이다. 동시에 다른 장이 들어오거나 목록 반영이 늦은 경우 한 번 더 읽는다.
  for (const index of [0, 0, 1]) {
    let id
    try {
      id = (String(await tabs.open({url:history, profile})).match(/tab (\S+)/)||[])[1]
      if (!id) return false
      await tabs.switch(id)
      await page.waitFor('무신사머니 7만원 상품권', 2200)
      const tab = (await tabs.list()).find(t => String(t.id) === id)
      if (!tab || tab.profile !== profile || String(await page.url()).split(/[?#]/)[0] !== history) return false
      const rows = [...(await tree()).matchAll(/^\[(\d+)\] clickable "무신사머니 7만원 상품권"/gm)]
      if (!rows[index]) continue
      await page.click(Number(rows[index][1]))
      await page.waitFor('상품권 번호', 2200)
      if (!/^https:\/\/money\.musinsapayments\.com\/voucher\/detail(?:[/?#]|$)/.test(String(await page.url()))) continue
      const body = ((await tree()).split('PAGE TEXT:')[1] || '').replace(/\s+/g, ' ')
      const serial = body.match(/상품권 번호\s+([A-Za-z0-9]{4}(?:-[A-Za-z0-9]{4}){3})(?=\s|$)/)
      if (serial && norm(serial[1]) === norm(number) && /상품권 금액\s+70,000원/.test(body)
          && /무신사머니 7만원 상품권 충전\s*•\s*\d{2}\.\d{2}\.\d{2}\s+\d{2}:\d{2}\s+\+70,000원/.test(body)) return true
    } catch (e) {
      // 등록/내역 조회만 다시 시도한다.
    } finally {
      if (id) { try { await tabs.close(id) } catch (e) {} }
    }
  }
  return false
}
"""


def history_script(amount: int) -> str:
    """등록내역에서 확인할 상품명과 액면을 구매한 금액권과 일치시킨다."""
    from samba_agent.ops.money_voucher_selection import product_for

    if product_for(amount) is None:
        raise ValueError('지원하지 않는 상품권 금액')
    return _HISTORY_JS.replace('7만원', f'{amount // 10_000}만원').replace('70,000', f'{amount:,}')

# 번호 입력(엔터 없이) → 되읽어 같은지 확인 → 등록 → 대상 프로필 등록/내역 대조
_SUBMIT_JS = r"""
const TAB = __TAB__, NUM = __NUM__
await tabs.switch(TAB)
const T = async () => String((await page.get({interactive:1})).tree||'')
const norm = s => String(s||'').replace(/[^0-9A-Za-z]/g, '').toUpperCase()
const hide = s => String(s||'').replace(/[0-9A-Za-z]{4}(-?[0-9A-Za-z]{4}){3}/g, '<번호>')
if (!/money\.musinsapayments\.com\/voucher\/?(\?|#|$)/.test(String(await page.url()))) return JSON.stringify({ok:false, clicked:false, why:'등록 화면이 아님'})
let tr = await T()
const box = tr.match(/^\[(\d+)\] textbox "상품권\/포인트 교환권 번호를 입력해주세요"/m)
if (!box) return JSON.stringify({ok:false, clicked:false, why:'번호 입력칸 없음'})
await page.type(parseInt(box[1]), NUM, false)
await sleep(800)
tr = await T()
const v = (tr.match(/textbox "상품권\/포인트 교환권 번호를 입력해주세요" value="([^"]*)"/)||[])[1] || ''
if (norm(v) !== norm(NUM)) return JSON.stringify({ok:false, clicked:false, why:'입력값 되읽기 불일치', len:v.length})
const btn = tr.match(/^\[(\d+)\] button "등록하기"/m)
if (!btn) return JSON.stringify({ok:false, clicked:false, why:'등록하기 버튼 없음'})
const hadOk = /^\[\d+\] button "확인"/m.test(tr)
await page.click(parseInt(btn[1]))
await sleep(3000)
tr = await T()
let confirm = false
const c = tr.match(/^\[(\d+)\] button "확인"/m)
if (c && !hadOk) { await page.click(parseInt(c[1])); confirm = true; await sleep(2500) }
const tx = (String((await page.get({})).tree||'').split('PAGE TEXT:')[1]||'').replace(/\s+/g, ' ')
const history_verified = await historyVerified(__PROFILE__, NUM)
return JSON.stringify({ok:true, clicked:true, confirm, history_verified, msg: hide(tx).slice(0, 200)})
"""


# 구매 계정으로 주문 상세를 연다(fetch_url 이 이 탭 안에서 같은 출처로 주문 상세 API 를 받게)
_DETAIL_OPEN_JS = r"""
const id = (String(await tabs.open({url:__URL__, profile:__PROFILE__})).match(/tab (\S+)/)||[])[1]
if (!id) return JSON.stringify({ok:false, why:'탭 열기 실패'})
await tabs.switch(id)
try { await page.waitFor(/주문 상세|주문번호/, 12000) } catch(e) {}
await sleep(800)
const tr = String((await page.get({interactive:1})).tree||'')
if (!/로그아웃/.test(tr)) return JSON.stringify({ok:false, tab:id, why:'로그인 안 됨(로그아웃 링크 없음)'})
return JSON.stringify({ok:true, tab:id})
"""

# 선물 링크를 대상 계정 프로필로 연다 → 등록 화면(번호가 채워진 칸 + [등록하기]) → [등록하기] → (확인 창이면 [확인]).
# 링크·transactionKey·번호는 돌려주지 않는다(끝 4자리만)
_LINK_SUBMIT_JS = r"""
const LINK = __LINK__, PROFILE = __PROFILE__
const hide = s => String(s||'').replace(/(gate-payment\/voucher\/)[^\s"'?#&]+/g, '$1…').replace(/(transactionKey=)[^\s"'&#]+/g, '$1…').replace(/[0-9A-Za-z]{4}(-?[0-9A-Za-z]{4}){3}/g, '<번호>')
const bare = u => String(u||'').replace(/[?#].*$/, '')
const T = async () => String((await page.get({interactive:1})).tree||'')
const TX = async () => (String((await page.get({})).tree||'').split('PAGE TEXT:')[1]||'').replace(/\s+/g, ' ')
const id = (String(await tabs.open({url:LINK, profile:PROFILE})).match(/tab (\S+)/)||[])[1]
if (!id) return JSON.stringify({ok:false, clicked:false, why:'탭 열기 실패'})
await tabs.switch(id)
try { await page.waitFor('등록하기', 15000) } catch(e) {}
await sleep(1000)
let url = String(await page.url())
let tr = await T()
if (!/money\.musinsapayments\.com\/voucher\/external/.test(url)) return JSON.stringify({ok:false, clicked:false, tab:id, why:'링크가 등록 화면으로 안 넘어감', url:bare(url), msg:hide(await TX()).slice(0, 200)})
let box = null, btn = null
for (let k = 0; k < 8 && !(box && btn); k++) {
  box = tr.match(/^\[(\d+)\] textbox[^\n]*? value="([^"]*)"/m)
  btn = tr.match(/^\[(\d+)\] button "등록하기"/m)
  if (!(box && btn)) { await sleep(1000); tr = await T() }
}
const num = box ? box[2].replace(/[^0-9A-Za-z]/g, '') : ''
if (!box || num.length < 12) return JSON.stringify({ok:false, clicked:false, tab:id, why:'번호가 채워진 입력칸 없음', len:num.length, url:bare(url), msg:hide(await TX()).slice(0, 200)})
if (!btn) return JSON.stringify({ok:false, clicked:false, tab:id, why:'등록하기 버튼 없음', url:bare(url)})
const last4 = num.slice(-4).toUpperCase()
const hadOk = /^\[\d+\] button "확인"/m.test(tr)
await page.click(parseInt(btn[1]))
await sleep(3000)
tr = await T()
let confirm = false
const c = tr.match(/^\[(\d+)\] button "확인"/m)
if (c && !hadOk) { await page.click(parseInt(c[1])); confirm = true; await sleep(2500) }
const msg = hide(await TX()).slice(0, 200)
const history_verified = await historyVerified(PROFILE, num)
return JSON.stringify({ok:true, clicked:true, confirm, tab:id, last4, history_verified, msg})
"""


# 주문내역 증명 읽기 — 구매 프로필로 새 탭을 열어(캐시 아님) 로그인·목록 문구·프로필을 관측한다. 읽기만 한다.
_ORDERS_PROOF_JS = r"""
const id = (String(await tabs.open({url:__URL__, profile:__BUYER__})).match(/tab (\S+)/)||[])[1]
if (!id) return JSON.stringify({ok:false})
try {
  await tabs.switch(id)
  let seen = false
  try { await page.waitFor(/주문 상세|주문 내역이 없/, 12000); seen = true } catch (e) {}
  await sleep(1000)
  const url = String(await page.url())
  const me = (await tabs.list()).find(t => String(t.id) === String(id))
  const prof = me && typeof me.profile === 'string' ? me.profile : null
  const t = String((await page.get({ selector: 'a[href*="order-detail"]' })).tree||'')
  const body = String((await page.get({})).tree||'')
  const nos = [...new Set([...t.matchAll(/order-detail\/(20\d{16})/g)].map(m => m[1]))]
  const onList = /musinsa\.com\/order\/order-list/.test(url)
  return JSON.stringify({ok: /로그아웃/.test(body) && onList && seen, fresh: onList && seen, profile: prof, nos})
} finally {
  try { await tabs.close(id) } catch (e) {}
}
"""


def balance_js(profile: str) -> str:
    from samba_agent.ops.money_alerts import MUSINSA_BALANCE_JS

    return 'const PROFILE=' + json.dumps(profile) + ';\n' + MUSINSA_BALANCE_JS


@dataclass
class Registrar:
    """전용 창·레인 브릿지로 잔액 읽기·등록 화면 열기·등록."""

    bridge: BridgeClient
    buyer: str = BUYER
    amount: int = AMOUNT_KRW

    def js(self, code: str) -> dict[str, Any]:
        return buy._json(self.bridge.call('run_js', code=code).result)

    def balance(self, account: str) -> int | None:
        try:
            v = self.js(balance_js(account))
        except BridgeError as e:
            log.warning('잔액 읽기 실패(%s): %s', account, e.reason)
            return None
        if v.get('verified') is not True:
            return None
        b = v.get('balance')
        return b if isinstance(b, int) and not isinstance(b, bool) and b >= 0 else None

    def open_form(self, account: str) -> dict[str, Any]:
        return self.js(buy._js(_OPEN_FORM_JS, URL=MYPAGE_URL, PROFILE=account))

    def submit(self, tab: str, number: str, account: str) -> dict[str, Any]:
        return self.js(buy._js(history_script(self.amount) + _SUBMIT_JS, TAB=tab, NUM=normalize(number), PROFILE=account))

    # ─ 링크로 보내기 ─
    def voucher_link(self, order_no: str) -> VoucherLink:
        """구매 계정 프로필로 주문 상세를 열고 그 탭에서 주문 상세 API 를 받아 선물 링크를 꺼낸다. 탭은 닫는다."""
        if not ORDER_NO_RE.match(order_no):
            raise RedeemError(f'주문번호 꼴이 다름: {order_no}')
        r = self.js(buy._js(_DETAIL_OPEN_JS, URL=ORDER_DETAIL_URL.format(no=order_no), PROFILE=self.buyer))
        tab = str(r.get('tab') or '')
        try:
            if not r.get('ok'):
                raise RedeemError(f'주문 상세: {r.get("why") or "알 수 없음"}')
            raw = self.bridge.call('fetch_url', url=ORDER_VIEW_URL.format(no=order_no)).result
            data = decode_fetch(raw)
            return parse_order_view(data, order_no)
        finally:
            if tab:
                with contextlib.suppress(BridgeError):
                    self.bridge.call('close_tab', id=tab)

    def submit_link(self, link: VoucherLink, account: str) -> dict[str, Any]:
        return self.js(buy._js(history_script(self.amount) + _LINK_SUBMIT_JS, LINK=link.url, PROFILE=account))

    def voucher_orders(self) -> list[str] | None:
        """구매 계정의 상품권 주문내역 번호들(못 읽으면 None) — 결과 모름 재판정용."""
        try:
            r = self.js(buy._js(buy._VOUCHER_LIST_JS, URL=buy.VOUCHER_LIST_URL, PROFILE=self.buyer))
        except BridgeError:
            return None
        if not r.get('ok'):
            return None
        return [str(n) for n in r.get('nos') or []]

    def voucher_orders_proof(self) -> dict[str, Any] | None:
        """상품권 주문내역을 새 탭으로 새로 읽고 {nos, account, fresh} 로 증명한다. 이상하면 None(fail closed).

        - account: 탭 목록에서 **관측한** 그 탭의 프로필이 BUYER 와 같을 때만 BUYER, 아니면 None(기대값을 되돌려주지 않는다).
        - fresh: 이 호출이 새로 연 탭이 주문내역 주소에서 '주문 상세/내역 없음' 문구와 로그아웃 링크까지 보였을 때만 True.
        """
        try:
            r = self.js(buy._js(_ORDERS_PROOF_JS, URL=buy.VOUCHER_LIST_URL, BUYER=self.buyer))
        except BridgeError:
            return None
        nos = r.get('nos')
        if r.get('ok') is not True or not isinstance(nos, list) or not all(isinstance(n, str) and ORDER_NO_RE.match(n) for n in nos):
            return None
        seen = r.get('profile')
        return {
            'nos': list(dict.fromkeys(nos)),
            'account': self.buyer if isinstance(seen, str) and seen == self.buyer else None,
            'fresh': r.get('fresh') is True,
        }

    def close_all(self) -> int:
        n = 0
        try:
            items = buy._json_list(self.bridge.call('list_tabs').result)
        except BridgeError:
            return 0
        for t in sorted(items, key=lambda x: 0 if x.get('kind') == 'popup' else 1):
            if t.get('id'):
                with contextlib.suppress(BridgeError):
                    self.bridge.call('close_tab', id=str(t['id']))
                    n += 1
        return n


@dataclass
class RedeemResult:
    ok: bool
    result: str
    reason: str = ''
    last4: str | None = None
    before: int | None = None
    after: int | None = None
    submitted: bool = False
    history_verified: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            'ok': self.ok,
            'result': self.result,
            'reason': self.reason,
            'last4': self.last4,
            'balance_before': self.before,
            'balance_after': self.after,
            'submitted': self.submitted,
            'history_verified': self.history_verified,
        }


def read_balance_after(
    reg: Registrar, account: str, before: int, sleep: Callable[[float], None] = time.sleep
) -> int | None:
    """등록 뒤 잔액 — 반영이 늦을 수 있어 바뀔 때까지 몇 번 다시 읽는다."""
    after: int | None = None
    for i in range(BALANCE_TRIES):
        if i:
            sleep(BALANCE_GAP_S)
        after = reg.balance(account)
        if after is not None and after != before:
            return after
    return after


def redeem_once(
    reg: Registrar,
    phone: PhoneSide,
    account: str,
    used_last4: Iterable[str],
    *,
    state_path: Path = STATE_PATH,
    wait_s: float = DEFAULT_WAIT_S,
    notify: buy.Notifier | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> RedeemResult:
    """번호 읽기 → 등록 전 잔액 → 입력·등록 → 등록내역 대조 → 현재 잔액."""
    if account not in ACCOUNTS:
        return RedeemResult(False, R_FAIL, f'모르는 계정 {account}')
    used = {u.upper() for u in used_last4} | used_from_state(load_state(state_path))
    try:
        v = phone.wait_new(used, wait_s)
    except RedeemError as e:
        return RedeemResult(False, R_FAIL, f'번호 읽기: {e}')
    before = reg.balance(account)
    if before is None:
        return RedeemResult(False, R_FAIL, '등록 전 잔액을 못 읽음 — 등록하지 않음', last4=v.last4)
    if before + AMOUNT_KRW > TARGET_KRW:
        return RedeemResult(False, R_FAIL, '현재 잔액에 7만원을 더하면 목표 초과 — 등록 보류', before=before)
    try:
        form = reg.open_form(account)
        if not form.get('ok'):
            return RedeemResult(
                False,
                R_FAIL,
                f'등록 화면: {form.get("why") or "알 수 없음"}',
                last4=v.last4,
                before=before,
            )
        sub = reg.submit(str(form.get('tab') or ''), v.number, account)
    except BridgeError as e:
        # 클릭 결과가 불확실한 번호는 제출 시도로 남겨 다시 넣지 않는다.
        sub = {'ok': False, 'clicked': None, 'why': f'브릿지: {e.reason}'}
    finally:
        reg.close_all()
    clicked = sub.get('clicked')
    if clicked is False:
        return RedeemResult(
            False,
            R_FAIL,
            f'입력·등록: {sub.get("why") or "알 수 없음"}(등록 안 누름)',
            last4=v.last4,
            before=before,
        )
    after = read_balance_after(reg, account, before, sleep)
    ok, why = registration_result(sub, before, after)
    msg = scrub(str(sub.get('msg') or ''), [v.number])[:120]
    res = RedeemResult(
        ok,
        R_REDEEMED if ok else R_MISMATCH,
        why + (f' · 화면: {msg}' if msg and not ok else ''),
        last4=v.last4,
        before=before,
        after=after,
        submitted=True,
        history_verified=sub.get('history_verified') is True,
    )
    record(
        state_path,
        {
            'at': buy.now_kst().isoformat(timespec='seconds'),
            'account': account,
            'last4': v.last4,
            'submitted': True,
            'result': res.result,
            'history_verified': res.history_verified,
            'before': before,
            'after': after,
        },
    )
    if notify is not None:
        notify.post(f'상품권 {v.masked} → {account} {res.result}: {why}')
    return res


def get_link(
    reg: Registrar,
    order_no: str,
    *,
    tries: int = LINK_TRIES,
    gap_s: float = LINK_GAP_S,
    sleep: Callable[[float], None] = time.sleep,
) -> VoucherLink:
    """선물 링크 — 결제 직후엔 아직 없을 수 있어 몇 번 다시 읽는다. 끝내 없으면 마지막 RedeemError."""
    last: Exception | None = None
    for i in range(max(1, tries)):
        if i:
            sleep(gap_s)
        try:
            return reg.voucher_link(order_no)
        except (RedeemError, BridgeError) as e:
            last = e
            log.warning('선물 링크 읽기 %d회 실패: %s', i + 1, scrub(str(e))[:120])
    if isinstance(last, BridgeError):
        raise RedeemError(f'선물 링크: 브릿지 {last.reason}') from last
    raise RedeemError(str(last) if last else '선물 링크 못 읽음')


def redeem_link_once(
    reg: Registrar,
    account: str,
    order_no: str,
    *,
    state_path: Path = STATE_PATH,
    notify: buy.Notifier | None = None,
    sleep: Callable[[float], None] = time.sleep,
    link_tries: int = LINK_TRIES,
    amount: int = AMOUNT_KRW,
) -> RedeemResult:
    """선물 링크 → 대상 계정 잔액 → 등록 → 해당 상품권 충전내역 대조 → 현재 잔액."""
    if account not in ACCOUNTS:
        return RedeemResult(False, R_FAIL, f'모르는 계정 {account}')
    if getattr(reg, 'amount', AMOUNT_KRW) != amount:
        return RedeemResult(False, R_FAIL, '구매 금액과 등록 확인 금액이 다름')
    if order_no in orders_from_state(load_state(state_path)):
        return RedeemResult(False, R_FAIL, f'주문 {order_no} 는 이미 등록을 눌러 봄 — 다시 하지 않음')
    try:
        link = get_link(reg, order_no, tries=link_tries, sleep=sleep)
    except RedeemError as e:
        return RedeemResult(False, R_FAIL, f'링크 얻기: {e}')
    if not link.share_enabled:
        return RedeemResult(
            False, R_FAIL, f'링크 공유가 꺼진 주문(상태 {link.state_text or "?"}) — 이미 등록됐을 수 있음'
        )
    before = reg.balance(account)
    if before is None:
        return RedeemResult(False, R_FAIL, '등록 전 잔액을 못 읽음 — 등록하지 않음')
    if before + amount > TARGET_KRW:
        return RedeemResult(False, R_FAIL, f'현재 잔액에 {amount:,}원을 더하면 목표 초과 — 등록 보류', before=before)
    # 누르기 '전에' 의도를 먼저 남긴다 — 누른 직후 프로세스가 죽어도 '눌렀을 수 있음'이 장부에 남아 다시 제출하지 않는다.
    # 의도를 못 남기면(디스크 오류 등) 누르지 않는다(fail closed)
    try:
        record(
            state_path,
            {
                'at': buy.now_kst().isoformat(timespec='seconds'),
                'via': 'link',
                'phase': PHASE_INTENT,
                'account': account,
                'order_no': order_no,
                'submitted': False,
                'result': R_ATTEMPT,
                'before': before,
                'amount': amount,
                'buyer': getattr(reg, 'buyer', BUYER),
            },
        )
    except OSError as e:
        return RedeemResult(False, R_FAIL, f'등록 의도 기록 실패 — 등록하지 않음({type(e).__name__})', before=before)
    try:
        sub = reg.submit_link(link, account)
    except BridgeError as e:
        # 클릭 결과가 불확실한 주문 링크는 다시 제출하지 않는다.
        sub = {'ok': False, 'clicked': None, 'why': f'브릿지: {e.reason}'}
    finally:
        reg.close_all()
    last4_seen = str(sub.get('last4') or '').upper() or None
    if last4_seen is not None and not re.fullmatch(r'[0-9A-Z]{4}', last4_seen):
        last4_seen = None
    if sub.get('clicked') is False:
        # 안 눌렀음이 확인됐다 — 의도를 지워 같은 주문을 다시 시도할 수 있게 한다(못 지우면 열린 채 남아 막는다)
        with contextlib.suppress(OSError):
            discard_intent(state_path, order_no)
        return RedeemResult(
            False,
            R_FAIL,
            f'링크 등록 화면: {sub.get("why") or "알 수 없음"}(등록 안 누름)'
            + (f' · 화면: {scrub(str(sub.get("msg")))[:100]}' if sub.get('msg') else ''),
            last4=last4_seen,
            before=before,
        )
    after = read_balance_after(reg, account, before, sleep)
    ok, why = registration_result(sub, before, after, amount=amount)
    msg = scrub(str(sub.get('msg') or ''))[:120]
    res = RedeemResult(
        ok,
        R_REDEEMED if ok else R_MISMATCH,
        why + (f' · 화면: {msg}' if msg and not ok else ''),
        last4=last4_seen,
        before=before,
        after=after,
        submitted=True,
        history_verified=sub.get('history_verified') is True,
    )
    entry: dict[str, Any] = {
        'at': buy.now_kst().isoformat(timespec='seconds'),
        'via': 'link',
        'phase': PHASE_FINAL,
        'account': account,
        'order_no': order_no,
        'submitted': True,
        'result': res.result,
        'history_verified': res.history_verified,
        'before': before,
        'after': after,
        'amount': amount,
        'buyer': getattr(reg, 'buyer', BUYER),
    }
    if last4_seen:
        entry['last4'] = last4_seen
    record(state_path, entry)
    if notify is not None:
        notify.post(f'주문 {order_no} 링크 상품권 → {account} {res.result}: {why}')
    return res


# ───────────────────────── 실행 ─────────────────────────


@contextlib.contextmanager
def window_session(slack: bool) -> Iterator[tuple[Registrar, buy.Notifier]]:
    """전용 창을 열고 (Registrar, Notifier) 를 준다. 끝나면 레인 탭·이 실행이 만든 창을 닫는다."""
    s = buy._settings()
    token = s.bridge_token.get_secret_value()
    base = s.bridge_url.rstrip('/')
    bridge = buy._WindowBridge(
        base, token, allowed=TOOLS, lane=buy.LANE, busy_retries=buy.BUSY_TRIES - 1, busy_wait_s=1.0
    )
    guard = buy.WindowGuard(base, token)
    reg = Registrar(bridge)
    notify = buy.Notifier(slack, s)
    try:
        guard.open()
        yield reg, notify
    finally:
        try:
            have = buy.WINDOW in guard.names()
        except httpx.HTTPError:
            have = False
        if have:
            reg.close_all()
            with contextlib.suppress(Exception):
                guard.close()
        bridge.close()


def _parse_used(raw: str | None) -> set[str]:
    out = set()
    for part in (raw or '').split(','):
        p = normalize(part)
        if len(p) == 4:
            out.add(p)
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description='무신사머니 상품권 번호 읽기·등록(카카오톡 알림톡 → 무신사머니)'
    )
    ap.add_argument(
        '--stage', required=True, choices=('read', 'form', 'redeem', 'link', 'redeem-link')
    )
    ap.add_argument(
        '--account',
        choices=ACCOUNTS,
        default=None,
        help='등록할 계정(redeem·redeem-link 필수, form 기본 edelvise06)',
    )
    ap.add_argument('--order', default=None, help='링크로 보낸 상품권 주문번호(link·redeem-link 필수)')
    ap.add_argument('--used', default='', help='이미 쓴 번호 끝 4자리(쉼표로)')
    ap.add_argument(
        '--wait-s', type=float, default=None, help='새 번호를 기다릴 초(redeem 기본 180, read 0)'
    )
    ap.add_argument('--no-phone-lock', action='store_true')
    ap.add_argument(
        '--slack', action=argparse.BooleanOptionalAction, default=None, help='기본: redeem 만 켜짐'
    )
    ap.add_argument('--state', default=str(STATE_PATH))
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    state_path = Path(a.state)
    summary: dict[str, Any] = {'stage': a.stage, 'account': a.account}
    used = _parse_used(a.used)
    code = 1

    def phone_side() -> PhoneSide:
        locks = None if a.no_phone_lock else make_phone_locks('무신사머니 상품권 번호 읽기')
        return PhoneSide(locks=locks)

    if a.stage in ('link', 'redeem-link'):
        summary['order'] = a.order
        if not a.order or not ORDER_NO_RE.match(a.order):
            summary.update(result=R_FAIL, reason='--order 필요(20으로 시작하는 18자리)')
            print(json.dumps(summary, ensure_ascii=False))
            return 2
        if a.stage == 'redeem-link' and not a.account:
            summary.update(result=R_FAIL, reason='--account 필요')
            print(json.dumps(summary, ensure_ascii=False))
            return 2

    try:
        if a.stage == 'link':
            with window_session(bool(a.slack)) as (reg, _n):
                link = get_link(reg, a.order, tries=1)
                summary.update(
                    result=R_LINK,
                    link=link.masked,
                    state_text=link.state_text,
                    share_enabled=link.share_enabled,
                )
                code = 0
        elif a.stage == 'redeem-link':
            slack = a.slack if a.slack is not None else True
            with window_session(slack) as (reg, notify):
                res = redeem_link_once(
                    reg, a.account, a.order, state_path=state_path, notify=notify
                )
                summary.update(res.as_dict())
                code = 0 if res.ok else (4 if res.submitted else 2)
                if not res.ok:
                    notify.post(f'링크 등록 실패(주문 {a.order}) — {res.reason}')
        elif a.stage == 'read':
            vs = phone_side().read_all()
            all_used = used | used_from_state(load_state(state_path))
            pick = pick_voucher(vs, all_used)
            summary.update(
                result=R_READ,
                seen_last4=[v.last4 for v in vs],
                pick_last4=pick.last4 if pick else None,
                used_last4=sorted(all_used),
            )
            code = 0
        elif a.stage == 'form':
            account = a.account or ACCOUNTS[0]
            summary['account'] = account
            with window_session(bool(a.slack)) as (reg, _n):
                form = reg.open_form(account)
                summary.update(
                    result=R_FORM if form.get('ok') else R_FAIL,
                    url=form.get('url'),
                    box=form.get('box'),
                    button=form.get('button'),
                    reason=form.get('why') or '',
                )
                code = 0 if form.get('ok') else 2
        else:
            if not a.account:
                summary.update(result=R_FAIL, reason='--account 필요')
                print(json.dumps(summary, ensure_ascii=False))
                return 2
            slack = a.slack if a.slack is not None else True
            with window_session(slack) as (reg, notify):
                res = redeem_once(
                    reg,
                    phone_side(),
                    a.account,
                    used,
                    state_path=state_path,
                    wait_s=DEFAULT_WAIT_S if a.wait_s is None else a.wait_s,
                    notify=notify,
                )
                summary.update(res.as_dict())
                code = 0 if res.ok else (4 if res.submitted else 2)
                if not res.ok:
                    notify.post(f'등록 실패 — {res.reason}')
    except RedeemError as e:
        summary.update(result=R_FAIL, reason=str(e))
        code = 2
    except Exception as e:  # noqa: BLE001 — 마지막 JSON 은 반드시 찍는다(번호는 가린다)
        summary.update(result=R_FAIL, reason=f'{type(e).__name__}: {scrub(str(e))[:120]}')
        code = 5
    print(json.dumps(summary, ensure_ascii=False))
    return code


if __name__ == '__main__':
    raise SystemExit(main())
