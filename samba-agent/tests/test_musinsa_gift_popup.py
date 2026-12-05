"""전체 요소 목록에서 빠진 사은품 안내 버튼을 찾아 주문서까지 읽는다."""
import json
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / 'site-scripts/musinsa_product_snapshot.js'
MOCK = r'''
const fs=require('fs'),code=fs.readFileSync(0,'utf8'),offer=process.argv[1]==='offer';
let stage='product',clicks=[];
const product='[1] button "구매하기"\nPAGE TEXT: 언더아머 Black-XL 총 1개 31,200원 장바구니 구매하기';
const order='PAGE TEXT: 주문 상품 1개 언더아머 티셔츠 Ultimate Black Red · XL / 1개 31,200원 결제 수단 무신사머니 총 결제 금액 31,200원';
const page={
 url:async()=>stage==='order'?'https://www.musinsa.com/order/order-form':'https://www.musinsa.com/products/6790724',
 title:async()=>'언더아머 티셔츠 | 무신사',waitFor:async()=>{},
 get:async()=>({tree:stage==='order'?order:product}),
 find:async(q)=>q==='바로 구매하기'&&stage==='offer'?'[900] button "바로 구매하기"':'',
 click:async(id)=>{clicks.push(id);if(id===1)stage=offer?'offer':'order';else if(id===900&&stage==='offer')stage='order';else throw Error('unexpected click');},
 clickText:async()=>{throw Error('unexpected text click');}
};
const F=Object.getPrototypeOf(async function(){}).constructor;
new F('page','tabs','sleep','args',code)(page,{},async()=>{},{sku:'6790724',size:'Ultimate Black Red XL',qty:1})
 .then(result=>console.log(JSON.stringify({result,clicks}))).catch(e=>{console.error(e);process.exit(1)});
'''


@pytest.mark.parametrize('mode,clicks', [('offer', [1, 900]), ('normal', [1])])
def test_popup_button_outside_global_element_limit(mode, clicks):
    result = subprocess.run(['node', '-e', MOCK, mode], input=SCRIPT.read_text(encoding='utf-8'),
                            text=True, encoding='utf-8', capture_output=True, check=True)
    out = json.loads(result.stdout)
    assert out['clicks'] == clicks
    assert out['result']['selected'] == 'Ultimate Black Red · XL'
    assert out['result']['cost'] == 31200
    assert out['result']['qty'] == 1
