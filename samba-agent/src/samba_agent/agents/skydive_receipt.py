"""판매처 영수증과 이미 확정된 결제 원장을 읽어 대조한다. 여기서는 결제를 확정하지 않는다."""

import logging
import re
import sqlite3
import time
from contextlib import closing

from samba_agent.agents.base import AgentFailure
from samba_agent.agents.skydive_enuri import _profile_tabs
from samba_agent.agents.skydive_sellers import CROSS_BUY, seller_of
from samba_agent.failures import FailReason
from samba_agent.ops.crosscheck import LedgerRow, check_review_ledger
from samba_agent.profiles import profile_of
from samba_agent.queue import pay_guard

_log = logging.getLogger(__name__)

DETAIL = 'https://www.musinsa.com/order/order-detail/'


def reconcile_ledger(order, values=None, *, save=False, site=None):
    """메인 결제 DB 옆 장부와 연결됐는지 확인한다. 기존 기록은 수정하지 않는다."""
    try:
        receipt = None
        if values is not None:
            receipt = LedgerRow(
                order_no=order.order_no, wave_id=order.wave_id, site=site or order.source,
                account=values['account'], source_order_no=values['source_order_no'],
                cost=float(values['real_price']), shipping_fee=float(values['shipping_fee']), recorded_at='',
            )
        check_review_ledger(pay_guard.DEFAULT_DB.with_name('ledger.sqlite'), order.order_no, order.wave_id,
                            receipt=receipt, save=save)
    except (OSError, sqlite3.Error, KeyError, TypeError, ValueError) as exc:
        raise AgentFailure('needs_ai', '교차검증 장부 연결·대조 실패 — 결제 및 재결제 금지',
                           FailReason.VERIFY_MISMATCH) from exc


def require(condition):
    if not condition:
        raise AgentFailure('needs_ai', 'Skydive 결제 근거 불일치 또는 누락 — 재결제 금지', FailReason.VERIFY_MISMATCH)


def checked_body(page, url, number, *, detail):
    """주소, 주문번호 라벨, 실제 본문을 분리한다. 요청 인자나 URL만으로 번호를 만들지 않는다."""
    head, sep, body = page.partition('PAGE TEXT:')
    require(sep and re.findall(r'^URL:\s*(\S+)\s*$', head, re.MULTILINE) == [url])
    labels = re.findall(r'주문\s*번호', page)
    numbers = re.findall(r'주문\s*번호\s*[:：]?\s*(20[0-9]{16})(?![0-9])', page)
    require(len(labels) == len(numbers) and all(n == number for n in numbers))
    if detail:
        require(re.findall(r'주문\s*번호\s*[:：]?\s*(20[0-9]{16})(?![0-9])', body) == [number])
    return ' '.join(body.split())


def verify_detail(a, verifier, number, page):
    """읽은 값으로만 기존 수취인·주소·옵션 검증기를 호출한다. 화면 원문은 저장하지 않는다."""
    require(re.fullmatch('20[0-9]{16}', number))
    text = checked_body(page, DETAIL + number, number, detail=True)
    # '취소 요청'은 상품 준비 중일 때 늘 보이는 버튼 글자다(실기 2026-12-22 8959) — 진짜 상태는 아래 상태 칸으로 본다
    require(not re.search(r'취소\s*(?:완료|처리)|환불\s*완료|입금\s*대기', text))
    require(text.count('주문 상품') == 1 and text.count('결제 정보') == 1)
    shipping, rest = text.split('주문 상품')
    items, payment = rest.split('결제 정보')
    require(re.match(r'\s*1\s*개\s*(?:결제 완료|상품 준비 중|배송 준비 중)', items))
    amounts = re.findall(r'결제 금액\s*(?:\d+%\s*)?([\d,]+)\s*원', payment)
    paid = a.handoff.get('paid')
    require(type(paid) in (int, float) and paid > 0 and int(paid) == paid)
    require(amounts in ([str(int(paid))], [format(int(paid), ',')]))
    require(any(v and str(v) in payment for v in (a.handoff.get('card'), a.handoff.get('card_issuer'))))
    links = re.findall(r'href=https://(?:www\.)?musinsa\.com/(?:app/)?products/(\d+)(?=[/?#\s]|$)', page)
    require(set(links) == {str(a.handoff['product_no'])})
    selected = ' '.join(str(a.handoff['selected']).split())
    require(selected and re.findall(r'/\s*([0-9]+)\s*개\b', items) == ['1'])
    match = re.search(r'(?<!\S)(' + re.escape(selected) + r')\s*/\s*([0-9]+)\s*개\b', items)
    require(match and a.order.qty == 1 and a.handoff.get('order_type') in seller_of('MUSINSA').order_types)
    shipping = shipping.partition(number)[2]
    mismatch, missing = verifier._identity_check(a, {
        'shipping_text': shipping, 'selected': match[1], 'qty': match[2],
    })
    # 영수증 옵션은 위에서 결제 직전에 고른 옵션과 똑같은지 봤다. 주문 글자('블랙 LXL 미국 버전')와 가게 글자('LXL')가
    # 다르다고 기록을 막으면 산 주문이 주문접수로 남아 또 사게 된다(실기 2026-12-22 8959)
    require(shipping.strip() and not missing and set(mismatch) <= {'option'})


def read_detail(bridge, verifier, a, number):
    """전용 레인으로 상세 주소를 한 번만 연다. 잘못된 주소나 계정이 보이면 즉시 중단한다."""
    require(re.fullmatch('20[0-9]{16}', number))
    url = DETAIL + number
    profile = profile_of(a.handoff['account'])
    require(profile and profile != 'default')
    with _profile_tabs(bridge) as (call, rows):
        tab = re.search(r'tab ([a-z0-9-]{8,})', call('new_tab', url=url, profile=profile))
        require(tab)
        call('switch_tab', id=tab[1])

        def current():
            tabs = rows()
            require(len(tabs) == 1)
            t = tabs[0]
            require(t['id'] == tab[1] and t['profile'] == profile and t['kind'] == 'tab' and t['active'])
            # 레인 목록엔 lane 이름이 붙지 않는다(앱 lane-tabs.ts) — 다른 표시(사람 탭 등)가 있으면 거절
            require(t.get('lane') is None or t['lane'].startswith('sky-profile-'))
            return t['url']

        reached = False
        for _ in range(20):
            location = current()
            if not reached and location in ('', 'about:blank'):
                time.sleep(0.25)
                continue
            require(location == url)
            reached = True
            page = call('get_page')
            require(current() == url)
            body = checked_body(page, url, number, detail=False)
            if '결제 정보' in body:
                verify_detail(a, verifier, number, page)
                require(current() == url)
                return
            time.sleep(0.25)
        require(False)


def check_detail(a, verifier, detail, number, note):
    """무신사 밖 소싱처 — 주문 상세에서 읽은 값이 하나라도 다르면 멈춘다.

    돈은 이미 나갔다. 화면이 가려 못 읽은 칸('홍*동' 등)만으로 기록을 막으면 산 주문이 주문접수로 남아 다시 사게 된다 —
    못 읽은 칸은 남기고 기록하고, 최종 검증 단계가 한 번 더 본다.
    """
    h = a.handoff
    status = re.sub(r'\s', '', str(detail.get('status') or ''))
    require(str(detail.get('source_order_no')) == number)
    # 롯데온 상세는 상태 칸이 비어 읽힐 때가 있다(실기 2026-12-22) — 못 읽음은 아래에 남기고, 취소·반품처럼 다른 글자면 멈춘다
    waiting = ('선물수락대기', '주문접수') if h.get('buy_source') == 'SSG' else ()
    require(status in ('', '결제완료', '상품준비중', '배송준비중', '출고지시', *waiting))

    def won(value):
        require(type(value) in (int, float) and value >= 0)
        return value

    spent = won(detail.get('paid')) + won(detail.get('points_used') or 0)
    # 결제 단계가 포인트를 더 쓰면 카드 결제액만 준다 — 합계가 주문서 합계를 넘으면 안 된다
    require(0 < spent <= won(h.get('paid')) + won(h.get('points_used') or 0) + 10)
    if detail.get('product_no'):
        require(str(detail['product_no']) == str(h['product_no']))
    mismatch, missing = verifier._identity_check(a, detail)
    require(not mismatch)
    missing = [*missing, *([] if status else ['주문상태'])]
    if missing:
        note('영수증 대조', '화면에서 못 읽은 칸: ' + ', '.join(missing))


def check_record(a, wave, bridge, verifier):
    """결제 증명은 이미 같은 주문·행·판매처·계정·결제액으로 원장에 확정돼 있어야 한다."""
    try:
        h, o = a.handoff, a.order
        number = a.expected['source_order_no']
        require(wave is not None and bridge is not None and verifier is not None)
        seller = seller_of(h['buy_source'])
        require(h.get('skydive_reviewed') is True and seller is not None)
        # 다른 소싱처에서 산 것은 결제 단계가 Skydive 가 고른 그 상품인지 이미 대조했다 — 여기서는 산 상품 주소로 본다
        crossed = seller_of(o.source) is not seller
        require(not crossed or h['buy_source'] in CROSS_BUY.values())
        require(h['source_order_no'] == number and seller.is_number(number))
        require(not h.get('ship_mismatch') and not a.options.get('rebuy_of'))
        require(not a.options.get('account') or a.options['account'] == h['account'])
        link = h.get('product_url') if crossed else o.product_url
        require(o.wave_id and h['product_no'] and seller.product(link) == str(h['product_no']))
        uri = pay_guard.DEFAULT_DB.resolve(strict=True).as_uri() + '?mode=ro'
        with closing(sqlite3.connect(uri, uri=True)) as db:
            rows = db.execute(
                "SELECT order_no,wave_id,source,account,product,option,amount,state,source_order_no,note "
                "FROM pay_attempts WHERE state!='unpaid_confirmed' AND "
                "(order_no=? OR wave_id=? OR (source=? AND source_order_no=?))",
                (o.order_no, o.wave_id, h['buy_source'], number),
            ).fetchall()
        marker = pay_guard.review_note(h['skydive_request_id'])
        require(rows == [(o.order_no, o.wave_id, h['buy_source'], h['account'], o.sku, o.option or '', h['paid'], 'paid', number, marker)])
        # 무신사 밖 소싱처의 주문 상세는 기록 단계가 소싱처 스크립트로 읽어 check_detail 로 대조한다
        if h['buy_source'] == 'MUSINSA':
            read_detail(bridge, verifier, a, number)
    except AgentFailure:
        raise
    except Exception as exc:
        _log.warning('Skydive 영수증 대조 오류: %s', type(exc).__name__, exc_info=True)
        raise AgentFailure('needs_ai', 'Skydive 영수증 대조 실패 — 재결제 금지', FailReason.VERIFY_MISMATCH) from exc
