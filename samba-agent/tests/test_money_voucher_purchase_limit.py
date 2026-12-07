import pytest

from samba_agent.ops import money_voucher_buy as buy
from samba_agent.ops import money_voucher_purchase_limit as limit
from samba_agent.ops.money_voucher_purchase_limit import is_purchase_limit_dialog


@pytest.mark.parametrize('message', [
    '상품권 구매 가능 수량을 초과했습니다.',
    '1인당 구매 한도를 초과하였습니다.',
    '최대 구매 수량을 초과하여 구매할 수 없습니다.',
    '다음 상품의 최대 구매수량을 이미 구매하셨으므로 더 이상 구매하실 수 없습니다. 7일 동안 최대 3개까지 구매가능합니다.',
])
def test_explicit_product_limit_dialog(message):
    assert is_purchase_limit_dialog(message, source='product_dialog')


def test_purchase_available_date_requires_verified_product_limit():
    alert = ('다음 상품의 최대 구매수량을 이미 구매하셨으므로 더 이상 구매하실 수 없습니다. '
             '30일 동안 최대 2개까지 구매가능합니다. 구매가능일 : 2026-12-31')
    assert hasattr(limit, 'purchase_available_date')
    assert limit.purchase_available_date(alert, source='product_dialog') == '2026-12-31'
    assert limit.purchase_available_date(alert, source='payment_popup') is None
    assert limit.purchase_available_date('카드 한도를 초과했습니다. 구매가능일 : 2026-12-31', source='product_dialog') is None
    assert limit.purchase_available_date(alert.replace('2026-12-31', '2026-02-31'), source='product_dialog') is None


@pytest.mark.parametrize('message,source', [
    ('결제 오류가 발생했습니다', 'product_dialog'),
    ('카드 구매 한도를 초과했습니다', 'product_dialog'),
    ('상품권 구매 한도를 초과했습니다', 'payment_popup'),
    ('구매일로부터 30일간 1인당 최대 2개 구매 가능', 'product_dialog'),
    ('결제 한도를 초과했습니다', 'product_dialog'),
    ('구매할 수 없습니다', 'product_dialog'),
])
def test_not_a_product_limit(message, source):
    assert not is_purchase_limit_dialog(message, source=source)


def test_bridge_json_retains_product_dialog_for_classification():
    message = '최대 구매수량을 이미 구매하셨으므로 더 이상 구매하실 수 없습니다.'
    parsed = buy._json(f'page dialog: "{message}"\n{{"ok": false}}')
    assert parsed['ok'] is False
    assert parsed['_page_dialogs'] == [message]
    assert is_purchase_limit_dialog(parsed['_page_dialogs'][0], source='product_dialog')


def test_bridge_json_without_dialog_is_unchanged():
    assert buy._json('{"ok": true}') == {'ok': True}


def test_checkout_stops_on_confirmed_product_limit(tmp_path, monkeypatch):
    runner = buy.Runner(None, 'pay', 'link', 1, buy.Notifier(False, None), tmp_path / 'state', {})
    calls = []
    def fake_js(code):
        calls.append(code)
        return {'ok': True, 'tab': 't1', '_page_dialogs': [
            '최대 구매수량을 이미 구매하셨으므로 더 이상 구매하실 수 없습니다. 구매가능일 : 2026-12-31'
        ]}
    monkeypatch.setattr(runner, 'js', fake_js)
    with pytest.raises(buy.Abort, match='상품 구매 수량 한도'):
        runner.open_checkout()
    assert runner.summary['product_purchase_limit'] is True
    assert runner.summary['product_limit_available_on'] == '2026-12-31'
    assert len(calls) == 1


def test_checkout_recognizes_site_modal_limit(tmp_path, monkeypatch):
    runner = buy.Runner(None, 'pay', 'link', 1, buy.Notifier(False, None), tmp_path / 'state', {})
    monkeypatch.setattr(runner, 'js', lambda code: {
        'ok': False, 'tab': 't1', 'why': '주문서 미진입',
        'product_dialog': '최대 구매수량을 이미 구매하셨으므로 더 이상 구매하실 수 없습니다.',
    })
    with pytest.raises(buy.Abort, match='상품 구매 수량 한도'):
        runner.open_checkout()
    assert runner.summary['product_purchase_limit'] is True


def test_unrecognized_product_modal_is_not_treated_as_limit(tmp_path, monkeypatch):
    runner = buy.Runner(None, 'pay', 'link', 1, buy.Notifier(False, None), tmp_path / 'state', {})
    monkeypatch.setattr(runner, 'js', lambda code: {
        'ok': False, 'tab': 't1', 'why': '주문서 미진입', 'product_dialog': '옵션을 선택해주세요.',
    })
    with pytest.raises(buy.Abort):
        runner.open_checkout()
    assert runner.summary['product_dialog'] == '옵션을 선택해주세요.'
    assert 'product_purchase_limit' not in runner.summary


def test_checkout_does_not_tag_card_failure_as_product_limit(tmp_path, monkeypatch):
    runner = buy.Runner(None, 'pay', 'link', 1, buy.Notifier(False, None), tmp_path / 'state', {})
    monkeypatch.setattr(runner, 'js', lambda code: {
        'ok': False, 'tab': 't1', 'why': '승인 거절',
        '_page_dialogs': ['카드 구매 한도를 초과했습니다'],
    })
    with pytest.raises(buy.Abort):
        runner.open_checkout()
    assert 'product_purchase_limit' not in runner.summary


def test_order_form_validates_selected_denomination():
    form = buy.parse_order_form(
        'https://www.musinsa.com/order/order-form',
        'button "500,000원 결제하기"',
        '무신사머니 50만원 상품권 500,000원',
        product_name='무신사머니 50만원 상품권', amount_krw=500_000,
    )
    assert buy.check_order_form(form, need_card=False, amount_krw=500_000) == []
    assert buy.check_order_form(form, need_card=False, amount_krw=70_000)


def test_runner_open_uses_selected_product_and_buyer(tmp_path, monkeypatch):
    runner = buy.Runner(
        None, 'checkout', 'link', 1, buy.Notifier(False, None), tmp_path / 'state', {},
        product_name='무신사머니 50만원 상품권', product_url='https://www.musinsa.com/products/4762773',
        profile='buyer-b', amount_krw=500_000,
    )
    scripts = []
    def fake_js(code):
        scripts.append(code)
        if len(scripts) == 1:
            return {'ok': True, 'tab': 't1'}
        return {
            'ok': True, 'url': 'https://www.musinsa.com/order/order-form',
            'tree': '[1] button "500,000원 결제하기"\n[2] radio "카드 결제"\n[6] radio value="on"\n'
                    '[3] textbox "카드를 선택해주세요." value="롯데카드"\n'
                    '[4] textbox value="일시불"\n[5] radio "링크로 보내기"\n[7] radio value="on"',
            'text': '무신사머니 50만원 상품권 500,000원',
        }
    monkeypatch.setattr(runner, 'js', fake_js)
    runner.open_checkout()
    assert '4762773' in scripts[0] and 'buyer-b' in scripts[0]


def test_checkout_recheck_uses_chosen_product():
    tree = '[1] button "500,000원 결제하기"\n[2] radio "카드 결제"\n[3] radio value="on"\n' \
           '[4] textbox "카드를 선택해주세요." value="롯데카드"\n[5] textbox value="일시불"\n' \
           '[6] radio "링크로 보내기"\n[7] radio value="on"'
    text = '무신사머니 50만원 상품권 500,000원'
    url = 'https://www.musinsa.com/order/order-form'
    form = buy.parse_order_form(url, tree, text, product_name='무신사머니 50만원 상품권', amount_krw=500_000)
    snap = {'ok': True, 'tab': 't1', 'url': url, 'tree': tree, 'text': text, 'popups': []}
    assert buy.same_checkout_problems(form, 't1', snap, product_name='무신사머니 50만원 상품권', amount_krw=500_000) == []


def test_selected_product_must_be_known_and_have_buyer():
    assert buy.selected_product(500_000, 'edelvise06') == (
        '무신사머니 50만원 상품권', 'https://www.musinsa.com/products/4762773',
    )
    with pytest.raises(ValueError):
        buy.selected_product(55_000, 'edelvise06')
    with pytest.raises(ValueError):
        buy.selected_product(500_000, '')


def test_live_different_amount_requires_attempt_ledger(capsys):
    assert buy.main(['--stage', 'pay', '--amount', '500000', '--buyer', 'edelvise06']) == 2
    assert '시도 장부' in capsys.readouterr().out


def test_run_pay_passes_attempt_buyer_and_amount(monkeypatch):
    from samba_agent.ops import money_topup_fill as fill
    captured = []
    def fake_main(argv):
        captured.extend(argv)
        print('{"result": "안됨"}')
        return 1
    monkeypatch.setattr(buy, 'main', fake_main)
    fill.run_pay(False, 'link', slack=False, attempt={
        'attempt_id': 'test', 'account': 'edelvise06', 'slot': 'test',
        'amount': 500_000, 'buyer': 'buyer-b',
    })
    assert captured[captured.index('--amount') + 1] == '500000'
    assert captured[captured.index('--buyer') + 1] == 'buyer-b'


def test_only_preapproval_product_limit_can_switch():
    from samba_agent.ops.money_topup_fill import product_limit_before_payment

    base = {'result': buy.R_ABORT, 'product_purchase_limit': True, 'last_step': 'checkout'}
    assert product_limit_before_payment(base)
    for changes in (
        {'last_step': 'approving'}, {'last_step': 'pay_click'},
        {'result': buy.R_UNKNOWN}, {'product_purchase_limit': False},
        {'order_no': '202612011659050003'},
    ):
        assert not product_limit_before_payment({**base, **changes})
