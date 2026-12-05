"""완료 화면 위에 광고 덮개(OVERLAY) 줄이 먼저 나와도 'URL:' 줄의 주문번호를 쓴다(실기 2026-12-05 KT알파 20261205103593000:001).

get_page 첫 줄이 'OVERLAY: "주문완료 … 래플 무신사 드롭" is covering the page' 였고 URL 은 둘째 줄
(…/order/result/202612051909350004)이었다. 첫 줄만 보던 탓에 화면 글자 속 다른 '주문번호'(2026120216262411)를 기입했다.
"""

from samba_agent.agents.payer import _source_order_no

PAGE = (
    'OVERLAY: "주문완료 이번 주문으로 최대 43,170원 혜택 반다이 건담 래플 무신사 드롭" is covering the page - no close button found\n'
    'URL: https://www.musinsa.com/order/result/202612051909350004\n'
    'TITLE: 주문 완료 | 무신사\n'
    'PAGE TEXT:\n'
    '래플 응모 주문번호 2026120216262411 확인하기'
)


def test_overlay_first_line_still_reads_result_url():
    assert _source_order_no(PAGE) == '202612051909350004'


def test_plain_first_line_url_unchanged():
    page = (
        'URL: https://www.musinsa.com/order/result/202609241804480002\nPAGE TEXT:\n주문번호 999999'
    )
    assert _source_order_no(page) == '202609241804480002'


def test_url_in_page_text_body_is_not_used_as_result_url():
    """본문 글자 속 링크(…order/result/…)는 완료 화면 주소가 아니다 — 'URL:' 줄만 본다."""
    page = 'URL: https://www.musinsa.com/mypage\nPAGE TEXT:\n주문번호 ORD123456 href=/order/result/111111111111'
    assert _source_order_no(page) == 'ORD123456'
