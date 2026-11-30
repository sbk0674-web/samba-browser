"""이행하지 못한 주문에 삼바웨이브 표시(가격X·재고X)를 붙이고 취소요청으로 바꾼다 — 사용자 지시 2026-09-25.

- 마진 미달로 결제를 멈춘 주문 → 가격X
- 품절·옵션 없음·삭제된 상품(무신사 '유효하지 않은 상품') → 재고X

삼바웨이브 주문 행의 버튼은 누를 때마다 켜고 끄는 토글이다. 그래서 누르기 전에 내부 API 로 태그를
읽어 이미 붙어 있으면 누르지 않고, 누른 뒤에는 다시 읽어 붙었는지 확인한다.
"""

import logging
import time
from collections.abc import Callable

from samba_agent.failures import FailReason
from samba_agent.wave.client import WaveClient, WaveError, WaveOrderDetail

log = logging.getLogger(__name__)

FLAG_SCRIPT = 'samba_set_flag'

# 삼바웨이브가 잠깐 안 되는 것(배포·재시작 중 502·504, 연결 실패·시간 초과)은 조금 뒤 다시 부르면 된다.
# 실기 2026-11-30 09:46 20261129054784: 품절을 확인해 취소중으로 돌리려는 순간 502 가 93초 이어졌는데 한 번만 부르고
# 끝내서, 메모만 붙고 재고X·취소중은 안 된 채 주문접수에 남았다. 표시·취소중·메모는 몇 번 불러도 결과가 같다(멱등).
TRANSIENT_STATUS = frozenset({502, 504})
# 다시 부르기 전 기다리는 초 — 모두 더해 110초(그날 장애 93초를 넘긴다). 그래도 안 되면 예전처럼 실패로 알린다
RETRY_WAITS_S: tuple[float, ...] = (5.0, 15.0, 30.0, 60.0)


def is_transient(e: WaveError) -> bool:
    """삼바웨이브가 잠깐 안 되는 것인가 — 게이트웨이 오류(502·504)·연결 실패·시간 초과."""
    return e.reason is FailReason.BRIDGE_DOWN or e.status in TRANSIENT_STATUS


# 실패 사유 → (삼바웨이브 태그 토큰, 버튼 글자)
FLAG_FOR_REASON: dict[str, tuple[str, str]] = {
    str(FailReason.MARGIN): ('no_price', '가격X'),
    str(FailReason.OUT_OF_STOCK): ('no_stock', '재고X'),
}


# 재고X 를 붙여도 되는 품절 근거(실패 사유 글자) — 확인된 것만 표시한다(사용자 규칙).
# 스크립트가 옵션·원가를 못 읽은 '품절·실패'는 품절이 아닐 수 있어 표시하지 않는다
# (실기 2026-09-26: 상품코드를 옵션으로 읽거나 원가를 못 읽은 3건에 재고X·취소요청이 찍혔다)
CONFIRMED_NO_STOCK_MARKERS = (
    '확정 품절',
    '유효하지 않은 상품',
    '판매 종료',
    '판매종료',
    '삭제된 상품',
)


def confirmed_no_stock(reason: str | None) -> bool:
    """실패 사유가 품절을 확인한 것인가."""
    text = reason or ''
    return any(m in text for m in CONFIRMED_NO_STOCK_MARKERS)


def flag_for(error: str | None) -> tuple[str, str] | None:
    """작업 오류(실패 사유) → 붙일 표시. 해당 없으면 None."""
    return FLAG_FOR_REASON.get((error or '').strip())


class FlagMarker:
    """이행 불가 주문에 표시(가격X·재고X)를 붙이고 취소요청으로 바꾼다.

    표시는 삼바웨이브 내부 API 로 action_tag 에 붙인다 — 주문 행 버튼이 하는 일과 같다. 화면 검색은 쓰지 않는다
    (실기 2026-09-25: 주문번호에 ':' 이 든 주문을 화면 검색이 못 찾아 가격X 가 빠졌다). run_script 는 옛 배선
    호환용으로만 받는다.
    """

    def __init__(
        self,
        wave: WaveClient,
        run_script: Callable[[str, dict[str, object]], str] | None = None,
        on_cancelled: Callable[[str], str | None] | None = None,
        *,
        retry_waits_s: tuple[float, ...] = RETRY_WAITS_S,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._wave = wave
        self._run = run_script
        # 취소중으로 바뀐 주문을 외부 프로그램(샵마인·EMP)에도 알린다 — 없으면 하지 않는다
        self._on_cancelled = on_cancelled
        self._retry_waits = retry_waits_s
        self._sleep = sleep

    def _retry[T](self, call: Callable[[], T], what: str, waits: tuple[float, ...]) -> T:
        """삼바웨이브 호출 묶음을 돌린다 — 잠깐 안 되는 것이면 기다렸다 다시 한다. 끝내 안 되면 마지막 오류를 그대로 던진다."""
        for wait in waits:
            try:
                return call()
            except WaveError as e:
                if not is_transient(e):
                    raise
                log.warning('삼바웨이브 일시 오류(%s) — %.0f초 뒤 %s 다시 한다', e, wait, what)
                self._sleep(wait)
        return call()

    def confirmed(self, key: str, error: str) -> bool:
        flag = flag_for(error)
        if flag is None:
            return False
        # 확인은 짧게만 다시 본다 — 표시(mark)가 이미 길게 기다렸다
        detail = self._retry(
            lambda: self._wave.get_order(key), '취소중 확인을', self._retry_waits[:2]
        )
        return (
            detail.status == 'cancelling'
            and not detail.sourcing_order_number
            and flag[0] in detail.flags
        )

    def mark(self, key: str, error: str | None, evidence: str | None = None) -> str | None:
        """표시 + 취소요청. 결과 한 줄(해당 없으면 None). 실패해도 예외를 내지 않는다(작업 결과는 이미 정해졌다).

        ``key`` 는 주문 키 — 삼바웨이브 행 id(ord_…) 또는 상품주문번호. 행 id 면 그 행(사이즈)만 바꾼다.
        evidence 를 주면 그 글자가 삼바웨이브 메모의 [취소근거] 가 된다(없으면 사유 코드만).
        """
        flag = flag_for(error)
        if flag is None:
            return None
        token, label = flag

        def apply() -> tuple[bool, WaveOrderDetail] | None:
            """메모 → 표시·취소중 → 되읽기. 소싱주문번호가 있으면(이미 산 주문) 아무것도 안 하고 None."""
            if evidence:
                before = self._wave.get_order(key)
                if before.sourcing_order_number:
                    return None
                self._wave.add_memo(key, f'[취소근거] {evidence}')
            changed = self._wave.set_cancel_requested(key, evidence or str(error), flag=token)
            return changed, self._wave.get_order(key)

        try:
            # 삼바웨이브가 잠깐 안 되면(502 등) 기다렸다 처음부터 다시 한다 — 한 번 실패로 끝내면 주문이 주문접수에 남는다
            done = self._retry(apply, f'{label}·취소요청을', self._retry_waits)
        except WaveError as e:
            return f'{label}·취소요청 실패: {e}'
        except Exception as e:  # 연결 오류 등 — 작업 결과에는 영향이 없다
            log.exception('가격X·재고X·취소요청 실패')
            return f'{label}·취소요청 실패: {type(e).__name__}'
        if done is None:
            return f'{label}·취소요청 보류: 소싱주문번호가 있어 구매 내역 확인 필요'
        changed, detail = done
        tagged = token in detail.flags
        status = '취소요청으로 바꿈' if changed else '이미 취소요청'
        if self._on_cancelled is not None:
            # 외부 프로그램(샵마인·EMP)은 상품주문번호로 찾는다 — 행 id 가 아니라 번호를 넘긴다
            note = self._on_cancelled(detail.order_number or key)
            if note:
                status = f'{status} · {note}'
        return f'{label} 표시함 · {status}' if tagged else f'{label} 태그 확인 안 됨 · {status}'


def auto_cancel_evidence(
    order: object | None,
    fail: str,
    reason: str,
    buy_payload: dict[str, object] | None,
    now: str,
) -> str | None:
    """품절·마진 미달을 사람 검수 없이 취소중으로 돌려도 되는가 — 되면 메모에 남길 근거 글자, 안 되면 None.

    사용자 2026-09-29: 멈춘 주문이 쌓여 처리가 늦다 → 페이지에서 읽은 근거가 있으면 자동으로 취소중.
    - 포이즌도 같다 — 패널티 금액 확인은 보류(사용자 2026-09-30: 그것 때문에 너무 멈춘다).
    - 품절: 스크립트가 상품 페이지에서 품절을 확인한 사유(CONFIRMED_NO_STOCK_MARKERS)일 때만.
    - 마진 미달: 구매 단계가 주문서 금액(원가)과 마진을 계산해 넘긴 경우만(견적이 없으면 사람이 본다).
    """
    if order is None:
        return None
    source = str(getattr(order, 'source', '') or '')
    url = str(getattr(order, 'product_url', '') or '')
    if fail == str(FailReason.OUT_OF_STOCK):
        if not confirmed_no_stock(reason):
            return None
        return f'[자동] 품절 확인({now} {source} 상품 화면{(" " + url) if url else ""}): {reason[:300]}'
    if fail == str(FailReason.MARGIN):
        p = buy_payload or {}
        try:
            cost = float(p.get('cost') or 0)
            margin = float(p.get('margin_pct'))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return None
        revenue = float(getattr(order, 'revenue', 0) or 0)
        if cost <= 0 or revenue <= 0:
            return None
        return (
            f'[자동] 마진 미달 확인({now} {source} 주문서): 결제 예정 원가 {cost:,.0f}원'
            f' · 계정 {p.get("account") or "-"} · 수단 {p.get("card") or "-"}'
            f' > 정산금 {revenue:,.0f}원 → 마진 {margin}%'
            f'{(" · " + str(p.get("cross"))[:80]) if p.get("cross") else ""}'
        )
    return None
