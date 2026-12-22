"""기록 에이전트 — SAMBA-WAVE 행에 저장하고, 저장한 값을 다시 읽어 확인한다.

결제 뒤 기록이 실패해도 재결제는 절대 하지 않는다(스펙 §6). 여기서 실패하면
감독자가 needs_ai 으로 넘기고 사람이 "결제됨, 기록만 남음" 을 처리한다.

재시도가 재저장(중복 행)으로 이어지지 않도록, 저장 전에 먼저 읽어 이미 저장된
주문인지 확인한다 — 있으면 저장을 건너뛰고 재확인만 한다.
"""

import json
import time

from samba_agent.agents.base import AgentBase, AgentFailure, Decision, run_agent, split_page_dialogs
from samba_agent.agents.contracts import AgentResult, Assignment
from samba_agent.agents.payer import recent_art_order, recent_cm29_order
from samba_agent.agents.source_detail import (
    actual_cost,
    detail_args,
    detail_check,
    detail_goal,
    detail_script,
    site_of,
    with_pay_card,
    with_art_site_reward,
)
from samba_agent.failures import FailReason
from samba_agent.ops.crosscheck import note_recorded
from samba_agent.ops.masking import mask_text
from samba_agent.wave.client import WaveClient, WaveError, is_transient, wave_fields

SAVE_SCRIPT = 'samba_save_order'
READ_SCRIPT = 'samba_read_order'
# 이행한 주문을 배송대기중으로 바꾸는 앱 저장 스크립트(재주문 방지)
STATUS_SCRIPT = 'samba_set_status'

# 이행 뒤 삼바웨이브 주문 행의 "업데이트"(소싱처 가격·재고 갱신 → 마켓 판매가 수정)를 누르는 앱 저장 스크립트
WAVE_UPDATE_SCRIPT = 'samba_update_order'

# 네이버페이 결제내역(최근 결제 맨 위)과 영수증을 찾아볼 최근 건수
NAVER_HISTORY_URL = 'https://pay.naver.com/pc/history?page=1'
NAVER_RECEIPT_LOOKUP = 5

# 결제 전 견적 원가와 결제 뒤 실제 원가가 이만큼(원) 넘게 다르면 견적 오차로 올린다
ESTIMATE_GAP_WON = 500

# 되읽어 숫자로 비교할 필드 — 문자열 "89000" 과 숫자 89000 을 같은 값으로 본다
NUMERIC_FIELDS = ('real_price', 'shipping_fee')


def _source_site(source: str) -> str:
    """주문의 소싱처 표기('무신사'·'MUSINSA') → 삼바웨이브 source_site(sources.yaml id)."""
    from samba_agent.sources import default_sources

    src = default_sources().by_id(source)
    return src.id if src is not None else source


def _order_type_value(raw: object) -> str | None:
    """구매 에이전트가 판정한 배송 종류만 삼바웨이브에 보낸다(direct/kkadaegi/gift). 그 밖의 값·빈 값은 보내지 않는다."""
    value = str(raw or '').strip()
    return value if value in ('direct', 'kkadaegi', 'gift') else None


def _won(value: object) -> str:
    """금액 → '89,000원'. 모르면 '미확인'."""
    try:
        amount = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return '미확인'
    return f'{amount:,.0f}원' if amount > 0 else '미확인'


def wave_notes(a: Assignment, values: dict[str, object]) -> str:
    """삼바웨이브 간단메모 한 줄(플레이북 §6-3) — 계정·수단·실결제액·원가. 개인정보는 없다."""
    # 실제 주문 상세에서 읽은 값이 있으면 그것을 쓴다(결제 뒤 재계산)
    card = values.get('card') or a.handoff.get('card') or a.options.get('card') or '미확인'
    paid = values.get('paid') or a.handoff.get('paid')
    return (
        f'계정 {values.get("account") or "미확인"} · 수단 {card} · '
        f'실결제 {_won(paid)} · 원가 {_won(values.get("real_price"))}'
    )


def _arrival_memo(a: Assignment, values: dict[str, object]) -> str | None:
    """결제 단계가 읽은 도착예정 메모(3일 초과만). 외부 기입(샵마인 추가메모)도 values 에서 읽는다."""
    memo = str(a.handoff.get('arrival_memo') or '').strip()
    if not memo:
        return None
    values['arrival_memo'] = memo
    return memo


def _normalize(field: str, value: object) -> object:
    """되읽기 비교용 타입 정규화 — 숫자 필드는 숫자로, 문자열은 strip 해서 비교한다."""
    if value is None:
        return None
    if field in NUMERIC_FIELDS:
        try:
            return float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return value
    if isinstance(value, str):
        return value.strip()
    return value



# 삼바웨이브 재배포(502·시간 초과) 동안 기입을 다시 해 보는 간격(초)
RECORD_RETRY_WAIT_S = 20


class RecorderAgent(AgentBase):
    """SAMBA-WAVE 기록 담당. 내부 API 가 꽂혀 있으면 앱 화면 대신 그쪽에 기입한다."""

    # 저장하고 되읽어 확인할 필드
    RECORD_FIELDS = ('account', 'source_order_no', 'real_price', 'shipping_fee', 'memo', 'flags')

    # 결제 뒤 소싱처 주문 상세로 원가를 다시 계산할지(기본 켬)
    read_actual_cost: bool = True
    # 이행 뒤 삼바웨이브 주문상태를 배송대기중으로 바꿀지(기본 켬 — 재주문 방지)
    mark_status: bool = True
    # 삼바웨이브 내부 API 클라이언트. factory 가 꽂는다(없으면 앱 저장 스크립트 경로)
    _wave: 'WaveClient | None' = None

    def set_wave(self, wave: 'WaveClient | None') -> None:
        """삼바웨이브 클라이언트를 꽂는다. 배선은 factory 가 한다."""
        self._wave = wave

    def __call__(self, assignment: Assignment) -> AgentResult:
        self.reset_repairs()
        self._estimate_gap = None
        return run_agent(
            lambda: self._record(assignment), lambda: self.evidence, self.failure_shot(assignment)
        )

    def _record(self, a: Assignment) -> AgentResult:
        self.evidence = []
        strict = not a.dry_run and (
            getattr(self, 'skydive_required', False)
            or 'skydive_reviewed' in a.handoff or 'skydive_request_id' in a.handoff
        )
        if strict:
            from samba_agent.agents.skydive_receipt import check_record

            check_record(a, self._wave, getattr(self, 'receipt_reader', None),
                         getattr(self, 'receipt_verifier', None))
        margin = a.handoff.get('margin_pct')
        if isinstance(margin, int | float) and not isinstance(margin, bool) and margin <= 0:
            # 결제는 이미 끝났다 — 마진 판단은 결제 전(감독자, 포이즌 −3% 이상)이 한다. 여기서 기록을 거르면
            # 산 주문이 주문접수로 남아 재주문된다(실기 2026-09-25: 포이즌 −0.7% 건을 기록하지 않았다). 근거만 남긴다
            self.note('마진', f'{margin}% — 결제된 주문이라 기록한다')
        self.step('recorder: 저장할 값 정리')
        try:
            memo_text = 'Skydive 주문 영수증 대조' if strict else self.decide_once(
                f'{a.rules}\n\n주문 {a.order.order_no}({a.order.source})의 메모 한 문장을 쓰라.',
                Decision,
            ).choice
        except AgentFailure as e:
            # 메모 한 문장 때문에 결제된 주문의 기록이 멈추면 안 된다(실기 2026-09-30: AI 접근이 막혀 결제 2건이
            # 주문접수로 남았다 — 재주문 위험). AI 가 안 되면 정해진 문장으로 기록한다
            self.note('메모', mask_text(f'AI 메모 실패 — 기본 문장 사용({e.reason[:60]})'))
            memo_text = f'{a.order.source} 자동 이행'
        memo = Decision(choice=memo_text, reason='기록 메모')
        # account 는 내부 판매 계정 식별자다. 요청자가 지정했으면 그 값을, 아니면 구매
        # 에이전트가 고른 계정을 인계값에서 받는다 — 둘 다 없으면 빈 계정으로 저장된다
        # (리뷰 지적 — I1)
        values: dict[str, object] = {
            f: a.expected.get(f) for f in self.RECORD_FIELDS if f not in ('account', 'shipping_fee')
        }
        account = a.options.get('account') or a.handoff.get('account')
        if not account:
            raise AgentFailure('needs_ai', '저장할 판매 계정이 없다', FailReason.UNKNOWN)
        values['account'] = account
        values['shipping_fee'] = a.expected.get('shipping_fee', 0)
        values['memo'] = memo.choice
        self.note('저장할 값', json.dumps(values, ensure_ascii=False))

        if a.dry_run:
            self.step('recorder: dry-run — 저장하지 않는다')
            return AgentResult(
                status='ok',
                reason=f'dry-run: 저장할 값만 준비했다({memo.reason})',
                payload={'dry_run': True, 'saved': False, 'planned': values},
                evidence=tuple(self.evidence),
            )

        if self._wave is not None:
            return self._record_via_wave(a, values, memo.reason)

        self.step('recorder: 기존 저장 확인')
        existing = self.json_tool(
            'run_script',
            name=READ_SCRIPT,
            args=json.dumps({'orderNo': a.order.order_no}, ensure_ascii=False),
        )
        already_saved = bool(existing)
        if already_saved:
            # 저장은 됐는데 되읽기만 어긋난 경우일 수 있다 — 다시 저장하지 않고 재확인만 한다
            self.step('recorder: 이미 저장됨 — 재저장 없이 재확인만')
            saved = existing
        else:
            self.step('recorder: 저장')
            self.tool(
                'run_script',
                name=SAVE_SCRIPT,
                args=json.dumps({'orderNo': a.order.order_no, **values}, ensure_ascii=False),
            )
            self.step('recorder: 저장 확인')
            saved = self.json_tool(
                'run_script',
                name=READ_SCRIPT,
                args=json.dumps({'orderNo': a.order.order_no}, ensure_ascii=False),
            )

        diffs = [
            f
            for f in self.RECORD_FIELDS
            if values.get(f) is not None
            and _normalize(f, saved.get(f)) != _normalize(f, values.get(f))
        ]
        if diffs:
            raise AgentFailure(
                'fail',
                f'저장 확인 실패(재결제 금지): {", ".join(diffs)}',
                FailReason.VERIFY_MISMATCH,
            )
        self.note('저장 확인', json.dumps(saved, ensure_ascii=False))
        reason = (
            f'이미 저장된 주문이라 재저장 없이 재확인만 했다({memo.reason})'
            if already_saved
            else f'{len(self.RECORD_FIELDS)}개 필드를 저장하고 되읽어 확인했다({memo.reason})'
        )
        return AgentResult(
            status='ok',
            reason=reason,
            payload={
                'dry_run': False,
                'saved': True,
                'values': values,
                'already_saved': already_saved,
            },
            evidence=tuple(self.evidence),
        )

    def _bought_account_id(self, a: Assignment) -> str | None:
        """구매 에이전트가 쓴 계정(handoff account)의 삼바웨이브 id. 주문 계정과 같거나 못 찾으면 주문 값."""
        bought = str(a.handoff.get('account') or '').strip() or (a.order.account or '').strip()
        # 주문 계정과 같아도 id 를 조회한다 — 주문에 미리 잡힌 계정은 아이디만 있고 id 가 비어 있어
        # 주문계정이 빈칸으로 남았다(실기 2026-09-27: ABC buyer01·무신사 buyer05 결제건)
        buy_source = str(a.handoff.get('buy_source') or a.order.source)
        # 교차 비교로 다른 사이트에서 샀으면 계정 아이디가 같아도 그 사이트 계정으로 적는다
        # (실기 2026-11-11 21315224549733299: SSG edelvise06 로 샀는데 롯데온 edelvise06 으로 기록)
        other_site = _source_site(buy_source) != _source_site(str(a.order.source))
        if not a.dry_run and 'skydive_reviewed' in a.handoff:
            if self._wave is not None and bought:
                exact = self._wave.sourcing_account_id(_source_site(buy_source), bought, raise_transient=True)
                if exact:
                    return exact
            raise AgentFailure('needs_ai', '실구매 계정 ID 미확인 — 기입 중단', FailReason.VERIFY_MISMATCH)
        if (
            bought
            and (bought != (a.order.account or '') or not a.order.account_id or other_site)
            and self._wave is not None
        ):
            # 서버가 잠깐 안 되면 WaveError 를 올려 기입 재시도(20초×9)에 태운다 — 예전엔 '없음'으로 보고
            # 주문계정을 빈칸으로 적었다(실기 2026-12-08 롯데온 502, 2026-12-09 12:11 10초 시간 초과)
            found = self._wave.sourcing_account_id(
                _source_site(buy_source), bought, raise_transient=True
            )
            if found:
                self.note('주문계정', f'실제 구매 계정 {bought} 로 기록')
                return found
            self.note(
                '주문계정', f'실제 구매 계정 {bought} 의 삼바 id 를 찾지 못해 주문 값으로 둔다'
            )
        return a.order.account_id or (str(a.handoff.get('sourcing_account_id') or '') or None)

    def _mark_waiting_ship(self, a: Assignment, sourcing_no: str) -> None:
        """이행한 주문의 삼바웨이브 상태를 '배송대기중'으로 바꾼다 — 주문접수로 남으면 다시 주문된다(사용자 지시).

        앱 저장 스크립트(`samba_set_status`)로 바꾸고 내부 API 로 되읽어 확인한다. 못 바꾸면 사람에게 넘긴다.
        """
        self.step('recorder: 주문상태 배송대기중')
        try:
            out = self.json_tool(
                'run_script',
                name=STATUS_SCRIPT,
                args=json.dumps(
                    {
                        'orderNo': a.order.order_no,
                        'sourcingNo': sourcing_no,
                        'status': '배송대기중',
                    },
                    ensure_ascii=False,
                ),
            )
        except AgentFailure as e:
            out = {'ok': False, 'note': e.reason[:80]}
        status = ''
        if self._wave is not None:
            try:
                status = str(
                    self._wave.get_order(
                        a.order.wave_key, sourcing_order_number=sourcing_no
                    ).status
                    or ''
                )
            except WaveError:
                status = ''
        if status == 'wait_ship':
            self.note('주문상태', '배송대기중으로 변경 확인')
            return
        raise AgentFailure(
            'needs_ai',
            mask_text(
                f'기록은 됐지만 주문상태를 배송대기중으로 못 바꿨다(재주문 위험) — {out.get("note") or status}'
            ),
            FailReason.UNKNOWN,
        )

    def _naver_receipt(self, a: Assignment, sourcing_no: str) -> dict[str, object] | None:
        """네이버페이 결제내역에서 이 소싱주문번호의 영수증을 읽어 실제 결제수단·적립을 돌려준다. 못 읽으면 None."""
        import re
        import time

        from samba_agent.agents.naverpay import parse_receipt

        account = str(a.handoff.get('account') or a.order.account or '')
        opened = ''
        try:
            out = self.tool('new_tab', url=NAVER_HISTORY_URL, **({'profile': account} if account else {}))
            opened = (re.search(r'tab (\S+)', out) or [None, ''])[1]
            time.sleep(4)
            page = self.tool('get_page')
            links = list(dict.fromkeys(re.findall(r'href=(https://orders\.pay\.naver\.com/instantPay/detail/\S+)', page)))
            for link in links[:NAVER_RECEIPT_LOOKUP]:
                self.tool('navigate', url=link)
                time.sleep(3)
                text = self.tool('get_page')
                if sourcing_no not in text:
                    continue
                body = text[text.find('PAGE TEXT'):] if 'PAGE TEXT' in text else text
                receipt = parse_receipt(body, sourcing_no)
                self.note('네이버 영수증', f'{receipt["card"]} · 결제 {receipt["paid"]:,}원 · 적립 {receipt["naver_reward"]:,}원')
                # actual_cost가 naver_reward를 따로 차감한다. reward에도 복제하면 이중 차감된다.
                return receipt
            self.note('네이버 영수증', '결제내역에서 이 주문을 못 찾음')
        except (AgentFailure, ValueError) as e:
            self.note('네이버 영수증', mask_text(f'못 읽음: {e}'[:120]))
        finally:
            if opened:
                try:
                    self.tool('close_tab', id=opened)
                except AgentFailure:
                    pass
        return None

    def _apply_actual_cost(
        self, a: Assignment, values: dict[str, object], sourcing_no: str
    ) -> None:
        """결제 뒤 소싱처 주문 상세에서 실제 결제액·적립금·적립·카드를 읽어 원가를 다시 잡는다.

        견적 원가는 적립금·적립이 빠질 수 있다(실기: 88,300 기록, 실제 95,520). 상세를 못 읽으면 견적 원가로 두고 남긴다.
        """
        self.step('recorder: 소싱처 주문 상세 읽기')
        try:
            detail = self.script_json(
                detail_script(site_of(a)),
                detail_args(a, sourcing_no),
                goal=detail_goal(str(a.handoff.get('buy_source') or a.order.source)),
                check=detail_check(sourcing_no),
            )
        except AgentFailure as e:
            if 'skydive_reviewed' in a.handoff:
                raise AgentFailure('needs_ai', '상세 원가 확인 실패 — 재결제 금지', FailReason.VERIFY_MISMATCH) from e
            self.note('실제 원가', mask_text(f'상세를 못 읽어 견적 원가로 기록({e.reason[:80]})'))
            return
        if 'skydive_reviewed' in a.handoff:
            from samba_agent.agents.skydive_receipt import check_detail, require

            if str(a.handoff.get('buy_source') or a.order.source) == 'MUSINSA':
                require(detail.get('paid') == a.handoff.get('paid') and detail.get('source_order_no') == sourcing_no
                        and str(detail.get('product_no')) == str(a.handoff.get('product_no'))
                        and str(detail.get('qty')) == str(a.order.qty)
                        and detail.get('status') in ('결제 완료', '상품 준비 중', '배송 준비 중'))
                require(self.receipt_verifier._identity_check(a, detail) == ([], []))
            else:
                check_detail(a, self.receipt_verifier, detail, sourcing_no, self.note)
        # 주문 상세의 '적립금 사용'은 보유 적립금 + 적립금 선할인 합계다. 선할인은 결제액을 이미 깎고 구매 적립도
        # 사라지므로 원가에 다시 더하지 않는다(사용자 2026-09-25) — 결제 직전 주문서에서 읽은 보유 적립금 사용액을 쓴다
        box = a.handoff.get('points_used')
        detail_box = detail.get('points_box')
        if isinstance(detail_box, int | float) and not isinstance(detail_box, bool):
            # 주문 상세를 펼쳐 읽은 보유 적립금 사용액이 있으면 그것을 쓰고, 결제 전 주문서 값과 대조한다
            detail = {**detail, 'points_used': float(detail_box)}
            if isinstance(box, int | float) and not isinstance(box, bool) and abs(float(box) - float(detail_box)) > 1:
                self.note(
                    '적립금 대조',
                    f'결제 전 주문서 보유 적립금 {float(box):,.0f}원 ≠ 주문 상세 {float(detail_box):,.0f}원 — 상세 값으로 기록',
                )
        elif (
            site_of(a).upper() not in ('ABCMART', 'GRANDSTAGE')
            and isinstance(box, int | float) and not isinstance(box, bool) and box >= 0
        ):
            detail = {**detail, 'points_used': min(float(box), float(detail.get('points_used') or 0) or float(box))}
        quoted_reward = a.handoff.get('reward')
        if (
            not detail.get('reward')
            and '네이버' not in f'{detail.get("card") or ""} {a.handoff.get("card") or ""}'
            and isinstance(quoted_reward, int | float)
            and not isinstance(quoted_reward, bool)
            and quoted_reward > 0
        ):
            # 주문 상세에 적립이 안 나온다(ABC·그랜드스테이지: 구매확정 뒤 지급) — 결제 전 견적의 적립으로 원가를 낸다
            # (실기 2026-09-25 HQ2414: 적립 1,640원이 빠져 원가 59,200 기록, 맞는 값 57,560)
            detail = {**detail, 'reward': float(quoted_reward)}
        # 애드픽·샵백 적립은 원가에 넣지 않는다(사용자 2026-09-27) — 주문 상세·견적의 사이트 적립만 쓴다
        detail = with_pay_card(detail, a.handoff)
        naver = '네이버' in f'{detail.get("card") or ""} {a.handoff.get("card") or ""}'
        if naver and not detail.get('payment_verified'):
            # 비밀번호 창이 먼저 떠 카드 확인 전에 결제가 끝난 경우 — 네이버 영수증에서 실제 수단·적립을 읽는다
            # (실기 2026-11-03 4081·4086: 결제는 현대카드로 됐는데 확인값이 없어 기록이 멈췄다)
            receipt = self._naver_receipt(a, sourcing_no)
            if receipt is not None:
                if receipt.get('reward_shown') is False:
                    # 영수증에 적립 칸이 없다 — 네이버페이 기본 적립(결제액 1%)을 쓴다. 견적과 같은 규칙
                    # (사용자 2026-09-25 실측 64,600 → 646. 실기 2026-11-03 4091·4097: 0 으로 둬 견적 오차 1% 로 멈춤)
                    from samba_agent.agents.buyer import NAVERPAY_POINT_RATE

                    base = float(receipt.get('card_paid') or receipt.get('paid') or 0)
                    receipt = {**receipt, 'naver_reward': round(base * NAVERPAY_POINT_RATE)}
                    self.note('네이버 적립', f'영수증에 적립 칸 없음 — 기본 1% {receipt["naver_reward"]:,}원 적용')
                detail = {**detail, **receipt}
                # 검사 단계도 같은 영수증 값으로 원가를 다시 낸다(실기 2026-11-03 4090: 기록 36,050 · 검사 36,866 불일치)
                values['naver_payment'] = {
                    **receipt,
                    'card_issuer': str(receipt.get('card') or '').split(' - ')[-1] if receipt.get('payment_kind') == 'card' else None,
                }
                if site_of(a).upper() == 'LOTTEON':
                    detail['reward_verified'] = True
        if site_of(a).upper() == 'LOTTEON' and naver and detail.get('reward_verified') is not True:
            if not detail.get('payment_verified'):
                raise AgentFailure('needs_ai', '롯데온 실제 적립 미확인 — 0원으로 추정하지 않고 원가 확정 보류, 재결제 금지', FailReason.VERIFY_MISMATCH)
            # 네이버 결제창에서 카드·네이버 적립은 확인했고 롯데온 자체 적립만 못 읽었다 — 롯데온 적립 0원(원가를 높게 잡는 쪽)으로
            # 기록하고 메모에 남긴다. 기록을 멈추면 결제된 주문이 미이행으로 남아 다시 살 위험이 더 크다
            # (실기 2026-11-05 2026110455EE93·2026110557B626: 결제 뒤 기록에서 멈춰 사람이 넣었다)
            detail = {**detail, 'reward': 0}
            self.note('롯데온 적립', '롯데온 자체 적립 미확인 — 0원으로 기록(네이버 적립만 반영)')
        if naver and not detail.get('payment_verified'):
            raise AgentFailure('needs_ai', '네이버 실제 결제수단·적립 미확인 — 원가 확정 보류, 재결제 금지', FailReason.VERIFY_MISMATCH)
        detail = with_art_site_reward(detail, a.handoff)
        cost = actual_cost(detail)
        if 'skydive_reviewed' in a.handoff and (cost is None or cost <= 0):
            raise AgentFailure('needs_ai', '실제 원가 미확인 — 재결제 금지', FailReason.VERIFY_MISMATCH)
        if cost is None:
            self.note('실제 원가', '결제액을 못 읽어 견적 원가로 기록')
            return
        # 원가가 0 이하면 상세를 잘못 읽은 것이다 — 그 값으로 덮어쓰지 않는다(포인트 전액 결제는 결제 0 이어도 원가는 양수다)
        # (실기 2026-09-28 무신사 3474468594: 없는 주문번호의 상세를 읽어 결제 0 · 원가 -80원을 기입했다)
        if cost <= 0:
            self.note(
                '실제 원가',
                f'상세 값이 이상해 견적 원가로 기록(결제 {detail.get("paid")} · 원가 {cost:,.0f}원)',
            )
            return
        quoted = values.get('real_price')
        # 결제 뒤 검토: 결제 전 견적 원가와 실제 원가를 비교한다(견적 스크립트 오류를 결제 뒤에라도 잡는다 —
        # 실기 2026-09-25 노스페이스: 무신사머니 적립을 0으로 읽어 견적이 1만원 높았다, 로라로라: 선할인 중복)
        est = a.handoff.get('cost')
        if isinstance(est, int | float) and not isinstance(est, bool) and est > 0:
            gap = cost - float(est)
            # 결제액은 견적과 같고 주문 상세에서 적립만 더 보인 경우(롯데온 상품별 적립 ~0.5%) — 원가가 싸진 것뿐이라 올리지 않는다
            # (실기 2026-11-14 5245·5268: 적립 522·534원 때문에 -522·-534원 견적 오차로 매번 멈췄다)
            try:
                reward_won = float(detail.get('reward') or 0)
            except (TypeError, ValueError):
                reward_won = 0.0
            reward_only = gap < 0 and reward_won > 0 and abs(gap + reward_won) <= ESTIMATE_GAP_WON
            if reward_only:
                self.note('견적 차이(적립)', f'적립 {reward_won:,.0f}원만큼 원가가 낮아짐 — 결제액은 견적과 같다')
            elif abs(gap) > ESTIMATE_GAP_WON:
                self._estimate_gap = gap
                self.note('⚠ 견적 오차', f'견적 {float(est):,.0f}원 · 실제 {cost:,.0f}원 · 차이 {gap:+,.0f}원 — 견적 스크립트 점검 필요')
        values['real_price'] = cost
        values['paid'] = detail.get('paid')
        values['card'] = detail.get('card')
        self.note(
            '실제 원가',
            f'결제 {detail.get("paid")} · 적립금 {detail.get("points_used") or 0} · 적립 {detail.get("reward") or 0}'
            f' · {detail.get("card") or ""} → 원가 {cost:,.0f}원(견적 {quoted})',
        )

    def _refresh_wave_listing(self, a: Assignment) -> None:
        """삼바웨이브 주문 행의 '업데이트'를 누르고 결과 문구만 근거에 남긴다. 실패해도 기록 결과는 바꾸지 않는다."""
        try:
            out = self.tool(
                'run_script',
                name=WAVE_UPDATE_SCRIPT,
                args=json.dumps({'orderNo': a.order.order_no}, ensure_ascii=False),
            )
        except AgentFailure as e:
            self.note('판매가 업데이트', mask_text(f'못 함({e.reason[:80]})'))
            return
        try:
            result = str(json.loads(split_page_dialogs(out)[0]).get('result') or '')
        except (ValueError, AttributeError):
            result = out.strip()
        self.note('판매가 업데이트', mask_text(result[:120]))

    def _record_via_wave(
        self, a: Assignment, values: dict[str, object], memo_reason: str
    ) -> AgentResult:
        """삼바웨이브 내부 API 로 기입하고 되읽어 확인한다.

        재결제는 절대 하지 않는다(스펙 §6) — 이미 다른 소싱주문번호가 박혀 있으면(409)
        덮어쓰지 않고 사람에게 넘긴다.
        """
        sourcing_no = str(values.get('source_order_no') or '').strip()
        strict = 'skydive_reviewed' in a.handoff
        if strict and (not sourcing_no or not self.read_actual_cost):
            raise AgentFailure('needs_ai', '영수증 번호 또는 실제 원가 검증 누락', FailReason.VERIFY_MISMATCH)
        from samba_agent.ops import rexmonde_bundle

        if rexmonde_bundle.is_rexmonde(str(a.handoff.get('buy_source') or a.order.source)):
            plan = rexmonde_bundle.plan_for(a.order.wave_key, max_age_s=None)
            if plan is not None:
                # 렉스몬드 묶음 — 같은 렉스몬드 주문번호를 묶음의 모든 주문에 배분 원가로 적는다(주문 상세 원가 읽기 없음:
                # 상세의 결제액은 묶음 전체라 한 주문 원가로 쓰면 틀린다)
                return rexmonde_bundle.record_plan(self, a, values, plan, memo_reason)
        if not sourcing_no:
            # 결제 단계가 번호를 못 넘겼다 — 사람에게 넘기기 전에 주문내역(ABC·그랜드스테이지·29CM)에서 한 번 더 찾는다
            # (실기 2026-09-27 job 262: ABC 결제 완료인데 번호 없이 멈춤)
            sourcing_no = (recent_art_order(self, a) or recent_cm29_order(self, a) or '').strip()
            if sourcing_no:
                values['source_order_no'] = sourcing_no
                self.note('소싱 주문번호(주문내역)', sourcing_no)
        if not sourcing_no:
            raise AgentFailure('needs_ai', '기입할 소싱주문번호가 없다', FailReason.UNKNOWN)
        if self.read_actual_cost:
            self._apply_actual_cost(a, values, sourcing_no)
        if strict:
            from samba_agent.agents.skydive_receipt import reconcile_ledger, require

            reconcile_ledger(a.order, values)
        self.step('recorder: 삼바웨이브 기입')
        # 결제는 이미 끝났다 — 삼바웨이브가 재배포 중이면(502·시간 초과) 기입만 여러 번 다시 한다.
        # 예전엔 한 번 실패하면 bridge_down 으로 넘어가 5분 뒤 작업이 처음부터 다시 돌아 두 번 결제됐다
        # (실기 2026-11-16 20261113101940550:001 무신사 네파: 202611161036150002·202611161053560002 중복 결제)
        for _try in range(9):
            try:
                if strict:
                    account_id = self._bought_account_id(a)
                    current = self._wave.get_order(a.order.wave_key)
                    current_ref = current.to_order_ref()
                    require(current_ref.wave_id == a.order.wave_id and current_ref.order_no == a.order.order_no)
                    require(current_ref.product_url == a.order.product_url and current_ref.qty == a.order.qty
                            and current_ref.option == a.order.option and current_ref.source == a.order.source)
                    require(current.status == 'pending' and not current.source_inferred)
                    if current.sourcing_order_number:
                        # 응답 유실 뒤 같은 기록을 다시 쓰지 않고 아래에서 되읽은 값을 대조한다.
                        saved = current
                        break
                    require(not current.cost)
                if _order_type_value(a.expected.get('order_type')) == 'kkadaegi':
                    # 삼바에 사람이 넣은 배송비(>0)는 보존. 0/없음이면 a.expected 값(까대기 2,300원, 포이즌·당근·eBay 는 0)
                    current = self._wave.get_order(a.order.wave_key)  # type: ignore[union-attr]
                    current_fee = float(current.shipping_fee or 0)
                    if current_fee > 0:
                        values['shipping_fee'] = current_fee
                    else:
                        values['shipping_fee'] = float(a.expected.get('shipping_fee') or 0)
                self._wave.record_sourcing(  # type: ignore[union-attr]
                    # 행 id 로 기입한다 — 같은 상품주문번호의 다른 행(다른 사이즈)에 적히지 않게
                    a.order.wave_key,
                    sourcing_order_number=sourcing_no,
                    cost=float(values.get('real_price') or 0),
                    shipping_fee=float(values.get('shipping_fee') or 0),
                    # 주문계정은 실제로 산 계정이다 — 주문에 미리 잡힌 계정과 다를 수 있다(실기: buyer05 주문을
                    # 플레이북대로 buyer01 으로 삼). 못 찾으면 주문이 들고 온 값
                    sourcing_account_id=account_id if strict else self._bought_account_id(a),
                    # 간단메모는 정해진 한 줄(계정·수단·실결제·원가) — LLM 문장을 싣지 않는다.
                    # 도착예정일이 3일을 넘으면 그 줄을 하나 더 붙인다(사용자 2026-09-30)
                    notes=wave_notes(a, values) + (f'\n{memo}' if (memo := _arrival_memo(a, values)) else ''),
                    order_type=_order_type_value(a.expected.get('order_type')),
                    # 재구매(작업 옵션 rebuy_of) — 취소한 소싱주문번호를 새 번호로 덮어쓴다
                    replace=bool(str(a.options.get('rebuy_of') or '').strip()),
                )
                self.step('recorder: 기입 확인')
                # 되읽기도 행 id 로 — 행 id 가 없는 옛 접수는 소싱주문번호로 방금 적은 행을 고른다
                saved = self._wave.get_order(  # type: ignore[union-attr]
                    a.order.wave_key, sourcing_order_number=sourcing_no
                )
                break
            except WaveError as e:
                transient = is_transient(e)
                if transient and _try < 8:
                    self.note('삼바웨이브 대기', f'응답 없음({_try + 1}/9) — 20초 뒤 다시')
                    time.sleep(RECORD_RETRY_WAIT_S)
                    continue
                # 결제는 끝났다 — 중복 번호(409)가 아니면 '결제 완료·기입만 실패'로 넘긴다(자동 재시도가 다시 사지 않게)
                reason = e.reason if e.reason is FailReason.DUPLICATE else FailReason.PAY_INTERRUPTED
                raise AgentFailure(
                    'needs_ai', f'삼바웨이브 기입 실패(결제 완료·재결제 금지 — 소싱주문번호 {sourcing_no}): {e}', reason
                ) from e

        # 응답이 돌려주는 필드만 대조한다 — 목록 모델에 없는 값(소싱주문번호 등)은 확인할 수 없다.
        # PUT 이 200 이면 저장은 된 것이고, 다른 번호가 있었다면 409 로 막혔다
        if strict:
            saved_ref = saved.to_order_ref()
            require(saved_ref.wave_id == a.order.wave_id and saved_ref.order_no == a.order.order_no)
            require(saved_ref.product_url == a.order.product_url and saved_ref.qty == a.order.qty
                    and saved_ref.option == a.order.option and saved_ref.source == a.order.source)
            require(saved.sourcing_order_number == sourcing_no and saved.sourcing_account_id == account_id)
            require(saved.cost == values['real_price'] and saved.shipping_fee == values['shipping_fee'])
        checked = wave_fields(saved)
        diffs = [
            f
            for f, v in checked.items()
            if values.get(f) is not None and _normalize(f, v) != _normalize(f, values.get(f))
        ]
        if diffs:
            raise AgentFailure(
                'fail',
                f'기입 확인 실패(재결제 금지): {", ".join(diffs)}',
                FailReason.VERIFY_MISMATCH,
            )
        self.note(
            '기입 확인',
            json.dumps(checked, ensure_ascii=False)
            if checked
            else '삼바웨이브 응답에 대조할 필드가 없다 — 기입 자체는 200 으로 확인',
        )
        # 교차 검증 장부 — 이 뒤로 삼바웨이브 값이 바뀌면(외부 덮어쓰기) 주기 점검이 잡는다
        if strict:
            bought_at = str(a.handoff.get('buy_source') or a.order.source)
            reconcile_ledger(a.order, values, save=True,
                             site=bought_at if _source_site(bought_at) != _source_site(str(a.order.source)) else None)
        else:
            note_recorded(
                a.order.order_no,
                sourcing_no,
                float(values.get('real_price') or 0),
                float(values.get('shipping_fee') or 0),
                str(a.handoff.get('account') or a.order.account or ''),
                _source_site(str(a.handoff.get('buy_source') or a.order.source)),
                wave_id=a.order.wave_id or '',
            )
        if self.mark_status:
            self._mark_waiting_ship(a, sourcing_no)
            # 이행이 끝난 뒤 판매가를 갱신한다(사용자 2026-09-25: 주문 이행 후 업데이트)
            self._refresh_wave_listing(a)
        gap = getattr(self, '_estimate_gap', None)
        if gap is not None:
            # 기록·배송대기중은 끝났다 — 견적이 틀렸다는 사실만 사람에게 올린다(재결제·취소는 사람이 정한다)
            return AgentResult(
                status='needs_ai',
                reason=f'⚠ 견적 오차 {gap:+,.0f}원 — 기록·배송대기중은 완료(소싱주문번호 {sourcing_no})',
                fail_reason=FailReason.VERIFY_MISMATCH,
                payload={'dry_run': False, 'saved': True, 'values': values, 'via': 'wave', 'estimate_gap': gap},
                evidence=tuple(self.evidence),
            )
        return AgentResult(
            status='ok',
            reason=f'삼바웨이브에 소싱주문번호 {sourcing_no} 를 기입하고 되읽어 확인했다({memo_reason})',
            payload={'dry_run': False, 'saved': True, 'values': values, 'via': 'wave'},
            evidence=tuple(self.evidence),
        )
