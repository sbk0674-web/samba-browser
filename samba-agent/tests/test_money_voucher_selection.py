from samba_agent.ops.money_voucher_selection import choose_voucher, product_for


def test_target_and_amount_priority():
    assert choose_voucher(
        balances={'first': 1_610_000, 'second': 0},
        targets=['first', 'second'], buyers=['a', 'b'], exhausted=set(),
    ) == ('second', 'a', 500_000)


def test_target_is_skipped_if_next_voucher_exceeds_room():
    assert choose_voucher(
        balances={'first': 1_510_000, 'second': 0}, targets=['first', 'second'],
        buyers=['a'], exhausted=set(),
    ) == ('second', 'a', 500_000)


def test_smaller_voucher_is_used_only_after_higher_voucher_reaches_limit():
    assert choose_voucher(
        balances={'first': 1_510_000}, targets=['first'], buyers=['a'],
        exhausted={('a', 500_000)},
    ) == ('first', 'a', 300_000)


def test_blocked_50_moves_to_lower_denomination_on_same_buyer():
    assert choose_voucher(
        balances={'first': 0}, targets=['first'], buyers=['a', 'b'],
        exhausted={('a', 500_000)},
    ) == ('first', 'a', 300_000)


def test_all_buyers_blocked_for_amount_moves_to_lower_amount():
    assert choose_voucher(
        balances={'first': 0}, targets=['first'], buyers=['a', 'b'],
        exhausted={('a', 500_000), ('b', 500_000)},
    ) == ('first', 'a', 300_000)


def test_switch_to_next_buyer_after_all_denominations_blocked():
    from samba_agent.ops.money_voucher_selection import DENOMINATIONS
    assert choose_voucher(
        balances={'first': 0}, targets=['first'], buyers=['a', 'b'],
        exhausted={('a', amount) for amount in DENOMINATIONS},
    ) == ('first', 'b', 500_000)


def test_no_overshoot_and_no_purchase_below_smallest_denomination():
    assert choose_voucher(
        balances={'first': 1_995_000}, targets=['first'], buyers=['a'], exhausted=set(),
    ) is None


def test_unknown_balance_never_skips_priority_account():
    assert choose_voucher(
        balances={'first': None, 'second': 0}, targets=['first', 'second'],
        buyers=['a'], exhausted=set(),
    ) is None


def test_selected_500000_voucher_uses_known_product():
    assert product_for(500_000) == ('무신사머니 50만원 상품권', 'https://www.musinsa.com/products/4762773')


def test_unknown_product_is_rejected():
    assert product_for(80_000) is None


def test_does_not_exceed_remaining_budget():
    assert choose_voucher(
        balances={'first': 0}, targets=['first'], buyers=['a'], exhausted=set(), max_amount=200_000,
    ) == ('first', 'a', 200_000)


def test_ars_trial_does_not_buy_below_requested_minimum():
    assert choose_voucher(
        balances={'first': 1_928_420}, targets=['first'], buyers=['a'], exhausted=set(), min_amount=100_000,
    ) is None
