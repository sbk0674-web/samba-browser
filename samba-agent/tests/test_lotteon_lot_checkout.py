"""우편번호 없는 지번 주문을 롯데온이 도로명으로 표시하는 경우. 주소와 이름은 시험용이다."""

from types import SimpleNamespace

import pytest

from samba_agent.agents.base import AgentFailure
from samba_agent.agents.buyer import BuyerAgent, _lotteon_lot_on_sheet, shipping_matches
from test_lotteon_set_shipping_renamed_district import run_script


LOT = '경기 예시시 다온구 가람동 123'
ROAD = '경기 예시시 다온구 새길12번길 7-3'
DETAIL = '가온관 가동501호'
ORDER = {'name': '테스트', 'address': LOT, 'address_detail': DETAIL, 'postal_code': ''}
PAIR = f'[12345] {LOT} 도로명 {ROAD}'
SAVED = {'ok': True, 'name': '테스트', 'zip': '12345', 'address': f'{ROAD} {DETAIL}'}


def checkout(address=SAVED['address'], name='테스트', zipcode='12345'):
    return f'PAGE TEXT:\n배송정보 받는 분 {name} 배송지 [{zipcode}] {address} 변경 휴대전화번호'


def test_lotteon_lot_checkout_through_buyer(monkeypatch):
    neighbor = f'[12345] {LOT}-1 도로명 경기 예시시 다온구 새길12번길 7-4'
    applied = run_script(ORDER, {LOT: [neighbor, PAIR]})['result']
    assert applied.get('address_pair') == PAIR
    assert not shipping_matches(ORDER, SAVED)
    buyer = object.__new__(BuyerAgent)
    buyer.spec = SimpleNamespace(name='buyer.lotteon')
    monkeypatch.setattr(buyer, '_pick_lotteon_slot', lambda: None)
    monkeypatch.setattr(buyer, '_fill_phone', lambda result: None)
    monkeypatch.setattr(buyer, 'note', lambda *args: None)
    monkeypatch.setattr(buyer, 'tool', lambda name, **kw: checkout() if name == 'get_page' else '')

    def script(name, args, *, goal, check):
        result = {'lotteon_set_shipping': applied, 'lotteon_save_edited': SAVED}[name]
        assert check(result) is None
        return result

    monkeypatch.setattr(buyer, 'script_json', script)
    buyer._apply_shipping(None, ORDER, 'profile')
    assert buyer._ship_resolved == SAVED['address']
    assert buyer._ship_key == '새길12번길7-3'
    assert not buyer._gift_quick_saved

    monkeypatch.setattr(buyer, 'tool', lambda *a, **kw: checkout(name='다른사람'))
    monkeypatch.setattr(buyer, 'script_json', lambda *a, **kw: SAVED)
    with pytest.raises(AgentFailure):
        buyer._save_edited_shipping(ORDER, {}, address_pair=PAIR)


def test_lotteon_lot_checkout_ambiguous_search_has_no_pair():
    second = f'[12345] {LOT} 다른건물 도로명 경기 예시시 다온구 새길12번길 7-4'
    applied = run_script(ORDER, {LOT: [PAIR, second]})['result']
    assert not applied.get('address_pair')


@pytest.mark.parametrize(('pair', 'address', 'name', 'zipcode'), [
    (PAIR.replace('가람동 123', '가람동 123-1'), SAVED['address'], '테스트', '12345'),
    (PAIR.replace('가람동 123', '가람동 123 -1'), SAVED['address'], '테스트', '12345'),
    (PAIR.replace('가람동 123', '가람동 1230'), SAVED['address'], '테스트', '12345'),
    (PAIR.replace('다온구', '다른구', 1), SAVED['address'], '테스트', '12345'),
    (PAIR, SAVED['address'].replace('다온구', '다른구'), '테스트', '12345'),
    (PAIR, SAVED['address'].replace('7-3', '7-30'), '테스트', '12345'),
    (PAIR, SAVED['address'].replace('새길', '옛길'), '테스트', '12345'),
    (PAIR, SAVED['address'].replace('가동', '나동'), '테스트', '12345'),
    (PAIR, SAVED['address'].replace('501호', '1501호'), '테스트', '12345'),
    (PAIR, ROAD, '테스트', '12345'),
    (PAIR, SAVED['address'], '다른사람', '12345'),
    (PAIR, SAVED['address'], '테스트', '12346'),
    ('', SAVED['address'], '테스트', '12345'),
])
def test_lotteon_lot_checkout_rejects_different_destination(pair, address, name, zipcode):
    saved = {**SAVED, 'address': address, 'zip': zipcode}
    assert not _lotteon_lot_on_sheet(ORDER, pair, saved, checkout(address, name, zipcode))


def test_lotteon_lot_checkout_checks_both_readbacks_and_only_one_delivery_section():
    assert _lotteon_lot_on_sheet(ORDER, PAIR, SAVED, checkout())
    assert not _lotteon_lot_on_sheet(ORDER, PAIR, SAVED, checkout(ROAD))
    assert not _lotteon_lot_on_sheet(ORDER, PAIR, {**SAVED, 'address': ROAD}, checkout())
    section = checkout().split('PAGE TEXT:\n')[1]
    assert not _lotteon_lot_on_sheet(ORDER, PAIR, SAVED, checkout() + '\n' + section)
    assert not _lotteon_lot_on_sheet(ORDER, PAIR, SAVED, checkout() + '\n배송정보 미입력')
    assert not _lotteon_lot_on_sheet(ORDER, PAIR, SAVED, section + '\nPAGE TEXT:\n')
    assert not _lotteon_lot_on_sheet(ORDER, PAIR, {**SAVED, 'ok': False}, checkout())
    assert not _lotteon_lot_on_sheet(ORDER, PAIR, {**SAVED, 'quick_gift': True}, checkout())
