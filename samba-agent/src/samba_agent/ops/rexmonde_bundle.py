"""렉스몬드 묶음 구매 — 15만원(무료배송) 기준을 채울 때까지 결제 전 주문을 모았다가 사무실(까대기)로 한 번에 산다.

김성준 2026-12-14 지시: 렉스몬드는 150,000원 이상 결제면 무료배송, 미만이면 배송비 4,000원이다. 직원이 15만원을 채우려고
렉스몬드 주문을 '주문접수'로 모아 둔다. "15만원 채워지면 하네스가 사무실 주소로 까대기 해서 보내야 하니 주문이행하게끔",
"고객이 취소 요청 안 하면 다른 렉스몬드 살 수 있는 거 들어오면 같이 사무실로 하네스가 발주하게끔".
같은 날 사고: KT알파 20261213104169221:001(Rab 텍톤 후디 829571)을 단독으로 사려다 배송비 4,000원이 붙고 맞춤가(회원 등급
추가할인, 할인가의 80%)가 빠진 주문서 금액으로 마진 미달 → 자동 취소중·가격X. 맞춤가·무료배송이면 이익이었다.

흐름
- 구매(buyer)가 렉스몬드 주문을 받으면 단독으로 사지 않는다. 결제 전(status=pending·매입번호 없음) 렉스몬드 주문을 모두 모아
  할인가 × 수량 합계가 15만원 미만이면 '묶음 대기'(FailReason.REXMONDE_WAIT → 작업 상태 waiting)로 끝낸다.
  대기 중에는 취소중·가격X·재고X·마진 미달 취소를 하지 않는다. 삼바 메모는 주문당 한 번.
- 접수기(intake)가 waiting 작업을 30분마다 다시 큐에 넣는다(intake_waiting). 새 렉스몬드 주문이 들어와도 그 작업이 같은 판정을 한다.
- 합계가 15만원 이상이면 그 작업이 대기 중인 모든 주문을 장바구니에 한꺼번에 담아 사무실로 한 번 결제한다(묶음 계획 plan).
  결제(payer)는 계획의 품목 전부를 주문서와 대조하고, 기록(recorder)은 같은 렉스몬드 주문번호를 모든 주문에 배분 원가로 적는다.
- 대기 48시간이 지나면 슬랙에 한 번만 알린다(단독 구매·취소 안 함, 사람이 판단). 묶음에는 계속 넣는다.

판정 기준(실기 2026-12-14 18:5x 쇼핑백 문구로 바꿈)
- 맞춤가(회원 전용 할인)와 무료배송은 '어떤 금액 이상' 담아야 함께 붙는다. 그 기준은 우리 추정(15만원)과 다를 수 있다
  (할인가 117,600원 1건 쇼핑백에 "55,920원 이상의 상품 추가 시 회원 전용 할인 & 무료배송 혜택" 문구).
- 그래서 대기/구매 판정은 '할인가' 합계로 한다(맞춤가 합으로 15만원을 넘었다고 사러 가면 쇼핑백에서 혜택 미달이 된다).
  문턱(FREE_SHIP_MIN)은 상수지만 최종 판정은 쇼핑백 문구다 — 문구가 보이면 결제하지 않고 쇼핑백을 비운 뒤 계속 대기(알림 없음),
  문구가 없고 총 할인금액 > 0·배송비 0 일 때만 주문서로 간다.

상태 파일(REXMONDE_BUNDLE.json, 하네스 폴더) — 대기 시작 시각·메모/알림 여부·배운 맞춤가·묶음 계획·보낼 알림. 운영 DB 가 아니다.
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from samba_agent.agents.contracts import OrderRef
from samba_agent.failures import FailReason

log = logging.getLogger(__name__)

SOURCE_ID = 'REXMONDE'
# 소싱처 표기 — sources.yaml id 와 화면 이름 둘 다(삼바가 한글로 줄 때도 있다)
SOURCE_NAMES = frozenset({'REXMONDE', '렉스몬드', '렉스몽드'})
# 할인가 합계가 이 금액 이상이면 사러 간다(무료배송·맞춤가 추정 문턱 — 최종 판정은 쇼핑백 문구)
FREE_SHIP_MIN = 150_000
SINGLE_SHIP_FEE = 4_000
WAIT_ERROR = str(FailReason.REXMONDE_WAIT)
# 대기 작업을 다시 판정하는 간격
REQUEUE_AFTER_S = 30 * 60
# 이만큼 기다린 주문은 슬랙에 한 번 알린다(김성준 지정 2일)
ALERT_AFTER_S = 48 * 60 * 60
# 묶음에 넣을 수 있는 삼바 상태 — 결제 전 '주문접수'
PENDING_STATUSES = frozenset({'pending'})
# 미이행 목록을 읽을 기간(일) — 48시간 넘게 기다린 주문도 들어와야 한다
COLLECT_DAYS = 14
# 묶음 계획(결제 대조·기록용)의 유효 시간 — 구매에서 결제·기록까지 한 작업 안에서 끝난다
PLAN_TTL_S = 3 * 60 * 60
# 주문서 상품 금액이 맞춤가 합계보다 이만큼(원) 넘게 크면 맞춤가가 안 들어간 것으로 본다
PRICE_TOLERANCE = 10
WAIT_MEMO = (
    '[하네스] 렉스몬드 묶음 대기 — 15만원(무료배송) 채워지면 다른 렉스몬드 주문과 함께 사무실(까대기)로 발주. '
    '대기 중 취소·가격X 처리 안 함'
)
# 저장 스크립트 — 장바구니(cart/clear/read), 쇼핑백 즉시할인·혜택 판정·주문서 가기, 상품 화면 맞춤가 읽기(읽기 전용)
CART_SCRIPT = 'rexmonde_bundle_cart'
BASKET_SCRIPT = 'rexmonde_basket_check'
PRICE_SCRIPT = 'rexmonde_price_read'

_AGENT_ROOT = Path(__file__).resolve().parents[3]
STATE_FILE = Path(os.environ.get('SAMBA_REXMONDE_BUNDLE_FILE') or _AGENT_ROOT / 'REXMONDE_BUNDLE.json')
_REAL_STATE_FILE = STATE_FILE
_lock = threading.Lock()


# ---------------------------------------------------------------------------
# 상태 파일
# ---------------------------------------------------------------------------


def _path() -> Path:
    # 시험(pytest) 중에는 진짜 파일을 쓰지 않는다 — 운영 하네스의 대기 기록이 시험 값으로 덮이면 안 된다
    if os.environ.get('PYTEST_CURRENT_TEST') and STATE_FILE == _REAL_STATE_FILE:
        return Path(tempfile.gettempdir()) / f'rexmonde_bundle_pytest_{os.getpid()}.json'
    return STATE_FILE


def _empty() -> dict[str, dict]:
    return {'waiting': {}, 'prices': {}, 'plans': {}, 'alerts': {}}


def load() -> dict[str, dict]:
    """상태를 읽는다. 없거나 깨졌으면 빈 상태."""
    try:
        data = json.loads(_path().read_text(encoding='utf-8'))
    except FileNotFoundError:
        return _empty()
    except (OSError, ValueError):
        log.warning('렉스몬드 묶음 상태 파일을 못 읽어 빈 상태로 시작한다: %s', _path())
        return _empty()
    base = _empty()
    if isinstance(data, dict):
        for k in base:
            if isinstance(data.get(k), dict):
                base[k] = data[k]
    return base


def save(data: dict[str, dict]) -> None:
    """원자적으로 쓴다(임시 파일 → 바꾸기)."""
    p = _path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + '.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding='utf-8')
    os.replace(tmp, p)


def _update(fn: Callable[[dict[str, dict]], object]) -> object:
    with _lock:
        data = load()
        out = fn(data)
        save(data)
        return out


# ---------------------------------------------------------------------------
# 대상 판정
# ---------------------------------------------------------------------------


def is_rexmonde(source: str | None) -> bool:
    return str(source or '').strip().upper() in {s.upper() for s in SOURCE_NAMES}


def product_no(order: OrderRef) -> str:
    """렉스몬드 상품번호(view?no=829571). 주문 주소에 없으면 빈 글자."""
    m = re.search(r'[?&]no=(\d+)', order.product_url or '')
    if m:
        return m.group(1)
    m = re.fullmatch(r'\s*(\d{4,})\s*', order.product_url or '')
    return m.group(1) if m else ''


def ineligible(detail: object) -> str | None:
    """삼바 주문 상세가 묶음에 들 수 없으면 그 까닭, 들 수 있으면 None.

    결제 전(status=pending)이고 매입번호가 없어야 한다 — 취소요청·취소중·배송대기중 등은 뺀다(고객 취소 요청 건 제외).
    """
    status = str(getattr(detail, 'status', '') or '').strip()
    if status not in PENDING_STATUSES:
        return f'상태 {status or "미확인"}'
    if str(getattr(detail, 'sourcing_order_number', '') or '').strip():
        return f'매입번호 있음({detail.sourcing_order_number})'
    if not is_rexmonde(getattr(detail, 'source_site', '')):
        return f'소싱처 {getattr(detail, "source_site", "")}'
    return None


@dataclass
class Member:
    """묶음 후보 주문 하나. unit 은 1개 예상 매입가(맞춤가), sale 은 1개 할인가(대기/구매 판정 기준) — 모르면 None."""

    order: OrderRef
    unit: float | None = None
    # 예상가를 어디서 얻었는가(맞춤가·수집원가·할인가)
    basis: str = ''
    sale: float | None = None

    @property
    def key(self) -> str:
        return self.order.wave_key

    @property
    def est(self) -> float | None:
        return None if self.unit is None else float(self.unit) * self.order.qty

    @property
    def sale_est(self) -> float | None:
        """할인가 × 수량. 할인가를 모르면 맞춤가 예상(할인가보다 작다 — 대기 쪽으로 기운다)."""
        if self.sale is not None:
            return float(self.sale) * self.order.qty
        return self.est


def collect(wave: object, current: OrderRef, days: int = COLLECT_DAYS) -> tuple[list[Member], list[tuple[str, str]]]:
    """결제 전 렉스몬드 주문을 모두 모은다 — (묶음 후보, [(주문번호, 뺀 까닭)]).

    목록(pending-orders)에서 렉스몬드 행을 고른 뒤 행마다 상세를 다시 읽어 상태·매입번호를 확인한다. 지금 작업의 주문은
    목록에 없어도 상세를 본다. WaveError 는 그대로 올린다(호출부가 대기로 남긴다).
    """
    keys: list[str] = [current.wave_key]
    for o in wave.pending_orders(days=days, limit=200):  # type: ignore[attr-defined]
        if is_rexmonde(getattr(o, 'source_site', '')):
            keys.append((getattr(o, 'id', '') or '').strip() or o.order_number)
    members: list[Member] = []
    dropped: list[tuple[str, str]] = []
    for key in dict.fromkeys(k for k in keys if k):
        detail = wave.get_order(key)  # type: ignore[attr-defined]
        why = ineligible(detail)
        ref = detail.to_order_ref()
        if why:
            dropped.append((ref.order_no, why))
            continue
        cost = getattr(detail, 'cost', None)
        m = Member(ref)
        if isinstance(cost, int | float) and not isinstance(cost, bool) and cost > 0:
            m.unit, m.basis = float(cost) / max(ref.qty, 1), '삼바 원가'
        members.append(m)
    return members, dropped


def apply_learned_prices(members: Iterable[Member], data: dict[str, dict] | None = None) -> None:
    """상품 화면에서 배운 맞춤가가 있으면 그것을 예상가로 쓴다(삼바 원가보다 우선 — 지금 화면 값이다). 할인가도 함께 넣는다."""
    prices = (data or load()).get('prices', {})
    for m in members:
        got = prices.get(product_no(m.order))
        if not isinstance(got, dict):
            continue
        if _pos(got.get('custom')):
            m.unit, m.basis = float(got['custom']), '맞춤가(상품 화면)'
        if _pos(got.get('sale')):
            m.sale = float(got['sale'])


def learn_prices(rows: Iterable[dict[str, object]]) -> None:
    """가격 읽기 결과(product_no·custom·sale)를 저장한다. 맞춤가를 못 읽은 상품은 할인가만 남긴다."""

    def fn(data: dict[str, dict]) -> None:
        for r in rows:
            pno = str(r.get('product_no') or '')
            if not pno:
                continue
            data['prices'][pno] = {
                'custom': _pos(r.get('custom')),
                'sale': _pos(r.get('sale')),
                'name': str(r.get('name') or '')[:120],
                'at': time.time(),
            }

    _update(fn)


def _pos(v: object) -> float | None:
    return float(v) if isinstance(v, int | float) and not isinstance(v, bool) and v > 0 else None


def estimate_total(members: Iterable[Member]) -> float:
    """대기/구매 판정 합계 — 할인가 × 수량(할인가를 모르면 맞춤가 예상, 둘 다 모르면 0: 결제 쪽으로 기울지 않게).

    맞춤가 합으로 판정하지 않는다 — 사이트 혜택 문턱은 할인가 기준으로 보인다(실기 2026-12-14 쇼핑백 문구).
    """
    return float(sum(m.sale_est or 0 for m in members))


def basket_verdict(check: dict[str, object]) -> tuple[str, str]:
    """쇼핑백 판정 결과 → ('go'|'short'|'stop', 까닭). 사이트 문구가 최종 판정이다.

    short: "N원 이상의 상품 추가 시 회원 전용 할인" 문구 — 혜택 미달(쇼핑백 비우고 계속 대기, 알림 없음).
    go: 문구 없음·총 할인금액 > 0·배송비 0 이고 주문서(order_tab)까지 갔다.
    stop: 그 밖(라디오 못 고름·값 못 읽음·할인 0 인데 문구도 없음 등) — 결제하지 않고 대기 + 알림.
    """
    err = check.get('error')
    if err:
        return 'stop', f'쇼핑백 판정 실패({err}{": " + str(check.get("why"))[:80] if check.get("why") else ""})'
    need = check.get('need_more')
    if isinstance(need, int | float) and not isinstance(need, bool):
        return 'short', f'쇼핑백 혜택 미달 — {need:,.0f}원 더 담아야 회원 전용 할인·무료배송(할인가 {check.get("sale")})'
    disc, ship = check.get('discount'), check.get('ship_fee')
    if not (isinstance(disc, int | float) and disc > 0):
        return 'stop', f'쇼핑백 총 할인금액 {disc} — 회원 전용 할인 미확인'
    if ship != 0 or isinstance(ship, bool):
        return 'stop', f'쇼핑백 배송비 {ship} — 무료배송 미확인'
    if not check.get('went') or not check.get('order_tab'):
        return 'stop', '쇼핑백 혜택은 맞는데 주문서로 못 갔다'
    return 'go', f'쇼핑백 할인 {disc:,.0f}원·배송비 0'


# ---------------------------------------------------------------------------
# 대기·메모·알림
# ---------------------------------------------------------------------------


def wait_failure(reason: str):  # -> AgentFailure (순환 import 피하려고 늦게 부른다)
    from samba_agent.agents.base import AgentFailure

    return AgentFailure('needs_ai', f'렉스몬드 묶음 대기 — {reason}', FailReason.REXMONDE_WAIT)


def mark_waiting(members: Iterable[Member], add_memo: Callable[[str, str], object] | None, now: float | None = None) -> None:
    """대기 시작 시각을 남기고 삼바 메모를 주문당 한 번 남긴다(메모 실패는 다음 판정 때 다시)."""
    t = time.time() if now is None else now
    todo: list[tuple[str, str]] = []

    def fn(data: dict[str, dict]) -> None:
        for m in members:
            row = data['waiting'].setdefault(m.key, {'order_no': m.order.order_no, 'since': t, 'memo': False, 'alerted': False})
            if not row.get('memo'):
                todo.append((m.key, m.order.order_no))

    _update(fn)
    if add_memo is None:
        return
    done: list[str] = []
    for key, order_no in todo:
        try:
            add_memo(key, WAIT_MEMO)
            done.append(key)
        except Exception as exc:  # noqa: BLE001 — 메모 실패가 대기 판정을 막지 않는다
            log.warning('렉스몬드 대기 메모 실패(다음에 다시): %s %s', order_no, type(exc).__name__)
    if done:
        _update(lambda data: [data['waiting'][k].__setitem__('memo', True) for k in done if k in data['waiting']])


def clear_waiting(keys: Iterable[str]) -> None:
    ks = list(keys)
    _update(lambda data: [data['waiting'].pop(k, None) for k in ks])


def queue_alert(sig: str, text: str) -> bool:
    """알림을 쌓는다(같은 sig 는 한 번만). 새로 쌓았으면 True. 접수기가 슬랙으로 보낸다(flush_alerts)."""

    def fn(data: dict[str, dict]) -> bool:
        if sig in data['alerts']:
            return False
        data['alerts'][sig] = {'text': text[:1500], 'at': time.time(), 'sent': False}
        return True

    return bool(_update(fn))


def flush_alerts(post: Callable[[str], object] | None) -> int:
    """쌓인 알림을 보낸다(기존 SambaBot 경로 — 접수기의 post_new). 보낸 수."""
    if post is None:
        return 0
    data = load()
    pending = [(k, v) for k, v in data['alerts'].items() if isinstance(v, dict) and not v.get('sent')]
    sent: list[str] = []
    for k, v in pending:
        try:
            post(str(v.get('text') or ''))
        except Exception as exc:  # noqa: BLE001 — 슬랙 실패는 다음 주기에 다시
            log.warning('렉스몬드 알림 전송 실패(다음에 다시): %s', type(exc).__name__)
            continue
        sent.append(k)
    if sent:
        _update(lambda d: [d['alerts'][k].__setitem__('sent', True) for k in sent if k in d['alerts']])
    return len(sent)


def overdue_alert(key: str, order_no: str, since_fallback: float | None, now: float | None = None) -> bool:
    """대기 48시간이 넘은 주문이면 알림을 한 번 쌓는다. 쌓았으면 True."""
    t = time.time() if now is None else now
    data = load()
    row = data['waiting'].get(key) or {}
    since = row.get('since') or since_fallback
    if not since or t - float(since) < ALERT_AFTER_S or row.get('alerted'):
        return False
    hours = (t - float(since)) / 3600
    text = (
        f'렉스몬드 묶음 대기 {hours:.0f}시간 — {order_no}: 15만원(무료배송)이 안 채워져 아직 결제하지 않았다. '
        '단독 구매·취소는 하지 않음(사람 판단). 그대로 두면 렉스몬드 주문이 더 들어와 15만원이 넘을 때 함께 산다'
    )

    def fn(d: dict[str, dict]) -> None:
        d['waiting'].setdefault(key, {'order_no': order_no, 'since': since, 'memo': False})['alerted'] = True
        d['alerts'].setdefault(f'overdue:{key}', {'text': text, 'at': t, 'sent': False})

    _update(fn)
    return True


def intake_waiting(job: object, queue: object, post: Callable[[str], object] | None, now: float | None = None) -> bool:
    """접수기 한 바퀴에서 waiting(묶음 대기) 작업을 본다 — 알림 보내기·48시간 알림·30분마다 다시 큐에 넣기.

    삼바 미이행 목록에 아직 있는(결제 전) 주문만 여기 온다. 항상 True(이미 큐에 있는 주문으로 친다).
    """
    t = time.time() if now is None else now
    try:
        updated = datetime.fromisoformat(str(getattr(job, 'updated_at', '') or '')).timestamp()
    except ValueError:
        updated = t
    try:
        created = datetime.fromisoformat(str(getattr(job, 'created_at', '') or '')).timestamp()
    except ValueError:
        created = None
    key = str(getattr(job, 'wave_id', None) or getattr(job, 'order_no', ''))
    try:
        overdue_alert(key, str(getattr(job, 'order_no', '')), created, now=t)
        flush_alerts(post)
    except OSError as exc:
        log.warning('렉스몬드 대기 상태 파일 오류: %s', exc)
    if t - updated >= REQUEUE_AFTER_S:
        queue.enqueue(  # type: ignore[attr-defined]
            job.order_no,  # type: ignore[attr-defined]
            job.requester,  # type: ignore[attr-defined]
            dict(job.options),  # type: ignore[attr-defined]
            job.thread_ts,  # type: ignore[attr-defined]
            wave_id=job.wave_id,  # type: ignore[attr-defined]
        )
        log.info('렉스몬드 묶음 대기 다시 판정: %s', getattr(job, 'order_no', ''))
    return True


# ---------------------------------------------------------------------------
# 주문서 대조·배분·마진
# ---------------------------------------------------------------------------


def norm(s: object) -> str:
    """스크립트(norm)와 같은 비교 글자 — 소문자, 품절 표시·공백·구두점 제거."""
    t = str(s or '').lower()
    t = re.sub(r'품절\s*임박|\[품절\]', '', t)
    return re.sub(r'[\s/·,()_:\-]+', '', t)


def match_form(lines: list[dict[str, object]], items: list[dict[str, object]], cnt: int) -> str | None:
    """주문서 품목(items)이 담은 줄(lines: name·label·qty)과 하나씩 정확히 맞는가. 다르면 그 까닭."""
    if cnt != len(lines) or len(items) != len(lines):
        return f'품목 수 {len(items)}/{cnt} ≠ 담은 줄 {len(lines)}'
    left = list(items)
    for ln in lines:
        hit = next(
            (
                it
                for it in left
                if norm(it.get('name')) == norm(ln.get('name'))
                and norm(it.get('option')) == norm(ln.get('label'))
                and int(it.get('qty') or 0) == int(ln.get('qty') or 0)
            ),
            None,
        )
        if hit is None:
            return f'주문서에 없는 줄: {ln.get("name")} / {ln.get("label")} × {ln.get("qty")}'
        left.remove(hit)
    return None


def allocate(total: int, weights: list[float]) -> list[int]:
    """실제 결제액(total)을 비율(weights)로 나눈다 — 합이 total 과 정확히 같게, 끝전은 마지막 줄."""
    if not weights:
        return []
    s = float(sum(w for w in weights if w > 0))
    if s <= 0:
        weights = [1.0] * len(weights)
        s = float(len(weights))
    out = [round(total * max(0.0, w) / s) for w in weights[:-1]]
    out.append(int(total) - sum(out))
    return out


def custom_price_check(goods: float, members: list[Member], basket: dict[str, object] | None) -> str | None:
    """맞춤가 반영 확인 — 쇼핑백의 실제 할인(할인가 합 − 총 할인금액)을 읽었으면 그것을 근거로, 아니면 예상 맞춤가 합으로."""
    sale = _pos((basket or {}).get('sale'))
    disc = _pos((basket or {}).get('discount'))
    if sale and disc:
        expected = sale - disc
        if goods > expected + PRICE_TOLERANCE:
            return f'맞춤가 미반영 — 주문서 금액 {goods:,.0f}원 > 쇼핑백 할인 반영가 {expected:,.0f}원(할인가 {sale:,.0f} − 할인 {disc:,.0f})'
        return None
    return custom_price_problem(goods, members)


def custom_price_problem(goods: float, members: list[Member]) -> str | None:
    """주문서 상품 금액에 맞춤가가 들어갔는가 — 모르면 결제하지 않는다(fail-closed).

    줄마다 예상 맞춤가(상품 화면 맞춤가 또는 삼바 수집 원가)가 있어야 하고, 주문서 상품 금액이 그 합계보다 크면 맞춤가 미반영이다.
    """
    # 할인가로만 아는 줄은 맞춤가를 모르는 것이다 — 할인가 합계와 대조하면 맞춤가가 빠진 주문서도 통과한다
    unknown = [m.order.order_no for m in members if m.unit is None or m.basis.startswith('할인가')]
    if unknown:
        return f'맞춤가 미확인({", ".join(unknown[:5])}) — 주문서에 맞춤가가 들었는지 대조할 값이 없다'
    expected = sum(m.est or 0 for m in members)
    if goods > expected + PRICE_TOLERANCE:
        return f'맞춤가 미반영 — 주문서 상품 금액 {goods:,.0f}원 > 맞춤가 합계 {expected:,.0f}원'
    return None


# ---------------------------------------------------------------------------
# 묶음 계획(결제 대조·기록)
# ---------------------------------------------------------------------------


def save_plan(trigger_key: str, plan: dict[str, object]) -> None:
    def fn(data: dict[str, dict]) -> None:
        data['plans'][trigger_key] = {**plan, 'state': 'prepared', 'at': time.time()}

    _update(fn)


def plan_for(wave_key: str, now: float | None = None, max_age_s: float | None = PLAN_TTL_S) -> dict[str, object] | None:
    """이 주문(묶음을 산 작업의 주문)의 준비된 묶음 계획. 없거나 max_age_s 보다 오래됐으면 None.

    결제 진입은 오래된 계획을 쓰지 않는다(주문서가 바뀌었을 수 있다 — 품목 대조 없이 여러 품목이면 스크립트가 막는다).
    기록은 나이를 따지지 않는다(max_age_s=None) — 결제가 끝난 뒤 계획이 없으면 나머지 주문이 기록되지 않는다.
    """
    t = time.time() if now is None else now
    p = load()['plans'].get(wave_key)
    if not isinstance(p, dict) or p.get('state') != 'prepared':
        return None
    if max_age_s is not None and t - float(p.get('at') or 0) > max_age_s:
        return None
    return p


def set_plan_state(wave_key: str, state: str, **extra: object) -> None:
    def fn(data: dict[str, dict]) -> None:
        p = data['plans'].get(wave_key)
        if isinstance(p, dict):
            p.update({'state': state, 'state_at': time.time(), **extra})

    _update(fn)


def checkout_items(plan: dict[str, object]) -> list[dict[str, object]]:
    """결제 진입 스크립트가 주문서와 대조할 품목 — [{name, option, qty}]."""
    return [
        {'name': str(ln.get('name') or ''), 'option': str(ln.get('label') or ''), 'qty': int(ln.get('qty') or 0)}
        for ln in plan.get('lines') or []  # type: ignore[union-attr]
        if isinstance(ln, dict)
    ]


def _latest_pay_state(order_no: str, wave_id: str | None) -> str | None:
    """결제 시도 기록의 마지막 상태(attempted·paid·unpaid_confirmed). 없으면 None. 못 읽으면 'attempted'(결제된 것으로 본다)."""
    from samba_agent.queue import pay_guard

    try:
        conn = pay_guard.connect()
        try:
            row = conn.execute(
                'SELECT state FROM pay_attempts WHERE order_no=? OR (? IS NOT NULL AND wave_id=?) ORDER BY id DESC LIMIT 1',
                (order_no, wave_id, wave_id),
            ).fetchone()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 — 못 읽으면 결제됐을 수 있다고 본다(재구매가 더 위험하다)
        return 'attempted'
    return str(row['state']) if row is not None else None


def inflight_block(members: list[Member]) -> str | None:
    """앞 묶음이 결제됐을 수 있는데 기록이 안 끝났으면 그 까닭 — 다시 사면 중복 결제다(호출부는 대기 + 알림).

    앞 계획이 결제 시도 없이 끝났거나(결제 전 실패) 미결제로 확인됐으면 그 계획을 버리고 None.
    """
    keys = {m.key for m in members}
    data = load()
    for trigger, p in list(data['plans'].items()):
        if not isinstance(p, dict) or p.get('state') in ('recorded', 'void'):
            continue
        plan_keys = {str(x.get('wave_key')) for x in p.get('members') or [] if isinstance(x, dict)}
        if not (plan_keys & keys):
            continue
        if p.get('state') == 'record_failed':
            return f'앞 묶음(주문 {p.get("trigger_order_no")}) 결제 뒤 기록이 덜 됐다 — 렉스몬드 주문내역 확인·수동 기입 필요(재결제 금지)'
        paid = _latest_pay_state(str(p.get('trigger_order_no') or ''), str(p.get('trigger_wave_id') or '') or None)
        if paid in ('attempted', 'paid'):
            return (
                f'앞 묶음(주문 {p.get("trigger_order_no")}) 결제 시도 기록이 {paid} — 결제 여부 확인 전 다시 사지 않는다(재결제 금지)'
            )
        # 결제 시도 없이 끝났거나(결제 전 실패) 미결제로 확인된 계획 — 버리고 새로 만든다(워커는 한 번에 한 작업만 돈다)
        set_plan_state(trigger, 'void', why=f'결제 시도 {paid or "없음"}')
    return None


def record_plan(recorder: object, a: object, values: dict[str, object], plan: dict[str, object], memo_reason: str):
    """묶음 결제 뒤 기록 — 같은 렉스몬드 주문번호를 묶음의 모든 삼바 주문에 배분 원가로 적는다(기존 기록 경로 재사용).

    한 주문이라도 기록이 안 되면 재결제 없이 멈추고(PAY_INTERRUPTED) 알린다. 지금 작업 주문의 결과를 돌려준다.
    """
    from samba_agent.agents.base import AgentFailure
    from samba_agent.agents.buyer import shipping_fee_for
    from samba_agent.agents.contracts import AgentResult
    from samba_agent.agents.recorder import RECORD_RETRY_WAIT_S, wave_notes
    from samba_agent.ops.crosscheck import note_recorded
    from samba_agent.wave.client import WaveError, is_transient

    wave = recorder._wave  # type: ignore[attr-defined]
    sourcing_no = str(values.get('source_order_no') or '').strip()
    if not sourcing_no:
        raise AgentFailure('needs_ai', '렉스몬드 묶음: 기입할 렉스몬드 주문번호가 없다(결제 여부 확인, 재결제 금지)', FailReason.PAY_INTERRUPTED)
    trigger = a.order.wave_key  # type: ignore[attr-defined]
    rows = [x for x in plan.get('members') or [] if isinstance(x, dict)]  # type: ignore[union-attr]
    done: list[str] = []
    failed: list[str] = []
    mine: dict[str, object] = {}
    for row in rows:
        key = str(row.get('wave_key'))
        alloc = float(row.get('alloc') or 0)
        try:
            for _try in range(3):
                try:
                    current = wave.get_order(key)
                    ref = current.to_order_ref()
                    sub = a.model_copy(update={'order': ref})  # type: ignore[attr-defined]
                    fee = float(current.shipping_fee or 0) or shipping_fee_for(ref, 'kkadaegi')
                    vals = {**values, 'real_price': alloc, 'shipping_fee': fee, 'paid': plan.get('total')}
                    wave.record_sourcing(
                        key,
                        sourcing_order_number=sourcing_no,
                        cost=alloc,
                        shipping_fee=fee,
                        sourcing_account_id=recorder._bought_account_id(sub),  # type: ignore[attr-defined]
                        notes=wave_notes(sub, vals) + f'\n렉스몬드 묶음 {len(rows)}건 합계 {float(plan.get("total") or 0):,.0f}원(배분 원가)',
                        order_type='kkadaegi',
                    )
                    saved = wave.get_order(key, sourcing_order_number=sourcing_no)
                    break
                except WaveError as e:
                    if is_transient(e) and _try < 2:
                        time.sleep(RECORD_RETRY_WAIT_S)
                        continue
                    raise
            if str(saved.sourcing_order_number or '') != sourcing_no or (
                saved.cost is not None and abs(float(saved.cost) - alloc) > 1
            ):
                raise AgentFailure('needs_ai', f'되읽기 불일치(번호 {saved.sourcing_order_number}·원가 {saved.cost})', FailReason.VERIFY_MISMATCH)
            note_recorded(
                ref.order_no,
                sourcing_no,
                alloc,
                fee,
                str(a.handoff.get('account') or ref.account or ''),  # type: ignore[attr-defined]
                SOURCE_ID,
                wave_id=ref.wave_id or '',
            )
            if getattr(recorder, 'mark_status', False):
                recorder._mark_waiting_ship(sub, sourcing_no)  # type: ignore[attr-defined]
                recorder._refresh_wave_listing(sub)  # type: ignore[attr-defined]
            done.append(ref.order_no)
            if key == trigger:
                mine = vals
        except (AgentFailure, WaveError) as e:
            reason = getattr(e, 'reason', e)
            failed.append(f'{row.get("order_no")}: {str(reason)[:80]}')
    if failed:
        set_plan_state(trigger, 'record_failed', done=done, failed=failed, sourcing_no=sourcing_no)
        queue_alert(
            f'record_failed:{sourcing_no}',
            f'렉스몬드 묶음 결제 완료(주문번호 {sourcing_no}) — 기록 실패 {len(failed)}건: {"; ".join(failed)[:600]}. '
            f'기록됨 {len(done)}건. 재결제 금지, 사람이 삼바에 기입',
        )
        raise AgentFailure(
            'needs_ai',
            f'렉스몬드 묶음 기록 실패(결제 완료·재결제 금지 — 주문번호 {sourcing_no}): {"; ".join(failed)[:300]}',
            FailReason.PAY_INTERRUPTED,
        )
    set_plan_state(trigger, 'recorded', done=done, sourcing_no=sourcing_no)
    clear_waiting(str(r.get('wave_key')) for r in rows)
    return AgentResult(
        status='ok',
        reason=f'렉스몬드 묶음 {len(done)}건에 주문번호 {sourcing_no} 를 배분 원가로 기입하고 되읽어 확인했다({memo_reason})',
        payload={'dry_run': False, 'saved': True, 'values': mine or values, 'via': 'wave', 'bundle': done},
    )
