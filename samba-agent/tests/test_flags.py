"""가격X·재고X 표시 — 토글 버튼이라 이미 붙어 있으면 누르지 않고, 누른 뒤 태그로 확인한다."""

from samba_agent.failures import FailReason
from samba_agent.wave.client import (
    WaveError,
    WaveOrderDetail,
    infer_lotteon_prefix,
    infer_musinsa_product_id,
    infer_source,
)
from samba_agent.wave.flags import FlagMarker, flag_for


class _Wave:
    def __init__(self, tags: list[str], changed: bool = True) -> None:
        self.tags = tags
        self.changed = changed
        self.calls: list[tuple[str, str, str | None]] = []
        self.memos: list[tuple[str, str]] = []

    def get_order(self, order_no: str) -> WaveOrderDetail:
        return WaveOrderDetail(order_number=order_no, action_tag=','.join(self.tags))

    def set_cancel_requested(self, order_no: str, reason: str, flag: str | None = None) -> bool:
        self.calls.append((order_no, reason, flag))
        if flag and flag not in self.tags:
            self.tags.append(flag)
        return self.changed

    def add_memo(self, order_no: str, line: str) -> bool:
        self.memos.append((order_no, line))
        return True


def test_실패_사유별_표시():
    assert flag_for('margin') == ('no_price', '가격X')
    assert flag_for('out_of_stock') == ('no_stock', '재고X')
    assert flag_for('unknown') is None
    assert flag_for(None) is None


def test_가격X_태그와_취소요청을_API_로_한_번에():
    wave = _Wave(['kkadaegi'])
    out = FlagMarker(wave).mark('A1', 'margin')  # type: ignore[arg-type]
    assert out == '가격X 표시함 · 취소요청으로 바꿈'
    assert wave.calls == [('A1', 'margin', 'no_price')]


def test_이미_취소요청이면_그대로_알린다():
    wave = _Wave(['no_stock'], changed=False)
    assert FlagMarker(wave).mark('A1', 'out_of_stock') == '재고X 표시함 · 이미 취소요청'  # type: ignore[arg-type]


def test_이미_취소중이어도_새_근거메모를_남긴다():
    wave = _Wave(['no_stock'], changed=False)
    FlagMarker(wave).mark('A1', 'out_of_stock', '사이즈 200(매진) 직접 확인')
    assert wave.memos == [('A1', '[취소근거] 사이즈 200(매진) 직접 확인')]


def test_해당_없는_사유는_아무것도_안_한다():
    wave = _Wave([])
    assert FlagMarker(wave).mark('A1', 'captcha') is None  # type: ignore[arg-type]
    assert wave.calls == []


class _FlakyWave(_Wave):
    """처음 몇 번은 삼바웨이브가 오류를 내는 가짜 — 취소중 바꾸기(put)·주문 읽기(get) 를 따로 고장 낼 수 있다."""

    def __init__(self, errors: list[WaveError], *, on: str = 'put', status: str = '') -> None:
        super().__init__([])
        self.errors = errors
        self.on = on
        self.status = status

    def get_order(self, order_no: str) -> WaveOrderDetail:
        if self.on == 'get' and self.errors:
            raise self.errors.pop(0)
        return WaveOrderDetail(
            order_number=order_no, action_tag=','.join(self.tags), status=self.status
        )

    def set_cancel_requested(self, order_no: str, reason: str, flag: str | None = None) -> bool:
        if self.on == 'put' and self.errors:
            raise self.errors.pop(0)
        return super().set_cancel_requested(order_no, reason, flag)


def _gateway(status: int = 502) -> WaveError:
    return WaveError(FailReason.UNKNOWN, f'삼바웨이브 {status}:', status)


def test_삼바웨이브가_잠깐_502면_기다렸다_다시_해서_취소중으로_바꾼다():
    """실기 2026-11-30 09:46 20261129054784: 품절 확인 뒤 취소중으로 바꾸는 순간 502 — 한 번만 부르고 끝내
    메모만 붙고 주문접수에 남았다. 기다렸다 다시 부르면 된다."""
    wave = _FlakyWave([_gateway(), _gateway()])
    waited: list[float] = []
    marker = FlagMarker(wave, sleep=waited.append)  # type: ignore[arg-type]
    assert marker.mark('A1', 'out_of_stock', 'M (품절) 확인') == '재고X 표시함 · 취소요청으로 바꿈'
    assert waited == [5.0, 15.0]
    assert wave.calls == [('A1', 'M (품절) 확인', 'no_stock')]


def test_연결_실패와_시간_초과도_다시_한다():
    wave = _FlakyWave(
        [WaveError(FailReason.BRIDGE_DOWN, '삼바웨이브 시간 초과: /orders/A1/status')]
    )
    waited: list[float] = []
    out = FlagMarker(wave, sleep=waited.append).mark('A1', 'margin')  # type: ignore[arg-type]
    assert out == '가격X 표시함 · 취소요청으로 바꿈'
    assert waited == [5.0]


def test_끝까지_안_되면_실패로_알린다():
    wave = _FlakyWave([_gateway() for _ in range(9)])
    waited: list[float] = []
    out = FlagMarker(wave, sleep=waited.append).mark('A1', 'out_of_stock')  # type: ignore[arg-type]
    assert out == '재고X·취소요청 실패: 삼바웨이브 502:'
    assert waited == [5.0, 15.0, 30.0, 60.0]
    assert wave.calls == []


def test_일시_오류가_아니면_기다리지_않고_바로_실패로_알린다():
    """행이 여럿(422)·권한(401) 같은 오류는 다시 불러도 같다."""
    wave = _FlakyWave([_gateway(422)])
    waited: list[float] = []
    out = FlagMarker(wave, sleep=waited.append).mark('A1', 'out_of_stock')  # type: ignore[arg-type]
    assert out == '재고X·취소요청 실패: 삼바웨이브 422:'
    assert waited == []


def test_취소중_확인도_잠깐_안_되면_짧게_다시_본다():
    wave = _FlakyWave([_gateway()], on='get', status='cancelling')
    wave.tags.append('no_stock')
    waited: list[float] = []
    marker = FlagMarker(wave, sleep=waited.append)  # type: ignore[arg-type]
    assert marker.confirmed('A1', 'out_of_stock') is True
    assert waited == [5.0]
    # 확인은 두 번까지만 기다린다(5초·15초) — 끝내 안 되면 오류를 그대로 올린다(작업은 수리 상태로 남는다)
    down = _FlakyWave([_gateway() for _ in range(9)], on='get', status='cancelling')
    waited.clear()
    try:
        FlagMarker(down, sleep=waited.append).confirmed('A1', 'out_of_stock')  # type: ignore[arg-type]
    except WaveError as e:
        assert e.status == 502
    else:
        raise AssertionError('오류가 올라와야 한다')
    assert waited == [5.0, 15.0]


def test_상품명_끝_숫자로_무신사_상품번호를_추정한다():
    """소싱처 미등록 주문(사용자 2026-09-25) — 10자리 품번은 건너뛰고 마지막 5~8자리 숫자."""
    assert (
        infer_musinsa_product_id('매장정품 르무통 LEMOUTON 5009530519 메이트 오렌지 3347853')
        == '3347853'
    )
    # 앞 번호(05415547)의 뒷자리를 한 번 더 적은 것은 지오다노 품번이다 — 진짜 상품번호는 잘려 나갔다
    # (삼바 주문 150일치 대조 2026-12-02: 이 모양 33건이 모두 오추정, 415547 은 2026-09-25 '삭제된 상품'으로 샜다)
    assert infer_musinsa_product_id('남자데님팬츠 05415547 와이드 쿨 데님 415547 3colo') is None
    assert infer_musinsa_product_id('남자데님팬츠 05415547 와이드 쿨 데님 415547 3color 6309765') == '6309765'
    assert infer_musinsa_product_id('나이키 에어포스') is None
    o = WaveOrderDetail(order_number='N', source_site='', product_name='르무통 메이트 블랙 3347848')
    assert (o.source_site, o.source_url, o.source_inferred) == (
        'MUSINSA',
        'https://www.musinsa.com/products/3347848',
        True,
    )
    kept = WaveOrderDetail(order_number='K', source_site='29CM', product_name='티셔츠 1234567')
    assert (kept.source_site, kept.source_inferred) == ('29CM', False)


def test_상품명_끝_번호로_소싱처를_가른다():
    """LE+10자리 롯데온 · 10자리 ABC마트 · 5~8자리 무신사 — 마지막 번호로 정한다(사용자 2026-09-25)."""
    assert infer_source(
        '나이키 DV5456 300 코트 버로우 로우 리크래프트 보이그레이드 통기성 커플샌들 1010109335'
    ) == (
        'ABCmart',
        '1010109335',
    )
    assert infer_source(
        '노스페이스 NP6KP12B 남성 MA 트레이닝 팬츠 카고팬츠 레귤러핏 LE1215528857'
    ) == (
        'LOTTEON',
        'LE1215528857',
    )
    assert infer_source('르무통 LEMOUTON 5009530519 메이트 오렌지 3347853') == (
        'MUSINSA',
        '3347853',
    )
    assert infer_source('티셔츠 123456789') == ('FashionPlus', '123456789')  # 9자리는 패션플러스
    assert infer_source('수영복 A4FL1LH08 1000618616029') == (
        'SSG',
        '1000618616029',
    )  # 13자리(1000…)는 SSG
    assert infer_source('티셔츠 12345678901') is None  # 11자리는 모른다
    o = WaveOrderDetail(order_number='L', source_site='', product_name='팬츠 LE1215528857')
    assert (o.source_site, o.source_url, o.inferred_product_id) == (
        'LOTTEON',
        'https://www.lotteon.com/p/product/LE1215528857',
        'LE1215528857',
    )


def test_상품명이_잘려_롯데온_번호_뒷자리가_없으면_접두어만_둔다():
    """실기 2026-10-07 현대H몰 '… 여자로퍼 LE122077228' → 수집상품 LE1220772281. 소싱처는 추정하지 않는다."""
    assert (
        infer_lotteon_prefix('스케쳐스 여성 클레오 플렉스 웨지 여성플랫슈즈 여자로퍼 LE122077228')
        == 'LE122077228'
    )
    assert infer_lotteon_prefix('나이키 러닝 탑 LE12203144') == 'LE12203144'
    assert infer_lotteon_prefix('팬츠 LE1215528857') is None  # 온전한 번호는 추정 쪽
    assert infer_lotteon_prefix('LE122077228 차콜') is None  # 끝이 아니면 잘린 것이 아니다
    assert infer_lotteon_prefix('티셔츠 LE12345') is None  # 너무 짧다
    o = WaveOrderDetail(order_number='H', source_site='', product_name='여자로퍼 LE122077228')
    assert (o.source_site, o.source_inferred, o.inferred_product_prefix) == (
        '',
        False,
        'LE122077228',
    )
    kept = WaveOrderDetail(order_number='K', source_site='SSG', product_name='여자로퍼 LE122077228')
    assert kept.inferred_product_prefix is None
