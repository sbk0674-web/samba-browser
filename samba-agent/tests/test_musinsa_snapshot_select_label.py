"""무신사 스냅샷 스크립트가 옵션 상자 이름이 '선택' 인 단일 드롭다운 상품에서도 옵션을 제대로 읽고 고르는지 확인한다.

실기 2026-12-10 21315236525513299(언더아머 HeatGear 엘리트 6015388-100, 주문 옵션 '화이트 MD'):
옵션 상자가 `textbox "선택"` 이라 사이즈 상자 찾기 정규식(사이즈|size|영문|바지길이)에 안 걸렸고,
옵션 줄 범위가 페이지 맨 앞부터가 되어 선택지가 ['100','로그아웃','AI 추천','비슷한 상품',…] 로 읽혔다.
White-MD 재고가 있는데 '옵션 불일치' 로 멈췄다.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / 'site-scripts' / 'musinsa_product_snapshot.js'

# 실측 구조: 첫 선택지만 이름이 clickable 에 있고 나머지는 '모레(토) 도착 예정' 글자뿐이다(이름은 PAGE TEXT 에만 있다)
NODE_CODE = r"""
const fs=require('fs');
const src=fs.readFileSync(process.argv[1],'utf8');
const run=new (Object.getPrototypeOf(async function(){}).constructor)('page','tabs','sleep','args',src);
const HEAD=['URL: https://www.musinsa.com/products/6799465','TITLE: t','','NOTE: ids are stable across snapshots on this page.','INTERACTIVE ELEMENTS:'];
const NAMES=['White-XS','White-XL','White-SM','White-MD','White-LG','White-XXL','White-3XL'];
const ONE='White-XS (품절) White-XL 모레(토) 도착 예정 White-SM 모레(토) 도착 예정 White-MD 모레(토) 도착 예정 White-LG 모레(토) 도착 예정 White-XXL 모레(토) 도착 예정 White-3XL 모레(토) 도착 예정';const DROP_TEXT=ONE+' '+ONE;
let open=false,picked=null,stage='product',clicks=[];
const dropLines=()=>{
  const L=['[1850] textbox "선택" value=""',`[1851] button "선택 목록 ${open?'닫기':'열기'}"`];
  if(open){
    L.push('[1944] clickable','[1945] clickable "White-XS (품절)"');
    for(let i=1946;i<=1951;i++)L.push(`[${i}] clickable "모레(토) 도착 예정"`);
  }
  return L;
};
const page={
  url:async()=>stage==='order'?'https://www.musinsa.com/order/order-form':'https://www.musinsa.com/products/6799465',
  title:async()=>'언더아머(UNDERARMOUR) HeatGear 엘리트6015388-100 - 사이즈 & 후기 | 무신사',
  waitFor:async()=>true,
  get:async(o={})=>{
    if(stage==='order')return{tree:HEAD.join('\n')+'\n\nPAGE TEXT:\n주문 상품 1개 HeatGear 엘리트6015388-100 '+picked+' / 1개 28,880원 결제 수단 무신사머니 무신사페이 총 결제 금액 28,880원'};
    const scoped=o.selector==='[class*=dropdown]';
    const lines=scoped?dropLines():[
      '[15] link "장바구니 페이지로 이동"','[16] clickable "100"','[17] link "로그아웃" href=https://www.musinsa.com/auth/logout',
      '[26] button "AI 추천 비슷한 상품 버튼"','[33] button "좋아요 버튼"','[27] clickable "AI 추천"','[28] clickable "비슷한 상품"','[29] clickable "AI"','[30] button "1 / 5"',
      ...dropLines(),'[1853] button "좋아요"','[1855] button "장바구니"','[1857] button "구매하기"'];
    const text=o.interactive===true?'':(scoped?(open?DROP_TEXT:'선택'):'상품 설명 장바구니 구매하기');
    return{tree:HEAD.concat(lines).join('\n')+'\n\nPAGE TEXT:\n'+text};
  },
  find:async q=>q==='옵션 삭제'&&picked?'INTERACTIVE ELEMENTS:\n[2125] button "옵션 삭제"':`no element matches "${q}"`,
  click:async id=>{
    if(id===1851){open=!open;return}
    if(id===1857){if(picked)stage='order';return}
    clicks.push(id);
    if(id>=1945&&id<=1951){picked=NAMES[id-1945];open=false}
  },
  clickNative:async id=>page.click(id),
  clickText:async t=>{if(t==='구매하기'&&picked)stage='order'},
  scroll:async()=>{},
};
run(page,{open:async()=>{throw Error('탭을 새로 열면 안 된다')}},async()=>{},{sku:'6799465',size:process.argv[2],qty:1,profile:'p'})
  .then(out=>console.log(JSON.stringify({clicks,options:out.options,selected:out.selected,chosen:out.chosen,note:out.note||null})))
  .catch(e=>{console.error(e);process.exit(1)});
"""


def _run(size: str) -> dict[str, object]:
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js required')
    result = subprocess.run(
        [node, '-e', NODE_CODE, str(SCRIPT), size],
        capture_output=True,
        text=True,
        encoding='utf-8',
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_select_labeled_dropdown_picks_ordered_option():
    """옵션 상자가 'textbox "선택"' 이어도 'white MD' 주문에 White-MD(1948) 줄을 누른다."""
    out = _run('white MD')
    assert out['clicks'] == [1948], out
    assert str(out['selected']).startswith('White-MD'), out
    assert out['note'] is None, out


def test_select_labeled_dropdown_options_are_not_page_noise():
    """없는 옵션을 주문해도 선택지는 White-… 목록이어야 한다(홈 메뉴·'로그아웃' 이 섞이면 안 된다)."""
    out = _run('white ZZ')
    options = out['options']
    assert isinstance(options, list) and options, out
    assert all(str(o).startswith('White-') for o in options), out
    assert '로그아웃' not in options, out
