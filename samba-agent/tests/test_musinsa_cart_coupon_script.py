"""무신사 주문서 정돈 — 장바구니 쿠폰 고르기(node 로 스크립트 조각을 가짜 화면에 돌린다)."""

import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / 'site-scripts' / 'musinsa_order_prep.js'

HARNESS = r"""
const fs=require('fs'),assert=require('assert');
const src=fs.readFileSync(process.argv[1],'utf8').split(/\r?\n/).join('\n');
const a=src.indexOf('const ct = t.match('),b=src.indexOf('out.cart_coupon =');
assert.ok(a>0&&b>a,'장바구니 쿠폰 블록을 못 찾음');
const block=src.slice(a,src.lastIndexOf('{',b));
const AsyncFunction=Object.getPrototypeOf(async function(){}).constructor;
const run=new AsyncFunction('t','page','get','safe','sleep','num','idOf',block);
const num=s=>parseInt(String(s||'').replace(/[^\d]/g,''),10)||0;
const idOf=(t,re)=>+((t.match(re)||[])[1]||0);
const safe=async f=>{try{return await f()}catch(e){}};

// coupons: [이름, 할인액]. old=true 는 금액이 이름에 붙은 옛 창
async function open(coupons,{old=false,preselected=-1}={}){
  const s={open:false,sel:preselected,applied:null,clicks:[]};
  const tree=()=>{
    const l=['[31] textbox "쿠폰을 선택해주세요" value=""','[43] radio "구매 적립3,770원 적립"','[82] radio "무신사머니최대 8% 적립"'];
    if(s.open){
      coupons.forEach(([name,v],i)=>l.push(`[${200+i}] radio "`+(old?`${name} ${v.toLocaleString('en-US')}원 할인 적용`:name+(s.sel===i?'취소':'')+'바로 사용 가능')+'"'));
      l.push('[300] button "'+(!old&&s.sel>=0?coupons[s.sel][1].toLocaleString('en-US')+'원 할인 ':'')+'적용하기"');
    }
    return l.join('\n');
  };
  const page={
    click:async id=>{s.clicks.push(id);
      if(id===31)s.open=true;
      else if(id>=200&&id<300)s.sel=s.sel===id-200?-1:id-200;
      else if(id===300){s.applied=s.sel>=0?coupons[s.sel][1]:0;s.open=false}
      else assert.fail('쿠폰이 아닌 요소를 눌렀다 '+id)},
    waitFor:async()=>{},dismissOverlay:async()=>{s.open=false}};
  await run(tree(),page,async()=>tree(),safe,async()=>{},num,idOf);
  return s;
}
"""


def _run(body: str) -> None:
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js required')
    code = HARNESS + '(async()=>{' + body + '})().catch(e=>{console.error(e);process.exit(1)});'
    result = subprocess.run(
        [node, '-e', code, str(SCRIPT)], capture_output=True, text=True, encoding='utf-8'
    )
    assert result.returncode == 0, result.stderr


def test_amount_shown_only_on_apply_button_is_applied():
    """실기 2026-12-14 21315238470533299: 쿠폰 이름엔 금액이 없고 고른 뒤 '1,860원 할인 적용하기' 버튼이 뜬다."""
    _run("""
  const s=await open([['락피쉬웨더웨어 무진장 2%',1860]]);
  assert.equal(s.applied,1860);
""")


def test_largest_of_several_cart_coupons_wins():
    _run("""
  let s=await open([['작은 쿠폰',1000],['큰 쿠폰',3000],['중간 쿠폰',2000]]);
  assert.equal(s.applied,3000);
  s=await open([['미리 고른 쿠폰',5000],['다른 쿠폰',1000]],{preselected:0});
  assert.equal(s.applied,5000);
  s=await open([['미리 고른 쿠폰',1000],['큰 쿠폰',4000]],{preselected:0});
  assert.equal(s.applied,4000);
""")


def test_old_sheet_with_amount_in_name_still_works():
    _run("""
  const s=await open([['쿠폰 A',1000],['쿠폰 B',2500]],{old:true});
  assert.equal(s.applied,2500);
""")
