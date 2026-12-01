"""무신사 옵션의 남은 재고 수량 — 공개 상품 API 로 읽는다(로그인·앱 없이).

수량 2개 이상 주문에서 주문서 수량이 주문 수량보다 적게 담겼을 때, 스크립트가 수량을 못 올린 것(고칠 일)인지
그 옵션 재고가 모자란 것(사람이 정할 일)인지 가르는 데만 쓴다.
(실기 2026-12-01 20261130083877 반스 슬립온 235: 옵션 줄이 '마지막 1개' 인데 2개 주문 — + 버튼을 눌러도 1개에서
안 올라가 '주문서 수량 1개 ≠ 주문 수량 2개' 로만 남았고, 원인을 사람이 다시 찾아야 했다.)

재고가 넉넉한 옵션은 API 가 남은 수량을 주지 않는다(remainQuantity null) — 그때는 모름(None)으로 둔다.
"""

from __future__ import annotations

import json
import logging
import re
import urllib.request
from collections.abc import Callable, Iterable

logger = logging.getLogger(__name__)

API = 'https://goods-detail.musinsa.com/api2/goods'
_UA = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) '
    'Chrome/131.0.0.0 Safari/537.36'
)
_TIMEOUT_S = 8.0

# (주소, 본문 또는 None) → 응답 JSON. 본문이 있으면 POST. 시험에서 바꿔 끼운다
Fetch = Callable[[str, dict[str, object] | None], object]


def product_no(*texts: str | None) -> str | None:
    """상품 주소(…/products/1234)나 숫자만 있는 상품번호에서 무신사 상품번호를 뽑는다. 없으면 None."""
    for t in texts:
        s = str(t or '').strip()
        m = re.search(r'products/(\d+)', s) or re.fullmatch(r'(\d+)', s)
        if m:
            return m.group(1)
    return None


def _norm(s: object) -> str:
    return re.sub(r'[\s_·()\-]', '', str(s or '')).lower()


def option_value_no(options: object, names: Iterable[str]) -> int | None:
    """옵션 API 응답에서 이름이 같은 옵션 값의 번호. 옵션 축이 하나(사이즈만)인 상품만 본다 — 그 밖은 None.

    names 는 앞에서부터 본다(스크립트가 고른 옵션 글자 → 주문 옵션). 같은 이름이 둘 이상이면 고르지 않는다.
    """
    data = options.get('data') if isinstance(options, dict) else None
    if not isinstance(data, dict):
        return None
    basic = [b for b in (data.get('basic') or []) if isinstance(b, dict) and not b.get('isDeleted')]
    if len(basic) != 1 or data.get('extra'):
        return None
    values = [
        v
        for v in (basic[0].get('optionValues') or [])
        if isinstance(v, dict) and not v.get('isDeleted')
    ]
    for name in names:
        want = _norm(name)
        if not want:
            continue
        hit = [v for v in values if _norm(v.get('name')) == want]
        if len(hit) == 1:
            no = hit[0].get('no')
            return no if isinstance(no, int) and not isinstance(no, bool) else None
    return None


def remain_quantity(inventory: object) -> int | None:
    """재고 API 응답의 남은 수량. 품절이면 0, 수량을 안 주면(넉넉함·모름) None."""
    data = inventory.get('data') if isinstance(inventory, dict) else None
    if not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], dict):
        return None
    row = data[0]
    if row.get('outOfStock') is True:
        return 0
    q = row.get('remainQuantity')
    return q if isinstance(q, int) and not isinstance(q, bool) and q >= 0 else None


def _fetch(url: str, body: dict[str, object] | None) -> object:
    # 표준 urllib + Accept 머리로 부른다 — httpx 로 부르거나 Accept 머리가 없으면 무신사가 403(봇 차단 화면)을
    # 준다(실측 2026-12-01: Accept 없이 GET 3번 403, 붙이면 200). 주소는 위 상수(API)로만 만든다
    headers = {
        'User-Agent': _UA,
        'Referer': 'https://www.musinsa.com/',
        'Origin': 'https://www.musinsa.com',
        'Accept': 'application/json, text/plain, */*',
        'Accept-Language': 'ko-KR,ko;q=0.9',
    }
    data = None
    if body is not None:
        data = json.dumps(body).encode('utf-8')
        headers['Content-Type'] = 'application/json'
    req = urllib.request.Request(
        url, data=data, headers=headers, method='GET' if data is None else 'POST'
    )
    with urllib.request.urlopen(req, timeout=_TIMEOUT_S) as r:
        return json.loads(r.read().decode('utf-8'))


def stock_left(
    product: str | None, names: Iterable[str], *, fetch: Fetch | None = None
) -> int | None:
    """그 상품·옵션의 남은 재고 수량. 못 읽으면(통신 실패·옵션 못 찾음·옵션 축 여럿·넉넉함) None — 추측하지 않는다."""
    pid = product_no(product)
    if not pid:
        return None
    call = fetch or _fetch
    try:
        no = option_value_no(call(f'{API}/{pid}/options?goodsSaleType=SALE', None), list(names))
        if no is None:
            return None
        return remain_quantity(
            call(
                f'{API}/{pid}/options/v2/prioritized-inventories?goodsSaleType=SALE',
                {'optionValueNos': [no]},
            )
        )
    except (OSError, ValueError) as e:  # 통신 실패(URLError·시간 초과)·JSON 아님
        logger.info('무신사 재고 조회 실패(%s): %s', pid, type(e).__name__)
        return None
