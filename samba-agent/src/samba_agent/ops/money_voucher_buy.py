"""무신사머니 7만원 상품권 1장을 edelvise06 계정·롯데카드(로카페이 앱카드)로 사는 단독 실행 스크립트.

사장님 지시(2026-11-30). 실행: `bash tmp/mvb/py.sh -m samba_agent.ops.money_voucher_buy --stage <checkout|popup|pay>`

- 전용 창(X-Samba-Window: money-topup)·전용 레인(X-Samba-Lane: money-topup)에서만 일한다 — 주문처리 창에 탭을 만들지 않는다.
- 결제하기 뒤 헥토파이낸셜(settlebank) 결제창이 뜨면 카드 승인 전이라 결제 안 된 것 → 창을 닫고 같은 주문서 탭을
  다시 확인(같은 탭·주소·금액·결제창 없음)한 뒤 결제하기를 다시(최대 5회). 거절·한도 안내·불확실한 상태면 다시 누르지 않는다.
- 롯데카드 창(sps.lottecard.co.kr)만 뜨면 로카페이 숫자코드 → phone_approve_payment(lottecard) → [결제 완료].
- 승인 단계에 들어간 뒤 결과를 모르면 절대 다시 결제하지 않는다 — 상품권 주문내역을 읽어 결제됨/안됨/확인불가로 남긴다.
- 결제 비밀번호는 다루지 않는다(폰 앱의 키마스터가 넣는다). 숫자코드는 stdout·상태 파일에 남기지 않는다.
- 로카페이 카드는 --card(기본 SKYPASS롯데 플래티넘 체크카드 — 사장님: 무신사머니는 스카이패스 카드)로 고른다.
  끝 4자리는 폰마다 달라 이름만 쓴다(앱이 이름으로 고른다, 2026-12-01).
- 폰은 환경변수 SAMBA_PAY_PHONE(상품권 채우기 --phone 이 넣는다), 없으면 임성희폰 — 잠금·디지로카 끄기·승인 모두 그 폰.
  결제 비밀번호는 --vault-provider(기본 other = 키마스터 롯데카드 계정의 결제 수단 '기타' = SKYPASS 카드) 항목 것을 쓴다.
- pay 단계는 승인 직전에 결제 폰 잠금(공용 phone-locks → 하네스 phone.lock)을 잡는다. 못 잡으면 결제하지 않고 중단.
- --dry-run-digits N: 결제 비밀번호를 N자리만 누르고 취소한다(결제 안 함) — 결과 '시험(결제 안 함)', 중복 방지 기록에 성공으로 남기지 않는다.
- 받는 분 이름·번호는 옵션 또는 환경변수 SAMBA_VOUCHER_RECIPIENT_NAME / SAMBA_VOUCHER_RECIPIENT_PHONE(옵션 우선).
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import json
import logging
import os
import re
import sys
import time
import uuid
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx

from samba_agent.agents.payer import _LOTTECARD_CODE_JS, _LOTTECARD_DONE_JS, DECLINED_MARKERS
from samba_agent.bridge.client import BridgeClient, BridgeError
from samba_agent.ops.masking import mask_text
from samba_agent.ops.source_audit import ordered_at

log = logging.getLogger(__name__)

KST = timezone(timedelta(hours=9))
ROOT = Path(__file__).resolve().parents[3]  # samba-agent/
STATE_PATH = ROOT / 'output' / 'money_voucher_state.json'

PRODUCT_URL = 'https://www.musinsa.com/products/4762611'
PRODUCT_NAME = '무신사머니 7만원 상품권'
PROFILE = 'edelvise06'
AMOUNT_KRW = 70_000
WINDOW = 'money-topup'
LANE = 'money-topup'
SLACK_CHANNEL = 'samba-wave'
# 상품권 주문내역(주문 내역 → 상품권 탭) — 주문번호 앞 14자리가 결제 시각(KST)
VOUCHER_LIST_URL = 'https://www.musinsa.com/order/order-list?fulfillmentTypeCode=V'

# 409 busy 는 1초 간격 최대 180회 — 다른 세션·하네스가 30초 넘게 쥐는 일이 잦아 30회로는 결제 직전 '중단'(2026-12-01 3번).
# busy(409)는 브릿지가 도구를 실행하지 않은 거절이라 다시 보내도 안전하다. 승인 단계의 다른 브릿지 오류는 그대로 '결과 모름'
BUSY_TRIES = 180
POPUP_WAIT_S = 20.0
DEFAULT_MAX_RETRIES = 5
COMPLETE_WAIT_S = 40.0  # 폰 승인 'ok' 뒤 주문 완료 화면을 기다리는 시간
POPUP_CLOSE_WAIT_S = 15.0  # 헥토 창을 닫은 뒤 결제창이 실제로 사라질 때까지 기다리는 최대 초(2026-12-01)
STATE_KEEP = 50

TOOLS = ('run_js', 'list_tabs', 'close_tab', 'switch_tab', 'phone_approve_payment')

# 선물 받는 분 방식 — 옵션 값 → 주문서 라디오 이름
SEND_VIA = {'contact': '연락처로 보내기', 'kakao': '카카오톡으로 보내기', 'link': '링크로 보내기'}

HECTO_HOST = 'settlebank.co.kr'
HECTO_WORDS = ('헥토파이낸셜', '핵토파이낸셜', 'hecto')
LOTTECARD_PREFIX = 'https://sps.lottecard.co.kr/'

# 결과 문구
R_OK_CHECKOUT = '주문서 확인'
R_OK_POPUP = '정상 경로(롯데카드)'
R_HECTO_ONLY = '헥토만 나옴'
R_ABORT = '중단'
R_SUCCESS = '성공'
R_PAID = '결제됨'
R_NOT_PAID = '안됨'
R_UNKNOWN = '확인불가'
R_DRY_RUN = '시험(결제 안 함)'

# 로카페이에서 고를 카드(사장님 2026-11-30: 무신사머니는 스카이패스 카드). 앱이 공백 무시 부분 일치로 맞춘다.
# 끝 4자리는 폰마다 달라(임성희폰 7053·서병기폰 0865, 2026-12-01) 이름만 적는다 — 앱이 이름으로 고른다
DEFAULT_CARD = 'SKYPASS롯데 플래티넘 체크카드'
# 키마스터 롯데카드 계정의 결제 수단 항목 — 'other'(기타) = SKYPASS 카드, 'lottecard' = LOCA Professional(사장님 2026-11-30)
VAULT_PROVIDERS = ('other', 'lottecard')
DEFAULT_VAULT_PROVIDER = 'other'
# 받는 분 이름·휴대폰 환경변수(옵션이 우선) — 값은 로그·슬랙에 남기지 않는다
ENV_RECIPIENT_NAME = 'SAMBA_VOUCHER_RECIPIENT_NAME'
ENV_RECIPIENT_PHONE = 'SAMBA_VOUCHER_RECIPIENT_PHONE'
# 여러 세션이 같은 폰을 번갈아 쓰는 공용 잠금(당근·크림 중국 등) — 하네스 phone.lock 보다 먼저 잡는다
SHARED_LOCK_PATH = Path(r'C:\Users\canno\workspace\phone-locks\phone_lock.py')
LOCK_MINUTES = 15
LOCK_WAIT_S = 600
# 잠금을 기다린 뒤 숫자코드 잔여 시간이 이보다 적으면 승인을 시작하지 않는다(중간에 코드가 만료되면 결과가 흐려진다)
MIN_CODE_LEFT_S = 90
# 폰 승인이 거절로 돌아와도 결제 비밀번호까지 눌렀으면 결제가 된 것일 수 있다(실기 2026-11-30 주문 202611301646590002:
# verify-failed 인데 결제됨) — PC 롯데카드 창 [결제 완료]를 이 간격으로 이만큼 눌러 보며 주문 완료를 확인한다
PIN_DONE_STEP = '결제 비밀번호 입력'
DONE_RETRY_TIMES = 6
DONE_RETRY_GAP_S = 8.0
# 디지로카(로카페이) 앱 — 오래 켜져 있으면 '자동 로그아웃' 화면에 걸려 로카페이가 안 뜬다. 승인 직전에 끈다
LCAC_PACKAGE = 'com.lcacApp'
# 이 단계에서 끊기면 결과 모름(확인불가) — 재결제 금지
APPROVAL_STEPS = ('approving', 'waiting_human', 'pin_done_retry')


# ───────────────────────── 순수 함수(단위 테스트 대상) ─────────────────────────


def now_kst() -> datetime:
    return datetime.now(KST)


def radio_on(tree: str, label: str) -> bool | None:
    """요소 목록에서 `radio "label"` 다음 줄의 `radio value="on|off"` 로 선택 여부를 읽는다. 없으면 None."""
    lines = tree.splitlines()
    head = re.compile(r'^\[\d+\] radio "' + re.escape(label) + r'"')
    for i, line in enumerate(lines):
        if head.match(line):
            for nxt in lines[i + 1 : i + 3]:
                m = re.match(r'^\[\d+\] radio value="(on|off)"', nxt)
                if m:
                    return m.group(1) == 'on'
            return None
    return None


def selected_send_via(tree: str) -> str | None:
    """선택된 선물 받는 분 방식(옵션 키). 못 읽으면 None."""
    for key, label in SEND_VIA.items():
        if radio_on(tree, label):
            return key
    return None


def _won(s: str) -> int:
    return int(s.replace(',', ''))


@dataclass
class OrderForm:
    """주문서에서 읽은 값. 개인정보(이름·연락처) 값은 담지 않고 비었는지만 담는다."""

    url: str = ''
    product_found: bool = False
    amount: int | None = None
    qty: int | None = None
    qty_basis: str = ''
    pay_button_amount: int | None = None
    card: str | None = None
    installment: str | None = None
    send_via: str | None = None
    empty_fields: tuple[str, ...] = ()
    card_pay_on: bool | None = None


def parse_order_form(url: str, tree: str, text: str) -> OrderForm:
    """주문서 요소 목록(tree)·본문(text) → OrderForm."""
    f = OrderForm(url=url)
    flat = re.sub(r'\s+', ' ', text)
    m = re.search(re.escape(PRODUCT_NAME) + r'\s*(?:[^\d원]{0,20}?)([\d,]{4,})\s*원', flat)
    f.product_found = PRODUCT_NAME in flat
    f.amount = _won(m.group(1)) if m else None
    q = re.search(re.escape(PRODUCT_NAME) + r'.{0,60}?(?:수량\s*:?\s*(\d+)|(\d+)\s*개)', flat)
    if q:
        f.qty = int(q.group(1) or q.group(2))
        f.qty_basis = '주문서 수량 표시'
    b = re.search(r'button "([\d,]+)원 결제하기"', tree)
    f.pay_button_amount = _won(b.group(1)) if b else None
    if f.qty is None and f.amount == AMOUNT_KRW and f.pay_button_amount == AMOUNT_KRW:
        # 주문서에 수량 칸이 없다 — 단가 = 결제 총액이면 1장
        f.qty = 1
        f.qty_basis = '수량 표시 없음 — 단가와 결제 총액이 같아 1장'
    c = re.search(r'textbox "카드를 선택해주세요\." value="([^"]*)"', tree)
    f.card = c.group(1) if c else None
    i = re.search(r'textbox value="(일시불|\d+개월[^"]*)"', tree)
    f.installment = i.group(1) if i else None
    f.send_via = selected_send_via(tree)
    f.card_pay_on = radio_on(tree, '카드 결제')
    f.empty_fields = tuple(re.findall(r'name=(\w+) empty', tree))
    return f


def check_order_form(f: OrderForm, *, need_card: bool = True) -> list[str]:
    """주문서 검증 — 하나라도 다르면 사유 목록(비었으면 통과)."""
    bad: list[str] = []
    if not f.url.startswith('https://www.musinsa.com/'):
        bad.append(f'주문서 주소가 무신사가 아님({f.url[:60]})')
    if not f.product_found:
        bad.append(f'상품명 "{PRODUCT_NAME}" 없음')
    if f.amount != AMOUNT_KRW:
        bad.append(f'상품 금액 {f.amount} ≠ {AMOUNT_KRW}')
    if f.qty != 1:
        bad.append(f'수량 {f.qty} ≠ 1')
    if f.pay_button_amount != AMOUNT_KRW:
        bad.append(f'결제하기 버튼 금액 {f.pay_button_amount} ≠ {AMOUNT_KRW}')
    if need_card:
        if f.card_pay_on is not True:
            bad.append('카드 결제가 선택되지 않음')
        if f.card != '롯데카드':
            bad.append(f'카드사 {f.card!r} ≠ 롯데카드')
        if f.installment != '일시불':
            bad.append(f'할부 {f.installment!r} ≠ 일시불')
    return bad


def required_input_problems(f: OrderForm) -> list[str]:
    """결제를 막을 것이 분명한 빈 필수 입력.

    실기 2026-11-30: 세 방식 모두 받는 분 이름이 비면 결제하기 뒤 "받는 분의 이름을 확인해주세요"로 막힌다.
    연락처로 보내기는 휴대폰도 있어야 한다.
    """
    if f.send_via is None:
        return ['선물 받는 분 방식이 선택되지 않음']
    need = ('recipientName', 'recipientMobile') if f.send_via == 'contact' else ('recipientName',)
    miss = [n for n in need if n in f.empty_fields]
    if miss:
        label = SEND_VIA[f.send_via]
        opts = '--recipient-name' + (' / --recipient-phone' if 'recipientMobile' in miss else '')
        return [f'{label}: 받는 분 {"·".join(miss)} 비어 있음({opts} 로 넣는다)']
    return []


def _blank(url: str) -> bool:
    return url in ('', 'about:blank')


def is_hecto_popup(p: dict[str, Any]) -> bool:
    """헥토파이낸셜 결제창인가 — 주소에 settlebank.co.kr 또는 제목·본문에 헥토/핵토/Hecto."""
    url = str(p.get('url') or '').lower()
    if HECTO_HOST in url:
        return True
    blob = f'{p.get("title") or ""} {p.get("text") or ""}'.lower()
    return any(w.lower() in blob for w in HECTO_WORDS)


def is_lottecard_popup(p: dict[str, Any]) -> bool:
    return str(p.get('url') or '').startswith(LOTTECARD_PREFIX)


def classify_popups(popups: Iterable[dict[str, Any]]) -> str:
    """팝업 묶음 분류: 'hecto' | 'lottecard' | 'none' | 'loading' | 'unknown'.

    헥토 하나라도 있으면 헥토(롯데카드 창이 같이 있어도). 아직 빈 주소 창이 있으면 loading.
    """
    ps = list(popups)
    if not ps:
        return 'none'
    if any(is_hecto_popup(p) for p in ps):
        return 'hecto'
    if any(_blank(str(p.get('url') or '')) for p in ps):
        return 'loading'
    if all(is_lottecard_popup(p) for p in ps):
        return 'lottecard'
    return 'unknown'


def decide_after_popup(kind: str, attempt: int, max_retries: int) -> str:
    """팝업 분류 뒤 할 일: 'proceed'(롯데카드) | 'retry'(헥토, 횟수 남음) | 'give_up'(헥토, 다 씀) | 'abort'."""
    if kind == 'lottecard':
        return 'proceed'
    if kind == 'hecto':
        return 'retry' if attempt < max_retries else 'give_up'
    return 'abort'


# 결제창·주문서 안내창에 이 말이 보이면 거절·한도·제한 안내 — 같은 주문서로 다시 누르지 않는다(결과 모름도 포함)
REFUSAL_PATTERNS = (
    '거절',
    '거부',
    'declined',
    '승인 불가',
    '승인불가',
    '한도 초과',
    '한도를 초과',
    '한도초과',
    '구매 한도',
    '구매한도',
    '결제 한도',
    '구매 제한',
    '결제 제한',
    '이용 제한',
    '결제할 수 없',
    '구매할 수 없',
    '결제가 불가',
    '구매가 불가',
)


def refusal_notices(texts: Iterable[str]) -> list[str]:
    """거절·한도·제한 안내 조각(앞뒤 20자). 없으면 빈 목록. 값은 호출하는 쪽이 가린다."""
    out: list[str] = []
    for t in texts:
        flat = re.sub(r'\s+', ' ', str(t or ''))
        low = flat.lower()
        for w in REFUSAL_PATTERNS:
            i = low.find(w.lower())
            if i >= 0:
                out.append(flat[max(0, i - 20) : i + len(w) + 20].strip())
                break
    return out


def popup_refusals(popups: Iterable[dict[str, Any]], warn: Iterable[str]) -> list[str]:
    """결제창(제목·본문)과 주문서 안내 문구 중 거절·한도 안내."""
    texts = [f'{p.get("title") or ""} {p.get("text") or ""}' for p in popups]
    return refusal_notices([*texts, *warn])


# 같은 주문서로 다시 누르기 전에 바뀌면 안 되는 값
_SAME_FIELDS = ('amount', 'qty', 'pay_button_amount', 'card', 'installment', 'send_via')


def same_checkout_problems(validated: OrderForm, tab: str | None, snap: dict[str, Any]) -> list[str]:
    """헥토 창을 닫은 뒤 같은 주문서 탭을 다시 읽은 결과(snap)가 처음 검증한 주문서와 같은가.

    비었으면 같은 탭으로 결제하기를 다시 눌러도 된다. 하나라도 있으면 상태가 불확실 — 다시 누르지 않는다.
    """
    if not tab:
        return ['주문서 탭을 모름']
    if not snap.get('ok'):
        return [f'주문서 다시 읽기 실패: {snap.get("why") or "알 수 없음"}']
    bad: list[str] = []
    if str(snap.get('tab') or '') != tab:
        bad.append('다른 탭을 읽음')
    pops = [p for p in snap.get('popups') or [] if isinstance(p, dict)]
    if pops:
        bad.append(f'결제창 {len(pops)}개가 아직 열려 있음')
    now = parse_order_form(str(snap.get('url') or ''), str(snap.get('tree') or ''), str(snap.get('text') or ''))
    if now.url != validated.url:
        bad.append('주문서 주소가 바뀜')
    bad += check_order_form(now)
    bad += required_input_problems(now)
    for name in _SAME_FIELDS:
        old, new = getattr(validated, name), getattr(now, name)
        if old != new:
            bad.append(f'{name} 바뀜({old!r} → {new!r})')
    bad += [f'안내: {n}' for n in refusal_notices([str(snap.get('notice') or '')])]
    return bad


def parse_left_seconds(left: str | None) -> int | None:
    """'09:41' → 581. 모양이 다르면 None."""
    if not left:
        return None
    m = re.fullmatch(r'\s*(\d{1,2}):(\d{2})\s*', left)
    if not m:
        return None
    return int(m.group(1)) * 60 + int(m.group(2))


def code_line(code: str, left: str | None) -> str:
    """폰 승인 실패 때 슬랙에 올리는 한 줄(사장님 지시 문구)."""
    return f'숫자코드 {code} (잔여 {left or "?"}) — 디지로카 앱 로카페이에 직접 입력'


def pin_entered(steps: Iterable[tuple[str, bool]]) -> bool:
    """폰 승인 진행 로그에 '결제 비밀번호 입력(…)' 단계가 ok 로 있는가(= 비밀번호까지 눌렀다)."""
    return any(ok and str(lbl).strip().startswith(PIN_DONE_STEP) for lbl, ok in steps)


def pick_new_order(nos: Iterable[str], baseline: Iterable[str], since: datetime) -> str | None:
    """상품권 주문내역 번호 중 기준 목록에 없고 since(여유 60초) 뒤에 결제된 가장 새 번호."""
    base = set(baseline)
    edge = since - timedelta(seconds=60)
    fresh = []
    for n in nos:
        at = ordered_at(n)
        if n not in base and at is not None and at >= edge:
            fresh.append((at, n))
    return max(fresh)[1] if fresh else None


def judge_paid(nos: list[str] | None, baseline: list[str] | None, since: datetime) -> tuple[str, str | None]:
    """결과를 모를 때 주문내역으로 판정 → (결제됨|안됨|확인불가, 주문번호)."""
    if nos is None:
        return R_UNKNOWN, None
    no = pick_new_order(nos, baseline or [], since)
    if no:
        return R_PAID, no
    # 기준 목록을 못 읽었으면 '없다'고 단정하지 않는다
    if baseline is None:
        return R_UNKNOWN, None
    return R_NOT_PAID, None


# ─── 상태 파일 ───


def load_state(path: Path) -> dict[str, Any]:
    try:
        v = json.loads(path.read_text(encoding='utf-8'))
        if isinstance(v, dict) and isinstance(v.get('runs'), list):
            return v
    except (OSError, ValueError):
        pass
    return {'runs': []}


def save_run(path: Path, run: dict[str, Any]) -> None:
    """실행 하나를 run_id 로 덮어쓰거나 붙인다(최근 50개). 임시 파일 → 교체로 원자적으로 쓴다."""
    state = load_state(path)
    runs = [r for r in state['runs'] if r.get('run_id') != run.get('run_id')]
    runs.append(dict(run))
    state['runs'] = runs[-STATE_KEEP:]
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding='utf-8')
    tmp.replace(path)


def preflight(state: dict[str, Any], today: str, *, force: bool) -> str | None:
    """새 결제를 막을 사유. None 이면 진행. 결제(pay) 단계 실행만 셈한다.

    - 직전 pay 실행이 확인불가거나 승인 단계에서 끝을 못 냈으면(프로세스가 죽음) 막는다.
    - 같은 날(KST) 성공·결제됨이 이미 있으면 막는다.
    """
    if force:
        return None
    pays = [r for r in state.get('runs', []) if r.get('stage') == 'pay']
    if pays:
        last = pays[-1]
        if last.get('result') == R_UNKNOWN:
            return f'직전 실행({last.get("started_kst")})이 확인불가 — 주문내역을 사람이 확인한 뒤 --force'
        if last.get('result') in (None, '') and last.get('step') in ('approving', 'paying', 'pin_done_retry'):
            return f'직전 실행({last.get("started_kst")})이 승인 단계에서 끝나지 않음 — 결제 여부 확인 뒤 --force'
    for r in pays:
        if r.get('result') in (R_SUCCESS, R_PAID) and str(r.get('started_kst', '')).startswith(today):
            return f'오늘({today}) 이미 결제 성공(주문 {r.get("order_no")}) — 다시 사려면 --force'
    return None


# ───────────────────────── 브릿지·창 ─────────────────────────


class _WindowBridge(BridgeClient):
    """전용 창 헤더를 붙인 브릿지 클라이언트."""

    def _headers(self) -> dict[str, str]:
        return {**super()._headers(), 'X-Samba-Window': WINDOW}


def _settings() -> Any:
    from samba_agent.settings import load_settings

    return load_settings(ROOT / '.env')


def _json(raw: str) -> dict[str, Any]:
    try:
        v = json.loads(raw)
        return v if isinstance(v, dict) else {}
    except ValueError:
        m = re.search(r'\{.*\}', raw, re.DOTALL)
        try:
            v = json.loads(m.group(0)) if m else {}
            return v if isinstance(v, dict) else {}
        except ValueError:
            return {}


def _json_list(raw: str) -> list[dict[str, Any]]:
    try:
        v = json.loads(raw)
        return [t for t in v if isinstance(t, dict)] if isinstance(v, list) else []
    except ValueError:
        return []


class Win32:
    """최상위 창 열거·닫기(윈도 전용). 이 실행이 만든 창만 닫는다."""

    WM_CLOSE = 0x0010

    def __init__(self) -> None:
        self.ok = sys.platform == 'win32'
        if self.ok:
            import ctypes
            from ctypes import wintypes

            self._ct = ctypes
            self._wt = wintypes
            self._u = ctypes.WinDLL('user32', use_last_error=True)
            self._proto = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
            u = self._u
            u.EnumWindows.argtypes = [self._proto, wintypes.LPARAM]
            for fn in ('GetWindowTextLengthW', 'IsWindowVisible', 'IsWindow'):
                getattr(u, fn).argtypes = [wintypes.HWND]
            u.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
            u.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
            u.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
            u.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]

    def _title(self, hwnd: int) -> str:
        n = self._u.GetWindowTextLengthW(hwnd)
        buf = self._ct.create_unicode_buffer(n + 1)
        self._u.GetWindowTextW(hwnd, buf, n + 1)
        return buf.value

    def _cls(self, hwnd: int) -> str:
        buf = self._ct.create_unicode_buffer(256)
        self._u.GetClassNameW(hwnd, buf, 256)
        return buf.value

    def _pid(self, hwnd: int) -> int:
        pid = self._wt.DWORD()
        self._u.GetWindowThreadProcessId(hwnd, self._ct.byref(pid))
        return int(pid.value)

    def windows(self) -> dict[int, dict[str, Any]]:
        """크롬 계열(Chrome_WidgetWin) 최상위 창 → {hwnd: {title, pid, visible}}."""
        if not self.ok:
            return {}
        out: dict[int, dict[str, Any]] = {}

        def cb(hwnd: int, _l: int) -> bool:
            if self._cls(hwnd).startswith('Chrome_WidgetWin'):
                out[int(hwnd)] = {
                    'title': self._title(hwnd),
                    'pid': self._pid(hwnd),
                    'visible': bool(self._u.IsWindowVisible(hwnd)),
                }
            return True

        self._u.EnumWindows(self._proto(cb), 0)
        return out

    def alive(self, hwnd: int) -> bool:
        return self.ok and bool(self._u.IsWindow(hwnd))

    def close(self, hwnd: int) -> bool:
        return self.ok and bool(self._u.PostMessageW(hwnd, self.WM_CLOSE, 0, 0))


def _is_app_title(title: str) -> bool:
    return title == 'SAMBA Browser' or title.endswith(' - SAMBA Browser')


@dataclass
class WindowGuard:
    """전용 창 만들기·닫기. Win32 로는 '만들기 전/후 차이로 1개 확정된 창'만 닫는다."""

    base_url: str
    token: str
    win32: Win32 = field(default_factory=Win32)
    created: bool = False
    hwnd: int | None = None
    app_pid: int | None = None
    note: str = ''

    def _get(self) -> list[dict[str, Any]]:
        r = httpx.get(f'{self.base_url}/windows', headers={'X-Samba-Token': self.token}, timeout=15)
        r.raise_for_status()
        return [w for w in r.json().get('windows', []) if isinstance(w, dict)]

    def names(self) -> list[str]:
        return [str(w.get('name') or '') for w in self._get()]

    def open(self) -> None:
        before_names = self.names()
        before = self.win32.windows()
        app_pids = {v['pid'] for v in before.values() if _is_app_title(v['title'])}
        r = httpx.post(
            f'{self.base_url}/windows',
            headers={'X-Samba-Token': self.token, 'content-type': 'application/json'},
            json={'name': WINDOW},
            timeout=15,
        )
        r.raise_for_status()
        self.created = WINDOW not in before_names
        if not self.created:
            self.note = '전용 창이 이미 있었음(이 실행이 만든 창 아님 — Win32 로 닫지 않음)'
            return
        time.sleep(1.5)
        after = self.win32.windows()
        new = [h for h, v in after.items() if h not in before and v['pid'] in app_pids]
        if len(app_pids) == 1 and len(new) == 1:
            self.hwnd = new[0]
            self.app_pid = next(iter(app_pids))
        else:
            self.note = f'새 창 식별 실패(앱 프로세스 {len(app_pids)}개, 새 최상위 창 {len(new)}개) — 닫지 않음'

    def close(self) -> str:
        """창 닫기 결과 문구."""
        if not self.created:
            return self.note or '닫지 않음'
        if self.hwnd is None:
            return self.note + ' · 탭은 닫음, 창은 앱의 방치 창 청소기가 닫는다(마지막 호출 뒤 10~60분)'
        h = self.hwnd
        info = self.win32.windows().get(h)
        if not info or info['pid'] != self.app_pid or not _is_app_title(info['title']):
            return '닫지 않음: 식별한 창 핸들이 더는 앱 창이 아님'
        self.win32.close(h)
        for _ in range(20):
            time.sleep(0.5)
            if not self.win32.alive(h):
                break
        try:
            gone = WINDOW not in self.names()
        except httpx.HTTPError:
            gone = not self.win32.alive(h)
        return '닫음' if gone else '닫기 요청했으나 창이 남음'


def close_stale_window(guard: WindowGuard, name: str, bridge_factory: Callable[[str], BridgeClient]) -> str:
    """남은 전용 창(money-topup* 별칭)을 닫는다. 레인 탭을 먼저 닫고, Win32 제목이 1개로 확정될 때만 WM_CLOSE."""
    if not name.startswith('money-topup') or name == WINDOW:
        return f'거부: {name} 은 남은 전용 창 이름이 아님'
    try:
        wins = guard._get()
    except httpx.HTTPError as e:
        return f'창 목록 실패: {type(e).__name__}'
    target = next((w for w in wins if w.get('name') == name), None)
    if target is None:
        return '이미 없음'
    if target.get('primary'):
        return '거부: 기본 창'
    c = bridge_factory(name)
    try:
        for t in _json_list(c.call('list_tabs').result):
            with contextlib.suppress(BridgeError):
                c.call('close_tab', id=str(t.get('id')))
    except BridgeError as e:
        return f'레인 탭 확인 실패: {e}'
    title = str(target.get('title') or '')
    w32 = guard.win32.windows()
    app_titles = [v for v in w32.values() if _is_app_title(v['title'])]
    same = [h for h, v in w32.items() if v['title'] == title]
    if not guard.win32.ok or len(app_titles) != len(wins) or len(same) != 1:
        return (
            f'닫지 않음: Win32 로 1개 확정 못 함(앱 창 {len(wins)}·보이는 앱 창 {len(app_titles)}·'
            f'같은 제목 {len(same)}) — 앱 방치 창 청소기에 맡김'
        )
    guard.win32.close(same[0])
    time.sleep(2)
    return '닫음' if name not in guard.names() else '닫기 요청했으나 남음'


# ───────────────────────── 페이지 스크립트(run_js) ─────────────────────────

_OPEN_JS = r'''
const id = (String(await tabs.open({url:__URL__, profile:__PROFILE__})).match(/tab (\S+)/)||[])[1]
if (!id) return JSON.stringify({ok:false, why:'탭 열기 실패'})
await tabs.switch(id)
try { await page.waitFor('선물하기', 12000) } catch(e) {}
await sleep(800)
const tr = String((await page.get({interactive:1})).tree||'')
if (!/로그아웃/.test(tr)) return JSON.stringify({ok:false, tab:id, why:'로그인 안 됨(로그아웃 링크 없음)'})
const b = tr.match(/^\[(\d+)\] button "선물하기 \(회원 전용\)"/m)
if (!b) return JSON.stringify({ok:false, tab:id, why:'선물하기 (회원 전용) 버튼 없음'})
await page.click(parseInt(b[1]))
for (let i = 0; i < 15; i++) { await sleep(1000); if (/\/order\/order-form/.test(String(await page.url()))) break }
try { await page.waitFor('결제 수단', 8000) } catch(e) {}
return JSON.stringify({ok:true, tab:id, url: String(await page.url())})
'''

# 주문서: (선택) 선물 방식 → 카드 결제 → 롯데카드 → 일시불 확인 → 필수 동의 체크. 개인정보 값은 비었는지만 돌려준다
_FORM_JS = r'''
const TAB = __TAB__, WANT = __WANT__, RNAME = __RNAME__, RPHONE = __RPHONE__
await tabs.switch(TAB)
const T = async () => String((await page.get({interactive:1})).tree||'')
const idOf = (tr, re) => { const m = tr.match(re); return m ? parseInt(m[1]) : 0 }
const esc = s => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
let tr = await T()
const notes = []
if (WANT) {
  const r = idOf(tr, new RegExp('^\\[(\\d+)\\] radio "' + esc(WANT) + '"', 'm'))
  if (!r) return JSON.stringify({ok:false, why:'선물 방식 "' + WANT + '" 없음'})
  await page.click(r); await sleep(1200); tr = await T()
}
// 받는 분 이름·휴대폰(옵션으로 받은 값만) — 값은 돌려주지 않는다
for (const [fname, val] of [['recipientName', RNAME], ['recipientMobile', RPHONE]]) {
  if (!val) continue
  const fid = idOf(tr, new RegExp('^\\[(\\d+)\\] textbox name=' + fname + ' ', 'm'))
  if (!fid) { if (fname === 'recipientName') return JSON.stringify({ok:false, why:'받는 분 이름 칸 없음'}); continue }
  await page.type(fid, val, true); await sleep(500); tr = await T()
}
const cp =idOf(tr, /^\[(\d+)\] radio "카드 결제"/m)
if (!cp) return JSON.stringify({ok:false, why:'결제 수단 "카드 결제" 없음'})
await page.click(cp); await sleep(1500); tr = await T()
let card = (tr.match(/textbox "카드를 선택해주세요\." value="([^"]*)"/)||[])[1]
if (card !== '롯데카드') {
  const box = idOf(tr, /^\[(\d+)\] textbox "카드를 선택해주세요\."/m)
  if (!box) return JSON.stringify({ok:false, why:'카드 선택 칸 없음'})
  // 목록이 늦게 뜨거나 칸 클릭이 안 먹으면 옆 화살표 버튼으로 한 번 더 연다
  let lc = 0
  for (let k = 0; k < 3 && !lc; k++) {
    const b2 = k === 1 ? idOf(tr, /^\[\d+\] textbox "카드를 선택해주세요\."[^\n]*\n\[(\d+)\] button/m) : 0
    await page.click(b2 || box); await sleep(2000); tr = await T()
    lc = idOf(tr, /^\[(\d+)\] clickable "롯데카드"\s*$/m)
  }
  if (!lc) return JSON.stringify({ok:false, why:'카드 목록에 롯데카드 없음', seen: tr.split('\n').filter(l => /카드"|은행"|뱅크"/.test(l)).slice(0, 25)})
  await page.click(lc); await sleep(1500); tr = await T()
}
for (const m of tr.matchAll(/^\[(\d+)\] checkbox "([^"]*동의[^"]*)"(?: value="(on|off)")?/gm)) {
  if (m[3] !== 'on') { await page.click(parseInt(m[1])); notes.push('동의 체크: ' + m[2].slice(0, 30)); await sleep(500) }
}
if (notes.length) tr = await T()
const lines = tr.split('\n').filter(l => /^\[\d+\] (radio|textbox|button|checkbox|clickable "롯데카드")/.test(l))
  .map(l => l.replace(/(name=\w+) value="([^"]*)"/, (m, a, v) => a + (v ? ' filled' : ' empty')))
  .map(l => /textbox "축하/.test(l) ? '' : l)
const text = (String((await page.get({})).tree||'').split('PAGE TEXT:')[1]||'').replace(/\s+/g, ' ')
const i = text.indexOf('주문 상품')
return JSON.stringify({ok:true, url:String(await page.url()), tree:lines.join('\n'),
  text: i >= 0 ? text.slice(i, i + 400) : '', agree: /결제에 동의합니다/.test(text), notes})
'''

_PAY_CLICK_JS = r'''
await tabs.switch(__TAB__)
const tr = String((await page.get({interactive:1})).tree||'')
const b = tr.match(/^\[(\d+)\] button "([\d,]+)원 결제하기"/m)
if (!b) return JSON.stringify({ok:false, why:'결제하기 버튼 없음'})
const amt = parseInt(b[2].replace(/,/g, ''))
if (amt !== __AMOUNT__) return JSON.stringify({ok:false, why:'결제하기 버튼 금액 ' + amt})
await page.click(parseInt(b[1]))
await sleep(1500)
return JSON.stringify({ok:true, amount:amt})
'''

# 전용 창(레인)의 팝업을 전부 읽는다 — 주소·제목·본문 앞부분. 끝나면 주문서 탭으로 돌아온다
_POPUPS_JS = r'''
const TAB = __TAB__
const L = await tabs.list()
const out = []
for (const p of L.filter(t => t.kind === 'popup')) {
  let text = ''
  try { await tabs.switch(p.id); text = (String((await page.get({})).tree||'').split('PAGE TEXT:')[1]||'').replace(/\s+/g, ' ').slice(0, 300) } catch(e) {}
  out.push({id:p.id, url:String(p.url||''), title:String(p.title||''), text})
}
try { await tabs.switch(TAB) } catch(e) {}
const tx = (String((await page.get({})).tree||'').split('PAGE TEXT:')[1]||'').replace(/\s+/g, ' ')
const warn = (tx.match(/[^.!?]{0,40}(입력|선택|동의|확인)해\s*주세요[^.!?]{0,20}/g) || []).slice(0, 3)
return JSON.stringify({popups:out, url:String(await page.url()), warn})
'''

# 헥토 창을 닫은 뒤 같은 주문서 탭을 다시 읽는다 — 탭이 그대로인지·남은 결제창·주문서 값·안내창 문구.
# 아무것도 누르지 않는다(읽기만). 요소 목록은 _FORM_JS 와 같은 모양(개인정보 값은 비었는지만)
_RECHECK_JS = r'''
const TAB = __TAB__
const L = await tabs.list()
const pops = L.filter(t => t.kind === 'popup').map(t => ({id:String(t.id), url:String(t.url||''), title:String(t.title||'')}))
if (!L.some(t => String(t.id) === TAB && t.kind !== 'popup')) return JSON.stringify({ok:false, why:'주문서 탭 없음', popups:pops})
await tabs.switch(TAB)
const tr = String((await page.get({interactive:1})).tree||'')
const lines = tr.split('\n').filter(l => /^\[\d+\] (radio|textbox|button|checkbox|clickable "롯데카드")/.test(l))
  .map(l => l.replace(/(name=\w+) value="([^"]*)"/, (m, a, v) => a + (v ? ' filled' : ' empty')))
  .map(l => /textbox "축하/.test(l) ? '' : l)
const text = (String((await page.get({})).tree||'').split('PAGE TEXT:')[1]||'').replace(/\s+/g, ' ')
const i = text.indexOf('주문 상품')
let dlg = ''
try { dlg = (String((await page.get({selector:'[role="dialog"],[role="alertdialog"],[aria-modal="true"]'})).tree||'').split('PAGE TEXT:')[1]||'').replace(/\s+/g, ' ').slice(0, 400) } catch(e) {}
const warn = (text.match(/[^.!?]{0,40}(입력|선택|동의|확인)해\s*주세요[^.!?]{0,20}/g) || []).slice(0, 3)
return JSON.stringify({ok:true, tab:TAB, url:String(await page.url()), tree:lines.join('\n'),
  text: i >= 0 ? text.slice(i, i + 400) : '', notice: [dlg, ...warn].join(' / '), popups:pops})
'''

# 주문 완료 확인 — 주문서 탭 주소·본문에서 주문번호와 금액
_DONE_CHECK_JS = r'''
try { await tabs.switch(__TAB__) } catch(e) { return JSON.stringify({gone:true}) }
const url = String(await page.url())
const tx = (String((await page.get({})).tree||'').split('PAGE TEXT:')[1]||'').replace(/\s+/g, ' ')
const no = (url.match(/(20\d{16})/) || tx.match(/주문\s*번호\s*:?\s*(20\d{16})/) || [])[1] || null
const done = /\/order\/(result|complete)/.test(url) || /주문(이)? ?완료|선물을 보냈어요|결제가 완료/.test(tx)
return JSON.stringify({url, done, no, amount70: /70,000\s*원/.test(tx)})
'''

_VOUCHER_LIST_JS = r'''
const id = (String(await tabs.open({url:__URL__, profile:__PROFILE__})).match(/tab (\S+)/)||[])[1]
if (!id) return JSON.stringify({ok:false})
await tabs.switch(id)
try { await page.waitFor(/주문 상세|주문 내역이 없/, 12000) } catch (e) {}
await sleep(1000)
const t = String((await page.get({ selector: 'a[href*="order-detail"]' })).tree||'')
const body = String((await page.get({})).tree||'')
const nos = [...new Set([...t.matchAll(/order-detail\/(20\d{16})/g)].map(m => m[1]))]
await tabs.close(id)
return JSON.stringify({ok: /로그아웃/.test(body), nos})
'''


def _js(template: str, **values: object) -> str:
    out = template
    for k, v in values.items():
        out = out.replace(f'__{k}__', json.dumps(v, ensure_ascii=False))
    return out


# ───────────────────────── 슬랙 ─────────────────────────


class Notifier:
    """슬랙 samba-wave 알림. 소켓 연결 없이 App 만 만든다. 실패해도 흐름은 멈추지 않는다."""

    def __init__(self, enabled: bool, settings: Any) -> None:
        self.poster: Any = None
        if not enabled:
            return
        token = getattr(settings, 'slack_bot_token', None)
        if token is None:
            log.warning('슬랙 봇 토큰 없음 — 알림 생략')
            return
        try:
            from slack_bolt import App

            from samba_agent.ops.slack_post import SlackChannelPoster

            app = App(token=token.get_secret_value(), token_verification_enabled=False)
            self.poster = SlackChannelPoster(app, SLACK_CHANNEL)
        except Exception as e:  # noqa: BLE001 — 알림 실패가 결제 흐름을 막으면 안 된다
            log.warning('슬랙 앱 생성 실패: %s', type(e).__name__)

    def post(self, text: str) -> bool:
        if self.poster is None:
            return False
        return bool(self.poster.post(f'💳 상품권 충전 · {text}'))

    def post_unmasked(self, text: str) -> bool:
        """숫자코드 한 줄 — mask_text 가 바꾸면 그 한 줄만 마스킹 없이 직접 보낸다."""
        if self.poster is None:
            return False
        line = f'💳 상품권 충전 · {text}'
        if mask_text(line) == line:
            return bool(self.poster.post(line))
        try:
            ch = self.poster._resolve()
            if ch is None:
                return False
            self.poster.app.client.chat_postMessage(channel=ch, text=line)
            return True
        except Exception as e:  # noqa: BLE001
            log.warning('숫자코드 알림 실패: %s', type(e).__name__)
            return False


# ───────────────────────── 실행 ─────────────────────────


class Abort(Exception):
    """이 실행을 멈출 사유(결제 전)."""


def is_dry_run_reply(reply: str) -> bool:
    """phone_approve_payment 의 시험 입력 응답('refused: dry-run (typed N digits then cancelled)')인가."""
    return bool(re.match(r'^\s*refused:\s*dry-run\b', reply, re.IGNORECASE))


def _load_shared_lock(path: Path = SHARED_LOCK_PATH) -> Any:
    """공용 폰 잠금 모듈(phone-locks/phone_lock.py)을 파일 경로로 읽는다."""
    spec = importlib.util.spec_from_file_location('shared_phone_lock', str(path))
    if spec is None or spec.loader is None:
        raise Abort(f'공용 폰 잠금 모듈을 못 읽음({path})')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@dataclass
class PhoneLocks:
    """승인 동안 쥘 폰 잠금 — 하네스와 같은 순서: ① 하네스 phone.lock(PHONE_BUSY) → ② 폰 관제탑 열쇠.

    PHONE_BUSY.acquire 는 파일 잠금을 잡은 뒤 그 안에서 관제탑 열쇠(관제탑이 꺼져 있으면 공용 파일 잠금)까지
    owner 'harness-phone:pid:tid' 로 받는다. 그래서 공용 잠금을 따로 먼저 잡으면 하네스(파일 잠금 → 열쇠)와
    순서가 엇갈려 서로 막히고, 같은 폰 열쇠를 다른 owner 로 두 번 요청해 자기 자신과도 막힌다(2026-12-01 실측 10분 정지).
    → PHONE_BUSY 하나만 잡는다. PHONE_BUSY 가 열쇠를 못 받은 경우(관제탑 모듈 없음·열쇠 요청 오류로 파일 잠금만)에만
      파일 잠금을 쥔 채로 공용 잠금(shared)을 뒤이어 잡는다 — 어느 경우든 '파일 잠금 → 열쇠' 순서.

    shared: acquire(serial, owner, minutes=, wait=, note=, priority=) -> bool / release(serial, owner)
    harness: acquire(timeout=) -> bool / release() / priority(level, purpose) 문맥 / _lease_owner(받은 열쇠 주인)
    """

    shared: Any
    harness: Any
    serial: str
    owner: str
    note: str = '무신사머니 상품권 결제'
    # 폰 관제탑 급: 결제 승인은 pay, 상품권 번호 읽기(money_voucher_redeem)는 gift
    priority: str = 'pay'
    # 지금 쥔 관제탑 열쇠의 주인(hold 안에서만 값이 있다)
    _lease: str | None = field(default=None, init=False, repr=False)

    def _skip_word(self) -> str:
        return '결제하지 않음' if self.priority == 'pay' else '폰 작업하지 않음'

    def lease_owner(self) -> str:
        """앱의 결제 승인에 넘길 열쇠 주인 — 하네스 잠금이 받은 열쇠면 그 주인, 아니면 우리 owner."""
        return self._lease or self.owner

    def _acquire_shared(self) -> bool:
        try:
            return bool(self.shared.acquire(
                self.serial, self.owner, minutes=LOCK_MINUTES, wait=LOCK_WAIT_S, note=self.note,
                priority=self.priority,
            ))
        except TypeError:  # 관제탑 이전 판 공용 잠금(priority 인자 없음)
            return bool(self.shared.acquire(
                self.serial, self.owner, minutes=LOCK_MINUTES, wait=LOCK_WAIT_S, note=self.note
            ))

    @contextlib.contextmanager
    def hold(self) -> Iterator[None]:
        """하네스 잠금(→ 열쇠)을 잡고, 끝나면 역순으로 푼다. 못 잡으면 Abort(승인 시작 전). 예외에도 반드시 푼다."""
        # 결제 승인은 폰 관제탑에서 가장 급한 일(pay) — 조회·선물 작업에 양보를 요청하고 먼저 받는다(2026-11-30)
        level = getattr(self.harness, 'priority', None)
        with level(self.priority, self.note) if callable(level) else contextlib.nullcontext():
            got_harness = self.harness.acquire(timeout=LOCK_WAIT_S)
        if not got_harness:
            raise Abort(f'폰 {self.serial} 잠금(phone.lock·관제탑 열쇠)을 10분 안에 못 잡음 — {self._skip_word()}')
        shared_held = False
        try:
            lease = getattr(self.harness, '_lease_owner', None)
            if isinstance(lease, str) and lease:
                # 하네스 잠금이 관제탑 열쇠(또는 공용 파일 잠금)까지 받았다 — 공용 잠금을 따로 잡지 않는다
                self._lease = lease
            else:
                # 열쇠 없이 파일 잠금만 잡혔다 — 파일 잠금을 쥔 채 공용 잠금을 뒤이어 잡는다(순서 유지)
                if not self._acquire_shared():
                    raise Abort(f'폰 {self.serial} 공용 잠금을 10분 안에 못 잡음 — {self._skip_word()}')
                shared_held = True
                self._lease = self.owner
            yield
        finally:
            self._lease = None
            try:
                if shared_held:
                    self.shared.release(self.serial, self.owner)
            finally:
                self.harness.release()


def force_stop_lcac(serial_want: str | None = None, adb: str | None = None) -> str:
    """결제 폰(SAMBA_PAY_PHONE, 없으면 임성희폰)의 디지로카 앱을 끈다(다음 승인 때 새로 뜨게).
    실패해도 결제 흐름은 멈추지 않는다 — 결과 한 줄을 돌려준다."""
    import subprocess

    from samba_agent.ops.ssg_gift_accept import (
        DEFAULT_ADB,
        DEFAULT_PHONE,
        adb_server_args,
        find_phone_serial,
    )

    adb_path = adb or os.environ.get('SAMBA_ADB') or DEFAULT_ADB
    want = serial_want or os.environ.get('SAMBA_PAY_PHONE') or DEFAULT_PHONE
    serial = find_phone_serial(adb_path, want)
    if serial is None:
        log.warning('디지로카 끄기 생략 — 결제 폰 %s 을 adb 에서 못 찾음', want)
        return '폰 못 찾음'
    try:
        done = subprocess.run(
            [adb_path, *adb_server_args(), '-s', serial, 'shell', 'am', 'force-stop', LCAC_PACKAGE],
            capture_output=True,
            timeout=20,
            check=False,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        log.warning('디지로카 끄기 실패: %s', type(e).__name__)
        return f'실패({type(e).__name__})'
    if done.returncode != 0:
        log.warning('디지로카 끄기 adb 종료 코드 %s', done.returncode)
        return f'실패(adb {done.returncode})'
    return '끔'


@dataclass
class Runner:
    bridge: BridgeClient
    stage: str
    send_via: str | None
    max_retries: int
    notify: Notifier
    state_path: Path
    run: dict[str, Any]
    tab: str | None = None
    summary: dict[str, Any] = field(default_factory=dict)
    recipient_name: str | None = None
    recipient_phone: str | None = None
    card: str = DEFAULT_CARD
    vault_provider: str = DEFAULT_VAULT_PROVIDER
    dry_run_digits: int | None = None
    # None 이면 잠금 없이(--no-phone-lock·바깥 잠금·테스트)
    phone_locks: PhoneLocks | None = None
    # 승인 직전 디지로카 앱 끄기(결과 한 줄). None 이면 안 함(테스트). main 이 force_stop_lcac 를 넣는다
    stop_lcac: Callable[[], str] | None = None
    # [결제 완료] 재시도 간격 대기(테스트에서 바꾼다)
    sleep: Callable[[float], None] = time.sleep

    def save(self, **kw: object) -> None:
        self.run.update(kw)
        save_run(self.state_path, self.run)

    def js(self, code: str) -> dict[str, Any]:
        return _json(self.bridge.call('run_js', code=code).result)

    # ─ 탭 정리 ─
    def close_popups(self) -> int:
        n = 0
        for t in _json_list(self.bridge.call('list_tabs').result):
            if t.get('kind') == 'popup' and t.get('id'):
                with contextlib.suppress(BridgeError):
                    self.bridge.call('close_tab', id=str(t['id']))
                    n += 1
        return n

    def wait_popups_closed(self, timeout_s: float = POPUP_CLOSE_WAIT_S) -> bool:
        """헥토 창을 닫은 뒤 결제창이 실제로 다 사라질 때까지 기다린다(1초마다 확인, 남았으면 다시 닫기).

        2026-12-01 실기: 롯데카드+헥토 창 2개를 닫아도 2초 안에 안 사라져 같은 주문서 재확인이 매번
        '결제창 2개가 아직 열려 있음'으로 중단됐다(실행이 끝날 때 close_all 로는 닫혔다 — 닫힘이 느릴 뿐).
        다 사라지면 True. 시간 안에 안 사라지면 False — 재확인이 그대로 중단한다(다시 누르지 않음).
        """
        deadline = time.monotonic() + timeout_s
        while True:
            try:
                left = [
                    t for t in _json_list(self.bridge.call('list_tabs').result) if t.get('kind') == 'popup'
                ]
            except BridgeError:
                left = [{}]  # 목록을 못 읽으면 남은 것으로 본다(재확인이 판정)
            if not left:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(1.0)
            self.close_popups()

    def close_all(self) -> int:
        """이 레인(=이 실행)의 탭·팝업을 모두 닫는다. 팝업 먼저."""
        n = 0
        try:
            items = _json_list(self.bridge.call('list_tabs').result)
        except BridgeError:
            return 0
        for t in sorted(items, key=lambda x: 0 if x.get('kind') == 'popup' else 1):
            if t.get('id'):
                with contextlib.suppress(BridgeError):
                    self.bridge.call('close_tab', id=str(t['id']))
                    n += 1
        self.tab = None
        return n

    # ─ 2. 주문서 ─
    def open_checkout(self) -> OrderForm:
        r = self.js(_js(_OPEN_JS, URL=PRODUCT_URL, PROFILE=PROFILE))
        self.tab = r.get('tab') or self.tab
        if not r.get('ok'):
            raise Abort(f'상품 페이지: {r.get("why") or "알 수 없음"}')
        want = SEND_VIA[self.send_via] if self.send_via else None
        f = self.js(
            _js(_FORM_JS, TAB=self.tab, WANT=want, RNAME=self.recipient_name, RPHONE=self.recipient_phone)
        )
        if not f.get('ok'):
            if f.get('seen'):
                self.summary['form_seen'] = f.get('seen')
            raise Abort(f'주문서: {f.get("why") or "알 수 없음"}')
        form = parse_order_form(str(f.get('url') or ''), str(f.get('tree') or ''), str(f.get('text') or ''))
        self.summary.update(
            send_via=form.send_via,
            send_via_label=SEND_VIA.get(form.send_via or '', None),
            send_via_source='옵션' if self.send_via else '페이지 기본',
            card=form.card,
            installment=form.installment,
            amount=form.amount,
            qty=form.qty,
            qty_basis=form.qty_basis,
            pay_button_amount=form.pay_button_amount,
            agree_text=bool(f.get('agree')),
            agree_clicked=f.get('notes') or [],
        )
        bad = check_order_form(form)
        if bad:
            raise Abort('주문서 검증 실패: ' + '; '.join(bad))
        if self.send_via and form.send_via != self.send_via:
            raise Abort(f'선물 방식 {self.send_via} 선택 실패(현재 {form.send_via})')
        miss = required_input_problems(form)
        if miss:
            raise Abort('필수 입력: ' + '; '.join(miss))
        return form

    # ─ 3. 결제하기 → 팝업 분류 ─
    def click_pay_and_classify(self) -> tuple[str, list[dict[str, Any]], list[str]]:
        r = self.js(_js(_PAY_CLICK_JS, TAB=self.tab, AMOUNT=AMOUNT_KRW))
        if not r.get('ok'):
            raise Abort(f'결제하기: {r.get("why")}')
        deadline = time.monotonic() + POPUP_WAIT_S
        kind, popups, warn = 'none', [], []
        lotte_seen_at: float | None = None
        while True:
            snap = self.js(_js(_POPUPS_JS, TAB=self.tab))
            popups = [p for p in snap.get('popups') or [] if isinstance(p, dict)]
            warn = [str(w) for w in snap.get('warn') or []]
            kind = classify_popups(popups)
            if kind == 'hecto':
                break
            if kind == 'lottecard':
                # 헥토 창이 뒤늦게 같이 뜨는지 2초 더 본다
                if lotte_seen_at is None:
                    lotte_seen_at = time.monotonic()
                elif time.monotonic() - lotte_seen_at >= 2.0:
                    break
            else:
                lotte_seen_at = None
            if time.monotonic() >= deadline:
                break
            time.sleep(1.0)
        if kind == 'loading':
            kind = 'unknown'
        return kind, popups, warn

    def recheck_same_checkout(self, validated: OrderForm) -> None:
        """헥토 창을 닫은 뒤 같은 주문서 탭이 그대로인지 확인한다. 하나라도 다르면 Abort(다시 누르지 않는다)."""
        try:
            snap = self.js(_js(_RECHECK_JS, TAB=self.tab))
        except BridgeError as e:
            raise Abort(f'주문서 다시 확인 실패(상태 모름): {type(e).__name__}') from e
        bad = same_checkout_problems(validated, self.tab, snap)
        if bad:
            raise Abort('같은 주문서 재확인 실패 — 다시 누르지 않음: ' + mask_text('; '.join(bad))[:200])

    def attempt_loop(self) -> str:
        """헥토 창이면 최대 max_retries 번까지 같은 주문서 탭에서 결제하기를 다시 누른다.

        주문서는 처음 한 번만 열고 검증한다. 헥토 창(카드 승인 전)은 닫고, 같은 탭·같은 주문서·같은 금액이고
        결제창이 하나도 안 남았을 때만 다시 누른다. 거절·한도 안내나 불확실한 상태면 다시 누르지 않고 중단.
        'lottecard' 로 끝나면 롯데카드 창이 열린 채 돌아온다(pay 단계용).
        """
        hecto = 0
        validated: OrderForm | None = None
        for attempt in range(1, self.max_retries + 1):
            if validated is None:
                self.save(attempts=attempt, step='checkout')
                validated = self.open_checkout()
            else:
                self.save(attempts=attempt, step='recheck')
                self.recheck_same_checkout(validated)
            self.save(step='pay_click')
            kind, popups, warn = self.click_pay_and_classify()
            self.summary['popup_kind'] = kind
            self.summary['popups'] = [
                {'host': re.sub(r'^https?://([^/]+).*$', r'\1', str(p.get('url') or '')), 'title': str(p.get('title') or '')[:40]}
                for p in popups
            ]
            action = decide_after_popup(kind, attempt, self.max_retries)
            if kind == 'hecto':
                hecto += 1
                self.save(hecto=hecto)
                self.summary['hecto'] = hecto
                refused = popup_refusals(popups, warn)
                if refused:
                    # 거절·한도 안내는 다시 눌러도 같다 — 창은 닫되(승인 전) 다시 누르지 않는다
                    self.close_popups()
                    raise Abort('결제창 거절·한도 안내 — 다시 누르지 않음: ' + mask_text(' / '.join(refused))[:160])
                self.notify.post(f'헥토 결제창 {hecto}회(시도 {attempt}/{self.max_retries}) — 창 닫고 같은 주문서로 다시')
            if action == 'proceed':
                return 'lottecard'
            # 롯데카드 경로가 아니면 결제창을 모두 닫는다(카드 승인 전이라 결제 안 됨). 주문서 탭은 남긴다
            self.close_popups()
            if action == 'retry':
                time.sleep(2)
                # 닫은 결제창이 실제로 사라질 때까지 기다린 뒤 같은 주문서를 재확인한다(2026-12-01)
                self.wait_popups_closed()
                continue
            if action == 'give_up':
                return 'hecto_only'
            why = '팝업 없음' if kind == 'none' else f'모르는 결제창({", ".join(p["host"] for p in self.summary["popups"])})'
            if warn:
                why += ' · 화면 안내: ' + mask_text(' / '.join(warn))[:120]
            raise Abort(why)
        return 'hecto_only'

    # ─ 결과 모를 때 ─
    def read_voucher_orders(self) -> list[str] | None:
        try:
            r = self.js(_js(_VOUCHER_LIST_JS, URL=VOUCHER_LIST_URL, PROFILE=PROFILE))
        except BridgeError:
            return None
        if not r.get('ok'):
            return None
        return [str(n) for n in r.get('nos') or []]

    def wait_done(self, seconds: float) -> dict[str, Any] | None:
        end = time.monotonic() + seconds
        while True:
            try:
                d = self.js(_js(_DONE_CHECK_JS, TAB=self.tab))
            except BridgeError:
                d = {}
            if d.get('done'):
                return d
            if time.monotonic() >= end:
                return None
            time.sleep(5.0)

    def finish_by_history(self, baseline: list[str] | None, since: datetime, why: str) -> str:
        verdict, no = judge_paid(self.read_voucher_orders(), baseline, since)
        # 사유도 요약에 남긴다(채우기가 실패 사유를 슬랙·최종 JSON 에 옮긴다)
        self.summary.update(order_no=no, history_check=verdict, reason=why)
        self.save(result=verdict, order_no=no, reason=why, step='done')
        self.notify.post(f'결과 확인({why}) — 상품권 주문내역 판정: {verdict}{f" 주문 {no}" if no else ""}')
        return verdict

    # ─ 4. 롯데카드 승인(pay 단계만) ─
    def pay_lottecard(self, baseline: list[str] | None, since: datetime) -> str:
        """폰 잠금을 쥔 채 승인한다. 잠금을 못 잡으면 승인을 시작하지 않고 결제창을 닫고 중단."""
        hold = self.phone_locks.hold() if self.phone_locks is not None else contextlib.nullcontext()
        self.save(step='phone_lock')
        try:
            with hold:
                self.summary['phone_lock'] = '잡음' if self.phone_locks is not None else '안 씀'
                return self._pay_lottecard(baseline, since)
        except Abort:
            # 승인 전 중단 — 롯데카드 결제창을 닫는다(카드 승인 전이라 결제 안 됨)
            with contextlib.suppress(BridgeError):
                self.close_popups()
            raise

    def _pay_lottecard(self, baseline: list[str] | None, since: datetime) -> str:
        out = self.bridge.call('run_js', code=_LOTTECARD_CODE_JS).result
        m = re.search(r'"code"\s*:\s*"(\d{4,12})"', out)
        left = (_json(out).get('left') or None) if m else None
        if m is None:
            # 코드를 못 읽었으면 폰 승인 전이다 — 결제 안 됨. 창은 닫는다
            self.close_popups()
            raise Abort('롯데카드 창에서 숫자코드를 못 읽음 — 결제하지 않음')
        rest0 = parse_left_seconds(left)
        if rest0 is not None and rest0 < MIN_CODE_LEFT_S:
            # 잠금을 기다리는 사이 코드가 거의 만료됐다 — 승인을 시작하지 않는다
            raise Abort(f'숫자코드 잔여 {left} — 승인 시작하지 않음(결제 안 됨)')
        code = m.group(1)
        code_at = time.monotonic()
        dry = self.dry_run_digits is not None
        self.save(step='approving')
        self.notify.post(
            f'롯데카드 승인 {"시험(결제 안 함)" if dry else "대기"} — 임성희폰 디지로카 앱 로카페이 '
            f'{self.card} (잔여 {left or "?"})'
        )
        args: dict[str, Any] = {
            'provider': 'lottecard',
            'amountKrw': AMOUNT_KRW,
            'merchant': '무신사',
            'methodLabel': '카드 결제/롯데카드(로카페이)',
            'code': code,
            'card': self.card,
            # 결제 비밀번호를 읽을 키마스터 결제 수단 항목(other = '기타' = SKYPASS 카드)
            'vaultProvider': self.vault_provider,
        }
        if dry:
            args['dryRunDigits'] = self.dry_run_digits
        if self.phone_locks is not None:
            # 폰 관제탑 열쇠를 이미 쥐고 있다 — 앱의 결제 승인이 같은 열쇠로 하게 주인 이름을 넘긴다
            # (안 넘기면 앱이 같은 급(pay)인 우리 열쇠를 기다리다 60초 뒤 거절한다)
            # 열쇠는 하네스 잠금(PHONE_BUSY)이 'harness-phone:pid:tid' 로 받으므로 실제 주인 이름을 넘긴다
            args['leaseOwner'] = self.phone_locks.lease_owner()
        from samba_agent.ops.ssg_gift_accept import DEFAULT_PHONE, pay_phone

        if pay_phone() != DEFAULT_PHONE:
            # 채우기를 다른 폰(--phone)으로 할 때 — 앱이 계정 담당 폰(임성희폰) 대신 이 폰에서 승인하게(2026-12-01 폰별)
            args['phoneSerial'] = pay_phone()
        if self.stop_lcac is not None:
            # 디지로카가 '자동 로그아웃' 화면에 걸려 있으면 로카페이가 안 뜬다 — 껐다가 승인 도구가 새로 띄우게 한다
            try:
                self.summary['lcac_stop'] = self.stop_lcac()
            except Exception as e:  # noqa: BLE001 — 끄기 실패는 경고만, 승인은 그대로 한다
                log.warning('디지로카 끄기 오류: %s', type(e).__name__)
                self.summary['lcac_stop'] = f'오류({type(e).__name__})'
        steps: list[tuple[str, bool]] = []
        try:
            _res = self.bridge.call('phone_approve_payment', **args)
            steps = [(str(lbl), bool(ok)) for lbl, ok in _res.steps]
            approved = _res.result
            # 거절 사유 진단용 — 도구 응답과 진행 로그(비밀값은 도구가 원래 주지 않는다). 숫자코드는 가린다
            self.summary['phone_detail'] = mask_text(approved[:300]).replace(code, '<code>')
            self.summary['phone_steps'] = [
                (mask_text(lbl[:120]).replace(code, '<code>'), ok) for lbl, ok in _res.steps[-25:]
            ]
            with contextlib.suppress(BridgeError):
                scr = self.bridge.call('phone_get_screen').result
                self.summary['phone_screen_after'] = mask_text(scr[:1500]).replace(code, '<code>')
        except BridgeError as e:
            # 승인 단계 결과 모름 — 재시도 금지, 주문내역으로만 판정
            done = self.wait_done(15)
            if done:
                return self.success(done)
            return self.finish_by_history(baseline, since, f'폰 승인 응답 없음({e.reason})')
        self.summary['phone'] = approved.split(':')[0][:20]
        if dry and is_dry_run_reply(approved):
            return self.finish_dry_run(baseline, since)
        low = approved.lower()
        refused = low.startswith(('refused', 'error')) or any(k in approved for k in DECLINED_MARKERS)
        if dry and refused:
            # 시험 입력은 비밀번호를 끝까지 누르지 않는다 — 사람 입력 대기(숫자코드 슬랙)로 가지 않고 그대로 중단
            raise Abort(f'시험 입력 중 폰 승인 거절({mask_text(approved[:60]).replace(code, "<code>")}) — 결제 안 함')
        if not refused:
            with contextlib.suppress(BridgeError):
                self.bridge.call('run_js', code=_LOTTECARD_DONE_JS)
            done = self.wait_done(COMPLETE_WAIT_S)
            if done:
                return self.success(done)
            return self.finish_by_history(baseline, since, '폰 승인 ok 뒤 주문 완료 화면 안 보임')
        if pin_entered(steps):
            # 비밀번호까지 눌렀다 — 결제가 됐을 수 있다(실기 2026-11-30: verify-failed 인데 결제됨).
            # 숫자코드를 슬랙에 올려 사람 입력을 기다리지 않는다(비밀번호가 이미 들어갔으므로 다시 넣으면 안 된다)
            return self.press_done_after_pin(baseline, since, approved)
        # 폰 승인 실패 — 재결제 금지. 숫자코드를 슬랙에 올리고 잔여 시간 동안 사람 입력을 기다린다
        rest = parse_left_seconds(left)
        remain = max(30.0, (rest if rest is not None else 300) - (time.monotonic() - code_at))
        mm, ss = divmod(int(remain), 60)
        self.notify.post_unmasked(code_line(code, f'{mm:02d}:{ss:02d}'))
        self.notify.post(f'폰 승인 실패({mask_text(approved[:60])}) — 사람 입력 대기 {mm}분 {ss}초')
        self.save(step='waiting_human')
        done = self.wait_done(remain + 10)
        if done:
            return self.success(done)
        return self.finish_by_history(baseline, since, '폰 승인 실패 후 사람 입력 시간 만료')

    def press_done_after_pin(self, baseline: list[str] | None, since: datetime, approved: str) -> str:
        """비밀번호 입력 뒤 폰이 거절로 돌아왔을 때 — PC 롯데카드 창 [결제 완료]를 8초 간격 최대 6번 누르며 완료를 본다.

        완료 화면이 뜨면 성공(주문번호는 success 가 확인). 끝까지 안 뜨면 주문내역 판정으로 끝낸다(재결제 금지).
        """
        self.save(step='pin_done_retry')
        self.notify.post(
            f'폰 승인 응답 거절({mask_text(approved[:60])})이지만 비밀번호 입력됨 — [결제 완료] 최대 {DONE_RETRY_TIMES}회 확인'
        )
        tries = 0
        for i in range(DONE_RETRY_TIMES):
            tries = i + 1
            with contextlib.suppress(BridgeError):
                self.bridge.call('run_js', code=_LOTTECARD_DONE_JS)
            self.sleep(DONE_RETRY_GAP_S)
            done = self.wait_done(0)
            if done:
                self.summary['pin_done_tries'] = tries
                return self.success(done)
        self.summary['pin_done_tries'] = tries
        return self.finish_by_history(
            baseline, since, f'비밀번호 입력 뒤 폰 거절 — [결제 완료] {tries}회에도 완료 화면 없음'
        )

    def finish_dry_run(self, baseline: list[str] | None, since: datetime) -> str:
        """시험 입력 끝 — 결제 비밀번호를 일부만 누르고 취소했다. 롯데카드 창을 닫고 '시험'으로 남긴다.

        사람 입력 대기로 가지 않는다(숫자코드도 슬랙에 올리지 않는다). 혹시 결제가 끝나 버렸는지
        주문내역을 한 번 보고, 결제됨이면 그대로 결제됨으로 남긴다(같은 날 중복 결제 방지).
        """
        with contextlib.suppress(BridgeError):
            self.close_popups()
        verdict, no = judge_paid(self.read_voucher_orders(), baseline, since)
        self.summary['history_check'] = verdict
        if verdict == R_PAID:
            self.summary['order_no'] = no
            self.save(result=R_PAID, order_no=no, reason='시험 입력인데 주문내역에 새 결제', step='done')
            self.notify.post(f'⚠️ 시험 입력이었는데 주문내역에 새 결제 — 주문 {no} 확인 필요')
            return R_PAID
        self.save(result=R_DRY_RUN, reason=f'시험 입력 {self.dry_run_digits}자리 후 취소', step='done')
        self.notify.post(f'시험 끝(결제 안 함) — 비밀번호 {self.dry_run_digits}자리 입력 후 취소 · 주문내역 {verdict}')
        return R_DRY_RUN

    def success(self, done: dict[str, Any]) -> str:
        no = done.get('no')
        if not no:
            # 완료 화면에서 주문번호를 못 읽었으면 주문내역으로만 판정한다(화면 문구만으로 결제됨이라 하지 않는다)
            verdict, no = judge_paid(self.read_voucher_orders(), self.run.get('baseline'), self.run_since())
            if verdict != R_PAID:
                return self.finish_by_history(
                    self.run.get('baseline'), self.run_since(), '완료 화면 번호 없음'
                )
        self.summary.update(order_no=no, amount_seen=bool(done.get('amount70')))
        result = R_SUCCESS
        self.save(result=result, order_no=no, step='done')
        self.notify.post(f'완료 ✅ 주문 {no or "번호 확인 못 함"} · 70,000원')
        return result

    def run_since(self) -> datetime:
        return datetime.fromisoformat(str(self.run['pay_click_kst']))


def _new_run(stage: str) -> dict[str, Any]:
    t = now_kst()
    return {
        'run_id': t.strftime('%Y%m%d%H%M%S') + '-' + uuid.uuid4().hex[:6],
        'started_kst': t.isoformat(timespec='seconds'),
        'stage': stage,
        'step': 'start',
        'attempts': 0,
        'hecto': 0,
        'order_no': None,
        'result': None,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description='무신사머니 7만원 상품권 1장 — edelvise06·롯데카드 로카페이')
    ap.add_argument('--stage', required=True, choices=('checkout', 'popup', 'pay'))
    ap.add_argument('--send-via', choices=tuple(SEND_VIA), default=None)
    ap.add_argument(
        '--recipient-name', default=None, help=f'받는 분 이름(세 방식 모두 필수, 없으면 환경변수 {ENV_RECIPIENT_NAME})'
    )
    ap.add_argument(
        '--recipient-phone',
        default=None,
        help=f'받는 분 휴대폰(연락처로 보내기만, 숫자만, 없으면 환경변수 {ENV_RECIPIENT_PHONE})',
    )
    ap.add_argument(
        '--card', default=DEFAULT_CARD, help='로카페이에서 고를 카드 이름(끝 4자리는 폰마다 달라 붙여도 이름으로 맞춘다)'
    )
    ap.add_argument(
        '--vault-provider',
        choices=VAULT_PROVIDERS,
        default=DEFAULT_VAULT_PROVIDER,
        help="결제 비밀번호를 읽을 키마스터 결제 수단 항목(other = '기타' = SKYPASS 카드, lottecard = LOCA Professional)",
    )
    ap.add_argument(
        '--dry-run-digits',
        type=int,
        choices=(1, 2, 3),
        default=None,
        help='시험: 결제 비밀번호를 N자리만 누르고 취소(결제 안 함)',
    )
    ap.add_argument(
        '--no-phone-lock', action='store_true', help='pay 단계 폰 잠금을 잡지 않는다(테스트·바깥 잠금용)'
    )
    ap.add_argument('--max-retries', type=int, default=DEFAULT_MAX_RETRIES)
    ap.add_argument('--force', action='store_true')
    ap.add_argument('--slack', action=argparse.BooleanOptionalAction, default=None, help='기본: pay 만 켜짐')
    ap.add_argument('--close-stale', default=None, help='남은 전용 창 별칭(money-topup-*)을 닫아 본다')
    ap.add_argument('--state', default=str(STATE_PATH))
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)

    state_path = Path(a.state)
    run = _new_run(a.stage)
    run['send_via_opt'] = a.send_via
    run['card'] = a.card
    run['vault_provider'] = a.vault_provider
    if a.dry_run_digits is not None:
        run['dry_run_digits'] = a.dry_run_digits
    summary: dict[str, Any] = {
        'stage': a.stage,
        'run_id': run['run_id'],
        'card': a.card,
        'vault_provider': a.vault_provider,
    }
    if a.dry_run_digits is not None:
        summary['dry_run_digits'] = a.dry_run_digits

    if a.stage == 'pay':
        block = preflight(load_state(state_path), run['started_kst'][:10], force=a.force)
        if block:
            summary.update(result=R_ABORT, reason=block, last_step='preflight')
            print(json.dumps(summary, ensure_ascii=False))
            return 2

    s = _settings()
    token = s.bridge_token.get_secret_value()
    base = s.bridge_url.rstrip('/')
    notify = Notifier(a.slack if a.slack is not None else a.stage == 'pay', s)
    bridge = _WindowBridge(
        base, token, allowed=TOOLS, lane=LANE, busy_retries=BUSY_TRIES - 1, busy_wait_s=1.0
    )
    guard = WindowGuard(base, token)
    r = Runner(
        bridge,
        a.stage,
        a.send_via,
        max(1, a.max_retries),
        notify,
        state_path,
        run,
        summary=summary,
        recipient_name=(a.recipient_name or os.environ.get(ENV_RECIPIENT_NAME) or '').strip() or None,
        recipient_phone=re.sub(r'\D', '', a.recipient_phone or os.environ.get(ENV_RECIPIENT_PHONE) or '') or None,
        card=a.card.strip() or DEFAULT_CARD,
        vault_provider=a.vault_provider,
        dry_run_digits=a.dry_run_digits,
    )
    summary['recipient_given'] = {'name': bool(r.recipient_name), 'phone': bool(r.recipient_phone)}
    code = 1
    try:
        save_run(state_path, run)
        if a.stage == 'pay' and not a.no_phone_lock:
            # 폰 잠금은 pay 단계만(checkout·popup 은 폰을 안 쓴다). 잡는 것은 승인 직전(pay_lottecard)
            from samba_agent.ops.ssg_gift_accept import PHONE_BUSY, pay_phone

            r.phone_locks = PhoneLocks(
                shared=_load_shared_lock(),
                harness=PHONE_BUSY,
                serial=pay_phone(),
                owner=f'money-voucher:{os.getpid()}:0',
                note='무신사머니 상품권 결제' + (' 시험' if a.dry_run_digits is not None else ''),
            )
        if a.stage == 'pay':
            # 승인 직전(_pay_lottecard)에 디지로카 앱을 끈다 — 잠금을 쥔 뒤라 다른 폰 작업과 안 겹친다
            r.stop_lcac = force_stop_lcac
        guard.open()
        notify.post(f'시작 — 단계 {a.stage}, edelvise06, 최대 {r.max_retries}회')
        if a.stage == 'checkout':
            r.save(attempts=1, step='checkout')
            r.open_checkout()
            summary['result'] = R_OK_CHECKOUT
            code = 0
        else:
            baseline: list[str] | None = None
            if a.stage == 'pay':
                baseline = r.read_voucher_orders()
                run['baseline'] = baseline
            run['pay_click_kst'] = now_kst().isoformat(timespec='seconds')
            path = r.attempt_loop()
            if path == 'hecto_only':
                summary['result'] = R_HECTO_ONLY
                r.notify.post(f'실패 — 헥토만 나옴({r.run.get("hecto")}회)')
                code = 3
            elif a.stage == 'popup':
                summary['result'] = R_OK_POPUP
                r.close_popups()
                code = 0
            else:
                r.save(step='paying')
                result = r.pay_lottecard(baseline, r.run_since())
                summary['result'] = result
                code = 0 if result in (R_SUCCESS, R_PAID, R_DRY_RUN) else 4
        if summary['result'] not in (R_SUCCESS, R_PAID, R_UNKNOWN, R_NOT_PAID, R_DRY_RUN):
            r.save(result=summary['result'], step='done')
    except Abort as e:
        # 어느 단계에서 멈췄는지(save 가 step 을 'done' 으로 덮기 전에) — 채우기가 '승인 전 중단'을 가려낸다
        summary.update(result=R_ABORT, reason=str(e), last_step=r.run.get('step'))
        r.save(result=R_ABORT, reason=str(e), step='done')
        notify.post(f'실패 — {e}')
        code = 2
    except BridgeError as e:
        # 승인 단계에 들어간 뒤면 결과 모름(재시도 금지), 그 전이면 결제 전 중단
        res = R_UNKNOWN if r.run.get('step') in APPROVAL_STEPS else R_ABORT
        summary.update(result=res, reason=f'브릿지: {e}', last_step=r.run.get('step'))
        r.save(result=res, reason=f'브릿지: {e}', step='done')
        notify.post(f'실패 — 브릿지 오류({res}): {e}')
        code = 2 if res == R_ABORT else 4
    except Exception as e:  # noqa: BLE001 — 마지막 JSON 은 반드시 찍는다
        step = r.run.get('step')
        res = R_UNKNOWN if step in APPROVAL_STEPS else R_ABORT
        summary.update(
            result=res, reason=f'{type(e).__name__}: {mask_text(str(e))[:120]}', last_step=step
        )
        r.save(result=res, reason=summary['reason'], step='done')
        notify.post(f'실패 — {summary["reason"]}')
        code = 5
    finally:
        # 별칭 헤더는 창이 없으면 새로 만든다 — 창이 있을 때만 탭을 닫는다
        try:
            have = WINDOW in guard.names()
        except httpx.HTTPError:
            have = False
        summary['tabs_closed'] = r.close_all() if have else 0
        try:
            summary['window_close'] = guard.close() if have else '창 없음'
        except Exception as e:  # noqa: BLE001
            summary['window_close'] = f'창 닫기 오류: {type(e).__name__}'
        if a.close_stale:

            def factory(name: str) -> BridgeClient:
                class _Stale(BridgeClient):
                    def _headers(self) -> dict[str, str]:
                        return {**super()._headers(), 'X-Samba-Window': name}

                return _Stale(base, token, allowed=TOOLS, lane=LANE, busy_retries=BUSY_TRIES - 1, busy_wait_s=1.0)

            summary['stale_close'] = close_stale_window(guard, a.close_stale, factory)
        summary.update(
            attempts=r.run.get('attempts'),
            hecto=r.run.get('hecto'),
            state_file=str(state_path),
        )
        bridge.close()
    print(json.dumps(summary, ensure_ascii=False))
    return code


if __name__ == '__main__':
    raise SystemExit(main())
