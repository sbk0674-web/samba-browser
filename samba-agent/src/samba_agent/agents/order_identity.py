"""Independent paid-order identity checks; never trust the buyer's selected value."""

import re


def option_key(value: object) -> str:
    return re.sub(r'[\s\-_/·,:()\[\]]+', '', str(value or '')).casefold()


def color_code_conflict(wanted: object, actual: object) -> bool:
    """Explicit parenthesized color codes must not change (M04 versus H24)."""
    codes = lambda s: set(re.findall(r'\(([A-Za-z]{1,4}\d{2,4})\)', str(s or '').upper()))
    w, a = codes(wanted), codes(actual)
    return bool(w and a and w != a)


_SIZE_ONLY = re.compile(r'^(?:\d{2,3}(?:\([a-z0-9]+\))?|\d?x{0,3}[sml]|free|f)$', re.IGNORECASE)


# 무신사 세 글자 사이즈 코드 — 앞의 0 은 자릿수 채움이다('0XS'·'00S'·'00M'·'00L'·'0XL' = XS·S·M·L·XL).
# 숫자 뒤('100L'·'1.00L')·품번 조각('A00S')·세 글자가 아닌 것('0S'·'000S')은 건드리지 않는다
# 대문자 코드만 본다 — 상품명 '캠퍼스 00s'(2000년대)의 s 는 사이즈가 아니다. 대소문자를 바꾸기 전의 글자에 쓴다
_ZERO_PADDED_SIZE_RE = re.compile(
    r'(?<![A-Za-z0-9.])(?:00(?=[SML](?![A-Za-z0-9]))|0(?=X[SL](?![A-Za-z0-9])))'
)


def unpad_letter_size(text: str) -> str:
    """세 글자 사이즈 코드의 자릿수 채움 0 을 뗀다 — '00S' → 'S', '0XL' → 'XL'. 다른 글자는 그대로 둔다.

    실기 2026-12-02 무신사 던스트 맨투맨 21315233390503299: 선택지가 0XS·00S·00M·00L·0XL 이고(실측표도 XS~XL 다섯 칸)
    주문 '크림 S' 에 맞게 담긴 주문서 'CREAM · 00S' 를 '주문서 옵션 불일치'로 멈췄다. 스냅샷 스크립트는 이미 앞의 0 을 떼고 고른다.
    """
    return _ZERO_PADDED_SIZE_RE.sub('', text)


_KO_COLOR = {
    '블랙': 'black', '검정': 'black', '백홍색': 'white', '화이트': 'white', '흰색': 'white', '그레이': 'grey', '회색': 'grey',
    # 멜란지(헤더드 회색 계열) — 몰라서 블랙 주문에 '라이트 멜란지' 상품을 같은 색으로 받았다(실기 2026-12-21 21315241420323299)
    '멜란지': 'grey', '멜랑지': 'grey',
    '베이지': 'beige', '네이비': 'navy', '아이보리': 'ivory', '샌드': 'sand', '크림': 'cream', '코코아': 'cocoa',
    '초코': 'choco', '체스트넛': 'chestnut', '브라운': 'brown', '카키': 'khaki', '블루': 'blue', '그린': 'green',
    '핑크': 'pink', '레드': 'red', '차콜': 'charcoal', '퍼플': 'purple', '옐로우': 'yellow', '오렌지': 'orange',
    '민트': 'mint', '실버': 'silver', '골드': 'gold', 'gray': 'grey',
    '올리브': 'olive', '라임': 'lime', '라일락': 'lilac', '라벤더': 'lavender', '코랄': 'coral', '버건디': 'burgundy',
    '와인': 'wine', '카멜': 'camel', '머스타드': 'mustard', '머스터드': 'mustard', '틸': 'teal', '터쿼이즈': 'turquoise', '아쿠아': 'aqua',
    '슬레이트': 'slate', '인디고': 'indigo', '데님': 'denim', '피치': 'peach', '살몬': 'salmon', '레몬': 'lemon', '마룬': 'maroon',
    # 바이올렛(VIOLET)은 퍼플을 달리 부르는 이름이다 — 마켓 상품명 '퍼플 …' 과 무신사 상품 'VIOLET'·옵션 '바이올렛 · FREE' 가 같은 색
    # (실기 2026-12-08 무신사 로라로라 가디건 21315235880523299: 색이 하나뿐인 상품인데 퍼플↔바이올렛을 다른 색으로 봐 주문서 옵션 불일치로 멈춤)
    '바이올렛': 'purple', 'violet': 'purple',
}


def _tokens(value: object) -> list[str]:
    """옵션 글자를 낱말로 — 주문 옵션에만 붙는 수량('1개')은 뺀다."""
    # 세 글자 사이즈 코드 '00S'·'0XL' 은 'S'·'XL' 과 같다(실기 2026-12-02 무신사 21315233390503299 '크림 S' ↔ 'CREAM · 00S')
    text = re.sub(r'(?<!\S)\d+\s*개(?!\S)', ' ', unpad_letter_size(str(value or '')).casefold())
    # 신발 사이즈 '250MM' 은 '250' 과 같다(실기 2026-11-04 롯데온 4127 'BLK(BLACK) 250 NS87R61A' ↔ '250MM')
    text = re.sub(r'(?<=\d)\s*mm\b', '', text)
    # 옵션 이름표 '[SIZE]S'·'[COLOR]블랙' 의 이름표는 값이 아니다(실기 2026-11-04 29CM 4131 '그레이 S' ↔ '[SIZE]S')
    text = re.sub(r'\[(?:size|color|colour|사이즈|색상|컬러|옵션)\]', ' ', text)
    # '옵션:선택안함' 의 '옵션:' 도 이름표다(실기 2026-11-10 20261109C14534)
    text = re.sub(r'(?<!\S)옵션\s*[:：]', ' ', text)
    # 원사이즈 표기 ONE·OS·F·프리는 FREE 와 같다(실기 2026-11-04 롯데온 4133 'WHS(WHITE SAND) FREE' ↔ 'ONE')
    # 무신사 모자의 OSFM(One Size Fits Most)도 원사이즈다(실기 2026-11-07 뉴에라 '블랙 프리 사이즈' ↔ 'OSFM')
    # 전각 괄호 '（L 사이즈）' 는 일반 괄호와 같다. 숫자 사이즈 뒤 괄호 안의 '글자 사이즈' 표기('100（L 사이즈）')는 '100 L' 이다
    # (실기 2026-11-26 무신사 21315231064333299 '다크그레이 100（L 사이즈）' ↔ 'DARK GRAY · 100' 을 맞게 샀는데 불일치로 멈춤)
    text = text.replace('（', '(').replace('）', ')')
    text = re.sub(r'(\d{2,3})\s*\(\s*([a-z0-9]{1,3})\s+(?:사이즈|size)\s*\)', r'\1 \2', text)
    # '다크그레이'·'라이트블루' 는 '다크 그레이'·'라이트 블루' 와 같다 — 수식어를 떼어 영문 색과 맞춘다
    text = re.sub(r'(?<![가-힣])(다크|라이트)(?=[가-힣])', r'\1 ', text)
    one = {'one', 'onesize', 'os', 'osfm', 'f', '프리', 'fr'}
    # 한글 색은 영문 선택지와 같은 색이다(실기 2026-11-09 무신사 4730 '코코아 230' ↔ 'COCOA · 230', '블랙' ↔ 'BLACK')
    return [
        'free' if t in one else _KO_COLOR.get(t, t) for t in re.split(r'[\s/:,·]+', text) if t
    ]


# 글자 사이즈 → 한국 숫자 사이즈(여성은 한 칸 아래, 남성은 한 칸 위라 두 값을 다 허용한다)
_LETTER_KR_SIZES: dict[str, set[int]] = {
    # 여성(나이키 여성 상의 표 XS75·S80·M85·L90·XL95)과 남성(S90·M95·L100·XL105) 남성 하의(S75·M80·L85·XL90) 값만 허용(2026-11-15 사용자 사이즈표)
    'XXS': {70, 80},
    '2XS': {70, 80},
    'XS': {75, 85},
    'S': {75, 80, 90},
    'M': {80, 85, 95},
    'L': {85, 90, 100},
    'XL': {90, 95, 105},
    'XXL': {95, 100, 110},
    '2XL': {95, 100, 110},
    '3XL': {105, 115},
}


def paid_option_matches(wanted: object, actual: object) -> bool:
    # 상세의 낱말이 모두 주문 옵션에 있고 그중 사이즈가 있으면 같다 — 주문에만 붙은 수량·품번은 무시한다
    # (실기 2026-11-03 4073 'LYONS BLUE 1개 100' ↔ 'LYONS BLUE · 100', 4039 '… 095(L) NJ3NR86A')
    # 판매 옵션의 '상세 이미지 참조'·'상세페이지 참고' 는 색상 자리를 비운 안내 글자다 — 값이 아니다
    # (실기 2026-11-05 4298 '상세 이미지 참조 L' ↔ 'BLACK · L', 11-04 4153·4162·4202·4261 같은 꼴)
    wanted = re.sub(r'상세\s*(?:이미지|페이지)?\s*(?:참조|참고)', ' ', str(wanted or '')).strip()
    # 포이즌이 덧붙인 판매국·포장 안내는 옵션이 아니다('블랙 LXL 미국 버전' ↔ 'LXL', 실기 2026-12-22 8959)
    wanted = re.sub(r'(?:미국|한국|일본|유럽)\s*버전|포장\s*미포함', ' ', wanted).strip()
    # 노스페이스 여성 '085(WS)' 의 W 는 여성 표시 — S 로 본다(실기 2026-11-15 21315226315593299 '핑크 S')
    # 주문 쪽도 같은 변환을 해야 동일한 '94(WXL)'끼리 불일치하지 않는다.
    wanted = re.sub(r'(?<=\()W(?=(?:XS|S|M|L|XL|XXL)\))', '', wanted)
    actual = re.sub(r'(?<=\()W(?=(?:XS|S|M|L|XL|XXL)\))', '', str(actual or ''))
    got, want = _tokens(actual), _tokens(wanted)
    # SSG 선물 주문 상세는 선택란 없는 단일 상품('대표단품 FREE')의 옵션 자리에 '쇼핑백' 을 적는다 — 같은 상품이다
    # (실기 2026-11-26 SSG 선물 758216774238208 결제액은 견적과 같은 수준이라 추가 결제 아님)
    if got == ['쇼핑백'] and want and all(t in ('대표단품', 'free', '단일상품') for t in want):
        return True
    # 옵션이 하나뿐인 상품은 상세에 '단일상품'으로만 나온다 — 주문 옵션이 색 + FREE(사이즈 숫자 없음)면 같은 것이다
    # (실기 2026-11-16 롯데온 754370006007813 '블랙(000) FREE'·754456014405654 '블랙 FREE' ↔ '단일상품')
    if got == ['단일상품'] and 'free' in want and not any(re.fullmatch(r'\d{2,3}', t) for t in want):
        return True
    # 낱말이 똑같으면 같은 옵션이다 — 'ONE'(원사이즈)처럼 사이즈 꼴이 아닌 값도(실기 2026-11-03 4111 'LIGHT BEIGE ONE 1개' ↔ 'LIGHT BEIGE · ONE')
    if got and sorted(got) == sorted(want):
        return True
    # 주문 '라이트 베이지 100/L' ↔ 상세 'LIGHT BEIGE · 100' — 숫자 사이즈와 글자 사이즈를 같이 적은 주문('100/L')은 글자를 빼고,
    # 라이트·다크 같은 수식어는 영문으로 맞춰 본다. 숫자가 그 글자의 허용 표(L=85·90·100)에 있을 때만 뺀다
    # (실기 2026-11-25 무신사 21315230430023299 노스페이스 맞게 샀는데 불일치로 멈춤)
    mod = {'라이트': 'light', '다크': 'dark'}
    nums_w = {int(t) for t in want if re.fullmatch(r'\d{2,3}', t)}
    want2 = [mod.get(t, t) for t in want if not (t.upper() in _LETTER_KR_SIZES and nums_w & _LETTER_KR_SIZES[t.upper()])]
    if got and want2 != want and sorted(got) == sorted(want2):
        return True
    # 같은 규칙인데 상세 숫자가 앞에 0 이 붙은 꼴('085') — 주문 '슬레이트 85/XS' ↔ 상세 'SLATE · 085'. 앞 0 만 무시하고 낱말은
    # 그대로 비교한다(색 낱말이 다르면 여전히 다르다)
    # (실기 2026-11-28 무신사 노스페이스 21315231705123299 맞게 샀는데 verifier 가 '불일치 option' 으로 멈춤)
    if got and want2 != want:
        got_z = [t.lstrip('0') if re.fullmatch(r'0\d{2}', t) else t for t in got]
        if got_z != got and sorted(got_z) == sorted(want2):
            return True
    # 상세가 한국 숫자 사이즈 하나('085')뿐이고 주문은 글자 사이즈('다크그레이 S') — 글자↔숫자 표에 맞으면 같다(색은 지정 상품이 정한다)
    # (실기 2026-11-14 롯데온 나이키 21315225647113299 'S' ↔ '085' 를 맞게 샀는데 불일치로 멈춤)
    if len(got) == 1 and re.fullmatch(r'\d{2,3}', got[0]):
        letters = [t.upper() for t in want if t.upper() in _LETTER_KR_SIZES]
        if len(letters) == 1 and int(got[0]) in _LETTER_KR_SIZES[letters[0]] and not any(re.search(r'\d', t) for t in want):
            return True
    # 상세가 '색-사이즈' 한 덩어리('White-LG')면 하이픈으로 나눠 다시 본다(실기 2026-11-15 29CM 21315226177103299 '화이트 LG')
    if any('-' in t for t in got):
        split = _tokens(re.sub(r'(?<=[a-z가-힣])-(?=[a-z0-9가-힣])', ' ', str(actual or ''), flags=re.IGNORECASE))
        if split != got and sorted(split) == sorted(want):
            return True
    # 상세가 '글자(숫자)' 한 덩어리('XS(085)')뿐이고 주문은 '색 + 글자/숫자'('레드 XS/85') — 글자가 같고 주문 숫자가 괄호 숫자와 같으면 같다
    # 색은 지정 상품 주소가 정한다(실기 2026-11-16 롯데온 21315226497583299 휠라 RED 상품에서 XS(085) 맞게 샀는데 불일치로 멈춤)
    if len(got) == 1:
        m = re.fullmatch(r'(\d?x{0,3}[sml])\((\d{2,3})\)', got[0])
        if m and m.group(1) in want:
            rest = [t for t in want if t != m.group(1)]
            nums = [t for t in rest if re.search(r'\d', t)]
            if all(t.lstrip('0') == m.group(2).lstrip('0') for t in nums):
                return True
    # 주문 옵션이 사이즈 숫자뿐('095+095')이고 상세는 거기에 색 낱말만 더 붙은 꼴('DARKGREEN · 095+095') — 색은 지정 상품이 정한다
    # (실기 2026-11-25 무신사 20261125102877675:001 맞게 샀는데 불일치로 멈춤)
    if want and all(re.fullmatch(r'[\d+/]+', t) for t in want):
        extra = [t for t in got if t not in want]
        if extra and all(re.fullmatch(r'[a-z가-힣]+', t) for t in extra) and sorted(t for t in got if t in want) == sorted(want):
            return True
    # 라코스테: 주문 'XFJ/크림 화이트 5' ↔ 상세 'XFJ(크림) / 005(105)' — 색 코드(영문 3자)가 같고 한 자리 사이즈가 '00N(…)' 이면 같다
    # (실기 2026-11-16 롯데온 21315226568623299 맞게 샀는데 불일치로 멈춤)
    codes_w = {t for t in want if re.fullmatch(r'[a-z]{3}', t)}
    codes_g = {m.group(1) for t in got for m in [re.match(r'([a-z]{3})\(', t)] if m}
    one_w = [t for t in want if re.fullmatch(r'\d', t)]
    lac_g = [m.group(1) for t in got for m in [re.fullmatch(r'0*(\d)\(\d{2,3}\)', t)] if m]
    if codes_w and codes_w == codes_g and len(one_w) == 1 and lac_g == one_w:
        return True
    # 상세가 사이즈 하나('2')뿐이고 주문은 '색 + 그 사이즈'('화이트 2') — 색 선택지가 없는 단일 색 상품이다(지정 상품 주소에서 산 것)
    # (실기 2026-11-15 무신사 21315226170523299)
    # 주문 'ONE FREE' 는 낱말이 둘 다 'free' 가 되어 나머지가 비었다 — IndexError 로 검증이 죽었다(실기 2026-11-16 754378461691916)
    rest_one = [t for t in want if t != got[0]] if len(got) == 1 else []
    if len(got) == 1 and len(want) == 2 and got[0] in want and (not rest_one or not re.search(r'\d', rest_one[0])):
        return True
    # 색 이름 띄어쓰기만 다른 경우('다크그레이 L' ↔ '플랫 다크 그레이 / … [SIZE]L') — 사이즈 낱말은 똑같이 있고
    # 주문의 나머지 낱말이 띄어쓰기를 뺀 상세 글자 안에 그대로 있으면 같다(실기 2026-11-14 29CM 21315225880503299)
    raw_want = [t for t in re.split(r'\s+', wanted.casefold()) if t]
    size_want = [t for t in raw_want if _SIZE_ONLY.fullmatch(t)]
    rest_want = [t for t in raw_want if not _SIZE_ONLY.fullmatch(t)]
    compact = re.sub(r'\s+', '', str(actual or '').casefold())
    if size_want and rest_want and all(t in got for t in size_want) and all(len(t) >= 2 and t in compact for t in rest_want):
        return True
    # 원사이즈(FREE) 상품은 상세에 색상만 나온다 — 주문에만 있는 낱말이 FREE 뿐이면 같다(실기 2026-11-03 4121 '화이트 FREE' ↔ '화이트')
    if got and set(got) <= set(want) and set(want) - set(got) <= {'free', 'f', 'one', 'onesize', '프리', 'fr'}:
        return True
    # 주문엔 색만 있고('그레이') 상세엔 원사이즈(FREE)만 보이는 단일 옵션 상품 — 색은 상품 자체가 정한다(지정 상품 주소에서 산 것)
    # (실기 2026-11-13 무신사 21315225464193299 '그레이' ↔ 'FREE')
    if got and set(got) <= {'free', 'f', 'one', 'onesize', '프리', 'fr'} and want and not any(
        re.search(r'\d', t) or _SIZE_ONLY.fullmatch(t) for t in want
    ):
        return True
    # 상세가 '블랙(001) / 3XL' 처럼 색 뒤에 색번호를 붙이면 괄호 앞만 본다(실기 2026-11-10 21315224120343299)
    base = [_KO_COLOR.get(t.split('(')[0], t.split('(')[0]) if '(' in t else t for t in got]
    if base != got and base and sorted(base) == sorted(want):
        return True
    # 주문이 'EU 화이트 EU 43 · KR 275' 처럼 나라별 사이즈를 같이 적으면 색 + KR 사이즈만 본다 — 상세는 '화이트(104) / 275'
    # (실기 2026-11-13 롯데온 21315225236663299 맞게 샀는데 검사 불일치로 멈춤)
    if 'kr' in want and want.index('kr') + 1 < len(want):
        kr_size = want[want.index('kr') + 1]
        keep = [t for t in want if t not in ('eu', 'kr', 'us', 'uk') and not re.fullmatch(r'\d+(?:\.\d+)?', t)] + [kr_size]
        if base and sorted(base) == sorted(keep):
            return True
        # 한국 치수가 같고(앞 0 무시 — '95' ↔ '095') 상세의 색 이름이 주문과 다른 '아는 색'이 아니면 같은 옵션이다.
        # 소싱처 고유 색 이름('PINE')은 글자로 못 맞춘다 — 구매 단계가 그 상품의 선택지에서 고른 것이다
        # (실기 2026-11-13 29CM 21315225592033299 '그린 M · KR 95' ↔ 'PINE [사이즈]095')
        nums = [t for t in got if re.fullmatch(r'\d{2,3}', t)]
        # 크록스 'M7W9(260mm)' 처럼 사이즈 코드 괄호 안에 한국 치수가 있으면 그 숫자를 쓴다
        # (실기 2026-11-15 롯데온 21315226262783299 'KR 260' ↔ '멀티 / M7W9(260mm)')
        if not nums:
            nums = [m for t in got for m in re.findall(r'^[a-z0-9]+\((\d{3})\)$', t)]
        if len(nums) == 1 and nums[0].lstrip('0') == kr_size.lstrip('0'):
            known = set(_KO_COLOR.values())
            want_colors = {t for t in want if t in known}
            got_colors = {t for t in got if t in known}
            if not (want_colors and got_colors and not (want_colors & got_colors)):
                return True
    # 상세가 'BLK0_BLACK:100' 처럼 색코드_색이름이면 밑줄 뒤 색이름만 본다(실기 2026-11-10 21315224160433299
    # '블랙 100' ↔ 'BLK0_BLACK:100'). 앞쪽이 숫자 섞인 코드일 때만 — 'CHALK_BLACK' 같은 색 이름은 그대로 둔다
    coded = [re.sub(r'^[a-z]{2,4}\d{1,2}_(?=[a-z])', '', t) for t in got]
    if coded != got and sorted(coded) == sorted(want):
        return True
    # 주문 옵션에만 붙은 품번('NE3BR61')은 값이 아니다 — 빼고 다시 본다(실기 2026-11-10 752308665073673
    # '다크네이비 FREE NE3BR61' ↔ '다크네이비')
    codes = {t for t in want if re.fullmatch(r'(?=.*\d)(?=.*[a-z])[a-z0-9]{6,}', t)}
    if codes and got and set(got) <= set(want) - codes and (set(want) - codes) - set(got) <= {'free', 'f', 'one', 'onesize', '프리', 'fr'}:
        return True
    # 반대로 주문엔 색만 있고 상세엔 원사이즈(FREE)가 붙은 경우도 같다(실기 2026-11-10 3482044576 '블루' ↔ '블루 · FREE')
    if want and set(want) <= set(got) and set(got) - set(want) <= {'free', 'f', 'one', 'onesize', '프리', 'fr'}:
        return True
    # 주문 옵션이 숫자 섞인 사이즈 코드 하나('J1'·'C12')뿐이면 상세에 색과 함께 그 코드가 있으면 같다
    # (실기 2026-11-07 무신사 키즈 'J1' ↔ 'CHALK_BLACK(Z0WX) · J1', 'C12' ↔ 'MULTI(Z90H) · C12')
    if len(want) == 1 and re.search(r'\d', want[0]) and re.fullmatch(r'[a-z]{0,2}\d{1,3}', want[0]) and want[0] in got:
        return True
    # 주문 옵션이 숫자 사이즈(+FREE)뿐이면 색상 정보가 없다 — 상세에 그 숫자 사이즈가 있으면 같다
    # (실기 2026-11-05 무신사 4295 '260MM FREE' ↔ 'BLACK · 260MM', 롯데온 4250 '260MM FREE' ↔ '260MM(L)')
    nums = lambda s: set(re.findall(r'(?<!\d)(\d{2,3})(?=\s*(?:mm)?(?:\(|\b|$))', str(s or '').casefold()))
    loose = {'free', 'f', 'one', 'onesize', '프리', 'fr'}
    if nums(wanted) and all(re.fullmatch(r'\d{2,3}(?:mm)?', t) or t in loose for t in want) and nums(wanted) <= nums(actual):
        return True
    # 'BLK(BLACK)'·'095(L)' 처럼 괄호 앞뒤 둘 다 같은 값이다 — 상세가 'BLACK · 095' 로 괄호 안쪽만 보여도 같다
    # (실기 2026-11-09 무신사 4696 'BLK(BLACK) 095(L) NJ3NR86A' ↔ 'BLACK · 095' 를 다르다고 막았다)
    want_set = set(want) | {t.split('(')[0] for t in want if '(' in t}
    want_set |= {t.split('(', 1)[1].rstrip(')') for t in want if '(' in t}
    if got and all(t in want_set for t in got) and any(_SIZE_ONLY.fullmatch(t) for t in got):
        return True
    # 상세가 '95(M)'·'105(XL)' 처럼 숫자 사이즈 괄호 안에 글자 사이즈를 쓰면 둘 다 같은 값이다 — 펼쳐서 본다
    # (실기 2026-11-12 롯데온 21315225093923299 '화이트 M' ↔ '화이트 / 95(M)', 21315225097553299 '블랙 XL · KR 105' ↔ '105(XL)')
    wide: list[str] = []
    for t in got:
        m = re.fullmatch(r'(\d{2,3})\(([a-z0-9]+)\)', t)
        # 숫자 쪽은 주문에 없어도 된다 — 괄호 안 글자 사이즈가 주문 사이즈와 같으면 같은 칸이다
        wide += ([m.group(1)] if m and m.group(1) in want else []) + [m.group(2)] if m else [_KO_COLOR.get(t, t)]
    if wide != got and all(t in want_set or t in want for t in wide) and any(_SIZE_ONLY.fullmatch(t) for t in wide):
        return True
    # 색상이 상품에 묶인 사이트는 주문 상세에 사이즈만 보인다 — 사이즈뿐인 값은 주문 옵션 안에 그 사이즈가 있으면 같다.
    # 색상이 적혀 있는 값은 그대로 전체가 같아야 한다.
    if option_key(wanted) and option_key(wanted) == option_key(actual):
        return True
    # 반대로 주문 옵션이 사이즈뿐이면('L') 상세의 '01블랙+워시드브라운 · L' 안에 그 사이즈가 있으면 같다(실기 2026-11-03 무신사 4063)
    size, other = str(actual or '').strip(), wanted
    if not _SIZE_ONLY.fullmatch(size):
        size, other = str(wanted or '').strip(), actual
        if not _SIZE_ONLY.fullmatch(size):
            return False
    size = size.casefold()
    # '090(M)' 처럼 숫자 사이즈에 괄호 표기가 붙은 주문 옵션도 같은 사이즈다(실기 2026-11-03 무신사 4061)
    return any(
        tok == size or tok.startswith(size + '(')
        for tok in re.split(r'[\s/:,·]+', str(other or '').casefold())
    )


# 색 이름·색코드 → 한 가지 영어 색(교차 비교 색 대조용)
_EN_COLORS = (
    'black', 'white', 'blue', 'navy', 'grey', 'beige', 'ivory', 'red', 'green', 'pink', 'brown',
    'khaki', 'cream', 'charcoal', 'purple', 'yellow', 'orange', 'mint', 'silver', 'gold', 'sand',
    'olive', 'lime', 'lilac', 'lavender', 'coral', 'burgundy', 'wine', 'camel', 'mustard', 'teal',
    'turquoise', 'aqua', 'indigo', 'denim', 'peach', 'salmon', 'lemon', 'maroon', 'violet',
)
_COLOR_CODES = {
    'blk': 'black', 'wht': 'white', 'blu': 'blue', 'nvy': 'navy', 'gry': 'grey', 'gra': 'grey',
    'beg': 'beige', 'bge': 'beige', 'red': 'red', 'grn': 'green', 'pnk': 'pink', 'brn': 'brown',
    'khk': 'khaki', 'crm': 'cream', 'cre': 'cream', 'ivr': 'ivory', 'ivo': 'ivory', 'pur': 'purple',
    'ylw': 'yellow', 'org': 'orange', 'slv': 'silver',
}


def colors_in(text: object) -> set[str]:
    """글 속 색(한글 색 이름·영어 색·'BLU0'·'WHT0_WHITE' 같은 색코드)을 영어 색 집합으로."""
    # '화이트라벨'(노스페이스 라인 이름)은 색이 아니다
    t = re.sub(r'화이트\s*라벨|white\s*label', ' ', str(text or '').casefold()).replace('gray', 'grey')
    # 마린 블루는 네이비를 달리 부르는 이름이다 — 무신사 상품이 '네이비' 하나뿐인데 주문이 '마린 블루'로 와 막혔다(실기 2026-11-25 21315230657793299)
    t = re.sub(r'마린\s*블루|marine\s*blue', ' 네이비 ', t)
    # 블랙 페퍼콘스(Black Peppercorn)는 언더아머의 짙은 갈색 이름이다 — 블랙이 아니라 브라운이다
    # (실기 2026-12-08 29CM 언더아머 크로스백 로우 21315235910273299: 색 칸이 'Brown' 하나뿐인 상품에 '블랙 페퍼콘스 MD' 주문이 색 불일치로 세 계정 모두 불가)
    t = re.sub(r'블랙\s*페퍼콘스?|black\s*peppercorns?', ' 브라운 ', t)
    # 샌드스톤(Sandstone, 크록스 색코드 0LH)은 황갈색 계열 이름이다 — 판매처마다 샌드·베이지·브라운으로 적는다
    # (실기 2026-12-14 21315238610113299: 품번 211380-0LH 주문 '샌드스톤'을 롯데백화점 '브라운' 상품에서 담았는데
    # '샌드'로만 읽어 색 불일치로 결제를 막았다)
    t = re.sub(r'샌드\s*스톤|sand\s*stone', ' 샌드 베이지 브라운 ', t)
    out = {c for ko, c in _KO_COLOR.items() if ko in t and c in _EN_COLORS}
    out |= {c for c in _EN_COLORS if re.search(r'(?<![a-z])' + c + r'(?![a-z])', t)}
    out |= {_COLOR_CODES[m] for m in re.findall(r'(?<![a-z])([a-z]{3})\d(?![a-z0-9])', t) if m in _COLOR_CODES}
    return out


def _mint_as_green(want: set[str], got: set[str]) -> bool:
    """주문이 '민트' 인데 상품 쪽 색 이름이 'Green' 뿐이면 같은 색의 다른 이름으로 본다(한 방향만).

    실기 2026-12-15 29CM 언더아머 쇼츠 21315238978413299: 마켓 주문 '민트색 LG' 인데 29CM 상품은 대표 사진이 민트색이고
    색 칸·선택지가 'Green-LG' 하나의 색뿐이라 세 계정 모두 색 불일치로 멈췄다. 그린 주문에 민트 상품은 되지 않는다.
    """
    return want == {'mint'} and got == {'green'}


def cross_color_conflict(order_text: object, other_text: object) -> tuple[set[str], set[str]] | None:
    """주문 상품의 색과 다른 사이트에서 찾은 상품의 색이 둘 다 있고 하나도 안 겹치면 (주문 색, 찾은 색). 아니면 None.

    실기 2026-11-10 3482152956: 무신사 블루(UR221CRS63 BLU0) 품절 → 29CM 에서 같은 품번 화이트 상품을 샀다.
    주문 옵션이 사이즈 '100' 뿐이라 색을 아무도 대조하지 않았다.
    """
    want, got = colors_in(order_text), colors_in(other_text)
    if want and got and not (want & got):
        if _mint_as_green(want, got):
            return None
        return want, got
    return None



def option_color_filter(wanted: object, options: list[str], picked: list[str]) -> list[str]:
    """주문 옵션에 색이 있으면 고른 후보도 그 색이어야 한다. 아니면 그 후보를 버린다(없는 옵션으로 본다).

    - 고른 후보에 다른 색만 있으면 버린다('BLACK' 주문에 'CRE(CREAM) ONE').
    - 고른 후보가 색 없이 사이즈뿐('ONE')인데 선택지 목록에 색이 보이고 주문 색이 하나도 없으면 버린다 —
      그 'ONE' 은 다른 색 밑의 사이즈 칸이다. 목록에 색이 전혀 없는 상품(색이 하나뿐)은 사이즈만 맞으면 통과한다.
    실기 2026-11-23 6276: AI 가 'BLACK ONE' 주문에 'ONE' 만 골라 'CRE(CREAM)' 이 결제됐다.
    """
    want = colors_in(wanted)
    if not want:
        return picked
    listed: set[str] = set()
    for o in options:
        listed |= colors_in(o)
    keep: list[str] = []
    # 선택지 전체의 색이 'Green' 하나뿐이면 주문 '민트' 와 같은 색의 다른 이름이다(민트 선택지가 따로 있으면 해당 없음)
    single_green = _mint_as_green(want, listed)
    for c in picked:
        got = colors_in(c)
        if got:
            if got & want or (single_green and got == {'green'}):
                keep.append(c)
        elif not listed or (listed & want):
            keep.append(c)
    return keep
