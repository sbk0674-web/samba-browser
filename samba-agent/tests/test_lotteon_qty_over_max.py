import json
import subprocess
from pathlib import Path

import pytest

from samba_agent.agents.buyer import snapshot_problem, snapshot_qty_over_max

SCRIPT = Path(__file__).parents[1] / 'site-scripts/lotteon_product_snapshot.js'

# 롯데온 상품 페이지를 흉내 낸다 — 수량 칸이 '최대 3개' 이고 주문 수량 qty 만큼 사려 한다
MOCK = r'''
const fs=require('fs');const code=fs.readFileSync(0,'utf8');const qty=Number(process.argv[1]);
const url='https://www.lotteon.com/p/product/LE1220641768?mall_no=2';const clicks=[];
const tab={id:'t1',url,title:'노스페이스 : 롯데백화점',active:true,profile:'edelvise06'};
const page={url:async()=>url,title:async()=>'[노스페이스]남성 부베 팬츠 : 롯데백화점',waitFor:async()=>{},
 get:async({selector,query}={})=>{
  if(selector==='[role="combobox"]')return{tree:'[20] combobox "사이즈, 선택"'};
  if(selector==='[role="option"]')return{tree:'[21] option "080(M) 87,200"\n[22] option "085(L) 87,200"'};
  if(selector)return{tree:''};
  if(query==='님')return{tree:'[3] link "임성희님"'};
  if(query==='상품 수량')return{tree:'[30] button "수량 감소"\n[31] spinbutton "상품 수량, 최소 1개, 최대 3개" value="1"\n[32] button "수량 증가"'};
  if(query==='수량 증가')return{tree:'[32] button "수량 증가"'};
  return{tree:'INTERACTIVE ELEMENTS:\n[40] button "바로 구매하기"\nPAGE TEXT\n판매자 : 롯데백화점 배송비 무료'}},
 click:async(id)=>{clicks.push(id)},clickText:async()=>{}};
const tabs={open:async()=>{},list:async()=>[tab],switch:async()=>'ok:t1'};
const F=Object.getPrototypeOf(async function(){}).constructor;
new F('args','page','tabs','sleep',code)({sku:url,size:'080(M)',qty,profile:'edelvise06'},page,tabs,async()=>{})
 .then(result=>console.log(JSON.stringify({result,clicks}))).catch(e=>{console.error(e);process.exit(1)});
'''


def run_snapshot(qty: int) -> dict[str, object]:
    code = SCRIPT.read_text(encoding='utf-8')
    r = subprocess.run(
        ['node', '-e', MOCK, str(qty)],
        input=code,
        text=True,
        encoding='utf-8',
        capture_output=True,
        check=False,
    )
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def test_script_fits_app_save_limit():
    assert len(SCRIPT.read_text(encoding='utf-8')) <= 8000


def test_script_stops_before_buy_when_qty_exceeds_site_max():
    got = run_snapshot(4)
    snap = got['result']
    assert snap['note'] == 'qty over max: 3'
    assert snap['max_qty'] == 3
    # 수량 증가(32)·바로 구매하기(40) 를 누르지 않고 멈춘다 — 덮개에 막혀 75초를 넘기던 곳
    assert 32 not in got['clicks'] and 40 not in got['clicks']
    assert snapshot_qty_over_max(snap) == 3
    assert snapshot_problem('080(M)')(snap) is None


def test_script_still_raises_quantity_up_to_site_max():
    got = run_snapshot(3)
    assert got['result'].get('note') != 'qty over max: 3'
    assert got['clicks'].count(32) == 2 and 40 in got['clicks']


@pytest.mark.parametrize('note', [None, '', 'size not available', 'cost not read'])
def test_other_notes_are_not_qty_over_max(note):
    assert snapshot_qty_over_max({'note': note, 'max_qty': 3}) is None
