# 상품명 속 품번·색상 코드를 소싱처 상품번호로 오추정하지 않는다 — 추정 거절 / 넘김(needs_ai) / 연결 뒤 자동 재접수
# 실기 2026-12-02 20261201135934: 마켓이 상품명을 잘라 끝의 무신사 상품번호가 떨어졌고, 남은 룰루레몬 색상 코드
# 072761 을 무신사 72761(신발)로 추정해 4계정 견적을 세 번 돌고 '옵션 불일치'로 멈췄다(진짜 상품은 5900336)
from datetime import UTC, datetime, timedelta

from samba_agent.agents.registry import Registry
from samba_agent.queue.db import JobQueue
from samba_agent.queue.intake import UNLINKED_ERROR, Intake
from samba_agent.settings import DEFAULT_ROOT
from samba_agent.wave.client import WaveOrder, infer_source, uninferable_reason

NOW = datetime(2026, 12, 2, 9, 0, tzinfo=UTC)
LULU = '매장정품 룰루레몬 LULULEMON LW5IKAA 072761 Align No Line 하이라이즈 팬츠 24inch 아시아 핏 스포츠웨어'
GIORDANO = '매장정품 지오다노 GIORDANO 05325920 골지 터틀넥 긴팔티 325920 2color 캠핑티셔츠'


def test_0으로_시작하는_번호는_상품번호로_추정하지_않는다():
    assert infer_source(LULU) is None
    assert '072761' in (uninferable_reason(LULU) or '')
    # 앞에 다른 번호가 있어도 그쪽으로 물러서지 않는다 — 상품번호는 맨 끝에 붙는다
    assert infer_source('EMPORIO ARMANI UNDERWEAR 2406379289 이글 로고 라운지 티셔츠 블랙 0814336') is None
    assert infer_source('아르마니 2403353095 소프트 코튼 라운지 쇼츠 블랙 0824131509') is None
    assert infer_source('매장정품 지오다노 GIORDANO 01114928 기모 울트라스트레치 테이퍼드') is None


def test_앞_번호의_뒷자리인_번호는_상품번호로_추정하지_않는다():
    assert infer_source(GIORDANO) is None
    assert '325920' in (uninferable_reason(GIORDANO) or '')
    # 끝에 진짜 상품번호가 살아 있으면 그 번호로 추정한다
    kept = '지오다노 GIORDANO 05356531 오버핏 봄 스트링 크로셰 가디건 7GG 356531 2color 6309765 봄'
    assert infer_source(kept) == ('MUSINSA', '6309765')
    assert uninferable_reason(kept) is None


def test_멀쩡한_상품명은_그대로_추정한다():
    name = '매장정품 룰루레몬 LULULEMON LW3HQUS 0002 저지 트레이닝 숏슬리브 셔츠 WHT 스포츠웨어 져지 5732794'
    assert infer_source(name) == ('MUSINSA', '5732794')
    assert uninferable_reason(name) is None
    assert uninferable_reason('나이키 에어포스') is None
    assert infer_source('노스페이스 NP6KP12B 남성 MA 트레이닝 팬츠 LE1215528857') == (
        'LOTTEON',
        'LE1215528857',
    )


def test_주문_모델은_못_믿는_번호를_추정하지_않고_까닭을_남긴다():
    o = WaveOrder(order_number='N', source_site='', product_name=LULU)
    assert not (o.source_site or '').strip()
    assert not o.source_inferred and o.source_url is None and o.inferred_product_id is None
    assert '072761' in (o.inferred_unreliable or '')
    linked = WaveOrder(
        order_number='N',
        source_site='MUSINSA',
        source_url='https://www.musinsa.com/products/5900336',
        product_name=LULU,
    )
    assert linked.inferred_unreliable is None and not linked.source_inferred
    # 잘린 롯데온 번호로 끝나면 접두어 연결이 먼저다
    lotte = WaveOrder(
        order_number='L', source_site='', product_name='스케쳐스 072761 여자로퍼 LE122077228'
    )
    assert lotte.inferred_product_prefix == 'LE122077228' and lotte.inferred_unreliable is None


class _Slack:
    def __init__(self) -> None:
        self.tops: list[str] = []
        self.lines: list[tuple[str | None, str]] = []

    def post_new(self, text: str) -> str | None:
        self.tops.append(text)
        return f'ts{len(self.tops)}'

    def post_line(self, thread_ts, text) -> bool:
        self.lines.append((thread_ts, text))
        return True


class _Wave:
    """intake 가 쓰는 삼바웨이브 호출만 흉내 낸다 — 연결·취소 호출을 기록한다."""

    def __init__(self, orders) -> None:
        self.orders = orders
        self.linked: list[tuple[str, str]] = []
        self.set_calls: list[tuple[str, str]] = []

    def pending_orders(self, days: int = 7, limit: int = 100):
        return list(self.orders)

    def market_cancelled_pending(self, days: int = 14):
        return []

    def link_product(self, order_no: str, site_product_id: str, source_site: str = 'MUSINSA'):
        self.linked.append((order_no, site_product_id))
        return {'collected': False, 'linked_orders': 1}

    def set_cancel_requested(self, order_no: str, reason: str, flag=None) -> bool:
        self.set_calls.append((order_no, reason))
        return True


def _order(**over) -> WaveOrder:
    return WaveOrder(
        order_number='20261201135934',
        id='ord_LULU',
        source_site=over.pop('source_site', ''),
        product_name=LULU,
        product_option='S',
        seller='현대H몰(MANOL06)',
        paid_at=NOW - timedelta(hours=10),
        **over,
    )


def test_못_믿는_번호의_주문은_사지도_취소하지도_않고_한_번_넘긴다(tmp_path, monkeypatch):
    from samba_agent.queue import intake as intake_mod

    monkeypatch.setattr(intake_mod, 'UNLINKED_CANCEL_AFTER', timedelta(seconds=0))
    reg = Registry.load(DEFAULT_ROOT)
    q = JobQueue(tmp_path / 'jobs.sqlite')
    slack = _Slack()
    wave = _Wave([_order()])
    intake = Intake(
        wave, q, reg, slack.post_new, slack.post_line, days=7, sources=frozenset({'MUSINSA'})
    )
    report = intake.run_once()
    assert report.enqueued == 0
    assert wave.linked == []  # 색상 코드로 수집상품 연결(새 수집)을 부탁하지 않는다
    assert wave.set_calls == []  # 소싱처 매칭 실패로 취소하지 않는다
    assert q.claim() is None  # 사러 가지 않는다
    job = q.find('20261201135934', 'ord_LULU')
    assert job is not None and (job.state, job.error) == ('needs_ai', UNLINKED_ERROR)
    assert any('072761' in text and '품번' in text for _ts, text in slack.lines)

    intake.run_once()  # 다음 주기 — 되풀이하지 않고, 한참 지나도 취소하지 않는다
    assert len(slack.tops) == 1 and wave.set_calls == [] and wave.linked == []
    assert q.find('20261201135934', 'ord_LULU').state == 'needs_ai'


def test_넘겨_둔_주문은_소싱처가_연결되면_스스로_다시_접수한다(tmp_path):
    reg = Registry.load(DEFAULT_ROOT)
    q = JobQueue(tmp_path / 'jobs.sqlite')
    slack = _Slack()
    wave = _Wave([_order()])
    intake = Intake(
        wave, q, reg, slack.post_new, slack.post_line, days=7, sources=frozenset({'MUSINSA'})
    )
    intake.run_once()
    assert q.claim() is None
    # 품번으로 찾은 수집상품에 이어 삼바에 소싱처·상품 주소가 채워졌다
    wave.orders = [
        _order(source_site='MUSINSA', source_url='https://www.musinsa.com/products/5900336')
    ]
    intake.run_once()
    job = q.claim()
    assert job is not None and job.order_no == '20261201135934' and job.wave_id == 'ord_LULU'
    assert wave.linked == [] and wave.set_calls == []
