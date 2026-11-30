import shutil
import subprocess
from pathlib import Path

import pytest


def test_return_processing_is_not_return_or_refund_complete():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js required')
    path = Path(__file__).parents[1] / 'site-scripts' / 'musinsa_order_detail.js'
    code = r"""
const fs=require('fs'),assert=require('assert');
const line=fs.readFileSync(process.argv[1],'utf8').split('\n').find(x=>x.startsWith('R.status ='));
const parse=new Function('t','const R={};'+line+';return R.status;');
assert.equal(parse('주문 상품 1개 반품 처리 중 판매자 확인 후 처리 예정 Urban Muse Tee White S 결제 정보'),'반품 처리 중');
assert.equal(parse('주문 상품 1개 배송 완료 티셔츠 반품 요청 결제 정보'),'배송 완료');
assert.equal(parse('주문 상품 1개 배송 시작 10.14(수) 이내 도착 예정 팬츠 결제 정보'),'배송 시작');
assert.equal(parse('주문 상품 1개 구매 확정 티셔츠 결제 정보'),'구매 확정');
assert.equal(parse('주문 상품 1개 반품 완료 티셔츠 결제 정보'),'반품 완료');
assert.equal(parse('주문 상품 1개 환불 완료 티셔츠 결제 정보'),'환불 완료');
assert.equal(parse('주문 상품 1개 티셔츠 결제 정보 반품 처리 중'),'');
"""
    result = subprocess.run([node, '-e', code, str(path)], capture_output=True, text=True, encoding='utf-8')
    assert result.returncode == 0, result.stderr


def test_used_product_without_seller_info_still_reads_qty_and_option():
    """무신사 유즈드 주문 상세엔 '판매자 정보' 줄이 없다 — 수량을 못 읽어 결제 뒤 검증이 '미확인 qty'로 멈췄다.

    실기 2026-11-18·20·28 eBay 주문 3건(13-15439-63432·21-15434-59057·24-15477-52352). 글자는 11-20 주문 상세 그대로.
    """
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js required')
    path = Path(__file__).parents[1] / 'site-scripts' / 'musinsa_order_detail.js'
    code = r"""
const fs=require('fs'),assert=require('assert');
const src=fs.readFileSync(process.argv[1],'utf8');
const a=src.indexOf('// 주문 상품 옵션·수량'),b=src.indexOf('const pm = pay.match(');
assert.ok(a>0&&b>a,'옵션·수량 블록을 못 찾음');
const AsyncFunction=Object.getPrototypeOf(async function(){}).constructor;
const run=new AsyncFunction('t','links',
  "const nz = s => String(s || '').replace(/\\s+/g, ' ').trim();const R={qty:null,selected:null,option:null};"
  +"const get=async()=>links.join('\\n');"+src.slice(a,b)+";return R;");
(async()=>{
  // 유즈드: 판매자 정보 없음, 등급 배지와 상품명이 같은 상품 링크
  let r=await run(
    '주문번호 202611210131520004 주문 상품 1개 배송 완료 11.25(수) 도착 A+등급 나이키 중고거래 안내 베스트 L USED L / 1개 13,860원 구매 확정 반품 요청 배송 조회 USED 상품은 교환이 제한됩니다. 결제 정보 결제 금액 13,860원',
    ['[19] link "A+등급" href=https://www.musinsa.com/products/7045315','[24] link "베스트 L" href=https://www.musinsa.com/products/7045315',
     '[43] link "상품 상세로 이동" href=/products/6093963','[47] link "포코와이 ARCH MP-BG 상품상세로 이동" href=/products/6093963']);
  assert.equal(r.qty,1);assert.equal(r.option,'USED L');assert.equal(r.selected,'USED L');
  // 일반 상품: 예전과 같다
  r=await run(
    '주문번호 202611290000000001 주문 상품 1개 결제 완료 판매자 정보 무신사 스탠다드 릴렉스 핏 티셔츠 블랙 / L / 2개 39,800원 결제 정보 결제 금액 39,800원',
    ['[12] link "릴렉스 핏 티셔츠" href=https://www.musinsa.com/products/123456','[40] link "다른 상품 상세로 이동" href=/products/999']);
  assert.equal(r.qty,2);assert.equal(r.option,'블랙 / L');
  // 옵션 없는 단일 상품
  r=await run(
    '주문 상품 1개 결제 완료 판매자 정보 브랜드 가방 / 1개 59,000원 결제 정보',
    ['[12] link "가방" href=https://www.musinsa.com/products/5']);
  assert.equal(r.qty,1);assert.equal(r.option,null);
  // 상품 줄을 못 찾으면 예전처럼 비워 둔다
  r=await run('주문 상품 결제 정보',[]);
  assert.equal(r.qty,null);assert.equal(r.option,null);
})().catch(e=>{console.error(e);process.exit(1)});
"""
    result = subprocess.run([node, '-e', code, str(path)], capture_output=True, text=True, encoding='utf-8')
    assert result.returncode == 0, result.stderr
