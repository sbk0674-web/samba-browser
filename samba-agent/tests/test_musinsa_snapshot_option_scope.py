"""무신사 스냅샷 스크립트가 옵션 순번을 셀 때 '옵션 목록 상자' 밖의 숫자 버튼을 세지 않는지 확인한다.

실기 2026-11-29 3485311834 2915039671(아디다스 데님 팬츠 4776176, 주문 옵션 29):
앱의 요소 목록은 '화면에 보이는 것 먼저, 150개까지'라서 옵션 목록 줄 뒤에 화면 밖 요소가 이어 붙는다.
탭 줄의 '후기 91'·'문의 88'(두세 자리 숫자 버튼)이 옵션 줄로 세어져 순번이 두 칸 밀렸고,
29 자리에 27 이 눌려 주문서에 27 이 담겼다(주문서 대조가 막아 결제는 안 됐다).
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / 'site-scripts' / 'musinsa_product_snapshot.js'

# 가짜 상품 화면 — 사이즈 23~31 중 27·28·29 만 재고, 옵션 목록은 처음에 27 줄까지만 화면에 보인다
NODE_CODE = r"""
const fs=require('fs');
const src=fs.readFileSync(process.argv[1],'utf8');
const mode=process.argv[2],strays=mode!=='0',capped=mode==='3',fold=mode==='2'||capped;
const run=new (Object.getPrototypeOf(async function(){}).constructor)('page','tabs','sleep','args',src);
const HEAD=['URL: https://www.musinsa.com/products/4776176','TITLE: t','','NOTE: ids are stable across snapshots on this page.','INTERACTIVE ELEMENTS:'];
const SIZE={2097:'27',2098:'28',2099:'29'};
const sold=(a,b)=>[`[${a}] clickable "무신사 직배송"`,`[${b}] button "재입고 알림"`];
const DROP_TEXT='23 (품절) 무신사 직배송 재입고 알림 24 (품절) 무신사 직배송 재입고 알림 25 (품절) 무신사 직배송 재입고 알림 26 (품절) 무신사 직배송 재입고 알림 27 무신사 직배송 · 12.03(목) 도착보장 28 무신사 직배송 · 12.03(목) 도착보장 29 무신사 직배송 · 12.03(목) 도착보장 30 (품절) 무신사 직배송 재입고 알림 31 (품절) 무신사 직배송 재입고 알림';
let open=false,scrolled=false,picked=null,stage='product',clicks=[],shown=!fold;
// 옵션 목록 상자 안의 줄(화면에 보이는 것만)
const dropLines=()=>{
  const L=['[1923] textbox "사이즈" value=""',`[1924] button "선택 목록 ${open?'닫기':'열기'}"`,'[1925] clickable'];
  if(open){
    L.push(...sold(2089,2090),...sold(2091,2092),...sold(2093,2094),...sold(2095,2096),'[2097] clickable "· 12.03(목) 도착보장"');
    if(scrolled)L.push('[2098] clickable "· 12.03(목) 도착보장"','[2099] clickable "· 12.03(목) 도착보장"',...sold(2100,2101));
  }
  return L;
};
// 옵션 줄 뒤에 붙는 것: 사고 때는 화면 밖 탭 줄(후기 91·문의 88), 평소에는 구매 버튼
const after=()=>strays
  ?['[57] clickable "품절"','[65] clickable "품절"','[73] button "정보"','[79] button "스냅·후기 91"','[80] clickable "스냅·후기"','[81] clickable "91"','[82] button "문의 88"','[83] clickable "문의"','[84] clickable "88"','… 1971 more elements not listed. Call find_elements with the text you are looking for to get their ids.']
  :['[1930] button "좋아요"','[1932] button "장바구니"','[1934] button "구매하기"'];
const orderText=()=>`주문 상품 1개 아디다스 ADILENIUM 3 바나나 워시드 데님 팬츠 - 블랙 / JX9213 ${picked} / 1개 79,000원 결제 수단 무신사머니 무신사페이 총 결제 금액 79,000원`;
const page={
  url:async()=>stage==='order'?'https://www.musinsa.com/order/order-form':'https://www.musinsa.com/products/4776176',
  title:async()=>'아디다스 데님 팬츠 - 사이즈 & 후기 | 무신사',
  waitFor:async()=>true,
  get:async(o={})=>{
    if(stage==='order')return{tree:HEAD.join('\n')+'\n\nPAGE TEXT:\n'+orderText()};
    const scoped=o.selector==='[class*=dropdown]';
    // fold: 옵션 칸이 화면 아래라 전체 목록(150개)에는 안 잡힌다 — 열기 버튼을 눌러 화면 가운데로 와야 잡힌다
    const lines=scoped?dropLines():['[15] link "장바구니 페이지로 이동"','[16] clickable "94"',...(shown?dropLines():[]),...after()];
    const text=o.interactive===true?'':(scoped?(open?DROP_TEXT:'사이즈'):'상품 설명 1.8천 장바구니 구매하기');
    return{tree:HEAD.concat(lines).join('\n')+'\n\nPAGE TEXT:\n'+text};
  },
  find:async q=>q==='옵션 삭제'&&picked?'INTERACTIVE ELEMENTS:\n[2125] button "옵션 삭제"':q==='구매하기'?'INTERACTIVE ELEMENTS:\n[1934] button "구매하기"':`no element matches "${q}"`,
  click:async id=>{
    if(id===1924){open=!open;shown=!capped;return}
    if(id===1934){if(picked)stage='order';return}
    clicks.push(id);
    if(SIZE[id]){picked=SIZE[id];open=false}
  },
  clickNative:async id=>page.click(id),
  clickText:async t=>{if(t==='구매하기'&&picked)stage='order'},
  scroll:async()=>{scrolled=true},
};
run(page,{open:async()=>{throw Error('탭을 새로 열면 안 된다')}},async()=>{},{sku:'4776176',size:'29',qty:1,profile:'p'})
  .then(out=>console.log(JSON.stringify({clicks,selected:out.selected,chosen:out.chosen,cost:out.cost,note:out.note||null})))
  .catch(e=>{console.error(e);process.exit(1)});
"""


def _run(mode: str) -> dict[str, object]:
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js required')
    result = subprocess.run(
        [node, '-e', NODE_CODE, str(SCRIPT), mode],
        capture_output=True,
        text=True,
        encoding='utf-8',
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_numeric_buttons_outside_dropdown_do_not_shift_option_index():
    """옵션 줄 뒤에 '후기 91'·'문의 88' 이 이어 붙어도 주문 옵션(29) 줄을 누른다 — 두 칸 앞(27)을 누르면 안 된다."""
    out = _run('1')
    assert out['clicks'] == [2099], out
    assert out['selected'] == '29', out
    assert out['cost'] == 79000, out


def test_option_pick_unchanged_when_buy_button_follows_dropdown():
    """평소 모양(옵션 줄 바로 뒤에 구매 버튼)에서는 전과 같이 주문 옵션(29) 줄을 누른다."""
    out = _run('0')
    assert out['clicks'] == [2099], out
    assert out['selected'] == '29', out


def test_dropdown_below_fold_is_still_found_and_opened():
    """옵션 칸이 화면 아래라 전체 목록에 안 잡혀도(창이 작을 때) 옵션 없는 상품으로 보지 않고 옵션을 열어 29 를 고른다."""
    out = _run('2')
    assert out['clicks'] == [2099], out
    assert out['selected'] == '29', out


def test_dropdown_missing_from_capped_full_list_still_picks():
    """요소가 많은 상품 화면(전체 목록 150개 한도)에서 옵션을 열어도 전체 목록에 옵션 줄이 안 잡히면 옵션 상자 목록으로 고른다.

    실기 2026-12-09 202612077F0B9B(아디다스 슈퍼스타 II 4886033, 270): 화면 요소 2,324개라 전체 목록이 앞 150개에서
    잘렸고, 옵션 상자 줄과 겹치는 줄이 0개가 되어 계정 4개 모두 '주문서 옵션 못 읽음(nopick)'으로 멈췄다.
    """
    out = _run('3')
    assert out['clicks'] == [2099], out
    assert out['selected'] == '29', out
    assert out['note'] is None, out


def test_script_fits_app_limit():
    """앱 저장 한도(코드 8,000자)를 넘으면 save_script 가 거부한다."""
    assert len(SCRIPT.read_text(encoding='utf-8')) <= 8000
