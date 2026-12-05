import json
import subprocess
from pathlib import Path

import pytest

from samba_agent.agents.buyer import snapshot_problem, snapshot_sale_scheduled, snapshot_sold_out


def test_actual_snapshot_stops_before_any_click_when_product_sale_is_scheduled():
    code = (Path(__file__).parents[1] / 'site-scripts/musinsa_product_snapshot.js').read_text(
        encoding='utf-8'
    )
    assert len(code) <= 8000
    mock = r'''
const fs=require('fs');const code=fs.readFileSync(0,'utf8');
const url='https://www.musinsa.com/products/6685620';let clicks=0;
const page={url:async()=>url,title:async()=>'룰루레몬 팬츠 | 무신사',waitFor:async()=>{},
 get:async({selector}={})=>({tree:selector?'':'[1] button "12월 08일 (화) 11:00 판매예정"'}),
 click:async()=>{clicks++;throw Error('unexpected click')},clickText:async()=>{clicks++;throw Error('unexpected click')}};
const F=Object.getPrototypeOf(async function(){}).constructor;
new F('args','page','tabs','sleep',code)({sku:'6685620',size:'L'},page,{},async()=>{})
 .then(result=>console.log(JSON.stringify({result,clicks}))).catch(e=>{console.error(e);process.exit(1)});
'''
    r = subprocess.run(
        ['node', '-e', mock], input=code, text=True, encoding='utf-8', capture_output=True, check=False
    )
    assert r.returncode == 0, r.stderr
    got = json.loads(r.stdout)
    assert got['clicks'] == 0
    assert snapshot_sale_scheduled(got['result'])
    assert not snapshot_sold_out(got['result'])
    assert snapshot_problem('L')(got['result']) is None


@pytest.mark.parametrize(
    'overrides',
    [{'sale_scheduled': True}, {'sale_scheduled': '시작'}, {'cost': 5000}, {'options': ['L']}, {'selected': 'L'}],
)
def test_unproven_scheduled_sale_does_not_skip_validation(overrides):
    snap = {'sale_scheduled': '[1] button "12월 08일 (화) 11:00 판매예정"', 'options': [], **overrides}
    assert not snapshot_sale_scheduled(snap)
