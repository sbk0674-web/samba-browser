"""구매 에이전트 — 소싱처에서 옵션·계정·배송지·결제수단을 정하는 데까지만 한다.

결제창 진입과 결제 버튼은 결제 에이전트 담당이다(등록부 tools 에 결제 도구가 없다).
사이트 차이는 등록부의 저장 스크립트 이름과 rules/*.md 가 흡수한다.
"""

import copy
import json
import logging
import os
import re
import time
import unicodedata
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlparse

from samba_agent import local_aliases
from samba_agent.agents.base import (
    PAGE_DIALOGS_KEY,
    AgentBase,
    AgentFailure,
    Decision,
    job_time_left,
    run_agent,
    split_page_dialogs,
)
from samba_agent.agents.contracts import AgentResult, Assignment, OrderRef
from samba_agent.agents.order_identity import (
    color_code_conflict,
    cross_color_conflict,
    option_color_filter,
    unpad_letter_size,
)
from samba_agent.agents.registry import AgentSpec
from samba_agent.failures import FailReason
from samba_agent.ops.masking import mask_text
from samba_agent.profiles import profile_of, same_profile
from samba_agent.sources import Source, default_sources
from samba_agent.supervisor.policy import is_poison_seller, margin_ok
from samba_agent.wave.client import WaveError

logger = logging.getLogger(__name__)

# (주문번호, 배송 종류) → 배송지 사전. 배송 종류는 소싱처 강제값이 있으면 그것, 없으면 주문의 값.
# 개인정보라 반환값은 호출 안에서만 쓰고 버린다
ShippingFn = Callable[[str, str], dict[str, object]]

# 로그인 아이디로 볼 수 있는 모양(ASCII 영숫자·._-). 한글 별명은 여기 걸리지 않는다
_LOGIN_ID = re.compile(r'[A-Za-z0-9._\-@]+')


def source_of(agent_name: str) -> Source:
    """'buyer.abc' → 소싱처 표(sources.yaml)의 행. 표에 없는 이름은 등록부가 만들지 않는다."""
    source = default_sources().by_agent(agent_name)
    if source is None:
        raise AgentFailure(
            'needs_ai', f'소싱처 표에 없는 에이전트: {agent_name}', FailReason.UNKNOWN
        )
    return source


def product_ref(agent_name: str, order: OrderRef) -> str:
    """스냅샷 스크립트의 sku 인자 — 상품 ID > 상품 URL > 판매 상품명 순으로 확실한 것을 쓴다."""
    if order.product_url:
        spec = source_of(agent_name)
        # 같은 구매자가 여러 호스트를 맡는 경우(ABC 구매자가 그랜드스테이지 주문도 산다) 상품 ID 만 넘기면
        # 스크립트가 제 호스트(abcmart) 주소를 만들어 엉뚱한 상품(품절 오판)을 연다 — 호스트가 다르면 URL 을 그대로 준다
        if not _same_host(order.product_url, spec.home):
            return order.product_url
        pattern = spec.product_id_re
        m = pattern.search(order.product_url) if pattern else None
        return m.group(1) if m else order.product_url
    return order.sku


def _same_host(url: str, home: str | None) -> bool:
    """두 주소의 호스트(www. 제외)가 같은가. home 이 없으면 같다고 본다."""
    if not home:
        return True
    a = (urlparse(url).hostname or '').removeprefix('www.')
    b = (urlparse(home).hostname or '').removeprefix('www.')
    return a == b


# 롯데온 판매자 상품번호(LE + 10자리) — 삼바가 마켓 상품명 끝에 붙여 둔 그 상품의 번호다(wave.client.infer_source 와 같은 규칙)
_LOTTEON_LISTING_NO = re.compile(r'(?<!\w)(LE\d{10})(?!\w)')


def lotteon_listing_url(product_url: str | None, sku_name: str | None) -> str | None:
    """삼바에 저장된 롯데온 상품 주소에서 상품을 못 읽을 때 대신 열 주소 — 상품명에 적힌 상품번호(LE…)의 상품 주소.

    삼바 수집상품은 묶음 번호(PD…) 주소를 갖고 있고, 마켓 상품명 끝에는 판매자 상품번호(LE…)가 붙어 있다. 롯데온이 묶음
    번호를 없애면 PD 주소는 '상품정보가 없습니다'로 뜨지만 LE 주소는 그대로 팔린다(실기 2026-11-26·11-30 나이키 FJ6040:
    PD69539211 죽음 ↔ LE1222588138 롯데백화점 판매 중). 다른 상품을 짐작하지 않게, 상품명에 온전한 LE 번호가 하나뿐이고
    지금 주소의 번호와 다를 때만 준다. 줄 것이 없으면 None.
    """
    current = re.search(r'lotteon\.com/p/product/([A-Z]{2}\d+)', product_url or '')
    if not current:
        return None
    found = set(_LOTTEON_LISTING_NO.findall(sku_name or ''))
    if len(found) != 1:
        return None
    listing = found.pop()
    if listing == current.group(1):
        return None
    return f'https://www.lotteon.com/p/product/{listing}'


def lotteon_dept_mall_url(source_key: str, snap: dict[str, object], sku: str) -> str | None:
    """롯데온 스냅샷이 구매 버튼을 누르고도 주문서를 못 열었을 때(error no-sheet) 다시 열 롯데백화점몰(mall_no=2) 주소.

    '롯데백화점몰 전용 상품'은 롯데ON 몰 주소(몰 번호 없음·mall_no=1)에서 '바로 구매하기'를 누르면 "롯데백화점몰 전용
    상품입니다. 롯데백화점몰 이동 후 구매 가능합니다." 알림만 뜨고 화면이 그대로다. 같은 상품을 ?mall_no=2 로 열면 주문서가
    열린다(실기 2026-12-01 20261130086059 나이키 394053-005). 이미 롯데백화점몰 주소였거나, 주문서 미도달이 아닌 다른
    결과이거나, 상품번호를 못 읽으면 None(다시 열지 않는다).
    """
    if source_key != 'lotteon' or snap.get('error') != 'no-sheet':
        return None
    url = sku if sku.startswith('http') else str(snap.get('product_url') or '')
    if re.search(r'[?&]mall_no=2(?!\d)', url):
        return None
    pno = re.search(r'lotteon\.com/p/product/([A-Z]{2}\d+)', url)
    if not pno:
        return None
    return f'https://www.lotteon.com/p/product/{pno.group(1)}?mall_no=2'


def office_block_in(page: str) -> bool:
    """주문서 글자에 사무실 배송지(김사무 · 사무실길 58 · 1층 102호)가 한 덩어리로 보이는가.

    이름과 주소가 따로 보이는 것으로는 부족하다 — 29CM 기본 배송지가 '김가명 … 사무실길 58 1층 101호'
    인데 다른 곳의 이름과 합쳐 사무실로 봤다(실기 2026-09-25).
    """
    flat = re.sub(r'\s+', ' ', page)
    # 무신사 주문서는 한 배송지 칸 안에 '이름 기본 배송지 배송지 변경 주소' 로 그린다 — 칸 안의 표시 글자는 경계로 보지 않는다
    flat = re.sub(r'기본 ?배송지|최근 사용|배송지 변경', ' ', flat)
    # 롯데온 주문서는 '받는 분 이름기본배송지 배송지 [38069] 주소' 로 그린다 — 우편번호 바로 앞 '배송지' 이름표는 경계가 아니다
    # (실기 2026-11-12 롯데온 까대기 21315225181143299: 기본 배송지가 사무실인데 못 알아보고 둘째 칸을 사무실로 덮어씀)
    flat = re.sub(r'배송지\s*(?=\[\d{5}\])', ' ', flat)
    # 사무실은 101호·102호 둘 다 같은 곳이다(사용자 2026-11-03) — 이미 저장된 사무실 배송지를 그대로 쓴다
    # 이름과 주소 사이에 다른 배송지 칸('배송지 김가명 …')이 끼면 다른 사람 배송지다
    # 무신사는 이름 가운데와 상세주소를 '*' 로 가려 보여 준다('임*희 … 광중3길 58 *******', 실기 2026-11-03 4093) —
    # 가린 꼴도 사무실로 본다(가려져 101·102호를 못 가르지만 둘 다 같은 사무실이다)
    name = re.escape(OFFICE_NAME)
    if len(OFFICE_NAME) >= 3:
        name = rf'(?:{name}|{re.escape(OFFICE_NAME[0])}\*+{re.escape(OFFICE_NAME[-1])})'
    near = (
        rf'{name}(?:(?!배송지|받는|수령).){{0,160}}?'
        rf'{re.escape(OFFICE_ADDRESS_HINT)}\s*,?\s*(?:{OFFICE_ROOM_RE}|(?:1\s*층\s*)?101\s*호|\*{{3,}})'
    )
    return re.search(near, flat) is not None


def _norm(text: str) -> str:
    """옵션 비교용 정규화 — 공백·구두점 제거, 소문자. ':' 도 구분자다(29CM 'DK/NAVY(M04):090' ↔ 주문 'DK/NAVY(M04),090', 2026-10-05)."""
    return re.sub(r'[\s\-_/·,:()\[\]]+', '', text).lower()


# 주소 비교용 — 사이트가 우편번호 검색으로 바꿔 놓는 표기 차이("서울특별시"→"서울", 뒤에 "(태평로1가)" 붙음)를 지운다
# 쉼표도 지운다 — 주문 '…35가길 6, 401호' ↔ 사이트 '…35가길 6 401호'(실기 2026-09-27 패션플러스)
_ADDR_DROP = re.compile(r'\([^)]*\)|특별자치도|특별자치시|특별시|광역시|자치|,|\s+')


def _digit_tokens(*parts: object) -> list[str]:
    """주소 조각들의 숫자 덩어리 목록. 조각마다 따로 뽑고 쉼표·공백은 경계로 둔다.

    _norm_address 는 쉼표·공백을 지워 '19, 304-1405' 가 '19304-1405'(숫자 덩어리 19304·1405)로 붙는다 —
    사이트가 건물번호 '19' 를 주소 줄에, '304-1405' 를 상세 칸에 나눠 되읽으면 숫자가 같은데도 어긋났다
    (실기 2026-12-09 롯데온 202612057DCC94: 주문 주소 '…만현로67번길' + 상세 '19, 304-1405 (…)').
    """
    out: list[str] = []
    for part in parts:
        raw = str(part or '')
        for new_name, old_name in _ADDR_RENAMED:
            raw = raw.replace(new_name, old_name)
        out.extend(re.findall(r'\d+', re.sub(r'\([^)]*\)', ' ', raw)))
    return out


# 행정구역 개편으로 바뀐 이름 — 주문은 옛 이름, 사이트 주소검색은 새 이름으로 온다(인천 서구 → 서해구·검단구, 2026-07)
# 검단구: 실기 2026-11-16 롯데온 754638214938649 — '서구 검단로755번길' 이 '검단구 검단로755번길' 로만 검색됐다
_ADDR_RENAMED = (('서해구', '서구'), ('검단구', '서구'))


def _norm_address(text: str) -> str:
    for new_name, old_name in _ADDR_RENAMED:
        text = text.replace(new_name, old_name)
    return _ADDR_DROP.sub('', text).lower()


# 시·군·구 이름(광역·특별시 제외) — 되읽은 배송지가 다른 도시인데 번지 숫자만 같아 통과하던 구멍을 막는다
# (실기 2026-10-23: '부산 금정구 남산동 262-4' 가 '여수시 남산동 262-4' 로 저장돼 여수로 배송)
_DISTRICT = re.compile(r'([가-힣]{1,6}(?:시|군|구))(?=\s|$|\d)')


def address_districts(text: object) -> set[str]:
    """주소에서 시·군·구 이름 집합(광역시·특별시·특별자치시/도는 뺀다). 없으면 빈 집합."""
    raw = str(text or '')
    for new_name, old_name in _ADDR_RENAMED:
        raw = raw.replace(new_name, old_name)
    return {k for k in _DISTRICT.findall(raw) if not re.search(r'(특별자치|광역|특별)시$', k)}


# 소싱처와 무관하게 무조건 사무실 수령(까대기)인 브랜드 — 르무통·데상트·노스페이스·코오롱스포츠·뉴발란스
# (사용자 2026-11-05, 10-12 목록 정정). 스케쳐스·휠라는 고정이 아니다: 정가 ≤ 고객 결제액이면 까대기,
# 정가 > 결제액일 때만 선물·직배(정가 비교)
KKADAEGI_BRANDS = re.compile(
    r'르무통|\blemouton\b|데상트|\bdescente\b|노스\s*페이스|north\s*face'
    r'|코오롱\s*스포츠|kolon\s*sport|뉴\s*발란스|new\s*balance',
    re.IGNORECASE,
)
# 상품명에 브랜드 글자가 없어도 품번으로 안다 — 스케쳐스 품번은 S+영문+0+(W|M|G|K)+영문 4자+숫자 3자
# (SL0WPCEX305·SP0MRCGY021·SC0WFCGY092·SC0MFCEY042). 실기 2026-10-09 20261009ECF62B: 상품명이
# '매장정품 여성슬립온 … 플렉스 어필 5 0 SL0WPCEX305' 라 브랜드를 못 알아 선물하기(고객 직배)로 샀다
SKECHERS_STYLE_CODE = re.compile(r'(?<![A-Za-z0-9])S[A-Z]0[WMGK][A-Z]{4}\d{3}(?![0-9])')
# 정가 비교 브랜드 — 스케쳐스·휠라만(사용자 2026-11-05). 정가 ≤ 고객 결제액이면 까대기, 정가 > 결제액이면 선물.
# 11-08 '나머지는 무조건 선물' 수정 때 이 규칙까지 지워 스케쳐스가 선물로 나갔다(실기 2026-11-09 3481883950 엣지라이더).
# 다른 브랜드에는 정가 비교를 넓히지 않는다(11-08 아디다스 프레데터 사고).
PRICE_CHECK_BRANDS = re.compile(r'스케[쳐처]스|skechers|휠라|\bfila\b', re.IGNORECASE)


def is_price_check_brand(order: OrderRef, head: str = '') -> bool:
    """정가 비교로 까대기/선물을 정하는 브랜드인가(상품명·소싱처 상품명 줄·스케쳐스 품번)."""
    text = f'{order.sku or ""} {head or ""}'
    return bool(PRICE_CHECK_BRANDS.search(text) or SKECHERS_STYLE_CODE.search(text))


def is_fixed_kkadaegi(order: OrderRef) -> bool:
    """이 주문의 상품이 까대기로 고정된 브랜드인가(상품명에서 본다)."""
    text = str(order.sku or '')
    return bool(KKADAEGI_BRANDS.search(text))


def road_key(address: object) -> str:
    """주소에서 도로명+건물번호(또는 지번 동·리+번지)만 공백 없이 — 결제 직전 주문서에 받는 분 주소가 맞게 들어갔는지
    대조하는 열쇠. 전체 주소는 handoff 에 싣지 않는다(실기 2026-10-02 롯데온 선물: 주소 검색이 다른 도시를 골라 경주로 감)."""
    text = str(address or '')
    m = re.search(r'([가-힣A-Za-z0-9.]+(?:로|길))\s*(\d+(?:-\d+)?)', text) or re.search(
        r'([가-힣]+(?:동|리|가))\s+(\d+(?:-\d+)?)', text
    )
    return f'{m.group(1)}{m.group(2)}'.replace(' ', '') if m else ''


# 포이즌 수령지(인천 서구 원창동 488 로지스허브) — 행정구역 개편(서해구)으로 도로명이 '원석로 196' 이 됐다.
# 삼바 주문은 옛 지번(원창동 488)으로, 롯데온 등 사이트는 새 도로명(원석로 196)으로 보여 같은 곳인데 대조에서 걸렸다
# (사용자 2026-11-29: 미리 반영). 아래 열쇠 쌍은 같은 곳이다 — 주문서·되읽기 대조에서 둘 다 받아 준다
_ROAD_ALIASES = (('원창동488', '원석로196'),)
_POIZON_ROAD_ADDRESS = '인천광역시 서해구 원석로 196'


def road_key_variants(key: str) -> set[str]:
    """도로명 열쇠와 같은 곳을 뜻하는 다른 표기까지 모은 집합(없으면 자기 자신뿐). 빈 열쇠는 빈 집합."""
    if not key:
        return set()
    out = {key}
    for old, new in _ROAD_ALIASES:
        if key in (old, new):
            out |= {old, new}
    return out


def key_in_text(key: str, text: str) -> bool:
    """열쇠(또는 같은 곳의 다른 표기)가 공백 없는 글 안에 보이는가."""
    return any(k in text for k in road_key_variants(key))


def is_poizon_destination(shipping: dict[str, object]) -> bool:
    """받는 곳이 포이즌 수령지(POIZON KR · 인천 서해구 원석로 196 = 옛 원창동 488)인가.

    롯데온 주소록 2번 칸에 포이즌 주소가 이미 들어 있다(사용자 2026-11-29) — 이 주문은 입력하지 않고 그 칸을 고른다.
    """
    name = ''.join(str(shipping.get('name') or '').split()).upper()
    key = road_key(shipping.get('address'))
    return name == 'POIZONKR' or key in road_key_variants('원석로196')


def _lotteon_poizon_shipping(shipping: dict[str, object]) -> dict[str, object]:
    """롯데온 포이즌 수령지 주문의 배송지를 롯데온 주소검색이 받는 모양으로 바꾼다.

    삼바 주문은 옛 지번('인천광역시 서구 원창동 488' + 상세 '로지스허브 9층910호')으로 온다. 롯데온은
    (1) 행정구역 개편 뒤 옛 구 이름('서구')으로는 검색이 안 되고 (2) 상세주소에 건물명 '로지스허브' 가 있으면
    '입력하신 표준화 지번 및 도로명 주소가 존재하지 않습니다' 로 주소 사용을 거절한다(실기 2026-11-29·2026-12-20).
    주소록에 사람이 저장해 둔 줄은 '인천 서해구 원석로 196 9층910호' 이다 — 같은 모양으로 새 도로명 + 건물명 뺀 상세로 넣는다.
    포이즌 수령지가 아니면 그대로 돌려준다.
    """
    joined = join_jibun(shipping)
    name = ''.join(str(joined.get('name') or '').split()).upper()
    text = f'{joined.get("address") or ""} {joined.get("address_detail") or ""}'
    if name != 'POIZONKR' or not re.search(r'원창동\s*488(?![\d-])|원석로\s*196(?!\d)', text):
        return shipping
    detail = re.sub(r'로지스\s*허브\s*', '', str(joined.get('address_detail') or '')).strip(' ,')
    return {**joined, 'address': _POIZON_ROAD_ADDRESS, 'address_detail': detail or '9층910호'}


def shipping_for_source(shipping: dict[str, object], source: str) -> dict[str, object]:
    if source.lower() == 'lotteon':
        # 롯데온 배송지 목록은 받는 분 이름을 띄어쓰기 없는 한 덩어리로만 읽는다 — 'Mike Jackson' 은 끝 단어만 읽혀
        # 저장한 줄을 못 찾았다(실기 2026-11-10 영문 이름 선물 752009414033479·752017899143179). 띄어쓰기를 빼고 넣는다
        name = str(shipping.get('name') or '')
        shipping = {**shipping, 'name': ''.join(name.split())} if ' ' in name.strip() else shipping
        return _lotteon_poizon_shipping(shipping)
    if source.lower() != 'ssg':
        return shipping
    name = str(shipping.get('name') or '')
    normalized = ''.join(
        c
        if c.isalnum() or c.isspace() or unicodedata.category(c).startswith('M')
        else 'ㅇ'
        if c == '*'
        else ''
        for c in name
    )
    shipping = {**shipping, 'name': ' '.join(normalized.split())}
    # 포이즌 수령지의 옛 지번(서구 원창동 488)은 SSG 주소검색이 0건이다 — 행정구역 개편 뒤 새 도로명으로 넣는다
    # (실기 2026-12-14 21315238518413299 '주소 검색 결과 없음'). 대조는 _ROAD_ALIASES 가 두 표기를 같은 곳으로 본다
    joined = join_jibun(shipping)
    if re.search(r'원창동\s*488(?![\d-])', str(joined.get('address') or '')):
        return {**joined, 'address': _POIZON_ROAD_ADDRESS}
    return shipping


def split_road_detail(shipping: dict[str, object]) -> dict[str, object]:
    """상세주소가 비어 있고 주소 칸에 '…로 123 101동 1203호(○○동)' 처럼 동·호수까지 붙어 오면
    도로명+건물번호까지만 주소로 남기고 나머지를 상세주소로 옮긴다 — 통째로 주소 검색하면 결과가 없다
    (실기 2026-11-10 롯데온 20261110101712810:001 address-result-nf). 괄호 속 참고 동 이름은 버린다."""
    addr = str(shipping.get('address') or '').strip()
    det = str(shipping.get('address_detail') or '').strip()
    if det:
        return shipping
    # 도로명('…로 123')뿐 아니라 지번('…1가 237'·'…동 12-3')도 번지까지가 주소다(실기 2026-11-10 '…7가 237 101동 …호')
    m = re.match(
        r'(.*?[가-힣A-Za-z0-9.]+(?:로|길|동|리|가)\s*\d+(?:-\d+)?)(?![\d-])\s*,?\s*(.+)$', addr
    )
    if not m:
        return shipping
    rest = re.sub(r'\([^)]*\)\s*$', '', m.group(2)).strip(' ,')
    if not rest:
        return shipping
    return {**shipping, 'address': m.group(1).strip(), 'address_detail': rest}


def join_jibun(shipping: dict[str, object]) -> dict[str, object]:
    """주소가 동·리 이름에서 끝나고 상세주소가 번지로 시작하면 번지를 주소로 옮긴다.

    쿠팡 등은 '인천 부평구 부개3동' + '69-4 2층' 처럼 번지를 상세주소에 넣어 준다 — 동 이름만으로 주소를 검색하면
    같은 우편번호의 엉뚱한 건물(길주남로 105-1)이 골라져 오배송됐다(실기 2026-11-05 롯데온 선물 749628328640517).
    행정동 숫자('부개3동')는 주소 검색이 쓰는 법정동('부개동')으로 바꾼다.
    """
    addr = str(shipping.get('address') or '').strip()
    det = str(shipping.get('address_detail') or '').strip()
    # 상세주소가 주소를 통째로 다시 적고 번지를 붙여 오는 마켓이 있다('인천광역시 서구 원창동' + '인천광역시 서구 원창동 381 …')
    # — 겹친 앞부분을 떼야 번지가 보인다(실기 2026-11-12 롯데온 21315225049943299: 동 이름만으로 검색해 address-result-nf)
    if addr and det.replace(' ', '').startswith(addr.replace(' ', '')):
        cut = 0
        for ch in det:
            if cut and det[:cut].replace(' ', '') == addr.replace(' ', ''):
                break
            cut += 1
        det = det[cut:].strip()
        shipping = {**shipping, 'address_detail': det}
    # 번지의 부번만 상세주소로 떨어져 오는 마켓도 있다('…동 123' + '-4번지 101호') — 부번을 주소에 다시 붙인다.
    # 안 붙이면 주소 검색이 '표준화 지번 및 도로명 주소가 존재하지 않습니다' 로 끝나 배송지가 저장되지 않는다
    # (실기 2026-11-16 롯데온 754595479306280)
    sub = re.match(r'-\s*(\d+)\s*(?:번지)?(?![\d-]|\s*[동호층])[,\s]*(.*)$', det)
    if sub and re.search(r'(?:동|리|가|로|길)\s*\d+$', addr):
        return {
            **shipping,
            'address': f'{addr}-{sub.group(1)}',
            'address_detail': sub.group(2).strip(),
        }
    m = re.match(r'(\d+(?:-\d+)?)(?![\d-])[,\s]*(.*)$', det)
    if not m or not re.search(r'[가-힣0-9](?:동|리|가)$', addr):
        return shipping
    base = re.sub(r'([가-힣])\d+동$', r'\g<1>동', addr)
    return {**shipping, 'address': f'{base} {m.group(1)}', 'address_detail': m.group(2).strip()}


def lotteon_recipient_name(name: object) -> str:
    """롯데온 배송지 스크립트에 넘길 받는 분 이름 — 괄호·기호는 빼되 판매처가 가린 글자 '*' 는 남긴다.

    롯데온 받는 분 칸은 한글·영문·숫자만 받아 '천서O(이영희)' 의 괄호가 저장을 막았다(실기 2026-11-29
    20261127075442) — 괄호·기호는 뺀다. 다만 '*' 까지 빼면 '홍길*' 이 '홍길' 두 글자로 들어가고, 되읽은 이름이
    주문 이름과 달라 '배송지 입력 검증에 실패'로 멈춘다(실기 2026-11-30 20261129061786, 현대H몰이 끝 글자를 가려 보냄).
    '*' 는 배송지 스크립트(lotteon_set_shipping·lotteon_save_edited)가 스스로 'O' 로 바꿔 넣고, 되읽기에는 넘겨받은
    이름을 그대로 돌려준다.
    """
    return re.sub(r'[^가-힣A-Za-z0-9 *]', '', str(name or '')).strip()


def _lotteon_address_line(value: object) -> str:
    line = ' '.join(str(value or '').split())
    return re.sub(
        r'^(서울|부산|대구|인천|광주|대전|울산|세종|경기|강원|제주)(?:특별자치[시도]|특별시|광역시|도) ',
        r'\1 ',
        line,
    )


def _lotteon_lot_on_sheet(
    shipping: dict[str, object], pair: str, saved: dict[str, object], sheet: str
) -> bool:
    """선택한 검색 결과의 지번과 도로명을 이어서 실제 주문서의 받는 분·건물·상세주소까지 대조한다."""
    if saved.get('ok') is not True or saved.get('gift') or saved.get('quick_gift'):
        return False
    row = re.fullmatch(r'\[(\d{5})\]\s+(?:지번\s+)?(.+?)\s+도로명\s+(.+)', pair.strip())
    original = _lotteon_address_line(shipping.get('address'))
    lot = re.fullmatch(r'(.+)\s+[가-힣0-9]+(?:동|리|가)\s+\d+(?:-\d+)?', original)
    if not row or not lot or not address_districts(lot[1]):
        return False
    selected_lot = _lotteon_address_line(row[2])
    if not re.match(re.escape(original) + r'(?=$|[\s(])(?!\s*-)', selected_lot):
        return False
    road = _lotteon_address_line(row[3])
    building = re.fullmatch(r'(.+(?:로|길)\s+\d+(?:-\d+)?)(?:\s*\([^()]*\))?', road)
    if not building or not road.startswith(lot[1] + ' '):
        return False

    # 주문서는 검색 줄의 참고 괄호를 생략할 수 있다. 도로명·건물번호와 고객이 적은 상세주소는 전부 있어야 한다.
    detail = ' '.join(str(shipping.get('address_detail') or '').split())
    addresses = {f'{base} {detail}'.rstrip() for base in (road, building[1])}
    if saved.get('zip') != row[1] or _lotteon_address_line(saved.get('address')) not in addresses:
        return False
    text = ' '.join(sheet.partition('PAGE TEXT:')[2].split())
    sections = re.split(r'(?:^|\s)배송정보(?=\s)', text)
    if len(sections) != 2:
        return False
    destination = re.match(
        r'\s+받는\s*분\s+(\S+?)(?:\s*기본배송지)?\s+배송지\s+\[(\d{5})\]\s+'
        r'([^\[\]]+?)\s+변경\s+휴대전화',
        sections[1],
    )
    if not destination:
        return False
    recipient, postcode, address = destination.groups()
    name = lotteon_recipient_name(shipping.get('name')).replace('*', 'O')
    return bool(
        name and recipient == name == saved.get('name')
        and postcode == row[1] and _lotteon_address_line(address) in addresses
    )


def _same_name(want: str, got: str) -> bool:
    """받는 분 이름이 같은가. 사이트가 가려 보여 주는 글자('장순O'·'장*희'·'장순○')는 그 자리만 건너뛴다
    (실기 2026-11-10 롯데온 선물 20261109102050: 되읽은 이름 '장순O' 를 다른 이름으로 봐서 멈췄다)."""
    a, b = _norm(want), _norm(got)
    if a == b:
        return True
    # 긴 이름은 주문서가 끝을 잘라 '…' 로 보여 준다(실기 2026-12-01 무신사 'POIZON KR' → 'POIZON K...').
    # 이걸 다른 사람으로 봐서 고른 줄을 버리고 새 배송지를 또 저장했다(포이즌 주소 18줄 쌓임) — 잘린 앞부분이 5자 이상 같으면 같은 이름
    cut = re.match(r'^(.+?)(?:\.{2,}|…)$', b)
    if cut and len(cut.group(1)) >= 5 and a.startswith(cut.group(1)):
        return True
    if not a or len(a) != len(b):
        return False
    masks = set('o*○●x')
    hidden = [i for i, ch in enumerate(b) if ch in masks and a[i] != ch]
    # 한 글자 이름 전체가 가려지거나 절반 넘게 가려지면 같은 사람인지 알 수 없다
    if not hidden or len(hidden) * 2 > len(b):
        return False
    return all(a[i] == b[i] for i in range(len(a)) if i not in hidden)


def shipping_matches(expected: dict[str, object], applied: dict[str, object]) -> bool:
    """넣은 배송지와 사이트가 되읽어 준 배송지가 같은 곳인가.

    이름은 공백을 뺀 정확 일치. 주소는 사이트 표기 차이를 지운 뒤 한쪽이 다른 쪽을 품거나,
    도로명·건물번호 등 숫자 토큰이 모두 같아야 한다(실기: 무신사가 "서울특별시 중구 세종대로 110" 을
    "서울 중구 세종대로 110 (서울특별시청)" 으로 되읽어 정확 비교가 어긋났다).
    """
    if not _same_name(str(expected.get('name', '')), str(applied.get('name', ''))):
        return False
    # 시·군·구가 양쪽에 있는데 하나도 겹치지 않으면 다른 도시다 — 번지 숫자가 같아도 같은 곳이 아니다
    exp_d = address_districts(expected.get('address'))
    app_d = address_districts(applied.get('address'))
    if exp_d and app_d and not (exp_d & app_d):
        return False
    # 호수 — 되읽은 주소에 'NNN호'가 보이면 넣으려던 호수와 같아야 한다(실기 29CM: 1층 101호 / 1층 102호가 함께 있다)
    want_ho = re.findall(r'(\d+)\s*호', str(expected.get('address_detail') or ''))
    got_ho = re.findall(
        r'(\d+)\s*호', f'{applied.get("address") or ""} {applied.get("address_detail") or ""}'
    )
    if want_ho and got_ho and want_ho[-1] not in got_ho:
        return False
    # 지번 주소(…동 69-4)로 넣었으면 되읽은 주소에도 그 번지가 있어야 한다 — 같은 우편번호라도 다른 건물일 수 있다
    # (실기 2026-11-05 롯데온 선물: 부개동 69-4 대신 길주남로 105-1 로 들어갔는데 우편번호가 같아 통과했다)
    # 단 넣은 주소가 도로명이거나(괄호 속 참고 지번 '(천호동 55-2)') 사이트가 도로명으로 되읽으면('법조로14번길 11')
    # 지번을 맞대 볼 수 없다 — 그때는 아래 우편번호·숫자 비교에 맡긴다(지번 검색 자체는 join_jibun 이 바로잡는다)
    road = re.compile(r'[가-힣A-Za-z0-9.]+(?:로|길)\s*\d')
    exp_addr = str(join_jibun(expected).get('address') or '')
    jibun = (
        None
        if road.search(exp_addr)
        else re.search(r'[가-힣](?:동|리|가)\s+(\d+(?:-\d+)?)(?![\d-])', exp_addr)
    )
    if jibun and road.search(str(applied.get('address') or '')):
        jibun = None
    if jibun and not re.search(
        r'(?<![\d-])' + re.escape(jibun.group(1)) + r'(?![\d-])',
        f'{applied.get("address") or ""} {applied.get("address_detail") or ""}',
    ):
        return False
    # 우편번호가 양쪽에 있고 같으면 같은 곳이다 — 지번(41-11)을 도로명(14번길 11)으로 되읽는 사이트(실기: 롯데온)는
    # 숫자 토큰이 달라진다
    zip_exp = re.sub(r'\D', '', str(expected.get('postal_code') or ''))
    zip_app = re.sub(r'\D', '', str(applied.get('zip') or applied.get('postal_code') or ''))
    if zip_exp and zip_app and zip_exp == zip_app and str(applied.get('address') or '').strip():
        return True
    a = _norm_address(str(expected.get('address', '')))
    b = _norm_address(str(applied.get('address', '')))
    if not a or not b:
        return False
    # 같은 시군구 안에서 도로명+건물번호가 같으면 같은 곳이다 — 사이트가 구 이름을 넣거나('부천시' → '부천시 원미구',
    # 2024 구 부활) 끝 괄호 참고항목을 입력칸 글자 수 제한으로 잘라 되읽는다(실기 2026-11-12 롯데온 20261111065484·066890,
    # 직접 재현: '…부천시 지봉로51번길 16-14(…아파트)' → '…부천시 원미구 지봉로51번길 16-14(…아파')
    rk_e, rk_a = road_key(expected.get('address')), road_key(applied.get('address'))
    if (
        rk_e
        and rk_a in road_key_variants(rk_e)
        and re.search(r'\d', rk_e)
        and (not exp_d or not app_d or exp_d & app_d)
    ):
        return True
    # 주문 주소에 건물번호가 없고 상세주소가 번호로 시작하면('…로' + '29, 5층') 포함 관계만으로는 건물번호를
    # 확인하지 못한다('…로 31' 도 품는다) — 아래의 주소+상세 숫자 비교로 넘긴다
    number_in_detail = not re.search(r'\d', a) and bool(
        re.match(r'\s*\d', str(expected.get('address_detail') or ''))
    )
    if (a in b or b in a) and not number_in_detail:
        return True
    if re.findall(r'\d+', a) == re.findall(r'\d+', b) and a[-6:] in b:
        return True
    # 사이트가 상세주소까지 붙여 되읽는 경우(실기 2026-09-30 패션플러스: '도로명 12 101동 1203호') — 넣은 주소+상세의
    # 숫자 토큰이 되읽은 주소와 같고 도로명 끝부분이 들어 있으면 같은 곳이다
    full = _norm_address(f'{expected.get("address", "")} {expected.get("address_detail") or ""}')
    if full and re.findall(r'\d+', full) == re.findall(r'\d+', b) and a[-6:] in b:
        return True
    # 위와 같되 숫자 덩어리를 조각별로 뽑는다 — 상세주소 앞 건물번호가 쉼표로 붙어 다음 번호와 합쳐지는 것을 막는다
    want_tokens = _digit_tokens(expected.get('address'), expected.get('address_detail'))
    if (
        want_tokens
        and want_tokens == _digit_tokens(applied.get('address'), applied.get('address_detail'))
        and a[-6:] in _norm_address(f'{applied.get("address", "")} {applied.get("address_detail") or ""}')
    ):
        return True
    # 주문 주소에 건물번호가 없고 상세주소가 번호로 시작하는 주문(실기 2026-10-01 패션플러스: 주소 '…로', 상세 '29, …')은
    # 사이트가 '…로 29' + 상세로 나눠 되읽는다 — 양쪽 모두 주소+상세를 붙여 숫자 토큰을 비교한다
    b_full = _norm_address(f'{applied.get("address", "")} {applied.get("address_detail") or ""}')
    return (
        bool(full) and re.findall(r'\d+', full) == re.findall(r'\d+', b_full) and a[-6:] in b_full
    )


# 결제수단 이름 → 키마스터 결제 제공자(src/shared/vault.ts PaymentProvider). 앞에서부터 먼저 맞는 것
QUOTE_PROVIDER_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ('musinsapay', ('무신사페이',)),
    ('toss', ('토스', 'toss')),
    ('kakao', ('카카오', 'kakao')),
    ('naver', ('네이버', 'naver')),
    ('payco', ('페이코', 'payco')),
    ('samsung', ('삼성페이', 'samsung')),
    ('apple', ('애플', 'apple')),
    # 사이트 자체 결제(웹에서 끝나는 결제) — 무신사머니·SSG PAY·L.pay·스마일페이 등
    # 롯데온 '충전결제'는 L.pay(사이트 결제 비밀번호, 키마스터 site 항목)다(실기 2026-09-26)
    # 슈마커·롯데온 '간편결제'는 사이트에 등록한 카드로 사이트 결제 비밀번호(키마스터 site 항목)를 쓴다
    (
        'site',
        (
            '머니',
            'ssg pay',
            'ssgpay',
            'l.pay',
            'lpay',
            '엘페이',
            '충전결제',
            '간편결제',
            '스마일',
            'smile',
            '포인트',
            # 렉스몬드페이 = 렉스몬드에 등록한 카드 + 사이트 결제 비밀번호(키마스터 site 항목, 사용자 2026-12-16)
            '렉스몬드페이',
            '렉스몬드 페이',
        ),
    ),
    # 주문서의 '카드'(직접 결제)는 쓰지 않는다 — 결제 가능 수단에 절대 들어가지 않게 표에서 뺀다.
    # 예외는 소싱처 단위 direct_card(H몰 롯데카드) — quote_provider 가 표보다 먼저 본다
)


# 주문서 '카드' 탭 직접 결제(소싱처 direct_card, H몰 = 롯데카드)의 결제 제공자 — 키마스터 결제 비밀번호가 아니라
# 카드사 결제창(앱카드·안심클릭)에서 사람이 폰으로 승인한다. 그 소싱처의 허용 수단(pay_provider)도 이 값이다
DIRECT_CARD_PROVIDER = 'card'
# 카드 직접 결제로 보는 결제수단 이름(주문서 탭 글자)
DIRECT_CARD_METHODS = ('카드', '신용카드')


def _direct_card_provider(method: str, card: str | None, direct_card: str | None) -> str | None:
    """소싱처가 허용한 카드사 직접 결제 줄이면 'card', 아니면 None. 다른 카드사 줄은 허용하지 않는다(None)."""
    if not direct_card or method.strip() not in DIRECT_CARD_METHODS:
        return None
    issuer = direct_card.replace('카드', '').strip()
    return DIRECT_CARD_PROVIDER if not card or (issuer and issuer in card) else None


def quote_provider(
    method: str, card: str | None = None, direct_card: str | None = None
) -> str | None:
    """견적 한 줄의 결제수단(카드사 포함)이 어느 결제 제공자인지. 모르면 None(결제 불가로 본다).

    direct_card(소싱처 표)가 있으면 주문서 '카드' 탭의 그 카드사 줄만 카드 직접 결제('card')로 본다(H몰 롯데카드).
    """
    if direct_card and method.strip() in DIRECT_CARD_METHODS:
        return _direct_card_provider(method, card, direct_card)
    # 수단 이름을 먼저 본다 — 카드 칸에 옆 줄 문구가 섞일 수 있다(실기 2026-09-25 르무통: 페이코 줄의 카드가
    # '적립 무신사페이 혜택 관리 현대카드'로 읽혀 무신사페이로 분류, 페이코만 되는 buyer03 이 결제 수단 없음)
    for text in (method.lower(), f'{method} {card or ""}'.lower()):
        for provider, keywords in QUOTE_PROVIDER_KEYWORDS:
            if any(k in text for k in keywords):
                return provider
    return None


_CARD_ISSUER_RE = re.compile(
    r'(현대|KB국민|KB|국민|롯데|신한|농협|NH|삼성|하나|우리|BC|비씨|씨티)\s*카드'
)


def clean_card(card: str | None) -> str | None:
    """견적 줄 카드 칸에서 카드사 이름만 남긴다('적립 무신사페이 혜택 관리 현대카드' → '현대카드'). 못 찾으면 그대로."""
    if not card:
        return card
    m = _CARD_ISSUER_RE.search(card)
    return f'{m.group(1)}카드' if m and not re.search(r'무신사\s*삼성', card) else card


def parse_account_priorities(raw: str) -> dict[str, int]:
    """앱 list_accounts 결과 → {계정 라벨: 결제 우선순위}. 순위가 없는 계정은 빠진다."""
    body, _ = split_page_dialogs(raw)
    try:
        parsed = json.loads(body)
    except ValueError:
        return {}
    items: object = parsed.get('accounts') if isinstance(parsed, dict) else parsed
    out: dict[str, int] = {}
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, dict):
                continue
            label = str(item.get('label') or '').strip()
            pr = item.get('priority')
            if label and isinstance(pr, int) and pr >= 1:
                out[label] = pr
    return out


def parse_account_payments(raw: str, label: str) -> set[str] | None:
    """앱 list_accounts 결과에서 그 계정의 결제 가능 제공자 집합. 계정을 못 찾거나 형식이 아니면 None.

    payments(결제 비밀번호 항목의 제공자)만 본다. 카드 직접 결제는 쓰지 않는다(카드는 간편결제 창 안에서 고른다).
    """
    body, _ = split_page_dialogs(raw)
    try:
        parsed = json.loads(body)
    except ValueError:
        return None
    items: object = parsed.get('accounts') if isinstance(parsed, dict) else parsed
    if not isinstance(items, list):
        return None
    for item in items:
        if not isinstance(item, dict) or str(item.get('label') or '').strip() != label:
            continue
        payments = item.get('payments')
        return {str(x) for x in payments} if isinstance(payments, list) else set()
    return None


def method_providers(
    method: str, money_in_pay: bool = False, direct_card: str | None = None
) -> set[str]:
    """주문서 결제수단 하나로 낼 수 있는 결제 제공자들. 사이트 머니가 간편결제 안에 있는 소싱처(29CM)면
    '무신사페이' 는 무신사머니(site) 창구이기도 하다. direct_card 소싱처(H몰)면 '카드' 탭은 'card'."""
    provider = quote_provider(method, None, direct_card)
    if provider is None:
        return set()
    if money_in_pay and provider == 'musinsapay':
        return {provider, 'site'}
    return {provider}


def payable_methods(
    methods: list[str],
    payable: set[str],
    money_in_pay: bool = False,
    direct_card: str | None = None,
) -> list[str]:
    """주문서에 보이는 결제수단 이름 중 키마스터로 낼 수 있는 것만(사이트 표기 그대로). 순서는 화면 순서."""
    return [m for m in methods if method_providers(m, money_in_pay, direct_card) & payable]


# 폰 앱 승인이 필요한 결제 제공자 — 같은 원가면 PC 에서 끝나는 수단보다 뒤로 둔다(사용자 2026-10-07)
PHONE_APPROVAL_PROVIDERS = frozenset({'toss', 'kakao'})


def cheapest_quotes(
    raw: object,
    wanted_card: str | None,
    payable: set[str] | None = None,
    easy_pay_card: str | None = None,
    charge_pay: bool = False,
    direct_card: str | None = None,
) -> list[dict[str, object]]:
    """결제수단 견적 목록을 싼 순으로 정리한다. 금액이 없거나 0 이하인 줄은 뺀다.

    '충전결제' 줄은 charge_pay(소싱처 표)일 때만 후보로 둔다 — 기본은 뺀다(롯데온 L.pay).

    payable 이 주어지면 그 제공자로 낼 수 있는 줄만 남긴다(키마스터에 결제 비밀번호·카드가 있는 수단).
    요청자가 카드(수단 이름 또는 카드사 이름 일부)를 지정했으면 그것이 들어간 줄만 남긴다.
    같은 금액이면 목록 앞(사이트가 기본으로 보여 준 순서)이 먼저다.
    """
    if not isinstance(raw, list):
        return []
    rows: list[dict[str, object]] = []
    for q in raw:
        if not isinstance(q, dict):
            continue
        cost = _as_float(q.get('cost'))
        method = str(q.get('method') or '').strip()
        if cost <= 0 or not method:
            continue
        card = clean_card(str(q.get('card') or '').strip() or None)
        if card is None and quote_provider(method) == 'payco':
            # 페이코는 PC 결제창 안에서 현대카드로 낸다 — 특별할인이 없어도 청구할인 2.7%(×0.973)가 붙는다
            # (사용자 2026-09-25). 견적 줄에 카드가 없으면 현대카드로 보고 원가를 낸다
            card = PAYCO_CARD
        if card is None and quote_provider(method) == 'toss':
            # 토스페이도 토스 앱에서 현대카드로 낸다 — 즉시할인 %가 카카오페이 머니와 같아도 청구할인만큼 더 싸다
            # (실기 2026-10-06 롯데온 나이키: 둘 다 95,470 으로 보고 카카오페이를 골라 사용자 지적)
            card = TOSS_CARD
        if card is None and easy_pay_card and '간편결제' in method:
            # 사이트 간편결제에 등록된 카드(슈마커 = 현대카드, 사용자 2026-09-26) — 청구할인을 원가에 반영한다
            card = easy_pay_card
        if q.get('available') is False or q.get('allowed') is False or q.get('registered') is False:
            # 낼 수 없는 수단(무신사머니 연결 계좌 없음·잔액 부족), 허용 안 된 조합(토스페이×계좌 등), 미등록 카드
            continue
        # '무신사 삼성카드'는 무신사 제휴카드다 — 사용자에겐 없다(일반 삼성카드와 다르다, 사용자 2026-09-24).
        # 그 카드 전용 즉시할인(-5,000)을 받을 수 있다고 견적하면 안 된다
        if card and ('무신사 삼성' in card or '무신사삼성' in card):
            continue
        if '충전결제' in method and not charge_pay:
            # 롯데온 L.pay 충전결제는 현대카드 결제보다 항상 불리하다 — 후보에서 뺀다(사용자 2026-09-26).
            # 소싱처가 charge_pay 로 켜면(SSG MONEY 충전결제 1.5% 적립 등) 비교 후보로 남긴다
            continue
        if card and not any(n in card for n in ALLOWED_CARD_ISSUERS):
            # 허용 카드사(ALLOWED_CARD_ISSUERS) 밖 — 견적만 싸고 실제로는 기본 카드로 결제된다
            # (실기: 삼성카드 할인가 49,310 으로 골랐는데 롯데카드로 51,360 결제)
            continue
        if payable is not None:
            provider = quote_provider(method, card, direct_card)
            if provider is None or provider not in payable:
                continue
        if wanted_card:
            w = wanted_card.strip()
            if w not in method and (card is None or w not in card):
                continue
        reward = _as_float(q.get('reward'))
        site_reward = reward
        if quote_provider(method, card) == 'naver':
            card = NAVERPAY_CARD
            # 네이버페이 기본 적립(결제액 1%)은 사이트 적립(A-RT 포인트 등)과 따로 붙는다 — 원가에서 뺀다
            # (사용자 2026-09-25: 사용 포인트는 더하고 적립 포인트·네이버 포인트는 뺀다. 실측 64,600 → 646)
            reward += round(cost * NAVERPAY_POINT_RATE)
        rows.append(
            {
                'method': method,
                'card': card,
                'paid': cost,
                'reward': reward,
                **({'site_reward': site_reward} if quote_provider(method, card) == 'naver' else {}),
                'points_used': _as_float(q.get('points_used')),
                'cost': effective_cost({**q, 'cost': cost, 'card': card, 'reward': reward}),
            }
        )

    # 같은 원가면 ① 폰 승인 수단(토스·카카오)을 뒤로 — PC 에서 끝나는 수단을 무조건 먼저 쓴다(사용자 2026-10-07:
    # "같은 원가면 무조건 PC 결제수단"; 폰이 끊기면 폰 승인 건은 보류된다), ② 페이코를 뒤로 — 무신사페이(같은 현대카드)가
    # 결제창·로그인 없이 절차가 간편하다(사용자 2026-09-25)
    def rank(r: dict[str, object]) -> tuple[float, bool, bool]:
        provider = quote_provider(str(r['method']), r['card'])  # type: ignore[arg-type]
        return (float(r['cost']), provider in PHONE_APPROVAL_PROVIDERS, provider == 'payco')  # type: ignore[arg-type]

    return sorted(rows, key=rank)


# 포이즌 외 마켓의 까대기 건 배송비(삼바웨이브 기록, 원). 사무실 경유 재발송비 — poizon-sourcing 스킬 규칙
ESTIMATED_KKADAEGI_SHIPPING_FEE = 2500
# 번개장터 판매 주문의 까대기 배송비(사장님 2026-12-08: 번개장터 2,300원, 당근마켓 0원)
BUNJANG_KKADAEGI_SHIPPING_FEE = 2300
# 사무실 주소 표식 — 까대기의 기본 배송지가 이 주소여야 한다(경북 가상시 사무실길 58)
OFFICE_ADDRESS_HINT = local_aliases.apply('사무실길 58')
# 사무실 수령인 — 주소가 사무실이어도 이름이 다르면 사무실 배송지로 보지 않는다(사용자 2026-09-24)
OFFICE_NAME = local_aliases.apply('김사무')
# 까대기 주문 배송지(사무실). 기본 배송지가 사무실이 아닐 때 이번 주문에만 넣는다 — poizon-sourcing 스킬 "사무실 배송"
OFFICE_DETAIL = '1층 102호'
# 사무실 배송지는 102호로 통일한다(사용자 2026-11-03) — 101호로 저장된 칸은 고르지 않고 102호로 넣는다
OFFICE_ROOM_RE = r'(?:1\s*층\s*)?102\s*호'
# SSG 선물하기 스크립트(2026-09-29) — 바로구매 주문서로 견적한 뒤 선물 주문서로 바꿔 탄다
SSG_GIFT_ENTER_SCRIPT = 'ssg_gift_enter'
SSG_GIFT_ADDRESS_SCRIPT = 'ssg_gift_address'
SSG_GIFT_SAVE_SCRIPT = 'ssg_gift_save_address'
SSG_LOGIN_CHECK_SCRIPT = 'ssg_login_check'
# 까대기 주문서에서 기본 배송지(사무실)가 그려질 때까지 다시 읽는 횟수·간격
DEFAULT_SHIPPING_POLL_TRIES = 4
DEFAULT_SHIPPING_POLL_MS = 1500
# 계정별 결제수단 제한 — 비어 있으면 모든 계정이 허용 수단(SAMBA_ALLOWED_PAY_PROVIDERS) 전부로 비교한다.
# buyer02 는 한때 무신사머니만 썼으나 무신사머니·무신사페이·페이코 모두 허용으로 바뀌었다(사용자 2026-09-25 저녁)
ACCOUNT_PAY_ONLY: dict[str, frozenset[str]] = {}
OFFICE_SHIPPING: dict[str, object] = {
    'name': OFFICE_NAME,
    'address': local_aliases.apply('경북 가상시 사무실길 58'),
    'address_detail': OFFICE_DETAIL,
    'postal_code': local_aliases.apply('postal:99999').removeprefix('postal:'),
}
# 포인트로 전액 결제할 때의 결제수단 이름 — 결제 진입 스크립트가 이 이름을 보고 수단을 고르지 않고 결제하기만 누른다
POINTS_ONLY_METHOD = '포인트전액'
# 네이버페이 기본 적립률(결제액 기준) — 사이트 적립과 별개로 원가에서 뺀다(실측 2026-09-25 64,600원 → 646원)
NAVERPAY_POINT_RATE = 0.01
# 네이버페이 결제 카드(사용자 2026-10-02: 네이버페이 = 현대카드, 청구할인 2.7%)
NAVERPAY_CARD = '현대카드'
# 페이코 결제 카드(사용자 2026-09-25: 페이코 = 현대카드, 청구할인 2.7%)
PAYCO_CARD = '현대카드'
# 토스페이 결제 카드(사용자 2026-10-06: 토스페이 = 현대카드, 청구할인 2.7%) — 토스 앱에서 현대카드를 고른다(card 힌트 '현대')
TOSS_CARD = '현대카드'
# 카드 청구할인(플레이북 §7): 결제창에 안 보이는 카드 대금 할인 — 원가 = 카드 결제액 × 계수 − 적립
CARD_BILLING_FACTORS: tuple[tuple[tuple[str, ...], float], ...] = (
    (('현대',), 0.973),
    (('롯데', 'KB', '국민'), 0.98),
)


# SSG 는 신세계몰(siteNo 6004) 상품만 산다(사용자 2026-09-27). 신세계백화점(6009)은 소싱처 allow_department 일 때만.
# 이마트·트레이더스 등 그 밖의 몰은 금지 — 스냅샷 스크립트가 바로구매 전에 error:'not_shinsegaemall' 로 멈춘다
NOT_MALL_ERROR = 'not_shinsegaemall'
# 롯데온 직배 주문서가 1단계('/orders/N')에 멈췄다 — 받는 곳을 먼저 골라야 계속하기가 넘어간다(lotteon_wizard_ship)
WIZARD_ERROR = 'orders-wizard'
# 사이트 봇 차단(SSG PerimeterX 등) — 스크립트 잘못이 아니다. 재시도·AI 수리 없이 사람에게 넘긴다(돌릴수록 더 막힌다)
BLOCKED_ERROR = 'blocked'
# 진입 경로(다나와 이동 링크) 오류 — 링크 없음·도착 주소에 제휴(ReferCode) 없음·다른 상품 도착. 스크립트 잘못이 아니라
# 규칙상 사지 말아야 하는 상태다(H몰 직접 진입 금지, 사용자 2026-09-27) — AI 수리 없이 사람에게 넘긴다
ENTRY_ERRORS = frozenset({'no_entry', 'no_affiliate', 'wrong_product'})
# 봇 차단 실패 사유 머리 — 교차 비교 짝이 있으면 그쪽만 견적해 사는 대체 경로로 간다(SSG → H몰)
BLOCKED_REASON = '사이트 봇 차단'
_MALL_URL_RE = re.compile(r'shinsegaemall\.ssg\.com|[?&]siteNo=6004(?!\d)')
_DEPARTMENT_URL_RE = re.compile(r'department\.ssg\.com|[?&]siteNo=6009(?!\d)')
# 신세계몰 같은 상품 후보를 주문서까지 시험해 보는 최대 개수(싼 순서) — 후보마다 상품 페이지·주문서를 연다.
# SSG 는 상품 페이지를 네 번쯤 열면 봇 차단에 다시 걸린다(2026-09-27) — 적게 돈다
MALL_ITEM_TRIES = 2
# 진입 경로 — 소싱처 routes 가 비었으면 애드픽 하나(주문서 금액은 경로와 무관함을 실측, 적립만 다르다 — 2026-09-27).
# 애드픽 진입이 안 되면 직접 경로로 산다. 직접·다나와·에누리까지 비교하려면 routes 에 적는다(페이지 요청이 는다)
ROUTES_DEFAULT = ('adpick',)
DIRECT_ROUTE = 'direct'
ADPICK_ROUTE = 'adpick'
# 상품명 속 모델코드(HF5441-100·YUA24B06) — 스크립트 ssg_route_quotes 와 같은 규칙. 한글에 붙어 있어도 잡게 ASCII 경계
_MODEL_CODE_RE = re.compile(r'\b([A-Z]{1,4}\d{3,6}[A-Z0-9]{0,4})(?:[ _-](\d{3}))?\b', re.ASCII)
_OLD_NIKE_CODE_RE = re.compile(r'\b(\d{6})[ _-](\d{3})\b', re.ASCII)
_LOOSE_MODEL_RE = re.compile(r'\b(?=[A-Z0-9]*\d)(?=[A-Z0-9]*[A-Z])[A-Z0-9]{6,}\b', re.ASCII)


def is_mall_url(url: str | None, allow_department: bool = False) -> bool:
    """지정 몰(신세계몰, allow_department 면 신세계백화점까지) 상품 주소인가."""
    u = url or ''
    return bool(_MALL_URL_RE.search(u) or (allow_department and _DEPARTMENT_URL_RE.search(u)))


def mall_unknown_url(url: str | None) -> bool:
    """몰을 주소로 알 수 없는 SSG 상품 주소(www.ssg.com/item/…, siteNo 없음) — 열어 봐야 신세계몰·백화점인지 안다.

    실기 2026-09-27: 신세계백화점 백팩 주소가 www.ssg.com 이라 몰 아님으로 보고 신세계몰 검색으로 빠졌다.
    """
    u = url or ''
    return bool(re.search(r'//(www\.)?ssg\.com/item/', u)) and 'siteNo=' not in u


def model_code_of(name: str | None) -> str:
    """상품명의 모델코드(영문+숫자, 뒤 세 자리 색 코드는 '-' 로 잇는다). 없으면 ''.

    나이키형(HF5441-100)이 먼저, 아니면 영문·숫자가 섞인 여섯 글자 이상 토큰(YUA24B06)."""
    m = _MODEL_CODE_RE.search(name or '')
    if m:
        return f'{m.group(1)}-{m.group(2)}' if m.group(2) else m.group(1)
    # 나이키 옛 품번(749869 018 — 숫자 여섯 자리 + 색 코드 세 자리)은 영문이 없어 위 규칙에 안 걸린다(실기 2026-10-08)
    old_nike = _OLD_NIKE_CODE_RE.search(name or '')
    if old_nike:
        return f'{old_nike.group(1)}-{old_nike.group(2)}'
    loose = [m.group(0) for m in _LOOSE_MODEL_RE.finditer(name or '')]
    # 브랜드 표기(8SECONDS)처럼 숫자가 한 글자뿐인 낱말보다 숫자 둘 이상인 품번을 먼저 고른다
    # (실기 2026-12-22 8926 '에잇세컨즈 8SECONDS 35668OAMAD' — 브랜드를 품번으로 보내 29CM·에누리 검색이 어긋남)
    for token in loose:
        if sum(ch.isdigit() for ch in token) >= 2:
            return token
    return loose[0] if loose else ''


def mall_candidates(raw: object) -> list[dict[str, object]]:
    """신세계몰 같은 상품 후보 — 주소·상품번호가 있는 것만, 가격 싼 순(가격 모름은 뒤, 같으면 원래 순서)."""
    items = [
        x
        for x in (raw if isinstance(raw, list) else [])
        if isinstance(x, dict)
        and str(x.get('url') or '').startswith('https://')
        and x.get('item_id')
    ]
    return sorted(items, key=lambda x: _as_float(x.get('price')) or float('inf'))


def usable_routes(raw: object, wanted: list[str]) -> list[dict[str, object]]:
    """경로 견적 중 스냅샷으로 비교할 수 있는 것 — 진입 주소가 있고 지정 몰에 도착했고 품절이 아니며 같은 상품인 것."""
    out: list[dict[str, object]] = []
    for r in raw if isinstance(raw, list) else []:
        if not isinstance(r, dict) or r.get('route') not in wanted:
            continue
        if not str(r.get('entry_url') or '').startswith('https://'):
            continue
        if r.get('mall_ok') is not True or r.get('sold_out') or r.get('same_item') is False:
            continue
        out.append(r)
    return out


def adpick_reward_of(snap: dict[str, object]) -> float:
    """애드픽 경로 적립(원) — 스냅샷의 adpick_reward, 없으면 결제액 × adpick_rate(%). 애드픽이 아니면 0."""
    reward = _as_float(snap.get('adpick_reward'))
    if reward > 0:
        return reward
    rate = _as_float(snap.get('adpick_rate'))
    paid = _as_float(snap.get('pay_amount')) or _as_float(snap.get('cost'))
    return float(round(paid * rate / 100)) if rate > 0 else 0.0


def blocked_failure(out: dict[str, object], what: str) -> AgentFailure | None:
    """스크립트가 봇 차단(error:'blocked')을 알렸으면 사람에게 넘길 실패, 아니면 None."""
    if out.get('error') != BLOCKED_ERROR:
        return None
    return AgentFailure(
        'needs_ai',
        mask_text(
            f'{BLOCKED_REASON}({what}) — 재시도하지 않는다: {str(out.get("note") or "")[:80]}'
        ),
        FailReason.CAPTCHA,
    )


def route_cost(snap: dict[str, object]) -> float:
    """경로 비교 값 = 결제액. 애드픽·샵백 적립은 원가에 넣지 않는다(사용자 2026-09-27) — 결제액이 같으면
    호출부가 애드픽 경로를 고른다. 결제액을 모르면 0(비교에서 뺀다)."""
    paid = _as_float(snap.get('pay_amount')) or _as_float(snap.get('cost'))
    return paid if paid > 0 else 0.0


def product_no_of(url: str | None) -> str:
    """상품 주소의 상품번호(무신사 /products/123, 29CM /products/123, a-rt prdtNo=, 슈마커 ProductCode=,
    SSG itemId=, 패션플러스 /goods/detail/123, H몰 slitmCd=). 없으면 ''."""
    m = re.search(
        r'(?:/products/|[?&]prdtNo=|[?&]ProductCode=|/catalog/|[?&]itemId=|/goods/detail/|[?&]slitmCd=)(\d+)',
        url or '',
    )
    return m.group(1) if m else ''


def billing_factor(card: str | None) -> float:
    """카드사 이름에 맞는 청구할인 계수. 없으면 1.0"""
    if not card:
        return 1.0
    for names, factor in CARD_BILLING_FACTORS:
        if any(n in card for n in names):
            return factor
    return 1.0


def effective_cost(row: dict[str, object]) -> float:
    """견적 한 줄의 원가(플레이북 §6): 실결제액 × 청구할인 계수 − 후기 제외 신규 적립 + 사용한 기존 적립금."""
    paid = _as_float(row.get('cost'))
    reward = _as_float(row.get('reward'))
    used = _as_float(row.get('points_used'))
    card = str(row.get('card') or '')
    factor = billing_factor(card or None)
    if row.get('payment_kind') == 'money' or (
        '네이버' in card and any(word in card for word in ('머니', '충전', '계좌'))
    ):
        factor = 1.0
    if factor == 1.0 and '토스' in f'{card} {row.get("method") or ""}':
        # 토스페이도 현대카드로 낸다(사용자 2026-10-06)
        factor = billing_factor(TOSS_CARD)
    return round(paid * factor - reward + used)


# 결제창(토스페이·네이버페이) 안에서 고를 수 있는 카드사. 2026-09-24: 현대·KB·롯데·신한·농협, 2026-09-28 사용자 추가:
# 우리·BC·삼성(일반 삼성카드 — '무신사 삼성카드' 제휴카드와 다르며 그쪽은 위에서 따로 뺀다). 주문서 단계의
# '카드 직접 결제'는 쓰지 않는다 — 카드는 간편결제 창 안에서만 고른다. 결제 에이전트가 카드를 고를 때 이 표를 쓴다
# 무신사 적립금은 보유 5만원 이상일 때만 쓴다(플레이북 §6) — 그 아래면 '적립금 못 쓰는 계정'으로 본다
POINTS_USE_MIN = 50000
ALLOWED_CARD_ISSUERS = (
    '현대',
    'KB',
    '국민',
    '롯데',
    '신한',
    '농협',
    'NH',
    '우리',
    'BC',
    '비씨',
    '삼성',
)


# 롯데홈쇼핑 판매건 중 이 브랜드는 늘 직배(사용자 2026-10-01 "롯데홈쇼핑 나이키,아디다스 직배로 주문해")
LOTTEHOME_SELLER_RE = re.compile(r'롯데홈쇼핑|롯데아이몰|lottehome', re.IGNORECASE)
DIRECT_BRANDS_RE = re.compile(r'나이키|아디다스|nike|adidas', re.IGNORECASE)


def ships_direct_always(source_key: str, seller: str | None) -> bool:
    """항상 직배(해당 주소지로 직접)로 보내는 주문인가 — 롯데온·무신사 소싱 주문, 포이즌 판매 주문.

    사용자 2026-11-29: 사무실 까대기를 더 하지 않고, 롯데온은 선물하기 없이 배송지를 직접 넣는다.
    """
    return source_key in ('lotteon', 'musinsa') or is_poison_seller(seller)


def overseas_destination(shipping: dict[str, object] | None) -> bool:
    """받는 곳이 해외 주소인가 — 주소가 있는데 한글이 한 글자도 없다('… Union City, NJ, US' 모양).

    국내 쇼핑몰 주문서는 주소 검색(우편번호 찾기)으로만 주소를 받는다 — 해외 주소는 넣을 수 없다. 주소가 비었으면
    판단하지 않는다(False — 예전 판정 그대로).
    """
    address = str((shipping or {}).get('address') or '').strip()
    return bool(address) and not re.search(r'[가-힣]', address)


def decide_order_type(
    order: OrderRef, normal_price: float | None, forced: str | None = None, forwarder: bool = False
) -> tuple[str, str]:
    """이 주문을 직배/까대기 중 무엇으로 이행할지와 그 근거(poizon-sourcing 스킬 "대상과 처리 순서").

    - 소싱처가 강제하면(ABC마트·그랜드스테이지 = 까대기) 그것
    - 포이즌 판매건은 소싱처와 무관하게 까대기
    - 그 밖의 마켓(KT알파·롯데홈쇼핑·쿠팡 …)은 **소싱처 정가(세일가 아님)** 와 고객 결제액을 비교한다:
      정가 ≤ 고객 결제액 → 까대기(고객이 정가를 보면 클레임), 정가 > 고객 결제액 → 직배
    - 정가나 고객 결제액을 모르면 판정 불가(빈 문자열) — 호출부가 사람에게 넘긴다
    선물(gift) 태그가 있는 주문은 배송지 입력 흐름이 다르니 그대로 둔다.
    """
    # 포이즌 판매건은 소싱처 규칙(롯데온 선물 등)보다 먼저 — 무조건 사무실로 받는다. 선물 규칙이 먼저 걸려 고객 주소를
    # 찾다가 멈췄다(사용자 2026-11-13: 21315225049943299·21315225281823299 '포이즌 주문건인데 고객 주소가 왜 필요해')
    if is_poison_seller(order.seller):
        return 'kkadaegi', '포이즌 판매건은 전부 까대기'
    if forced:
        return forced, f'소싱처 규칙({forced})'
    if order.order_type == 'gift':
        return 'gift', '선물 태그'
    if LOTTEHOME_SELLER_RE.search(order.seller or '') and DIRECT_BRANDS_RE.search(order.sku or ''):
        # 사용자 2026-10-01: 롯데홈쇼핑 나이키·아디다스 주문은 정가 비교 없이 직배
        return 'direct', '롯데홈쇼핑 나이키·아디다스는 직배(사용자 규칙)'
    if is_poison_seller(order.seller):
        return 'kkadaegi', '포이즌 판매건은 전부 까대기'
    if forwarder:
        # 받는 곳이 해외 판매 물류창고(LAZADA 배대지) — 사무실로 받아 보낸다(사용자 2026-09-27)
        return 'kkadaegi', '라자다(해외 배대지) 주문은 까대기'
    if normal_price is None or normal_price <= 0:
        return '', '소싱처 정가를 읽지 못해 직배/까대기를 정할 수 없다'
    if order.sale_price <= 0:
        # 고객 결제액을 모르는 주문(삼바웨이브 판매가 0) — 비교할 수 없으니 태그를 따른다
        return order.order_type, '고객 결제액을 몰라 삼바웨이브 태그를 따름'
    if normal_price <= order.sale_price:
        return 'kkadaegi', f'정가 {normal_price:,.0f} ≤ 고객 결제액 {order.sale_price:,.0f}'
    return 'direct', f'정가 {normal_price:,.0f} > 고객 결제액 {order.sale_price:,.0f}'


# 까대기 주문 발주 때 삼바웨이브 배송비 칸에 넣는 금액(김성준 2026-12-09 지시)
KKADAEGI_RECORD_SHIPPING_FEE = 2300


def is_ebay_seller(seller: str | None) -> bool:
    """eBay 판매 주문인가 — 대소문자 무시 'ebay' 또는 '이베이' 포함."""
    s = str(seller or '').strip()
    return 'ebay' in s.lower() or '이베이' in s


def shipping_fee_for(order: OrderRef, order_type: str) -> float:
    """발주 때 삼바웨이브 배송비 칸에 넣을 값.

    김성준 2026-12-09 지시: 까대기 주문은 배송비 2,300원을 자동 기입한다.
    예외: 포이즌·당근마켓·eBay 판매 주문은 까대기여도 0원(eBay 는 사람이 나중에 수동 입력).
    직배·선물 등 까대기가 아닌 주문도 0원.
    """
    if order_type != 'kkadaegi':
        return 0.0
    seller = str(order.seller or '').strip()
    if is_poison_seller(seller) or seller.startswith('당근') or seller.lower().startswith('daangn') or is_ebay_seller(seller):
        return 0.0
    return float(KKADAEGI_RECORD_SHIPPING_FEE)


def is_bunjang_seller(seller: str | None) -> bool:
    """번개장터 판매 주문인가 — 손님 주소 없이 전부 사무실(까대기)로 받는다(사장님 2026-12-08)."""
    s = str(seller or '').strip()
    return s.startswith('번개') or s.lower().startswith('bunjang')


def ships_to_office_always(seller: str | None) -> bool:
    """번개장터·당근마켓 판매 주문인가 — 손님 배송지와 상관없이 전부 사무실(까대기)로 받는다(사장님 2026-12-08)."""
    s = str(seller or '').strip()
    return is_bunjang_seller(s) or s.startswith('당근') or s.lower().startswith('daangn')


def margin_shipping_fee_for(order: OrderRef, order_type: str) -> float:
    """마진 검사에는 까대기 예상 배송비(번개장터 2,300원, 그 밖 2,500원)만 한 번 반영한다. 장부에는 쓰지 않는다."""
    seller = order.seller.strip()
    if seller.startswith('당근') or seller.lower() == 'daangn' or is_poison_seller(seller):
        return 0.0
    if order_type != 'kkadaegi':
        return 0.0
    # 번개장터 까대기 배송비 2,300원(사장님 2026-12-08). 당근마켓은 위에서 0원
    return float(BUNJANG_KKADAEGI_SHIPPING_FEE if is_bunjang_seller(seller) else ESTIMATED_KKADAEGI_SHIPPING_FEE)


# 옵션이 아닌 추가 신청 칸(선물포장·쇼핑백)
_ADDON_OPTION_RE = re.compile(r'선물\s*포장|쇼핑백\s*신청')

_FREE_SIZE_TOKENS = frozenset(
    {
        'free',
        'f',
        'one',
        'onesize',
        'os',
        'osfm',
        'fs',
        '프리',
        '프리사이즈',
        '단일',
        '단일사이즈',
        # SSG 가 선택란 없는 상품을 '대표단품' 으로 적는다(실기 2026-11-26 SSG 엠포리오아르마니 타이 '대표단품 FREE')
        '대표단품',
        'freesize',
    }
)


def _is_free_size(text: str) -> bool:
    """옵션 글자에 프리사이즈 표기(토큰)가 있는가 — 'BLACK FREE'·'ONE'·'ONE SIZE'·'BLACK · ONE'."""
    toks = [t for t in re.split(r'[\s/·,()\-]+', text.lower()) if t]
    joined = ''.join(toks)
    return any(t in _FREE_SIZE_TOKENS for t in toks) or 'onesize' in joined or 'freesize' in joined


# 옷 치수는 두 자리('KR 95')도 있다 — 세 자리만 읽어 'KR 95' 주문을 'PINE 095' 에 못 맞췄다(2026-11-13)
_KR_SIZE_RE = re.compile(r'(?<![A-Za-z])KR\s*(\d{2,3})(?!\d)', re.IGNORECASE)


def kr_size(text: str | None) -> str | None:
    """옵션 글자에 적힌 한국 치수('KR 270' → '270'). 없으면 None."""
    m = _KR_SIZE_RE.search(text or '')
    return m.group(1) if m else None


# 나이키 한국 사이즈표(상품 상세 'SIZE (아시아 사이즈)' 그림 — 사용자 2026-11-15 롯데온 화면 4장)
#   여성 상의 XS75·S80·M85·L90·XL95·XXL100 / 남성 상의 XS85·S90·M95·L100·XL105·XXL110 / 남성 하의 S75·M80·L85·XL90·XXL95
_NIKE_KR = {
    ('W', 'top'): {
        'XS': '075',
        'S': '080',
        'M': '085',
        'L': '090',
        'XL': '095',
        'XXL': '100',
        '2XL': '100',
    },
    ('M', 'top'): {
        'XS': '085',
        'S': '090',
        'M': '095',
        'L': '100',
        'XL': '105',
        'XXL': '110',
        '2XL': '110',
    },
    ('M', 'bottom'): {'S': '075', 'M': '080', 'L': '085', 'XL': '090', 'XXL': '095', '2XL': '095'},
}
_BOTTOM_WORDS = ('팬츠', '타이츠', '레깅스', '쇼츠', '조거', '하의', '바지', '반바지')


def nike_size_table(name: str) -> dict[str, str] | None:
    """상품명으로 나이키 사이즈표를 고른다(여성 하의는 한국 치수 열이 없어 고르지 않는다)."""
    if '나이키' not in (name or ''):
        return None
    bottom = any(w in name for w in _BOTTOM_WORDS)
    if '여성' in name:
        return None if bottom else _NIKE_KR[('W', 'top')]
    if '남성' in name:
        return _NIKE_KR[('M', 'bottom' if bottom else 'top')]
    return None


def nike_women_size_options(options: list[str], wanted: str | None, name: str) -> list[str]:
    """나이키 상품에서 주문 글자 사이즈(L)를 숫자 선택지(090·100)로 — 그 상품의 사이즈표 그대로. 아니면 빈 목록."""
    table = nike_size_table(name)
    if not wanted or table is None:
        return []
    letters = [t for t in re.split(r'[\s/·]+', wanted.upper()) if t in table]
    if len(letters) != 1:
        return []
    code = table[letters[0]]
    return [o for o in options if not _sold_out(o) and re.match(rf'\s*{code}(?!\d)', o)]


# 무신사 옵션 목록 줄에 붙는 배송 안내·재고 안내 — 사이즈 비교에서는 뜻이 없다
# 롯데온은 같은 옵션이 '004(100) 159,500 3개 남음 (품절임박)' 과 '004(100)' 두 줄로 읽힌다 — 가격·재고 조각도 잡음이다
# (실기 2026-12-10 롯데온 21315236523703299 라코스테 '004/M': 후보 둘이라 모델에게 물었다가 needs_ai)
_OPTION_NOISE_RE = re.compile(
    r'\(\s*품절임박\s*\)|품절임박|\d+\s*개\s*남음|\d{1,3}(?:,\d{3})+\s*원?|무신사\s*직배송|브랜드\s*배송|[·,\s]'
)


def collapse_same_option_candidates(candidates: list[str]) -> list[str]:
    """같은 옵션이 중복으로 읽힌 후보를 하나로 줄인다.

    무신사 옵션 목록 끝에 선택된 값이 한 번 더 읽혀 '30 브랜드 배송 ·' 이 두 번 오르면(실기 2026-12-08
    20261207056314 아디다스 데님 30) 후보가 둘이라 모델에게 묻고, 모델이 후보 밖 답을 해 needs_ai 로 멈췄다.
    글자가 같은 후보는 하나로, 배송·재고 안내를 뺀 알맹이가 같은 후보들은 가장 짧은 하나로 합친다.
    '(품절)' 표시가 붙은 후보가 섞여 있으면 손대지 않는다.
    """
    unique = list(dict.fromkeys(candidates))
    if len(unique) < 2 or any('품절' in re.sub(r'품절임박', '', o) for o in unique):
        return unique
    # 선택란 없는 단일 상품은 스냅샷이 [색+크기, 색, 크기] 세 줄로 준다 — 합친 표기 하나가 그 상품이다. 주문 옵션이 없으면
    # 셋 다 후보라 모델에게 물었고 모델이 'needs_ai' 라 답해 멈췄다(실기 2026-12-12 롯데온 20261212104070316 'BLK(BLACK) ONE')
    if len(unique) == 3:
        for whole in unique:
            first, second = (o for o in unique if o != whole)
            if whole in (f'{first} {second}', f'{second} {first}'):
                return [whole]
    keys = {_OPTION_NOISE_RE.sub('', o).lower() for o in unique}
    if len(keys) == 1 and next(iter(keys)):
        return [min(unique, key=len)]
    return unique


def matching_options(options: list[str], wanted: str | None) -> list[str]:
    """주문 옵션과 맞는 후보들. 주문 옵션이 없으면 전부 후보다.

    순서: 정확 일치 → 정규화 일치 → 후보가 주문 옵션(정규화)을 포함하거나 그 반대 →
    숫자만 같은 것(사이즈 230 ↔ '230(mm)'). '품절' 표시가 붙은 후보는 뺀다.
    아무 단계도 안 맞으면 빈 목록 — 절대 '가까운 값' 으로 대신하지 않는다.
    """
    live = [o for o in options if not _sold_out(o) and not color_code_conflict(wanted, o)]
    # 선택지 조각(재고 '4개 남음 (품절임박)'·가격 '137,400')은 옵션이 아니다 — 주문 옵션의 숫자 4 가 재고 조각에 걸려
    # 엉뚱한 줄을 골랐다(실기 2026-11-13 롯데온 21315225409303299 라코스테 'SKB/초콜릿향 4' → '4개 남음')
    real = [
        o for o in live if not re.fullmatch(r'\s*(?:\d+\s*개\s*남음.*|\d{1,3}(?:,\d{3})+)\s*', o)
    ]
    live = real or live
    if not wanted:
        return live
    # 프리사이즈 표기 차이(FREE·F·ONE·ONE SIZE·OS·단일) — 주문이 프리사이즈인데 후보가 프리사이즈 하나뿐이면 그것이다
    # (실기 2026-09-26: 주문 "BLACK FREE" ↔ 무신사 선택지 ['ONE'] 을 품절로 봤다)
    if _is_free_size(wanted):
        free = [o for o in live if _is_free_size(o)]
        if free:
            return free
        # 프리사이즈 주문인데 선택지가 색 하나뿐(사이즈 없음) — 그 상품의 유일한 옵션이다(색 이름은 마켓·소싱처가 다르게 적는다)
        # (실기 2026-11-15 롯데온 뉴에라 '카모플라주 프리 사이즈' ↔ 선택지 '우드랜드 카모' 하나 — 사용자 "대부분 재고 있다")
        names = {
            re.sub(r'\s*[\d,]+\s*(?:원)?\s*(?:\d+\s*개\s*남음.*)?$', '', o).strip() for o in live
        }
        names.discard('')
        if (
            len(names) == 1
            and not size_numbers(next(iter(names)))
            and not size_letters(next(iter(names)))
        ):
            return [o for o in live if o.startswith(next(iter(names)))]
    # 선택지가 프리사이즈 하나뿐이고 주문 옵션에 사이즈가 없으면(색상만) 그것이다 — 색상은 상품 자체가 정한다
    # (실기 2026-09-28: 주문 '블랙 & 올리브 그린' ↔ 무신사 선택지 ['FREE'] 를 옵션 불일치로 멈췄다).
    # 상품이 맞는지는 결제 직전 주문서 대조가 다시 본다
    if (
        live
        # 같은 FREE 줄이 가격 붙은 꼴·없는 꼴 두 번 나온다('FREE 59,500'·'FREE') — 전부 프리사이즈면 하나로 본다(2026-11-13 21515225469689257)
        and all(_is_free_size(o) for o in live)
        # 색 이름 앞의 번호('01초콜릿'·'02토프')는 사이즈가 아니다 — 그 앞번호를 빼고 숫자가 남을 때만 사이즈로 본다
        # (실기 2026-11-18 지오다노 머플러 '01초콜릿' ↔ ['FREE'] 를 옵션 불일치로 멈췄다)
        and not re.search(r'\d', re.sub(r'(?<![\d.])\d{1,2}(?=[가-힣A-Za-z])', '', wanted))
        and not size_letters(wanted)
    ):
        return live
    # 색상 칸은 이미 골랐고 사이즈 선택지가 하나뿐('00M')인데 주문 옵션은 색 이름·코드뿐('BEIGE(D01)')이면 그 하나다
    # (실기 2026-11-22 무신사 네파 장갑 20261122102641787:001: 선택지 ['00M'] 를 옵션 불일치로 멈췄다. 색 일치는 주문서 대조가 본다)
    distinct = {
        re.sub(r'\s*[\d,]+\s*(?:원)?\s*(?:\d+\s*개\s*남음.*)?$', '', o).strip() for o in live
    } - {''}
    if (
        len(distinct) == 1
        and not size_letters(wanted)
        and not size_numbers(re.sub(r'\([^)]*\)', '', wanted))
        and not re.search(r'품절', ' '.join(live))
    ):
        return live
    # 주문 옵션에 한국 치수가 같이 적혀 있으면('EU 42 · KR 270') 그 치수로 맞춘다 — 외국 치수 숫자(42)가
    # 다른 선택지에 걸리지 않게 먼저 본다(사용자 결정 2026-09-29: 한국 치수가 있을 때만 그것으로 맞춘다)
    kr = kr_size(wanted)
    if kr:
        marked = [o for o in live if kr_size(o) == kr]
        if marked:
            return marked
        # 선택지가 앞에 0 을 붙여 적는다('PINE 095') — 주문 'KR 95' 와 같은 치수다(실기 2026-11-13 29CM 21315225592033299)
        by_kr = [
            o
            for o in live
            if not kr_size(o) and kr.lstrip('0') in {n.lstrip('0') for n in size_numbers(o)}
        ]
        if by_kr:
            return by_kr
    w = wanted.strip()
    exact = [o for o in live if o.strip() == w]
    if exact:
        return exact
    nw = _norm(w)
    if nw:
        normed = [o for o in live if _norm(o) == nw]
        if normed:
            return normed
        # 후보가 주문 옵션 안에 들어 있는 경우는 두 글자 이상만 — 'L' 이 'BLACK' 안에 있다고 L 을 고르면 안 된다
        contains = [
            o
            for o in live
            if _norm(o) and (nw in _norm(o) or (len(_norm(o)) >= 2 and _norm(o) in nw))
        ]
        # 사이즈 글자가 서로 다르면(주문 XL ↔ 선택지 2XL·XXL) 글자 포함으로 맞추지 않는다
        # (실기 2026-09-30 그랜드스테이지: XL 품절인데 2XL 을 후보로 봐 품절 확증을 놓쳤다)
        # 진짜 사이즈 글자와 FREE 가 같이 적힌 주문('00M FREE' — 둘째 옵션 칸이 FREE 하나)은 FREE 를 빼고 견준다
        wl = real_size_letters(w)
        if wl:
            contains = [o for o in contains if not size_letters(o) or real_size_letters(o) == wl]
        if contains:
            return contains
        # 주문 옵션이 "카키 085(L) NP6KP12C" 처럼 여러 단계·품번이 섞인 경우 — 토큰 하나가 후보 안에 있으면 맞는 것으로
        # 본다(실기: 롯데온 사이즈 "085(L) 35,100 2개 남음 (품절임박)"). 한 글자짜리 토큰(M·L)은 너무 헐거워 뺀다
        # 빗금으로 붙은 옵션('1.블랙(051)/255')도 조각으로 나눈다 — 실기 2026-09-29 롯데온: 선택지 '255 …' 를 못 맞췄다
        for tok in re.split(r'[\s/]+', w):
            nt = _norm(tok)
            if len(nt) < 2:
                continue
            # 경계 일치가 먼저 — "XL" 은 "Black-XL" 에만 맞고 "Black-XXL"·"Black-XLT" 에는 안 맞는다
            by_piece = [o for o in live if nt in [_norm(x) for x in re.split(r'[-\s/]+', o)]]
            by_tok = [o for o in live if nt in _norm(o)]
            if re.fullmatch(r'\d+(?:\.\d+)?', tok.strip()):
                # 숫자 조각은 숫자 경계로만 — 'EU 44' 의 44 가 '290(44.5/UK10)' 에 걸리면 안 된다
                # (실기 2026-10-09 롯데온 라코스테: EU 44 주문에 44.5 를 골랐다)
                num = re.compile(rf'(?<![\d.]){re.escape(tok.strip())}(?![\d]|\.\d)')
                by_tok = [o for o in by_tok if num.search(o)]
            tl = size_letters(tok)
            if tl:
                # 사이즈 글자 조각(XL)은 사이즈 글자가 같은 선택지에만(2XL·XXL 제외)
                by_tok = [o for o in by_tok if not size_letters(o) or size_letters(o) == tl]
            if wl:
                # 색 조각('02블랙')만 걸린 후보라도 사이즈 글자가 주문과 다르면 아니다 — 2단 옵션 목록이
                # ['02블랙 S', 'M'] 처럼 첫 사이즈만 색에 붙어 나와 M 주문에 S 를 골랐다(실기 2026-10-18 무신사 지오다노 2건 사이즈 오구매)
                by_piece = [o for o in by_piece if not size_letters(o) or real_size_letters(o) == wl]
                by_tok = [o for o in by_tok if not size_letters(o) or real_size_letters(o) == wl]
            # 모든 선택지에 든 조각(색상 'YEL' ↔ 'YEL 230'…'YEL 290')은 가르는 힘이 없다 — 다음 조각으로 본다
            # (실기 2026-09-29 패션플러스: 주문 'YEL 270' 에 12개 전부가 후보가 돼 없는 270 을 골랐다)
            if len(live) > 1 and len(by_piece or by_tok) == len(live):
                continue
            if by_piece:
                return by_piece
            if by_tok:
                return by_tok
        # 한 글자 사이즈 조각('01올리브/L' 의 L)은 선택지 글자 전체와 똑같을 때만, 하나로 정해질 때만 고른다
        # (실기 2026-09-29 무신사 지오다노: 사이즈 단계 ['M (품절)', 'L (품절)', 'XL'] 를 옵션 불일치로 멈췄다)
        pieces = {_norm(t) for t in re.split(r'[\s/]+', w) if t}
        same_piece = [o for o in live if _norm(o) in pieces]
        if len(same_piece) == 1:
            return same_piece
    # 글자-숫자 사이즈('S-3'·'M-4' — 라코스테 숫자 사이즈)는 숫자가 선택지의 세 자리 코드다('003(95)').
    # 상품 자체 표기로 맞춘다(사용자 2026-09-29: 사이즈는 그 상품의 사이즈표 기준) — 글자만으로 95·100 을 짐작하지 않는다
    for tok in re.split(r'[\s/]+', w):
        m = re.fullmatch(r'(?:XXS|XS|S|M|L|XL|XXL|XXXL)-(\d)', tok.strip(), re.IGNORECASE)
        if m:
            code = f'00{m.group(1)}'
            by_code = [o for o in live if re.match(rf'{code}(?!\d)', o.strip())]
            if by_code:
                return by_code
    # 숫자 하나만 적힌 라코스테 사이즈('SKB/초콜릿향 4') — 선택지가 세 자리 코드('004(100)')뿐이면 그 코드로 맞춘다
    # (실기 2026-11-13 롯데온 21315225409303299)
    lone = [t for t in re.split(r'[\s/]+', w) if re.fullmatch(r'\d', t.strip())]
    if len(lone) == 1 and live and all(re.match(r'00\d\(\d+\)', o.strip()) for o in live):
        by_code = [o for o in live if o.strip().startswith(f'00{lone[0].strip()}(')]
        if by_code:
            return by_code
    digits = re.findall(r'\d+', w)
    if len(digits) == 1:
        by_digit = [o for o in live if re.findall(r'\d+', o) == digits]
        # 색 번호('02')만 같은 후보는 사이즈 글자가 다르면 아니다(M 주문에 '02블랙 S')
        wl_all = real_size_letters(w)
        if wl_all:
            by_digit = [o for o in by_digit if not size_letters(o) or real_size_letters(o) == wl_all]
        if by_digit:
            return by_digit
    return padded_size_options(live, wanted)


def padded_size_options(options: list[str], wanted: str | None) -> list[str]:
    """선택지가 색 약자 + 앞에 0 이 붙은 세 자리 사이즈('DG095')일 때 주문 사이즈 숫자(95)와 같은 후보 하나.

    '095' 와 '95' 는 같은 사이즈인데 숫자 경계 규칙은 앞 0 때문에 'DG095' 의 95 를 못 찾았다
    (실기 2026-12-20 무신사 요넥스 플리스 21315241169173299: 주문 '다크 그린 95' ↔ 선택지 DG085~DG110 을 옵션 불일치로 멈췄다).
    주문 옵션의 사이즈 숫자가 하나일 때, 숫자가 그것과 정확히 같은 품절 아닌 후보가 하나일 때만 고른다.
    사이즈 글자가 둘 다 있는데 다르면 아니다. 색 일치는 주문서 대조가 본다.
    """
    wants = {_unpad_size_number(n) for n in size_numbers(wanted or '')}
    if len(wants) != 1:
        return []
    want_letters = real_size_letters(wanted or '')
    hit = []
    for o in options:
        if _sold_out(o):
            continue
        if {_unpad_size_number(n) for n in size_numbers(o)} != wants:
            continue
        got_letters = real_size_letters(o)
        if want_letters and got_letters and want_letters != got_letters:
            continue
        hit.append(o)
    return hit if len(hit) == 1 else []


# 사이즈를 가르는 숫자 — 두 자리 이상(285·56.8·44). '7 1/8' 의 한 자리 숫자는 너무 헐거워 뺀다
_SIZE_NUM_RE = re.compile(r'\d+(?:\.\d+)?')


def _unpad_size_number(num: str) -> str:
    """세 자리 이상 사이즈 숫자의 앞 0 자릿수 채움을 뗀다('095' → '95'). 소수·두 자리 이하는 그대로 둔다."""
    stripped = num.lstrip('0')
    return stripped if '.' not in num and len(stripped) >= 2 and len(num) >= 3 else num


def size_numbers(text: str) -> set[str]:
    """옵션 글자 속 사이즈 숫자들(두~네 자리). 다섯 자리 이상은 품번이라 뺀다.

    실기 2026-09-27: 주문 '블랙 M 2406433303' 의 품번을 사이즈 숫자로 봐서 선택지 'M' 을 못 골랐다.
    """
    return {n for n in _SIZE_NUM_RE.findall(text) if 2 <= len(n.replace('.', '')) <= 4}


_SIZE_LETTER_RE = re.compile(
    # 앞에 숫자가 붙은 '2XS' 의 XS 만 따로 잡지 않는다(실기 2026-11-07 29CM: 주문 '… 2XS' 에 XS 를 결제)
    r'(?<![A-Za-z0-9])(XXXS|XXS|2XS|3XS|XS|S|M|L|XL|XXL|XXXL|2XL|3XL|4XL|FREE|ONE)(?![A-Za-z])'
)

# 색 앞의 밝기 약자 — 'L.Grey'(라이트)·'D.Grey'(다크)·'M.Grey'(멜란지)·'S.Blue'(스카이)의 첫 글자는 사이즈가 아니다
# (실기 2026-12-12 무신사 MLB 21315237422403299: '라이트 그레이 XS' 에 맞게 담긴 '(L.Grey) XS' 를 ['L','XS'] 로 읽고 멈췄다)
_SHADE_ABBR_RE = re.compile(
    r'(?<![A-Z0-9])[LDMS]\.\s*(?=(?:GR[EA]Y|BLUE|BEIGE|BROWN|GREEN|PINK|KHAKI|PURPLE|CHARCOAL)(?![A-Z]))'
)


def size_letters(text: str) -> set[str]:
    """옵션 글자 속 사이즈 글자(S·M·L·XL·FREE·ONE …, 대문자 기준). 한글 '프리(사이즈)'·'원사이즈'도 FREE 로 본다.

    실기 2026-09-25: 주문 '라이트 블루 프리 사이즈' ↔ 선택지 'FREE' 를 AI 가 계정마다 다르게 판단해
    buyer01 이 품절로 빠지고 비싼 계정만 남아 마진 미달로 멈췄다.
    """
    # 무신사 세 글자 사이즈 코드('0XS'·'00S'·'00M'·'00L'·'0XL')의 앞 0 은 자릿수 채움이다 — 떼고 읽는다
    # (실기 2026-12-02 무신사 던스트 21315233390503299: '크림 S' 주문에 맞게 담긴 'CREAM · 00S' 를 주문서 옵션 불일치로 멈췄다)
    # 대문자 코드만 뗀다 — 상품명 '캠퍼스 00s'(2000년대)의 s 는 사이즈가 아니다
    text = unpad_letter_size(text)
    upper = re.sub(r'프리\s*사이즈|프리(?=\s|$)|원\s*사이즈', ' FREE ', text.upper())
    # 원사이즈 표기(OSFM·O/S·ONE SIZE·ONE)도 FREE 로 맞춘다(실기 2026-09-27 무신사 287: 주문 '프리 사이즈' ↔ 'OSFM')
    upper = re.sub(r'(?<![A-Z])(?:OSFM|O/S|ONE\s*SIZE|ONE)(?![A-Z])', ' FREE ', upper)
    # 29CM 주문서는 L 사이즈를 'LG' 로 적는다('화이트-LG')(실기 2026-11-25 29CM 21315230448703299 '화이트 L' 주문이 불일치로 멈춤)
    upper = re.sub(r'(?<![A-Z0-9])LG(?![A-Z0-9])', ' L ', upper)
    # 29CM 는 S·M 도 'SM'·'MD' 로 적는다('Brown-SM'·'Brown-MD') — 안 읽으면 주문 'MD' 에 'LG' 가 담겨도 사이즈 대조를 못 한다
    # (실기 2026-12-08 29CM 언더아머 21315235910273299 '블랙 페퍼콘스 MD' ↔ 'Brown-SM·MD·LG·XXL')
    upper = re.sub(r'(?<![A-Z0-9])SM(?![A-Z0-9])', ' S ', upper)
    upper = re.sub(r'(?<![A-Z0-9])MD(?![A-Z0-9])', ' M ', upper)
    upper = _SHADE_ABBR_RE.sub(' ', upper)
    # 같은 사이즈의 다른 표기 — XXL = 2XL, XXXL = 3XL(실기 2026-09-30 무신사: 주문 '그레이 XXL' ↔ 선택지 '2XL' 을 불일치로 멈췄다)
    return {_SIZE_LETTER_SAME.get(x, x) for x in _SIZE_LETTER_RE.findall(upper)}


_SIZE_LETTER_SAME = {'XXL': '2XL', 'XXXL': '3XL', 'XXS': '2XS', 'XXXS': '3XS'}


_SIZE_RANGES = (('S', 'M'), ('M', 'L'), ('L', 'XL'))


def _size_range_re(low: str, high: str) -> re.Pattern[str]:
    """범위 표기 'S-M'·'S/M'·'S~M'·'SM' 을 잡는 정규식(대문자만 — 낱말 속 글자는 잡지 않는다)."""
    return re.compile(rf'(?<![A-Za-z0-9]){low}\s*[-/~]?\s*{high}(?![A-Za-z0-9])')


def join_size_range(wanted: str | None, text: str) -> str:
    """주문 옵션이 사이즈 범위(S-M 등)면 `text` 의 붙여 쓴 표기('SM')를 'S-M' 으로 편다.

    뉴에라 모자는 S-M 사이즈를 'SM' 으로 적는데, 'SM' 을 S(29CM 표기)로 읽어 맞는 주문서를 막았다
    (실기 2026-12-15 무신사 21315238943353299). 주문에 범위가 없으면 `text` 는 그대로다.
    """
    for low, high in _SIZE_RANGES:
        pattern = _size_range_re(low, high)
        if pattern.search(wanted or ''):
            text = pattern.sub(f'{low}-{high}', text)
    return text


def size_range_conflict(wanted: str | None, picked: str) -> bool:
    """주문은 범위 하나(S-M)인데 고른 옵션은 다른 범위(ML)인가."""
    ordered = {r for r in _SIZE_RANGES if _size_range_re(*r).search(wanted or '')}
    chosen = {r for r in _SIZE_RANGES if _size_range_re(*r).search(picked or '')}
    return bool(ordered and chosen and not (ordered & chosen))


def real_size_letters(text: str) -> set[str]:
    """사이즈 글자 — 진짜 사이즈 글자(S·M·L…)와 FREE 가 같이 있으면 FREE 는 뺀다.

    둘째 옵션 칸이 FREE 하나뿐인 상품은 주문 옵션이 '00M FREE' 로 오고 주문서엔 'BLACK · 00M' 만 보인다 — 같은 사이즈다
    (결제 직전 대조 order_form_mismatch 와 같은 규칙).
    """
    letters = size_letters(text)
    return letters - {'FREE'} if len(letters) > 1 else letters


def size_letter_options(options: list[str], wanted: str | None) -> list[str]:
    """사이즈 글자만으로 맞는 후보 하나 — 주문 옵션에 사이즈 숫자가 없고 글자 사이즈(S·M·L…)가 있을 때.

    색이 하나뿐인 상품은 선택지에 사이즈만 있다(실기 29CM 아디다스: 주문 '블랙 S' ↔ 선택지 'A/XS·A/S·A/M' —
    'A/'는 아시아 사이즈 표기). 사이즈 글자가 똑같은 후보가 정확히 하나일 때만 그것을 준다.
    """
    letters = size_letters(wanted or '')
    if not letters or size_numbers(wanted or ''):
        return []
    live = [o for o in options if not _sold_out(o)]
    same = [o for o in live if size_letters(o) == letters]
    # 주문서에 담긴 옵션('BROWN · 00S')을 선택지('00S')에 더하면 같은 사이즈가 두 줄이 된다 — 뒷부분이 다른 후보와 같은
    # 줄은 같은 옵션이므로 하나로 본다(실기 2026-12-10 무신사 던스트 21315236585423299: '브라운 S' 가 후보 둘이라 AI 에 넘어가 없음)
    same = [o for o in same if not any(p != o and o.strip().endswith(f'· {p.strip()}') for p in same)]
    # 글자까지 똑같은 줄이 둘이면 같은 옵션이 중복으로 오른 것이다 — 하나로 본다
    # (실기 2026-12-20 무신사 스노우피크 패딩 21315241030243299: 선택지 'L(100)' 에 주문서 옵션 'L(100)' 이 또 더해져 '카키 L' 이 불일치로 멈췄다)
    same = list(dict.fromkeys(same))
    return same if len(same) == 1 else []


def size_letter_conflict(wanted: str | None, option: str | None) -> bool:
    """주문 옵션과 후보에 글자 사이즈(S·M·L·XL…)가 둘 다 있는데 하나도 안 겹치는가 — 그러면 다른 사이즈다.

    주문 옵션에 사이즈 숫자가 있으면 보지 않는다(숫자가 사이즈이고 글자는 보조 표기다 — 숫자 겹침 규칙이 맡는다).
    FREE·ONE 은 사이즈가 아니라서 뺀다. 후보에 사이즈 글자가 없으면(색만 적힌 후보) 여기서 가리지 않는다.
    실기 2026-12-01 롯데온 20261130118416: 상의 사이즈 선택지 ['[품절] L', 'XL'] 에서 L 주문의 AI 후보가 XL 뿐이었고,
    AI 가 "원래는 '없음'이 맞다" 면서 답 칸에 XL 을 적어 주문서를 XL 로 다시 열었다(배송지 단계가 멈춰 결제는 안 됐다).
    """
    if size_numbers(wanted or ''):
        return False
    want = size_letters(wanted or '') - {'FREE'}
    got = size_letters(option or '') - {'FREE'}
    return bool(want and got and not (want & got))


# 한국 남성 상의 표 — 글자 사이즈 ↔ 선택지의 숫자 사이즈. 여성 표(S80·M85·L90)와 달라 남성 상품일 때만 쓴다
_MEN_LETTER_KR_SIZE = {'S': 90, 'M': 95, 'L': 100, 'XL': 105, '2XL': 110, '3XL': 115}
_LEADING_KR_SIZE_RE = re.compile(r'^0*(\d{2,3})(?=\s|\(|$)')


def men_size_table_options(options: list[str], wanted: str | None, name: str) -> list[str]:
    """남성 상품의 글자 사이즈 주문(블랙 2XL)을 선택지의 숫자 사이즈(110)와 표로 맞춘다 — 후보가 하나일 때만.

    AI 옵션 매칭은 같은 입력에도 답이 바뀐다(실기 2026-11-18 롯데온 컨버스 21315227737463299: 같은 [블랙 2XL] ↔
    '105·110' 을 한 번은 110 으로, 다음엔 '없음'으로 답했다). 상품명에 '남성'이 있고 '여성'이 없을 때, 주문 옵션이
    글자 사이즈 하나뿐이고 숫자가 없으면, 남성 표의 숫자와 같은 품절 아닌 후보가 정확히 하나일 때만 그것을 준다.
    """
    if '남성' not in name and '남자' not in name:
        return []
    if '여성' in name or '여자' in name:
        return []
    letters = size_letters(wanted or '')
    if len(letters) != 1 or size_numbers(wanted or ''):
        return []
    target = _MEN_LETTER_KR_SIZE.get(next(iter(letters)))
    if target is None:
        return []
    hit = []
    for o in options:
        if _sold_out(o):
            continue
        m = _LEADING_KR_SIZE_RE.match(o.strip())
        if m and int(m.group(1)) == target:
            hit.append(o)
    return hit if len(hit) == 1 else []


def numeric_overlap_options(options: list[str], wanted: str | None) -> list[str]:
    """AI 옵션 매칭에 넘길 후보 — 품절이 아니고, 주문 옵션에 사이즈 숫자가 있으면 그 숫자가 하나라도 든 것만.

    주문 옵션에 사이즈 숫자가 없으면(예: '상아색 S') 품절 아닌 전부다. 숫자가 있는데 겹치는 후보가 없으면
    빈 목록 — AI 가 '가장 가까운 220' 을 230 주문에 고르는 사고를 코드로 막는다(실기).
    """
    live = [o for o in options if not _sold_out(o)]
    cap = cap_size_code(wanted or '')
    if cap:
        # 모자 분수 사이즈(7 7/8)는 선택지의 세 자리 코드(778)와 꼭 같아야 한다 — 숫자 7·8 이 겹친다고 718 을
        # 후보로 주면 AI 가 그걸 고른다(실기 2026-10-03: 7 7/8 주문에 718 을 결제, 778 은 품절이었다)
        return [
            o
            for o in live
            if _CAP_OPTION_RE.match(o.strip()) and _CAP_OPTION_RE.match(o.strip()).group(1) == cap
        ]
    nums = size_numbers(wanted or '')
    if not nums:
        return live
    return [o for o in live if size_numbers(o) & nums]


_SINGLE_DIGIT_SIZE_RE = re.compile(r'(?<![\d./])([1-9])(?![\d./])\s*$')
_CODE_OPTION_RE = re.compile(r'^0*(\d{1,3})\s*\(')


_WAIST_LENGTH_RE = re.compile(r'(?<![\d.])([234]\d)\s*/\s*([234]\d)(?![\d./])')
_BOTTOMS_NAME_RE = re.compile(r'팬츠|바지|데님|청바지|슬랙스|조거|레깅스|PANTS|JEANS|DENIM', re.IGNORECASE)


def waist_length_options(options: list[str], wanted: str | None, sku_name: str = '') -> list[str]:
    """바지 주문 옵션 '28/30'(허리/기장)에서 허리 숫자만 쓰는 선택지로 좁힌다.

    소싱처 사이즈표가 허리 인치('24'~'30')뿐이면 규칙 매칭이 허리(28)와 기장(30)을 둘 다 후보로 올려 AI 가
    needs_ai 로 답하고 멈춘다. 허리 숫자가 든 후보만 남기고 기장 숫자만 든 후보는 버린다 — 허리가 선택지에
    없으면 빈 목록(호출한 쪽이 원래 후보를 그대로 쓴다). 상품명이 바지가 아니면 건드리지 않는다.
    (실기 2026-12-04 29CM 아디다스 배럴 팬츠 KQ6476 '블루 28/30': 후보 ['28','30'], 롯데온 주문서는 28)
    """
    if not wanted or not _BOTTOMS_NAME_RE.search(sku_name or ''):
        return []
    m = _WAIST_LENGTH_RE.search(wanted)
    if not m:
        return []
    waist, length = m.group(1), m.group(2)
    if waist == length:
        return []
    return [o for o in options if waist in size_numbers(o) and length not in size_numbers(o)]


def single_digit_code_options(options: list[str], wanted: str | None) -> list[str]:
    """주문 옵션 끝의 한 자리 사이즈('SKB/초콜릿향 3')를 선택지의 세 자리 코드('003(95) …')와 맞춘다.

    사용자 규칙(사이즈는 상품 사이즈표로): S·S-3 ↔ 003(95). 코드 숫자가 같은 품절 아닌 후보만 준다
    (실기 2026-10-05 롯데온: AI 가 '3' ↔ '003(95)' 를 못 맞춰 '선택지에 없다'로 끝났다).
    """
    m = _SINGLE_DIGIT_SIZE_RE.search((wanted or '').strip())
    if not m:
        return []
    digit = int(m.group(1))
    out = []
    for o in options:
        if _sold_out(o):
            continue
        cm = _CODE_OPTION_RE.match(o.strip())
        if cm and int(cm.group(1)) == digit:
            out.append(o)
    return out


_NUM_LETTER_SIZE_RE = re.compile(r'(?<![\d.])(\d{2,3})\s*/\s*[A-Za-z]{1,3}(?![A-Za-z])')


def number_letter_size_options(options: list[str], wanted: str | None) -> list[str]:
    """주문 옵션이 '숫자/글자' 사이즈('슬레이트 85/XS')이고 선택지는 앞에 0 이 붙은 숫자('085')뿐일 때 숫자가 같은 후보 하나.

    숫자만 같은 규칙('85' ↔ '085')은 있었지만 '85/XS' 처럼 글자가 붙으면 못 맞췄다
    (실기 2026-11-28 무신사 노스페이스 에이블 자켓 21315231705123299: 선택지 085~110 중 085 가 있는데 '옵션 불일치').
    품절 표시가 붙은 후보는 뺀다. 숫자가 같은 후보가 정확히 하나일 때만 돌려준다(여럿이면 고르지 않는다).
    """
    m = _NUM_LETTER_SIZE_RE.search(wanted or '')
    if not m:
        return []
    n = int(m.group(1))
    out = [o for o in options if not _sold_out(o) and re.match(rf'\s*0*{n}(?!\d)', o)]
    return out if len(out) == 1 else []


_CAP_FRACTION_RE = re.compile(r'(?<![\d/])([5-8])\s+([1357])\s*/\s*(2|4|8)(?![\d/])')
_NO_MATCH_REASON_RE = re.compile(
    r'(일치|해당)하는 (후보|옵션|선택지)[이가은는도]? ?없'
    # "사이즈가 다르면 고르지 않아야 하므로 원래는 '없음'이 맞다" 라면서 답 칸에 후보를 적었다(실기 2026-12-01 20261130118416)
    r"|['\"‘“]?없음['\"’”]?\s*이?\s*(맞|정답|옳)|고르지 (않아야|말아야)"
)
_CAP_OPTION_RE = re.compile(r'^(\d{3})(?=\(|\s|$)')


def cap_size_code(text: str) -> str:
    """모자 분수 사이즈 '7 7/8' → 선택지 코드 '778'. 분수 사이즈가 없으면 빈 글."""
    m = _CAP_FRACTION_RE.search(text)
    return ''.join(m.groups()) if m else ''


def resolve_choice(choice: str, candidates: list[str]) -> str | None:
    """모델이 답한 옵션 글자를 후보 중 하나로 맞춘다 — 정확 → 공백 무시 → 정규화 → 하나만 포함.

    실기: 후보 'BLACK / ONE' 에 모델이 'BLACK, ONE' 이라 답해 멀쩡한 주문이 품절로 끝났다.
    """
    c = choice.strip()
    if c in candidates:
        return c
    for o in candidates:
        if o.strip() == c:
            return o
    nc = _norm(c)
    if not nc:
        return None
    same = [o for o in candidates if _norm(o) == nc]
    if len(same) == 1:
        return same[0]
    contains = [o for o in candidates if _norm(o) and (nc in _norm(o) or _norm(o) in nc)]
    return contains[0] if len(contains) == 1 else None


# 품절 표시: "[품절]"·끝의 "품절"·"(품절)". "품절임박"(재고 적음)은 품절이 아니다(실기: 롯데온)
# SSG 는 품절을 '(매진)' 으로 적는다(실기 2026-11-13 753342716198914 'Black(매진)' 을 골라 주문서를 두 번 못 열었다)
_SOLD_OUT_RE = re.compile(r'\[품절\]|품절(?!임박)|매진')


def _sold_out(option: str) -> bool:
    return _SOLD_OUT_RE.search(option) is not None


# 무신사 선택지는 영문 색(COCOA·CHOCO)인데 주문 옵션은 한글('EU 코코아 EU 36 · KR 230')이다. 스냅샷 스크립트는
# 블랙·화이트 등 8색만 영문으로 바꾼다(앱 스크립트 8,000자 한도라 사전을 못 늘림) — 나머지 색은 여기서 바꿔 넘긴다
# (실기 2026-11-09 4730 락피쉬 클로그: COCOA 230 재고가 있는데 '옵션 불일치 []' 로 멈췄다)
_MUSINSA_COLOR_EN = {
    '코코아': 'COCOA',
    '초코': 'CHOCO',
    # '초콜렛'·'초콜릿' 은 '초코' 를 품지 않는다 — 빠지면 색을 못 골라 '옵션 불일치 []' 로 멈춘다
    # (실기 2026-12-16 무신사 락피쉬 앵클 부츠 21315239229443299: 'EU 초콜렛 EU 38 · KR 240' ↔ CHOCO 240 재고 있음)
    '초콜렛': 'CHOCO',
    '초콜릿': 'CHOCO',
    '체스트넛': 'CHESTNUT',
    '브라운': 'BROWN',
    '카키': 'KHAKI',
    '블루': 'BLUE',
    '그린': 'GREEN',
    '핑크': 'PINK',
    '레드': 'RED',
    '차콜': 'CHARCOAL',
    '퍼플': 'PURPLE',
    '옐로우': 'YELLOW',
    '오렌지': 'ORANGE',
    '민트': 'MINT',
    '실버': 'SILVER',
    '골드': 'GOLD',
}


# 롯데온 색상 선택지에 없는 한글 합성 색 낱말 — 롯데온은 '화이트' 로만 보여 준다(실기 2026-11-29 21315232161013299 미즈노:
# 주문 옵션 '백홍색' ↔ 롯데온 색상 칸 '화이트' → 'option not matched: 색상'). 바꾸지 않고 옆에 덧붙인다
# '머스터드' ↔ 롯데온 '머스타드' 도 같은 색의 표기 차이다(실기 2026-12-19 21315240741043299 블랙야크 앵클 부츠
# 'EU 머스터드 EU 36 · KR 230' ↔ 색상 칸 베이지·블랙·머스타드 → 'option not matched: 색상')
_LOTTEON_COLOR_ALIAS = {'백홍색': '화이트', '머스터드': '머스타드'}


def lotteon_color_alias(option: str) -> str:
    text = str(option or '')
    for ko, alias in _LOTTEON_COLOR_ALIAS.items():
        if ko in text and alias not in text:
            text = text.replace(ko, f'{ko} {alias}')
    return text


def musinsa_color_en(option: str) -> str:
    """주문 옵션의 한글 색 낱말(8 기본색 밖)을 무신사 영문 선택지 표기로 바꾼다. 나머지 글자는 그대로."""
    # 바꾸지 않고 옆에 덧붙인다 — 한글 이름 선택지('03브라운')도 그대로 맞아야 한다
    # (실기 2026-11-10 20261109101655987:002 지오다노: 'BROWN' 으로 바꿔 '03브라운 / S' 를 못 골랐다)
    # 한 옵션 안에 색 낱말이 둘 이상('02코코아브라운' = 코코아+브라운)이면 마지막 낱말만 덧붙인다 — 둘 다 붙이면
    # '02코코아 COCOA브라운 BROWN / L' 이 돼 스크립트가 선택지를 못 골라 '옵션 불일치 []' 로 멈췄다
    # (실기 2026-11-27 지오다노 가디건 20261127102987274:001 — 재고 있는 옵션인데 6회 실패)
    text = str(option or '')
    found = list(re.finditer('|'.join(_MUSINSA_COLOR_EN), text))
    if not found:
        return text
    m = found[-1]
    # 색 낱말 뒤에 한글이 이어지면(차콜+그레이) 그 낱말 끝까지가 한 색 이름이다 — 중간에 영문을 끼우면
    # '차콜 CHARCOAL그레이' 가 돼 스크립트가 색 '차콜그레이' 를 못 골라 사이즈 목록이 비었다
    # (실기 2026-12-08 무신사 셀렙샵에디션 니트 20261207102229: '차콜그레이 / 55' 가 '옵션 불일치 []' 로 3회 멈췄다)
    end = m.end()
    while end < len(text) and '가' <= text[end] <= '힣':
        end += 1
    return f'{text[:end]} {_MUSINSA_COLOR_EN[m.group(0)]}{text[end:]}'


def lotteon_title_of_head(head: str) -> str:
    """롯데온 가격 앞 250자에서 상품 제목 부분만 — '공유하기' 뒤가 판매자·상품명이다.
    앞쪽엔 메뉴·카테고리 글(…뉴발란스…)이 섞여 다른 브랜드 상품도 5개 브랜드 까대기로 판정됐다
    (실기 2026-11-09 다이나핏 패딩 751970025357341 까대기 오구매, 11-10 스케쳐스 우노코트에 '뉴발란스' 잡힘).
    '공유하기'가 없으면 제목을 가려낼 수 없어 쓰지 않는다."""
    if '공유하기' not in head:
        return ''
    return head.rsplit('공유하기', 1)[1]


def snapshot_args(agent_name: str, order: OrderRef, account: str | None = None) -> str:
    """run_script 에 넘길 JSON 문자열. 옵션이 있으면 size 로, 계정이 있으면 account 로 같이 준다.

    account 를 주면 주문의 계정 대신 그 계정으로 돈다(계정 비교 중 각 계정의 견적).
    """
    args: dict[str, object] = {'sku': product_ref(agent_name, order), 'qty': order.qty}
    if order.option:
        args['size'] = (
            musinsa_color_en(order.option)
            if 'musinsa' in agent_name
            else lotteon_color_alias(order.option)
            if 'lotteon' in agent_name
            else order.option
        )
        # '옵션:선택안함' 은 고를 옵션이 없다는 뜻 — 무신사 스크립트는 '없음'일 때 '선택안함' 칸을 고른다
        # (실기 2026-11-10 20261109C14534 마스마룰즈 백팩: 키링 옵션 후보 중에서 고르다 멈췄다)
        if 'musinsa' in agent_name and re.fullmatch(
            r'(?:옵션\s*[:：]\s*)?선택\s*안\s*함', str(order.option).strip()
        ):
            args['size'] = '없음'
        elif 'musinsa' in agent_name and re.match(r'\s*옵션\s*[:：]', str(args['size'])):
            # '옵션:14 Inch' 의 '옵션:' 은 이름표다 — 붙여 넘기면 선택지를 못 골랐다(실기 2026-11-10 20261110C95003 마스마룰즈 노트북 가방)
            args['size'] = re.sub(r'^\s*옵션\s*[:：]\s*', '', str(args['size']))
    account = account or order.account
    if account:
        # 계정별 탭 프로필 — 세션(쿠키)이 계정마다 따로라 다른 계정으로 로그인된 채 사는 일이 없다
        args['account'] = account
        args['profile'] = account
    return json.dumps(args, ensure_ascii=False)


def _int_ids(values: list[object]) -> list[int]:
    """요소 번호 목록 — 정수 또는 숫자 문자열만 남긴다."""
    out: list[int] = []
    for v in values:
        if isinstance(v, bool):
            continue
        if isinstance(v, int):
            out.append(v)
        elif isinstance(v, str) and v.strip().isdigit():
            out.append(int(v.strip()))
    return out


def _as_float(value: object) -> float:
    """스냅샷 금액 → float. 비었거나 숫자가 아니면 0(모름)."""
    try:
        return float(value or 0)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0


TOTAL_UNREAD_WITH_POINTS = (
    '총 결제금액을 못 읽었는데 적립금만 읽힘 — 포인트 전액 결제로 보지 않는다'
)


def _is_zero_total(total: object) -> bool:
    """주문서 총액이 실제 숫자 0 인가. None·빈 값·문자열은 '못 읽음'이다."""
    return isinstance(total, int | float) and not isinstance(total, bool) and total == 0


def _total_unread_with_points(out: dict[str, object]) -> bool:
    """총액은 못 읽었고 사용 적립금만 읽힌 정돈 결과인가 — 전액 결제로 오판하면 원가가 가짜가 된다."""
    total = out.get('total')
    return (
        _as_float(out.get('points_used')) > 0
        and not _is_zero_total(total)
        and not _as_float(total) > 0
    )


def shipping_set_problem(shipping: dict[str, object]) -> Callable[[dict[str, object]], str | None]:
    """배송지 입력 검증: 되읽은 이름·주소가 같고 전화 칸 번호(1~3개)를 알려야 통과."""

    def check(out: dict[str, object]) -> str | None:
        if not shipping_matches(shipping, out):
            return '입력 후 되읽은 이름·주소가 다르다'
        raw = out.get('phone_field_ids')
        ids = _int_ids(raw) if isinstance(raw, list) else _int_ids([out.get('phone_field_id')])
        if not 1 <= len(ids) <= 3:
            return '전화 칸 요소 번호(phone_field_id 또는 phone_field_ids)를 돌려주지 않았다'
        return None

    return check


def _quote_rows_brief(rows: list[object]) -> str:
    """걸러진 견적 줄 요약(수단/카드/금액/가능 여부) — 왜 결제 가능한 수단이 없었는지 나중에 볼 수 있게 남긴다."""
    out = []
    for r in rows[:8]:
        if isinstance(r, dict):
            flags = ','.join(k for k in ('available', 'allowed', 'registered') if r.get(k) is False)
            out.append(
                f'{r.get("method")}/{r.get("card")}/{r.get("cost")}{"/X:" + flags if flags else ""}'
            )
    return '; '.join(out)[:300]


def quotes_problem(
    out: dict[str, object],
    offered: list[str],
    allowed: set[str] | None,
    direct_card: str | None = None,
    easy_pay_card: str | None = None,
) -> str | None:
    """결제수단 견적 검사 — 허용 수단으로 실제 낼 수 있는 줄이 있어야 하고, 주문서에 무신사머니가 있으면 그 줄도 있어야 한다.

    소싱처 표에 easy_pay_card(롯데온 = 롯데카드)가 있고 주문서에 간편결제가 있으면 그 줄(cost)도 있어야 한다 —
    없으면 청구할인까지 더 싼 줄이 빠진 채 다른 수단이 골라진다(실기 2026-10-06 롯데온 노스페이스).

    실기: 29CM 견적이 무신사 삼성카드 즉시할인 줄뿐이라 결제 가능한 수단이 없었다(빈 목록만 보던 검사가 통과시켰다).
    """
    rows = out.get('quotes')
    if not isinstance(rows, list) or not rows:
        return f'견적 목록(quotes)이 비었다: note={out.get("note")}'
    if any('머니' in m for m in offered) and not any(
        isinstance(r, dict)
        and '머니' in str(r.get('method') or '')
        and _as_float(r.get('cost')) > 0
        for r in rows
    ):
        return '주문서에 무신사머니가 있는데 무신사머니 줄(method 무신사머니, cost)이 없다 — 무신사머니를 골라 금액·적립을 읽어라'
    if not cheapest_quotes(rows, None, allowed, direct_card=direct_card):
        return f'허용 수단({sorted(allowed or [])})으로 낼 수 있는 견적 줄이 없다 — 가능한 수단마다 cost 를 읽어라'
    if (
        easy_pay_card
        and (allowed is None or 'site' in allowed)
        and any('간편결제' in m for m in offered)
        and not any(
            isinstance(r, dict)
            and '간편결제' in str(r.get('method') or '')
            and _as_float(r.get('cost')) > 0
            for r in rows
        )
    ):
        return (
            f'주문서에 간편결제가 있는데 간편결제({easy_pay_card}) 줄의 cost 가 없다 — 간편결제를 누르고 '
            f'"L.PAY 카드" 라디오를 켠 뒤 카드선택에서 {easy_pay_card}를 골라 즉시할인이 반영된 결제 금액을 읽어라'
        )
    base = _as_float(out.get('base_cost'))
    if easy_pay_card and base > 0:
        easy = [
            _as_float(r.get('cost'))
            for r in rows
            if isinstance(r, dict)
            and '간편결제' in str(r.get('method') or '')
            and _as_float(r.get('cost')) > 0
        ]
        if easy and min(easy) >= base:
            # 간편결제 줄이 할인 전 금액 그대로다 — 주문서 '할인변경' 창의 카드 즉시할인(롯데카드 N%)을 안 읽었다.
            # 카카오페이 머니 즉시할인과 같은 창·같은 방식이다(실기 2026-10-06 롯데카드 10% 즉시할인이 견적에서 빠져 카카오페이가 골라짐)
            return (
                f'간편결제({easy_pay_card}) 줄 금액 {min(easy):,.0f}원이 기본가 {base:,.0f}원과 같다 — 카드 즉시할인이 반영되지 않았다. '
                f'"할인변경" 창에서 "{easy_pay_card} N% 즉시할인" 항목을 골라(카카오페이 머니 할인과 같은 방식, 적용하기는 누르지 말고) '
                '"N원 할인혜택 받기" 금액만큼 뺀 결제 금액을 간편결제 줄 cost 로 돌려라. 그 할인이 이 주문서에 정말 없을 때만 그대로 둔다'
            )
    return None


def pay_card_quote_problem(out: dict[str, object]) -> str | None:
    """무신사페이 기본 카드 견적 검사 — 카드 이름과 금액이 있어야 한다(실기: 카드 [] 인데 통과)."""
    rows = out.get('quotes')
    note = str(out.get('note') or '')
    if not rows and (
        out.get('cards') == []
        or re.search(r'no registered card|등록(된)? ?카드 ?없', note, re.IGNORECASE)
    ):
        # 무신사페이에 등록 카드가 없는 계정 — 실제로 그렇다(수리해도 genuine). 견적 줄 없이 넘어간다
        # (실기 2026-09-25: buyer05 에서 작업마다 수리를 돌렸다)
        return None
    if not out.get('ok') or not isinstance(rows, list) or not rows:
        return f'무신사페이 기본 카드 견적 없음(note={out.get("note")})'
    first = rows[0] if isinstance(rows[0], dict) else {}
    if not str(first.get('card') or '').strip() or _as_float(first.get('cost')) <= 0:
        return '무신사페이 등록 기본 카드 이름(card)이나 결제 금액(cost)을 못 읽었다 — 무신사페이 선택 후 카드 목록 맨 앞 카드를 읽어라'
    return None


# 주문서·결제 탭(과 그 팝업)만 닫는다. 다른 레인 탭(lane 표시)은 건드리지 않는다. SSG 주문서는 pay.ssg.com/order/ordPage.ssg, 패션플러스는 /order/<번호>,
# H몰은 hmall.com/mo/oda/order
_CLOSE_ORDER_TABS_JS = (
    "for (const t of await tabs.list()) { if (!t.lane && /order\\/order-form|order\\/checkout|order\\/orderform|p\\/order\\/orderSheet|pay\\.ssg\\.com\\/order|fashionplus\\.co\\.kr\\/order\\/\\d+|hmall\\.com\\/mo\\/oda\\/order/.test(t.url || '')) "
    '{ try { await tabs.close(t.id) } catch (e) {} } } return "ok"'
)
# 롯데온 주문서의 '주문할인혜택' 창(할인변경)이 견적 뒤에 남으면 배송지 창을 가려 배송지 입력이 멈춘다
# (실기 2026-11-05 3481080893: 견적 스크립트의 닫기가 이 창을 못 닫아 6건이 배송지에서 멈춤) — 그 창의 닫기만 누른다
_CLOSE_LOTTEON_DISCOUNT_JS = (
    'const tab = __TAB__\n'
    'if (tab) { try { await tabs.switch(tab) } catch (e) {} }\n'
    'for (let i = 0; i < 4; i++) {\n'
    "  const T = String((await page.get({})).tree || '')\n"
    '  const d = T.match(/^\\[(\\d+)\\] dialog "[^"]*주문할인혜택/m)\n'
    "  if (!d) return i ? 'closed' : 'none'\n"
    '  const ids = [...T.matchAll(/^\\[(\\d+)\\] button "닫기"/gm)].map(m => parseInt(m[1])).filter(n => n > parseInt(d[1]))\n'
    "  if (!ids.length) return 'no-close-button'\n"
    # 합성 클릭으로는 이 창이 안 닫혔다(실기 2026-11-05 15시 'still-open' 반복) — 실제 마우스 클릭을 먼저 쓴다
    '  try { await page.clickNative(Math.min(...ids)) } catch (e) { await page.click(Math.min(...ids)) }\n'
    '  await sleep(1000)\n'
    '}\n'
    "return 'still-open'"
)
# 배송지 단계 '주문할인혜택' 창 — 닫기로 안 닫히면 할인율 큰 칸(롯데카드 우선)을 고르고 '…원 할인혜택 받기'를 누른다.
# 결제 확정 버튼은 누르지 않는다(payer.LOTTEON_DISCOUNT_OVERLAY_JS 와 같은 동작, 덮개 줄 검사만 뺐다)
_APPLY_LOTTEON_DISCOUNT_JS = r"""
const tab = __TAB__
if (tab) { try { await tabs.switch(tab) } catch (e) {} }
const P = l => +(l.match(/(\d+)%/) || [0, 0])[1] + (/롯데카드/.test(l) ? 99 : 0)
const q = String((await page.get({ query: '%' })).tree || '').split(String.fromCharCode(10)).filter(l => /^\[\d+\] radio "[^"]*\d+%/.test(l)).sort((x, y) => P(y) - P(x))
if (q.length) { await page.clickNative(parseInt(q[0].slice(1))); await sleep(1200) }
const g = String((await page.get({ query: '할인혜택 받기' })).tree || '').split(String.fromCharCode(10)).filter(l => /button "[\d,]+원 할인혜택 받기"/.test(l)).map(l => parseInt(l.slice(1)))
// 합성 클릭으로는 창이 그대로였다(실기 2026-11-09 752002719825932 'applied' 뒤에도 덮개) — 실제 마우스 클릭을 쓴다
if (g.length) { try { await page.clickNative(g[0]) } catch (e) { await page.click(g[0]) } await sleep(2500) }
const T = String((await page.get({ query: '할인혜택 받기' })).tree || '')
if (!/원 할인혜택 받기/.test(T)) return g.length ? 'applied' : 'none'
// 아직 남아 있으면 창의 '닫기'(받기 버튼 바로 뒤 번호)를 실제 클릭으로 누른다
const all = String((await page.get({})).tree || '').split(String.fromCharCode(10))
const bi = all.findIndex(l => /button "[\d,]+원 할인혜택 받기"/.test(l))
const close = all.slice(bi + 1, bi + 6).find(l => /^\[\d+\] button "닫기"/.test(l))
if (close) { try { await page.clickNative(parseInt(close.slice(1))) } catch (e) {} await sleep(1500) }
return /원 할인혜택 받기/.test(String((await page.get({ query: '할인혜택 받기' })).tree || '')) ? 'still-open' : 'closed'
"""
# 롯데온 주소록에 사용자가 저장해 둔 포이즌 수령지 줄('POIZON KR')을 고쳐 쓰지 않고 그대로 고른다.
# 주소 검색으로 새로 넣으면 (1) 옛 구 이름('서구')으로는 검색이 0건이고 (2) 줄을 골라도 상세주소 '로지스허브 9층910호' 를
# 롯데온이 '입력하신 표준화 지번 및 도로명 주소가 존재하지 않습니다' 로 거절한다(실기 2026-11-29 21315232129563299, 직접 재현).
# 이름(띄어쓰기 무시)이 같고 그 줄 주소에 수령지 열쇠(원창동 488 = 원석로 196)가 보이는 줄이 정확히 하나일 때만 고르고,
# 선택완료 뒤 주문서 배송지를 되읽어 돌려준다. 결제 버튼은 누르지 않는다.
_SELECT_LOTTEON_POIZON_JS = r"""
const tab = __TAB__
if (tab) { try { await tabs.switch(tab) } catch (e) {} }
const pe = t => String(t || '').split('\n').map(l => l.match(/^\[(\d+)\]\s+(\S+)(?:\s+"([^"]*)")?(?:\s+name=(\S+))?(?:\s+value="([^"]*)")?/)).filter(Boolean).map(m => ({ id: +m[1], role: m[2], text: m[3] || '', name: m[4] || '', value: m[5] }))
const NS = s => String(s || '').replace(/\s+/g, '')
const esc = s => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
const dlg = async () => String((await page.get({ selector: '[role=dialog]', interactive: true })).tree || '')
const radiosOf = t => pe(t).filter(e => e.role === 'radio' && /^(deliveryAddress|memberDeliveryRadio)$/.test(e.name))
let R = radiosOf(await dlg())
if (!R.length) {
  const ch = pe((await page.get({ query: '변경' })).tree).filter(e => e.role === 'button' && /^(배송지\s*)?변경$/.test(e.text.trim()))[0]
  if (!ch) return JSON.stringify({ ok: false, note: '배송지 변경 버튼 없음' })
  await page.click(ch.id)
  for (let i = 0; i < 8 && !R.length; i++) { await sleep(700); R = radiosOf(await dlg()) }
}
if (!R.length) return JSON.stringify({ ok: false, note: '배송지 목록 안 열림' })
const text = (String((await page.get({ selector: '[role=dialog]' })).tree).split('PAGE TEXT:')[1] || '').replace(/\s+/g, ' ')
const keys = __KEYS__.map(k => k.match(/^(.*?)(\d+(?:-\d+)?)$/)).filter(Boolean).map(m => new RegExp(esc(m[1]) + '\\s*' + esc(m[2]) + '(?![\\d-])'))
const want = __NAME__
const hits = []
for (const r of R) {
  if (NS(r.text).toUpperCase() !== want) continue
  const ms = [...text.matchAll(new RegExp('(?:^|\\s)' + esc(r.text) + '\\s+\\[(\\d{5})\\]\\s+(.*?)\\s+01\\d-[\\d*]{3,4}-[\\d*]{4}', 'g'))]
  if (ms.length !== 1) continue
  if (keys.some(k => k.test(ms[0][2]))) hits.push(r)
}
if (hits.length !== 1) return JSON.stringify({ ok: false, note: '주소록의 포이즌 수령지 줄 ' + hits.length + '개(1개일 때만 고른다)' })
const h = hits[0]
await page.click(h.id)
await sleep(600)
if (!radiosOf(await dlg()).some(e => e.id === h.id && e.value === 'on')) return JSON.stringify({ ok: false, note: '포이즌 수령지 줄 선택 안 됨' })
const done = pe((await page.get({ query: '선택완료' })).tree).concat(pe((await page.get({ query: '확인' })).tree)).filter(e => e.role === 'button' && /^(선택완료|확인)$/.test(e.text))[0]
if (!done) return JSON.stringify({ ok: false, note: '선택완료 버튼 없음' })
await page.click(done.id)
try { await page.waitFor('총 결제금액', 6000) } catch (e) { await sleep(1500) }
await sleep(1200)
const sheet = (String((await page.get({})).tree).split('PAGE TEXT:')[1] || '').replace(/\s+/g, ' ')
const m = sheet.match(/배송지\s+(?:배송지\s+)?(.{0,90}?)\s*변경/)
return JSON.stringify({ ok: !!m, name: h.text, zip: m ? ((m[1].match(/^\[(\d{5})\]/) || [])[1] || null) : null, address: m ? m[1].replace(/^\[\d{5}\]\s*/, '').replace(/01\d[-\d*]+.*/, '').trim() : null, note: m ? null : '주문서 배송지 못 읽음' })
"""
_PICK_LOTTEON_SLOT_JS = r"""
const tab = __TAB__
if (tab) { try { await tabs.switch(tab) } catch (e) {} }
const NSx = s => String(s || '').replace(/\s+/g, '').toUpperCase()
const pn = __NAMES__.map(NSx), pk = __KEYS__.map(NSx)
const dlg = async o => String((await page.get({ selector: '[role=dialog]', ...o })).tree || '')
const radiosOf = t => [...t.matchAll(/^\[(\d+)\]\s+radio\s+"([^"]*)"\s+name=(?:deliveryAddress|memberDeliveryRadio)/gm)].map(m => ({ id: +m[1], name: m[2] }))
let rad = radiosOf(await dlg({ interactive: true }))
if (!rad.length) {
  const tr = String((await page.get({ query: '변경' })).tree || '')
  const ch = tr.split('\n').map(l => l.match(/^\[(\d+)\]\s+button\s+"((?:배송지\s*)?변경)"/)).filter(Boolean)[0]
  if (!ch) return JSON.stringify({ ok: false, note: '배송지 변경 버튼 없음' })
  await page.click(+ch[1])
  for (let i = 0; i < 8 && !rad.length; i++) { await sleep(700); rad = radiosOf(await dlg({ interactive: true })) }
}
if (!rad.length) return JSON.stringify({ ok: false, note: '배송지 목록 안 열림' })
const T = ((await dlg({})).split('PAGE TEXT:')[1] || '').replace(/\s+/g, ' ')
let pos = 0, target = -1
const rows = []
rad.forEach((r, i) => {
  let a = T.indexOf(r.name + ' [', pos)
  if (a < 0) a = T.indexOf(r.name, pos)
  a = Math.max(a, 0)
  const m = T.slice(a + 1).match(/01\d-[\d*]{3,4}-[\d*]{4}/)
  const row = NSx(T.slice(a, m ? a + 1 + m.index : T.length))
  pos = a + 1
  const prot = pn.includes(NSx(r.name)) || pk.some(k => k && row.includes(k))
  rows.push(prot ? 'P' : 'F')
  if (!prot && target < 0) target = i
})
// 배송지 스크립트는 '수정' 버튼 순번(ed[target])으로 칸을 연다. 목록 맨 위 '선택된 배송지'(기본 배송지=사무실) 머리 칸에도
// 수정 버튼이 있어 라디오 순번과 한 칸 어긋난다 — 라디오 순번을 그대로 주면 칸 0 은 사무실 기본 배송지 수정 창을 열고
// (실기 2026-11-29 3485200516: 출입번호 검증에 막혀 저장 실패), 칸 6 은 그 앞 보호 줄을 덮어썼다(같은 날 20261129103198433).
// 고른 줄의 라디오 번호와 다음 라디오 번호 사이에 수정 버튼이 정확히 하나일 때만 그 버튼의 순번(edit)과 그 줄의 지금 이름(expect)을 준다
let edit = -1, expect = ''
if (target >= 0) {
  const eds = [...String((await page.get({ query: '수정' })).tree || '').matchAll(/^\[(\d+)\]\s+button\s+"수정"/gm)].map(m => +m[1]).sort((a, b) => a - b)
  const ids = rad.map(r => r.id).sort((a, b) => a - b)
  const rid = rad[target].id
  const nx = ids.find(x => x > rid)
  const mine = eds.filter(x => x > rid && (nx === undefined || x < nx))
  if (mine.length === 1) {
    edit = eds.indexOf(mine[0])
    if (!/^(기본)?배송지$/.test(rad[target].name)) expect = String(rad[target].name).replace(/\s+/g, '')
  }
}
return JSON.stringify({ ok: true, target, edit, expect, rows: rows.join(''), count: rad.length })
"""


# 레인 보기에서는 제 레인이 연 탭만 보인다 — 전부 닫으면 그 레인 탭만 닫힌다
_CLOSE_LANE_TABS_JS = (
    'for (const t of await tabs.list()) { try { await tabs.close(t.id) } catch (e) {} } return "ok"'
)


def prep_screen_mismatch(o: dict[str, object]) -> str | None:
    """주문서 정돈 결과가 화면과 어긋나면 그 사유. 화면 값(discount·points_box)이 없으면 대조하지 않는다.

    - 상품 쿠폰을 적용했다는데 쿠폰 버튼이 여전히 '쿠폰 사용'이거나, 보고한 쿠폰 합계가 화면 할인 금액보다 크다
    - 보유 적립금 5만원 이상인데 '보유 적립금 사용'이 0원(규칙: 최대 사용)
    """
    coupon = _as_float(o.get('coupon'))
    cart = o.get('cart_coupon')
    cart_v = _as_float(cart) if not isinstance(cart, str) else 0.0
    discount = o.get('discount')
    if coupon > 0 and o.get('coupon_button') == '쿠폰 사용':
        return (
            f'상품 쿠폰 {coupon:,.0f}원을 적용했다고 했지만 주문서 쿠폰 버튼이 "쿠폰 사용" 그대로다 — '
            '쿠폰 시트에서 쿠폰을 고른 뒤 "적용하기"(page.idOf 로 찾는다 — 전체 트리에 안 나올 수 있다)를 눌러 '
            '버튼이 "쿠폰 적용 중"으로 바뀌는 것을 확인하라'
        )
    if discount is not None and coupon + cart_v > _as_float(discount) + 100:
        return (
            f'보고한 쿠폰 합계 {coupon + cart_v:,.0f}원이 화면 할인 금액 {_as_float(discount):,.0f}원보다 크다 — '
            '쿠폰이 실제로 적용되지 않았다'
        )
    balance = _as_float(o.get('points_balance'))
    box = o.get('points_box')
    limit = _as_float(o.get('points_limit'))
    if box is not None and balance >= 50000 and limit > 0 and _as_float(box) <= 0:
        return (
            f'보유 적립금 {balance:,.0f}원(5만원 이상)인데 보유 적립금 사용이 0원이다 — "최대 사용"을 눌러 '
            f'한도({limit:,.0f}원)까지 써라'
        )
    return None


def own_snapshot_problem(snap: dict[str, object]) -> str | None:
    """교차 비교에서 이 사이트 스냅샷을 비교에 쓸 수 없는 사유(스크립트 오류·원가 0). 쓸 수 있으면 None."""
    if snap.get('error'):
        return f'{snap.get("error")}: {str(snap.get("note") or "")[:60]}'
    if _as_float(snap.get('cost')) <= 0:
        return f'원가 못 읽음({str(snap.get("note") or "")[:60]})'
    return None


# 주문서 총액(쿠폰·적립금 사용 반영)이 상품 화면 '나의 할인가'보다 이만큼 넘게 비싸면 쿠폰이 빠진 것으로 본다.
# 실기 2026-10-01 노스페이스 비니: 나의 할인가 27,590 인데 주문서 쿠폰 0원 37,440 으로 결제됐다(9/28~ 83건 의심)
COUPON_GAP_MIN_WON = 3000
COUPON_GAP_RATE = 0.05
# 견적 다시 확인은 덤이다 — 작업 시간이 이만큼 남지 않으면 건너뛰고 배송지·결제 단계에 시간을 남긴다
AUDIT_RESERVE_S = 7 * 60


# 계정마다 다른 건 쿠폰뿐이고 상품 화면 '나의 할인가'가 쿠폰을 반영한다(사용자 2026-11-03) — 계정 전부의 주문서를
# 만들면 주문 1건이 11분 걸렸다. 화면가가 싼 계정 하나만 주문서를 만들고, 계정 사유로 못 사면 다음 계정으로 잇는다.
# 쿠폰이 화면가에 안 잡혀 주문서가 비싼 경우는 coupon_gap 검사가 잡는다.
def quick_batches(ranked: list[str], scores: dict[str, float]) -> list[list[str]]:
    """빠른 비교 순위를 한 계정씩 나눈다(싼 순서대로)."""
    del scores
    return [[account] for account in ranked]


def coupon_gap(my_price: float | None, sheet_total: float) -> float:
    """주문서 총액이 나의 할인가보다 허용 폭을 넘게 비싸면 그 차액, 아니면 0."""
    if not my_price or my_price <= 0 or sheet_total <= 0:
        return 0.0
    gap = sheet_total - my_price
    return gap if gap > max(COUPON_GAP_MIN_WON, my_price * COUPON_GAP_RATE) else 0.0


# 사이트가 쿠폰 사용 자체를 막은 알림(ABC: 이미 최대 할인율인 상품)
_COUPON_BLOCKED_RE = re.compile(r'쿠폰\s*제한\s*할인율을\s*초과')


def _coupon_blocked(out: dict[str, object]) -> bool:
    dialogs = out.get(PAGE_DIALOGS_KEY)
    return isinstance(dialogs, list) and any(_COUPON_BLOCKED_RE.search(str(d)) for d in dialogs)


def _blocked_and_usual(
    account: str, q: dict[str, object], quotes: list[tuple[str, dict[str, object]]]
) -> bool:
    """쿠폰이 막힌 상품이고, 다른 계정과 옵션이 같고, 비교액이 튀지 않는다 — 다시 견적해도 같다."""
    if not q.get('coupon_blocked'):
        return False
    others = [o for acc, o in quotes if acc != account]
    low = min((_as_float(o.get('cost')) for o in others), default=0.0)
    return coupon_gap(low, _as_float(q.get('cost'))) == 0 and any(
        o.get('selected') == q.get('selected') for o in others
    )


def coupon_gap_failure(my_price: float | None, sheet_total: float, account: str) -> None:
    """나의 할인가보다 주문서가 크게 비싸면 결제하지 않고 사람에게 넘긴다(쿠폰 미적용 의심)."""
    if not my_price or my_price <= 0 or sheet_total <= 0:
        return
    gap = sheet_total - my_price
    if coupon_gap(my_price, sheet_total) > 0:
        raise AgentFailure(
            'needs_ai',
            f'{account}: 쿠폰 미적용 의심 — 상품 화면 나의 할인가 {my_price:,.0f}원인데 주문서 {sheet_total:,.0f}원'
            f'(차이 {gap:,.0f}원). 결제하지 않음',
            # MARGIN 으로 두면 자동 취소중이 된다 — 쿠폰 문제지 마진 문제가 아니다
            FailReason.UNKNOWN,
        )


def snapshot_login_required(out: dict[str, object]) -> bool:
    """스냅샷이 '이 계정 프로필은 로그인이 안 돼 있다'고 알렸는가."""
    return out.get('error') == 'login_required' or (
        out.get('error') == 'no_checkout' and '로그인' in str(out.get('note') or '')
    )


# 사이트가 이 계정의 구매 수량 한도를 알린 대화상자(실기 2026-09-27 무신사: 같은 가방을 7일에 3개 산 계정 —
# '최대 구매수량을 이미 구매하셨으므로 더 이상 구매하실 수 없습니다 … 구매가능일 : 2026-10-01'). 주문서가 안 열려
# selected 가 비어 '주문서 옵션 불일치(모름)' 으로 보였다
_PURCHASE_LIMIT_RE = re.compile(r'최대 ?구매 ?수량|구매 ?한도|더 이상 구매하실 수 없')
# 구매 수량 한도 실패 문구 머리 — 계정 사유(다른 계정은 살 수 있다)로 가른다
PURCHASE_LIMIT = '구매 수량 한도 초과'


def snapshot_purchase_limit(out: dict[str, object]) -> str | None:
    """스냅샷 중 사이트가 '이 계정은 구매 수량 한도에 걸렸다'고 알렸으면 그 요약, 아니면 None."""
    dialogs = out.get(PAGE_DIALOGS_KEY)
    for d in dialogs if isinstance(dialogs, list) else []:
        text = str(d)
        if not _PURCHASE_LIMIT_RE.search(text):
            continue
        rule = re.search(r'(\d+)\s*일\s*동안\s*최대\s*(\d+)\s*개', text)
        until = re.search(r'구매\s*가능일\s*[:：]\s*([\d.-]+)', text)
        parts = [
            f'{rule.group(1)}일 최대 {rule.group(2)}개' if rule else '',
            f'구매가능일 {until.group(1)}' if until else '',
        ]
        detail = ', '.join(p for p in parts if p)
        return f'{PURCHASE_LIMIT}({detail})' if detail else PURCHASE_LIMIT
    return None


# 확정 품절(모든 계정에서 선택지는 읽혔는데 주문 사이즈가 없다) 실패 문구 머리 — 감독자가 재시도하지 않는다
CONFIRMED_SOLD_OUT = '확정 품절'


# 품절 줄 끝에 붙은 값('[품절] L 43,600 품절' 의 43,600). 사이즈 숫자(270·095)는 쉼표가 없어 걸리지 않는다
_SOLD_OUT_PRICE_TAIL_RE = re.compile(r'(?<=\S)\s+\d{1,3}(?:,\d{3})+\s*원?\s*$')
# 코드와 글자 사이즈를 같이 적은 선택지('093(S)') — 괄호 안이 글자 사이즈다
_CODE_LETTER_OPTION_RE = re.compile(r'\d{2,3}\s*\(\s*([A-Za-z0-9]{1,4})\s*\)')


def sold_out_option_matches(options: list[str], wanted: str | None) -> list[str]:
    """선택지 중 '품절' 표시가 붙은 주문 옵션 항목(원문). 목록에 아예 없는 옵션은 품절 확증이 아니라 빈 목록이다.

    롯데온은 살 수 있는 줄을 '이름 값'·'이름'·'값' 세 조각으로 주지만 품절 줄은 '[품절] L 43,600 품절' 한 덩이로만 준다.
    값이 붙은 채로는 한 글자 사이즈(S·M·L)가 색과 같이 적힌 주문 옵션('블랙(Z1) / L')과 안 맞아, 품절 표시가 화면에
    떠 있는데도 '선택지에 없다(품절 미확인)'로 멈췄다(실기 2026-11-30 롯데온 다이나핏 3485440400 2915195818).
    값이 붙은 그대로 먼저 맞춰 보고(예전과 같다), 안 맞을 때만 끝의 값을 뗀 이름이 주문 옵션 조각 하나와 **똑같은**
    품절 줄을 찾는다 — 품절 확증은 자동 취소로 이어지니 '포함'으로 넓히지 않는다(270 주문에 품절 '27' 금지).
    """
    if not wanted:
        return []
    marked = {o: _SOLD_OUT_RE.sub('', o).strip() for o in options if _sold_out(o)}
    hits = set(matching_options(list(marked.values()), wanted))
    found = [o for o, bare in marked.items() if bare in hits]
    if found:
        return found
    pieces = {_norm(t) for t in re.split(r'[\s/]+', wanted.strip()) if _norm(t)}
    # '093(S)' 처럼 코드와 글자 사이즈를 같이 적은 줄은 괄호 안 글자가 사이즈다. 주문에 사이즈 숫자가 있으면 숫자가
    # 사이즈라 보지 않고, 여성용 'WS' 는 S 가 아니다(실기 2026-12-15 롯데온 21315238792883299 '블루 S' ↔ '093(S)' 품절)
    letters = set() if size_numbers(wanted) else real_size_letters(wanted)
    same: dict[str, str] = {}
    for o, bare in marked.items():
        name = _SOLD_OUT_PRICE_TAIL_RE.sub('', bare).strip()
        coded = _CODE_LETTER_OPTION_RE.fullmatch(name)
        if coded and len(letters) == 1 and size_letters(coded.group(1)) == letters:
            same[o] = next(iter(letters))
            continue
        # 값이 붙어 있던 줄만 본다 — 값 없는 줄은 위에서 이미 맞춰 봤다
        if name and name != bare and _norm(name) in pieces and not color_code_conflict(wanted, name):
            same[o] = _norm(name)
    # 서로 다른 조각에 걸린 품절 줄이 섞이면(색 줄과 사이즈 줄) 어느 것이 주문 옵션인지 모른다 — 확증이 아니다
    return list(same) if len(set(same.values())) == 1 else []


def sold_out_option_listed(options: list[str], wanted: str | None) -> bool:
    """주문 옵션이 선택지에 '품절' 표시로 떠 있는가 — 스크립트가 목록을 제대로 읽었고 그 옵션만 품절이라는 확증."""
    return bool(sold_out_option_matches(options, wanted))


def margin_won_of(order: OrderRef, cost: float) -> float | None:
    """원 단위 마진 = SAMBA 정산금 − 원가(배송비 포함). 정산금을 모르면 판매가로 근사. 둘 다 모르거나 원가 0 이면 None.

    마진율(_margin)과 같은 기준이다 — 정산금이 있으면 판매처 수수료를 뺀 실제 남는 돈이다.
    """
    if cost <= 0:
        return None
    base = order.revenue if order.revenue > 0 else order.sale_price
    if base <= 0:
        return None
    return float(round(base - cost))


def margin_pct_rounded(raw: float) -> float:
    """마진율을 소수 첫째 자리로 줄인다. 단 0 이 아닌 값이 0.0 으로 줄면 부호가 사라진다 —
    (실기 2026-09-30: 정산금이 원가보다 109원 많은 +0.04% 가 0.0 이 되어 '0% 초과' 검사에 걸려 취소됐다) 그때는 더 자세히 둔다."""
    r = round(raw, 1)
    return round(raw, 4) if r == 0 and raw != 0 else r


def order_qty_problem(want: int, snap: dict[str, object]) -> str | None:
    """주문서가 열린 스냅샷의 수량이 주문 수량과 다르면 그 사유, 같거나 주문서가 없으면 None.

    실기 2026-09-30: 스크립트가 수량을 무시해 2개 주문에 1개만 결제했다. 수량 2개 이상은 주문서 수량(qty)을
    읽어 온 경우에만 산다 — 1개 주문은 스크립트 기본이 1개라 그대로 둔다.
    """
    if want <= 1 or not (snap.get('order_tab') or snap.get('cost')):
        return None
    try:
        got = int(str(snap.get('qty') or 0))
    except ValueError:
        got = 0
    if got == want:
        return None
    return f'주문서 수량 {got or "확인 안 됨"}개 ≠ 주문 수량 {want}개 — 결제하지 않는다'


# 색 이름(주문 옵션·상품명에 쓰이는 표기). 영문은 낱말 단위로, 한글은 포함으로 찾는다
_COLOR_WORDS_EN = frozenset(
    {
        'black', 'blk', 'bk', 'white', 'wht', 'wh', 'navy', 'nvy', 'grey', 'gray', 'gry', 'beige', 'brown',
        'red', 'blue', 'green', 'pink', 'yellow', 'khaki', 'ivory', 'cream', 'purple', 'orange', 'silver',
        'gold', 'charcoal', 'mint',
    }
)  # fmt: skip
_COLOR_WORDS_KO = frozenset(
    {
        '블랙', '검정', '화이트', '흰색', '네이비', '그레이', '회색', '베이지', '브라운', '레드', '블루', '그린',
        '핑크', '옐로우', '카키', '아이보리', '크림', '퍼플', '오렌지', '실버', '골드', '차콜', '민트', '마린',
    }
)  # fmt: skip
_COLOR_WORDS = _COLOR_WORDS_EN | _COLOR_WORDS_KO


# 같은 색의 다른 표기 — 주문 옵션 'BLACK' 과 상품명 'NE3CS11A_BLK' 는 같은 색이다(실기 2026-10-02 롯데온 선캡)
_COLOR_GROUPS: tuple[frozenset[str], ...] = (
    frozenset({'black', 'blk', 'bk', '블랙', '검정'}),
    frozenset({'white', 'wht', 'wh', '화이트', '흰색'}),
    frozenset({'navy', 'nvy', '네이비', '마린'}),
    frozenset({'grey', 'gray', 'gry', '그레이', '회색'}),
    frozenset({'beige', '베이지'}),
    frozenset({'brown', '브라운'}),
    frozenset({'red', '레드'}),
    frozenset({'blue', '블루'}),
    frozenset({'green', '그린'}),
    frozenset({'pink', '핑크'}),
    frozenset({'yellow', '옐로우'}),
    frozenset({'khaki', '카키'}),
    frozenset({'ivory', '아이보리'}),
    frozenset({'cream', '크림'}),
    frozenset({'purple', '퍼플'}),
    frozenset({'orange', '오렌지'}),
    frozenset({'silver', '실버'}),
    frozenset({'gold', '골드'}),
    frozenset({'charcoal', '차콜'}),
    frozenset({'mint', '민트'}),
)


def _same_colors(option_colors: list[str], name_colors: set[str]) -> bool:
    """주문 옵션의 색 낱말이 모두 상품명에 적힌 색과 같은 색(표기만 다름)인가."""
    if not option_colors or not name_colors:
        return False
    for color in option_colors:
        group = next((g for g in _COLOR_GROUPS if color in g), None)
        if group is None or not (group & name_colors):
            return False
    return True


def _name_colors(name: str) -> set[str]:
    """상품명에 적힌 색 이름들(소문자 상품명 기준)."""
    words = set(re.split(r'[^a-z]+', name))
    return (words & _COLOR_WORDS_EN) | {k for k in _COLOR_WORDS_KO if k in name}


def single_item_ok(option: str | None, snap: dict[str, object]) -> bool:
    """선택란 없는 단일 상품으로 봐도 되는가 — 주문서가 열렸고(원가 있음) 주문 옵션이 프리사이즈이며,
    색상 등 나머지 글자가 있으면 그중 하나가 상품명에 있다."""
    if not snap.get('order_tab') or _as_float(snap.get('cost')) <= 0:
        return False
    if not option:
        # 주문에 옵션이 없고(선글라스 등) 선택란도 없는데 주문서가 열렸다 — 옵션을 고르지 않고 주문서까지 갔으니
        # 변형이 하나뿐인 상품이다(실기 2026-10-16 SSG 나이키 선글라스 2444)
        return True
    if not _is_free_size(option):
        return False
    name = str(snap.get('product_name') or '').lower()
    rest = [
        t for t in re.split(r'[\s()/·,\[\]]+', option.lower()) if t and t not in _FREE_SIZE_TOKENS
    ]
    if not rest or any(t in name for t in rest):
        return True
    # 상품명에 색 글자가 아예 없는 단일 상품(실기 2026-10-01 롯데온 라코스테 쇼퍼백 '블랙 FREE' — 이름은 품번뿐):
    # 선택란이 없으면 변형이 하나뿐이라 색을 잘못 고를 수 없다. 이름에 **다른 색**이 적혀 있을 때만 막는다
    if not all(t in _COLOR_WORDS for t in rest):
        return False
    named = _name_colors(name)
    # 이름에 색이 적혀 있어도 주문 색과 같은 색의 다른 표기(BLACK ↔ BLK)면 같은 상품이다
    return not named or _same_colors(rest, named)


# SSG 장바구니 — 바로구매 전에 한 번 열어 기본 배송지를 불러오게 한다(_warm_ssg_cart)
SSG_CART_URL = 'https://pay.ssg.com/cart/dmsShpp.ssg'


# 롯데온 선물하기가 막힌 지역 — '선물하기 주문은 제주/도서산간 지역은 배송이 불가'(실기 2026-09-30)
_GIFT_BLOCKED_RE = re.compile(r'^\s*(제주|울릉|옹진군)|울릉군|옹진군|신안군|백령|연평')


# 롯데온이 '선물 보내기 불가한 지역입니다' 라고 거절한 곳 — 실제로 눌러 보고 알게 된 지역을 파일에 쌓는다
# (실기 2026-10-07 경북 문경시 동로면: 제주·도서가 아닌 산간 읍면도 막힌다. 막힌 주소를 선물 주문서에서
# 신규 입력으로 되풀이해 같은 이름의 배송지만 늘었다)
GIFT_BLOCKED_FILE = Path(__file__).resolve().parents[3] / 'gift_blocked_regions.json'
_REGION_KEY = re.compile(r'([가-힣]+(?:시|군)\s+[가-힣]+(?:읍|면))')
_REGION_CITY = re.compile(r'([가-힣]+(?:시|군|구))')


def _learned_gift_blocked() -> list[str]:
    try:
        data = json.loads(GIFT_BLOCKED_FILE.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return []
    return [str(x) for x in data if isinstance(x, str) and x]


def region_key(address: str) -> str | None:
    """주소에서 선물 불가를 기억할 지역 키('문경시 동로면'). 읍면이 없으면 시군구까지. 못 뽑으면 None."""
    text = re.sub(r'\s+', ' ', address or '').strip()
    found = _REGION_KEY.search(text) or _REGION_CITY.search(text)
    return re.sub(r'\s+', ' ', found.group(1)) if found else None


def learn_gift_blocked(address: str) -> str | None:
    """선물 불가로 거절된 주소의 지역을 파일에 남긴다. 남긴 키(이미 있으면 그대로)를 돌려준다."""
    key = region_key(address)
    if not key:
        return None
    known = _learned_gift_blocked()
    if key not in known:
        known.append(key)
        try:
            GIFT_BLOCKED_FILE.write_text(
                json.dumps(known, ensure_ascii=False, indent=2), encoding='utf-8'
            )
        except OSError:
            return None
    return key


# 롯데온 판매자(롯데백화점 입점)가 직배로도 못 보내는 지역 — 주문서에서 받는 곳을 골라도 '계속하기'가 안 넘어가는 곳.
# 선물·직배 모두 막혀 롯데온으로는 살 수 없다(실기 2026-10-07 경북 문경시 동로면: 성남 주소로 바꾸면 넘어간다)
UNDELIVERABLE_FILE = Path(__file__).resolve().parents[3] / 'lotteon_undeliverable_regions.json'


def _read_regions(path: Path) -> list[str]:
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return []
    return [str(x) for x in data if isinstance(x, str) and x]


def learn_undeliverable(address: str) -> str | None:
    key = region_key(address)
    if not key:
        return None
    known = _read_regions(UNDELIVERABLE_FILE)
    if key not in known:
        known.append(key)
        try:
            UNDELIVERABLE_FILE.write_text(
                json.dumps(known, ensure_ascii=False, indent=2), encoding='utf-8'
            )
        except OSError:
            return None
    return key


def lotteon_undeliverable(address: str) -> bool:
    squeezed = re.sub(r'\s+', '', address or '')
    return any(k.replace(' ', '') in squeezed for k in _read_regions(UNDELIVERABLE_FILE))


def gift_blocked_address(address: str) -> bool:
    """선물하기로 보낼 수 없는 주소(제주·주요 도서산간 + 롯데온이 거절해 학습한 지역)인가."""
    if _GIFT_BLOCKED_RE.search(address or ''):
        return True
    squeezed = re.sub(r'\s+', '', address or '')
    return any(k.replace(' ', '') in squeezed for k in _learned_gift_blocked())


# 계정 견적 건너뜀 사유 중 확정 품절 표시(_quote 가 붙인다)
SOLD_OUT_LISTED_SKIP = '주문 옵션 품절 표시'


# 계정 견적 건너뜀 사유 중 상품 전체 품절 표시(_quote 가 붙인다)
SOLD_OUT_PRODUCT_SKIP = '상품 전체 품절 표시'


def snapshot_sold_out(out: dict[str, object]) -> bool:
    """스냅샷이 '상품 전체가 품절(SOLD OUT)'이라고 알렸는가 — sold_out 이 정확히 True 이고 선택지가 하나도 없을 때만.

    패션플러스는 품절 옵션이 목록에서 빠지고 상품에 SOLD OUT 표시만 남는다(2026-09-27). 선택지가 하나라도
    읽혔으면 이 확증으로 보지 않는다(주문 옵션만 없을 수 있다 — 그건 옵션 대조가 가른다).
    """
    return out.get('sold_out') is True and not out.get('options')


def snapshot_sale_scheduled(out: dict[str, object]) -> bool:
    """구매 버튼 대신 판매 시작 예정 버튼만 읽힌 상태다. 품절로 확정하지 않는다."""
    return (
        isinstance(out.get('sale_scheduled'), str)
        and '판매예정' in str(out['sale_scheduled'])
        and not out.get('options')
        and not out.get('selected')
        and not _as_float(out.get('cost'))
    )


# 롯데온 상품 페이지의 수량 칸이 '최소 1개, 최대 N개' 로 한 번에 살 수 있는 수를 막는다. 주문 수량이 N 보다 크면
# 스크립트가 수량 증가를 누르다 "최대 구매 수량은 N개 입니다." 덮개에 막혀 75초 시간 초과로 끝났다
# (실기 2026-12-15 20261215104283979:003 노스페이스 4개 — 한도 3개). 스크립트가 이 표시를 돌려주고 멈춘다
QTY_OVER_MAX_NOTE = 'qty over max'


def snapshot_qty_over_max(out: dict[str, object]) -> int | None:
    """스냅샷이 '주문 수량이 사이트의 1회 최대 구매 수량보다 크다'고 멈췄으면 그 최대 수량, 아니면 None."""
    if not str(out.get('note') or '').startswith(QTY_OVER_MAX_NOTE):
        return None
    try:
        return int(str(out.get('max_qty')))
    except ValueError:
        return 0


def is_confirmed_sold_out_skip(skip: str) -> bool:
    """계정 견적 건너뜀 사유가 '주문 옵션이 품절 표시로 떠 있다'·'상품 전체 품절 표시'인가."""
    return SOLD_OUT_LISTED_SKIP in skip or SOLD_OUT_PRODUCT_SKIP in skip


# 계정 견적 건너뜀 사유 중 '이 계정은 허용 결제수단의 결제 항목이 없다'(_quote 가 붙인다) — 계정 사유
UNPAYABLE_SKIP = '결제 가능한 수단 없음'

# 계정 견적 건너뜀 사유 중 '이 계정의 주문서를 못 읽었다'(_quote 가 붙인다) — 다음 계정은 열릴 수 있다(계정 사유)
ORDER_FORM_UNREADABLE_SKIP = '주문서 옵션 못 읽음'


def purchase_limit_suspected(snap: dict[str, object]) -> bool:
    """옵션 칸이 없는 상품에서 '구매하기'가 주문서로 안 넘어가고 구매 한도 안내만 있는가(무신사).

    선택지·원가·주문서 옵션이 모두 비었고 스냅샷이 '1인당 최대 N개' 안내(lim)를 봤을 때만 참이다.
    """
    return bool(
        snap.get('lim')
        and not snap.get('options')
        and not snap.get('selected')
        and not _as_float(snap.get('cost'))
    )


def is_account_failure(e: AgentFailure) -> bool:
    """계정 견적 실패가 그 계정만의 사유인가(구매 수량 한도·로그인 안 됨/실패·다른 계정 로그인·결제 항목 없음).

    그러면 같은 상품을 다른 계정으로는 살 수 있다 — 다음 계정으로 잇는다.
    """
    # 쿠폰이 이 계정 주문서에만 안 붙은 것도 계정 사유다 — 한 계정만 견적하게 된 뒤로 다음 계정으로 잇지 않고
    # 멈췄다(2026-11-03 4080)
    return (
        PURCHASE_LIMIT in e.reason
        or '쿠폰 미적용 의심' in e.reason
        or e.fail_reason
        in (
            FailReason.PERMISSION_DENIED,
            FailReason.CARD_MISSING,
        )
    )


def shipping_not_listed(out: dict[str, object]) -> bool:
    """기존 배송지 선택 스크립트가 '목록에 없다'고 답했는가 — 스크립트 고장이 아니라 처음 보내는 배송지다."""
    note = str(out.get('note') or '')
    return not out.get('ok') and '목록에' in note and '없음' in note


def snapshot_problem(
    option: str | None, selected_ok: Callable[[str], bool] | None = None
) -> Callable[[dict[str, object]], str | None]:
    """상품 스냅샷 검증: 원가를 읽었고 주문 옵션과 맞는 선택지가 있고, 주문서에 실제로 담긴 옵션(selected)이
    주문 옵션과 같아야 통과. 중복 구매 흔적은 그대로 통과.

    실기: 선택지 목록에는 110 이 있었는데 이름이 한 칸 밀려 주문서엔 105 가 담겼다(무신사 데상트) — 목록만 보면 못 잡는다.
    """

    def check(out: dict[str, object]) -> str | None:
        if out.get('already_ordered') or out.get('existing_order_no'):
            return None
        # 로그인 안 된 계정 — 스크립트 잘못이 아니다(고치게 두면 다른 세션으로 넘어가 견적한다). 호출부가 그 계정을 뺀다
        if snapshot_login_required(out):
            return None
        # 사이트가 구매 수량 한도를 알렸다 — 이 계정은 못 산다. 스크립트 잘못이 아니니 고치지 않는다
        if snapshot_purchase_limit(out):
            return None
        # 지정 몰(SSG 신세계몰)이 아닌 상품 — 스크립트가 규칙대로 멈췄다. 호출부가 그 몰의 같은 상품을 찾는다.
        # 봇 차단도 스크립트 잘못이 아니다 — 호출부가 사람에게 넘긴다
        if out.get('error') in (NOT_MALL_ERROR, BLOCKED_ERROR, WIZARD_ERROR):
            return None
        # 다나와 진입 실패(제휴 없음·링크 없음·다른 상품) — 고칠 스크립트가 아니다. 호출부가 사람에게 넘긴다
        if out.get('error') in ENTRY_ERRORS:
            return None
        # 주문 옵션이 '품절' 표시로 떠 있다 = 품절이다. 사이즈를 못 골라 selected·원가가 비는 게 당연하다 —
        # 스크립트 잘못이 아니니 고치지 않는다(실기 2026-09-26: 품절 주문마다 계정 4개가 AI 수리를 돌아 1건에 10~20분)
        if option and sold_out_option_listed([str(o) for o in (out.get('options') or [])], option):  # type: ignore[union-attr]
            return None
        # 상품 전체 품절(SOLD OUT, 선택지 0개) — 고칠 스크립트가 없다. 호출부가 확정 품절로 끝낸다
        if snapshot_sold_out(out):
            return None
        if snapshot_sale_scheduled(out):
            return None
        # 주문 수량이 1회 최대 구매 수량보다 크다 — 스크립트 잘못이 아니니 고치지 않는다(호출부가 끝낸다)
        if snapshot_qty_over_max(out) is not None:
            return None
        if option:
            sel = str(out.get('selected') or '').strip()
            if not sel:
                return (
                    '주문서에 실제로 담긴 옵션(selected)을 돌려주지 않았다 — 주문서의 상품 옵션 글자를 읽어 '
                    'selected 로 돌려줘라'
                )
            if selected_ok is not None and not selected_ok(sel):
                return f'주문서에 담긴 옵션 "{sel}" 이 주문 옵션 "{option}" 과 다르다 — 옵션을 잘못 골랐다'

        options = [str(o) for o in (out.get('options') or [])]  # type: ignore[union-attr]
        # 표기만 다른 옵션(7 1/8 ↔ 718(56.8cm))은 하네스가 AI 로 맞춘다 — 스크립트 수리 대상이 아니다
        if (
            option
            and not matching_options(options, option)
            and not numeric_overlap_options(options, option)
        ):
            return f'주문 옵션 "{option}" 과 맞는 선택지가 없다(읽은 선택지 {options[:8]}, note={out.get("note")})'
        if _as_float(out.get('cost')) <= 0:
            return f'원가(cost)를 못 읽음(note={out.get("note")})'
        if not out.get('methods'):
            # 결제수단을 안 읽으면 '허용 수단 없음'으로 멈춘다(실기: 29CM 주문서엔 무신사머니·무신사페이가 있는데 [] 로 읽음)
            return (
                '주문서의 결제수단 목록(methods)을 돌려주지 않았다 — 주문서 결제수단 영역에서 '
                '무신사머니·무신사페이·토스페이·카카오페이·페이코 등 보이는 이름을 methods 로 돌려줘라'
            )
        return None

    return check


def probe_snapshot_problem(
    option: str | None, base: Callable[[dict[str, object]], str | None]
) -> Callable[[dict[str, object]], str | None]:
    """후보 시험(신세계몰 같은 상품 후보·진입 경로) 스냅샷 검사. 선택지는 읽었는데 주문 옵션이 없으면 통과시킨다 —
    그 후보에 없는 옵션일 뿐 스크립트 잘못이 아니다(고치게 두면 후보마다 AI 수리가 돈다). 나머지는 base 그대로.
    """

    def check(out: dict[str, object]) -> str | None:
        options = [str(o) for o in (out.get('options') or [])]  # type: ignore[union-attr]
        if (
            option
            and options
            and not matching_options(options, option)
            and not numeric_overlap_options(options, option)
        ):
            return None
        return base(out)

    return check


def parse_account_labels(raw: str) -> tuple[list[str], bool]:
    """앱 list_accounts 결과 → (계정 라벨 목록, 금고 잠김 여부).

    앱은 풀린 금고면 계정 배열을, 잠겼으면 {"vaultLocked": true, "accounts": [...]} 를,
    그 밖(호스트 모름·금고 미설정)은 {"accounts": [], "note": ...} 나 안내 문자열을 준다
    (src/main/agent/tools.ts list_accounts). 라벨은 우리 사이트에서 로그인 아이디와 같다.
    """
    body, _ = split_page_dialogs(raw)
    try:
        parsed = json.loads(body)
    except ValueError:
        return [], False
    locked = False
    items: object = parsed
    if isinstance(parsed, dict):
        locked = bool(parsed.get('vaultLocked'))
        items = parsed.get('accounts') or []
    labels: list[str] = []
    if isinstance(items, list):
        for item in items:
            label = str(item.get('label') or '').strip() if isinstance(item, dict) else ''
            if label and label not in labels:
                labels.append(label)
    return labels, locked


# 로그인 확인은 소싱처 첫 페이지(sources.yaml 의 home)에서 시작한다. 앱의 login 도구는 폼이 없으면
# 이미 로그인됐는지 보고, 아니면 알려진 로그인 URL(shared/site-rules)로 스스로 옮겨 간다 —
# 여기서 로그인 URL 을 알 필요가 없다
# 앱 login 도구의 결과 문자열 머리(src/main/agent/tools.ts)
ALREADY_SIGNED_IN = 'already signed in'
LOGIN_SUBMITTED = 'submitted'
# 페이지 이동·로그인 제출 뒤 화면이 안정되길 기다리는 시간
_LOGIN_SETTLE_MS = 2500
# 롯데온 로그인 상태가 불명이면 기다렸다 다시 보는 횟수·간격(실기 2026-12-16 765388169953303)
_LOTTEON_STATE_TRIES = 3
_LOTTEON_STATE_RETRY_WAIT_MS = 4000
# 앱이 바빠 탭이 덜 떴을 때 login 도구가 돌려주는 일시 오류 — 다시 열어 재시도한다.
# 뒤 두 개는 사이트 JS 가 첫 호출 도중 페이지를 옮길 때(패션플러스 비밀번호 변경 안내로의 리다이렉트, 실기 2026-12-09)
# 앱이 돌려주는 응답 — 결과 대신 'ok: page navigated' 를 받아 스키마 검증이 깨진다. 덜 떴다고 보고 다시 본다
_LOGIN_BUSY_WORDS = (
    'host unknown',
    'page did not respond',
    'unexpected page result for __samba.findLoginFields()',
    'page navigated',
)
# '비밀번호 변경 안내' 화면의 주소 경로 — 이 화면의 '현재 비밀번호' 칸을 로그인 칸으로 오인해 키마스터 비밀번호를 넣고
# 제출하는 사고를 막으려 login 을 부르기 전에 본다(패션플러스 /auth/update-password, 실기 2026-12-09)
_PASSWORD_CHANGE_PATH_RE = re.compile(
    r'(?:update|change|modify)[-_]?(?:password|passwd|pwd|pw)(?![a-z])|'
    r'(?:password|passwd|pwd)[-_/]?(?:change|update|modify)',
    re.IGNORECASE,
)
# 패션플러스만 '다음에 변경'(1개월간 안내 건너뛰기)을 눌러 넘긴다. '변경하기'는 누르지 않는다
_FASHIONPLUS_NOTICE_PATH_RE = re.compile(r'/auth/update-password(?:[/]|$)', re.IGNORECASE)
_FASHIONPLUS_HOST_RE = re.compile(r'(?:[a-z0-9-]+\.)*fashionplus\.co\.kr', re.IGNORECASE)
# 안내 화면에서 '다음에 변경'을 누른 뒤 화면이 넘어가길 기다리는 시간(ms)과 횟수
_NOTICE_SKIP_WAIT_MS = 1500
_NOTICE_SKIP_CHECKS = 3
# 패션플러스는 페이지가 뜬 1~2초 뒤 JS 로 안내 화면으로 넘기므로, 홈에 머무는 것으로 보여도 한 번 더 본다(ms)
_NOTICE_LATE_REDIRECT_MS = 1000
# 앱 로그인 도구가 로그인 상태도 입력칸도 못 찾았을 때의 응답 머리
LOGIN_FIELDS_NOT_FOUND = 'fields not found'

# 소싱처 웹방화벽이 접속을 막았을 때의 화면 문구. 앱 login 은 입력칸이 없으니 'fields not found' 라고만 한다
# (실기 2026-12-17 a-rt.com: 6계정 × 3번씩 다시 열고 '로그인 실패' 로 남겼다 — 계정이 아니라 접속이 막힌 것)
_SITE_BLOCK_MARKS = ('Web firewall security policies have been blocked',)
# 차단을 본 소싱처는 이 시간 동안 다시 두드리지 않는다(지나면 한 번 다시 확인한다)
_SITE_BLOCKED_COOLDOWN_S = 300.0
# 소싱처 키 → 차단을 본 시각(time.monotonic). 동시 비교 사본·다음 작업이 함께 본다
_SITE_BLOCKED: dict[str, float] = {}


class SiteBlocked(AgentFailure):
    """소싱처가 이 PC 의 접속을 막았다 — 계정과 무관하니 다른 계정으로 잇지 않는다. 우회하지 않는다."""

    def __init__(self, account: str) -> None:
        super().__init__(
            'needs_ai',
            f'소싱처 웹방화벽 차단({account}): 사이트가 이 PC 의 브라우저 접속을 막았다(로그인·계정 문제 아님) — '
            '다른 계정도 같아 중단, 차단이 풀린 뒤 다시 큐에 넣는다',
            FailReason.PERMISSION_DENIED,
        )
# 앱 로그인 도구가 평문(http) 페이지라 비밀번호를 채우지 않겠다고 거절할 때의 문구(앱 tools.ts INSECURE_PAGE).
# 이 거절은 앱이 맞다 — 하네스는 https 홈을 다시 열어 볼 뿐, 평문 페이지에서 로그인하게 만들지 않는다
LOGIN_INSECURE_PAGE = 'insecure page'
# 롯데온 키마스터 로그인(로그아웃이 확실할 때 한 번)을 부를 수 있는 탭 주소·호스트
_LOTTEON_TRUSTED_URL = re.compile(r'https://www\.lotteon\.com(?:[/?#]|$)', re.IGNORECASE)
_LOTTEON_TRUSTED_HOST = re.compile(r'(?:[a-z0-9-]+\.)*lotteon\.com', re.IGNORECASE)
# 앱 login 도구의 단계 기록 — '로그인: <호스트> (<키마스터 라벨>)'(src/main/agent/tools.ts)
_LOGIN_STEP_RE = re.compile(r'로그인: (\S+) \((.+)\)')
# 로그인 제출 결과·사이트 알림에서 잠김·추가 인증·비밀번호 불일치를 알리는 말 — 보이면 다시 시도하지 않는다
_LOTTEON_LOGIN_BLOCK_RE = re.compile(
    r'WRONG_PASSWORD|잠금|잠겼|잠김|locked|보호\s*조치|휴면|일시\s*정지|이용\s*제한|'
    r'본인\s*인증|추가\s*인증|2단계|2FA|OTP|인증\s*번호|일치하지\s*않|비밀번호[^.\n]{0,12}(틀|잘못|오류|확인)|'
    r'needs_user|captcha|캡차|handoff',
    re.IGNORECASE,
)
# 같은 소싱처에서 다른 계정으로 로그인을 이어 갈 때의 최소 간격(초). 연달아 바꾸면 사이트가 차단한다(실기: SSG)
_ACCOUNT_SWITCH_GAP_S = 60.0


# 주문의 배송지를 앱에서 실행 시점에 읽어오는 전역 스크립트(소싱처 무관 — 주문 관리 쪽 데이터)
SHIPPING_SCRIPT = 'samba_order_shipping'

# 되읽어 대조하는 배송지 필드 — 전부 개인정보라 어디에도 원문을 남기지 않는다.
# 전화는 하네스가 아예 다루지 않는다(앱이 키마스터 신원정보로 채운다)
SHIPPING_FIELDS = ('name', 'address')

# 배송지 스크립트에 넘기는 키. phone 키는 어떤 출처에서 와도 넣지 않는다 — 고객 전화번호는
# 어디에도 입력하지 않는다(사용자 결정 2026-09-23)
SHIPPING_ARG_FIELDS = ('name', 'address', 'address_detail', 'postal_code')

# 배송 연락처 — 앱 fill_secret 이 키마스터 신원정보의 이 필드로 전화 칸을 채운다
PHONE_SECRET_ITEM = 'identity'
# 기존 배송지 선택이 프레임 시간 초과로 실패했을 때 다시 고르기 전 기다리는 시간(ms)
SELECT_SHIPPING_RETRY_MS = 3000
SSG_AFTER_SELECT_WAIT_MS = 6000
PHONE_SECRET_FIELD = 'identity.phone'
# 앱 fill_secret 이 아는 전화 형식(src/main/agent/tools.ts FILL_FORMATS)
PHONE_FILL_FORMATS = ('phone-first', 'phone-mid', 'phone-last', 'phone-rest', 'digits')

# 까대기 주문서에서 기본 배송지가 채워졌는지 get_page 로 볼 때 쓰는 표시.
# 수령인 라벨이 있고 '배송지 없음' 류 문구가 없으면 채워진 것으로 본다
RECIPIENT_MARKERS = ('받는 분', '받는분', '받으시는 분', '수령인', '수취인')
EMPTY_SHIPPING_MARKERS = (
    '배송지를 입력',
    '배송지를 등록',
    '배송지를 추가',
    '등록된 배송지가 없',
    '배송지가 없습니다',
)

# dry_run 이면 구매 에이전트가 절대 부르지 않는 부수효과 도구(허용 목록에 있어도 막는다).
# save_script 는 뺐다 — 결제 없는 검증 실행에서 AI 가 고친 스크립트도 남아야 검증이 쌓인다(사용자 2026-09-24 전면 재검증)
DRY_RUN_BLOCKED_TOOLS = frozenset(
    {
        'update_playbook',
        'remember_site',
        'phone_approve_payment',
        'phone_tap',
        'phone_type',
        'phone_key',
        'phone_swipe',
    }
)


class GiftBlockedRegion(AgentFailure):
    """롯데온이 이 받는 곳을 '선물 보내기 불가'로 거절했다 — 지역을 기억했으니 직배 주문서로 한 번 더 산다."""


class SsgGiftUnavailable(GiftBlockedRegion):
    """SSG 상품 화면에 '선물' 버튼이 없다 — 상품을 기억했으니 직배 주문서로 한 번 더 산다."""


# 선물 버튼이 없는 SSG 상품(itemId) 기억 — 선물하기가 안 되는 상품은 직배로 산다
# (실기 2026-12-08 20261207046804: 신세계몰 나이키 블레이저 롬 FQ9065-100 은 옵션을 골라도 '장바구니·바로구매'만 있다)
SSG_NO_GIFT_FILE = Path(__file__).resolve().parents[3] / 'ssg_no_gift_items.json'


def ssg_item_id(url: str | None) -> str | None:
    m = re.search(r'[?&]itemId=(\d+)', str(url or ''))
    return m.group(1) if m else None


def _read_ssg_no_gift() -> list[str]:
    try:
        data = json.loads(SSG_NO_GIFT_FILE.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return []
    return [str(x) for x in data if isinstance(x, str) and x]


def learn_ssg_no_gift(url: str | None) -> str | None:
    key = ssg_item_id(url)
    if not key:
        return None
    known = _read_ssg_no_gift()
    if key not in known:
        known.append(key)
        try:
            SSG_NO_GIFT_FILE.write_text(json.dumps(known, ensure_ascii=False, indent=2), encoding='utf-8')
        except OSError:
            return None
    return key


def ssg_no_gift(*urls: str | None) -> bool:
    known = set(_read_ssg_no_gift())
    return any(k in known for k in (ssg_item_id(u) for u in urls) if k)


class BuyerAgent(AgentBase):
    """등록부의 buyer.* 한 행에 대응한다."""

    _dry_run: bool = True
    # 배송지 공급자(삼바웨이브 상세). 없으면 스냅샷·전용 스크립트로 받는다
    _shipping_fn: 'ShippingFn | None' = None
    office_shipping_blocked: bool = False
    # 계정 비교 상한(SAMBA_COMPARE_ACCOUNTS_MAX). 배선은 factory 가 한다
    compare_accounts_max: int = 3
    # 결제에 쓸 수 있는 결제 제공자(SAMBA_ALLOWED_PAY_PROVIDERS). None 이면 키마스터에 있는 것 전부
    allowed_pay_providers: set[str] | None = None
    # 같은 상품을 같이 비교할 다른 소싱처의 구매 에이전트(무신사 ↔ 29CM). factory 가 잇는다
    sibling: 'BuyerAgent | None' = None
    # 품절일 때만 같은 상품을 찾아 볼 대체 소싱처(sources.yaml fallback_with)
    fallbacks: 'list[BuyerAgent]' = []
    # 계정 비교를 레인으로 동시에 돌린다(앱이 레인을 알 때만 main 이 켠다)
    parallel_accounts: bool = False
    # (계정, 시각) — 같은 사이트에서 마지막으로 로그인한 계정
    _last_login: tuple[str, float] | None = None
    _order_type_noted: tuple[str, str] | None = None
    # 주문번호 → 받는 곳이 라자다 배대지인가(삼바웨이브 배송지를 한 번만 본다)
    _forwarder_seen: dict[str, bool] | None = None
    # 주문번호 → 받는 곳이 해외 주소인가(eBay 손님 — 삼바웨이브 배송지를 한 번만 본다)
    _overseas_seen: dict[str, bool] | None = None
    # 해외 주소 까대기 근거를 남긴 주문번호(주문당 한 번만 남긴다)
    _overseas_noted: str | None = None
    # 비밀번호 변경 안내 화면에서 '다음에 변경' 을 이미 누른 계정(한 실행에 계정당 한 번)
    _password_notice_clicked: set[str] | None = None

    def __call__(self, assignment: Assignment) -> AgentResult:
        self._dry_run = assignment.dry_run
        # 계정 비교 중 견적이 실패한 사유들(모든 계정 실패 때 결과 판정에 쓴다)
        self._quote_errors: list[AgentFailure] = []
        self._option_ai: dict[tuple[str, tuple[str, ...]], list[str]] = {}
        self.reset_repairs()

        def attempt() -> AgentResult:
            try:
                return self._buy(assignment)
            except GiftBlockedRegion as e:
                # 선물 주문서로는 못 보낸다 — 방금 기억한 지역이라 이번엔 직배 주문서로 열린다
                self.note('배송 종류', mask_text(f'{e.reason} — 직배 주문서로 다시 연다'))
                return self._buy(assignment)

        shot = self.failure_shot(assignment)

        def shot_unless_waiting(reason: str) -> list[str]:
            # 렉스몬드 묶음 대기는 실패가 아니다 — 30분마다 화면을 찍어 쌓지 않는다
            return [] if reason.startswith('렉스몬드 묶음 대기') else shot(reason)

        return run_agent(attempt, lambda: self.evidence, shot_unless_waiting)

    def tool(self, name: str, /, **args: object) -> str:
        """dry_run 이면 부수효과 도구는 허용 목록에 있어도 아예 부르지 않는다(불변조건)."""
        if self._dry_run and name in DRY_RUN_BLOCKED_TOOLS:
            raise AgentFailure(
                'fail',
                f'dry_run 에서는 부수효과 도구를 부르지 않는다: {name}',
                FailReason.PERMISSION_DENIED,
            )
        return super().tool(name, **args)

    def _home(self) -> str:
        """소싱처 첫 페이지 — 로그인 확인·계정 목록 조회를 여기서 시작한다."""
        home = source_of(self.spec.name).home
        if not home:
            raise AgentFailure(
                'needs_ai',
                f'소싱처 첫 페이지 주소가 표에 없다: {self.spec.name}',
                FailReason.UNKNOWN,
            )
        return home

    def _login_as(self, account: str) -> None:
        """그 소싱 계정으로 로그인돼 있게 한다(실기: 로그인 안 된 채 스냅샷 → 주문서 대신 로그인 페이지).

        앱 login 도구는 이미 로그인돼 있으면 누구인지까지는 말해 주지 않는다 — 계정 일치는
        스냅샷의 account 로 한 번 더 본다(_check_account).

        확인에 쓴 홈 탭은 끝나면 닫는다 — 스냅샷 스크립트가 상품·주문서 탭을 따로 열어 계정마다 탭이
        둘씩 남았다(사용자 2026-09-28: 같은 사이트·같은 계정 탭이 중복으로 떠 리소스를 먹는다).
        """
        opened: list[str] = []
        try:
            self._login_check(account, opened)
        finally:
            for tab_id in opened:
                try:
                    self.tool('close_tab', id=tab_id)
                except AgentFailure:
                    pass  # 이미 닫혔거나 못 닫아도 로그인 결과는 바꾸지 않는다

    def _login_product_host(self, account: str, product_url: str) -> bool:
        """상품 도메인이 홈과 다르면 그 도메인 첫 페이지에서 로그인한다. 로그인이 확인되면 True.

        같은 사이트라도 하위 도메인마다 로그인 쿠키가 따로 잡히는 곳이 있다(SSG: pay.ssg.com 로그인 ↔
        shinsegaemall.ssg.com 비로그인).
        """
        host = urlparse(product_url).hostname or ''
        if not host or host == (urlparse(self._home()).hostname or ''):
            return False
        opened: list[str] = []
        try:
            out = self.tool('new_tab', url=f'https://{host}/', profile=account)
            m = re.search(r'tab ([0-9a-fA-F-]{8,})', out)
            if m:
                opened.append(m.group(1))
            self.tool('wait', ms=_LOGIN_SETTLE_MS)
            out = self.tool('login', accountLabel=account).strip()
            if out.startswith(LOGIN_SUBMITTED):
                self.tool('wait', ms=_LOGIN_SETTLE_MS)
                out = self.tool('login', accountLabel=account).strip()
            ok = out.startswith(ALREADY_SIGNED_IN)
            self.note('로그인', f'{account}: {host} 에서 {"로그인됨" if ok else "로그인 실패"}')
            return ok
        except AgentFailure:
            return False
        finally:
            for tab_id in opened:
                try:
                    self.tool('close_tab', id=tab_id)
                except AgentFailure:
                    pass

    def _open_home(self, account: str, opened: list[str]) -> None:
        """계정 프로필로 홈 탭을 열고 그 탭 id 를 적어 둔다(끝나면 닫는다)."""
        out = self.tool('new_tab', url=self._home(), profile=account)
        m = re.search(r'tab ([0-9a-fA-F-]{8,})', out)
        if m:
            opened.append(m.group(1))

    def _tab_row(self, opened: list[str]) -> dict[str, object] | None:
        """방금 연 로그인 확인 탭(opened[-1])의 list_tabs 한 줄. 탭이 없거나 못 읽으면 None."""
        if not opened:
            return None
        try:
            tabs = json.loads(self.tool('list_tabs'))
        except (AgentFailure, ValueError):
            return None
        for t in tabs if isinstance(tabs, list) else []:
            if isinstance(t, dict) and str(t.get('id') or '') == opened[-1]:
                return t
        return None

    def _landed_page(self, opened: list[str]) -> str:
        """방금 연 로그인 확인 탭이 실제로 내려선 주소(? 뒤는 뺀다)와 제목 — 근거용. 못 읽으면 빈 문자열."""
        t = self._tab_row(opened)
        if t is None:
            return ''
        url = re.sub(r'[?#].*$', '', str(t.get('url') or ''))[:100]
        title = str(t.get('title') or '').strip()[:40]
        return f'{url} "{title}"' if title else url

    @staticmethod
    def _password_notice_kind(url: str) -> str | None:
        """탭 주소가 '비밀번호 변경 안내' 화면이면 'fashionplus'(넘길 수 있는 곳) 또는 'other', 아니면 None."""
        parsed = urlparse(url)
        path = parsed.path or ''
        if not _PASSWORD_CHANGE_PATH_RE.search(path):
            return None
        host = parsed.hostname or ''
        if (
            parsed.scheme == 'https'
            and _FASHIONPLUS_HOST_RE.fullmatch(host)
            and _FASHIONPLUS_NOTICE_PATH_RE.match(path)
        ):
            return 'fashionplus'
        return 'other'

    def _notice_probe(self, opened: list[str]) -> tuple[str | None, str, bool]:
        """(안내 화면 종류, 가린 주소, 패션플러스 호스트인가) — 탭 주소를 못 읽으면 (None, '', False)."""
        t = self._tab_row(opened)
        if t is None:
            return None, '', False
        url = str(t.get('url') or '')
        on_fashionplus = bool(_FASHIONPLUS_HOST_RE.fullmatch(urlparse(url).hostname or ''))
        return self._password_notice_kind(url), mask_text(re.sub(r'[?#].*$', '', url)[:100]), on_fashionplus

    def _skip_fashionplus_notice(self, opened: list[str]) -> str:
        """패션플러스 안내 화면에서 '다음에 변경' 버튼만 한 번 누른다. 결과: 'clicked' 또는 못 누른 사유.

        그 탭으로 옮겨 가 주소·라벨을 한 번 더 확인한 뒤 누르고, 끝나면 이전 활성 탭을 되돌린다. 탭은 닫지 않는다
        (확인 탭은 _login_as 가 닫는다). 입력칸에는 아무 값도 넣지 않는다.
        """
        code = r"""
const tabId=__TAB__;
const before=await tabs.list();
const previous=before.find(t=>t.active);
try {
  if(!String(await tabs.switch(tabId)).startsWith('ok:'))return {clicked:false,reason:'탭 이동 실패'};
  const u=String(await page.url());
  if(!/^https:\/\/(?:[a-z0-9-]+\.)*fashionplus\.co\.kr\/auth\/update-password(?:[/?#]|$)/i.test(u))return {clicked:false,reason:'주소가 안내 화면이 아님'};
  const id=await page.idOf('다음에 변경');
  if(typeof id!=='number'||id<0)return {clicked:false,reason:'다음에 변경 버튼 없음'};
  const label=String(await page.text(id)).replace(/\s+/g,'');
  if(!label.includes('다음에변경')||label.length>8)return {clicked:false,reason:'버튼 글자가 다음에 변경이 아님'};
  await page.click(id);
  return {clicked:true};
}finally{if(previous&&previous.id!==tabId)await tabs.switch(previous.id).catch(()=>{});}
""".replace('__TAB__', json.dumps(opened[-1]), 1)
        try:
            result = self.json_tool('run_js', code=code, safety='no_pay')
        except AgentFailure as e:
            return f'버튼 누르기 실패: {mask_text(e.reason[:80])}'
        if result.get('clicked') is True:
            return 'clicked'
        return str(result.get('reason') or '버튼을 누르지 못함')[:60]

    def _guard_password_notice(self, account: str, opened: list[str]) -> None:
        """login 을 부르기 직전, 확인 탭이 '비밀번호 변경 안내' 화면이면 login 을 부르지 않는다.

        앱 login 은 이 화면의 '현재 비밀번호' 칸을 로그인 칸으로 보고 키마스터 비밀번호를 넣은 뒤 제출 버튼
        (정규식에 '다음' 이 있어 '다음에 변경' 도 후보)을 누를 수 있다(실기 2026-12-09 패션플러스, 1회차 submitted).
        - 패션플러스: 같은 탭에서 '다음에 변경' 만 계정당 한 번 누르고, 화면을 벗어났으면 평소대로 login 을 부른다.
          '변경하기' 는 누르지 않고 입력칸에는 값을 넣지 않는다.
        - 눌러도 그대로이거나 버튼이 없거나 다른 사이트의 변경 화면이면 로그인은 유지된 채로 사람에게 넘긴다.
        탭 주소를 못 읽으면(list_tabs 실패) 건너뛴다 — 평소와 같다.
        """
        kind, shown, on_fashionplus = self._notice_probe(opened)
        if kind is None and on_fashionplus:
            # 패션플러스는 페이지가 뜬 1~2초 뒤 JS 로 안내 화면으로 넘긴다 — 홈으로 보여도 한 번 더 본다
            self.tool('wait', ms=_NOTICE_LATE_REDIRECT_MS)
            kind, shown, _ = self._notice_probe(opened)
        if kind is None:
            return
        label = source_of(self.spec.name).label
        clicked_set = self._password_notice_clicked
        if clicked_set is None:
            clicked_set = self._password_notice_clicked = set()

        def stop(why: str) -> AgentFailure:
            return AgentFailure(
                'needs_ai',
                f'{label} 비밀번호 변경 안내 화면({shown})에서 멈춤 — 로그인은 유지, 비밀번호 입력 안 함 ({why})',
                FailReason.PERMISSION_DENIED,
            )

        if kind != 'fashionplus':
            raise stop('이 사이트는 안내 화면을 자동으로 넘기지 않음')
        if account in clicked_set:
            raise stop('이번 실행에서 다음에 변경을 이미 한 번 눌렀음')
        # 앱 호출 전에 표시한다 — 호출이 실패·예외로 끝나도 같은 실행에서 다시 누르지 않는다
        clicked_set.add(account)
        self.note('로그인', f'{account}: 비밀번호 변경 안내 화면({shown}) — 다음에 변경 1회')
        result = self._skip_fashionplus_notice(opened)
        if result != 'clicked':
            raise stop(result)
        for _ in range(_NOTICE_SKIP_CHECKS):
            self.tool('wait', ms=_NOTICE_SKIP_WAIT_MS)
            if self._notice_probe(opened)[0] is None:
                self.note('로그인', f'{account}: 다음에 변경 뒤 안내 화면을 벗어남 — 로그인 확인을 이어 간다')
                return
        raise stop('다음에 변경을 눌렀지만 화면이 그대로')

    def _login_on_home(self, account: str, opened: list[str]) -> str:
        """앱 login 도구 1번. 홈이 평문(http)으로 열려 앱이 거절하면 https 홈을 다시 열어 두 번까지 다시 본다.

        앱은 평문 페이지에 비밀번호를 채우지 않는다('refused: insecure page (https required)') — 그 거절은 그대로 둔다.
        실기 2026-12-01 759904620806210: SSG 가 https 주문내역 주소를 4분 동안 네 번 모두 http 로 돌려보냈는데
        (앱 로그 `committed … http://pay.ssg.com/myssg/orderInfo.ssg`), 하네스는 다시 열어 보지 않고 5초 만에 멈췄다.
        끝까지 평문이면 내려선 주소·제목을 사유에 남긴다 — 확인 탭은 닫히고 실패 화면 캡처는 엉뚱한 탭을 찍는다.
        """
        for retry in (1, 2, 3):
            # 비밀번호 변경 안내 화면이면 login 을 부르지 않는다(재시도 직전에도 매번 본다)
            self._guard_password_notice(account, opened)
            try:
                return self.tool('login', accountLabel=account).strip()
            except AgentFailure as e:
                if LOGIN_INSECURE_PAGE not in e.reason.lower():
                    raise
                landed = mask_text(self._landed_page(opened)) or '주소 못 읽음'
                if retry == 3:
                    raise AgentFailure(
                        'needs_ai',
                        f'로그인 확인 페이지가 평문(http)으로만 열린다({account}): {landed} — '
                        '사이트가 https 주소를 http 로 돌려보냄, 비밀번호 입력 안 함',
                        FailReason.PERMISSION_DENIED,
                    ) from e
                self.note(
                    '로그인',
                    f'{account}: 로그인 확인 페이지가 평문(http)으로 열림({landed}) — '
                    f'https 홈을 다시 연다({retry}/2)',
                )
                self._open_home(account, opened)
                self.tool('wait', ms=_LOGIN_SETTLE_MS * 2 * retry)
        raise AssertionError('unreachable')  # 위 반복은 항상 돌려주거나 던진다

    def _lotteon_session_state(self, account: str) -> str:
        """롯데온 주문 프로필 탭의 로그인 상태 — 'signed_in' · 'signed_out' · 'unknown' 중 하나.

        'signed_out' 은 롯데온 https 페이지(로그인 화면 아님)에서 '로그아웃' 없이 '로그인'만 연달아
        세 번 보였을 때만 준다. 탭을 못 열었거나·못 옮겼거나·주소가 다르거나·확인 호출이 실패하면 'unknown' —
        그때는 비밀번호를 넣지 않는다.
        """
        code = r"""
const profile=__PROFILE__;
const before=await tabs.list();
const lotto=(u)=>/^https:\/\/www\.lotteon\.com(?:[/?#]|$)/i.test(u||'');
const existing=before.find(t=>t.kind==='tab'&&t.profile===profile&&lotto(t.url)&&!/login/i.test(t.url));
const previous=before.find(t=>t.active);
let owned;
try {
  if(!existing){
    const opened=String(await tabs.open({url:'https://www.lotteon.com/',profile}));
    owned=(opened.match(/^ok: tab (\S+)/)||[])[1];
    if(!owned)return {signed_in:false,state:'unknown',why:'new_tab'};
  }
  if(!String(await tabs.switch(existing?.id||owned)).startsWith('ok:'))return {signed_in:false,state:'unknown',why:'switch'};
  let out=0;
  let lastUrl='';
  for(let n=0;n<12;n++){
    const u=String(await page.url());
    lastUrl=u;
    if(lotto(u)&&!/login/i.test(u)){
      const id=await page.idOf('로그아웃');
      if(typeof id==='number'&&id>=0)return {signed_in:true,state:'signed_in'};
      const li=await page.idOf('로그인');
      out=(typeof li==='number'&&li>=0)?out+1:0;
    }else out=0;
    await sleep(500);
  }
  return {signed_in:false,state:out>=3?'signed_out':'unknown',why:'url '+lastUrl.slice(0,60)};
}finally{if(owned)await tabs.close(owned).catch(()=>{});if(previous)await tabs.switch(previous.id).catch(()=>{});}
""".replace('__PROFILE__', json.dumps(profile_of(account)), 1)
        try:
            result = self.json_tool('run_js', code=code, safety='no_pay')
        except AgentFailure as e:
            self.note('로그인', f'롯데온 로그인 상태 확인 실패: {mask_text(e.reason[:80])}')
            return 'unknown'
        if result.get('signed_in') is True:
            return 'signed_in'
        if result.get('signed_in') is False and result.get('state') == 'signed_out':
            return 'signed_out'
        why = mask_text(str(result.get('why') or '')[:80])
        if why:
            self.note('로그인', f'롯데온 로그인 상태 불명({why})')
        return 'unknown'

    def _lotteon_session_state_patient(self, account: str) -> str:
        """상태 확인이 '불명'이면 잠깐 기다렸다 최대 두 번 더 본다 — 비밀번호는 여전히 'signed_out' 일 때만.

        앱이 바빠(409) 탭 전환·페이지 로딩이 늦으면 한 번 보고 불명이 나와 로그인된 주문이 멈췄다
        (실기 2026-12-16 765388169953303: 16:43 두 번 409 뒤 불명 → 같은 세션이 로그인 중이었다).
        """
        state = 'unknown'
        for attempt in range(_LOTTEON_STATE_TRIES):
            state = self._lotteon_session_state(account)
            if state != 'unknown' or attempt == _LOTTEON_STATE_TRIES - 1:
                return state
            self.tool('wait', ms=_LOTTEON_STATE_RETRY_WAIT_MS)
        return state

    def _lotteon_login(self, account: str, opened: list[str]) -> None:
        """롯데온은 주문 프로필의 기존 세션을 쓴다. 로그아웃이 확실할 때만 키마스터 로그인을 한 번 한다.

        조건(하나라도 어긋나면 비밀번호를 넣지 않고 멈춘다):
        - 상태 확인이 '로그아웃'을 분명히 봤다(확인 실패·애매함 = 'unknown' 은 멈춤)
        - 계정이 sources.yaml 롯데온 buy_accounts(검증된 주문 프로필)에 있다
        - 이 실행에서 롯데온 자동 로그인을 아직 안 했다(한 실행에 한 번 — 재시도 없음)
        - 앱 login 을 부를 탭이 방금 연 그 탭이고, 활성이며, 같은 프로필이고, https://www.lotteon.com 이다
        제출 뒤: 앱 단계 기록으로 로그인한 호스트·키마스터 라벨이 정확히 그 계정인지 보고, 상태를 다시 확인한다.
        거절·비밀번호 불일치·잠김·추가 인증·캡차는 다시 시도하지 않고 사람에게 넘긴다.
        """
        state = self._lotteon_session_state_patient(account)
        if state == 'signed_in':
            self.note('로그인', '롯데온 주문 프로필의 기존 로그인 재사용')
            return
        if state != 'signed_out':
            raise AgentFailure(
                'needs_ai', '롯데온 주문 프로필의 기존 로그인 미확인 — 비밀번호 재입력 안 함',
                FailReason.PERMISSION_DENIED,
            )
        source = source_of(self.spec.name)
        if account not in (source.buy_accounts or []):
            raise AgentFailure(
                'needs_ai',
                f'롯데온 로그아웃 확인({account}) — 검증된 주문 프로필이 아니라 비밀번호 재입력 안 함',
                FailReason.PERMISSION_DENIED,
            )
        if getattr(self, '_lotteon_login_attempted', False):
            raise AgentFailure(
                'needs_ai',
                f'롯데온 로그아웃 확인({account}) — 이번 실행에서 자동 로그인을 이미 한 번 했다, 비밀번호 재입력 안 함',
                FailReason.PERMISSION_DENIED,
            )
        self._open_home(account, opened)
        self.tool('wait', ms=_LOGIN_SETTLE_MS)
        if not self._lotteon_trusted_tab(account, opened):
            raise AgentFailure(
                'needs_ai',
                f'롯데온 로그아웃 확인({account}) — 로그인할 탭이 롯데온 https 주문 프로필 탭으로 확인되지 않아 비밀번호 재입력 안 함',
                FailReason.PERMISSION_DENIED,
            )
        # 앱 호출 전에 표시한다 — 호출이 실패·예외로 끝나도 같은 실행에서 다시 부르지 않는다
        self._lotteon_login_attempted = True
        self.note('로그인', f'{account}: 롯데온 로그아웃 확인 — 키마스터 로그인 1회')
        try:
            raw = self.tool('login', accountLabel=account).strip()
        except AgentFailure as e:
            raise AgentFailure(
                'needs_ai',
                f'롯데온 키마스터 로그인 1회 거절·실패({account}): {mask_text(e.reason[:120])} — 재시도 안 함',
                e.fail_reason if e.fail_reason == FailReason.CAPTCHA else FailReason.PERMISSION_DENIED,
            ) from e
        body, dialogs = split_page_dialogs(raw)
        body = body.strip()
        blocked = next((d for d in dialogs if _LOTTEON_LOGIN_BLOCK_RE.search(d)), None)
        # 정상 제출 문구 'submitted: check the page for success or captcha/2FA' 자체는 고정 안내라 보지 않는다
        if blocked is not None or (
            not body.startswith(LOGIN_SUBMITTED) and _LOTTEON_LOGIN_BLOCK_RE.search(body)
        ):
            raise AgentFailure(
                'needs_ai',
                f'롯데온 로그인이 잠김·추가 인증·비밀번호 불일치를 알림({account}): '
                f'{mask_text((blocked or body)[:120])} — 재시도 안 함',
                FailReason.PERMISSION_DENIED,
            )
        if body.startswith(LOGIN_SUBMITTED):
            if not self._lotteon_login_bound(account):
                raise AgentFailure(
                    'needs_ai',
                    f'롯데온 로그인 제출 뒤 계정·사이트 대조 불가({account}) — 앱 단계 기록에 롯데온 호스트와 '
                    '그 키마스터 계정이 없다, 재시도 안 함',
                    FailReason.PERMISSION_DENIED,
                )
            self.tool('wait', ms=_LOGIN_SETTLE_MS)
        elif not body.startswith(ALREADY_SIGNED_IN):
            raise AgentFailure(
                'needs_ai',
                f'롯데온 키마스터 로그인 1회 실패({account}): {mask_text(body[:120])} — 재시도 안 함',
                FailReason.PERMISSION_DENIED,
            )
        if self._lotteon_session_state(account) != 'signed_in':
            raise AgentFailure(
                'needs_ai',
                f'롯데온 키마스터 로그인 뒤 주문 프로필 로그인 미확인({account}) — 재시도 안 함',
                FailReason.PERMISSION_DENIED,
            )
        self.note('로그인', f'{account}: 롯데온 키마스터 로그인 뒤 세션 확인')

    def _lotteon_trusted_tab(self, account: str, opened: list[str]) -> bool:
        """앱 login 이 채울 활성 탭이 방금 연 롯데온 https 탭이고 프로필이 그 계정인지."""
        if not opened:
            return False
        try:
            targets = json.loads(self.tool('list_tabs'))
        except (AgentFailure, ValueError):
            return False
        for t in targets if isinstance(targets, list) else []:
            if not isinstance(t, dict) or str(t.get('id') or '') != opened[-1]:
                continue
            return (
                t.get('active') is True
                and same_profile(t.get('profile'), account)
                and bool(_LOTTEON_TRUSTED_URL.match(str(t.get('url') or '')))
            )
        return False

    def _lotteon_login_bound(self, account: str) -> bool:
        """앱 login 의 단계 기록 '로그인: <호스트> (<키마스터 라벨>)' 이 롯데온 호스트·정확히 그 계정인지."""
        for label, _ok in getattr(self, 'last_steps', ()) or ():
            m = _LOGIN_STEP_RE.fullmatch(str(label).strip())
            if m and m.group(2) == account and _LOTTEON_TRUSTED_HOST.fullmatch(m.group(1)):
                return True
        return False

    def _login_check(self, account: str, opened: list[str]) -> None:
        self.step(f'{self.spec.name}: 로그인 확인({account})')
        if source_of(self.spec.name).key == 'lotteon':
            self._lotteon_login(account, opened)
            return
        blocked_at = _SITE_BLOCKED.get(source_of(self.spec.name).key)
        if blocked_at is not None and time.monotonic() - blocked_at < _SITE_BLOCKED_COOLDOWN_S:
            raise SiteBlocked(account)
        # 같은 사이트에서 직전에 다른 계정으로 로그인했으면 간격을 둔다(연달아 바꾸면 차단)
        last = self._last_login
        # 프로필 탭으로 계정을 나누는 소싱처(buy_accounts)는 로그아웃·재로그인이 없어 간격이 필요 없다
        if last is not None and last[0] != account and not source_of(self.spec.name).buy_accounts:
            gap = _ACCOUNT_SWITCH_GAP_S - (time.monotonic() - last[1])
            if gap > 0:
                self.note('계정 전환', f'차단 방지 대기 {int(gap)}초')
                self.tool('wait', ms=int(gap * 1000))
        self._last_login = (account, time.monotonic())
        # 계정 이름의 프로필로 탭을 연다 — 저장 스크립트도 같은 profile 인자를 받아 그 세션에서 돈다
        self._open_home(account, opened)
        self.tool('wait', ms=_LOGIN_SETTLE_MS)
        out = self._login_on_home(account, opened)
        if out.startswith(LOGIN_FIELDS_NOT_FOUND) and self._page_blocked():
            _SITE_BLOCKED[source_of(self.spec.name).key] = time.monotonic()
            raise SiteBlocked(account)
        # 계정 여럿을 동시에 돌려 앱이 바쁠 때 홈이 다 뜨기 전에 불리면 로그인 상태도 입력칸도 못 본다
        # (실기 2026-09-26: 로그인된 계정 4개가 모두 'fields not found'. 2026-09-28: 'host unknown'·
        # 'page did not respond' 로 6계정 전부 실패). 홈을 다시 열고 기다림을 늘려 두 번까지 다시 본다
        for retry in (1, 2):
            if not (
                out.startswith(LOGIN_FIELDS_NOT_FOUND) or any(w in out for w in _LOGIN_BUSY_WORDS)
            ):
                break
            self.note('로그인', f'{account}: 페이지가 덜 떠 다시 시도({retry}/2)')
            # 탭을 새로 열면 같은 로딩을 또 기다린다(실측 2026-09-28: 병렬 첫 호출 7~20초, 둘째 호출 0.7초).
            # 응답이 없었던 경우는 그 탭이 떠 가는 중이니 그대로 다시 부르고, 탭 자체가 없을 때만 새로 연다
            if not out.startswith('error: page did not respond'):
                self._open_home(account, opened)
            self.tool('wait', ms=_LOGIN_SETTLE_MS * 2 * retry)
            out = self._login_on_home(account, opened)
        if out.startswith(ALREADY_SIGNED_IN):
            self.note('로그인', '이미 로그인돼 있음')
            return
        if out.startswith(LOGIN_SUBMITTED):
            self.tool('wait', ms=_LOGIN_SETTLE_MS)
            # 제출 뒤 사이트가 평문(http) 주소로 돌려보내도 https 홈을 다시 열어 로그인됐는지 본다
            out = self._login_on_home(account, opened)
            if out.startswith(ALREADY_SIGNED_IN):
                self.note('로그인', f'{account} 로 로그인 완료')
                return
        if source_of(self.spec.name).signed_in_check and self._site_signed_in(account):
            self.note('로그인', f'{account} — 사이트 로그인 확인 스크립트로 로그인됨 확인')
            return
        # 확인 탭은 곧 닫히고 실패 화면 캡처는 엉뚱한 탭을 찍는다 — 확인 탭이 실제로 내려선 주소를 사유에 남긴다
        landed = mask_text(self._landed_page(opened))
        raise AgentFailure(
            'needs_ai',
            f'로그인 실패({account}): {mask_text(out[:120])}' + (f' — 확인 탭: {landed}' if landed else ''),
            FailReason.PERMISSION_DENIED,
        )

    def _page_blocked(self) -> bool:
        """지금 화면이 소싱처의 접속 차단 안내인가. 화면을 못 읽으면 False(평소 로그인 판정을 잇는다)."""
        try:
            page = self.tool('get_page')
        except AgentFailure:
            return False
        return any(mark in page for mark in _SITE_BLOCK_MARKS)

    def _site_signed_in(self, account: str) -> bool:
        """사이트별 로그인 확인 스크립트(`<key>_signed_in`)가 있으면 그것으로 다시 본다.

        로그인해도 상단에 '로그인' 링크가 남는 사이트(슈마커)는 앱의 공통 판정이 로그인 전으로 본다(실기 2026-09-26).
        스크립트가 없거나 실패하면 False — 원래대로 로그인 실패로 넘긴다.
        """
        try:
            raw = self.tool(
                'run_script',
                name=f'{source_of(self.spec.name).key}_signed_in',
                args=json.dumps({'profile': profile_of(account)}, ensure_ascii=False),
            )
            out = json.loads(split_page_dialogs(raw)[0])
        except (AgentFailure, ValueError):
            return False
        return isinstance(out, dict) and out.get('signed_in') is True

    def _candidate_accounts(self, a: Assignment) -> list[str]:
        """구매 후보 계정. 주문이 계정을 지정하면 그 계정 하나(비교하지 않는다).

        지정이 없으면 기본 프로필로 소싱처 첫 페이지를 열고 키마스터의 그 사이트 계정 목록을 받는다
        (앱 list_accounts 는 현재 탭 호스트의 계정만 답한다). 비교 비용 때문에 앞에서부터
        최대 compare_accounts_max 개만 쓴다.
        """
        source = source_of(self.spec.name)
        forced = str(a.options.get('account') or '').strip()
        if forced and source.buy_accounts and forced in source.buy_accounts:
            # 작업 옵션으로 사람이 계정을 정했으면 비교 계정을 정해 둔 소싱처에서도 그 계정 하나로 산다
            # (실기 2026-10-01: ABC 는 account 옵션을 무시하고 6계정을 다시 비교해 같은 계정에서 또 멈췄다)
            self.note('계정 후보', f'{source.id}: 작업 옵션 지정 계정 {forced}')
            return [forced]
        if source.buy_accounts:
            # 비교 계정을 정해 둔 소싱처 — SAMBA 주문계정은 기록용일 뿐 구매 계정이 아니다(§5).
            # 순서(= 동률일 때 이기는 쪽)는 키마스터의 결제 우선순위가 먼저, 없으면 sources.yaml 순서
            ordered = self._by_pay_priority(source, list(source.buy_accounts))
            # 직전 시도에서 결제창 계정 문제로 못 쓴 계정은 뺀다(작업 실행기가 skip_accounts 로 넘긴다)
            skip = {s for s in str(a.options.get('skip_accounts') or '').split(',') if s}
            if skip and len(ordered) > len(skip & set(ordered)):
                ordered = [x for x in ordered if x not in skip]
                self.note('계정 후보', f'{source.id}: 결제창 계정 문제로 제외 {sorted(skip)}')
            self.note('계정 후보', f'{source.id}: 비교 계정 {ordered}')
            return ordered
        requested = str(a.options.get('account') or '').strip()
        if requested:
            # 작업 옵션으로 사람이 계정을 정한 주문만 그 계정 하나로 산다
            return [requested]
        # 삼바웨이브 주문계정(a.order.account)은 기록용이다 — 구매 계정은 키마스터 우선순위로 고른다
        # (실기 2026-09-28: 패션플러스 우선순위 1 은 buyer01 인데 주문계정 buyer03 으로 샀다)
        if not source.compare_accounts:
            # 계정 전환이 차단을 부르는 사이트 — 첫 계정 하나로만 산다
            labels, locked = self._first_account(source)
            self.note('계정 후보', f'{source.id}: 계정 비교 없음(전환 차단 방지) — {labels[0]}')
            return labels[:1]
        home = self._home()
        host = source.login_host or urlparse(home).hostname or ''
        self.step(f'{self.spec.name}: 계정 목록 확인')
        self.tool('new_tab', url=home)
        self.tool('wait', ms=_LOGIN_SETTLE_MS)
        listed = self._list_accounts_retry(host)
        labels, locked = parse_account_labels(listed)
        if locked or not labels:
            raise AgentFailure(
                'needs_ai',
                f'소싱처 계정 없음/금고 잠김: {source.id}',
                FailReason.PERMISSION_DENIED,
            )
        # 동률이면 앞 계정이 이긴다 — 키마스터 결제 우선순위(1 = 먼저) 순으로 세운다
        # (실기 2026-09-25: 29CM 세 계정 원가가 같은데 목록 첫째 buyer02 를 골랐다. 우선순위는 buyer01)
        ranks = parse_account_priorities(listed)
        if ranks:
            big = 10**6
            labels = sorted(labels, key=lambda acc: (ranks.get(acc, big), labels.index(acc)))
        # 직전 시도에서 결제창 계정 문제(결제 앱 로그아웃 등)로 못 쓴 계정은 뺀다 — 키마스터 목록으로 비교하는
        # 소싱처도 같다(실기 2026-10-03: 29CM 최저 계정의 페이코가 로그아웃이라 같은 계정으로만 되풀이해 멈췄다)
        skip = {x for x in str(a.options.get('skip_accounts') or '').split(',') if x}
        if skip and len(labels) > len(skip & set(labels)):
            labels = [x for x in labels if x not in skip]
            self.note('계정 후보', mask_text(f'{source.id}: 결제창 계정 문제로 제외 {len(skip)}개'))
        cap = self.compare_accounts_max
        if len(labels) > cap:
            self.note(
                '계정 후보', f'{len(labels)}개 중 앞 {cap}개만 비교(SAMBA_COMPARE_ACCOUNTS_MAX)'
            )
            labels = labels[:cap]
        return labels

    def _with_payable_accounts(self, source: Source, first: str) -> list[str]:
        """주문 계정 + 키마스터 결제 항목(payments)이 있는 같은 사이트 계정들(상한 compare_accounts_max).

        목록을 못 읽으면 주문 계정 하나로 간다.
        """
        home = self._home()
        host = source.login_host or urlparse(home).hostname or ''
        self.step(f'{self.spec.name}: 계정 목록 확인')
        self.tool('new_tab', url=home)
        self.tool('wait', ms=_LOGIN_SETTLE_MS)
        raw = self._list_accounts_retry(host)
        labels, _locked = parse_account_labels(raw)
        out = [first]
        for label in labels:
            if label == first or len(out) >= self.compare_accounts_max:
                continue
            payments = parse_account_payments(raw, label)
            if payments:
                out.append(label)
        if len(out) > 1:
            self.note('계정 후보', f'주문 계정 {first} + 결제 항목 있는 {out[1:]} 비교')
        return out

    def _by_pay_priority(self, source: Source, accounts: list[str]) -> list[str]:
        """키마스터 결제 우선순위(list_accounts 의 priority, 1 = 먼저) 순으로 정렬한다. 순위 없는 계정은 뒤(원래 순서).

        목록을 못 읽으면 원래 순서 그대로.
        """
        home = self._home()
        host = source.login_host or urlparse(home).hostname or ''
        try:
            self.tool('new_tab', url=home)
            self.tool('wait', ms=_LOGIN_SETTLE_MS)
            ranks = parse_account_priorities(self.tool('list_accounts', host=host))
        except AgentFailure:
            return accounts
        if not ranks:
            return accounts
        big = 10**6
        return sorted(accounts, key=lambda acc: (ranks.get(acc, big), accounts.index(acc)))

    def _list_accounts_retry(self, host: str, tries: int = 3) -> str:
        """앱 list_accounts 를 부른다. 계정이 하나도 안 읽히면(현재 탭 호스트 모름·다른 탭이 앞에 있음) 그 사이트 탭을
        앞에 세우고 잠시 기다린 뒤 다시 묻는다 — 새 탭이 덜 떠서 한 번 비어 온 것을 '계정 없음'으로 멈추지 않는다.

        금고 잠김(vaultLocked)은 일시 오류가 아니라서 다시 묻지 않는다.
        (실기 2026-12-15 21315238989113299: 무신사→29CM 교차 비교로 29CM 를 사는 단계에서 두 번 연속
        '소싱처 계정 없음/금고 잠김' — 같은 계정 목록이 몇 분 뒤 정상으로 읽혔다)
        """
        raw = ''
        for attempt in range(max(1, tries)):
            raw = self.tool('list_accounts', host=host)
            labels, locked = parse_account_labels(raw)
            if labels or locked or attempt == tries - 1:
                break
            self.note('계정 목록', f'{host}: 계정이 안 읽혀 탭을 앞에 세우고 다시 묻는다({attempt + 1}/{tries})')
            self._focus_host_tab(host)
            self.tool('wait', ms=_LOGIN_SETTLE_MS)
        return raw

    def _first_account(self, source: Source) -> tuple[list[str], bool]:
        home = self._home()
        host = source.login_host or urlparse(home).hostname or ''
        self.tool('new_tab', url=home)
        self.tool('wait', ms=_LOGIN_SETTLE_MS)
        labels, locked = parse_account_labels(self._list_accounts_retry(host))
        if locked or not labels:
            raise AgentFailure(
                'needs_ai',
                f'소싱처 계정 없음/금고 잠김: {source.id}',
                FailReason.PERMISSION_DENIED,
            )
        return labels, locked

    def _snapshot(self, a: Assignment, account: str) -> dict[str, object]:
        """그 계정의 스냅샷 — 주문서가 열렸으면 주문서 수량이 주문 수량과 같은지 본다(다르면 사지 않는다)."""
        self._sku_name = str(a.order.sku or '')
        snap = self._snapshot_any(a, account)
        # 판매 페이지 제목('테크 남성 플리스 조거')은 주문 상품명에 없는 성별을 담고 있다 — 나이키 사이즈표를 고를 때 같이 본다
        self._product_title = str(snap.get('product_name') or '')
        problem = order_qty_problem(a.order.qty, snap)
        if problem:
            raise AgentFailure('fail', problem, FailReason.UNKNOWN)
        return snap

    def _warm_ssg_cart(self, account: str) -> None:
        """SSG — 상품 페이지 바로구매 전에 장바구니를 한 번 연다. 안 열면 배송지가 수십 개 있어도
        '배송지 정보가 없습니다' 알림으로 주문서가 안 열린다(실기 2026-09-30, 장바구니를 연 뒤엔 열림)."""
        profile = json.dumps(profile_of(account), ensure_ascii=False) if account else 'undefined'
        code = (
            f"const r=await tabs.open({{profile:{profile},url:'{SSG_CART_URL}'}});"
            r'const id=(String(r).match(/tab (\S+)/)||[])[1];await sleep(4000);'
            "if(id){try{await tabs.close(id)}catch(e){}}return 'ok'"
        )
        try:
            self.tool('run_js', code=code, safety='no_pay')
        except AgentFailure as e:
            self.note('SSG 장바구니', mask_text(f'미리 열기 실패(계속): {e.reason[:60]}'))

    def _snapshot_any(self, a: Assignment, account: str) -> dict[str, object]:
        """그 계정의 탭 프로필에서 상품 스냅샷(주문서까지)을 만든다.

        지정 몰 상품(mall_item)·진입 경로 비교(route_compare)가 켜진 소싱처(SSG)는 그 흐름을 거친다.
        """
        source = source_of(self.spec.name)
        if source.key == 'ssg':
            self._warm_ssg_cart(account)
        if source.mall_item or source.route_compare:
            return self._mall_route_snapshot(a, account)
        if source.entry_route:
            first = self._snapshot_once(a, account, self._entry_extra(a, account))
            if ADPICK_ROUTE in (source.routes or []):
                return self._entry_vs_adpick(a, account, first)
            return first
        return self._snapshot_once(a, account)

    def _entry_vs_adpick(
        self, a: Assignment, account: str, first: dict[str, object]
    ) -> dict[str, object]:
        """정해진 진입 경로(H몰 = 다나와) 주문서와 애드픽 적립 링크 주문서의 원가(결제액 − 적립)를 비교한다.

        사용자 2026-09-27: H몰·GS샵은 애드픽 적립을 받는다. 다나와 제휴할인과 애드픽 적립은 제휴코드가 달라
        함께 받을 수 없다 — 싼 쪽으로 산다. 애드픽 링크를 못 받거나 그 주문서를 못 쓰면 첫 경로로 산다.
        """
        if (
            first.get('error')
            or first.get('already_ordered')
            or first.get('existing_order_no')
            or self._unusable(a, first)
        ):
            return first
        product_url = str(first.get('product_url') or a.order.product_url or '')
        link = self._adpick_link(product_url, account)
        if link is None:
            return first
        url, percent = link
        extra: dict[str, object] = {
            'route': ADPICK_ROUTE,
            'entry_url': url,
            'adpick_percent': percent,
        }
        try:
            snap = self._snapshot_once(a, account, extra, probe=True)
        except AgentFailure as e:
            if e.fail_reason is FailReason.CAPTCHA:
                raise
            self.note('경로 비교', mask_text(f'애드픽: 불가({e.reason[:60]})'))
            return self._reenter(a, account, first)
        why = self._unusable(a, snap)
        if why:
            self.note('경로 비교', mask_text(f'애드픽: 불가({why})'))
            return self._reenter(a, account, first)
        snap['adpick_rate'] = percent
        route = str(source_of(self.spec.name).entry_route)
        c_first, c_adp = route_cost(first), route_cost(snap)
        self.note('경로 비교', f'{route} {c_first:,.0f} · 애드픽 {c_adp:,.0f}')
        # 결제액이 같거나 싸면 애드픽(적립은 원가 밖 수익)
        if c_adp > 0 and (c_first <= 0 or c_adp <= c_first):
            snap['route'] = ADPICK_ROUTE
            self._apply_adpick(snap)
            return snap
        # 첫 경로가 싸다 — 제휴코드는 마지막 진입이 덮어쓰므로 첫 경로로 다시 들어가 주문서를 새로 만든다
        return self._reenter(a, account, first)

    def _reenter(self, a: Assignment, account: str, first: dict[str, object]) -> dict[str, object]:
        """정해진 진입 경로로 다시 들어가 주문서를 새로 만든다(다른 경로가 제휴코드를 덮어썼을 수 있다)."""
        again = self._snapshot_once(a, account, self._entry_extra(a, account))
        why = self._unusable(a, again)
        if why:
            raise AgentFailure(
                'needs_ai',
                mask_text(f'진입 경로로 다시 들어가 주문서를 못 만들었다: {why}'),
                FailReason.UNKNOWN,
            )
        again['route'] = str(source_of(self.spec.name).entry_route)
        return again

    def _adpick_link(self, product_url: str, account: str) -> tuple[str, float] | None:
        """애드픽 적립 추적 링크와 적립률(%) — 그 계정 프로필의 애드픽 로그인으로 받는다. 못 받으면 None."""
        if not product_url.startswith('https://'):
            return None
        code = f'return JSON.stringify(await affiliate.adpick({json.dumps(product_url)}, {json.dumps(account)}))'
        try:
            raw = self.tool('run_js', code=code, safety='no_pay')
            out = json.loads(json.loads(raw)) if raw.startswith('"') else json.loads(raw)
        except (AgentFailure, ValueError, TypeError) as e:
            self.note('경로 비교', mask_text(f'애드픽 링크 못 받음({str(e)[:60]})'))
            return None
        url = str(out.get('trackinglink') or '') if isinstance(out, dict) else ''
        percent = (
            _as_float(str(out.get('percent') or '').rstrip('%')) if isinstance(out, dict) else 0.0
        )
        if not (out.get('ok') and url.startswith('https://') and percent > 0):
            self.note(
                '경로 비교',
                mask_text(
                    f'애드픽 링크 없음({str(out.get("note") if isinstance(out, dict) else out)[:60]})'
                ),
            )
            return None
        return url, percent

    def _entry_extra(self, a: Assignment, account: str) -> dict[str, object]:
        """진입 경로가 정해진 소싱처(H몰 = 다나와)의 스냅샷 인자 {route, entry_url}.

        교차 비교가 상품 찾기에서 받아 둔 이동 링크(options.entry_url)가 있으면 그것을, 없으면 `<key>_danawa_entry` 로 받는다.
        링크를 못 받으면 직접 들어가지 않는다 — AI 수리 없이 사람에게(사용자 2026-09-27: H몰은 반드시 다나와 경유).
        """
        source = source_of(self.spec.name)
        route = str(source.entry_route)
        known = str(a.options.get('entry_url') or '')
        if known.startswith('https://'):
            return {'route': route, 'entry_url': known}
        model = str(a.options.get('model') or '') or model_code_of(a.order.sku)
        pno = (
            product_no_of(a.order.product_url)
            if _same_host(a.order.product_url or '', source.home)
            else ''
        )
        args: dict[str, object] = {'model': model, 'name': a.order.sku, 'profile': account}
        if pno:
            args['slitmCd'] = pno
        self.step(f'{self.spec.name}: {route} 진입 링크({model or "모델코드 없음"})')
        try:
            out = self.json_tool(
                'run_script', name=source.entry_script, args=json.dumps(args, ensure_ascii=False)
            )
        except AgentFailure as e:
            # 앱이 꺼지거나 다시 켜지는 중에 끊긴 것(bridge_down)은 링크 스크립트 고장이 아니다 — 사유·상태를 지켜야
            # 감독자 재시도와 '앱이 죽어 멈춘 작업 5분 뒤 다시 넣기'(intake)가 걸린다. unknown 으로 바꾸면 사람·자동
            # 수리에게 넘어간다(실기 2026-11-30 20261130103243287:001 — 15:26 앱 재시작 중 ReadError)
            down = e.fail_reason is FailReason.BRIDGE_DOWN
            raise AgentFailure(
                e.status if down else 'needs_ai',
                mask_text(f'{route} 진입 링크를 못 받았다 — 직접 진입하지 않는다: {e.reason[:80]}'),
                FailReason.BRIDGE_DOWN if down else FailReason.UNKNOWN,
            ) from e
        url = str(out.get('entry_url') or '')
        if not out.get('ok') or not url.startswith('https://'):
            raise AgentFailure(
                'needs_ai',
                mask_text(
                    f'{route} 경유 링크 없음({out.get("error") or "-"}: {str(out.get("note") or "")[:80]}) — '
                    '직접 진입하지 않는다, 사람이 확인한다'
                ),
                FailReason.UNKNOWN,
            )
        self.note('진입 경로', mask_text(f'{route}: {url[:120]}'))
        return {'route': route, 'entry_url': url}

    def _snapshot_once(
        self,
        a: Assignment,
        account: str,
        extra: dict[str, object] | None = None,
        probe: bool = False,
    ) -> dict[str, object]:
        """상품 스냅샷 한 번. extra 는 스냅샷 인자에 더할 값(진입 경로 route·entry_url 등).

        probe 면 후보 시험이다 — 선택지에 주문 옵션이 없어도 스크립트 수리를 돌리지 않는다.
        결제수단 견적은 여기서 하지 않는다 — 계정을 고른 뒤 한 번만(_buy).
        """
        source = source_of(self.spec.name)
        if source.coupon_download:
            self._download_coupons(a, account)
        self.step(f'{self.spec.name}: 상품 확인({account})')
        # 저장 스크립트는 "열린 주문서 탭"이 있으면 계정을 따지지 않고 그것을 쓴다 — 먼저 닫아 이 계정 주문서를 새로 만든다
        # (실기 2026-09-25: buyer03 견적 뒤 기본 세션(buyer01) 주문서로 결제됐다)
        self._close_order_tabs(account)
        args: dict[str, object] = json.loads(
            snapshot_args(self.spec.name, a.order, account=account)
        )
        if source.key == 'musinsa':
            self._pin_musinsa_product_tab(account, str(args.get('sku') or ''))
        # 모델이 후보 중에서 고른 선택지(옵션 재선택)가 있으면 그 글자로 고르게 한다 — 주문 옵션 글자 그대로는
        # 스크립트가 못 골라 주문서까지 못 갔던 상품(실기 2026-10-04 롯데온 'SLT(SLATE) FREE NM2DR50B' → 'SLT(SLATE) ONE')
        picked_size = getattr(self, '_reselected', {}).get(str(a.order.option or ''))
        if picked_size:
            args['size'] = picked_size
        # 마린 = 네이비 — 상품 페이지엔 '네이비' 만 있어 '마린 95' 를 못 골랐다(실기 2026-11-21 롯데온 코오롱스포츠 21315228951313299)
        if '마린' in str(args.get('size') or ''):
            args['size'] = str(args['size']).replace('마린', '네이비')
        if source.allow_department:
            args['allow_department'] = (
                True  # SSG: 신세계백화점(6009) 상품도 산다(사용자 2026-09-27)
            )
        # 주문의 원래 상품 링크(우리가 수집해 올린 그 상품)는 몰이 달라도 그대로 산다 — 신세계몰 한정은 다나와·대체 후보용
        # (사용자 2026-11-10 752304982474781 "원문에 옵션존재해서 샀다": 원래 링크를 버리고 신세계몰만 찾다 멈췄다)
        if source.mall_item and not a.options.get('product_url') and not a.options.get('source'):
            args['any_mall'] = True
        # 사용자가 직접 고른 상품 링크(작업 옵션 any_seller)는 판매자 제한 없이 산다(사용자 2026-11-07 롯데온 프레씨유 링크)
        if source.required_seller and not a.options.get('any_seller'):
            args['required_seller'] = (
                source.required_seller
            )  # 롯데온: 롯데백화점 판매 상품만(사용자 2026-09-27)
        # 선물/까대기는 정가를 알아야 정한다 — 스냅샷(선물 주문서)을 열기 전에 정가를 먼저 읽는다
        # (실기 2026-11-05 스케쳐스: 선물로 정한 뒤 정가 90,300 을 읽어 104,800 판매 상품을 고객에게 보냈다)
        pre_snap: dict[str, object] = {}
        if (
            source.gift_unless_poison
            and source.normal_price
            and not is_poison_seller(a.order.seller)
        ):
            cache: dict[str, object] = getattr(self, '_pre_normal', {})
            key = f'{a.order.order_no}|{a.order.product_url}'
            if key not in cache:
                tmp: dict[str, object] = {}
                self._apply_normal_price(a, account, tmp)
                cache[key] = tmp
                self._pre_normal = cache
            pre_snap.update({k: v for k, v in dict(cache.get(key) or {}).items() if v})
        if (
            source.gift_unless_poison
            and not is_poison_seller(a.order.seller)
            and self.order_type_of(a.order, pre_snap or None) == 'gift'
        ):
            # 롯데온: 포이즌 외에는 '선물하기' 주문서로 들어간다(사용자 2026-09-27). 제주·도서산간·배대지처럼 직배·까대기로
            # 판정된 주문은 바로구매 주문서로 연다(실기 2026-09-30 제주 선물 불가)
            args['gift'] = True
            # 롯데ON 몰 주소의 '선물하기'는 "롯데백화점몰에서 구매" 확인창에 막혀 스냅샷이 75초 상한을 넘겨 버린다 —
            # 결과가 안 와서 아래 mall_no=2 재시도도 못 탔다(실기 2026-11-16 202611167CD0BC 4회 시간 초과).
            # 선물은 처음부터 롯데백화점몰(mall_no=2) 주소로 연다
            _sku = str(args.get('sku') or '')
            _pno = re.search(r'lotteon\.com/p/product/([A-Z]{2}\d+)', _sku)
            if source.key == 'lotteon' and _pno and 'mall_no=' not in _sku:
                args['sku'] = f'https://www.lotteon.com/p/product/{_pno.group(1)}?mall_no=2'
        elif (
            source.gift_unless_poison
            and not is_poison_seller(a.order.seller)
            and self._shipping_fn is not None
            and self.order_type_of(a.order, pre_snap or None) == 'direct'
        ):
            # 롯데온 직배 주문서: 기본배송지가 판매자 배송 불가 지역이면 1단계 '계속하기'가 막힌다 — 받는 곳을 미리 알려 줘
            # 스냅샷이 '변경' 목록에서 먼저 고르게 한다(실기 2026-10-07 아디다스 KA4340). 이름·주소만 넘긴다
            try:
                ship = self._shipping_fn(a.order.wave_key, 'direct')
            except (WaveError, AgentFailure):
                ship = {}
            if ship.get('name') and ship.get('address'):
                args['ship_name'] = ship['name']
                args['ship_address'] = ship['address']
        args.update(extra or {})
        # 롯데온 스냅샷은 경유(15초쯤)까지 하면 저장 스크립트 제한 75초를 넘긴다 — 경유는 여기서 먼저 지난다
        if (
            source.key == 'lotteon'
            and args.get('entry_url')
            and self._visit_lotteon_entry(str(args['entry_url']), account)
        ):
            args.pop('entry_url')
        # 이 실행에서 '롯데백화점몰 전용'으로 확인된 상품(아래 no-sheet 재시도가 기억해 둔다)은 처음부터 롯데백화점몰
        # 주소로 연다 — 옵션 다시 고르기·결제수단을 바꿔 다시 열 때마다 알림 화면을 두 번씩 거치지 않게
        known_sku = str(args.get('sku') or '')
        known_pno = re.search(r'lotteon\.com/p/product/([A-Z]{2}\d+)', known_sku)
        if (
            source.key == 'lotteon'
            and known_pno
            and 'mall_no=' not in known_sku
            and known_pno.group(1) in getattr(self, '_dept_mall_only', set())
        ):
            args['sku'] = f'https://www.lotteon.com/p/product/{known_pno.group(1)}?mall_no=2'
        check = snapshot_problem(
            a.order.option, lambda sel: self._selected_matches(sel, a.order.option)
        )
        base_check = probe_snapshot_problem(a.order.option, check) if probe else check
        goal = (
            f'상품 {a.order.sku} 페이지에서 주문 옵션 "{a.order.option or "(없음)"}" 을 골라 주문서(구매하기)까지 가서 '
            '원가(cost, 숫자)·선택지 목록(options, 고른 옵션 포함)·결제수단(methods)을 원래 키 그대로 돌려주고, '
            '주문서에 실제로 담긴 상품 옵션 글자를 selected 로 돌려준다(고른 버튼 이름이 아니라 주문서에서 되읽은 값). '
            '반드시 지킬 것: 옵션(사이즈·색상)을 실제로 고르지 못했으면 구매하기·바로구매 버튼을 절대 누르지 말고 '
            'options 만 돌려준다 — 옵션 없이 누르면 "옵션을 선택해 주세요" 경고창이 계정 수만큼 쏟아진다. '
            '구매 버튼은 옵션을 고른 뒤, 또는 옵션 선택창이 아예 없는 상품일 때만 누른다.'
            '상품 주소는 전달받은 sku의 정확한 상품 ID/URL만 사용한다. 모델번호로 상품 ID를 추측하거나 '
            '상품번호에 숫자를 붙여 후보 주소를 만들거나 새 탭으로 반복 탐색하지 않는다. 품절은 그대로 반환한다.'
        )

        def pick_failed(out: dict[str, object]) -> bool:
            # 선택지는 읽었는데 스크립트가 주문 옵션 글자로 못 골랐다(표기 차이: '화이트 S' ↔ 'White-SM')
            note = str(out.get('note') or '')
            return (
                bool(a.order.option)
                and not out.get('selected')
                and bool(out.get('options'))
                and note.startswith(
                    ('option ambiguous', 'option not matched', 'size not available')
                )
                # 색상이 안 맞는 것은 다시 열어도 같다 — 사이즈 글자로 다시 열면 다른 색을 사게 된다
                and '색상' not in note
            )

        snap = self.script_json(
            source.snapshot_script,
            args,
            goal=goal,
            check=lambda o: None if pick_failed(o) else base_check(o),
        )
        snap = self._finish_orders_wizard(snap, args)
        over_max = snapshot_qty_over_max(snap)
        if over_max is not None:
            # 한 번에 살 수 있는 수보다 많이 주문됐다 — 결제 전이다. 나눠 사면 소싱 주문번호가 둘이라 삼바에 한 건으로
            # 기록할 수 없으니 하네스가 임의로 쪼개지 않는다(사람이 정한다)
            raise AgentFailure(
                'needs_ai',
                f'롯데온 한 번에 최대 {over_max}개까지만 살 수 있다 — 주문 수량 {a.order.qty}개는 한 주문서로 못 산다'
                '(결제 전, 나눠 사기는 사람이 정한다)',
                FailReason.UNKNOWN,
            )
        if snapshot_sale_scheduled(snap):
            scheduled = re.sub(r'^\[\d+\] button\s*"?|"$', '', str(snap['sale_scheduled']))
            raise AgentFailure('needs_ai', f'판매 시작 전 — {scheduled}', FailReason.UNKNOWN)
        mall_sku = lotteon_dept_mall_url(source.key, snap, str(args.get('sku') or ''))
        if mall_sku:
            # '롯데백화점몰 전용 상품'은 롯데ON 몰 주소에서 '바로 구매하기'를 눌러도 "롯데백화점몰 전용 상품입니다. 롯데백화점몰
            # 이동 후 구매 가능합니다." 알림만 뜨고 주문서가 안 열린다(스냅샷 error no-sheet). 선물 주문은 처음부터 mall_no=2 로
            # 열지만 직배·까대기(바로구매)는 롯데ON 몰 주소 그대로라, 주문서 없이 배송지 단계로 넘어가 'order-tab-mismatch' 로
            # 멈췄다(실기 2026-12-01 20261130086059 나이키 394053-005 245 — 2회). 같은 상품을 롯데백화점몰 주소로 한 번만
            # 다시 연다 — 판매자(롯데백화점)·옵션·주문서 대조는 새 주소에서도 똑같이 거친다
            self.note(
                '상품 주소',
                '구매 버튼을 눌러도 주문서가 안 열렸다(롯데백화점몰 전용 상품 알림) — 롯데백화점몰(mall_no=2) 주소로 다시 연다',
            )
            self._close_product_tabs(account, str(snap.get('product_url') or args.get('sku') or ''))
            args = {**args, 'sku': mall_sku}
            snap = self.script_json(
                source.snapshot_script,
                args,
                goal=goal,
                check=lambda o: None if pick_failed(o) else base_check(o),
            )
            snap = self._finish_orders_wizard(snap, args)
            mall_pno = re.search(r'/p/product/([A-Z]{2}\d+)', mall_sku)
            if mall_pno and (snap.get('cost') is not None or snap.get('methods')):
                # 롯데백화점몰 주소에서 주문서가 열렸다 — 이 상품은 다음에도 그 주소부터 연다(실행 중 기억)
                dept_only: set[str] = getattr(self, '_dept_mall_only', set())
                dept_only.add(mall_pno.group(1))
                self._dept_mall_only = dept_only
        if pick_failed(snap):
            # 하네스의 옵션 매칭(규칙·AI)이 하나로 정하면 그 선택지 글자로 한 번만 다시 연다
            # (실기 2026-09-28: AI 가 White-SM 으로 맞췄는데 스크립트에는 계속 '화이트 S' 를 줬다)
            options = [str(o) for o in (snap.get('options') or [])]  # type: ignore[union-attr]
            live = [m for m in self._match_options(options, a.order.option) if '품절' not in m]
            chosen: str | None = None
            if len(live) == 1:
                chosen = live[0]
            elif len(live) > 1:
                # 후보가 여럿이면 여기서 모델이 고른다 — 뒤에서 골라 봐야 주문서(결제수단·원가)가 없어 card_missing 으로
                # 끝났다(실기 2026-10-04 롯데온 'SLT(SLATE) FREE NM2DR50B' → 후보 'SLT(SLATE) ONE'·'SLT(SLATE)'·'ONE')
                picked = self.decide_once(
                    f'{a.rules}\n\n주문 {a.order.order_no} 의 SKU {a.order.sku} 에 맞는 옵션을 고르라.\n'
                    f'후보(주문 옵션과 맞는 것만): {live}',
                    Decision,
                )
                resolved = resolve_choice(picked.choice, live)
                if resolved is not None:
                    chosen = resolved
                    self.note('옵션 선택', f'{resolved} — {picked.reason}')
            if chosen:
                # 선택지 글자에 붙은 가격·재고('090 41,480 7개 남음')는 옵션 이름이 아니다 — 스크립트가 가격 조각 '41,480' 으로
                # 같은 가격의 첫 옵션(080)을 골라 주문서가 다른 사이즈로 열렸다(실기 2026-11-15 롯데온 나이키 2건)
                chosen = re.sub(r'\s+[\d,]{4,}\s*원?(?:\s.*)?$', '', chosen).strip() or chosen
                # 고른 값이 사이즈뿐('003(95)')이면 주문 옵션의 색('SKB/초콜릿향')을 앞에 붙여 넘긴다 — 색·사이즈 2단 선택에서
                # 색 칸을 못 맞춰 첫 색(XFJ 크림)으로 결제했다(실기 2026-11-15 롯데온 라코스테 21315226309723299)
                if (
                    a.order.option
                    and not re.search(r'[가-힣]{2,}|[A-Za-z]{3,}', re.sub(r'\([^)]*\)', '', chosen))
                    # 한글 색 이름('블랙')만 있으면 붙이지 않는다 — 상품정보 줄('색상 블랙 치수 90~110')이 선택지로 잡혀 110 이 골라졌다
                    and re.search(r'(?<![A-Za-z0-9])[A-Z]{3}(?=/|\s|$)', str(a.order.option))
                ):
                    chosen = f'{a.order.option} {chosen}'
            if chosen and chosen != a.order.option:
                self.note('옵션 재선택', mask_text(f'[{a.order.option}] → [{chosen}] 로 다시 연다'))
                reselected: dict[str, str] = getattr(self, '_reselected', {})
                reselected[str(a.order.option)] = chosen
                self._reselected = reselected
                if snap.get('product_tab'):
                    self._close_product_tabs(account, str(snap.get('product_url') or ''))
                snap = self.script_json(
                    source.snapshot_script, {**args, 'size': chosen}, goal=goal, check=base_check
                )
                snap = self._finish_orders_wizard(snap, {**args, 'size': chosen})
        if snapshot_login_required(snap) and source.key == 'lotteon':
            raise AgentFailure(
                'needs_ai', '롯데온 상품 또는 주문서가 로그인을 요구함 — 비밀번호 재입력 안 함',
                FailReason.PERMISSION_DENIED,
            )
        if snapshot_login_required(snap) and snap.get('login_popup'):
            # 바로구매가 띄운 로그인 팝업에서 키마스터 계정으로 로그인하고 한 번만 다시 연다
            # (실기 2026-11-03 4085 신세계백화점: 홈·도메인 로그인됨인데도 바로구매가 팝업을 띄움 — 선물 진입과 같은 처리)
            self.note('로그인', f'{account}: 바로구매 로그인 팝업에서 로그인한다')
            self.tool('switch_tab', id=str(snap.get('login_popup')))
            out = self.tool('login', accountLabel=account).strip()
            if out.startswith(LOGIN_SUBMITTED):
                self.tool('wait', ms=_LOGIN_SETTLE_MS)
            self.note('로그인', f'{account}: 팝업 로그인 결과 {mask_text(out[:60])}')
            # 스냅샷은 상품 탭 id 를 돌려주지 않는다 — 주소로 닫고 새로 연다(선물 진입과 같음)
            self._close_product_tabs(account, str(snap.get('product_url') or ''))
            snap = self.script_json(source.snapshot_script, args, goal=goal, check=base_check)
        if snapshot_login_required(snap) and self._login_product_host(
            account, str(snap.get('product_url') or '')
        ):
            # 홈(pay.ssg.com)은 로그인돼 있는데 상품 도메인(shinsegaemall.ssg.com)은 따로 로그인해야 했다 — 그 도메인에서
            # 로그인한 뒤 한 번 더 연다(실기 2026-10-01 SSG 신세계몰 상품: 바로구매가 로그인 팝업을 띄움)
            if snap.get('product_tab'):
                self._close_product_tabs(account, str(snap.get('product_url') or ''))
            snap = self.script_json(source.snapshot_script, args, goal=goal, check=base_check)
        elif snapshot_login_required(snap) and 'siteNo=6009' in str(snap.get('product_url') or ''):
            # 신세계백화점 상품은 같은 호스트(www.ssg.com)여도 siteNo=6009 로 열면 로그인이 풀려 있을 수 있다 — 홈에서 다시
            # 로그인하고 한 번 더 연다(실기 2026-10-07 다이나핏 M: login_required 로 끝남, L 은 통과)
            self.note('로그인', f'{account}: 신세계백화점 상품이 로그인을 요구해 다시 로그인한다')
            if snap.get('product_tab'):
                self._close_product_tabs(account, str(snap.get('product_url') or ''))
            self._login_as(account)
            snap = self.script_json(source.snapshot_script, args, goal=goal, check=base_check)
        if snap.get('product_tab'):
            # 주문서가 안 열리면 스크립트는 사이트 알림(구매 한도 등)이 결과에 붙도록 상품 탭을 남긴다 — 여기서 닫는다
            self._close_product_tabs(account, str(snap.get('product_url') or ''))
        blocked = blocked_failure(snap, f'상품 확인 {account}')
        if blocked:
            raise blocked
        if snap.get('error') == 'seller-not-allowed':
            # 판매자가 정해진 곳(롯데백화점)이 아니다 — 품절이 아니라 '여기서 못 사는 상품'이다. 근거(판매자)를 남기고 멈춘다
            raise AgentFailure(
                'needs_ai',
                mask_text(
                    f'판매자가 {source.required_seller} 이(가) 아니다(읽은 판매자: {str(snap.get("seller") or "-")[:40]}) — 사지 않는다'
                ),
                FailReason.UNKNOWN,
            )
        if snap.get('error') == 'seller-read-failed' and '/member/login' in str(snap.get('product_url') or ''):
            # 판매자 칸이 아니라 롯데온 로그인 화면을 읽은 것이다(실기 2026-11-29 21315232161013299: 롯데백화점 몰 상품은
            # 구매 진입에서 재로그인을 요구해 login/common 이 떴다). 비밀번호는 하네스가 넣지 않는다 — 사람이 주문 프로필에서 로그인한다
            raise AgentFailure(
                'needs_ai',
                f'{account}: 롯데온이 구매 진입에서 로그인 화면을 띄웠다 — 주문 프로필({account})에서 사람이 로그인해야 한다(비밀번호는 하네스가 입력하지 않는다)',
                FailReason.PERMISSION_DENIED,
            )
        if snap.get('error') == 'seller-read-failed':
            failed_url = str(a.order.product_url or '')
            listing_url = (
                lotteon_listing_url(failed_url, a.order.sku) if source.key == 'lotteon' else None
            )
            if listing_url:
                # 삼바에 저장된 묶음 주소(PD…)가 죽었다('상품정보가 없습니다') — 상품명에 적힌 그 상품의 번호(LE…) 주소로 한 번만
                # 다시 연다. 판매자(롯데백화점)·옵션·주문서 대조는 새 주소에서도 똑같이 거친다. 주문의 상품 주소를 바꿔 두어
                # 뒤 단계(정가 읽기·옵션 다시 고르기·몰 주소 재시도)도 살아 있는 주소를 쓰게 한다 — 바꾼 뒤에는 주소 번호가
                # 상품명 번호와 같아 다시 이 길로 오지 않는다(실기 2026-11-30 3485364073 2915079836 나이키 FJ6040 270)
                self.note(
                    '상품 주소',
                    mask_text(
                        f'{failed_url} 에서 판매자를 못 읽었다(페이지 제목: {str(snap.get("product_name") or "-")[:40]}) — '
                        f'상품명에 적힌 상품번호 주소 {listing_url} 로 다시 연다'
                    ),
                )
                self._close_product_tabs(account, str(snap.get('product_url') or failed_url))
                a.order.product_url = listing_url
                retry_extra = {k: v for k, v in (extra or {}).items() if k != 'sku'}
                return self._snapshot_once(a, account, retry_extra or None, probe)
            raise AgentFailure(
                'needs_ai',
                mask_text(
                    '판매자를 읽지 못했다 — 다른 판매자로 확정하지 않고 구매하지 않는다'
                    f'(연 주소: {failed_url[-60:] or "-"}, 페이지 제목: {str(snap.get("product_name") or "-")[:40]})'
                ),
                FailReason.UNKNOWN,
            )
        if snap.get('error') in ENTRY_ERRORS:
            # 다나와 경유 도착에 제휴(ReferCode)가 없거나 다른 상품이 떴다 — 그대로 사면 규칙 위반이다(H몰 직접 진입 금지)
            raise AgentFailure(
                'needs_ai',
                mask_text(
                    f'진입 경로 확인 실패({snap.get("error")}): {str(snap.get("note") or "")[:100]}'
                ),
                FailReason.UNKNOWN,
            )
        if snap.get('already_ordered') or snap.get('existing_order_no'):
            # 그 소싱 주문이 이미 다른 삼바 주문에 기입돼 있으면 중복이 아니라 "같은 상품을 또 산 다른 고객"이다
            # (실기 2026-10-04 ABC 반스 265: 아침에 다른 주문으로 산 기록을 보고 새 주문을 멈췄다)
            known = self._known_sourcing_numbers()
            existing = str(snap.get('existing_order_no') or '')
            if existing and known is not None and existing in known:
                self.note(
                    '중복 확인',
                    f'소싱 주문 {existing} 은 이미 다른 삼바 주문에 기입된 것 — 이 주문은 새로 산다',
                )
                snap = {**snap, 'already_ordered': False, 'existing_order_no': None}
            else:
                return snap  # 중복 구매 흔적 — 정돈·견적 없이 호출부가 바로 거절한다
        limit = snapshot_purchase_limit(snap)
        if limit:
            raise AgentFailure('fail', f'{account}: {limit}', FailReason.OUT_OF_STOCK)
        if snapshot_login_required(snap):
            # 이 계정은 견적에서 빠진다(다른 계정 세션으로 대신 견적하지 않는다 — 실기 2026-09-25)
            raise AgentFailure(
                'needs_ai',
                f'{account}: 로그인이 안 돼 있어 견적 못 함({snap.get("note") or snap.get("error")})',
                FailReason.PERMISSION_DENIED,
            )
        if source_of(self.spec.name).order_prep and _as_float(snap.get('cost')) > 0:
            own_tab = (
                self._own_order_form_tab(account)
                if source_of(self.spec.name).key == 'musinsa'
                else False
            )
            if own_tab is None:
                # 구매하기가 이 계정의 주문서를 열지 못했다(옵션 품절·선택 실패 등). 정돈 스크립트가 다른 탭의 주문서
                # (사람이 열어 둔 탭·다른 상품 주문서)를 읽어 '쿠폰 미적용 의심'으로 거짓 멈춤이 났다
                # (실기 2026-12-08 20261207093024: 4계정 모두 남의 주문서 65,180원을 읽음)
                snap['order_form_missing'] = True
                self.note('주문서', f'{account}: 이 계정 주문서 탭이 없다 — 쿠폰 정돈을 건너뛰고 옵션부터 확인한다')
            else:
                if isinstance(own_tab, str) and not snap.get('order_tab'):
                    # 결제수단 견적·무신사페이 카드 견적·배송지 스크립트가 사람이 연 주문서 탭(65,180원)을 읽지 않게
                    # 이 계정의 주문서 탭을 못 박는다(실기 2026-12-08: 가짜 마진 -86.5% 로 자동 취소중)
                    snap['order_tab'] = own_tab
                self._order_prep(account, snap)
        # 결제수단 견적은 계정을 고른 뒤 한 번만(_buy) — 계정 비교 중에는 쿠폰 반영 총액만 본다
        if source_of(self.spec.name).normal_price and snap.get('normal_price') is None:
            self._apply_normal_price(a, account, snap)
        if source.key == 'musinsa':
            self._add_selected_to_options(a, snap)
        return snap

    def _add_selected_to_options(self, a: Assignment, snap: dict[str, object]) -> None:
        """2단 옵션(색상 → 사이즈) 상품은 선택지 목록에 첫 단계(색상 'Black')만 읽힌다 — 주문서에 실제로 담긴 옵션이
        주문 옵션과 맞으면 그 글자를 선택지에 더한다.

        안 그러면 '블랙/BLK L/XL' 주문이 선택지 ['Black'] 에 사이즈 글자가 없다는 이유로 '옵션 불일치' 가 되어,
        스크립트가 이미 'BLK Black · L/XL' 을 주문서에 맞게 담았는데도 모든 계정이 불가로 멈췄다
        (실기 2026-12-09 무신사 룰루레몬 패스트 앤 프리 러닝 벨트 21315236097623299).
        주문서 옵션과 주문 옵션의 대조(_selected_matches)는 그대로 통과해야 하므로 다른 옵션을 받아들이지는 않는다.
        """
        wanted = a.order.option
        selected = str(snap.get('selected') or '').strip()
        if not wanted or not selected or snap.get('order_form_missing') or snap.get('error'):
            return
        options = [str(o) for o in (snap.get('options') or [])]  # type: ignore[union-attr]
        if not options or matching_options(options, wanted):
            return
        if not self._selected_matches(selected, wanted):
            return
        if selected in options:
            # 선택지에 이미 같은 글자가 있으면 또 더하지 않는다(중복 줄이 '후보 하나' 판정을 깬다)
            return
        self.note(
            '옵션 목록',
            mask_text(f'선택지 {options[:4]} 에는 없지만 주문서에 맞게 담긴 옵션 [{selected}] 을 후보에 더한다'),
        )
        snap['options'] = [*options, selected]

    def _mall_route_snapshot(self, a: Assignment, account: str) -> dict[str, object]:
        """지정 몰 상품(mall_item)·진입 경로(route_compare) 스냅샷 — SSG(사용자 2026-09-27).

        1) 주문 링크가 지정 몰(신세계몰, allow_department 면 신세계백화점까지)이면 그 상품으로 경로 스냅샷을 한다.
        2) 아니면(또는 스크립트가 not_shinsegaemall 로 멈추면) 같은 모델의 신세계몰 상품을 찾아 싼 순서로 스냅샷해
           주문 옵션이 맞는 첫 후보로 간다 — 상품번호·상품명은 그 후보 값이다. 그 뒤 경로 스냅샷(애드픽)을 한다.
        봇 차단을 부르지 않게 SSG 페이지 요청을 줄인다 — 기본은 애드픽 경로 스냅샷 하나.
        """
        source = source_of(self.spec.name)
        snap: dict[str, object] | None = None
        if (
            not source.mall_item
            or is_mall_url(a.order.product_url, source.allow_department)
            or mall_unknown_url(a.order.product_url)
        ):
            try:
                snap = (
                    self._route_compare(a, account, None)
                    if source.route_compare
                    else self._snapshot_once(a, account)
                )
            except AgentFailure as e:
                # www.ssg.com 만 막히고 신세계몰 도메인은 열리는 때가 있다(실기 2026-10-01 edelvise06 프로필) —
                # 몰을 모르는 주소가 막히면 신세계몰에서 같은 상품을 찾아 산다
                if not (
                    source.mall_item
                    and mall_unknown_url(a.order.product_url)
                    and e.fail_reason == FailReason.CAPTCHA
                ):
                    raise
                self.note(
                    '신세계몰 상품',
                    '주문 링크(www.ssg.com)가 차단 화면 — 신세계몰에서 같은 모델을 찾는다',
                )
                snap = {'error': NOT_MALL_ERROR}
            if snap.get('error') == NOT_MALL_ERROR:
                if not source.mall_item:
                    raise AgentFailure(
                        'needs_ai',
                        '지정 몰 상품이 아니다(신세계몰 아님) — 사람이 같은 상품을 찾는다',
                        FailReason.UNKNOWN,
                    )
                self.note(
                    '신세계몰 상품',
                    '주문 링크가 신세계몰 상품이 아니다 — 같은 모델을 신세계몰에서 찾는다',
                )
                snap = None
        picked: dict[str, object] | None = None
        if snap is None:
            extra: dict[str, object] | None = (
                {'route': DIRECT_ROUTE} if source.route_compare else None
            )
            a, snap, picked = self._mall_item_snapshot(a, account, extra)
            if source.route_compare:
                snap = self._route_compare(a, account, snap)
        if picked is not None:
            snap['product_no'] = str(picked.get('item_id'))
            snap['product_name'] = str(picked.get('name') or '') or snap.get('product_name')
            snap['mall_item_url'] = str(picked.get('url'))
        return snap

    def _mall_item_snapshot(
        self, a: Assignment, account: str, extra: dict[str, object] | None
    ) -> tuple[Assignment, dict[str, object], dict[str, object]]:
        """같은 모델의 신세계몰 상품(`<key>_find_mall_item`)을 싼 순서로 스냅샷해 주문 옵션이 맞는 첫 후보를 고른다.

        (그 후보 상품 주소로 바꾼 작업, 스냅샷, 후보)를 돌려준다. 모델코드는 상품명(삼바 sku)에서 읽는다.
        후보가 없거나 모두 안 맞으면 사람에게 — 신세계몰이 아닌 곳에서는 사지 않는다.
        """
        source = source_of(self.spec.name)
        # 대체 판매처로 넘긴 작업은 품번을 옵션으로 준다 — 상품명의 첫 코드가 다른 몰 상품번호(LE…)일 수 있다
        # (실기 2026-11-05 750467336257563: 'LE1222320716' 으로 신세계몰을 찾아 없다고 멈췄다, 품번은 NS86R62A)
        model = str(a.options.get('model') or '').strip() or model_code_of(a.order.sku)
        if not model:
            raise AgentFailure(
                'needs_ai',
                mask_text(
                    f'주문 링크가 신세계몰 상품이 아닌데 상품명에서 모델코드를 못 찾았다: {a.order.sku[:60]}'
                ),
                FailReason.UNKNOWN,
            )
        self.step(f'{self.spec.name}: 신세계몰 같은 상품 찾기({model})')
        out = self.script_json(
            source.mall_item_script,
            {'model': model, 'profile': account},
            goal=(
                f'신세계몰 검색에서 모델코드 {model} 상품을 모아 '
                '{ok, model, items:[{item_id, url, name, price}]} 로 돌려준다(가격 오름차순). 결제·주문은 하지 않는다.'
            ),
            check=lambda o: (
                None
                if isinstance(o.get('items'), list) or o.get('error') == BLOCKED_ERROR
                else f'후보 목록(items)이 없다: note={o.get("note")}'
            ),
        )
        blocked = blocked_failure(out, '신세계몰 상품 찾기')
        if blocked:
            raise blocked
        items = mall_candidates(out.get('items'))
        if not items:
            raise AgentFailure(
                'needs_ai',
                f'신세계몰에 같은 모델({model}) 상품이 없다 — 사람이 확인한다',
                FailReason.UNKNOWN,
            )
        misses: list[str] = []
        for item in items[:MALL_ITEM_TRIES]:
            order = a.order.model_copy(update={'product_url': str(item['url'])})
            cand = a.model_copy(update={'order': order})
            snap = self._snapshot_once(cand, account, extra, probe=True)
            if snap.get('already_ordered') or snap.get('existing_order_no'):
                return cand, snap, item  # 중복 구매 흔적 — 호출부가 거절한다
            why = self._unusable(cand, snap)
            if why is None:
                self.note(
                    '신세계몰 상품',
                    mask_text(
                        f'{item["item_id"]} {str(item.get("name") or "")[:40]} — 주문 옵션 맞음(후보 {len(items)}개)'
                    ),
                )
                return cand, snap, item
            misses.append(f'{item["item_id"]}: {why}')
            self.note('신세계몰 상품', mask_text(f'{item["item_id"]}: 불가({why})'))
        raise AgentFailure(
            'needs_ai',
            mask_text(
                f'신세계몰 같은 모델({model}) 후보에 주문 옵션이 맞는 상품이 없다 — {"; ".join(misses)[:200]}'
            ),
            FailReason.UNKNOWN,
        )

    def _unusable(self, a: Assignment, snap: dict[str, object]) -> str | None:
        """이 스냅샷으로 살 수 없는 사유(스크립트 오류·주문 옵션 없음·주문서 옵션 불일치·원가 없음). 살 수 있으면 None."""
        if snap.get('error'):
            return f'{snap.get("error")}: {str(snap.get("note") or "")[:60]}'
        option = a.order.option
        if option:
            options = [str(o) for o in (snap.get('options') or [])]  # type: ignore[union-attr]
            if not self._match_options(options, option):
                return f'주문 옵션 없음·품절(선택지 {options[:6]})'
            selected = str(snap.get('selected') or '').strip()
            if not (selected and self._selected_matches(selected, option)):
                return f'주문서 옵션 불일치({selected or "모름"})'
        if _as_float(snap.get('cost')) <= 0:
            return f'원가 못 읽음({snap.get("note")})'
        return None

    def _route_quotes(
        self, a: Assignment, account: str, wanted: list[str]
    ) -> list[dict[str, object]]:
        """진입 경로 견적(`<key>_route_quotes`) — 경로마다 진입 주소를 받는다. 못 읽으면 빈 목록(직접 경로로 산다)."""
        source = source_of(self.spec.name)
        args: dict[str, object] = {
            'sku': a.order.product_url or '',
            'name': a.order.sku,
            'profile': account,
            'routes': wanted,
        }
        if source.allow_department:
            args['allow_department'] = True
        # 다나와·애드픽 경로는 같은 SSG 상품번호(itemId)만 고른다 — 몰(신세계몰 줄)로 또 거르지 않는다
        # (사용자 2026-11-10 "다나와에서 찾는데 신세계몰로 제한하는게 말이되냐")
        args['any_mall'] = True
        self.step(f'{self.spec.name}: 진입 경로 견적({", ".join(wanted)})')
        try:
            out = self.script_json(
                source.route_quotes_script,
                args,
                goal=(
                    f'같은 상품(itemId)을 경로 {wanted} 로 열어 '
                    '{ok, routes:[{route, entry_url, mall_ok, same_item, sold_out, percent}]} 로 돌려준다. '
                    '결제·주문·로그인은 하지 않는다.'
                ),
                check=lambda o: (
                    None
                    if isinstance(o.get('routes'), list) or o.get('error') == BLOCKED_ERROR
                    else f'경로 목록(routes)이 없다: note={o.get("note")}'
                ),
            )
        except AgentFailure as e:
            self.note('경로 비교', mask_text(f'경로 견적 실패({e.reason[:60]}) — 직접 경로로 산다'))
            return []
        blocked = blocked_failure(out, '진입 경로 견적')
        if blocked:
            raise blocked
        routes = usable_routes(out.get('routes'), wanted)
        raw = out.get('routes')
        for r in raw if isinstance(raw, list) else []:
            if isinstance(r, dict) and r not in routes:
                self.note(
                    '경로 비교',
                    mask_text(
                        f'{r.get("route")}: 못 씀({str(r.get("note") or "진입 불가·몰 아님·품절")[:60]})'
                    ),
                )
        return routes

    def _route_compare(
        self, a: Assignment, account: str, first: dict[str, object] | None
    ) -> dict[str, object]:
        """진입 경로(기본 애드픽 하나)로 스냅샷해 주문서 원가(결제액 − 애드픽 적립)가 가장 싼 경로의 주문서를 남긴다.

        first 는 이미 만든 직접 경로 주문서(신세계몰 후보 시험)다 — 있으면 비교에 넣는다. 경로를 하나도 못 쓰면
        직접 경로로 산다. 같은 원가면 앞 경로(직접). 경로는 쿠키로 기록되고 마지막 진입이 덮어쓰므로
        이긴 경로가 마지막으로 연 경로가 아니면 그 경로로 다시 들어가 주문서를 새로 만든다.
        """
        source = source_of(self.spec.name)
        if first is not None and (
            first.get('already_ordered')
            or first.get('existing_order_no')
            or self._unusable(a, first)
        ):
            return first  # 살 수 없는 상품이면 경로를 볼 것도 없다 — 호출부가 사유를 판단한다
        wanted = list(source.routes or ROUTES_DEFAULT)
        tried: list[tuple[str, dict[str, object], dict[str, object]]] = []
        direct: dict[str, object] = {'route': DIRECT_ROUTE}
        if first is not None:
            tried.append((DIRECT_ROUTE, first, direct))
        elif DIRECT_ROUTE in wanted:
            first = self._snapshot_once(a, account, direct)
            if first.get('error') or self._unusable(a, first):
                return first
            tried.append((DIRECT_ROUTE, first, direct))
        # 경로 주문서는 받았는데 상품 사유(옵션 없음·품절)로 못 쓰면 그것을 돌려준다 — 직접 경로로 또 열지 않는다
        product_miss: dict[str, object] | None = None
        others = [r for r in wanted if r != DIRECT_ROUTE]
        for r in self._route_quotes(a, account, others) if others else []:
            route = str(r['route'])
            extra: dict[str, object] = {'route': route, 'entry_url': str(r['entry_url'])}
            percent = _as_float(r.get('percent'))
            if percent > 0:
                extra['adpick_percent'] = percent
            try:
                snap = self._snapshot_once(a, account, extra, probe=True)
            except AgentFailure as e:
                if e.fail_reason is FailReason.CAPTCHA:
                    raise  # 봇 차단 — 다른 경로도 막힌다. 사람에게
                self.note('경로 비교', mask_text(f'{route}: 불가({e.reason[:60]})'))
                continue
            if (
                snap.get('error') == NOT_MALL_ERROR
                or snap.get('already_ordered')
                or snap.get('existing_order_no')
            ):
                return snap  # 지정 몰 아님(호출부가 같은 상품을 찾는다)·중복 구매 흔적(호출부가 거절한다)
            why = self._unusable(a, snap)
            if why:
                self.note('경로 비교', mask_text(f'{route}: 불가({why})'))
                if not snap.get('error') and product_miss is None:
                    product_miss = snap
                continue
            if route == ADPICK_ROUTE and percent > 0 and not snap.get('adpick_rate'):
                snap['adpick_rate'] = percent  # 스크립트와 같은 % 단위
            tried.append((route, snap, extra))
        if not tried:
            if product_miss is not None:
                return product_miss
            self.note('경로 비교', '쓸 수 있는 경로가 없다 — 직접 경로로 산다')
            first = self._snapshot_once(a, account, direct)
            if first.get('error') or self._unusable(a, first):
                return first
            tried.append((DIRECT_ROUTE, first, direct))
        costs = ' · '.join(f'{name} {route_cost(sn):,.0f}' for name, sn, _ in tried)
        # 결제액이 같으면 애드픽 경로(적립은 원가 밖 수익) — 그다음은 앞 것(직접 경로)
        route, snap, extra = min(tried, key=lambda t: (route_cost(t[1]), t[0] != ADPICK_ROUTE))
        if snap is not tried[-1][1]:
            again = self._snapshot_once(a, account, extra)
            why = self._unusable(a, again)
            if why:
                raise AgentFailure(
                    'needs_ai',
                    mask_text(f'이긴 경로({route})로 다시 들어가 주문서를 못 만들었다: {why}'),
                    FailReason.UNKNOWN,
                )
            if not again.get('adpick_rate') and snap.get('adpick_rate'):
                again['adpick_rate'] = snap['adpick_rate']
            snap = again
        self.note('경로 비교', f'{costs} → {route}')
        snap['route'] = route
        self._apply_adpick(snap)
        return snap

    def _apply_adpick(self, snap: dict[str, object]) -> None:
        """애드픽 경로 적립을 원가에 한 번 넣는다 — cost = 결제액 − 적립, reward 에 적립 가산.

        결제수단 견적(_apply_payment_quotes)이 cost·reward 를 견적 값으로 덮어쓰면 거기서 줄마다 다시 더한다.
        """
        reward = adpick_reward_of(snap)
        if reward <= 0:
            return
        # 애드픽·샵백 적립은 원가에 넣지 않는다(사용자 2026-09-27) — 적립 예정액만 남긴다
        snap['adpick_reward'] = reward
        self.note('애드픽 적립', f'{reward:,.0f}원 예정 — 원가에는 넣지 않는다')

    def _close_order_tabs(self, account: str) -> None:
        """열린 주문서·결제 탭을 닫는다(이 레인에서 보이는 것만). 못 닫아도 스냅샷은 이어 간다."""
        try:
            self.tool('run_js', code=_CLOSE_ORDER_TABS_JS, safety='no_pay')
        except AgentFailure as e:
            self.note('주문서 정리', mask_text(f'{account}: 열린 주문서 못 닫음({e.reason[:60]})'))

    def _close_lotteon_sheets(self, account: str) -> None:
        """이 계정 프로필의 롯데온 주문서 탭을 모두 닫는다 — 결제 단계는 브라우저 전체에서 이 계정 주문서가 하나일 때만
        결제한다(payer). 레인 안 탭만 닫는 _close_order_tabs 로는 남아 '주문서 탭 2개'로 멈췄다(실기 2026-11-10)."""
        try:
            for t in json.loads(self.tool('list_tabs')):
                if (
                    isinstance(t, dict)
                    and 'orderSheet' in str(t.get('url') or '')
                    and same_profile(t.get('profile'), account)
                ):
                    self.tool('close_tab', id=str(t.get('id')))
        except (AgentFailure, ValueError) as e:
            self.note('주문서 정리', mask_text(f'{account}: 롯데온 주문서 못 닫음({str(e)[:60]})'))

    def _visit_lotteon_entry(self, entry_url: str, account: str) -> bool:
        """적립 경유 주소를 그 계정 프로필로 열어 롯데온에 닿을 때까지 기다린다. 못 닿으면 False(스냅샷이 경유한다).

        실기 2026-12-16 3487999214: 스냅샷 안에서 경유하면 앱이 느릴 때 75초를 넘겨 6번 연속 시간 초과했다.
        """
        opts = json.dumps({'url': entry_url, 'profile': account}, ensure_ascii=False)
        code = (
            f'await tabs.open({opts}); const end = Date.now() + 24000; '
            'while (Date.now() < end) { '
            r"if (/^https:\/\/([a-z0-9-]+\.)*lotteon\.com([\/?#]|$)/i.test(await page.url())) "
            "return 'entry-ok'; await sleep(1000) } return 'entry-wait'"
        )
        try:
            return 'entry-ok' in self.tool('run_js', code=code, safety='no_pay')
        except AgentFailure as e:
            self.note('진입 경로', mask_text(f'{account}: 경유를 먼저 못 열었다({e.reason[:60]})'))
            return False

    def _close_product_tabs(self, account: str, product_url: str) -> None:
        """이 레인에 남은 그 상품 탭을 닫는다(같은 스크립트를 재시도했으면 여럿일 수 있다). 못 닫아도 이어 간다."""
        if not product_url.startswith('http'):
            return
        code = (
            f'const u = {json.dumps(product_url)}; '
            "for (const t of await tabs.list()) { if ((t.url || '').startsWith(u)) "
            '{ try { await tabs.close(t.id) } catch (e) {} } } return "ok"'
        )
        try:
            self.tool('run_js', code=code, safety='no_pay')
        except AgentFailure as e:
            self.note('상품 탭 정리', mask_text(f'{account}: 못 닫음({e.reason[:60]})'))

    def _download_coupons(self, a: Assignment, account: str) -> None:
        """상품 페이지 '쿠폰받기'로 이 계정이 받을 수 있는 쿠폰을 먼저 받는다. 실패해도 구매는 이어 간다(근거만 남긴다)."""
        self.step(f'{self.spec.name}: 쿠폰 받기({account})')
        try:
            out = self.script_json(
                source_of(self.spec.name).coupon_download_script,
                {'sku': product_ref(self.spec.name, a.order), 'profile': account},
                goal=(
                    '계정 profile 로 상품 페이지를 열어 "쿠폰받기"(또는 쿠폰 레이어의 모두 받기)를 눌러 받을 수 있는 '
                    '쿠폰을 모두 받고 레이어를 닫은 뒤 {ok:true, clicked, issued(발급된 할인액 목록)} 를 돌려준다. '
                    '쿠폰받기 버튼이 없으면 {ok:true, clicked:false}.'
                ),
                check=lambda o: None if o.get('ok') else f'쿠폰 받기 실패: {o.get("note")}',
            )
        except AgentFailure as e:
            self.note('쿠폰 받기', mask_text(f'{account}: 못 함({e.reason[:80]})'))
            return
        issued = [str(x) for x in (out.get('issued') or [])]  # type: ignore[union-attr]
        self._issued = {**getattr(self, '_issued', {}), account: issued}
        if out.get('clicked'):
            self.note('쿠폰 받기', f'{account}: 받음 {issued}')

    def _apply_normal_price(self, a: Assignment, account: str, snap: dict[str, object]) -> None:
        """소싱처 정가(`<key>_normal_price`)를 스냅샷에 싣는다. 못 읽으면 None 으로 두고 근거만 남긴다."""
        try:
            out = self.script_json(
                source_of(self.spec.name).normal_price_script,
                {'sku': product_ref(self.spec.name, a.order), 'profile': account},
                goal='상품의 정상가(할인 전 판매가, normal_price 숫자)를 읽어 돌려준다.',
                check=lambda o: (
                    None
                    if _as_float(o.get('normal_price')) > 0
                    else '정상가(normal_price)를 못 읽음'
                ),
            )
        except AgentFailure as e:
            self.note('정가', mask_text(f'못 읽음({e.reason[:80]})'))
            return
        price = _as_float(out.get('normal_price'))
        head = str(out.get('product_head') or '')
        if head:
            snap['product_head'] = head
        if price > 0:
            snap['normal_price'] = price
            self.note('정가', f'{price:,.0f}원')

    def _prep_problem(self, account: str, o: dict[str, object]) -> str | None:
        """주문서 정돈 결과 검사. 다시 확인 중인 계정은 받은 쿠폰이 실제로 적용됐는지도 본다."""
        if _total_unread_with_points(o):
            return (
                f'정돈 실패: {TOTAL_UNREAD_WITH_POINTS}'
                f'(ok={o.get("ok")}, total={o.get("total")}, note={o.get("note")})'
            )
        points_only = _is_zero_total(o.get('total')) and _as_float(o.get('points_used')) > 0
        if not (o.get('ok') and (_as_float(o.get('total')) > 0 or points_only)):
            return f'정돈 실패(ok={o.get("ok")}, total={o.get("total")}, note={o.get("note")})'
        # 스크립트가 돌려준 값을 화면 값과 대조한다 — "쿠폰 적용"이라 보고하고 실제로는 안 붙은 경우를 잡는다
        # (실기 2026-09-25 로라로라: 쿠폰 13,110+4,580 적용 보고, 화면 할인 10,460 · 쿠폰 버튼 '쿠폰 사용' 그대로)
        lie = prep_screen_mismatch(o)
        if lie:
            return lie
        target = getattr(self, '_expect_cost', {}).get(account)
        cost = _as_float(o.get('total')) + _as_float(o.get('points_used'))
        # 이 작업에서 이미 AI 가 '계정마다 쿠폰이 실제로 다르다(스크립트 문제 아님)'고 봤으면 다시 수리하지 않는다
        # (실기 2026-09-25: 계정마다 수리를 새로 돌려 주문 1건에 20분 넘게 걸렸다 — 결과는 매번 genuine)
        genuine = getattr(self, '_repair_genuine', set())
        if source_of(self.spec.name).order_prep_script in genuine:
            return None
        # 이 계정이 이번에 받은 쿠폰이 없거나, 받은 쿠폰 중 가장 큰 금액 이상이 이미 적용됐으면 비싼 건 실제 차이다
        # — 수리하지 않는다(실기 2026-09-25: 쿠폰 없는 계정마다 수리를 돌려 결과는 늘 genuine, 작업당 수 분 낭비)
        issued = [
            _as_float(str(x).replace(',', ''))
            for x in getattr(self, '_issued', {}).get(account, [])
        ]
        applied = _as_float(o.get('coupon')) + _as_float(o.get('cart_coupon'))
        if not issued or applied >= max(issued):
            return None
        if target and cost > target:
            return (
                f'이 계정은 쿠폰을 받았는데 비교액(결제+사용 적립금) {cost:,.0f}원이 '
                f'다른 계정 {target:,.0f}원보다 높다 — '
                '주문서 쿠폰 선택(쿠폰 사용·쿠폰 변경)에서 받은 쿠폰을 적용하고 적용액을 coupon 으로 돌려줘라. '
                '정말 적용 불가면 화면 근거를 남겨라'
            )
        return None

    def _pin_musinsa_product_tab(self, account: str, sku: str) -> None:
        """무신사 스냅샷 전에 이 계정으로 상품 탭을 먼저 열어 '지금 작업 탭'으로 못 박는다.

        스냅샷 스크립트는 지금 작업 탭이 주문서면 상품 화면을 건너뛰고 그 주문서를 읽는다. 앞 단계(로그인 탭 닫기·주문서
        정리) 뒤에 작업 탭이 사람이 열어 둔 주문서 탭(lane 'user')으로 넘어가 있으면 남의 주문서에서 옵션(235MM)·금액을
        읽어 '옵션 품절'·'쿠폰 미적용 의심'으로 거짓 멈춤이 났다(실기 2026-12-08 20261207093024).
        탭을 못 열어도 옛 동작으로 이어 간다.
        """
        m = re.match(r'^(\d+)$', sku.strip()) or re.search(r'products/(\d+)', sku)
        if not m:
            return
        try:
            self.tool(
                'new_tab',
                url=f'https://www.musinsa.com/products/{m.group(1)}',
                profile=account,
            )
        except AgentFailure as e:
            self.note('상품 탭', mask_text(f'{account}: 상품 탭 미리 열기 실패(계속): {e.reason[:60]}'))

    def _own_order_form_tab(self, account: str) -> str | None | bool:
        """이 계정 프로필에 하네스가 연 무신사 주문서 탭의 id. 사람 탭(lane 'user')은 뺀다.

        탭 목록을 읽었는데 없으면 None, 목록을 못 읽어 판단할 수 없으면 False(옛 동작대로 스크립트에 맡긴다).
        여러 개면 활성 탭, 없으면 마지막 탭.
        """
        try:
            tabs = json.loads(self.tool('list_tabs'))
        except Exception:  # noqa: BLE001 — 탭 목록 실패는 판단 보류(옛 동작)로 넘긴다
            return False
        if not isinstance(tabs, list):
            return False
        rows = [
            t
            for t in tabs
            if isinstance(t, dict)
            and '/order/order-form' in str(t.get('url') or '')
            and (not t.get('profile') or same_profile(t.get('profile'), account))
            and str(t.get('lane') or '') != 'user'
        ]
        if not rows:
            return None
        chosen = next((t for t in rows if t.get('active')), rows[-1])
        return str(chosen.get('id'))

    def _order_prep(self, account: str, snap: dict[str, object]) -> None:
        """주문서 정돈(`<key>_order_prep`): 적립금 규칙(5만 미만 0원·이상 최대)·선할인. 규칙대로 못 맞추면 사람에게."""
        self.step(f'{self.spec.name}: 주문서 정돈({account})')
        source = source_of(self.spec.name)
        prep_args: dict[str, object] = {'profile': account}
        if source.key == 'musinsa':
            # 사람 탭·다른 계정 탭의 주문서를 읽지 않게 이 계정의 하네스 주문서 탭을 못 박는다
            own_tab = self._own_order_form_tab(account)
            if isinstance(own_tab, str):
                prep_args['tab'] = own_tab
        if source.direct_card:
            # 카드 직접 결제 소싱처(H몰): 포인트는 그 카드 즉시할인 기준금액(5만원)이 유지되는 선까지만(사용자 2026-09-27)
            prep_args.update({'points': 'keep_card_discount', 'card': source.direct_card})
            if snap.get('order_tab'):
                prep_args['tab'] = str(snap.get('order_tab'))
        out = self.script_json(
            source.order_prep_script,
            prep_args,
            goal=(
                (
                    f'주문서에서 최대 할인을 켜고, 포인트(적립금 먼저·H.Point)는 {source.direct_card} 즉시할인 기준금액'
                    '(결제예정액 5만원 이상)이 유지되는 선까지만 쓴다: 사용량 = min(보유, 결제예정액 − 기준금액), 음수면 0. '
                    '넣은 뒤 즉시할인 줄이 남았는지 확인하고 {ok, total, points_used, points_balance, reward, coupon} 을 돌려준다. '
                    '결제하기는 누르지 않는다.'
                )
                if source.direct_card
                else (
                    '주문서에서 상품 쿠폰·장바구니 쿠폰(확인까지)을 최대 할인으로 적용하고, 적립금은 보유 5만원 미만이면 0원·'
                    '이상이면 최대 사용(사용 제한 상품은 0원), 선할인이 가능하면 켠 뒤 총 결제 금액(total)을 돌려준다. '
                    '규칙대로 맞췄으면 ok:true.'
                )
            ),
            check=lambda o: self._prep_problem(account, o),
        )
        issued = list(getattr(self, '_issued', {}).get(account, []))
        # 사이트가 이 상품에는 쿠폰을 못 쓴다고 알렸다 — 쿠폰 0원은 정상이라 다시 적용·재견적하지 않는다
        blocked = _coupon_blocked(out)
        snap['coupon_blocked'] = blocked
        if (
            out.get('ok')
            and issued
            and not blocked
            and not (_as_float(out.get('coupon')) + _as_float(out.get('cart_coupon')))
        ):
            # 쿠폰을 받았는데 주문서 쿠폰 0원 — 쿠폰 목록이 가끔 안 열린다(실기 2026-10-01 그랜드스테이지: 같은 주문서에서
            # 한 번은 13,900원, 한 번은 0원). 한 번 더 돌려 더 싼 쪽을 쓴다
            self.note(
                '쿠폰', f'{account}: 받은 쿠폰 {len(issued)}장인데 주문서 쿠폰 0원 — 한 번 더 적용'
            )
            again = self.script_json(
                source.order_prep_script,
                prep_args,
                goal='주문서 쿠폰을 다시 최대 할인으로 적용한다',
                check=lambda o: None,
            )
            if again.get('ok') and 0 < _as_float(again.get('total')) < _as_float(out.get('total')):
                out = again
        # 나의 할인가는 1개 값이다 — 여러 개 주문은 주문서 총액과 견주기 전에 수량을 곱한다
        # (실기 2026-10-03: 2개 주문 50,000원을 1개 값 25,000원과 견줘 '쿠폰 미적용 의심'으로 멈췄다)
        unit_price = getattr(self, '_quick_my_prices', {}).get(account)
        my_price = (
            unit_price * max(1, int(_as_float(snap.get('qty')) or 1)) if unit_price else unit_price
        )
        if (
            out.get('ok')
            and my_price
            and not (_as_float(out.get('coupon')) + _as_float(out.get('cart_coupon')))
            and coupon_gap(my_price, _as_float(out.get('total'))) > 0
        ):
            # 주문서 쿠폰이 0원인데 나의 할인가보다 크게 비싸다 — 이미 받아 둔 쿠폰이라 '받은 쿠폰'은 비어 있고
            # 쿠폰 목록이 안 열린 경우다(실기 2026-10-01 노스페이스 폴로: 한 번은 17,850원, 다음엔 0원). 한 번 더 돌린다
            self.note(
                '쿠폰', f'{account}: 주문서 쿠폰 0원인데 나의 할인가보다 비싸다 — 한 번 더 적용'
            )
            again = self.script_json(
                source.order_prep_script,
                prep_args,
                goal='주문서 쿠폰을 다시 최대 할인으로 적용한다',
                check=lambda o: None,
            )
            if again.get('ok') and 0 < _as_float(again.get('total')) < _as_float(out.get('total')):
                out = again
        if (
            out.get('ok')
            and not issued
            and not my_price
            and not source.direct_card
            and not (_as_float(out.get('coupon')) + _as_float(out.get('cart_coupon')))
        ):
            # 받아 둔 쿠폰이 있어도 '받은 쿠폰'은 비고, 상품 화면가(빠른 비교)가 없는 소싱처는 견줄 값도 없다 —
            # 쿠폰 목록이 늦게 열려 0원으로 끝난 것을 가릴 수 없다(실기 2026-10-01 그랜드스테이지 P-6000: 10% 쿠폰이
            # 있는데 0원으로 결제, 같은 주문서를 다시 돌리면 13,900원). 쿠폰 0원이면 한 번 더 돌려 더 싼 쪽을 쓴다
            self.note(
                '쿠폰', f'{account}: 주문서 쿠폰 0원 — 목록이 늦게 열렸을 수 있어 한 번 더 적용'
            )
            again = self.script_json(
                source.order_prep_script,
                prep_args,
                goal='주문서 쿠폰을 다시 최대 할인으로 적용한다',
                check=lambda o: None,
            )
            if again.get('ok') and 0 < _as_float(again.get('total')) < _as_float(out.get('total')):
                out = again
        if (
            out.get('ok')
            and re.search(r'일반쿠폰 |플러스쿠폰 ', str(out.get('note') or ''))
            and not (_as_float(out.get('coupon')) + _as_float(out.get('cart_coupon')))
        ):
            # 쿠폰을 골랐다고 했는데 할인 0원 — 선택이 반영되지 않은 것이다(실기 2026-10-01). 그대로 사면 쿠폰을 버린다
            raise AgentFailure(
                'needs_ai',
                f'{account}: 쿠폰을 골랐는데 할인이 0원이다 — 결제하지 않음({mask_text(str(out.get("note"))[:80])})',
                FailReason.UNKNOWN,
            )
        if not out.get('ok'):
            raise AgentFailure(
                'needs_ai',
                f'주문서 정돈 실패: {mask_text(str(out.get("note") or "")[:80])}',
                FailReason.UNKNOWN,
            )
        # 검사에 걸려도 수리를 못 하면 원래 결과가 돌아온다(script_json) — 여기서 한 번 더 멈춘다
        if _total_unread_with_points(out):
            raise AgentFailure(
                'needs_ai',
                f'주문서 정돈 실패: {TOTAL_UNREAD_WITH_POINTS}',
                FailReason.UNKNOWN,
            )
        used = _as_float(out.get('points_used'))
        snap['points_used'] = used
        # 계정 비교 검증(_audit_quotes)이 보는 값
        snap['coupon_applied'] = _as_float(out.get('coupon')) + _as_float(out.get('cart_coupon'))
        snap['points_balance'] = out.get('points_balance')
        snap['coupons_issued'] = list(getattr(self, '_issued', {}).get(account, []))
        total = _as_float(out.get('total'))
        if _is_zero_total(out.get('total')) and used > 0:
            # 포인트로 전액 결제(ABC 포인트 최대 사용) — 결제창이 없다. 원가 = 사용 포인트 − 사이트 적립
            snap['points_only'] = True
            snap['reward'] = _as_float(out.get('reward'))
            snap['cost'] = used - _as_float(out.get('reward'))
            snap['pay_amount'] = 0.0
        elif total > 0:
            # 계정 비교·원가는 '결제액 + 사용 적립금'으로 — 원가 공식이 사용 적립금을 다시 더한다(플레이북 §6).
            # 결제액만 비교하면 적립금 많은 계정(buyer02)이 늘 싸 보인다(사용자 지적 2026-09-24)
            snap['cost'] = total + used
            snap['pay_amount'] = total
        self.note(
            '쿠폰',
            f'상품 쿠폰 {_as_float(out.get("coupon")):,.0f}원 · 장바구니 쿠폰 {_as_float(out.get("cart_coupon")):,.0f}원 → 총 {total:,.0f}원',
        )
        # 나의 할인가는 적립금 사용까지 반영한 값이다 — 결제액(total)과 비교한다(적립금을 더하면 정상 주문을 막았다)
        if not getattr(self, '_coupon_gap_off', False):
            coupon_gap_failure(my_price, total, account)
        self.note(
            '주문서 정돈',
            f'보유 적립금 {_as_float(out.get("points_balance")):,.0f}원 → 사용 {used:,.0f}원, 선할인 {out.get("prepay")}',
        )

    def _payable_providers(self, account: str) -> set[str] | None:
        """이 계정으로 실제 낼 수 있는 결제 제공자(키마스터에 결제 비밀번호·카드가 있는 것).

        앱 list_accounts 의 payments(결제 제공자)·types('card') 로 판단한다. 목록을 못 읽으면 None —
        그때는 걸러내지 않고 스냅샷 원가로 간다(견적을 잘못 거르는 것보다 안 거르는 게 안전).
        """
        home = self._home()
        host = source_of(self.spec.name).login_host or urlparse(home).hostname or ''
        cache: dict[str, set[str]] = self.__dict__.setdefault('_payable_cache', {})
        try:
            raw = self.tool('list_accounts', host=host)
        except AgentFailure:
            # 계정 비교 때 읽은 값이 있으면 그것을 쓴다 — 최종 단계 조회만 실패해 무신사머니가 빠지고
            # 비교에서 이긴 계정이 '낼 수 없다'로 멈췄다(실기 2026-10-21 포이즌 2775·2776 card_missing)
            return cache.get(f'{host}|{account}')
        found = parse_account_payments(raw, account)
        if found is None and 'must match the current tab' in raw:
            # 활성 탭이 다른 사이트(교차 비교 SSG 등)라 거절됐다 — 이 사이트의 탭을 앞에 두고 한 번 더 묻는다.
            # 못 묻고 폴백하면 사이트 결제 비밀번호(L.PAY 롯데카드 = site)가 빠져 더 싼 롯데카드가 후보에서 사라졌다
            # (실기 2026-10-22 쿠팡 745399971102774: 롯데카드 10%+청구할인 2% 가 카카오페이 머니보다 싼데 카카오페이를 골랐다)
            if self._focus_host_tab(host):
                try:
                    raw = self.tool('list_accounts', host=host)
                except AgentFailure:
                    return cache.get(f'{host}|{account}')
                found = parse_account_payments(raw, account)
        if found is not None:
            cache[f'{host}|{account}'] = set(found)
        else:
            found = cache.get(f'{host}|{account}')
        if found is not None and source_of(self.spec.name).direct_card:
            # 카드 직접 결제(H몰 롯데카드)는 키마스터 결제 비밀번호 없이 카드사 결제창에서 사람이 승인한다 — 계정이 있으면 낼 수 있다
            found = found | {DIRECT_CARD_PROVIDER}
        return found

    def _focus_host_tab(self, host: str) -> bool:
        """그 호스트(또는 하위 도메인)의 일반 탭을 현재 탭으로 잡는다. 잡았으면 True."""
        try:
            tabs = json.loads(self.tool('list_tabs'))
        except (AgentFailure, ValueError):
            return False
        rows = [t for t in tabs if isinstance(t, dict)] if isinstance(tabs, list) else []
        for t in reversed(rows):
            if t.get('kind') == 'popup' or not t.get('id'):
                continue
            tab_host = urlparse(str(t.get('url') or '')).hostname or ''
            if tab_host == host or tab_host.endswith('.' + host):
                try:
                    self.tool('switch_tab', id=str(t['id']))
                except AgentFailure:
                    return False
                return True
        return False

    def _allowed_providers(self, account: str | None = None) -> set[str] | None:
        """이 소싱처에서 쓸 수 있는 결제 제공자. 소싱처가 하나로 고정했으면(pay_provider) 그것만, 아니면 전역 허용 수단.

        계정이 결제수단을 하나로 정해 뒀으면(ACCOUNT_PAY_ONLY) 그것과 겹치는 것만 — buyer02 는 무신사머니만.
        """
        spec = source_of(self.spec.name)
        fixed = spec.pay_provider
        allowed = {fixed} if fixed else self.allowed_pay_providers
        if allowed is not None and spec.excluded_pay_providers:
            allowed = set(allowed) - set(spec.excluded_pay_providers)
        if getattr(self, '_no_kakao', False):
            # 카카오페이 승인이 안 와 다시 사는 주문 — 카카오페이는 빼고 고른다(사용자 2026-11-05)
            base = (
                allowed
                if allowed is not None
                else {p for p, _ in QUOTE_PROVIDER_KEYWORDS} | {'card'}
            )
            allowed = set(base) - {'kakao'}
        exclude = getattr(self, '_exclude_pay', set())
        if exclude:
            base = (
                allowed
                if allowed is not None
                else {p for p, _ in QUOTE_PROVIDER_KEYWORDS} | {'card'}
            )
            allowed = set(base) - exclude
        only = ACCOUNT_PAY_ONLY.get((account or '').split('@')[0].lower())
        if only:
            allowed = set(only) if allowed is None else (set(allowed) & set(only))
        return allowed

    def _pay_card_quote(self, account: str, tab: str | None = None) -> list[dict[str, object]]:
        """무신사페이 등록 기본 카드 견적 한 줄(`<key>_pay_card_quote`). 못 읽으면 빈 목록."""
        try:
            # 없거나 틀리면 AI 가 만든다(29CM 도 무신사페이 등록 카드로 결제한다)
            out = self.script_json(
                source_of(self.spec.name).pay_card_quote_script,
                {'profile': account, **({'tab': tab} if tab else {})},
                goal=(
                    '열린 주문서(계정 profile)에서 무신사페이를 골라 등록된 카드 목록(카드사 이름 (번호) 신용카드/체크카드) 중 '
                    '맨 앞 기본 카드와, 그때의 총 결제 금액·후기 제외 적립·사용 적립금을 '
                    '{ok:true, quotes:[{method:"무신사페이", card, cost, reward, points_used, registered:true, allowed:true, '
                    'available:true}], cards:[등록 카드 이름들]} 로 돌려준다. "혜택 받기"가 붙은 카드는 등록 카드가 아니다. '
                    '결제하기는 누르지 않는다.'
                ),
                check=pay_card_quote_problem,
            )
        except AgentFailure as e:
            self.note(
                '결제수단 견적', mask_text(f'무신사페이 기본 카드 견적 못 읽음({e.reason[:60]})')
            )
            return []
        rows = out.get('quotes')
        if not out.get('ok') or not isinstance(rows, list):
            self.note('결제수단 견적', mask_text(f'무신사페이 기본 카드 없음({out.get("note")})'))
            return []
        self.note(
            '결제수단 견적',
            f'무신사페이 등록 카드 {out.get("cards")} — 기본 {rows[0].get("card") if rows else "-"}',
        )
        return [r for r in rows if isinstance(r, dict)]

    def _apply_payment_quotes(self, a: Assignment, account: str, snap: dict[str, object]) -> None:
        """주문서의 결제수단별 견적(`<key>_payment_quotes`)에서 결제 가능한 가장 싼 조합을 스냅샷에 반영한다.

        요청자가 카드를 지정했으면 그 수단·카드사만 후보다. 견적을 못 읽으면(스크립트 실패·빈 목록)
        스냅샷 원가 그대로 간다 — 견적은 더 싸게 사기 위한 것이지 구매 조건이 아니다.
        """
        if snap.get('points_only'):
            # 포인트로 전액 결제 — 결제수단이 필요 없다(결제하기 한 번에 주문 완료)
            snap['pay_method'] = POINTS_ONLY_METHOD
            snap['pay_card'] = None
            self.note(
                '결제수단 견적',
                f'포인트 전액 결제 — 원가 {_as_float(snap.get("cost")):,.0f}원(사용 포인트 − 적립)',
            )
            return
        # 주문서 결제수단 중 우리가 낼 수 있는 종류(간편결제·사이트 머니)가 하나도 없으면 견적할 것이 없다
        offered = [str(m) for m in (snap.get('methods') or [])]
        src = source_of(self.spec.name)
        if not any(quote_provider(m, None, src.direct_card) for m in offered):
            self.note('결제수단 견적', f'견적할 수단 없음(주문서 {offered}) — 스냅샷 원가로 진행')
            return
        # 결제 가능한 수단을 먼저 정한다 — 그 수단만 시험한다(카드사 12개를 전부 돌리는 낭비·화면 소란 방지).
        # 키마스터 조회는 활성 탭 사이트 기준이다 — 경유 사이트(샵백·교차 비교 29CM)가 앞에 있으면 거절돼
        # 비밀번호 없는 수단(무신사머니)으로 견적했다(실기 2026-09-29) — 주문서 탭을 앞에 두고 묻는다
        if snap.get('order_tab'):
            try:
                self.tool('switch_tab', id=str(snap.get('order_tab')))
            except AgentFailure:
                pass
        payable = self._payable_providers(account)
        allowed = self._allowed_providers(account)
        if payable is not None and allowed is not None:
            # 사용자가 허용한 결제수단만(예: 무신사머니·무신사페이, ABC마트·그랜드스테이지는 네이버페이만)
            payable = payable & allowed
        if payable is None and allowed is not None:
            # 키마스터 조회가 안 되면(활성 탭 사이트가 달라 거절 — 29CM 는 무신사 통합계정 비밀번호를 쓴다)
            # 허용된 결제수단 안에서 견적한다. 사이트 결제 비밀번호(무신사머니 등)는 키마스터에 있는지 모르니 뺀다
            # (실기 2026-09-29 hwangnol06: 비밀번호 없는 무신사머니를 골라 결제 단계에서 멈췄다)
            payable = set(allowed) - {'site'}
            self.note(
                '결제수단 견적',
                f'키마스터 결제 항목 조회 실패 — 허용 수단 {sorted(payable)} 로 견적',
            )
        if payable is None:
            # 결제 가능 여부를 모르면 견적으로 수단을 바꾸지 않는다 — 계좌이체처럼 낼 수 없는 수단을 고를 수 있다
            self.note(
                '결제수단 견적',
                '키마스터 결제 항목을 못 읽어 견적을 돌리지 않는다 — 스냅샷 원가로 진행',
            )
            return
        if not payable:
            # 이 계정엔 허용 수단의 키마스터 결제 항목이 하나도 없다 — 이 계정으로는 살 수 없다
            snap['_unpayable'] = True
            self.note(
                '결제수단 견적',
                f'{account} 에 허용 수단의 키마스터 결제 항목 없음 — 이 계정으로 못 산다',
            )
            return
        methods = payable_methods(offered, payable, src.money_in_pay, src.direct_card)
        if not methods:
            snap['_unpayable'] = True
            self.note(
                '결제수단 견적',
                f'{account}: 주문서 결제수단 중 결제 가능한 것 없음(가능 {sorted(payable)}) — 이 계정으로 못 산다',
            )
            return
        self.step(f'{self.spec.name}: 결제수단 견적({account})')
        quote_args: dict[str, object] = {'profile': account, 'methods': methods}
        if getattr(self, '_no_kakao_money', False):
            quote_args['no_kakao_money'] = True
        if src.direct_card:
            # 카드 직접 결제 소싱처(H몰): 그 카드사 줄만 견적한다(다른 카드사는 허용 수단이 아니다)
            quote_args['cards'] = [src.direct_card]
        if snap.get('order_tab'):
            # 방금 만든 주문서 탭을 짚어 준다 — 같은 계정의 주문서 탭이 하나 더 남아 있으면 스크립트가
            # '주문서 탭 여러 개'로 멈춘다(실기 2026-10-02 29CM 교차 비교 승: 견적 없이 진행해 결제창을 못 열었다)
            quote_args['tab'] = str(snap.get('order_tab'))

        def check_quotes(output: dict[str, object]) -> str | None:
            return quotes_problem(output, offered, allowed, src.direct_card, src.easy_pay_card)

        try:
            out = self.script_json(
                src.payment_quotes_script,
                quote_args,
                goal=(
                    f'주문서에서 결제수단 {methods} 을 하나씩 골라(무신사머니가 있으면 무신사머니 줄은 반드시 포함) '
                    '각 수단의 할인 반영 결제 금액(cost)을 읽어 '
                    'quotes 목록(원래 키 그대로)으로 돌려준다. 줄마다 reward 에는 후기 적립을 뺀 적립 합계(머니 결제 적립·'
                    '등급 적립·네이버페이 적립 포인트 등)를, card 에는 결제에 쓸 카드사 이름(간편결제 안 카드 포함, 예: 현대카드)을, '
                    'points_used 에는 사용한 적립금·포인트를 넣는다 — 원가 = cost × 카드 청구할인 − reward + points_used. '
                    '결제하기는 누르지 않는다.'
                ),
                check=check_quotes,
            )
        except AgentFailure as e:
            self.note('결제수단 견적', mask_text(f'못 읽음({e.reason[:80]}) — 스냅샷 원가로 진행'))
            return
        raw_quotes = out.get('quotes')
        if source_of(self.spec.name).pay_card_quote:
            # 간편결제(무신사페이)의 등록 기본 카드 견적 — 결제는 카드 목록 맨 앞 카드로 된다. 롯데 ×0.98·현대 ×0.973
            # 청구할인을 무신사머니와 같이 비교하려면 이 줄이 있어야 한다(실기: 무신사페이는 즉시할인 배너 카드로만 견적됐다)
            extra = self._pay_card_quote(account, str(snap.get('order_tab') or '') or None)
            raw_quotes = [*(raw_quotes if isinstance(raw_quotes, list) else []), *extra]
        if not isinstance(raw_quotes, list) or not raw_quotes:
            self.note('결제수단 견적', '견적 없음 — 스냅샷 원가로 진행')
            return
        # 견적 스크립트는 사용 적립금을 안 돌려준다 — 주문서 정돈에서 쓴 적립금을 넣어야 원가 공식이 맞는다
        # (실기: 적립금 6,150 이 빠져 원가 49,310·마진 +2.6% 로 결제, 실제 원가 56,483·마진 −8.3%)
        used = _as_float(snap.get('points_used'))
        raw_quotes = [
            {**q, 'points_used': used} if isinstance(q, dict) and not q.get('points_used') else q
            for q in raw_quotes
        ]
        # 걸러내기 전 원본 견적(주문서가 보여 준 수단·스크립트가 읽은 줄)도 남긴다 — L.PAY 롯데카드 줄이
        # 주문서에 없었는지, 읽다 실패했는지, 걸러졌는지 구분한다(사용자 2026-10-06 롯데온 노스페이스)
        self.note('견적 원본', f'주문서 {offered} / 읽은 줄 {_quote_rows_brief(list(raw_quotes))}')
        # 29CM 주문서의 페이코 줄은 즉시할인(2,000원)이 빠진 값으로 보이지만 실제 결제엔 적용되지 않았다 —
        # 견적이 4번 연속 1,946원(=2,000×카드할인) 싸게 나왔다(실기 2026-11-10 29CM 21315224007853299 외 3건).
        # 카카오페이 줄도 같다 — 주문서에 '결제 즉시 할인 카카오페이 -20,000원'이 붙어 보이지만 실제 결제엔 없었다
        # (실기 2026-12-10 29CM 21315236585423299: 견적 258,290원, 실제 결제 278,290원·할인 없음).
        # 페이코·카카오페이 줄은 기본 결제액보다 싸게 잡지 않는다
        base = _as_float(out.get('base_cost'))
        if src.key == 'cm29' and base > 0:
            raw_quotes = [
                {**q, 'cost': base}
                if isinstance(q, dict)
                and any(n in str(q.get('method') or '') for n in ('페이코', '카카오페이'))
                and 0 < _as_float(q.get('cost')) < base
                else q
                for q in raw_quotes
            ]
        # 애드픽 적립은 견적 원가에 더하지 않는다(사용자 2026-09-27: 제휴 적립은 원가 밖)
        quotes = cheapest_quotes(
            raw_quotes,
            a.options.get('card'),
            payable,
            src.easy_pay_card,
            src.charge_pay,
            src.direct_card,
        )
        if not quotes:
            # 결제 항목은 있는데 이 주문서의 수단과 겹치지 않는다 — 모델이 고르게 두면 실결제에서 어차피 막힌다
            offered = sorted({str(q.get('method')) for q in raw_quotes if isinstance(q, dict)})
            raise AgentFailure(
                'needs_ai',
                f'결제 가능한 수단이 없다({account}): 키마스터 결제 항목 {sorted(payable) or "없음"}, '
                f'주문서 결제수단 {offered} — 견적 {_quote_rows_brief(raw_quotes)}',
                FailReason.CARD_MISSING,
            )
        best = quotes[0]
        # 하네스가 아직 못 쓰는 할인 줄(삼성카드·토스페이 카드 등)이 고른 수단의 할인보다 크면 사지 않는다 —
        # 롯데온 할인은 매번 바뀐다. 모르는 더 싼 수단이 있는데 아는 수단으로 사면 비싸게 산 것이다(사용자 2026-11-13)
        unsupported = [u for u in (out.get('unsupported') or []) if isinstance(u, dict)]
        if unsupported:
            self.note(
                '미지원 할인 줄',
                ', '.join(
                    f'{u.get("name")} {u.get("percent")}% -{_as_float(u.get("amount")):,.0f}'
                    for u in unsupported
                ),
            )
            chosen_cut = base - _as_float(best.get('paid')) if base > 0 else 0.0
            bigger = [u for u in unsupported if _as_float(u.get('amount')) > chosen_cut + 1]
            if bigger:
                top = max(bigger, key=lambda u: _as_float(u.get('amount')))
                raise AgentFailure(
                    'needs_ai',
                    f'더 큰 할인({top.get("name")} {top.get("percent")}% -{_as_float(top.get("amount")):,.0f}원)이 있는데 '
                    f'하네스가 그 수단으로 못 산다 — 고른 수단 할인 {chosen_cut:,.0f}원. 사지 않음',
                    FailReason.UNKNOWN,
                )
        snap['cost'] = best['cost']
        snap['pay_amount'] = best['paid']
        snap['pay_method'] = best['method']
        snap['pay_card'] = best['card']
        # 견적의 적립(사이트 적립예정 + 네이버페이 기본 1%) — 주문 상세에 적립이 안 나오는 사이트(ABC: 구매확정 뒤 지급)는
        # 기록 단계가 이 값으로 원가를 낸다
        snap['reward'] = best['reward']
        if 'site_reward' in best:
            snap['site_reward'] = best['site_reward']
        else:
            snap.pop('site_reward', None)
        label = f'{best["method"]}/{best["card"]}' if best['card'] else best['method']
        payable_note = '' if payable is None else f', 결제 가능 {sorted(payable)}'
        self.note(
            '결제수단 견적',
            f'{label} {best["cost"]:,.0f}원 — 최저 (후보 {len(quotes)}건, 기본 '
            f'{_as_float(out.get("base_cost")):,.0f}원{payable_note})',
        )
        # 후보 전체(수단/카드/원가)도 남긴다 — 왜 그 수단이 골라졌는지(예: L.PAY 롯데카드 줄이 있었는지) 로그로 확인(2026-10-06)
        self.note('견적 후보', _quote_rows_brief(list(quotes)))

    @staticmethod
    def _adpick_for(snap: dict[str, object], paid: float) -> float:
        """그 결제액의 애드픽 적립 — 적립률(%)이 있으면 결제액 × 적립률, 없으면 스냅샷 적립액 그대로."""
        rate = _as_float(snap.get('adpick_rate'))
        return float(round(paid * rate / 100)) if rate > 0 else _as_float(snap.get('adpick_reward'))

    def _quote(self, a: Assignment, account: str) -> dict[str, object] | None:
        """한 계정의 견적 — 로그인·주문서까지 만들어 원가를 읽는다. 살 수 없으면 None.

        같은 상품을 이미 산 흔적은 계정과 무관한 중단 사유라 그대로 던진다. 그 밖의 실패
        (로그인 실패·품절·원가 없음)는 이 계정만 빼고 근거에 남긴다 — 원문 개인정보는 남기지 않는다.
        """
        try:
            self._login_as(account)
            snap = self._snapshot(a, account)
            self._check_account(account, snap)
        except AgentFailure as e:
            if e.fail_reason is FailReason.DUPLICATE or isinstance(e, SiteBlocked):
                raise
            self._quote_errors.append(e)
            self.note('계정 견적', mask_text(f'{account}: 불가({e.reason[:80]})'))
            return None
        if snap.get('already_ordered') or snap.get('existing_order_no'):
            raise AgentFailure(
                'fail', f'이미 구매한 흔적이 있다: {a.order.sku}', FailReason.DUPLICATE
            )
        if snapshot_sold_out(snap):
            # 상품 전체 품절 — 옵션 대조(AI 매칭 포함)까지 가지 않는다. 계정과 무관한 상품 사유다
            self.note('계정 견적', mask_text(f'{account}: 불가(상품 전체 품절)'))
            self._quote_skips.append(
                f'{account}: {SOLD_OUT_PRODUCT_SKIP} ({str(snap.get("note") or "SOLD OUT")[:60]})'
            )
            return None
        options = [str(o) for o in (snap.get('options') or [])]
        if purchase_limit_suspected(snap):
            # 옵션 칸이 없는 상품(모자·지갑 등)은 주문서가 열려야 옵션 글자가 읽힌다. '구매하기'가 주문서로 안 넘어가고
            # 상품 화면에 '7일간 1인당 최대 N개' 안내만 있으면 이 계정의 구매 한도다 — 옵션 불일치가 아니다.
            # 옵션 불일치로 두면 다른 계정을 시도하지 않고 멈춘다
            # (실기 2026-11-23 6302 노스페이스 로고 소프트 캡: edelvise06 이 7일 3개 한도인데 '옵션 불일치 []' 로 멈췄다)
            why = f'{ORDER_FORM_UNREADABLE_SKIP}(구매 수량 한도 — 이 계정은 한도가 풀릴 때까지 못 삼)'
            self.note('계정 견적', mask_text(f'{account}: 불가({why})'))
            self._quote_skips.append(f'{account}: {why}')
            return None
        if not self._match_options(options, a.order.option):
            self.note('계정 견적', mask_text(f'{account}: 불가(주문 옵션 품절)'))
            marked = sold_out_option_matches(options, a.order.option)
            if marked:
                # 주문 옵션의 품절 항목 자체를 남긴다 — 앞 6개만 자르면 그 항목이 잘려 '품절 표시가 없다'로 보였다
                # (실기 2026-09-27 그랜드스테이지 260: ['240',…,'270'] 뒤 7번째가 '260 품절')
                self._quote_skips.append(
                    f'{account}: {SOLD_OUT_LISTED_SKIP} {marked} (선택지 {len(options)}개)'
                )
            elif not options:
                # 선택지 목록이 통째로 비었다 = 옵션을 읽지 못했다(상품에 맞는 옵션이 없다는 뜻이 아니다).
                # 계정 탭·주문서 상태 탓일 수 있으니 상품 사유로 멈추지 않고 다음 계정으로 잇는다
                # (실기 2026-12-20 무신사 뉴에라 볼캡 21315241215533299: edelvise06 만 '옵션 불일치 []' 로 읽혀
                # 나머지 계정을 시도하지 않고 멈췄다 — 상품은 재고가 있었고 깨끗한 탭에선 OSFM 으로 읽혔다)
                self._quote_skips.append(
                    f'{account}: {ORDER_FORM_UNREADABLE_SKIP}(옵션 불일치 [] — 선택지를 못 읽음)'
                )
            else:
                self._quote_skips.append(f'{account}: 옵션 불일치 {options[:6]}')
            return None
        if snap.get('order_form_missing'):
            # 옵션 글자는 맞는데 구매하기가 주문서를 열지 못했다 — 쿠폰·원가를 읽을 수 없으니 이 계정은 견적 불가
            why = '구매하기가 주문서를 열지 못함(주문서 탭 없음)'
            self.note('계정 견적', mask_text(f'{account}: 불가({why})'))
            self._quote_skips.append(f'{account}: {why}')
            return None
        selected = str(snap.get('selected') or '').strip()
        # 29CM 스크립트는 못 골랐을 때 note 를 '옵션 불일치'로 준다 — 같은 경우다(실기 2026-11-13 21315225592033299·21315225499693299)
        if a.order.option and not selected and snap.get('note') in ('nopick', '옵션 불일치'):
            # 스크립트가 주문 옵션 글자로는 못 골랐지만(nopick) 후보 중 같은 옵션을 맞췄으면(AI·사이즈 표기 규칙 —
            # '화이트 S' ↔ 'White-SM') 그 후보 글자로 한 번 다시 연다. 안 그러면 계정마다 '주문서 옵션 못 읽음' 으로 빠져
            # 모든 계정 불가가 됐다(실기 2026-10-21 무신사 포이즌 2799, 건당 16분)
            matched = self._match_options(options, a.order.option)
            if matched:
                reselected = getattr(self, '_reselected', {})
                reselected[str(a.order.option)] = matched[0]
                self._reselected = reselected
                self.note(
                    '옵션 재선택',
                    mask_text(
                        f'{account}: [{a.order.option}] → {matched[0]} 로 주문서를 다시 연다'
                    ),
                )
                try:
                    again = self._snapshot(a, account)
                except AgentFailure as e:
                    self.note(
                        '계정 견적',
                        mask_text(f'{account}: 후보 옵션으로 다시 열기 실패({e.reason[:60]})'),
                    )
                    again = None
                if again is not None and not again.get('error'):
                    snap = again
                    selected = str(snap.get('selected') or '').strip()
        if a.order.option and not (selected and self._selected_matches(selected, a.order.option)):
            # 주문서에 엉뚱한 옵션이 담긴 채 사면 안 된다(실기: 110 주문에 105 결제).
            # 주문서를 아예 못 읽었으면(주문서 안 열림 등) 그 사유를 남긴다 — '불일치(모름)' 은 원인을 가렸다
            why = (
                f'주문서 옵션 불일치({selected})'
                if selected
                # 무신사 구매 수량 한도(예: 7일간 1인당 최대 3개) — 옵션은 담기는데 '구매하기'가 주문서로 안 넘어간다.
                # 사이트는 알림창으로만 알려 줘서 하네스에는 사유가 안 보였다(실기 2026-11-16 노스페이스 버킷햇 2건, 4계정 모두 소진)
                else '주문서 옵션 못 읽음(구매 수량 한도 — 이 계정은 한도가 풀릴 때까지 못 삼)'
                if snap.get('lim')
                else f'주문서 옵션 못 읽음({snap.get("note") or snap.get("error") or "모름"})'
            )
            self.note('계정 견적', mask_text(f'{account}: 불가({why})'))
            self._quote_skips.append(f'{account}: {why}')
            return None
        # 계정마다 그 계정이 실제로 낼 수 있는 수단(키마스터 결제 항목 ∩ 허용 수단)으로 견적한 금액으로 비교한다
        # (사용자 지시 2026-09-25 — 쿠폰 총액만 비교해 결제 항목 없는 계정이 이겼고 엉뚱한 카드로 결제됐다)
        if source_of(self.spec.name).payment_quotes and _as_float(snap.get('cost')) > 0:
            self._apply_payment_quotes(a, account, snap)
            snap['_quoted'] = True
            if snap.get('_unpayable'):
                self.note('계정 견적', mask_text(f'{account}: 불가(결제 가능한 수단 없음)'))
                self._quote_skips.append(f'{account}: {UNPAYABLE_SKIP}')
                return None
        cost = _as_float(snap.get('cost'))
        if cost <= 0:
            self.note('계정 견적', mask_text(f'{account}: 불가(원가를 읽지 못함)'))
            self._quote_skips.append(f'{account}: 원가 못 읽음({snap.get("note")})')
            return None
        how = f' ({snap.get("pay_method")})' if snap.get('pay_method') else ''
        self.note('계정 견적', mask_text(f'{account}: 원가 {cost:,.0f}원{how}'))
        return {**snap, 'cost': cost}

    def _selected_matches(self, selected: str, wanted: str | None) -> bool:
        """주문서에 담긴 옵션이 주문 옵션과 같은가. 주문 옵션에 사이즈 숫자가 있으면 그 숫자가 꼭 겹쳐야 한다."""
        if not wanted:
            return True
        if color_code_conflict(wanted, selected):
            return False
        # 주문 옵션의 색과 주문서에 담긴 옵션의 색이 둘 다 있고 하나도 안 겹치면 다른 색이다.
        # 'ONE' 만 골라 다시 열면 아래 재선택 글자 포함 검사('one' in 'cre(cream) one')가 색을 안 봐서 통과했다
        # (실기 2026-11-23 6276 노스페이스 토트: 'BLACK ONE' 주문에 'CRE(CREAM) ONE' 이 담겨 결제·사무실 도착)
        if cross_color_conflict(wanted, selected):
            return False
        # 하네스가 매칭해 스크립트에 넘긴 선택지 글자(옵션 재선택)가 주문서에 그대로 담겼으면 같은 옵션이다
        picked = getattr(self, '_reselected', {}).get(wanted)
        if picked and ''.join(picked.split()).lower() in ''.join(selected.split()).lower():
            return True
        # 29CM 주문의 블랙/001은 색상 코드다. 주문서가 글자 사이즈만
        # 표시하는 경우에만 제거하여 실제 숫자 사이즈와 색상 검증은 유지한다.
        if (
            getattr(getattr(self, 'spec', None), 'name', None) == 'buyer.cm29'
            and wanted.startswith('블랙/001 ')
            and not size_numbers(selected)
        ):
            wanted = '블랙 ' + wanted[len('블랙/001 '):]
        sizes = size_numbers(wanted)
        # 무신사 주문서는 세 자리 사이즈를 앞에 0 을 붙여 적는다('095(M)') — 주문 'KR 95' 와 같은 사이즈다
        # (실기 2026-12-11 무신사 노스페이스 다운 자켓 21315237006813299: '그레이 M · KR 95' 주문에 맞게 담긴 '095(M)' 을 불일치로 멈췄다)
        if sizes and not ({_unpad_size_number(n) for n in size_numbers(selected)} & {_unpad_size_number(n) for n in sizes}):
            return False
        # 사이즈 글자(S·M·L·XL·FREE…)도 꼭 맞아야 한다(실기: '상아색 S' 주문에 색만 담긴 'IVORY' 가 통과)
        letters = size_letters(wanted)
        # 사이즈 숫자가 이미 맞았으면 괄호 속 글자 사이즈는 보조 표기다(실기: '090(S)' 주문에 'LIGHT BEIGE · 090')
        # 주문 사이즈 글자가 FREE·ONE 뿐이면 사이즈가 아니다 — 주문서에 FREE 글자가 안 보여도 된다
        # (실기 2026-11-16 무신사 파우치 20261113101957078:001 'FREE / 선택안함' ↔ 주문서 '선택안함 · 선택안함')
        if (
            letters
            and not sizes
            and not (letters <= {'FREE', 'ONE'})
            and not (size_letters(join_size_range(wanted, selected)) & letters)
        ):
            return False
        return bool(self._match_options([selected], wanted))

    def _match_options(self, options: list[str], wanted: str | None) -> list[str]:
        """주문 옵션과 맞는 후보(규칙·AI) 중 주문 색과 다른 것은 버린다 — 색이 다른 옵션은 없는 옵션이다."""
        return option_color_filter(wanted, options, self._match_options_raw(options, wanted))

    def _match_options_raw(self, options: list[str], wanted: str | None) -> list[str]:
        """주문 옵션과 맞는 후보. 규칙 매칭이 실패하면 AI 가 표기만 다른 같은 옵션을 고른다.

        AI 에게는 사이즈 숫자가 겹치는 후보만 준다(numeric_overlap_options). 답은 후보 중 하나로 맞춰지지
        않으면 버린다. 같은 (주문 옵션, 후보) 는 작업 안에서 한 번만 묻는다(계정 4개 비교).
        """
        options = [o for o in options if not color_code_conflict(wanted, o)]
        rule = matching_options(options, wanted)
        if len(rule) >= 2:
            # 바지 '28/30'(허리/기장) 주문에 허리 28 과 기장 30 이 둘 다 후보로 오른 것을 허리로 좁힌다
            by_waist = waist_length_options(rule, wanted, getattr(self, '_sku_name', ''))
            if by_waist:
                self.note('옵션 선택', mask_text(f'[{wanted}] → {by_waist} (바지 허리/기장 표기: 허리 숫자 기준)'))
                return by_waist
        if rule or not wanted:
            return rule
        # 주문 상품명에 '남성' 이 없어도(셀러가 지은 이름) 판매 페이지 제목에 있으면 그 사이즈표를 쓴다
        # (실기 2026-12-12 롯데온 21315237246593299: 주문 '나이키 니트 스웨트팬츠…그레이 S' ↔ 페이지 '테크 남성 플리스 조거', 선택지 075~095)
        nike_name = f"{getattr(self, '_sku_name', '')} {getattr(self, '_product_title', '')}"
        women = nike_women_size_options(options, wanted, nike_name)
        if women:
            self.note('옵션 선택', mask_text(f'[{wanted}] → {women[0]} (나이키 상품 사이즈표)'))
            return women
        by_letter = size_letter_options(options, wanted)
        if by_letter:
            self.note(
                '옵션 선택',
                mask_text(f'[{wanted}] → {by_letter[0]} (사이즈 글자 일치, 선택지에 색 표기 없음)'),
            )
            return by_letter
        by_num_letter = number_letter_size_options(options, wanted)
        if by_num_letter:
            self.note(
                '옵션 선택',
                mask_text(f'[{wanted}] → {by_num_letter[0]} (숫자/글자 사이즈 ↔ 앞에 0 붙은 숫자 선택지)'),
            )
            return by_num_letter
        by_men = men_size_table_options(options, wanted, getattr(self, '_sku_name', ''))
        if by_men:
            self.note(
                '옵션 선택',
                mask_text(f'[{wanted}] → {by_men[0]} (남성 사이즈표: 글자 사이즈 ↔ 숫자 사이즈)'),
            )
            return by_men
        by_code = single_digit_code_options(options, wanted)
        if len(by_code) == 1:
            self.note(
                '옵션 선택',
                mask_text(
                    f'[{wanted}] → {by_code[0]} (한 자리 사이즈 ↔ 세 자리 코드, 상품 사이즈표 규칙)'
                ),
            )
            return by_code
        pool = numeric_overlap_options(options, wanted)
        # 글자 사이즈가 주문과 다른 후보(L 주문에 XL)는 '표기만 다른 같은 옵션'일 수 없다 — AI 에게 주지 않는다.
        # 품절 줄을 뺀 후보가 XL 뿐일 때 AI 가 XL 을 답해 주문서를 다른 사이즈로 다시 열었다(실기 2026-12-01 20261130118416)
        other_size = [o for o in pool if size_letter_conflict(wanted, o)]
        if other_size:
            pool = [o for o in pool if o not in other_size]
            if not pool:
                self.note(
                    '옵션 AI 매칭',
                    mask_text(f'[{wanted}] → 없음 (품절 아닌 후보가 모두 다른 글자 사이즈: {other_size[:6]})'),
                )
        if not pool:
            return []
        cache: dict[tuple[str, tuple[str, ...]], list[str]] = getattr(self, '_option_ai', {})
        self._option_ai = cache
        key = (wanted, tuple(pool))
        if key in cache:
            return cache[key]
        try:
            picked = self.decide_once(
                f'주문 옵션 [{wanted}] 과 **같은 상품 옵션**을 후보에서 하나 고르라.\n'
                '표기만 다른 같은 것만 고른다(예: 7 1/8 = 718, 56.8cm 같음 / EU 44 = KR 285 / 상아색 = 아이보리 = IVORY / '
                'A/S = S(아시아 사이즈 표기)). 색이 하나뿐인 상품은 후보에 사이즈만 있다 — 그때는 사이즈만 맞으면 된다.\n'
                '사이즈·색이 다르면 절대 고르지 말고 choice 에 "없음" 이라고 답하라.\n'
                f'후보: {pool}',
                Decision,
            )
        except AgentFailure as e:
            self.note('옵션 AI 매칭', mask_text(f'판단 실패: {e.reason[:80]}'))
            cache[key] = []
            return []
        choice = resolve_choice(str(getattr(picked, 'choice', '')), pool)
        # 이유는 '일치하는 후보가 없다'인데 답 칸에 후보를 적어 내는 경우가 있다 — 그 답은 버린다(실기 2026-10-03)
        if choice and _NO_MATCH_REASON_RE.search(str(getattr(picked, 'reason', ''))):
            choice = None
        result = [choice] if choice else []
        self.note(
            '옵션 AI 매칭',
            mask_text(
                f'[{wanted}] → {choice or "없음"} ({str(getattr(picked, "reason", ""))[:80]})'
            ),
        )
        cache[key] = result
        return result

    def _audit_quotes(
        self, a: Assignment, quotes: list[tuple[str, dict[str, object]]]
    ) -> list[tuple[str, dict[str, object]]]:
        """계정별 견적 숫자 검증 — 스크립트가 틀린 숫자를 성공처럼 돌려주면 비교가 틀린다(실기: 쿠폰 미적용).

        1) 규칙: 쿠폰을 받았거나 다른 계정엔 쿠폰이 붙었는데 이 계정만 0원
        2) AI: 계정별 수집값 전체를 보고 이상한 계정을 짚는다
        걸린 계정은 한 번 다시 견적한다(주문서 정돈이 쿠폰을 못 붙이면 AI 수리). 그래도 이상하면 비교에서 뺀다.
        """
        if len(quotes) < 2:
            return quotes
        flagged = self._quote_flags(a, quotes)
        if not flagged:
            return quotes
        self.note('견적 검증', mask_text(f'다시 확인: {flagged}'))
        out: list[tuple[str, dict[str, object]]] = []
        for account, snap in quotes:
            if account not in flagged:
                out.append((account, snap))
                continue
            left = job_time_left()
            if left is not None and left < AUDIT_RESERVE_S:
                # 빼 두었다가, 다시 확인한 계정이 하나도 없으면 아래 `out or quotes` 가 첫 견적을 그대로 쓴다
                self.note('견적 검증', f'{account}: 남은 시간 {left:.0f}초 — 다시 확인하지 않는다')
                continue
            low = min(_as_float(o.get('cost')) for acc, o in quotes if acc != account)
            self._expect_cost = {**getattr(self, '_expect_cost', {}), account: low}
            again = self._quote(a, account)
            if again is None:
                self.note('견적 검증', f'{account}: 다시 확인 실패 — 비교에서 뺀다')
                continue
            others = [q for q in quotes if q[0] != account]
            still = self._quote_flags(a, [*others, (account, again)], use_ai=False)
            if account in still:
                self.note(
                    '견적 검증',
                    mask_text(f'{account}: 다시 봐도 이상({still[account]}) — 비교에서 뺀다'),
                )
                continue
            self.note(
                '견적 검증', f'{account}: 다시 확인 원가 {_as_float(again.get("cost")):,.0f}원'
            )
            out.append((account, again))
        return out or quotes

    def _quote_flags(
        self, a: Assignment, quotes: list[tuple[str, dict[str, object]]], use_ai: bool = True
    ) -> dict[str, str]:
        """이상한 계정 → 사유. 규칙 검사 뒤 AI 가 한 번 더 본다(AI 판단 실패는 규칙 결과만 쓴다)."""
        flags: dict[str, str] = {}
        # 쿠폰을 받았는데 다른 계정 최저 비교액보다 비싸면 받은 쿠폰이 주문서에 안 붙은 것이다
        # (실기: buyer01 114,630 vs 다른 계정 103,170). 쿠폰 적용액 칸은 믿지 않는다 — 자동 적용된 계정은
        # 스크립트가 0·None 으로 돌려줬다
        for account, q in quotes:
            issued = q.get('coupons_issued') or []
            others = [_as_float(o.get('cost')) for acc, o in quotes if acc != account]
            low = min(others) if others else 0.0
            cost = _as_float(q.get('cost'))
            # 결제수단 적립·청구할인만큼의 차이(몇백~몇천 원)는 정상이다 — 쿠폰이 빠졌다고 볼 만큼 벌어질 때만
            # 다시 견적한다(계정 전부를 견적하게 된 뒤로 싼 계정 말고는 매번 걸려 주문이 두 배로 느렸다, 2026-10-02)
            if issued and low and coupon_gap(low, cost) > 0:
                flags[account] = (
                    f'쿠폰 {issued} 을 받았는데 비교액 {cost:,.0f} > 다른 계정 {low:,.0f}'
                )
        if not use_ai:
            return flags
        rows = [
            {
                'account': acc,
                'selected': q.get('selected'),
                'coupons_issued': q.get('coupons_issued'),
                'coupon_applied': q.get('coupon_applied'),
                'coupon_blocked': bool(q.get('coupon_blocked')),
                'points_balance': q.get('points_balance'),
                'points_used': q.get('points_used'),
                'pay_amount': q.get('pay_amount'),
                'compare_cost': q.get('cost'),
            }
            for acc, q in quotes
        ]
        try:
            verdict = self.decide_once(
                '같은 상품·같은 옵션을 한 사이트의 계정 여러 개로 주문서까지 만들어 읽은 값이다. 계정마다 다를 수 있는 것은 '
                '쿠폰(받은 쿠폰·적용액)과 등급 적립뿐이다. 비교액은 결제액+사용 적립금에서 결제수단 혜택을 뺀 값이라 결제액보다 '
                '낮을 수 있다. 적립금 사용불가 상품은 보유액과 상관없이 사용 0원이 정상이다. 값이 말이 안 되는 계정(예: 쿠폰을 '
                '받았는데 적용 0원 — 단 coupon_blocked 가 참이면 사이트가 쿠폰을 막은 것이라 정상, 다른 계정과 옵션이 다름, 비교액이 혼자 크게 튐)을 choice 에 쉼표로 적고(없으면 "없음") '
                'reason 에 계정별 이유를 적어라.\n'
                f'주문 옵션: {a.order.option}\n값: {json.dumps(rows, ensure_ascii=False)}',
                Decision,
            )
            names = {x.strip() for x in str(getattr(verdict, 'choice', '')).split(',')}
            for acc, q in quotes:
                if acc in names and acc not in flags:
                    if _blocked_and_usual(acc, q, quotes):
                        continue
                    flags[acc] = f'AI: {str(getattr(verdict, "reason", ""))[:120]}'
        except AgentFailure as e:
            self.note('견적 검증', mask_text(f'AI 검토 실패 — 규칙 검사만 씀({e.reason[:60]})'))
        return flags

    def _find_same_product(self, a: Assignment) -> dict[str, object] | None:
        """다른 사이트 주문의 상품을 이 사이트에서 찾는다(`<key>_find_product`). 없으면 None.

        돌려주는 값: {product_url, name, model, entry_url?}. 모델코드·상품명(삼바 sku)을 함께 넘긴다 — H몰 찾기는
        원래 사이트(SSG)를 열지 않고(봇 차단) 모델코드로 다나와에서 찾는다(2026-09-27).
        """
        source = source_of(self.spec.name)
        host = urlparse(source.home or '').hostname or ''
        site_key = host.replace('www.', '')
        model = model_code_of(a.order.sku)
        out = self.script_json(
            source.find_product_script,
            {
                'source_url': a.order.product_url,
                'option': a.order.option or '',
                'model': model,
                'name': a.order.sku,
            },
            goal=(
                f'model(모델코드 {model or "없음"})·name(상품명)으로, 없으면 source_url(다른 쇼핑몰 상품 페이지)을 열어 읽은 '
                f'브랜드·품번으로 {host} 에서 같은 상품(품번 일치 우선, 없으면 브랜드+상품명 일치)을 찾아 '
                '{found, product_url, name, model} 을 돌려준다. '
                '같은 상품이 없으면 found:false. 다른 상품을 같은 것으로 치지 않는다. 결제·장바구니는 누르지 않는다.'
            ),
            check=lambda o: (
                None
                if not o.get('found')
                or (site_key and site_key in str(o.get('product_url') or '') and o.get('name'))
                else f'found 인데 이 사이트({site_key}) 상품 주소·이름이 없다'
            ),
        )
        if not out.get('found') or not str(out.get('product_url') or ''):
            return None
        return out

    def _cross_compare(
        self, a: Assignment, account: str | None, snap: dict[str, object] | None
    ) -> AgentResult | None:
        """다른 사이트(sibling)의 같은 상품과 최종 원가(결제수단 견적 포함)를 비교한다.

        다른 사이트가 더 싸면 그 사이트 에이전트가 그 계정으로 산 결과를 돌려준다. 같거나 비싸면 None(이 사이트로 산다).
        snap 이 None 이면 이 사이트 견적을 못 낸 것이다(SSG 봇 차단) — 다른 사이트에서 살 수 있으면 그쪽으로 산다.
        """
        sib = self.sibling
        if (
            sib is None
            or a.options.get('no_cross')
            or not (a.order.product_url or model_code_of(a.order.sku))
        ):
            return None
        if snap is not None and (snap.get('already_ordered') or snap.get('existing_order_no')):
            return None  # 이 사이트에서 이미 산 흔적 — 다른 사이트에서 또 사면 중복 구매다. 호출부가 거절한다
        sib_src = source_of(sib.spec.name)
        self.step(f'{self.spec.name}: 교차 비교({sib_src.id})')
        sib._dry_run = self._dry_run
        sib.evidence = []
        sib._quote_errors = []
        sib._option_ai = {}
        sib.reset_repairs()
        # 다른 사이트 견적은 제 레인에서 한다 — 견적의 '열린 주문서 탭 닫기'가 레인 밖(모든 탭)에서 돌면 이 사이트가
        # 만들어 둔 주문서까지 닫아, 이 사이트로 살 때 배송지 스크립트가 주문서를 못 찾는다
        # (실기 2026-09-26 job 207: 29CM 1계정 견적이 무신사 주문서를 닫아 '배송지 입력 검증에 실패')
        cmp = copy.copy(sib)
        cmp.bridge = sib.bridge.with_lane(f'{sib_src.key}-cross')
        cmp._last_login = None  # 새 레인 — 로그인 상태를 새로 본다
        try:
            return self._cross_compare_in_lane(a, account, snap, sib, cmp)
        finally:
            # 견적 레인이 연 탭(다른 사이트 주문서)을 닫는다 — 뒤 단계 스크립트가 그 주문서를 집지 않게
            try:
                cmp.tool('run_js', code=_CLOSE_LANE_TABS_JS, safety='no_pay')
            except AgentFailure as e:
                self.note(
                    '교차 비교', mask_text(f'{sib_src.id} 레인 탭 정리 실패: {e.reason[:80]}')
                )

    def _cross_compare_in_lane(
        self,
        a: Assignment,
        account: str | None,
        snap: dict[str, object] | None,
        sib: 'BuyerAgent',
        cmp: 'BuyerAgent',
    ) -> AgentResult | None:
        """교차 비교 본문 — 다른 사이트 상품 찾기·견적은 cmp(견적 레인), 그쪽이 더 싸면 구매는 sib(레인 밖)."""
        sib_src = source_of(sib.spec.name)
        here = source_of(self.spec.name).id
        fallback = snap is None  # 이 사이트 견적 없음(봇 차단) — 다른 사이트만 견적해 산다
        # 이 사이트 스냅샷은 받았는데 못 쓰는 값(주문서 못 엶·원가 0) — 비교 대상이 아니다. 다른 사이트가 되면 그쪽으로.
        # (실기 2026-09-27 job 258: SSG 주문서가 안 열려 원가 0 → '0 < H몰 < 0' 이 거짓이라 SSG 로 가서 배송지에서 멈췄다)
        own_bad = own_snapshot_problem(snap) if snap is not None else None
        stay = '사람에게 넘긴다' if fallback else '이 사이트로 산다'
        try:
            found = cmp._find_same_product(a)
        except AgentFailure as e:
            self.note(
                '교차 비교', mask_text(f'{sib_src.id} 상품 찾기 실패({e.reason[:60]}) — {stay}')
            )
            return None
        if not found:
            self.note('교차 비교', f'{sib_src.id} 에 같은 상품 없음 — {stay}')
            return None
        url = str(found.get('product_url'))
        own = float('inf')
        if snap is not None:
            if source_of(self.spec.name).payment_quotes and _as_float(snap.get('cost')) > 0:
                self._apply_payment_quotes(a, str(account), snap)
                snap['_quoted'] = True
            own = _as_float(snap.get('cost'))
            own_bad = own_snapshot_problem(snap)
            if own_bad:
                own = float('inf')
        order2 = a.order.model_copy(
            update={'product_url': url, 'sku': url, 'source': sib_src.id, 'account': None}
        )
        # 찾기가 준 모델코드·진입 링크(H몰 다나와 이동 링크)를 넘긴다 — sku 가 주소로 바뀌어 모델코드를 다시 못 읽는다
        extra = {
            k: str(found.get(k)) for k in ('model', 'entry_url') if str(found.get(k) or '').strip()
        }
        a2 = a.model_copy(
            update={'order': order2, 'options': {**a.options, **extra, 'no_cross': True}}
        )
        try:
            # 다른 사이트는 값만 견주면 된다 — 계정 하나로 본다(계정 전부 비교로 5분 넘게 걸렸다, 2026-11-03)
            s_acc, s_snap = cmp._pick_cheapest(a2, cmp._candidate_accounts(a2)[:1])
            if sib_src.payment_quotes and _as_float(s_snap.get('cost')) > 0:
                cmp._apply_payment_quotes(a2, s_acc, s_snap)
        except AgentFailure as e:
            self.note('교차 비교', mask_text(f'{sib_src.id} 견적 실패({e.reason[:60]}) — {stay}'))
            return None
        # 같은 품번이라도 색이 다른 상품일 수 있다 — 주문 상품의 색과 찾은 상품의 색이 안 겹치면 쓰지 않는다
        # (실기 2026-11-10 3482152956: 무신사 블루 품절 → 29CM 같은 품번 화이트를 샀다. 주문 옵션이 '100' 뿐이었다)
        clash = cross_color_conflict(
            f'{a.order.sku} {a.order.option or ""}',
            ' '.join(str(s_snap.get(k) or '') for k in ('product_name', 'selected', 'chosen')),
        )
        if clash:
            self.note(
                '교차 비교',
                f'{sib_src.id} 상품 색 {sorted(clash[1])} ≠ 주문 색 {sorted(clash[0])} — 다른 색 상품이라 쓰지 않는다',
            )
            return None
        other = _as_float(s_snap.get('cost'))
        sale = _as_float(a.order.sale_price)
        if sale > 0 and other > sale * 2:
            # 짝 사이트 원가가 판매가의 두 배를 넘으면 같은 상품이 아니다(묶음·다른 상품) — 대체로 쓰지 않는다
            # (실기 2026-11-10 무신사 품절 아디다스 양말 KR8960 37,500원 → 롯데온 정가 139,000원 상품을 골랐다)
            self.note(
                '교차 비교',
                f'{sib_src.id} {other:,.0f}원 — 판매가 {sale:,.0f}원의 두 배 넘음, 다른 상품으로 보고 버림',
            )
            return None
        if fallback:
            own_txt = '견적 없음(봇 차단·품절)'
        elif own_bad:
            own_txt = mask_text(f'{account} 견적 불가({own_bad[:60]})')
        else:
            own_txt = f'{account} {own:,.0f}원'
        self.note('교차 비교', f'{here} {own_txt} vs {sib_src.id} {s_acc} {other:,.0f}원 ({url})')
        a3 = a2.model_copy(update={'order': order2.model_copy(update={'account': s_acc})})
        if not (0 < other < own):
            if other > 0:
                # 이 사이트가 싸서 이 사이트로 산다 — 뒤 단계(배송지·주문서)가 실패하면 이 견적으로 대체 구매한다(_buy)
                self._cross_alt = (sib, a3, other)
            self._log_cross(a, f'{here} 선택 — {here} {own_txt} vs {sib_src.id} {other:,.0f}원')
            return None
        if fallback:
            why = f'{here} 봇 차단·품절 — 대체 경로'
        elif own_bad:
            why = f'{here} 견적 불가 — 대체 경로'
        else:
            why = '더 싸다'
        self.note('교차 비교', f'{sib_src.id} {why} — {sib_src.id} {s_acc} 로 산다')
        self._log_cross(
            a, f'{sib_src.id} 선택({why}) — {here} {own_txt} vs {sib_src.id} {other:,.0f}원'
        )
        # 비교용 레인의 주문서를 먼저 닫는다 — 열어 둔 채 짝 사이트가 사면 같은 계정 주문서가 둘이 되어
        # 결제수단 견적·결제창이 '주문서 탭 여러 개'로 멈춘다(실기 2026-10-02 29CM 승 2회, 9/29·9/30 각 1회)
        try:
            cmp.tool('run_js', code=_CLOSE_LANE_TABS_JS, safety='no_pay')
        except AgentFailure:
            pass
        return self._buy_sibling(sib, a3)

    def _sold_out_fallback(self, a: Assignment, e: AgentFailure) -> AgentResult | None:
        """이 사이트 품절 — 짝(sibling)·대체 소싱처(fallbacks)를 차례로 찾아 같은 상품이 있는 곳에서 산다. 없으면 None.

        품절이면 바로 취소중으로 넘겨 이행률이 떨어졌다(사용자 2026-11-05: 무신사 품절 양말이 롯데온 백화점에 재고).
        """
        if a.options.get('no_cross'):
            return None
        order = [x for x in (self.sibling, *self.fallbacks) if x is not None]
        seen: set[int] = set()
        keep = self.sibling
        try:
            for alt in order:
                if id(alt) in seen:
                    continue
                seen.add(id(alt))
                alt_id = source_of(alt.spec.name).id
                self.note(
                    '품절 대체',
                    mask_text(
                        f'이 사이트 품절({e.reason[:60]}) — {alt_id} 에서 같은 상품을 찾는다'
                    ),
                )
                self.sibling = alt
                delegated = self._cross_compare(a, None, None)
                if delegated is not None:
                    return delegated
        finally:
            self.sibling = keep
        return None

    def _buy_sibling(self, sib: 'BuyerAgent', a3: Assignment) -> AgentResult:
        """교차 비교 짝(sib)으로 산다. 이 사이트 근거를 앞에 붙인다."""
        result = sib(a3)
        return result.model_copy(update={'evidence': (*self.evidence, *result.evidence)})

    def _log_cross(self, a: Assignment, text: str) -> None:
        """교차 비교 결론을 하네스 로그에도 남긴다 — 근거(evidence)는 체크포인트에만 있어 로그로는 못 봤다(job 258)."""
        logger.info('%s 교차 비교: %s', a.order.order_no, mask_text(text))

    def _quote_parallel(
        self, a: Assignment, accounts: list[str]
    ) -> list[tuple[str, dict[str, object]]]:
        """계정마다 레인을 붙여 동시에 견적한다. 근거·실패 사유·받은 쿠폰은 계정 순서대로 모은다."""
        import concurrent.futures

        key = source_of(self.spec.name).key

        def run(account: str) -> tuple[str, dict[str, object] | None, 'BuyerAgent']:
            clone = copy.copy(self)
            clone.bridge = self.bridge.with_lane(f'{key}-{account}')
            clone.evidence = []
            clone._quote_errors = []
            clone._quote_skips = []
            clone._last_login = None
            clone._issued = {}
            try:
                return account, clone._quote(a, account), clone
            finally:
                # 견적이 끝난 계정의 탭은 바로 닫는다 — 다음 계정을 보는 동안 열어 두면 탭이 쌓여 리소스를 먹는다
                # (사용자 2026-09-28: 체크한 계정은 닫고 안 쓰는 것도 닫아라). 이긴 계정 주문서는 뒤에서 다시 만든다
                try:
                    clone.tool('run_js', code=_CLOSE_LANE_TABS_JS, safety='no_pay')
                except AgentFailure as e:
                    clone.note(
                        '계정 비교', mask_text(f'{account} 레인 탭 정리 실패: {e.reason[:80]}')
                    )

        self.step(f'{self.spec.name}: 계정 {len(accounts)}개 동시 비교')
        # 동시 실행 수 제한 — PC 가 바쁘면 탭 6개를 한꺼번에 띄울 때 페이지 호출이 20초 제한을 넘는다
        # (실기 2026-09-28: ABC 6계정·무신사 4계정 전부 '응답 없음'). SAMBA_ACCOUNT_WORKERS 로 조절한다
        workers = max(1, min(len(accounts), int(os.environ.get('SAMBA_ACCOUNT_WORKERS') or 2)))
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            outs = list(pool.map(run, accounts))
        # 레인이 연 탭(각 계정 주문서)은 run() 이 계정마다 끝나는 즉시 닫았다 — 이긴 계정 주문서를 레인 밖에서
        # 다시 만들 때 저장 스크립트가 다른 계정 주문서를 집지 않는다
        quotes: list[tuple[str, dict[str, object]]] = []
        issued = dict(getattr(self, '_issued', {}))
        for account, q, clone in outs:
            self.evidence.extend(clone.evidence)
            self._quote_errors.extend(clone._quote_errors)
            self._quote_skips.extend(clone._quote_skips)
            issued.update(getattr(clone, '_issued', {}))
            if q is not None:
                quotes.append((account, q))
        self._issued = issued
        return quotes

    def _quick_rank(self, a: Assignment, accounts: list[str]) -> list[str] | None:
        """계정별 빠른 가격(상품 페이지 할인가 − 최대 적립)이 싼 순서로 계정을 세운다. 값을 못 읽은 계정은 뒤(원래 순서).

        빠른 비교가 없는 소싱처, 계정이 하나, 모든 계정의 값을 못 읽음이면 None(주문서로 모두 비교한다).
        같은 값이면 앞 계정(키마스터 결제 우선순위)이 앞선다.
        """
        source = source_of(self.spec.name)
        if not source.quick_compare or len(accounts) < 2 or not a.order.product_url:
            return None
        import concurrent.futures

        # 주문 옵션(스냅샷과 같은 표기) — 옵션마다 값이 다른 상품은 스크립트가 이 옵션 칩을 눌러 그 옵션의 값을 읽는다
        order_size = json.loads(snapshot_args(self.spec.name, a.order)).get('size')

        def run(account: str) -> tuple[str, float | None]:
            bridge = (
                self.bridge.with_lane(f'{source.key}-q-{account}')
                if self.parallel_accounts
                else self.bridge
            )
            quick_args: dict[str, object] = {'sku': a.order.product_url, 'profile': account}
            if order_size:
                quick_args['size'] = order_size
            try:
                raw = bridge.call(
                    'run_script',
                    name=source.quick_price_script,
                    args=json.dumps(quick_args, ensure_ascii=False),
                ).result
                out = json.loads(split_page_dialogs(raw)[0])
            except Exception:  # noqa: BLE001 — 빠른 비교 실패는 주문서 비교로 넘긴다
                return account, None
            finally:
                if self.parallel_accounts:
                    try:
                        bridge.call('run_js', code=_CLOSE_LANE_TABS_JS, safety='no_pay')
                    except Exception:  # noqa: BLE001 — 정리 실패가 주문서 비교를 막으면 안 된다
                        logger.warning('빠른 비교 전용 레인 탭 정리 실패: %s', source.key)
            if not isinstance(out, dict) or out.get('logged_in') is False:
                return account, None
            price = _as_float(out.get('my_price'))
            if price <= 0:
                return account, None
            if out.get('option_priced') and not out.get('option_picked'):
                # 옵션마다 값이 다른 상품인데 주문 옵션 칩을 못 골랐다 — 화면가는 싼 옵션 기준이라 주문 옵션의 값이 아니다.
                # 주문서와 견주면 쿠폰이 원래 안 붙는 옵션을 '쿠폰 미적용 의심'으로 멈춘다(실기 2026-11-30 20261130A1C864:
                # 290 은 60,990원·쿠폰 없음인데 고르기 전 화면가 40,040원과 견줘 3계정 모두 멈춤). 순위에만 쓴다
                unpicked.append(account)
            else:
                # 상품 화면 '나의 할인가'(쿠폰 반영) — 주문서 총액이 이보다 크게 비싸면 쿠폰이 빠진 것이다(_order_prep 검사)
                my_prices[account] = price
            return account, price - _as_float(out.get('max_reward'))

        my_prices: dict[str, float] = {}
        unpicked: list[str] = []
        self._quick_my_prices = my_prices
        self.step(f'{self.spec.name}: 계정 {len(accounts)}개 빠른 비교(할인가·최대 적립)')
        workers = (
            max(1, min(len(accounts), int(os.environ.get('SAMBA_ACCOUNT_WORKERS') or 2)))
            if self.parallel_accounts
            else 1
        )
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            scores = list(pool.map(run, accounts))
        valid = [(acc, v) for acc, v in scores if v is not None]
        if not valid:
            self.note('빠른 비교', '계정별 값을 못 읽음 — 주문서로 비교한다')
            return None
        # sorted 는 안정 정렬 — 같은 값이면 앞(우선순위 높은) 계정이 앞선다
        ranked = [acc for acc, _ in sorted(valid, key=lambda x: x[1])]
        self._quick_scores = dict(valid)  # 동률 판정(적립금 사용 계정 우선)에 쓴다
        ranked += [acc for acc, v in scores if v is None]
        self.note(
            '빠른 비교',
            ' · '.join(f'{acc} {v:,.0f}' for acc, v in scores if v is not None) + f' → {ranked[0]}',
        )
        if unpicked:
            self.note(
                '빠른 비교',
                f'옵션마다 값이 다른 상품인데 주문 옵션({order_size or "없음"}) 칩을 못 골랐다({", ".join(unpicked)}) — '
                '화면가를 쿠폰 검사에 쓰지 않는다',
            )
        return ranked

    def _quote_batch(
        self, a: Assignment, accounts: list[str]
    ) -> list[tuple[str, dict[str, object]]]:
        """계정들의 견적(레인이 있으면 동시에). 살 수 있는 계정만 돌려준다."""
        if self.parallel_accounts and len(accounts) > 1:
            return self._quote_parallel(a, accounts)
        quotes: list[tuple[str, dict[str, object]]] = []
        for account in accounts:
            q = self._quote(a, account)
            if q is not None:
                quotes.append((account, q))
        return quotes

    def _payable_only(
        self, quotes: list[tuple[str, dict[str, object]]]
    ) -> list[tuple[str, dict[str, object]]]:
        """키마스터에 허용 결제수단의 결제 항목이 있는 계정만 남긴다.

        결제 항목(비밀번호·카드)이 하나도 없는 계정은 살 수 없다(실기 2026-09-25: buyer03 이 최저로 뽑혀
        견적 없이 진행, 엉뚱한 탭·카드로 결제됐다).
        """
        out = []
        for account, q in quotes:
            payable = self._payable_providers(account)
            allowed = self._allowed_providers(account)
            if payable is not None and not (payable & allowed if allowed is not None else payable):
                self.note(
                    '계정 비교', f'{account}: 허용 결제수단의 키마스터 결제 항목 없음 — 비교에서 뺌'
                )
                continue
            out.append((account, q))
        return out

    def _account_reasons_only(self, n_err: int, n_skip: int) -> bool:
        """이번 견적에서 빠진 사유(n_err·n_skip 뒤로 쌓인 것)가 모두 계정 사유인가 — 그러면 다른 계정은 살 수 있다."""
        errors = self._quote_errors[n_err:]
        skips = self._quote_skips[n_skip:]
        if not (errors or skips):
            return False
        # '주문서 옵션 못 읽음'(주문서가 비었다 — "주문할 상품이 존재하지 않습니다")도 계정 사유로 본다:
        # 실기 2026-09-28 무신사 언더웨어·KS4343 은 buyer01 만 주문서가 비고 buyer02 는 열렸다
        return all(is_account_failure(e) for e in errors) and all(
            UNPAYABLE_SKIP in x or ORDER_FORM_UNREADABLE_SKIP in x for x in skips
        )

    def _prefer_points_user(
        self,
        a: Assignment,
        quotes: list[tuple[str, dict[str, object]]],
        ranked: list[str],
        tried: list[str],
    ) -> list[tuple[str, dict[str, object]]]:
        """빠른 비교가 같은 값이고 이긴 계정이 적립금을 못 쓰면(보유 5만원 미만) 같은 값의 다음 계정을 견적해
        적립금을 쓰는 쪽을 고른다(사용자 2026-09-28: buyer01 적립금 5만 미만이면 buyer02 로).

        원가가 같아야 바꾼다(사용 적립금은 원가에 더하므로 원가 자체는 같다). 견적 하나가 더 든다.
        """
        scores: dict[str, float] = getattr(self, '_quick_scores', {}) or {}
        if len(quotes) != 1 or not scores:
            return quotes
        acc, snap = quotes[0]
        if snap.get('points_balance') is None:
            return (
                quotes  # 보유 적립금을 못 읽었으면 판단하지 않는다(모르는 값을 0 으로 보지 않는다)
            )
        balance = _as_float(snap.get('points_balance'))
        if acc not in scores:
            return quotes
        tied = [b for b in ranked if b != acc and b not in tried and scores.get(b) == scores[acc]]
        if not tied:
            return quotes
        # 같은 값인 계정들을 마저 견적해 보유 적립금이 가장 많은 쪽을 고른다
        # (사용자 2026-10-03 "동일 조건이면 무신사 적립금 많은 계정"). 견적이 계정 수만큼 더 든다
        self.note(
            '계정 전환',
            f'{acc}: 적립금 {balance:,.0f}원 — 같은 값 {", ".join(tied)} 의 적립금을 견줘 본다',
        )
        tried.extend(tied)
        try:
            got = self._payable_only(self._audit_quotes(a, self._quote_batch(a, tied)))
        except AgentFailure as e:
            self.note(
                '계정 전환',
                mask_text(f'{", ".join(tied)}: 견적 불가({e.reason[:60]}) — {acc} 로 산다'),
            )
            return quotes
        cost = _as_float(snap.get('cost'))
        # 원가가 더 비싸지 않은 것만 — 적립금은 원가에 더하므로 원가 자체가 같아야 바꾸는 뜻이 있다
        same = [(b, s) for b, s in got if _as_float(s.get('cost')) <= cost]
        if not same:
            self.note('계정 전환', f'같은 값 계정이 더 비싸거나 견적 없음 — {acc} 로 산다')
            return quotes
        acc2, snap2 = max(same, key=lambda q: _as_float(q[1].get('points_balance')))
        if _as_float(snap2.get('points_balance')) > balance:
            self.note(
                '계정 선택',
                f'{acc2} — 원가 같고 보유 적립금 {_as_float(snap2.get("points_balance")):,.0f}원'
                f'(사용 {_as_float(snap2.get("points_used")):,.0f}원)으로 가장 많다',
            )
            return [(acc2, snap2)]
        self.note('계정 전환', f'{acc} 적립금 {balance:,.0f}원이 가장 많다 — 그대로 산다')
        return quotes

    def _pick_cheapest(self, a: Assignment, accounts: list[str]) -> tuple[str, dict[str, object]]:
        """계정마다 견적을 내고 원가가 가장 낮은 계정(같으면 앞 계정)과 그 스냅샷을 고른다.

        빠른 비교가 있는 소싱처는 빠른 가격이 싼 순서로 한 계정씩 주문서를 만든다. 그 계정이 계정 사유
        (구매 수량 한도·로그인 안 됨·결제 항목 없음)로 빠지면 다음으로 싼 계정으로 잇는다 — 다른 계정은 살 수 있다
        (실기 2026-09-27 무신사 가방: buyer01 이 7일 구매 한도에 걸렸는데 나머지 3계정을 시도하지 않았다).
        상품 사유(품절·옵션 없음·스크립트 실패)면 거기서 멈춘다.

        스크립트는 가장 최근 주문서 탭을 읽으므로, 이긴 계정이 마지막으로 연 계정이 아니면
        다시 로그인·스냅샷해서 그 주문서를 최신 탭으로 만든다.
        """
        self._quote_errors = []
        self._quote_skips: list[str] = []
        ranked = self._quick_rank(a, accounts)
        batches = (
            quick_batches(ranked, getattr(self, '_quick_scores', {}) or {})
            if ranked
            else [accounts]
        )
        if ranked and len(batches[0]) > 1:
            self.note(
                '빠른 비교',
                '화면가는 참고만 — 계정 전부를 주문서(쿠폰·결제수단 적립·청구할인)로 비교한다',
            )
        tried: list[str] = []
        quotes: list[tuple[str, dict[str, object]]] = []
        unpayable = False
        parallel = False
        for batch in batches:
            if tried:
                self.note(
                    '계정 전환',
                    f'{tried[-1]}: 계정 사유로 못 삼 — 다음으로 싼 계정 {batch[0]} 로 잇는다',
                )
            n_err, n_skip = len(self._quote_errors), len(self._quote_skips)
            parallel = self.parallel_accounts and len(batch) > 1
            got = self._quote_batch(a, batch)
            tried.extend(batch)
            if got:
                got = self._payable_only(self._audit_quotes(a, got))
                if got:
                    quotes = self._prefer_points_user(a, got, ranked or [], tried)
                    break
                unpayable = True  # 결제 항목 없음도 계정 사유다 — 다음 계정으로 잇는다
                continue
            if not self._account_reasons_only(n_err, n_skip):
                break
        accounts = tried
        gap_only = [e for e in self._quote_errors if '쿠폰 미적용 의심' in e.reason]
        if (
            not quotes
            and len(gap_only) >= 2
            and len(gap_only) == len(self._quote_errors)
            and not self._quote_skips
        ):
            # 모든 계정이 같은 폭으로 비싸다 — 쿠폰이 빠진 게 아니라 상품 화면 할인가가 주문서에 없는 할인을 담은 것이다
            # (2026-11-03 4080: 4계정 모두 5천원 넘게 차이). 가장 싼 계정의 주문서 값으로 산다(마진 검사는 그대로)
            self.note(
                '계정 선택',
                f'{len(gap_only)}계정 모두 화면가보다 비쌈 — 주문서 값으로 {accounts[0]} 견적',
            )
            # 이 주문이 끝날 때까지 끈다 — 고른 뒤 구매용 주문서를 다시 만들 때도 같은 검사에 걸렸다(4080 재시도)
            self._coupon_gap_off = True
            quotes = self._payable_only(self._quote_batch(a, [accounts[0]]))
        if not quotes:
            if unpayable:
                raise AgentFailure(
                    'needs_ai', '결제 항목이 있는 계정이 없다(키마스터)', FailReason.CARD_MISSING
                )
            # 어느 계정도 스냅샷까지 못 갔고 전부 사람 확인(로그인 실패·캡차)이면 그 사유가 맞다 — 품절이 아니다
            errors = self._quote_errors
            if len(errors) == len(accounts) and all(e.status == 'needs_ai' for e in errors):
                first = errors[0]
                raise AgentFailure(
                    'needs_ai', f'모든 계정 불가 — {first.reason}', first.fail_reason
                )
            # 계정 사유로 빠진 계정 말고는 모두 '주문 옵션이 품절 표시로 떠 있다'면 확정 품절 — 다시 돌려도 같다
            if (
                self._quote_skips
                and all(is_confirmed_sold_out_skip(x) for x in self._quote_skips)
                and all(is_account_failure(e) for e in errors)
            ):
                raise AgentFailure(
                    'fail',
                    mask_text(
                        f'{CONFIRMED_SOLD_OUT}: {", ".join(accounts)} — {self._quote_skips[0]}'
                    ),
                    FailReason.OUT_OF_STOCK,
                )
            # 계정별 사유를 함께 남긴다 — 진짜 품절인지 스크립트·로그인 실패인지 가려야 한다(실기: 3건 모두 원인 불명)
            why = (
                '; '.join([e.reason[:60] for e in errors[:4]] + self._quote_skips[:4])
                or '견적 없음'
            )
            # 품절 확증이 없는 실패는 품절이 아니다 — 사람 확인으로 넘긴다
            # (실기 2026-09-28: 옵션 목록을 못 읽은 건들이 out_of_stock 으로 나가 재고X·취소요청이 찍혔다)
            raise AgentFailure(
                'needs_ai',
                mask_text(
                    f'모든 계정에서 살 수 없다(품절 미확인·실패): {", ".join(accounts)} — {why}'
                ),
                FailReason.UNKNOWN,
            )
        # 원가가 같으면 보유 적립금이 많은 계정(사용자 2026-10-03 "동일 조건이면 무신사 적립금 많은 계정"),
        # 그것도 같으면 먼저 비교한 계정(min 은 같은 값이면 앞 것을 준다)
        winner, snap = min(
            quotes,
            key=lambda q: (_as_float(q[1].get('cost')), -_as_float(q[1].get('points_balance'))),
        )
        cost = _as_float(snap.get('cost'))
        self.note('계정 선택', f'{winner} — 원가 최저 {cost:,.0f}원 (비교 {len(accounts)}계정)')
        if parallel or winner != accounts[-1]:
            # 동시 비교면 이긴 계정의 주문서를 레인 밖(뒤 단계가 보는 곳)에서 다시 만든다
            self._login_as(winner)
            snap = self._snapshot(a, winner)
        return winner, snap

    def _check_account(self, want: str, snap: dict[str, object]) -> None:
        """스냅샷이 로그인 계정을 알려 주면 고른 소싱 계정과 대조한다. 다르면 사람에게 넘긴다.

        실기: 사이트가 아이디 대신 표시 이름(한글 별명 '김사무1')을 돌려주는 곳이 있다 —
        아이디끼리 비교할 때만 불일치로 본다. 표시 이름이면 대조를 못 했다고 남기고 지나간다.
        """
        seen = str(snap.get('account') or '').strip()
        if not (want and seen):
            return
        if want.lower() in seen.lower():
            return
        if not _LOGIN_ID.fullmatch(seen):
            self.note('로그인 계정', f'표시 이름이라 대조 불가: {seen} (주문 계정 {want})')
            return
        raise AgentFailure(
            'needs_ai',
            f'다른 계정으로 로그인돼 있다: {seen} (주문 계정 {want})',
            FailReason.PERMISSION_DENIED,
        )

    # 삼바웨이브 주문 조회(factory 가 꽂는다) — 구매를 시작하기 전에 이미 산 주문인지 본다
    order_lookup: Callable[[str], object] | None = None

    def _already_bought(self, a: Assignment) -> None:
        """사람이 직접 사서 소싱주문번호를 넣은 주문은 견적부터 하지 않는다(2026-11-03 당근 941: 산 주문을 다시 견적)."""
        if self.order_lookup is None or a.options.get('rebuy_of'):
            return
        try:
            current = self.order_lookup(a.order.wave_key)
        except WaveError:
            return  # 확인 못 하면 결제 직전 재조회가 다시 막는다
        sourcing_no = str(getattr(current, 'sourcing_order_number', '') or '').strip()
        if sourcing_no:
            raise AgentFailure(
                'fail', f'이미 소싱주문번호가 있다: {sourcing_no}', FailReason.DUPLICATE
            )

    skydive_required = False  # 메인 실행기가 직접 설정한다. 외부 주문 옵션으로 끌 수 없다.

    def _buy(self, a: Assignment) -> AgentResult:
        self.evidence = []
        self._current_order_no = a.order.order_no
        self._no_kakao = bool(a.options.get('no_kakao'))
        # 카카오머니 요청이 미승인(잔액 부족 등)이었던 주문 — 머니만 빼고 다음으로 싼 수단을 고른다(사용자 2026-11-11)
        self._no_kakao_money = bool(a.options.get('no_kakao_money'))
        # 이 주문에서 뺄 결제 제공자(예: ['site'] — 롯데온 L.PAY 비밀번호 창이 안 떠 멈춘 주문, 2026-11-06)
        # 작업 옵션 값은 글자로 온다(Assignment.options: dict[str, str]) — "['site']"·"site,kakao" 모두 받는다
        self._exclude_pay = set(re.findall(r'[a-z]+', str(a.options.get('exclude_pay') or '')))
        if self._exclude_pay or self._no_kakao or self._no_kakao_money:
            # 결제수단을 빼 두면 최저가가 아닌 수단으로 사게 된다 — 최저가가 아니면 사지 않고 사람에게 넘긴다
            # (사용자 2026-11-12: 최저가 아니면 사지 말고 보고·메모. Claude 가 수단을 빼서 2번째로 싼 토스로 돌렸다)
            raise AgentFailure(
                'needs_ai',
                '결제수단 제외 옵션이 있어 최저가가 아닌 수단으로 살 수 있다 — 사지 않음(최저가 수단 문제를 고친 뒤 옵션을 지우고 다시)',
                FailReason.UNKNOWN,
            )
        self._coupon_gap_off = False
        target = os.getenv('SAMBA_SKYDIVE_ENURI_ORDER')
        if self.skydive_required or target:
            from samba_agent.agents.skydive_enuri import review

            self.skydive_choice = self.skydive_prepared = None
            if not a.order.wave_id or (target and a.order.wave_id != target):
                return AgentResult(status='needs_ai', fail_reason=FailReason.VERIFY_MISMATCH,
                                   reason='Skydive 미호출 — 지정 주문과 불일치 또는 Wave 행 누락')
            if target:
                # 한 주문 지정 시험은 Skydive 만 — 기존 경로로 새지 않는다
                return review(self, a, model_code_of(a.order.sku))
            # 사장님 지시(2026-12-22): Skydive 방식으로만 주문한다. 맡을 수 없는 주문은 사지 않고 멈춘다 —
            # 예전 구매 경로로 넘기지 않는다(8935 ABC·8940 무신사가 예전 경로로 사졌다)
            from samba_agent.agents.skydive_enuri import SkydiveNotApplicable
            from samba_agent.agents.skydive_sellers import seller_of

            if a.order.source == 'REXMONDE' and source_of(self.spec.name).id == 'REXMONDE':
                # 18시 묶음 규칙(합계 150,000원)은 그대로 — 못 채우면 다음 날로 넘긴다. 살 차례가 되면 묶음 안에서 비교한다
                self._ship_key = self._ship_resolved = ''
                self._ship_districts = []
                return self._rexmonde_bundle(a)
            why = f'{a.order.source} 는 아직 Skydive 결제에 연결되지 않은 소싱처'
            if seller_of(a.order.source) is not None:
                try:
                    return review(self, a, model_code_of(a.order.sku))
                except SkydiveNotApplicable as exc:
                    why = str(exc)
            logger.info('Skydive 멈춤 %s: %s', a.order.order_no, why)
            return AgentResult(status='needs_ai', fail_reason=FailReason.VERIFY_MISMATCH,
                               reason=f'Skydive 로 살 수 없어 사지 않고 멈춤 — {why}')
        return self._buy_without_skydive(a)

    def _buy_without_skydive(self, a: Assignment) -> AgentResult:
        """Skydive 이전 구매 경로 — 소싱처 화면을 하네스가 직접 읽어 주문서까지 만든다."""
        if source_of(self.spec.name).id == 'REXMONDE':
            # 개당 15만원 이상은 즉시, 나머지는 18시 묶음. 둘 다 사무실 까대기.
            # 단독 경로의 마진 미달 자동 취소도 여기서 막힌다(대기는 실패가 아니다)
            self._ship_key = ''
            self._ship_resolved = ''
            self._ship_districts = []
            return self._rexmonde_bundle(a)
        self._already_bought(a)
        # 결제 직전 주소 대조 열쇠 — 앞 주문 것이 남아 이 주문을 엉뚱하게 통과·차단하지 않게 매번 비운다
        self._ship_key = ''
        self._ship_resolved = ''
        self._ship_districts: list[str] = []
        source0 = source_of(self.spec.name)
        if source0.gift_unless_poison and self._shipping_fn is not None:
            try:
                ship0 = self._shipping_fn(a.order.wave_key, 'direct')
            except (WaveError, AgentFailure):
                ship0 = {}
            if lotteon_undeliverable(str(ship0.get('address') or '')):
                # 이 사이트로는 못 산다 — 교차 비교 짝(SSG)만 견적해 산다(봇 차단 때와 같은 경로)
                self.note(
                    '교차 비교',
                    '롯데온 판매자가 이 받는 곳으로 못 보내는 지역(학습) — 짝 소싱처만 견적한다',
                )
                if self.sibling is not None:
                    delegated0 = self._cross_compare(a, None, None)
                    if delegated0 is not None:
                        return delegated0
                raise AgentFailure(
                    'fail',
                    '롯데온 판매자가 이 받는 곳으로 배송하지 못하는 지역(학습) — 건너뛴다',
                    FailReason.UNKNOWN,
                )
        # 주문마다 비교 기준을 비운다 — 앞 주문의 계정 원가(예: 89,000)가 남아 다음 주문 검사를 잘못 걸었다(실기 2026-09-25)
        self._expect_cost = {}
        self._issued = {}
        # 교차 비교에서 진 짝 사이트 견적(sib, 배정, 원가) — 이 사이트 진행이 실패하면 그것으로 산다
        self._cross_alt: tuple[BuyerAgent, Assignment, float] | None = None
        # 계정 비교(사용자 지시 2026-09-23) — 주문 지정 계정이 없으면 키마스터 계정마다 주문서까지
        # 만들어 원가를 비교하고 가장 싼 계정으로 산다
        accounts = self._candidate_accounts(a)
        try:
            if len(accounts) == 1:
                account = accounts[0]
                self._login_as(account)
                snap = self._snapshot(a, account)
                why = (
                    '작업 옵션 지정 계정' if a.options.get('account') else '키마스터의 유일한 계정'
                )
                self.note('계정 선택', f'{account} — {why}')
            else:
                account, snap = self._pick_cheapest(a, accounts)
        except AgentFailure as e:
            # 이 사이트가 봇 차단(SSG PerimeterX)이면 교차 비교 짝(H몰)만 견적해 산다 — 이 사이트는 다시 열지 않는다
            # 이 사이트 품절도 짝 소싱처에서 같은 상품을 찾아 산다 — 품절이면 바로 취소로 넘겨 이행률이 떨어졌다
            # (사용자 2026-11-05: 무신사 품절 양말이 롯데온에 재고 있는데 취소됨)
            sold_out = e.fail_reason is FailReason.OUT_OF_STOCK
            if sold_out and BLOCKED_REASON not in e.reason:
                delegated = self._sold_out_fallback(a, e)
                if delegated is not None:
                    return delegated
                raise
            if self.sibling is None or BLOCKED_REASON not in e.reason:
                raise
            self.note(
                '교차 비교',
                mask_text(f'이 사이트 견적 불가({e.reason[:60]}) — 짝 소싱처만 견적한다'),
            )
            delegated = self._cross_compare(a, None, None)
            if delegated is not None:
                return delegated
            raise

        # 무신사 ↔ 29CM 같은 상품을 같이 비교해 더 싼 쪽에서 산다(사용자 2026-09-24)
        delegated = self._cross_compare(a, account, snap)
        if delegated is not None:
            return delegated
        try:
            return self._buy_here(a, accounts, account, snap)
        except AgentFailure as e:
            # 이 사이트가 싸서 골랐는데 주문서·배송지 단계에서 막혔다 — 결제 전이니 교차 비교 짝 견적으로 대체 구매한다
            # (사용자 2026-09-27: SSG 스냅샷·배송지 실패 시 H몰로). 중복 구매 흔적은 대체하지 않는다
            alt = self._cross_alt
            if alt is None and e.fail_reason is FailReason.OUT_OF_STOCK:
                # 옵션 단계에서 확정 품절 — 다른 소싱처에 같은 상품이 있으면 그쪽에서 산다(사용자 2026-11-05)
                delegated = self._sold_out_fallback(a, e)
                if delegated is not None:
                    return delegated
                raise
            if alt is None or e.fail_reason is FailReason.DUPLICATE:
                raise
            # 최저가 사이트가 배송지·주문서 같은 진행 단계에서 막혔다고 더 비싼 짝 사이트로 사지 않는다 — 막힌 원인을
            # 고칠 때까지 멈춘다(사용자 2026-11-12: 최저가 아니면 사지 말고 보고. 실기: 롯데온 69,168 → SSG 145,796 대체 시도)
            if alt[2] > 0:
                raise
            # 페이지 읽기 경합(page busy)은 잠깐의 앱 상태라 다시 하면 된다 — 비싼 짝 소싱처로 갈아타지 않는다
            # (실기 2026-11-07 무신사 32,150 → 29CM 46,325 대체 3번, 29CM 금고 잠김으로 멈춤)
            if 'page busy' in e.reason or '페이지 읽기 경합' in e.reason:
                raise
            self._cross_alt = None
            sib, a3, other = alt
            sib_id = source_of(sib.spec.name).id
            here = source_of(self.spec.name).id
            self.note(
                '교차 비교',
                mask_text(
                    f'{here} 진행 실패({e.reason[:60]}) — {sib_id} {a3.order.account} {other:,.0f}원으로 대체 구매'
                ),
            )
            self._log_cross(a, f'{here} 진행 실패 → {sib_id} 대체({e.reason[:60]})')
            return self._buy_sibling(sib, a3)

    def _buy_here(
        self, a: Assignment, accounts: list[str], account: str, snap: dict[str, object]
    ) -> AgentResult:
        """계정·스냅샷을 정한 뒤 이 사이트에서 결제 직전까지 준비한다(옵션·배송지·결제수단)."""
        self._check_account(account, snap)
        if (
            source_of(self.spec.name).payment_quotes
            and not snap.get('_quoted')
            and _as_float(snap.get('cost')) > 0
            and not snap.get('already_ordered')
            and not snap.get('existing_order_no')
        ):
            self._apply_payment_quotes(a, account, snap)
        if snap.get('_unpayable'):
            raise AgentFailure(
                'needs_ai',
                f'{account}: 허용 결제수단으로 낼 수 없다(키마스터 결제 항목)',
                FailReason.CARD_MISSING,
            )
        # 같은 상품을 이미 산 흔적 — 옵션 선택 전에 끝낸다(규칙 파일 §3)
        if snap.get('already_ordered') or snap.get('existing_order_no'):
            raise AgentFailure(
                'fail', f'이미 구매한 흔적이 있다: {a.order.sku}', FailReason.DUPLICATE
            )

        options = [str(o) for o in (snap.get('options') or [])]
        # SSG 상품 페이지의 '선물포장 & 쇼핑백 신청' 은 옵션이 아니라 추가 신청 칸이다 — 옵션 후보로 치면 '대표단품 FREE' 주문에
        # 그 칸이 골라진다(실기 2026-11-26 SSG 엠포리오아르마니 타이 758108632514579, 결제 직전 대조가 막아 결제는 안 됐다)
        options = [o for o in options if not _ADDON_OPTION_RE.search(o)]
        if not options and single_item_ok(a.order.option, snap):
            # 옵션 선택란이 없는 단일 상품(프리사이즈 한 가지) — 주문서가 열렸고 색상이 상품명과 맞으면 그 상품이다
            # (실기 2026-09-30 롯데온 노스페이스 힙색 'BLK(BLACK) FREE')
            options = [str(a.order.option or '(옵션 없음)')]
            snap['selected'] = a.order.option or ''
            self.note(
                '옵션 목록',
                f'선택란 없는 단일 상품 — 주문 옵션 [{a.order.option or "없음"}] 그대로',
            )
        if not options:
            if snapshot_sold_out(snap):
                # 한 계정으로만 산 경우(주문 지정 계정 등)도 상품 전체 품절 표시면 확정 품절 — 다시 돌려도 같다
                raise AgentFailure(
                    'fail',
                    mask_text(f'{CONFIRMED_SOLD_OUT}: {account} — {SOLD_OUT_PRODUCT_SKIP}'),
                    FailReason.OUT_OF_STOCK,
                )
            # 선택지를 하나도 못 읽었고 품절 표시도 없다 — 스크립트가 못 읽은 것이지 품절이 아니다
            raise AgentFailure(
                'needs_ai',
                f'옵션 목록을 못 읽었다(품절 미확인): {a.order.sku}',
                FailReason.UNKNOWN,
            )
        self.note('옵션 목록', ', '.join(options))

        # 주문 옵션과 맞는 후보만 남긴다 — 모델이 "가장 가까운 220" 을 골라 230 주문에 220 을 넣을 뻔했다(실기).
        # 맞는 후보가 없으면 품절, 하나면 그대로, 여럿이면 그 안에서만 모델이 고른다
        candidates = collapse_same_option_candidates(self._match_options(options, a.order.option))
        if not candidates:
            if sold_out_option_listed(options, a.order.option):
                raise AgentFailure(
                    'fail',
                    mask_text(
                        f'{CONFIRMED_SOLD_OUT}: 주문 옵션 [{a.order.option}] 품절 표시 '
                        f'{sold_out_option_matches(options, a.order.option)}'
                    ),
                    FailReason.OUT_OF_STOCK,
                )
            # 목록에 아예 없는 옵션은 품절 확증이 아니다 — 사람 확인
            raise AgentFailure(
                'needs_ai',
                f'주문 옵션 [{a.order.option}] 이 선택지에 없다(품절 미확인): {options}',
                FailReason.UNKNOWN,
            )
        no_extra = str(snap.get('chosen') or '')
        if (
            self.spec.name == 'buyer.musinsa'
            and not a.order.option
            and no_extra in candidates
            and re.fullmatch(r'(?:선택\s*)?(?:안함|없음)', no_extra)
        ):
            picked = Decision(choice=no_extra, reason='옵션 없는 본품 — 추가 상품 선택 안함 확인')
        elif len(candidates) == 1:
            picked = Decision(
                choice=candidates[0], reason=f'주문 옵션 [{a.order.option}] 과 일치하는 후보가 하나'
            )
        elif not a.order.option and getattr(self, 'skydive_required', False):
            # 주문에 옵션이 없는데('단일상품') 소싱처에는 고를 것이 여럿 — 짐작으로 사지 않는다(실기 2026-12-22 8982 에서 옵션 없는 주문을 받기 시작)
            raise AgentFailure(
                'needs_ai', f'주문에 옵션이 없는데 소싱처 선택지가 여러 개: {candidates}', FailReason.UNKNOWN
            )
        else:
            picked = self.decide_once(
                f'{a.rules}\n\n주문 {a.order.order_no} 의 SKU {a.order.sku} 에 맞는 옵션을 고르라.\n'
                f'후보(주문 옵션과 맞는 것만): {candidates}',
                Decision,
            )
        resolved = resolve_choice(picked.choice, candidates)
        if resolved is not None:
            picked = Decision(choice=resolved, reason=picked.reason)
        if picked.choice not in candidates:
            # 2단 옵션(색상 + 사이즈)은 후보가 'BLK'·'95(77)' 처럼 단계별로 따로 온다 — 모델이 둘을 합쳐 답하면
            # 그 조각이 전부 후보에 있을 때 주문 옵션 그대로를 고른 것으로 본다(실기 2026-09-28 SSG 'BLK/95(77)')
            # 조각은 먼저 '/' 로만 나눠 본다 — '29 핑크 / 240' 처럼 색상 이름에 띄어쓰기가 든 후보는 공백까지
            # 나누면 '29'·'핑크' 가 후보에 없어 판정 실패로 끝났다(실기 2026-10-15 SSG 푸마 실리아 2192)
            coarse = [t.strip() for t in picked.choice.split('/') if t.strip()]
            fine = [t for t in re.split(r'[,/·\s]+', picked.choice) if t]
            parts = coarse if len(coarse) >= 2 and all(t in candidates for t in coarse) else fine
            if len(parts) >= 2 and all(t in candidates for t in parts) and a.order.option:
                picked = Decision(choice=a.order.option, reason=picked.reason)
                candidates = [*candidates, a.order.option]
        if picked.choice not in candidates:
            # 후보 밖을 골랐다 — 품절 확증이 아니라 판정 실패다(사람 확인)
            raise AgentFailure(
                'needs_ai', f'고른 옵션이 후보에 없다: {picked.choice}', FailReason.UNKNOWN
            )
        self.note('옵션 선택', f'{picked.choice} — {picked.reason}')
        reached_sheet = snap.get('cost') is not None or bool(snap.get('methods'))
        if (
            not reached_sheet
            and not snap.get('selected')
            and picked.choice != str(a.order.option or '')
        ):
            # 스냅샷이 주문서까지 못 갔다(선택지만 읽음) — 고른 선택지 글자로 다시 열어야 배송지·결제수단이 생긴다
            # (실기 2026-10-05 롯데온 스케쳐스: 선택지 '235 139,000' 과 주문 옵션 '화이트 / 235', 수리 시간 초과로 note 가 달라
            # 앞의 재선택 분기를 못 탔다)
            reselected: dict[str, str] = getattr(self, '_reselected', {})
            reselected[str(a.order.option or '')] = picked.choice
            self._reselected = reselected
            self.note(
                '옵션 재선택',
                mask_text(f'[{a.order.option}] → [{picked.choice}] 로 주문서를 다시 연다'),
            )
            snap = self._snapshot(a, account)
            if (
                snap.get('cost') is None
                and not snap.get('methods')
                and source_of(self.spec.name).entry_route
            ):
                # 진입 경로(샵백) 주문서에서 가격을 못 읽으면 바로 들어가 한 번 더 본다 — 롯데온 쉘던 자켓 095(L)는
                # 샵백 경로로 3번 'cost not read', 바로 열면 정상(실기 2026-11-10 752400788766783)
                self.note('옵션 재선택', '진입 경로 주문서 가격 못 읽음 — 바로 들어가 다시 연다')
                # 앞 시도의 주문서 탭을 닫는다 — 남기면 결제 단계가 '주문서 탭 2개'로 멈춘다(실기 2026-11-10 752400788766783)
                self._close_lotteon_sheets(account)
                snap = self._snapshot_once(a, account)
            pno = (re.search(r'/p/product/([A-Z]{2}\d+)', a.order.product_url or '') or [None, ''])[
                1
            ]
            if (
                snap.get('cost') is None
                and not snap.get('methods')
                and source_of(self.spec.name).key == 'lotteon'
                and self.order_type_of(a.order, snap) == 'gift'
                and pno
            ):
                # 롯데ON 몰 상품 화면의 '선물하기'는 "롯데백화점몰에서 구매" 확인창을 띄우고, 하네스 브라우저는 확인창을
                # 자동 취소해 아무 일도 없다(실기 2026-11-10 752400788766783 4회). 롯데백화점몰 주소로 열면 바로 된다
                self.note('옵션 재선택', '선물하기 막힘 — 롯데백화점몰(mall_no=2) 주소로 다시 연다')
                self._close_lotteon_sheets(account)
                snap = self._snapshot_once(
                    a, account, {'sku': f'https://www.lotteon.com/p/product/{pno}?mall_no=2'}
                )
            if snap.get('cost') is None and not snap.get('methods'):
                raise AgentFailure(
                    'needs_ai',
                    f'고른 선택지 [{picked.choice}] 로도 주문서를 못 열었다: {snap.get("note") or snap.get("error") or ""}',
                    FailReason.UNKNOWN,
                )
            if (
                source_of(self.spec.name).payment_quotes
                and not snap.get('_quoted')
                and _as_float(snap.get('cost')) > 0
            ):
                self._apply_payment_quotes(a, account, snap)
        # 배송지 — 개인정보(이름·주소)라 Assignment/state/payload 에는 절대 담지 않는다.
        # 실행 시점에만 받아 입력 도구 호출에 바로 쓰고 로컬 변수 밖으로 내보내지 않는다.
        self._set_shipping(a, snap, account)

        if source_of(self.spec.name).payment_quotes and _as_float(snap.get('cost')) <= 0:
            # 주문서 결제금액을 못 읽었다 — 원가 0 으로 수단을 고르면 '마진 0%' 로 엉뚱하게 멈춘다(실기 2026-11-03 롯데온 선물 4098)
            raise AgentFailure(
                'needs_ai',
                mask_text(
                    f'주문서 결제금액을 못 읽음(수단 {list(snap.get("methods") or [])[:4]}, '
                    f'{str(snap.get("note") or snap.get("error") or "")[:100]})'
                ),
                FailReason.UNKNOWN,
            )
        # 결제수단·카드 — 지시받은 카드가 목록에 없으면 여기서 거절한다
        methods = [str(m) for m in (snap.get('methods') or [])]
        allowed_now = self._allowed_providers(account)
        if allowed_now is not None:
            # 허용 결제수단만 후보(SAMBA_ALLOWED_PAY_PROVIDERS) — 견적이 없을 때도 이 밖은 고르지 않는다
            money_in_pay = source_of(self.spec.name).money_in_pay
            direct_card = source_of(self.spec.name).direct_card
            methods = [
                m for m in methods if method_providers(m, money_in_pay, direct_card) & allowed_now
            ]
            if not methods:
                raise AgentFailure(
                    'needs_ai',
                    f'허용 결제수단({sorted(allowed_now)})이 주문서에 없다',
                    FailReason.CARD_MISSING,
                )
        card = a.options.get('card')
        quoted = snap.get('pay_method')
        card_issuer: str | None = None
        if quoted:
            # 결제수단 견적이 고른 조합 — 수단 이름은 card(결제창 진입용), 카드사는 card_issuer(결제 앱 안에서 고름)
            card = str(quoted)
            card_issuer = str(snap.get('pay_card') or '') or None
            self.note(
                '수단 선택',
                f'{card}{"/" + card_issuer if card_issuer else ""} — 결제수단 견적 최저',
            )
        elif card and card not in methods and source_of(self.spec.name).pay_provider and methods:
            # 결제수단이 하나로 고정된 소싱처(ABC마트 = 네이버페이) — 지정 카드는 그 수단 안에서 고르는 카드사다
            card_issuer = str(card)
            card = methods[0]
            self.note('수단 선택', f'{card}/{card_issuer} — 소싱처 고정 결제수단 안의 지정 카드')
        elif card and card not in methods:
            raise AgentFailure(
                'fail', f'지시받은 카드가 결제수단에 없다: {card}', FailReason.CARD_MISSING
            )
        only = ACCOUNT_PAY_ONLY.get(account.split('@')[0].lower())
        if only and not quoted and not card and not any(quote_provider(m) in only for m in methods):
            # 결제수단이 정해진 계정(buyer02 = 무신사머니)인데 견적이 없고 그 수단이 주문서에 따로 없다 —
            # 모델에게 고르게 하면 간편결제 기본 카드로 결제될 수 있다(실기 2026-09-25 롯데카드 모자 주문)
            raise AgentFailure(
                'needs_ai',
                f'{account} 는 {sorted(only)} 로만 결제하는데 견적이 없어 수단을 확정하지 못했다',
                FailReason.CARD_MISSING,
            )
        if quoted:
            pass
        elif not card and any(quote_provider(m) == 'site' for m in methods):
            card = next(m for m in methods if quote_provider(m) == 'site')
            self.note('수단 선택', f'{card} — 견적 없음, 사이트 머니 기본(무신사머니)')
        elif not card and len(methods) == 1:
            # 고를 게 하나뿐인데 모델에게 물으면 '판단 불가'로 멈춘다(실기 2026-12-14 렉스몬드)
            card = methods[0]
            self.note('수단 선택', f'{card} — 후보가 하나')
        elif not card:
            chosen = self.decide_once(
                f'{a.rules}\n\n결제수단 후보 {methods} 중 원가 규칙에 가장 맞는 것을 고르라.',
                Decision,
            )
            if chosen.choice not in methods:
                raise AgentFailure(
                    'fail', f'고른 수단이 목록에 없다: {chosen.choice}', FailReason.CARD_MISSING
                )
            card = chosen.choice
            self.note('수단 선택', f'{card} — {chosen.reason}')
        else:
            self.note('수단 선택', f'{card} — 요청자가 지정')

        cost = _as_float(snap.get('cost'))
        # 실제 결제액(적립·배송비 보정 전) — 스냅샷이 주면 기록 메모에 싣는다. 0 이면 모름
        paid = float(snap.get('pay_amount') or 0)
        # 장부 배송비와 마진용 예상 배송비를 구분한다. 직배는 0원, 까대기 예상은 2,500원.
        fee = shipping_fee_for(a.order, self.order_type_of(a.order, snap))
        margin_fee = margin_shipping_fee_for(a.order, self.order_type_of(a.order, snap))
        margin = self._margin(a.order, cost + margin_fee, float(snap.get('margin_pct') or 0))
        margin_won = margin_won_of(a.order, cost + margin_fee)
        self.step(f'{self.spec.name}: 결제 직전까지 준비 완료')
        # 실제로 산 상품 번호 — 스냅샷 값 우선, 없으면 이 사이트 상품 주소(교차 비교면 order2 의 이 사이트 주소)
        pno = str(snap.get('product_no') or '') or product_no_of(a.order.product_url)
        return AgentResult(
            status='ok',
            reason=(
                f'옵션 {picked.choice}({picked.reason}), 계정 {account}, 배송지 반영, '
                f'카드 {card}, 원가 {cost:,.0f}원, 마진 {margin}%'
            ),
            payload={
                'option': picked.choice,
                'account': account,
                # 실제로 산 소싱처 — 교차 비교로 다른 사이트에서 샀을 수 있다. 결제·기록·검증이 이 사이트 기준으로 일한다
                'buy_source': source_of(self.spec.name).id,
                'accounts_compared': len(accounts),
                'shipping_set': True,
                **({'ship_key': self._ship_key} if getattr(self, '_ship_key', '') else {}),
                **(
                    {'ship_districts': self._ship_districts}
                    if getattr(self, '_ship_districts', None)
                    else {}
                ),
                'order_type': self.order_type_of(a.order, snap),
                'shipping_fee': fee,
                'card': card,
                **({'card_issuer': card_issuer} if card_issuer else {}),
                'cost': cost,
                'margin_pct': margin,
                **({'margin_won': margin_won} if margin_won is not None else {}),
                **({'paid': paid} if paid > 0 else {}),
                **(
                    {'points_used': snap.get('points_used')}
                    if snap.get('points_used') is not None
                    else {}
                ),
                **({'reward': snap.get('reward')} if snap.get('reward') is not None else {}),
                **({'site_reward': snap['site_reward']} if 'site_reward' in snap else {}),
                # 결제 진입이 주문서를 대조·지정하는 데 쓴다(주문서에 담긴 옵션 글자, 스냅샷이 만든 주문서 탭 id)
                **({'selected': str(snap.get('selected'))} if snap.get('selected') else {}),
                **({'order_tab': str(snap.get('order_tab'))} if snap.get('order_tab') else {}),
                # 실제로 산 상품의 번호·이름 — 교차 비교로 다른 사이트에서 사면 원래 주문 URL·상품명과 다르다.
                # 결제 진입 대조(expect.product_no·name)가 이걸 먼저 쓴다(2026-09-26 29CM 리뷰 차단2)
                **({'product_no': pno} if pno else {}),
                **(
                    {'product_name': str(snap.get('product_name'))}
                    if snap.get('product_name')
                    else {}
                ),
                # 진입 경로(SSG 직접·애드픽 …)와 애드픽 적립 — 경로 비교를 한 소싱처만 싣는다
                **({'route': str(snap.get('route'))} if snap.get('route') else {}),
                # 결제 진입 대조(expect.product_url) — 지정 몰·경로 비교 소싱처(SSG)만. 스냅샷이 도착한 상품 주소
                **(
                    {'product_url': str(snap.get('product_url'))}
                    if snap.get('product_url')
                    and (
                        source_of(self.spec.name).mall_item
                        or source_of(self.spec.name).route_compare
                        or source_of(self.spec.name).entry_route
                    )
                    else {}
                ),
                **(
                    {'adpick_reward': snap.get('adpick_reward')}
                    if snap.get('adpick_reward')
                    else {}
                ),
            },
            evidence=tuple(self.evidence),
        )

    # ------------------------------------------------------------------
    # 렉스몬드 묶음 구매(ops/rexmonde_bundle.py) — 김성준 2026-12-14
    # ------------------------------------------------------------------

    # 삼바웨이브 클라이언트(미이행 목록·주문 상세·메모). factory 가 꽂는다 — 없으면 묶음 판정을 못 해 대기로 둔다
    wave_client: object | None = None

    def _rexmonde_bundle(self, a: Assignment) -> AgentResult:
        """렉스몬드 주문 — 개당 15만원 이상은 즉시, 미만은 18시 묶음으로만 처리한다.

        대기는 AgentFailure(REXMONDE_WAIT) 로 끝난다 — 감독자가 작업을 'waiting' 으로 닫고, 취소·가격X·AI 수리를 하지 않는다.
        """
        from samba_agent.ops import rexmonde_bundle as rb

        wave = self.wave_client
        if wave is None:
            raise rb.wait_failure('삼바 클라이언트가 없어 묶음 판정을 못 함(결제 안 함)')
        try:
            current, _ = rb.collect(wave, a.order, batch=False)
        except WaveError as e:
            raise rb.wait_failure('렉스몬드 주문 확인 실패') from e
        if len(current) != 1 or current[0].key != a.order.wave_key:
            raise rb.wait_failure('현재 주문의 결제 전 상태 미확인')
        blocked = rb.inflight_block(current)
        if blocked:
            rb.queue_alert(f'inflight:{blocked[:80]}', f'렉스몬드 결제 멈춤 — {blocked}')
            raise rb.wait_failure(blocked)
        account = self._rexmonde_login(a)
        self._rexmonde_learn_prices(current, account)
        now = rb.now_ts()
        edge = rb.cutoff(now)
        trigger = current[0]
        immediate = bool(trigger.unit and trigger.unit >= rb.FREE_SHIP_MIN)
        if immediate:
            members = current
        else:
            rb.mark_waiting(current, getattr(wave, 'add_memo', None))
            if now < edge or (trigger.received or now) > edge:
                raise rb.wait_failure('개당 15만원 미만 — 다음 18시까지 대기')
            if rb.batch_marker(edge).exists():
                raise rb.wait_failure('오늘 묶음 판정 완료 또는 처리 중')
            try:
                pending, _ = rb.collect(wave, a.order)
            except WaveError as e:
                raise rb.wait_failure('묶음 대상 전체 확인 실패') from e
            if any(m.received is None for m in pending):
                raise rb.wait_failure('18시 접수 대상 확인 불가')
            candidates = [m for m in pending if m.received is not None and m.received <= edge]
            if not any(m.key == trigger.key for m in candidates):
                raise rb.wait_failure('기준 시각 대상이 바뀜')
            others = [m for m in candidates if m.key != trigger.key]
            if others:
                self._rexmonde_learn_prices(others, account)
            selected = next(m for m in candidates if m.key == trigger.key)
            if selected.order != trigger.order:
                raise rb.wait_failure('판정 중 주문 변경')
            selected.unit, selected.basis = trigger.unit, trigger.basis
            members = [m for m in candidates if m.unit and m.unit < rb.FREE_SHIP_MIN]
            if not any(m.key == trigger.key for m in members):
                raise rb.wait_failure('주문 단가 변경 — 개별 재확인 필요')
        blocked = rb.inflight_block(members)
        if blocked:
            rb.queue_alert(f'inflight:{blocked[:80]}', f'렉스몬드 묶음 멈춤 — {blocked}')
            raise rb.wait_failure(blocked)
        total = rb.estimate_total(members)
        self.note('구매 판정', f'렉스몬드 {len(members)}건 맞춤 구매가 {total:,.0f}원')
        if not immediate:
            rb.mark_waiting(members, getattr(wave, 'add_memo', None))
            rb.claim_batch(edge, rb.now_ts())
            if total < rb.FREE_SHIP_MIN:
                raise rb.wait_failure(f'18시 {len(members)}건 맞춤가 합계 {total:,.0f}원 < 150,000원 — 다음 날로 이월')
        if self.skydive_required:
            # 사장님 지시(2026-12-22): Skydive 방식으로만 주문한다 — 묶음의 주문을 하나씩 비교하고 통과한 것만 산다
            from samba_agent.agents.skydive_bundle import buy_bundle

            return buy_bundle(self, a, members, account)
        return self._rexmonde_bundle_buy(a, members, account)

    def _rexmonde_login(self, a: Assignment) -> str:
        """렉스몬드 구매 계정(키마스터 첫 계정)으로 로그인한다."""
        accounts = self._candidate_accounts(a)
        if not accounts:
            raise AgentFailure('needs_ai', '렉스몬드 구매 계정이 없다(키마스터)', FailReason.PERMISSION_DENIED)
        account = accounts[0]
        self._login_as(account)
        self.note('계정 선택', f'{account} — 렉스몬드 묶음 구매 계정')
        return account

    def _rexmonde_learn_prices(self, members: list[object], account: str) -> None:
        """상품 화면의 맞춤가·할인가를 읽어 상태 파일에 배운다(결제 없음·장바구니 안 건드림)."""
        from samba_agent.ops import rexmonde_bundle as rb

        lines = [
            {'key': m.key, 'sku': rb.product_no(m.order) or (m.order.product_url or '')}  # type: ignore[attr-defined]
            for m in members
        ]
        out = self.json_tool(
            'run_script',
            name=rb.PRICE_SCRIPT,
            args=json.dumps({'lines': lines, 'profile': account}, ensure_ascii=False),
        )
        if out.get('error') == 'login_required':
            raise AgentFailure('needs_ai', '렉스몬드 로그인 필요(맞춤가 읽기)', FailReason.PERMISSION_DENIED)
        rows = [r for r in out.get('prices') or [] if isinstance(r, dict)]
        # 이번 조회에서 확인된 개당 맞춤가만 사용한다. 이전 캐시·표시가는 금지한다.
        for member in members:
            number = rb.product_no(member.order)
            values = [
                r.get('custom') for r in rows
                if number and str(r.get('product_no')) == number and r.get('key') == member.key
            ]
            if len(values) != 1 or type(values[0]) not in (int, float) or not 0 < values[0] < 10**10:
                raise rb.wait_failure('렉스몬드 개당 맞춤가 누락 또는 충돌')
            member.unit, member.basis = float(values[0]), '맞춤가(상품 화면)'
        rb.learn_prices(rows)
        self.note(
            '맞춤가 읽기',
            ', '.join(f'{r.get("product_no")} 맞춤가 {r.get("custom")} 할인가 {r.get("sale")}' for r in rows)[:300],
        )

    def _rexmonde_bundle_stop(self, sig: str, why: str, members: list[object]) -> AgentFailure:
        """묶음 결제를 멈춘다 — 주문들은 계속 대기(취소 금지), 슬랙에 한 번 알린다."""
        from samba_agent.ops import rexmonde_bundle as rb

        nos = ', '.join(m.order.order_no for m in members)  # type: ignore[attr-defined]
        rb.queue_alert(sig, mask_text(f'렉스몬드 묶음 결제 보류 — {why} · 대상 {nos} · 대기 유지(취소 안 함)')[:1200])
        return rb.wait_failure(f'묶음 결제 보류: {why}')

    def _rexmonde_bundle_buy(self, a: Assignment, members: list[object], account: str) -> AgentResult:
        """대기 중인 렉스몬드 주문을 장바구니에 한꺼번에 담아 사무실 배송 주문서까지 만들고, 금액·맞춤가·마진을 확인한다.

        결제는 결제 단계가 한 번 한다(카카오페이 고정). 하나라도 안 맞으면 결제하지 않고 대기 + 알림.
        """
        from samba_agent.ops import rexmonde_bundle as rb

        lines = [
            {
                'key': m.key,  # type: ignore[attr-defined]
                'sku': rb.product_no(m.order) or (m.order.product_url or ''),  # type: ignore[attr-defined]
                'size': m.order.option or '',  # type: ignore[attr-defined]
                'qty': m.order.qty,  # type: ignore[attr-defined]
            }
            for m in members
        ]
        self.step('렉스몬드 묶음: 장바구니 담기·주문서')
        self._close_order_tabs(account)
        cart = self.json_tool(
            'run_script',
            name=rb.CART_SCRIPT,
            args=json.dumps({'mode': 'cart', 'lines': lines, 'profile': account}, ensure_ascii=False),
        )
        if cart.get('error') == 'login_required':
            raise AgentFailure('needs_ai', '렉스몬드 로그인 필요(묶음 장바구니)', FailReason.PERMISSION_DENIED)
        status = {str(x.get('key')): x for x in cart.get('lines') or [] if isinstance(x, dict)}
        bad = [m for m in members if not status.get(m.key, {}).get('ok')]  # type: ignore[attr-defined]
        if bad:
            # 못 담은 줄(품절·옵션 없음) — 취소하지 않는다. 묶음을 중단하고 사람에게 알린다
            rb.queue_alert(
                'cart_line:' + ','.join(sorted(m.key for m in bad)),  # type: ignore[attr-defined]
                mask_text(
                    '렉스몬드 묶음 — 장바구니에 못 담은 주문(취소 안 함, 사람 확인): '
                    + '; '.join(
                        f'{m.order.order_no} {status.get(m.key, {}).get("why") or "결과 없음"}'  # type: ignore[attr-defined]
                        for m in bad
                    )
                )[:1200],
            )
            raise rb.wait_failure('담지 못한 상품이 있어 일부만 주문하지 않음')
        if not any(m.key == a.order.wave_key for m in members):  # type: ignore[attr-defined]
            raise rb.wait_failure('이 주문을 장바구니에 못 담았다 — 결제하지 않음')
        # 스크립트의 basket_count 는 못 담은 줄까지 센 값이다 — 뺀 뒤의 담을 줄 수로 다시 대조한다
        error = None if cart.get('error') == 'basket_count' else cart.get('error')
        if not error and cart.get('basket_tab') and cart.get('in_basket') != len(members):
            raise self._rexmonde_bundle_stop(
                'cart:basket_count',
                f'쇼핑백 줄 수 {cart.get("in_basket")} ≠ 담을 줄 수 {len(members)}(구매 한도·담기 실패 확인)',
                members,
            )
        if error or not cart.get('basket_tab'):
            raise self._rexmonde_bundle_stop(
                f'cart:{error}',
                f'묶음 쇼핑백을 못 만들었다({error}: {str(cart.get("note") or "")[:120]})',
                members,
            )
        # 쇼핑백 판정 — 줄마다 즉시할인 '적용' 을 고르고 되읽은 뒤 회원 혜택 문구·할인·배송비를 본다(사이트 문구가 최종 판정)
        basket = self.json_tool(
            'run_script',
            name=rb.BASKET_SCRIPT,
            args=json.dumps({'tab': str(cart['basket_tab']), 'profile': account, 'go': True}, ensure_ascii=False),
        )
        verdict, why = rb.basket_verdict(basket)
        self.note('쇼핑백 판정', mask_text(f'{verdict} — {why}')[:300])
        if verdict == 'short':
            # 혜택 미달은 정상 대기 — 결제하지 않고 쇼핑백을 비운다(알림·메모 없음, 모자란 금액은 이 노트·작업 사유에만)
            cleared = self.json_tool(
                'run_script',
                name=rb.CART_SCRIPT,
                args=json.dumps({'mode': 'clear', 'profile': account}, ensure_ascii=False),
            )
            if not cleared.get('ok'):
                self.note('쇼핑백 비우기', f'실패({cleared.get("error")}) — 다음 담기 때 다시 비운다')
            raise rb.wait_failure(f'{why} — 결제하지 않고 모은다')
        if verdict != 'go':
            raise self._rexmonde_bundle_stop(f'basket:{why[:60]}', why, members)
        ok_lines = [status[m.key] for m in members]  # type: ignore[attr-defined]
        order_tab = str(basket['order_tab'])
        form0 = self.json_tool(
            'run_script',
            name=rb.CART_SCRIPT,
            args=json.dumps({'mode': 'read', 'tab': order_tab, 'profile': account}, ensure_ascii=False),
        )
        problem = rb.match_form(ok_lines, list(form0.get('items') or []), int(form0.get('cnt') or 0))
        if problem:
            raise self._rexmonde_bundle_stop('form:' + problem[:60], f'주문서 불일치 — {problem}', members)
        snap: dict[str, object] = {'order_tab': order_tab, 'methods': form0.get('methods') or []}
        self._bundle_kkadaegi = True
        try:
            self._set_shipping(a, snap, account)
            form = self.json_tool(
                'run_script',
                name=rb.CART_SCRIPT,
                args=json.dumps({'mode': 'read', 'tab': order_tab, 'profile': account}, ensure_ascii=False),
            )
            return self._rexmonde_bundle_result(a, members, ok_lines, form, account, order_tab, basket)
        finally:
            self._bundle_kkadaegi = False

    def _rexmonde_bundle_result(
        self,
        a: Assignment,
        members: list[object],
        ok_lines: list[dict[str, object]],
        form: dict[str, object],
        account: str,
        order_tab: str,
        basket: dict[str, object] | None = None,
    ) -> AgentResult:
        """배송지 반영 뒤 주문서 값으로 결제 조건을 확인하고 원가를 배분해 결제 단계로 넘긴다.

        결제액 문턱(15만원)은 여기서 보지 않는다 — 회원 할인 뒤 결제액은 문턱보다 작을 수 있고, 혜택 여부는 쇼핑백 문구로 이미 판정했다.
        """
        from samba_agent.ops import rexmonde_bundle as rb

        problem = rb.match_form(ok_lines, list(form.get('items') or []), int(form.get('cnt') or 0))
        if problem:
            raise self._rexmonde_bundle_stop('form2:' + problem[:60], f'배송지 반영 뒤 주문서 불일치 — {problem}', members)
        total = int(_as_float(form.get('total')))
        ship = form.get('ship_fee')
        sig = f'{",".join(sorted(m.key for m in members))}:{total}'  # type: ignore[attr-defined]
        if total <= 0:
            raise self._rexmonde_bundle_stop(f'total:{sig}', f'주문서 결제액을 못 읽었다({form.get("total")})', members)
        if not isinstance(ship, int | float) or isinstance(ship, bool) or ship != 0:
            raise self._rexmonde_bundle_stop(f'ship:{sig}', f'무료배송 미확인(주문서 배송비 {ship})', members)
        goods = _as_float(form.get('goods')) or float(total)
        immediate = len(members) == 1 and members[0].unit >= rb.FREE_SHIP_MIN
        minimum = rb.FREE_SHIP_MIN * (members[0].order.qty if immediate else 1)
        if total < minimum or goods < minimum:
            raise rb.wait_failure('할인 반영 후 구매액 기준 미달 — 결제하지 않음')
        # 쇼핑백에서 읽은 실제 할인을 우선 근거로 쓴다(없으면 예상 맞춤가 합계)
        custom = rb.custom_price_check(goods, members, basket)  # type: ignore[arg-type]
        if custom:
            discount = str(form.get('discount_text') or '')[:200]
            raise self._rexmonde_bundle_stop(
                f'custom:{sig}', f'{custom}' + (f' · 주문서 할인 칸: {discount}' if discount else ''), members
            )
        # 품목별 결제액 비율로 배분 — 주문서에서 줄 금액을 못 읽으면 예상 맞춤가 비율
        amounts = {str(k): _as_float(v) for k, v in dict(form.get('line_amounts') or {}).items()}
        weights = [
            amounts.get(m.key) or float(m.est or 0)  # type: ignore[attr-defined]
            for m in members
        ]
        # 지금 작업 주문을 맨 앞에 두지 않는다 — 끝전은 마지막 줄(계획 순서 그대로)
        allocs = rb.allocate(total, weights)
        rows: list[dict[str, object]] = []
        bad: list[str] = []
        sum_base = sum_cost = 0.0
        for m, alloc in zip(members, allocs, strict=True):
            order: OrderRef = m.order  # type: ignore[attr-defined]
            fee = margin_shipping_fee_for(order, 'kkadaegi')
            pct = self._margin(order, alloc + fee, 0.0)
            won = margin_won_of(order, alloc + fee)
            base = order.revenue if order.revenue > 0 else order.sale_price
            sum_base += base
            sum_cost += alloc + fee
            if base <= 0 or not margin_ok(pct, order.seller, won):
                bad.append(f'{order.order_no} 원가 {alloc:,}+배송 {fee:,.0f} → {pct}%·{won}원')
            line = next(x for x in ok_lines if str(x.get('key')) == m.key)  # type: ignore[attr-defined]
            rows.append(
                {
                    'wave_key': m.key,  # type: ignore[attr-defined]
                    'order_no': order.order_no,
                    'alloc': alloc,
                    'qty': order.qty,
                    'name': line.get('name'),
                    'label': line.get('label'),
                    'margin_pct': pct,
                    'margin_won': won,
                }
            )
        if sum_base - sum_cost <= 0:
            bad.append(f'전체 합계 마진 {sum_base - sum_cost:,.0f}원')
        if bad:
            raise self._rexmonde_bundle_stop(f'margin:{sig}', '마진 미달 — ' + '; '.join(bad), members)
        methods = [str(x) for x in (form.get('methods') or [])]
        # 소싱처 표에 고정한 결제 제공자(sources.yaml REXMONDE pay_provider)의 수단을 고른다 — 예전엔 카카오페이로 박혀 있어
        # 렉스몬드페이로 결제할 수 없었다(사용자 2026-12-16)
        fixed = source_of(self.spec.name).pay_provider or 'site'
        card = next((x for x in methods if fixed in method_providers(x)), None)
        if card is None:
            raise self._rexmonde_bundle_stop(
                f'card:{sig}', f'고정 결제수단({fixed})이 결제수단에 없다({methods[:6]})', members
            )
        mine = next(r for r in rows if r['wave_key'] == a.order.wave_key)
        rb.save_plan(
            a.order.wave_key,
            {
                'trigger_order_no': a.order.order_no,
                'policy': 'unit' if immediate else 'kst18',
                'minimum': minimum,
                'trigger_wave_id': a.order.wave_id,
                'total': total,
                'members': rows,
                'lines': [{'name': r['name'], 'label': r['label'], 'qty': r['qty']} for r in rows],
                'account': account,
                'order_tab': order_tab,
            },
        )
        self.note(
            '묶음 구매',
            mask_text(
                f'{len(rows)}건 결제액 {total:,}원(무료배송) — '
                + ', '.join(f'{r["order_no"]} {r["alloc"]:,}원' for r in rows)
            )[:600],
        )
        self.step(f'{self.spec.name}: 묶음 결제 직전까지 준비 완료')
        cost = float(mine['alloc'])  # type: ignore[arg-type]
        return AgentResult(
            status='ok',
            reason=(
                f'렉스몬드 묶음 {len(rows)}건 결제액 {total:,}원(무료배송·사무실), 이 주문 배분 원가 {cost:,.0f}원, '
                f'마진 {mine["margin_pct"]}%, 카드 {card}'
            ),
            payload={
                'option': str(mine['label'] or ''),
                'account': account,
                'buy_source': 'REXMONDE',
                'accounts_compared': 1,
                'shipping_set': True,
                **({'ship_key': self._ship_key} if getattr(self, '_ship_key', '') else {}),
                **({'ship_districts': self._ship_districts} if getattr(self, '_ship_districts', None) else {}),
                'order_type': 'kkadaegi',
                'shipping_fee': shipping_fee_for(a.order, 'kkadaegi'),
                'card': card,
                'cost': cost,
                'margin_pct': mine['margin_pct'],
                **({'margin_won': mine['margin_won']} if mine['margin_won'] is not None else {}),
                'paid': float(total),
                'selected': str(mine['label'] or ''),
                'order_tab': order_tab,
                **({'product_no': rb.product_no(a.order)} if rb.product_no(a.order) else {}),
                'product_name': str(mine['name'] or ''),
                'bundle_count': len(rows),
            },
            evidence=tuple(self.evidence),
        )

    def _margin(self, order: OrderRef, cost: float, snap_margin: float) -> float:
        """마진율(플레이북 §3) = (SAMBA 정산금 − 원가) ÷ SAMBA 매출 × 100.

        스냅샷은 우리 판매가를 모른다 — 정산금이 있으면 늘 그것으로 계산한다. 정산금을 모르면
        스냅샷 값이 없을 때만 판매가 기준 근사치 (판매가 − 원가) ÷ 판매가 를 쓰고 근거에 남긴다.
        """
        sale = order.sale_price
        if cost <= 0 or sale <= 0:
            return snap_margin
        if order.revenue > 0:
            margin = margin_pct_rounded((order.revenue - cost) / sale * 100)
            self.note(
                '마진 계산',
                f'(정산금 {order.revenue:,.0f} - 원가 {cost:,.0f}) ÷ 매출 {sale:,.0f} → {margin}%',
            )
            return margin
        if snap_margin > 0:
            return snap_margin
        margin = margin_pct_rounded((sale - cost) / sale * 100)
        self.note(
            '마진 계산',
            f'판매가 {sale:,.0f} - 원가 {cost:,.0f} → {margin}% (정산금 미확인 근사)',
        )
        return margin

    # 삼바에 이미 기입된 소싱 주문번호(최근 14일) — 하네스가 켜질 때 넣어 준다. 없으면(None) 중복 흔적은 전부 중복으로 본다
    known_sourcing_numbers: Callable[[], set[str] | None] | None = None

    def _known_sourcing_numbers(self) -> set[str] | None:
        """기입된 소싱 주문번호 집합. 못 읽으면 None(모르는 것을 '없음'으로 보지 않는다)."""
        fn = self.known_sourcing_numbers
        if fn is None:
            return None
        try:
            return fn()
        except Exception:  # noqa: BLE001 — 삼바 조회 실패는 중복 판단을 보수적으로 둔다
            return None

    def set_shipping_provider(self, provider: ShippingFn | None) -> None:
        """배송지 공급자(삼바웨이브 상세)를 꽂는다. 배선은 factory 가 한다.

        직배·선물 주문의 고객 이름·주소를 앱 화면을 거치지 않고 받는다. 까대기는 계정 기본
        배송지(사무실)를 유지하므로 공급자를 부르지 않는다(플레이북 §4).
        """
        self._shipping_fn = provider

    def order_type_of(self, order: OrderRef, snap: dict[str, object] | None = None) -> str:
        """이 주문의 배송 종류. 규칙(_order_type_by_rules)이 손님 주소로 보내라고 해도 그 주소가 해외면 까대기다.

        받는 곳이 해외 주소(eBay 손님 — 한글 없는 주소)면 국내 주문서에 넣을 수 없다 — 사무실로 받아 해외로 보낸다.
        '항상 직배' 규칙(2026-11-29) 전의 eBay 주문 3건은 정가 비교로 까대기가 돼 사무실로 받았는데, 규칙이 바뀐 뒤
        미국 주소를 무신사 우편번호 찾기에 넣다 '저장 안 됨: 폼 유지'로 멈췄다(실기 2026-11-30 23-15473-14721).
        규칙이 이미 까대기면 배송지를 읽지 않는다(까대기는 공급자를 부르지 않는다 — 플레이북 §4).
        """
        if getattr(self, '_bundle_kkadaegi', False):
            # 렉스몬드 묶음 구매 — 판매처와 상관없이 모두 사무실(까대기)로 받는다(김성준 2026-12-14)
            return 'kkadaegi'
        kind = self._order_type_by_rules(order, snap)
        if kind in ('direct', 'gift') and self._is_overseas(order):
            if self._overseas_noted != order.order_no:
                self._overseas_noted = order.order_no
                self.note(
                    '배송 종류',
                    '까대기 — 받는 곳이 해외 주소라 국내 주문서에 넣을 수 없다(사무실로 받아 보낸다)',
                )
            return 'kkadaegi'
        return kind

    def _order_type_by_rules(self, order: OrderRef, snap: dict[str, object] | None = None) -> str:
        """이 주문의 배송 종류(decide_order_type). 정할 수 없으면 사람에게 넘긴다.

        삼바웨이브 태그는 이 판정의 **결과**로 기록되는 값이지 입력이 아니다(사용자 설명 2026-09-24).
        """
        source = source_of(self.spec.name)
        forced = source.order_type
        # 번개장터·당근마켓 판매 주문은 손님 배송지와 상관없이 전부 사무실로 받는다(사장님 2026-12-08 — 번개장터
        # 105502467 이 무신사 직배로 읽혀 '배송지를 받지 못했다'로 멈춤). 소싱처 규칙·항상 직배 규칙보다 먼저 정해진다
        # (예전 당근 '주소 없을 때만 까대기' 분기는 이 규칙에 흡수 — _daangn_without_address 함수만 남겨 둔다)
        if ships_to_office_always(order.seller):
            if self._order_type_noted != (order.order_no, 'kkadaegi'):
                self._order_type_noted = (order.order_no, 'kkadaegi')
                self.note('배송 종류', '까대기 — 번개장터·당근마켓 판매는 모두 사무실 배송')
            return 'kkadaegi'
        # 사용자 2026-11-29: 롯데온·무신사 주문과 포이즌 판매 주문은 사무실 까대기·선물하기 없이 해당 주소지로 직접 보낸다
        # (롯데온은 선물하기 흐름 없이 주문서에 배송지를 직접 넣는다). 아래 브랜드·정가·선물 규칙보다 먼저 정해진다
        if ships_direct_always(source.key, order.seller):
            return 'direct'
        # 판매 상품명에 브랜드가 빠져도(스케쳐스 '남녀 4종 울트라 플렉스 4 0 슬립인') 소싱처 상품명 줄로 고정 브랜드를 안다
        # (실기 2026-11-05 2026110557B626: 상품명만 보고 선물로 보냈다)
        head = lotteon_title_of_head(str(snap.get('product_head') or '')) if snap else ''
        normal_first = _as_float(snap.get('normal_price')) if snap else 0.0
        head_brand = KKADAEGI_BRANDS.search(head) if head else None
        if head_brand and not is_fixed_kkadaegi(order):
            # 판매 상품명엔 없는데 소싱처 화면 글(가격 앞 250자)에서 브랜드를 찾았다 — 근거를 남긴다
            # (실기 2026-11-09 4735 다이나핏 패딩이 까대기로 사졌다: 어느 글자가 걸렸는지 기록이 없었다)
            self.note(
                '배송 종류 근거',
                mask_text(f'상품명 줄 브랜드 [{head_brand.group(0)}] … {head[-120:]}'),
            )
        if not forced and (is_fixed_kkadaegi(order) or head_brand):
            # 고정 5개 브랜드는 사무실로 받는다 — 단 손님 결제액이 정가보다 낮으면 선물하기(사용자 2026-11-08)
            forced = 'kkadaegi'
            if (
                source.gift_unless_poison
                and normal_first > 0
                and 0 < order.sale_price < normal_first
                and not self._gift_blocked_region(order)
            ):
                forced = 'gift'
        if source.gift_unless_poison and not forced:
            # 롯데온·SSG: 포이즌·라자다 배대지는 사무실 수령(까대기), 그 밖은 전부 선물하기 — 정가 비교 없이 정해진다
            # (사용자 2026-09-27 롯데온, 2026-09-29 SSG "까대기 제외하고 선물하기")
            forced = (
                'kkadaegi'
                if is_poison_seller(order.seller) or self._is_forwarder(order)
                else 'gift'
            )
            # 고정 5개 브랜드가 아니면 정가와 상관없이 무조건 선물하기(사용자 2026-11-08 — 11-05 정가 비교 규칙 폐기:
            # 프레데터 축구화 정가 87,200 ≤ 결제 91,900 이라 사무실로 받아 손님 주문이 취소됐다)
            if (
                forced == 'gift'
                # 정가 비교 브랜드는 판매 상품명(품번 포함)으로만 본다 — 화면 글(head)엔 다른 상품 글자가 섞인다(4735)
                and is_price_check_brand(order)
                and normal_first > 0
                and normal_first <= order.sale_price
            ):
                # 스케쳐스·휠라: 정가 ≤ 고객 결제액이면 사무실(까대기)로 받는다(사용자 2026-11-05·11-09)
                forced = 'kkadaegi'
            if forced == 'gift' and self._gift_blocked_region(order):
                # 롯데온: '선물하기 주문은 제주/도서산간 지역은 배송이 불가'(실기 2026-09-30) — 그 주소는 직배로 산다
                forced = 'direct'
        if (
            forced == 'gift'
            and source.key == 'ssg'
            and ssg_no_gift(order.product_url, str(snap.get('product_url') or '') if snap else '')
        ):
            # 상품 화면에 선물 버튼이 없다고 기억한 상품 — 직배로 산다
            forced = 'direct'
        forwarder = not forced and self._is_forwarder(order)
        if (
            not source.normal_price
            and not forced
            and not is_poison_seller(order.seller)
            and not forwarder
        ):
            # 정가 스크립트가 없는 소싱처는 아직 자동 판정을 못 한다 — 삼바웨이브 태그(order_type)를 따른다
            return order.order_type
        normal = _as_float(snap.get('normal_price')) if snap else 0.0
        kind, why = decide_order_type(order, normal if normal > 0 else None, forced, forwarder)
        if not kind:
            raise AgentFailure('needs_ai', f'직배/까대기 판정 불가 — {why}', FailReason.UNKNOWN)
        if self._order_type_noted != (order.order_no, kind):
            self._order_type_noted = (order.order_no, kind)
            self.note(
                '배송 종류',
                f'{"까대기" if kind == "kkadaegi" else "선물" if kind == "gift" else "직배"} — {why}',
            )
        return kind

    def _daangn_without_address(self, order: OrderRef) -> bool:
        """판매자가 당근마켓이고 삼바웨이브에 손님 주소가 없는가. 주소를 못 읽으면 False(예전 판정 그대로)."""
        seller = str(order.seller or '').strip()
        if not (seller.startswith('당근') or seller.lower() == 'daangn') or self._shipping_fn is None:
            return False
        try:
            shipping = self._shipping_fn(order.wave_key, 'direct')
        except (WaveError, AgentFailure):
            return False
        return not (shipping and str(shipping.get('address') or '').strip())

    def _is_overseas(self, order: OrderRef) -> bool:
        """받는 곳이 해외 주소인가(overseas_destination). 포이즌 판매건은 보지 않는다(수령지가 국내 창고다).

        삼바웨이브 배송지를 주문당 한 번만 읽고 참/거짓만 남긴다(원문은 담지 않는다). 못 읽으면 False —
        예전 판정대로 가고 다음 호출에서 다시 읽는다.
        """
        if self._shipping_fn is None or is_poison_seller(order.seller):
            return False
        seen = self._overseas_seen if self._overseas_seen is not None else {}
        self._overseas_seen = seen
        if order.order_no not in seen:
            try:
                shipping = self._shipping_fn(order.wave_key, 'direct')
            except (WaveError, AgentFailure):
                return False
            seen[order.order_no] = overseas_destination(shipping)
        return seen[order.order_no]

    def _is_forwarder(self, order: OrderRef) -> bool:
        """받는 곳이 라자다 해외 배대지인가(수취인·주소에 LAZADA). 포이즌·선물은 보지 않는다.

        삼바웨이브 배송지를 주문당 한 번만 읽고 참/거짓만 남긴다(원문은 담지 않는다).
        """
        if self._shipping_fn is None or is_poison_seller(order.seller):
            return False
        if self._gift_blocked_seen is None:
            self._gift_blocked_seen = {}
        seen = self._forwarder_seen if self._forwarder_seen is not None else {}
        self._forwarder_seen = seen
        if order.order_no not in seen:
            try:
                shipping = self._shipping_fn(order.wave_key, 'direct')
            except (WaveError, AgentFailure):
                return False  # 못 읽으면 기존 판정대로 — 직배 입력 단계에서 다시 멈춘다
            text = ' '.join(
                str(shipping.get(k) or '') for k in ('name', 'address', 'address_detail')
            )
            seen[order.order_no] = 'lazada' in text.lower()
            # 해외 주소인지도 같이 남긴다(_is_overseas 가 삼바웨이브를 한 번 더 읽지 않게)
            if self._overseas_seen is None:
                self._overseas_seen = {}
            self._overseas_seen[order.order_no] = overseas_destination(shipping)
            # 선물이 막힌 지역(제주·도서산간)인지도 같이 남긴다 — 원문은 담지 않는다
            self._gift_blocked_seen[order.order_no] = gift_blocked_address(
                str(shipping.get('address') or '')
            )
        # 선물 태그 주문은 배대지 판정을 하지 않는다(예전 그대로) — 위에서 지역만 읽어 둔다
        return False if order.order_type == 'gift' else seen[order.order_no]

    _gift_blocked_seen: dict[str, bool] | None = None

    def _gift_blocked_region(self, order: OrderRef) -> bool:
        """받는 곳이 선물하기가 안 되는 지역(제주·도서산간)인가. 주소를 못 읽으면 False."""
        if self._gift_blocked_seen is None or order.order_no not in self._gift_blocked_seen:
            self._is_forwarder(order)
        return (self._gift_blocked_seen or {}).get(order.order_no, False)

    def _finish_orders_wizard(
        self, snap: dict[str, object], args: dict[str, object]
    ) -> dict[str, object]:
        """스냅샷이 직배 주문서 1단계(/orders/N)에서 멈췄으면 받는 곳을 고르고 계속해 결제 단계 값을 읽어 합친다.

        기본배송지가 판매자 배송 불가 지역이면 '계속하기'가 넘어가지 않는다(실기 2026-10-07 아디다스 KA4340, 기본배송지 경주).
        """
        if snap.get('error') != WIZARD_ERROR:
            return snap
        wiz_args = {
            k: args[k] for k in ('ship_name', 'ship_address', 'profile', 'account') if k in args
        }
        out = self.script_json(
            'lotteon_wizard_ship',
            wiz_args,
            goal=(
                '롯데온 직배 주문서 1단계에서 받는 곳(ship_name·ship_address)을 변경 목록에서 골라 계속하기로 결제 단계에 들어가 '
                'methods·cost·selected·qty·coupons 를 돌려준다. 결제하기는 누르지 않는다.'
            ),
            check=lambda o: (
                None
                if o.get('error') == 'delivery-impossible'
                or (o.get('cost') and o.get('methods') and not o.get('error'))
                else f'결제 단계 값을 못 읽었다: {o.get("error") or o.get("note")}'
            ),
        )
        if out.get('error') == 'delivery-impossible':
            key = learn_undeliverable(str(args.get('ship_address') or ''))
            # 다음부터는 주문서를 열기 전에 건너뛴다. 이번 주문은 짝 사이트(SSG 등)로 넘어간다
            raise AgentFailure(
                'fail',
                f'롯데온 판매자가 이 받는 곳({key or "지역 미상"})으로 배송하지 못한다 — 선물·직배 모두 막힘',
                FailReason.UNKNOWN,
            )
        merged = {**snap, **{k: v for k, v in out.items() if v not in (None, [], {}, '')}}
        merged.pop('error', None)
        self.note('배송지', '직배 주문서 1단계에서 받는 곳을 먼저 골라 결제 단계로 넘어갔다')
        return merged

    def _fetch_shipping(self, a: Assignment, snap: dict[str, object]) -> dict[str, object]:
        """배송지 출처 — 삼바웨이브(공급자) > 스냅샷에 실려 온 값 > 전용 스크립트 순.

        어느 경로든 받은 값은 이 호출 안에서만 살아 있다(호출부가 바로 입력하고 버린다).
        """
        if self._shipping_fn is not None:
            try:
                fetched = self._shipping_fn(a.order.wave_key, self.order_type_of(a.order, snap))
            except WaveError as e:
                raise AgentFailure('fail', f'배송지 조회 실패: {e}', e.reason) from e
            if fetched:
                return shipping_for_source(fetched, source_of(self.spec.name).key)
        embedded = snap.get('shipping')
        if isinstance(embedded, dict) and embedded:
            return shipping_for_source(embedded, source_of(self.spec.name).key)
        fetched = self.json_tool(
            'run_script', name=SHIPPING_SCRIPT, args=f'{{"order_no":"{a.order.order_no}"}}'
        )
        shipping = fetched.get('shipping')
        return shipping_for_source(
            shipping if isinstance(shipping, dict) else fetched, source_of(self.spec.name).key
        )

    def _set_shipping(self, a: Assignment, snap: dict[str, object], account: str) -> None:
        """배송지 — 까대기면 기본 배송지를 유지하고, 직배·선물이면 고객 이름·주소를 새로 넣는다.

        원문은 이 함수 밖으로 나가지 않는다 — self.note 에는 마스킹된 요약만 남긴다.
        """
        # 주문서 탭이 여럿이면 배송지 스크립트가 어느 탭인지 몰라 멈춘다('order forms 2 open — pass args.tab',
        # 실기 2026-09-30 무신사) — 스냅샷이 만든 주문서 탭을 배송지 스크립트에 넘긴다
        self._ship_tab = str(snap.get('order_tab') or '') or self._latest_order_tab(account)
        if self.order_type_of(a.order, snap) == 'kkadaegi':
            if self.office_shipping_blocked:
                raise AgentFailure(
                    'needs_ai',
                    '사무실 호수 확인 대기 — 사무실 배송 선택·구매 중지',
                    FailReason.UNKNOWN,
                )
            # 까대기는 사무실이 받는 곳이다 — 결제 직전 주문서에 사무실 도로명이 보여야 한다(고객 주소와 대조하지 않는다).
            # 기본 배송지 유지·기존 사무실 선택 경로가 열쇠를 안 만들어 대조 없이 결제되던 구멍(2026-10-08)
            self._ship_key = road_key(OFFICE_SHIPPING.get('address'))
            self._ship_districts = sorted(address_districts(OFFICE_SHIPPING.get('address')))
            if self._keep_default_shipping(snap):
                return
            # 기본 배송지가 사무실이 아니다(또는 없다) — 목록에 사무실 배송지가 있으면 그것을 고르고,
            # 없을 때만 사무실 주소를 새로 넣는다. 기본 배송지 자체는 바꾸지 않는다(poizon-sourcing 스킬 "사무실 배송")
            # 102호로 저장된 사무실 칸만 고른다(호수 통일)
            if self._select_existing_shipping(dict(OFFICE_SHIPPING), account):
                return
            self.note('배송지', '목록에 사무실 배송지가 없어 사무실 주소를 새로 넣는다')
            self._apply_shipping(a, dict(OFFICE_SHIPPING), account)
            return

        if source_of(self.spec.name).key == 'ssg' and self.order_type_of(a.order, snap) == 'gift':
            self._ssg_gift(a, snap, account)
            return

        shipping = self._fetch_shipping(a, snap)
        # 직배·선물도 같은 배송지가 이미 목록에 있으면 고른다 — 재시도마다 같은 주소가 새로 저장되던 것을 막는다
        # (실기 2026-09-27: 29CM·무신사 주소록에 같은 고객 주소가 4개 쌓임)
        # 롯데온은 목록을 뒤지지 않고 셋째 항목을 덮어쓴다(사용자 지시 2026-11-29 — 1번 사무실·2번 포이즌 주소는 건드리지 않는다)
        # 단 포이즌 수령지는 주소록 2번에 이미 있다 — 입력하지 않고 그 칸을 고른다(사용자 2026-11-29 "기존 주소 사용"). 못 고르면 아래 입력 경로로 간다
        is_lotteon = source_of(self.spec.name).key == 'lotteon'
        overwrite = is_lotteon and not is_poizon_destination(shipping)
        if is_lotteon:  # 포이즌 수령지 선택에도 주문할인혜택 창이 떠 있으면 안 된다
            try:
                closed = self.tool(
                    'run_js',
                    code=_CLOSE_LOTTEON_DISCOUNT_JS.replace('__TAB__', json.dumps(self._ship_tab)),
                    safety='no_pay',
                )
                if 'none' not in closed:
                    self.note('배송지', f'주문할인혜택 창 닫기: {closed[:40]}')
                if 'still-open' in closed or 'no-close-button' in closed:
                    # run_js 클릭으로 안 닫히는 날이 있다(실기 2026-11-09 4735 두 번 'still-open' → 배송지 저장 실패).
                    # 앱은 이 창을 '결제 창 — 닫지 말 것'으로 분류해 닫기 안내(close ids)를 주지 않는다(실기 2026-11-09
                    # 증거화면 752002719825932). 결제 단계와 같이 할인율 큰 칸을 고르고 '할인혜택 받기'로 창을 넘긴다
                    applied = str(
                        self.tool(
                            'run_js',
                            code=_APPLY_LOTTEON_DISCOUNT_JS.replace(
                                '__TAB__', json.dumps(self._ship_tab)
                            ),
                            safety='no_pay',
                        )
                    )
                    self.note('배송지', f'주문할인혜택 받기: {applied[:40]}')
            except AgentFailure as e:
                self.note('배송지', f'주문할인혜택 창 닫기 실패({e.reason[:60]})')
        # 포이즌 수령지는 주소록에 저장된 줄을 그대로 고른다(덮어쓰기·주소 검색 없음) — 못 고르면 아래 덮어쓰기로 간다
        if is_lotteon and self._select_lotteon_poizon(shipping):
            return
        if not overwrite and self._select_existing_shipping(dict(shipping), account):
            # 기존 배송지를 골라 통과한 경로도 결제 직전 주문서 대조 열쇠를 만든다 — 새 배송지 입력 경로에서만 만들어져
            # 재시도(기존 항목 선택)로 엉뚱한 줄이 골라져도 대조 없이 결제되던 오배송 구멍(2026-10-08, 5건)
            # 포이즌 주문은 번지가 상세주소 칸에 있다('…원창동' + '…원창동 488 …') — 합치지 않으면 열쇠가 비어
            # 결제 직전 주소 대조가 빠진다(실기 2026-12-22 8921)
            self._ship_key = road_key(join_jibun(shipping).get('address'))
            self._ship_districts = sorted(address_districts(shipping.get('address')))
            return
        self._apply_shipping(a, shipping, account)

    def _ssg_gift(self, a: Assignment, snap: dict[str, object], account: str) -> None:
        """SSG 선물하기(사용자 2026-09-29 "까대기 제외하고 선물하기", 수동 성공 2건 이식).

        스냅샷은 바로구매 주문서로 원가를 읽는다 — 그 주문서를 닫고 스냅샷이 도착한 상품 주소(애드픽 경유면 그 주소)를
        '선물'로 다시 열어 받는 분을 고객으로 지정한 선물 주문서로 바꿔 탄다. 결제는 그 주문서(snap['order_tab'])로 한다.
        고객 이름·주소는 스크립트 인자로만 지나가고 결과·기록에는 남지 않는다.
        """
        shipping = self._fetch_shipping(a, snap)
        if not (shipping.get('name') and shipping.get('address')):
            raise AgentFailure('needs_ai', '선물 받는 분 배송지를 받지 못했다', FailReason.UNKNOWN)
        url = str(snap.get('product_url') or a.order.product_url or '')
        selected = re.sub(r'\s*쇼핑백 신청\s*$', '', str(snap.get('selected') or '')).strip()
        # 선물포장 추가 칸 문구('031(블랙) 선물포장 &…')가 옵션 글자에 붙어 오면 떼어 낸다 — 붙은 채 선물 진입에 넘기면
        # 옵션을 하나로 못 찾았다(실기 2026-10-21 SSG 라코스테 양말 2803)
        selected = re.sub(r'\s*선물\s*포장\s*&.*$', '', selected).strip()
        # 신세계백화점 상품은 되읽은 옵션 앞에 상품명이 붙어 온다('… 덩크 로우 DD1503-103 옵션 : 245') — 옵션 값만 남긴다
        # (실기 2026-11-03 SSG 4059·3996: 상품명째 넘겨 옵션을 하나로 못 찾았다)
        selected = re.sub(r'^.*옵션\s*[:：]\s*', '', selected).strip()
        want = str(a.order.option or '')
        # 2단 옵션(색/사이즈)은 주문서 되읽기가 뒷단('S 쇼핑백 신청')만 잡는다 — 선물 진입 스크립트는 '색/사이즈' 를
        # 칸 순서대로 고르므로 주문 옵션 그대로 준다(실기 2026-10-05 SSG 지오다노 '03 블루/S')
        # 삼바 옵션은 '색/사이즈' 또는 '색,사이즈'('블랙(Z1),M') — 선물 진입 스크립트는 '/' 로 나누므로 맞춘다
        want = re.sub(r'\s*,\s*', '/', want)
        # 2단이면 주문 옵션 그대로(되읽은 'Z1/M' 은 색 이름이 빠져 선물 페이지의 '블랙(Z1)' 과 안 맞는다)
        # 되읽은 옵션에 주문 옵션 글자가 없으면(나이키 240 주문인데 'M' 만 읽힘) 주문 옵션을 준다
        # (실기 2026-11-11 SSG 20261111D56363: 'M' 으로 찾다 16곳이 걸려 선물 진입 실패)
        # 단, 되읽은 값이 주문 옵션의 일부('085(S)' ⊂ 'BLK(BLACK) 085(S)')면 되읽은 값을 쓴다 — 주문 옵션 통째로는
        # 선물 페이지 선택지에 없다(실기 2026-11-12 752923663286272: 0곳)
        # 주문 옵션 글자가 이 상품 선택지와 달라 다시 고른 것이 있으면 그 선택지 글자가 화면에 있는 글자다
        # (실기 2026-12-22 롯데온 주문 '다크 인디고 / 27' → SSG 선택지 '68(27)')
        repicked = str(getattr(self, '_reselected', {}).get(str(a.order.option or '')) or '')
        if repicked:
            option = repicked
        elif '/' in want:
            option = want
        elif selected and (not want or selected in want):
            option = selected
        else:
            option = want or selected
        self._close_order_tabs(account)
        enter_args = json.dumps(
            {'product_url': url, 'option': option, **({'profile': account} if account else {})},
            ensure_ascii=False,
        )
        entered = self.json_tool('run_script', name=SSG_GIFT_ENTER_SCRIPT, args=enter_args)
        if entered.get('error') == 'login_required' and entered.get('login_popup') and account:
            # '선물'이 로그인 팝업을 띄웠다 — 그 팝업에서 이 계정으로 로그인하고 한 번만 다시 연다
            self.tool('switch_tab', id=str(entered.get('login_popup')))
            self.tool('login', accountLabel=account)
            self._close_product_tabs(account, url)
            entered = self.json_tool('run_script', name=SSG_GIFT_ENTER_SCRIPT, args=enter_args)
        if entered.get('error') == 'no_gift_button':
            # 상품 화면에 '선물' 버튼이 없다 — 이 상품은 선물하기가 안 된다. 기억해 두고 직배 주문서로 한 번 더 산다
            key = learn_ssg_no_gift(url) or learn_ssg_no_gift(a.order.product_url)
            raise SsgGiftUnavailable(
                'needs_ai',
                f'SSG 상품에 선물 버튼이 없음(상품 {key or "번호 미상"})',
                FailReason.UNKNOWN,
            )
        if not entered.get('ok'):
            reason = (
                FailReason.OUT_OF_STOCK
                if entered.get('error') == 'sold_out'
                else FailReason.UNKNOWN
            )
            raise AgentFailure(
                'needs_ai',
                f'SSG 선물 진입 실패: {mask_text(str(entered.get("note"))[:100])}',
                reason,
            )
        who = {
            'name': shipping.get('name'),
            'address': shipping.get('address'),
            'address_detail': shipping.get('address_detail') or '',
        }
        who_args = json.dumps(who, ensure_ascii=False)
        placed = self.json_tool('run_script', name=SSG_GIFT_ADDRESS_SCRIPT, args=who_args)
        new_addr = bool(placed.get('need_address'))
        if new_addr:
            # 주소록에 없는 고객 — 열어 둔 목록 팝업에서 새로 저장(전화는 키마스터 신원정보)하고 다시 고른다
            applied = self._run_set_shipping(
                shipping, {**who, 'gift': True, **({'profile': account} if account else {})}
            )
            if not applied.get('ok'):
                raise AgentFailure(
                    'needs_ai',
                    f'선물 받는 분 주소 저장 실패: {mask_text(str(applied.get("note") or "")[:80])}',
                    FailReason.UNKNOWN,
                )
            self._fill_phone(applied, account)
            saved = self.json_tool('run_script', name=SSG_GIFT_SAVE_SCRIPT, args='{}')
            if not saved.get('ok'):
                raise AgentFailure(
                    'needs_ai',
                    f'선물 받는 분 주소 저장 실패: {saved.get("note")}',
                    FailReason.UNKNOWN,
                )
            placed = self.json_tool('run_script', name=SSG_GIFT_ADDRESS_SCRIPT, args=who_args)
        if not placed.get('ok') or not placed.get('gift') or not placed.get('order_tab'):
            raise AgentFailure(
                'needs_ai',
                f'선물 받는 분 지정 실패: {mask_text(str(placed.get("note"))[:100])} '
                f'(주소록 {placed.get("entries")}개, 일치 {placed.get("matched")}개)',
                FailReason.UNKNOWN,
            )
        amount = _as_float(placed.get('amount'))
        cost = _as_float(snap.get('pay_amount') or snap.get('cost'))
        if amount and cost and amount > cost + 1:
            # 견적(바로구매 주문서)보다 선물 주문서가 비싸다 — 마진 판단이 틀어지므로 결제하지 않는다
            raise AgentFailure(
                'needs_ai',
                f'선물 주문서 금액 {amount:,.0f}원이 견적 {cost:,.0f}원보다 크다 — 결제하지 않음',
                FailReason.MARGIN,
            )
        # 로그인이 풀린 채 결제하면 주문이 안 생긴다(실기 2026-09-29) — 결제 전에 세션을 확인한다
        check_args = json.dumps(
            {'back_tab': placed['order_tab'], **({'profile': account} if account else {})}
        )
        check = self.json_tool('run_script', name=SSG_LOGIN_CHECK_SCRIPT, args=check_args)
        if not check.get('logged_in') and account:
            # 주문서를 만드는 사이 pay.ssg.com 세션이 풀렸다(실기 2026-10-01) — 키마스터로 다시 로그인하고 한 번 더 본다
            self.note('로그인', f'{account}: 결제 전 확인에서 로그인이 풀려 있어 다시 로그인')
            self._login_as(account)
            check = self.json_tool('run_script', name=SSG_LOGIN_CHECK_SCRIPT, args=check_args)
        if not check.get('logged_in'):
            raise AgentFailure(
                'needs_ai',
                'SSG 로그인이 풀려 있다 — 선물 주문서까지 만들었지만 결제하지 않음',
                FailReason.UNKNOWN,
            )
        snap['order_tab'] = str(placed['order_tab'])
        self.note(
            '배송지',
            f'선물하기 — 받는 분 지정·주문서 금액 {amount:,.0f}원'
            + (' · 주소록에 새로 저장' if new_addr else ''),
        )

    def _select_lotteon_poizon(self, shipping: dict[str, object]) -> bool:
        """롯데온 포이즌 수령지 주문이면 주소록의 포이즌 줄('POIZON KR')을 골라 주문서에 반영한다.

        포이즌 수령지가 아니면(같은 곳 별칭이 없는 주소) 아무것도 하지 않고 False. 골랐으면 주문서에서 되읽은
        이름·주소가 주문 배송지와 같은 곳인지 대조한 뒤에만 True — 아니면 False 로 예전 경로(셋째 칸 덮어쓰기)에 맡긴다.
        실기 2026-11-29 21315232129563299: 주소 검색 0건(res-nf)·상세주소 표준화 거절로 덮어쓰기가 안 됐다.
        """
        target = join_jibun(shipping)
        key = road_key(target.get('address'))
        keys = road_key_variants(key)
        if len(keys) < 2:
            return False
        name = re.sub(r'\s+', '', str(shipping.get('name') or '')).upper()
        code = (
            _SELECT_LOTTEON_POIZON_JS.replace('__TAB__', json.dumps(getattr(self, '_ship_tab', '')))
            .replace('__NAME__', json.dumps(name, ensure_ascii=False))
            .replace('__KEYS__', json.dumps(sorted(keys), ensure_ascii=False))
        )
        try:
            raw = self.tool('run_js', code=code, safety='no_pay')
            out = json.loads(split_page_dialogs(raw)[0])
        except (AgentFailure, ValueError) as e:
            self.note('배송지', mask_text(f'포이즌 수령지 줄 고르기 불가({str(e)[:60]}) — 덮어쓰기로'))
            return False
        if not isinstance(out, dict) or not out.get('ok') or not shipping_matches(target, out):
            why = str(out.get('note') or '주문서 되읽기 불일치') if isinstance(out, dict) else '결과 형식'
            self.note('배송지', mask_text(f'포이즌 수령지 줄 고르기 실패({why[:80]}) — 덮어쓰기로'))
            return False
        # 결제 직전 주문서 대조 열쇠 — 주문서는 새 도로명(원석로 196)으로 보인다(key_in_text 가 옛 지번도 같은 곳으로 본다)
        resolved = road_key(out.get('address'))
        self._ship_key = resolved if re.search(r'(로|길)\d', resolved) else key
        self._ship_districts = sorted(address_districts(target.get('address')))
        self.note('배송지', '주소록의 포이즌 수령지 줄을 골라 주문서에 반영(덮어쓰기 없음)')
        return True

    def _select_existing_shipping(self, shipping: dict[str, object], account: str) -> bool:
        """배송지 목록에서 이미 있는 항목(이름·주소)을 골라 주문서에 반영한다(`<key>_select_shipping`).

        스크립트가 없거나 목록에 없으면 False — 호출부가 신규 입력으로 넘어간다. 실기: 사무실 주소가 이미 있는데
        새 배송지를 만들고 나서 기존 것을 고르던 낭비(사용자 지적 2026-09-24).
        """
        source = source_of(self.spec.name)
        args = {
            'name': shipping.get('name'),
            'address': shipping.get('address'),
            'address_detail': shipping.get('address_detail'),
        }
        if account:
            args['profile'] = account
        if getattr(self, '_ship_tab', ''):
            args['tab'] = self._ship_tab
        out: dict[str, object] = {}
        for attempt in range(2):
            try:
                out = self.script_json(
                    f'{source.key}_select_shipping',
                    args,
                    goal=(
                        '주문서 배송지 변경 목록에서 이름·주소가 args 와 같은 기존 배송지를 골라 주문서에 반영하고, '
                        '반영된 이름·주소를 되읽어 ok:true 와 함께 돌려준다. 목록에 정말 없을 때만 ok:false. 새 배송지는 만들지 않는다.'
                    ),
                    # 목록에 그 배송지가 없는 것은 스크립트 고장이 아니다(처음 보내는 고객) — 수리로 넘기지 않고 신규 입력으로 간다.
                    # 수리로 넘기면 AI 가 없는 배송지를 찾느라 시간 초과(15분)까지 주문 처리가 멈춘다(실기 2026-10-02 롯데온)
                    check=lambda o: (
                        None
                        if (o.get('ok') and shipping_matches(shipping, o)) or shipping_not_listed(o)
                        else f'기존 배송지 선택 실패: note={o.get("note")}'
                    ),
                )
                break
            except AgentFailure as e:
                # 프레임 호출 시간 초과는 PC 가 바쁠 때 난다 — 반쯤 연 배송지 창에 신규 입력을 하면 폼이 꼬인다
                # (실기 2026-09-30 패션플러스: '폼 이름이 다르다'). 한 번만 다시 고른다
                if attempt == 0 and 'timed out' in e.reason:
                    self.note('배송지', '기존 항목 선택 시간 초과 — 한 번 더')
                    self.tool('wait', ms=SELECT_SHIPPING_RETRY_MS)
                    continue
                self.note(
                    '배송지', mask_text(f'기존 항목 선택 불가({e.reason[:60]}) — 신규 입력으로')
                )
                return False
        if out.get('gift_blocked') or '선물 보내기 불가' in str(out.get('note') or ''):
            # 새 배송지를 또 만들지 않는다 — 같은 이름의 배송지가 시도마다 하나씩 늘었다(사용자 2026-10-07)
            key = learn_gift_blocked(str(shipping.get('address') or ''))
            order_no = getattr(self, '_current_order_no', '')
            if self._gift_blocked_seen is None:
                self._gift_blocked_seen = {}
            if order_no:
                self._gift_blocked_seen[order_no] = True
            raise GiftBlockedRegion(
                'needs_ai',
                f'롯데온이 선물 보내기 불가 지역으로 거절({key or "지역 미상"})',
                FailReason.UNKNOWN,
            )
        if not out.get('ok') or not shipping_matches(shipping, out):
            self.note(
                '배송지',
                mask_text(
                    f'기존 항목 선택 실패({str(out.get("note") or "")[:60]}) — 신규 입력으로'
                ),
            )
            if source.key == 'ssg':
                # SSG 는 목록 팝업이 닫히는 중에 새 배송지 입력을 시작하면 폼·우편번호 팝업이 안 뜨거나 검색칸이 없다
                # (실기 2026-12-08 20261207046804 '주소 검색칸 없음' — 2초 뒤 입력은 실패, 6초 뒤는 성공으로 재현)
                self.tool('wait', ms=SSG_AFTER_SELECT_WAIT_MS)
            return False
        self.note('배송지', '목록의 기존 배송지를 골라 주문서에 반영')
        return True

    def _pick_lotteon_slot(self) -> tuple[int, str] | None:
        """롯데온 주소록에서 덮어써도 되는 첫 줄을 골라 (배송지 스크립트가 누를 '수정' 버튼 순번, 그 줄의 지금 받는 분 이름)을 준다.

        사무실·포이즌 줄은 이름이나 주소 열쇠로 알아보고 건너뛴다. 순서가 아니라 내용으로 고른다 — 직원이 주문하다 주소록
        순서가 바뀐다(사용자 2026-11-29). 읽지 못하면 None(스크립트 기본 칸). 보호 줄뿐이면 (-1, '').

        줄 번호(라디오 순번)가 아니라 수정 버튼 순번을 준다 — 목록 맨 위 '선택된 배송지'(기본 배송지=사무실) 머리 칸에도 수정
        버튼이 있어 둘이 한 칸 어긋난다. 라디오 순번을 그대로 넘기던 때 칸 0 은 사무실 기본 배송지 수정 창을 열어 저장이 막혔고
        (실기 2026-11-29 3485200516 2914928204 '저장한 배송지 줄 없음'), 칸 6 은 그 앞 보호 줄을 덮어썼다. 고른 줄의 수정 버튼을
        하나로 가려내지 못하면 다른 줄을 덮어쓸 수 있으니 멈춘다. 이름은 스크립트가 수정 창을 연 뒤 같은 줄인지 대조하는 데 쓴다.
        """
        names = [str(OFFICE_SHIPPING.get('name') or ''), 'POIZON KR']
        keys = [road_key(OFFICE_SHIPPING.get('address')), *sorted(road_key_variants('원석로196'))]
        code = (
            _PICK_LOTTEON_SLOT_JS.replace('__TAB__', json.dumps(getattr(self, '_ship_tab', '')))
            .replace('__NAMES__', json.dumps(names, ensure_ascii=False))
            .replace('__KEYS__', json.dumps(keys, ensure_ascii=False))
        )
        try:
            raw = self.tool('run_js', code=code, safety='no_pay')
            out = json.loads(split_page_dialogs(raw)[0])
        except (AgentFailure, ValueError) as e:
            self.note('배송지', mask_text(f'덮어쓸 칸 고르기 불가({str(e)[:60]}) — 기본 칸으로'))
            return None
        if not isinstance(out, dict) or not out.get('ok'):
            self.note('배송지', mask_text(f'주소록 목록을 못 읽음({str((out or {}).get("note") if isinstance(out, dict) else out)[:60]}) — 기본 칸으로'))
            return None
        self.note(
            '배송지',
            f'주소록 {out.get("count")}줄 중 덮어쓸 칸 {out.get("target")}·수정 버튼 순번 {out.get("edit")} '
            f'(보호 P·자유 F: {out.get("rows")})',
        )
        target = out.get('target')
        if not isinstance(target, int) or isinstance(target, bool):
            return None
        if target < 0:
            return (-1, '')
        edit = out.get('edit')
        if not isinstance(edit, int) or isinstance(edit, bool) or edit < 0:
            raise AgentFailure(
                'needs_ai',
                '덮어쓸 배송지 줄의 수정 버튼을 하나로 가려내지 못했다 — 다른 줄(사무실·포이즌)을 덮어쓸 수 있어 결제하지 않음',
                FailReason.UNKNOWN,
            )
        return (edit, str(out.get('expect') or ''))

    def _apply_shipping(self, a: Assignment, shipping: dict[str, object], account: str) -> None:
        """이름·주소를 배송지 스크립트로 넣고 되읽어 대조한다. 원문은 이 함수 밖으로 나가지 않는다."""
        # 동 이름 + 번지 상세주소는 번지를 주소로 옮겨 검색한다(오배송 방지 2026-11-09)
        shipping = split_road_detail(join_jibun(shipping))
        # 이름·주소만 넘긴다 — phone 키는 출처가 어디든 버린다
        args: dict[str, object] = {
            f: shipping[f] for f in SHIPPING_ARG_FIELDS if shipping.get(f) is not None
        }
        if not (args.get('name') and args.get('address')):
            raise AgentFailure('needs_ai', '배송지를 받지 못했다', FailReason.UNKNOWN)
        if source_of(self.spec.name).key == 'lotteon':
            # 롯데온 받는 분 칸은 한글·영문·숫자만 받는다 — '천서O(이영희)' 의 괄호가 빨간 오류로 저장을 막았다
            # (실기 2026-11-29 20261127075442). 괄호·기호를 빼고 넣는다(대조는 _norm 이 괄호를 무시해 그대로 맞는다)
            clean_name = lotteon_recipient_name(args['name'])
            if clean_name:
                args['name'] = clean_name
        if source_of(self.spec.name).key == 'musinsa':
            # 덮어쓸 칸은 순서가 아니라 내용으로 고른다 — 사무실·포이즌 줄은 이름이나 주소 열쇠로 보호한다(사용자 2026-11-29)
            args['protect'] = {
                'names': [str(OFFICE_SHIPPING.get('name') or ''), 'POIZON KR'],
                'keys': [road_key(OFFICE_SHIPPING.get('address')), *sorted(road_key_variants('원석로196'))],
            }
        if source_of(self.spec.name).key == 'lotteon':
            # 덮어쓸 칸은 순서가 아니라 내용으로 고른다(직원이 주문하다 순서가 바뀐다 — 사용자 2026-11-29). 사무실·포이즌 줄은 보호한다
            picked = self._pick_lotteon_slot()
            if picked is not None and picked[0] < 0:
                raise AgentFailure(
                    'needs_ai',
                    '주소록에 덮어써도 되는 줄이 없다(사무실·포이즌 줄뿐) — 결제하지 않음',
                    FailReason.UNKNOWN,
                )
            if picked is not None:
                # target 은 '수정' 버튼 순번, expect 는 그 줄의 지금 이름 — 스크립트가 수정 창의 이름이 다르면 입력 없이 멈춘다
                args['target'] = picked[0]
                if picked[1]:
                    args['expect'] = picked[1]
        if account:
            args['profile'] = account
        if getattr(self, '_ship_tab', ''):
            args['tab'] = self._ship_tab
            if source_of(self.spec.name).key == 'lotteon':
                # 뒤에 가려진 탭은 그려지지 않아 롯데온 배송지 창(모달)이 투명한 채 멈춘다 — 앞으로 올린 뒤 넣는다
                # (실기 2026-11-12 20261111065484·066890: 배송지 입력 검증 실패, 사유 없음)
                try:
                    self.tool('reveal_tab', id=str(self._ship_tab))
                except AgentFailure as e:
                    self.note('배송지', f'주문서 탭 앞으로 올리기 실패: {e.reason[:60]}')

        applied = self._run_set_shipping(shipping, args)
        # 주소 검색 팝업이 첫 시도에 안 뜨는 사이트가 있다(실측 2026-09-29 SSG: 첫 시도 '우편번호 팝업 안 뜸',
        # 팝업을 닫고 다시 부르면 뜬다) — 팝업을 닫고 두 번까지 다시 넣는다
        for _retry in (1, 2):
            if shipping_matches(shipping, applied) or '팝업 안 뜸' not in str(
                applied.get('note') or ''
            ):
                break
            self.note('배송지', f'주소 검색 팝업이 안 떠 다시 시도({_retry}/2)')
            self._close_popups()
            applied = self._run_set_shipping(shipping, args)
        # 원문끼리 비교하지 않는다 — 마스킹한 값끼리만 비교해서 판단에도 개인정보를 안 남긴다
        if not shipping_matches(shipping, applied):
            # 스크립트가 남긴 사유(note)를 붙인다 — 예전엔 사유 없이 멈춰 비교 오탐인지 스크립트 실패인지 몰랐다(job 207)
            # note 가 없으면 오류 코드(name-input-nf 등)라도 남긴다 — 사유 없는 실패는 원인을 못 가른다(실기 2026-09-29)
            note = str(applied.get('note') or applied.get('error') or '').strip()
            # 어느 대조가 어긋났는지 개인정보 없이 남긴다(이름 일치 여부·시군구 겹침·주소 글자 수·우편번호 유무)
            try:
                self.note(
                    '배송지 대조',
                    f'이름 {"같음" if _same_name(str(shipping.get("name", "")), str(applied.get("name", ""))) else "다름"} · '
                    f'시군구 겹침 {bool(address_districts(shipping.get("address")) & address_districts(applied.get("address")))} · '
                    f'주소 {len(str(shipping.get("address") or ""))}/{len(str(applied.get("address") or ""))}자 · '
                    f'우편번호 {bool(shipping.get("postal_code"))}/{bool(applied.get("zip") or applied.get("postal_code"))} · '
                    f'되읽은 키 {sorted(k for k, v in applied.items() if v not in (None, ""))}',
                )
            except Exception:  # noqa: BLE001 — 진단 메모 실패는 무시
                pass
            raise AgentFailure(
                'needs_ai',
                '배송지 입력 검증에 실패했다' + (f': {mask_text(note[:80])}' if note else ''),
                FailReason.UNKNOWN,
            )
        self._fill_phone(applied, account)
        # 수정 칸 저장 스크립트(<key>_save_edited)는 롯데온만 있다 — 무신사는 배송지 스크립트가 수정까지 저장한다
        # (실기 2026-11-05 750492699099163: 'no saved script named musinsa_save_edited' 로 무신사 구매가 멈췄다)
        if applied.get('edited') and source_of(self.spec.name).key == 'lotteon':
            self._save_edited_shipping(
                shipping,
                {**args, 'gift': bool(applied.get('gift')), 'row_index': applied.get('row_index')},
                address_pair=str(applied.get('address_pair') or ''),
            )
            self.note('배송지', '보호 줄(사무실·포이즌)이 아닌 칸을 덮어씀(새 배송지 추가 없음)')
        else:
            self._confirm_shipping(shipping, args)
        # 결제 직전 주문서 대조용 열쇠(도로명+번호) — 전체 주소는 남기지 않는다
        self._ship_key = road_key(join_jibun(shipping).get('address'))
        _resolved = road_key(getattr(self, '_ship_resolved', ''))
        if not re.search(r'(로|길)', self._ship_key) and re.search(r'(로|길)\d', _resolved):
            # 지번(…동 980) 고객 주소는 주문서에 도로명으로만 보인다 — 저장 확인(이름·시군구 일치)을 통과한 도로명으로 대조
            self._ship_key = _resolved
        if source_of(self.spec.name).key == 'lotteon' and self._ship_key:
            # 스크립트가 넣었다고 알린 주소가 아니라 주문서 '배송정보'(실제로 보낼 곳)를 다시 읽어 확인한다 — 등록 창이
            # 저장 안 된 채 남아 배송정보는 사무실 그대로였고, 그대로 결제돼 사무실로 가거나(752400788766783) 결제 실패
            # 화면(753092421091378·21315224977733299)으로 끝났다(직접 재현 2026-11-12)
            try:
                if getattr(self, '_ship_tab', ''):
                    self.tool('switch_tab', id=str(self._ship_tab))
                sheet = re.sub(r'\s+', '', self.tool('get_page', query='배송정보'))
                m = re.search(r'배송정보(.{0,200}?)(?:휴대전화|연락처|배송요청|요청사항)', sheet)
                if m is None:
                    # 선물 주문서엔 '배송정보' 칸이 없고 '받는 분 주소로 보내기' 아래 주소 입력칸에 들어간다(실기 2026-11-12
                    # 753123710615576: 주소칸에 고객 주소가 맞게 들어갔는데 이 검사가 칸을 못 찾아 멈췄다)
                    m = re.search(
                        r'textbox"주소"value="([^"]*)"',
                        re.sub(r'\s+', '', self.tool('get_page', query='주소')),
                    )
            except AgentFailure:
                m = None
            seen = re.sub(r'\s+', '', m.group(1)) if m else ''
            # 지번 열쇠('영덕동980')는 롯데온이 도로명으로 바꿔 보여 준다('흥덕1로79번길7(영덕동,…)') — 동 이름과 시·군·구가
            # 모두 보이면 같은 곳으로 본다(번지는 도로명 변환 뒤 사라진다)
            jb = re.fullmatch(r'(.+?(?:동|리|가))\d[\d-]*', self._ship_key)
            jibun_ok = bool(
                jb
                and jb.group(1) in seen
                and all(d in seen for d in address_districts(shipping.get('address')))
            )
            # 리(里) 지번은 도로명으로 바뀌면 리 이름이 아예 안 남는다('교산리 155 라비두스아파트' → '교산중앙길 23(함양읍,
            # 라비두스아파트)') — 번지 뒤 건물 이름과 시·군·구가 모두 보이면 같은 곳으로 본다(실기 2026-11-17 754762320314371)
            bld = re.search(
                r'(?:동|리|가)\s*\d[\d-]*\s+([가-힣A-Za-z0-9]{3,})',
                str(shipping.get('address') or ''),
            )
            bld_ok = bool(
                jb
                and bld
                and bld.group(1) in seen
                and all(d in seen for d in address_districts(shipping.get('address')))
            )
            if getattr(self, '_gift_quick_saved', False):
                pass  # 선물 '빠른 선물' 주문서는 주소 칸이 없거나 비어 있다 — 위 저장 확인이 이미 이름·주소를 되읽어 맞췄다
            elif m is None or (not key_in_text(self._ship_key, seen) and not jibun_ok and not bld_ok):
                raise AgentFailure(
                    'needs_ai',
                    '주문서 배송정보에 고객 주소가 안 들어갔다(배송지 창 저장 안 됨) — 결제하지 않음',
                    FailReason.UNKNOWN,
                )
        # 결제 직전 시·군·구 대조용 — 동·번지가 같은 다른 도시(여수 남산동 262-4)를 걸러낸다(2026-10-23)
        self._ship_districts = sorted(address_districts(shipping.get('address')))
        # 마스킹 규칙이 이름을 가리려면 라벨이 앞에 있어야 한다(ops.masking) — 라벨을 붙여서 가린다
        summary = f'수취인 {shipping.get("name", "")} · {shipping.get("address", "")}'
        self.note('배송지', f'반영 완료 — {mask_text(summary)}')

    def _latest_order_tab(self, account: str) -> str:
        """롯데온 스냅샷은 주문서 탭 번호를 안 돌려준다 — 이 계정의 가장 최근 롯데온 주문서 탭을 앞에 두고 그 번호를 쓴다.

        다른 작업이 남긴 탭(SSG 검색)이 앞에 있으면 배송지 스크립트가 'not-on-lotteon'·'주문 탭/프로필 불일치'로
        멈췄다(실기 2026-11-05 750632319090733). 롯데온 밖이거나 못 찾으면 '' — 예전처럼 활성 탭을 쓴다.
        """
        spec = getattr(self, 'spec', None)
        if spec is None or source_of(spec.name).key != 'lotteon':
            return ''
        try:
            tabs = json.loads(self.tool('list_tabs'))
        except (AgentFailure, ValueError):
            return ''
        mine = [
            t
            for t in (tabs if isinstance(tabs, list) else [])
            if isinstance(t, dict)
            and t.get('id')
            and re.match(r'https://(?:[^/.]+\.)*lotteon\.com/', str(t.get('url') or ''))
            and (not account or not t.get('profile') or same_profile(t.get('profile'), account))
        ]
        # 진단용 — 그때 열린 롯데온 탭의 경로만 남긴다(쿼리·개인정보 없음)
        self.note(
            '배송지 탭',
            ', '.join(re.sub(r'^https://[^/]+|\?.*$', '', str(t.get('url'))) for t in mine)[:200]
            or '롯데온 탭 없음',
        )
        orders = [t for t in mine if re.search(r'order', str(t.get('url') or ''), re.IGNORECASE)]
        if not mine:
            return ''
        # 주문서 탭이 없으면 롯데온 탭이라도 앞에 둔다 — 활성 탭이 남의 탭(네이버 뉴스)이면 배송지 스크립트가 못 돈다
        tab_id = str((orders or mine)[-1]['id'])
        try:
            self.tool('switch_tab', id=tab_id)
        except AgentFailure:
            return ''
        return tab_id if orders else ''

    def _close_popups(self) -> None:
        """이 레인의 팝업 창을 닫는다(주소 검색·배송지 폼이 남아 다음 시도를 막는다). 실패는 무시한다."""
        try:
            tabs = json.loads(self.tool('list_tabs'))
        except (AgentFailure, ValueError):
            return
        rows = [t for t in tabs if isinstance(t, dict)] if isinstance(tabs, list) else []
        for t in rows:
            if t.get('kind') == 'popup' and t.get('id'):
                try:
                    self.tool('close_tab', id=str(t['id']))
                except AgentFailure:
                    pass
        # 팝업을 닫으면 현재 탭이 비는 일이 있다 — 주문서 탭(마지막 일반 탭)을 다시 현재 탭으로 잡는다
        pages = [t for t in rows if t.get('kind') != 'popup' and t.get('id')]
        if pages:
            try:
                self.tool('switch_tab', id=str(pages[-1]['id']))
            except AgentFailure:
                pass

    def _run_set_shipping(
        self, shipping: dict[str, object], args: dict[str, object]
    ) -> dict[str, object]:
        """배송지 입력 스크립트를 한 번 돌린다."""
        # 롯데온은 주소록에 새 배송지를 만들지 않는다 — 셋째 칸 '수정'으로 덮어쓴다(사용자 지시 2026-11-29: 1번 사무실·2번 포이즌 주소).
        # 수리 AI 가 '새 배송지 추가'로 고쳐 쓰지 않게 목표에 못 박는다(2026-11-04 주소록 누적)
        lotteon = source_of(self.spec.name).key == 'lotteon'
        return self.script_json(
            source_of(self.spec.name).set_shipping_script,
            args,
            goal=(
                (
                    '롯데온: 배송지 목록의 셋째 줄 수정 버튼으로 그 칸을 덮어쓴다(1번 사무실·2번 포이즌 주소는 건드리지 않는다). 새 배송지 추가·등록은 절대 하지 않는다 — '
                    '셋째 줄이 없으면 error 로 멈춘다. '
                    if lotteon
                    else ''
                )
                + '주문서 배송지(새 배송지·직접 입력)에 args 의 name·address(·address_detail·postal_code)를 입력하고, '
                '입력된 이름·주소를 되읽어 {"name","address"} 로 돌려준다. 전화 칸은 비워 두고 그 요소 번호를 '
                'phone_field_id(칸 하나) 또는 phone_field_ids(2~3칸, 앞→뒤)로 돌려준다 — 번호는 하네스가 따로 채운다. '
                '주소 검색 팝업이 있으면 우편번호·주소를 검색해 고른다.'
            ),
            check=shipping_set_problem(shipping),
        )

    def _save_edited_shipping(
        self, shipping: dict[str, object], args: dict[str, object], *, address_pair: str = ''
    ) -> None:
        """덮어쓴 셋째 배송지를 저장하고 골라 주문서에 반영한다. 주문서에서 되읽은 값이 달라야 멈춘다."""
        self._gift_quick_saved = False

        def matches(result: dict[str, object]) -> bool:
            if shipping_matches(shipping, result):
                return True
            if not address_pair or args.get('gift') or shipping.get('postal_code'):
                return False
            return _lotteon_lot_on_sheet(
                shipping, address_pair, result, self.tool('get_page', query='배송정보')
            )

        saved = self.script_json(
            f'{source_of(self.spec.name).key}_save_edited',
            {k: v for k, v in args.items() if k in ('name', 'address', 'tab', 'gift', 'row_index') and v is not None},
            goal='배송지 수정 창을 저장하고 그 줄을 골라 주문서에서 되읽은 이름·주소를 ok:true 와 함께 돌려준다.',
            check=lambda o: (
                None
                if o.get('ok') and matches(o)
                # 선물 결제 직전 재확인이 '다른 줄'이라 막은 것은 스크립트 고장이 아니다 — AI 수리가 검증을 우회하지
                # 못하게 수리로 보내지 않고 바로 멈춘다(사장님 2026-11-27)
                or '빠른 선물 안 켬' in str(o.get('note') or '')
                else f'확정 실패: note={o.get("note")}'
            ),
        )
        if '빠른 선물 안 켬' in str(saved.get('note') or ''):
            raise AgentFailure(
                'needs_ai',
                f'선물 배송지 재확인 실패 — 결제하지 않음: {mask_text(str(saved.get("note") or "")[:120])}',
                FailReason.UNKNOWN,
            )
        if not saved.get('ok') or not matches(saved):
            raise AgentFailure(
                'needs_ai',
                # 원인을 알 수 있게 되읽은 값의 모양(개인정보 가림)을 같이 남긴다(2026-11-09 선물 주문 3건 note 빈칸)
                f'배송지 저장 확인 실패: {mask_text(str(saved.get("note") or "")[:700])} '
                f'[ok={saved.get("ok")} 이름일치={shipping_matches(shipping, saved)} '
                # 어느 항목에서 어긋났는지(개인정보 없이) — 이름·도시·우편번호 각각(2026-11-10 20261109102050 원인 불명)
                f'이름={_same_name(str(shipping.get("name", "")), str(saved.get("name", "")))} '
                f'도시={bool(address_districts(shipping.get("address")) & address_districts(saved.get("address")))} '
                f'우편={re.sub(r"[^0-9]", "", str(shipping.get("postal_code") or "")) == re.sub(r"[^0-9]", "", str(saved.get("zip") or saved.get("postal_code") or ""))} '
                f'되읽음={mask_text(str({k: saved.get(k) for k in ("name", "address", "gift", "debug", "dbg") if k in saved})[:160])}]',
                FailReason.UNKNOWN,
            )
        # 롯데온이 지번 주소를 도로명으로 바꿔 저장한다 — 주문서 대조 열쇠는 롯데온이 되돌려 준 주소에서 뽑는다(2026-11-12)
        self._ship_resolved = str(saved.get('address') or '')
        # 저장 스크립트가 고객 이름·주소를 되읽어 맞다고 확인했고 '빠른 선물'까지 켰다 — 이 상태의 선물 주문서는
        # 주소 칸이 화면에서 없어져 결제 직전 주소 확인이 칸을 못 찾는다(실기 2026-11-19 755590556958737·755593681584158)
        self._gift_quick_saved = bool(saved.get('ok') and saved.get('quick_gift'))

    def _confirm_shipping(self, shipping: dict[str, object], args: dict[str, object]) -> None:
        """팝업 폼 사이트는 전화까지 채운 폼을 저장/적용해야 주문서에 반영된다(sources.yaml shipping_confirm).

        확정 스크립트가 주문서에서 되읽은 수취인·주소가 넣은 값과(마스킹 기준) 같아야 통과한다.
        """
        spec = source_of(self.spec.name)
        if not spec.shipping_confirm:
            return
        confirmed = self.script_json(
            spec.confirm_shipping_script,
            {k: v for k, v in args.items() if k in ('name', 'address', 'profile', 'tab')},
            goal='배송지 폼을 저장·적용해 주문서에 반영하고, 주문서에서 되읽은 이름·주소를 ok:true 와 함께 돌려준다.',
            check=lambda o: (
                None
                if o.get('ok') and shipping_matches(shipping, o)
                else f'확정 실패: note={o.get("note")}'
            ),
        )
        # 배송지 목록이 수십~수백 줄이면 무신사가 '변경하기' 뒤 한참(1분 안팎) 멈췄다가 주문서를 바꾼다 — 확정 스크립트가
        # 그동안 못 기다려 '되읽기 불일치'로 끝나도, 팝업이 닫힌 뒤 다시 읽으면 맞게 반영돼 있다(실기 2026-11-25 6543 직접 확인)
        for _again in (1, 2):
            if confirmed.get('ok') and shipping_matches(shipping, confirmed):
                break
            if '되읽기 불일치' not in str(confirmed.get('note') or ''):
                break
            self.note('배송지 확정', f'주문서가 늦게 바뀌는 중이라 20초 뒤 다시 읽는다({_again}/2)')
            time.sleep(20)
            confirmed = self.script_json(
                spec.confirm_shipping_script,
                {k: v for k, v in args.items() if k in ('name', 'address', 'profile', 'tab')},
                goal='배송지 폼을 저장·적용해 주문서에 반영하고, 주문서에서 되읽은 이름·주소를 ok:true 와 함께 돌려준다.',
                check=lambda o: (
                    None
                    if o.get('ok') and shipping_matches(shipping, o)
                    else f'확정 실패: note={o.get("note")}'
                ),
            )
        if not confirmed.get('ok') or not shipping_matches(shipping, confirmed):
            # 저장은 됐는데(사이트 '등록 완료') 목록에서 방금 항목을 못 찾은 경우 — 기존 배송지 선택으로 한 번 더 고른다
            # (실기 2026-09-30 롯데온 선물: 다시 돌리면 선택으로 통과했다)
            account = str(args.get('profile') or '')
            note = str(confirmed.get('note') or '')
            if (
                '저장 뒤 목록에 없음' in note or '주문서에 받는 분' in note
            ) and self._select_existing_shipping(dict(shipping), account):
                self.note('배송지 확정', '저장 뒤 목록 확인을 놓쳐 기존 배송지 선택으로 반영')
                return
            raise AgentFailure(
                'needs_ai',
                f'배송지 확정 검증에 실패했다: {mask_text(str(confirmed.get("note", ""))[:80])}',
                FailReason.UNKNOWN,
            )
        self.note('배송지 확정', '폼 저장 후 주문서 되읽기 일치')

    def _keep_default_shipping(self, snap: dict[str, object]) -> bool:
        """까대기 — 계정 기본 배송지가 사무실이면 그대로 두고 True(플레이북 §4-2).

        배송지 스크립트를 부르지 않고 주문서에 수령인·주소가 비어 있지 않은지만 본다.
        스냅샷이 주문서 배송지를 실어 주면 그것으로, 아니면 화면(get_page)으로 확인한다.
        비어 있거나 사무실이 아니면 False — 호출부가 사무실 주소를 주문 배송지로 넣는다.
        """
        embedded = snap.get('shipping')
        if isinstance(embedded, dict) and embedded:
            filled = all(str(embedded.get(f) or '').strip() for f in SHIPPING_FIELDS)
            # 주소만 사무실이고 수령인이 다르면(실기: 김가명) 사무실 배송지가 아니다 — 수령인까지 같아야 한다
            addr = f'{embedded.get("address") or ""} {embedded.get("address_detail") or ""}'
            office = (
                OFFICE_ADDRESS_HINT in addr
                and re.search(OFFICE_ROOM_RE, addr) is not None
                and _norm(str(embedded.get('name') or '')) == _norm(OFFICE_NAME)
            )
        else:
            page = self.tool('get_page')
            office = office_block_in(page)
            # 주문서의 배송지 영역은 늦게 그려진다(실기 2026-09-29 롯데온: 기본 배송지가 사무실인데 못 읽어
            # 새 배송지를 넣으려다 멈췄다) — 사무실이 안 보이면 몇 번 더 읽는다
            for _ in range(DEFAULT_SHIPPING_POLL_TRIES):
                if office:
                    break
                self.tool('wait', ms=DEFAULT_SHIPPING_POLL_MS)
                page = self.tool('get_page')
                office = office_block_in(page)
            # 사무실 주소가 보이면 채워진 것이다 — 무신사 주문서엔 '받는 분' 문구가 없다(실기: 새 배송지를 또 만듦)
            filled = office or (
                any(m in page for m in RECIPIENT_MARKERS)
                and not any(m in page for m in EMPTY_SHIPPING_MARKERS)
            )
        if not (filled and office):
            return False
        self.note('배송지', '사무실 수령(기본 배송지 유지)')
        return True

    def _fill_phone(self, applied: dict[str, object], account: str = '') -> None:
        """배송 연락처 — 스크립트가 비워 둔 전화 칸을 앱이 키마스터 신원정보로 채운다.

        번호는 하네스를 지나가지 않는다. 앱 결과는 성공이면 'ok…', 아니면 'refused: …'·'not found: …'.
        """
        # 스크립트는 phone_field_id(칸 하나) 또는 phone_field_ids(1~3칸, 앞→뒤 순서)로 알린다.
        # 칸이 둘이면 010 은 사이트가 고정한 것이라 가운데·끝, 셋이면 앞·가운데·끝을 앱이 나눠 넣는다
        raw_ids = applied.get('phone_field_ids')
        ids = (
            _int_ids(raw_ids)
            if isinstance(raw_ids, list)
            else _int_ids([applied.get('phone_field_id')])
        )
        if not ids or len(ids) > 3:
            raise AgentFailure('needs_ai', '전화 칸을 찾지 못함', FailReason.UNKNOWN)
        # 칸 하나면 앱이 저장된 번호 그대로 넣는다(format 없음). 둘·셋이면 부분 형식을 준다
        formats: list[str | None] = {
            1: [None],
            2: ['phone-mid', 'phone-last'],
            3: ['phone-first', 'phone-mid', 'phone-last'],
        }[len(ids)]
        # 칸 모양이 위 기본과 다르면 스크립트가 phone_formats 로 알린다(칸 수만큼, 앱이 아는 형식만).
        # 슈마커: 010 은 고르는 칸이고 나머지 8자리가 한 칸 → ['phone-rest'](실기 2026-09-26)
        declared = applied.get('phone_formats')
        if (
            isinstance(declared, list)
            and len(declared) == len(ids)
            and all(f is None or f in PHONE_FILL_FORMATS for f in declared)
        ):
            formats = [str(f) if f else None for f in declared]
        # 이메일형 계정(29CM)은 탭 프로필이 아이디만(profile_of)이라 앱이 프로필로는 키마스터 계정을 못 고른다 —
        # 라벨을 지정한다(실기 2026-12-14 20261213104172346: 'account not found: use list_accounts')
        label = account if account and profile_of(account) != account else ''
        for field_id, fmt in zip(ids, formats, strict=True):
            try:
                out = self.tool(
                    'fill_secret',
                    elementId=field_id,
                    itemType=PHONE_SECRET_ITEM,
                    field=PHONE_SECRET_FIELD,
                    **({'format': fmt} if fmt else {}),
                    **({'accountLabel': label} if label else {}),
                )
            except AgentFailure as e:
                raise AgentFailure(
                    'needs_ai', f'배송 연락처 입력 실패: {e.reason}', e.fail_reason
                ) from e
            if not out.strip().lower().startswith('ok'):
                raise AgentFailure(
                    'needs_ai',
                    f'배송 연락처 입력 실패: {mask_text(out.strip()[:100])}',
                    FailReason.UNKNOWN,
                )
        self.note(
            '배송 연락처', f'키마스터 신원정보로 입력({len(ids)}칸, 번호는 하네스가 보지 않는다)'
        )


class ScriptsPendingBuyer:
    """저장 스크립트가 아직 없는 소싱처(sources.yaml status: scripts_pending)의 구매 에이전트.

    등록부에는 행이 있어야 한다 — 없으면 감독자가 'unsupported' 로만 말해 준비가 어디까지 됐는지
    알 수 없다. 그래서 만들어는 두고, 부르면 곧바로 사람에게 넘긴다.
    """

    def __init__(self, spec: AgentSpec, source: Source) -> None:
        self.spec = spec
        self.source = source

    def __call__(self, assignment: Assignment) -> AgentResult:
        return AgentResult(
            status='needs_ai',
            reason=f'스크립트 미작성: {self.source.id}',
            fail_reason=FailReason.UNKNOWN,
        )
