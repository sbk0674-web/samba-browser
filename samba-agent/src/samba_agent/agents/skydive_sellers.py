"""Skydive 로 결제까지 넘길 수 있는 소싱처와 소싱처마다 다른 화면 규칙.

여기에 없는 소싱처의 주문은 사지 않고 멈춘다(사장님 지시 2026-12-22: Skydive 방식으로만 주문).
주소·주문번호·로그인 표시는 auto-pc 실제 화면에서 확인한 것만 적는다.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

_BLOCKED = re.compile(r'captcha|접근이 제한|사람인지 확인|Incapsula|비밀번호 변경 안내', re.IGNORECASE)


def _https(url: str):
    try:
        u = urlsplit(url or '')
        ok = u.scheme == 'https' and u.port in (None, 443) and u.username is None
    except ValueError:
        return None
    return u if ok else None


def _musinsa_product(url: str) -> str:
    m = re.fullmatch(r'https://www\.musinsa\.com/products/([0-9]+)', url or '')
    return m[1] if m else ''


def _lotteon_product(url: str) -> str:
    u = _https(url)
    m = u and u.hostname == 'www.lotteon.com' and re.fullmatch(r'/p/product/([A-Z]{2}[0-9]{6,14})', u.path)
    return m[1] if m else ''


def _cm29_product(url: str) -> str:
    u = _https(url)
    m = u and u.hostname == 'www.29cm.co.kr' and re.fullmatch(r'/products/([0-9]+)', u.path)
    return m[1] if m else ''


def _art_product(url: str) -> str:
    # www.a-rt.com/product 는 열리면서 abcmart·grandstage 의 /product/new 로 옮겨 간다(실기 2026-12-22) — 상품번호로 본다
    u = _https(url)
    if not u or u.hostname not in ('www.a-rt.com', 'abcmart.a-rt.com', 'grandstage.a-rt.com'):
        return ''
    numbers = parse_qs(u.query).get('prdtNo', [])
    ok = u.path in ('/product', '/product/new') and len(numbers) == 1 and re.fullmatch('[0-9]{6,14}', numbers[0])
    return numbers[0] if ok else ''


def _rexmonde_product(url: str) -> str:
    u = _https(url)
    numbers = parse_qs(u.query).get('no', []) if u and u.hostname == 'www.rexmonde.com' else []
    ok = u and u.path == '/products/view' and len(numbers) == 1 and re.fullmatch('[0-9]{4,10}', numbers[0])
    return numbers[0] if ok else ''


def _ssg_product(url: str) -> str:
    u = _https(url)
    numbers = parse_qs(u.query).get('itemId', []) if u else []
    ok = (u and u.hostname in ('www.ssg.com', 'department.ssg.com', 'shinsegaemall.ssg.com')
          and u.path == '/item/itemView.ssg' and len(numbers) == 1 and re.fullmatch('[0-9]{10,14}', numbers[0]))
    return numbers[0] if ok else ''


def _ssg_view(url: str) -> str:
    # 신세계백화점 화면(department.ssg.com)에는 로그인 표시가 없다. 같은 상품을 www.ssg.com 으로 열면
    # '로그인'/'로그아웃' 이 보이고 값도 같다(실기 2026-12-22 edelvise06)
    site = parse_qs(urlsplit(url).query).get('siteNo', [])
    mall = f'&siteNo={site[0]}' if len(site) == 1 and re.fullmatch('[0-9]{4}', site[0]) else ''
    return f'https://www.ssg.com/item/itemView.ssg?itemId={_ssg_product(url)}{mall}'


@dataclass(frozen=True)
class Seller:
    """한 소싱처의 화면 규칙. 비밀값이나 고객 정보는 담지 않는다."""

    shop: str  # 지시문에 쓰는 이름(영문)
    product: Callable[[str], str]  # 상품 주소 → 상품번호. 이 소싱처 상품 주소가 아니면 ''
    sheet: str  # 주문서 주소
    number: str  # 소싱 주문번호
    signed: str = ''  # 로그인된 화면의 요소
    guest: str = ''  # 로그인 안 된 화면의 요소
    benefit: str = ''  # 로그인 계정의 쿠폰까지 적용된 값에 붙는 화면 글자
    prepare_s: int = 0  # Skydive 답 뒤 주문서를 만드는 데 더 주는 시간(초)
    must_show: str = ''  # 상품 화면에 꼭 있어야 하는 글자(백화점 판매분 확인)
    view: Callable[[str], str] = str  # 로그인 표시가 보이는 같은 상품 주소
    order_types: tuple[str, ...] = ('direct', 'kkadaegi')  # 맡을 수 있는 배송 종류

    def shipping_ready(self, fields: dict[str, object]) -> bool:
        """주문서에 받는 곳이 들어갔고 이 소싱처가 맡는 배송 종류인가.

        선물하기 주문서에는 주소가 안 보여 주소 열쇠가 없다. 받는 분은 구매 단계가 선물 화면에서 이름·도로명·상세를
        되읽어 맞을 때만 주문서로 넘어간다(ssg_gift_address) — 못 맞추면 거기서 멈춘다.
        """
        kind = fields.get('order_type')
        return (kind in self.order_types and fields.get('shipping_set') is True
                and bool(fields.get('ship_key') or kind == 'gift'))

    def is_sheet(self, url: str) -> bool:
        return re.fullmatch(self.sheet, url or '') is not None

    def is_number(self, value: object) -> bool:
        return isinstance(value, str) and re.fullmatch(self.number, value) is not None

    def same_product(self, url: str, product: str) -> bool:
        return bool(self.product(product)) and self.product(url) == self.product(product)

    def login_state(self, page: str) -> bool | None:
        """True 로그인됨 · False 로그인 안 됨 · None 아직 화면이 덜 떴다. 사람 확인 화면이면 ValueError."""
        if _BLOCKED.search(page):
            raise ValueError('소싱처 사람 확인 화면 또는 접근 제한')
        head = page.partition('PAGE TEXT')[0]
        signed, guest = bool(re.search(self.signed, head)), bool(re.search(self.guest, head))
        return None if signed == guest else signed


_ART = Seller(
    shop='ABC Mart',
    product=_art_product,
    sheet=r'https://(?:abcmart|grandstage)\.a-rt\.com/order(?:[?#].*)?',
    number='20[0-9]{11}',
    signed=r'(?:button|link|clickable) "LOGOUT"',
    guest=r'(?:button|link|clickable) "LOGIN"',
    benefit='최대 혜택가',
    prepare_s=600,
)
SELLERS = {
    'MUSINSA': Seller(
        shop='Musinsa',
        product=_musinsa_product,
        sheet=r'https://www\.musinsa\.com/order/order-form',
        number='20[0-9]{16}',
        benefit='나의 할인가',
    ),
    'LOTTEON': Seller(
        shop='LOTTE ON',
        product=_lotteon_product,
        sheet=r'https://www\.lotteon\.com/p/(?:order/)?orderSheet(?:[/?#].*)?',
        number='20[0-9]{14}',
        signed=r'(?:button|link) "로그아웃"',
        guest=r'(?:button|link) "로그인(?:/회원가입)?"',
        benefit='나의 혜택가',
        prepare_s=600,
    ),
    '29CM': Seller(
        shop='29CM',
        product=_cm29_product,
        sheet=r'https://www\.29cm\.co\.kr/order/checkout(?:[/?#].*)?',
        number='ORD20[0-9]{6}-[0-9]{7}',
        signed=r'button "로그아웃"',
        guest=r'button "로그인/회원가입"',
        benefit='나의 구매 가능 가격',
        prepare_s=600,
    ),
    # 묶음 규칙이 따로 있어 skydive_bundle 로만 산다
    'REXMONDE': Seller(
        shop='Rexmonde',
        product=_rexmonde_product,
        sheet=r'https://www\.rexmonde\.com/baskets/order_view(?:[/?#].*)?',
        number='[0-9]{8,12}',
        signed=r'link "LOGOUT"',
        guest=r'link "LOGIN"',
        benefit='맞춤가',
        prepare_s=600,
    ),
    # 신세계백화점 판매분만. 까대기 말고는 선물하기로 산다(sources.yaml gift_unless_poison)
    'SSG': Seller(
        shop='SSG',
        product=_ssg_product,
        sheet=r'https://pay\.ssg\.com/order/ordPage\.ssg(?:[?#].*)?',
        number='20[0-9]{6}[0-9A-F]{6}',
        signed=r'link "로그아웃"',
        guest=r'link "로그인"',
        benefit='최적가',
        prepare_s=900,
        must_show='백화점 상품 안내',
        view=_ssg_view,
        order_types=('direct', 'kkadaegi', 'gift'),
    ),
    'ABCmart': _ART,
    'GrandStage': _ART,
}


# 에누리에서 더 싸면 주문 소싱처 대신 사는 곳(Skydive 답 이름 → 소싱처). 사장님 지시 2026-12-22: SSG 가 더 싸면 SSG 에서 산다
CROSS_BUY = {'SSG': 'SSG'}


def seller_of(source: object) -> Seller | None:
    return SELLERS.get(source) if isinstance(source, str) else None


# 삼바가 마켓 상품명에 붙여 둔 소싱처 상품번호 — 제조사 품번이 아니라서 에누리에서 찾으면 안 된다
_LISTING_NO = re.compile(r'(?<![A-Z0-9])(?:LE|PD|LO|LM)[0-9]{8,12}(?![A-Z0-9])')


def without_listing_no(text: str) -> str:
    return _LISTING_NO.sub(' ', text or '')


def page_model(source: str, page: str) -> str:
    """로그인된 원상품 화면에서 제조사 품번을 읽는다. 추천 상품이 섞이지 않는 칸만 본다. 없으면 ''."""
    from samba_agent.agents.buyer import model_code_of

    if seller_of(source) is _ART:
        m = re.findall(r'스타일코드\s*[:：]\s*([A-Z0-9-]{4,24})\s*색상코드\s*[:：]\s*([A-Z0-9]{1,5})\b',
                       page.partition('PAGE TEXT')[2])
        return f'{m[0][0]}-{m[0][1]}' if len(set(m)) == 1 else ''
    if source == '29CM':
        title = re.search(r'^TITLE: (.*?) - 모든 취향 곁에, 29CM$', page.partition('PAGE TEXT')[0], re.MULTILINE)
        text = title[1].strip() if title else ''
        # 제목 끝이 품번이다('… / S101836-1001', '… 78 1183B411_250', '…탱크1390241-100') — 앞쪽만 읽으면 색 코드가 빠진다
        last = re.search(r'(?<![A-Z0-9])([A-Z0-9]{5,12}(?:[-_][A-Z0-9]{1,5}){0,2})$', text)
        if last and len(re.findall('[0-9]', last[1])) >= 3 and re.search('[A-Z_-]', last[1]):
            return last[1].replace('_', '-')
        # ' / ' 뒤 숫자만인 품번(닥터마틴 '… / 43619200', 실기 2026-12-22 8964)
        digits = re.search(r' / ([0-9]{7,10})$', text)
        if digits:
            return digits[1]
        return model_code_of(text)
    if source == 'REXMONDE':
        # 제목 끝 괄호가 품번이다('[J.LINDEBERG]Tilo Beanie (BUAC15661-U144) | 렉스몬드')
        title = re.search(r'^TITLE: .*\(([^()]+)\) \| 렉스몬드\s*$', page.partition('PAGE TEXT')[0], re.MULTILINE)
        code = re.sub(r'[\s/_-]+', '-', title[1].strip().upper()) if title else ''
        return code if re.fullmatch('[A-Z0-9-]{5,28}', code) and re.search('[0-9]', code) else ''
    if source == 'SSG':
        # 제목의 품번만 쓴다. '모델번호' 칸은 뒤에 색·매장 글자가 붙어(A6BL1PS01NVYDSS) 에누리에서 안 찾아진다
        title = re.search(r'^TITLE: (.*?) - (?:SSG\.COM|신세계백화점|신세계몰)\s*$', page.partition('PAGE TEXT')[0], re.MULTILINE)
        return model_code_of(title[1]) if title else ''
    if source == 'LOTTEON':
        title = re.search(r'^TITLE: (.*)$', page.partition('PAGE TEXT')[0], re.MULTILINE)
        # 품번 뒤에 색이 '_' 로 붙는다('… NJ1DQ31A_BLK', 실기 2026-12-22 8995) — 떼고 읽는다
        text = without_listing_no(title[1].rsplit(' : ', 1)[0]).replace('_', ' ') if title else ''
        puma = re.search(r'(?<![0-9])([0-9]{6})[- ]([0-9]{2})(?![0-9])', text)
        return model_code_of(text) or (f'{puma[1]}-{puma[2]}' if puma else '')
    return ''
