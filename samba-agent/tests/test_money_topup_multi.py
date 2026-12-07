from samba_agent.ops import money_topup_fill as fill
from samba_agent.ops import money_voucher_buy as buy
from samba_agent.ops import money_voucher_redeem as redeem


class Reg:
    buyer = 'edelvise06'
    amount = 70_000

    def __init__(self):
        self.bals = {'edelvise06': 1_000_000, 'cannonfort': 2_000_000}

    def balance(self, account):
        return self.bals[account]


class Ledger:
    def __init__(self):
        self.entries = []

    def begin(self, **kwargs):
        entry = {'attempt_id': str(len(self.entries) + 1), 'slot': 'test', **kwargs}
        self.entries.append(entry)
        return entry

    def update(self, attempt_id, **kwargs):
        next(e for e in self.entries if e['attempt_id'] == attempt_id).update(kwargs)


class Note:
    def post(self, text):
        return True


def test_limit_switches_without_treating_it_as_payment(tmp_path):
    reg, ledger = Reg(), Ledger()
    calls = []
    def pay(_force):
        calls.append((f.current_buyer, f.current_amount))
        if len(calls) == 1:
            return {'result': buy.R_ABORT, 'product_purchase_limit': True, 'last_step': 'checkout'}
        return {'result': buy.R_PAID, 'order_no': '202612011659050003'}
    def register(_reg, account, _order_no, **kwargs):
        before = reg.bals[account]
        reg.bals[account] += kwargs['amount']
        return redeem.RedeemResult(True, redeem.R_REDEEMED, 'ok', before=before,
                                   after=reg.bals[account], history_verified=True)
    f = fill.Filler(reg=reg, phone=None, notify=Note(), accounts=['edelvise06', 'cannonfort'],
                    max_count=1, pay=pay, live_balance=True, send_via='link', ledger=ledger,
                    buyers=['one'], redeem_link_fn=register, progress_path=None)
    result = f.run()
    assert calls == [('one', 500_000), ('one', 300_000)]
    assert reg.bals['edelvise06'] == 1_300_000
    assert ledger.entries[0]['state'] == fill.rec.A_NOT_PAID
    assert ledger.entries[1]['state'] == fill.rec.A_REDEEMED
    assert result['paid_amount'] == 300_000 and result['multi_buyer'] is True
    assert '70,000원' not in result['reason']


def test_general_card_error_does_not_switch_product(tmp_path):
    reg, ledger = Reg(), Ledger()
    calls = []
    def pay(_force):
        calls.append(1)
        return {'result': buy.R_NOT_PAID, 'reason': '카드 한도 초과'}
    f = fill.Filler(reg=reg, phone=None, notify=Note(), accounts=['edelvise06'],
                    max_count=2, pay=pay, live_balance=True, send_via='link', ledger=ledger,
                    buyers=['one'], progress_path=None)
    result = f.run()
    assert len(calls) == 1
    assert result['result'] == '중단'
    assert f.exhausted_products == set()


def test_small_remainder_is_filled_before_next_target():
    reg, ledger = Reg(), Ledger()
    reg.bals = {'edelvise06': 1_955_000, 'cannonfort': 1_990_000}
    calls = []

    def pay(_force):
        calls.append((f.current_buyer, f.current_amount))
        return {'result': buy.R_PAID, 'order_no': f'20261201165905000{len(calls)}'}

    def register(_reg, account, _order_no, **kwargs):
        before = reg.bals[account]
        reg.bals[account] += kwargs['amount']
        return redeem.RedeemResult(True, redeem.R_REDEEMED, 'ok', before=before,
                                   after=reg.bals[account], history_verified=True)

    f = fill.Filler(reg=reg, phone=None, notify=Note(), accounts=['edelvise06', 'cannonfort'],
                    max_count=3, pay=pay, live_balance=True, send_via='link', ledger=ledger,
                    buyers=['one'], redeem_link_fn=register, progress_path=None)
    result = f.run()
    assert calls == [('one', 30_000), ('one', 10_000), ('one', 10_000)]
    assert reg.bals == {'edelvise06': 1_995_000, 'cannonfort': 2_000_000}
    assert result['paid_amount'] == 50_000


def test_registered_buyers_are_loaded_in_order(tmp_path):
    import sqlite3
    db = tmp_path / 'data.db'
    with sqlite3.connect(db) as conn:
        conn.executescript('CREATE TABLE sites(id INTEGER, host TEXT); '
                           'CREATE TABLE accounts(id INTEGER, site_id INTEGER, label TEXT, deleted_at INTEGER); '
                           "INSERT INTO sites VALUES(1, 'musinsa.com'); "
                           "INSERT INTO accounts VALUES(1,1,'another',NULL), (2,1,'edelvise06',NULL), "
                           "(3,1,'deleted',5);")
    assert fill.registered_musinsa_buyers(db) == ['edelvise06', 'another']


def test_multi_buyer_requires_recovery_and_live_balance(capsys):
    assert fill.main(['--multi-buyer', '--max-count', '1']) == 2
    assert '복구' in capsys.readouterr().out
