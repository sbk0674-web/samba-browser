"""29CM 사이트 스크립트 시험 — 주문서 정돈의 결제 금액 읽기, 스냅샷의 숫자 붙은 글자 사이즈(2XL·3XL·2XS) 고르기.

실기 2026-11-30 21315232403843299(아디다스 자켓 '네이비색 A/2XL'):
- 선택지 XS·S·M·L·XL·2XL·3XL 에서 스크립트가 '2XL' 속 'XL' 도 사이즈로 세어 XL·2XL 둘 다 맞는다고 보고 못 골랐다.
- 다시 연 주문서는 스냅샷이 원가를 읽었는데 정돈 스크립트만 '총 결제금액 못 읽음'으로 9번 연속 실패했다(계정 3개 전부).
"""

import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).parents[1] / 'site-scripts'

_PREP_HEAD = r"""
const fs=require('fs'),assert=require('assert');
const AsyncFunction=Object.getPrototypeOf(async function(){}).constructor;
const run=new AsyncFunction('args','tabs','page','sleep',fs.readFileSync(process.argv[1],'utf8'));
const tabs={list:async()=>[{id:'t1',url:'https://www.29cm.co.kr/order/checkout',profile:'acc',active:true}],switch:async()=>{}};
"""


def _node(code: str, script: str) -> None:
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js required')
    result = subprocess.run(
        [node, '-e', code, str(SCRIPTS / script)], capture_output=True, text=True, encoding='utf-8'
    )
    assert result.returncode == 0, result.stderr


def test_prep_reads_final_total_label_and_uses_all_points():
    """금액 줄이 '최종 결제 금액'이어도 읽고(스냅샷과 같은 모양), 적립금 '모두 사용'을 눌러 줄어든 결제액을 돌려준다."""
    code = _PREP_HEAD + r"""
let used=false,clicked=[];
const tree=()=>'[56] button "모두 사용"\nPAGE TEXT: 보유 적립금 사용 모두 사용 사용 가능 12,700원 / 보유 12,700원 결제 금액 총 주문 금액 139,000원 '
  +(used?'ㄴ 보유 적립금 사용 -12,700원 최종 결제 금액 96,500원':'최종 결제 금액 109,200원');
const page={waitFor:async()=>true,get:async()=>({tree:tree()}),click:async id=>{clicked.push(id);used=true},url:async()=>'https://www.29cm.co.kr/order/checkout'};
(async()=>{const r=await run({profile:'acc'},tabs,page,async()=>{});
 assert.equal(r.ok,true,JSON.stringify(r));assert.deepEqual(clicked,[56]);
 assert.equal(r.total,96500);assert.equal(r.points_used,12700);assert.equal(r.points_balance,12700);
})().catch(e=>{console.error(e);process.exit(1)});
"""
    _node(code, 'cm29_order_prep.js')


def test_prep_still_reads_desktop_total_label():
    """지금 화면의 '총 결제금액 109,200원'(띄어쓰기 없음)도 그대로 읽는다 — 쿠폰·적립금 줄 읽기는 바뀌지 않는다."""
    code = _PREP_HEAD + r"""
const tree='[56] button "모두 사용"\nPAGE TEXT: 사용 가능 0원 / 보유 0원 결제 금액 총 주문 금액 139,000원 총 할인 금액 -29,800원 ㄴ 상품 쿠폰 -3,000원 ㄴ 장바구니 쿠폰 -1,000원 총 결제금액 109,200원';
const page={waitFor:async()=>true,get:async()=>({tree}),click:async()=>{throw new Error('누르면 안 된다')},url:async()=>'https://www.29cm.co.kr/order/checkout'};
(async()=>{const r=await run({profile:'acc'},tabs,page,async()=>{});
 assert.equal(r.ok,true,JSON.stringify(r));assert.equal(r.total,109200);
 assert.equal(r.coupon,3000);assert.equal(r.cart_coupon,1000);assert.equal(r.points_used,0);
})().catch(e=>{console.error(e);process.exit(1)});
"""
    _node(code, 'cm29_order_prep.js')


def test_prep_waits_for_late_total_before_giving_up():
    """금액 줄이 조금 늦게 채워져도(처음 몇 번은 숫자 없음) 다시 읽어 통과한다."""
    code = _PREP_HEAD + r"""
let n=0;
const page={waitFor:async()=>{throw new Error('timeout')},
 get:async()=>({tree:'PAGE TEXT: 결제 금액 총 주문 금액 139,000원 '+(++n>3?'총 결제금액 109,200원':'')}),
 click:async()=>{},url:async()=>'https://www.29cm.co.kr/order/checkout'};
(async()=>{const r=await run({profile:'acc'},tabs,page,async()=>{});
 assert.equal(r.ok,true,JSON.stringify(r));assert.equal(r.total,109200);assert.ok(n>3);
})().catch(e=>{console.error(e);process.exit(1)});
"""
    _node(code, 'cm29_order_prep.js')


def test_prep_waits_for_total_after_points_and_never_returns_points_only():
    """[2026-12-15 살로몬 XT 위스퍼] '모두 사용' 뒤 적립금 줄만 먼저 바뀌고 총액이 잠깐 비면, 총액이 다시 뜰 때까지 기다린다.
    끝내 안 뜨면 실패로 돌려준다 — 총액 없이 적립금만 돌려주면 하네스가 '포인트 전액 결제 5,450원'으로 오판했다."""
    code = _PREP_HEAD + r"""
let used=false,n=0;
const tree=()=>'[56] button "모두 사용"\nPAGE TEXT: 사용 가능 5,450원 / 보유 5,450원 결제 금액 총 주문 금액 230,000원 '
  +(!used?'최종 결제 금액 228,000원':(++n>3?'ㄴ 보유 적립금 사용 -5,450원 최종 결제 금액 222,550원':'ㄴ 보유 적립금 사용 -5,450원 최종 결제 금액 원'));
const page={waitFor:async()=>true,get:async()=>({tree:tree()}),click:async()=>{used=true},url:async()=>'https://www.29cm.co.kr/order/checkout'};
(async()=>{const r=await run({profile:'acc'},tabs,page,async()=>{});
 assert.equal(r.ok,true,JSON.stringify(r));assert.equal(r.total,222550);assert.equal(r.points_used,5450);
 // 총액이 끝내 안 뜨면 ok=false
 used=false;n=-1e9;
 const r2=await run({profile:'acc'},tabs,page,async()=>{});
 assert.equal(r2.ok,false,JSON.stringify(r2));assert.equal(r2.note,'적립금 사용 뒤 총 결제금액 못 읽음');
})().catch(e=>{console.error(e);process.exit(1)});
"""
    _node(code, 'cm29_order_prep.js')


def test_prep_unreadable_total_leaves_what_was_on_screen():
    """끝내 못 읽으면 화면에 보인 금액 줄 이름·주소·글자 수를 메모에 남긴다(개인정보 없음) — 원인을 바로 알 수 있게."""
    code = _PREP_HEAD + r"""
const page={waitFor:async()=>{throw new Error('timeout')},
 get:async()=>({tree:'PAGE TEXT: 홍길동 010-1234-5678 서울 어딘가 결제 금액 총 주문 금액 139,000원 결제하기'}),
 click:async()=>{},url:async()=>'https://www.29cm.co.kr/order/checkout?x=1'};
(async()=>{const r=await run({profile:'acc'},tabs,page,async()=>{});
 assert.equal(r.ok,false);assert.equal(r.total,null);
 assert.ok(r.note.startsWith('총 결제금액 못 읽음('),r.note);
 assert.ok(r.note.includes('/order/checkout'),r.note);assert.ok(r.note.includes('탭1'),r.note);
 assert.ok(r.note.includes('결제 금액|총 주문 금액 139,000원'),r.note);
 assert.ok(!/홍길동|010-1234|서울|어딘가/.test(r.note),r.note);assert.ok(r.note.length<=80,String(r.note.length));
})().catch(e=>{console.error(e);process.exit(1)});
"""
    _node(code, 'cm29_order_prep.js')


def test_snapshot_pick_keeps_digit_prefixed_letter_sizes_apart():
    """'A/2XL' 주문은 선택지 XL·2XL 중 2XL 하나로 고른다 — '2XL' 속 'XL' 을 따로 세지 않는다(2XS·3XL 도 같다)."""
    code = r"""
const fs=require('fs'),assert=require('assert');
const src=fs.readFileSync(process.argv[1],'utf8');
const line=h=>{const l=src.split('\n').find(x=>x.startsWith(h));assert.ok(l,h);return l};
const a=src.indexOf('function pick('),b=src.indexOf('const mk=');assert.ok(a>0&&b>a);
const {pick,lets}=new Function([line('const norm='),line('const LET='),line('const lets='),line('const CM='),line('const canon='),line('const CODE='),src.slice(a,b),'return {pick,lets}'].join('\n'))();
const O=n=>n.map((v,i)=>({id:i+1,v}));
const sizes=['XS','S','M','L','XL','2XL','3XL'];
const v=(o,w)=>(pick(O(o),w,o.length)||{}).v;
assert.equal(lets('네이비색 A/2XL'),'2XL');
assert.equal(lets('XL'),'XL');
assert.equal(v(sizes,'네이비색 A/2XL'),'2XL');
assert.equal(v(sizes,'블랙 A/3XL'),'3XL');
assert.equal(v(sizes,'네이비색 A/XL'),'XL');
assert.equal(v(sizes,'2XL'),'2XL');
assert.equal(v(sizes,'XL'),'XL');
assert.equal(v(sizes,'네이비 M'),'M');
assert.equal(v(['2XS','XS','S'],'화이트 A/2XS'),'2XS');
assert.equal(v(['2XS','XS','S'],'화이트 A/XS'),'XS');
"""
    _node(code, 'cm29_product_snapshot.js')
