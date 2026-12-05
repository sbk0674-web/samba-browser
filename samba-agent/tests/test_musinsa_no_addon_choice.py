"""옵션 없는 백팩에서 명시적으로 고른 '선택 안함'을 후보에서 지우지 않는다."""

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from samba_agent.agents.buyer import BuyerAgent
from samba_agent.agents.contracts import Assignment, OrderRef


@pytest.mark.parametrize('no_option,expected', [(True, True), (False, False)])
def test_snapshot_keeps_no_selection_only_when_appropriate(no_option, expected):
    code = (Path(__file__).parents[1] / 'site-scripts/musinsa_product_snapshot.js').read_text(
        encoding='utf-8'
    )
    line = next(l for l in code.splitlines() if l.startswith('op=op[0]?op:R.filter'))
    js = (
        'let R=[{name:"선택 안함"},{name:"PEARL RIBBON KEYRING"},{name:"BB KEYRING"}],op=[],NN='
        + str(no_option).lower()
        + ',w="";'
        + line
        + ';console.log(JSON.stringify(op))'
    )
    result = subprocess.run(
        ['node', '-e', js], capture_output=True, text=True, encoding='utf-8', check=False
    )
    assert result.returncode == 0
    assert ('선택 안함' in json.loads(result.stdout)) == expected


def test_buyer_does_not_ask_ai_to_pick_an_extra_when_snapshot_chose_none():
    class ChoiceSeen(Exception):
        pass

    buyer = object.__new__(BuyerAgent)
    buyer.spec = SimpleNamespace(name='buyer.musinsa')
    buyer._check_account = lambda *args: None
    seen = []

    def note(label, detail):
        if label == '옵션 선택':
            seen.append(detail)
            raise ChoiceSeen()

    buyer.note = note
    buyer.decide_once = lambda *args: pytest.fail(
        '선택 안함이 확정된 뒤 추가상품을 AI가 다시 고르면 안 됨'
    )
    a = Assignment(
        order=OrderRef(
            order_no='test', seller='mall', source='MUSINSA', sku='Daily backpack Check Brown'
        ),
        allowed_tools=(),
        rules='',
    )
    snap = {
        'cost': 60000,
        '_quoted': True,
        'methods': ['무신사머니'],
        'options': ['선택 안함', 'PEARL RIBBON KEYRING', 'BB KEYRING'],
        'chosen': '선택 안함',
    }
    with pytest.raises(ChoiceSeen):
        buyer._buy_here(a, ['account'], 'account', snap)
    assert seen and seen[0].startswith('선택 안함')
