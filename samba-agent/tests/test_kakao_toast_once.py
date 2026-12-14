"""카카오페이 승인 PC 알림은 주문마다 처음 한 번만 띄운다(사용자 2026-12-14)."""

from datetime import UTC, datetime, timedelta

from samba_agent.agents.payer import kakao_toast_first_time

NOW = datetime(2026, 12, 14, 0, 0, tzinfo=UTC)


def test_처음엔_알리고_같은_주문은_다시_안_알린다(tmp_path):
    f = tmp_path / 'sent.json'
    assert kakao_toast_first_time('764476286418971', f, NOW) is True
    assert kakao_toast_first_time('764476286418971', f, NOW + timedelta(hours=1)) is False
    assert kakao_toast_first_time('764476286418971', f, NOW + timedelta(hours=5)) is False


def test_다른_주문은_따로_한_번씩_알린다(tmp_path):
    f = tmp_path / 'sent.json'
    assert kakao_toast_first_time('A1', f, NOW) is True
    assert kakao_toast_first_time('B2', f, NOW) is True
    assert kakao_toast_first_time('A1', f, NOW) is False


def test_파일이_깨져도_결제를_막지_않고_알린다(tmp_path):
    f = tmp_path / 'sent.json'
    f.write_text('{깨진', encoding='utf-8')
    assert kakao_toast_first_time('A1', f, NOW) is True
    assert kakao_toast_first_time('A1', f, NOW) is False


def test_오래된_기록은_지운다(tmp_path):
    f = tmp_path / 'sent.json'
    kakao_toast_first_time('OLD', f, NOW - timedelta(days=30))
    kakao_toast_first_time('NEW', f, NOW)
    assert 'OLD' not in f.read_text(encoding='utf-8')
