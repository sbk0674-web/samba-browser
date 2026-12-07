from samba_agent.ops import money_voucher_redeem as redeem


def test_registration_result_reports_the_purchased_amount():
    ok, reason = redeem.registration_result(
        {'clicked': True, 'history_verified': True}, 300_000, 800_000, amount=500_000,
    )
    assert ok and '500,000' in reason


def test_history_script_matches_chosen_amount_and_product():
    script = redeem.history_script(500_000)
    assert '무신사머니 50만원 상품권' in script
    assert '500,000원' in script
    assert '70,000원' not in script


def test_history_script_rejects_unknown_amount():
    import pytest

    with pytest.raises(ValueError):
        redeem.history_script(55_000)


def test_registrar_uses_chosen_buyer_and_amount(monkeypatch):
    reg = redeem.Registrar(None, buyer='buyer-b', amount=500_000)
    seen = []
    monkeypatch.setattr(reg, 'js', lambda script: seen.append(script) or {'ok': True, 'nos': []})
    assert reg.voucher_orders() == []
    assert 'buyer-b' in seen[-1]
    link = redeem.VoucherLink('https://www.musinsa.com/member/gate-payment/voucher/example')
    reg.submit_link(link, 'edelvise06')
    assert '무신사머니 50만원 상품권' in seen[-1]
    assert '500,000원' in seen[-1]
