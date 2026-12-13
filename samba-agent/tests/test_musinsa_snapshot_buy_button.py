import json
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / 'site-scripts/musinsa_product_snapshot.js'

# 요소 목록(get)은 상한에 잘려 '구매하기' 버튼이 없고 광고 링크만 있다. 진짜 버튼은 글자 검색(find)에만 나온다
MOCK = r'''
const fs=require('fs');const code=fs.readFileSync(0,'utf8');
let url='https://www.musinsa.com/products/1740936';const clicked=[],textClicks=[];
const BANNER='[57] clickable "롯데리아에서 무신사 무진장 팩 구매하기"';
const ORDER='PAGE TEXT: 주문 상품 1개 잔스포츠 백팩 ONESIZE / 1개 총 결제 금액 28,990원 결제 수단 무신사머니';
const page={url:async()=>url,title:async()=>'잔스포츠 백팩 | 무신사',waitFor:async()=>{},
 get:async({selector,interactive}={})=>({tree:selector==='body'?(url.includes('order-form')?ORDER:'PAGE TEXT: 상품'):(interactive&&!selector?BANNER:'')}),
 find:async q=>q==='구매하기'?BANNER+'\n[1837] button "타임특가 구매하기 4일 남음"':'',
 click:async id=>{clicked.push(id);if(id===1837)url='https://www.musinsa.com/order/order-form'},
 clickText:async t=>{textClicks.push(t)},scroll:async()=>{}};
const F=Object.getPrototypeOf(async function(){}).constructor;
new F('args','page','tabs','sleep',code)({sku:'1740936',size:'ONESIZE',qty:1},page,{},async()=>{})
 .then(result=>console.log(JSON.stringify({result,clicked,textClicks}))).catch(e=>{console.error(e);process.exit(1)});
'''


def test_buy_button_cut_from_listing_is_found_and_banner_is_never_clicked():
  if not shutil.which('node'):
    pytest.skip('Node.js required')
  code = SCRIPT.read_text(encoding='utf-8')
  assert len(code) <= 8000
  r = subprocess.run(
    ['node', '-e', MOCK], input=code, text=True, encoding='utf-8', capture_output=True, check=False
  )
  assert r.returncode == 0, r.stderr
  got = json.loads(r.stdout)
  assert got['clicked'] == [1837]
  assert got['textClicks'] == []
  assert got['result']['cost'] == 28990
  assert got['result']['options'] == ['ONESIZE']
