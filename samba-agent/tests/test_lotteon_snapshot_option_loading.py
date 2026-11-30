"""롯데온 스냅샷 스크립트가 옵션을 누른 뒤 '반영 중' 로딩 막이 사라질 때까지 기다렸다가 구매 버튼을 누르는지 확인한다.

실기 2026-12-01 3485530557 2915264035(나이키 에어맥스 90 LE1211496889, 주문 옵션 245):
롯데온 상품 화면은 옵션을 누르면 화면 전체 로딩 막(.vld-overlay)을 띄우고 1초쯤 뒤에야 그 옵션을 반영한다.
스크립트가 고정 0.7초만 기다리고 '바로 구매하기'를 눌러, 반영 전의 기본 단품(230)이 주문서에 담겼다
(결제 직전 주문서 대조가 막아 결제는 안 됐다). 진단 레인에서 '누른 직후 구매 → 230', '로딩 막이 사라진 뒤 구매 → 245' 를 확인했다.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / 'site-scripts' / 'lotteon_product_snapshot.js'

# 가짜 상품 화면 — 시계는 sleep·읽기·누르기로만 간다. 옵션을 누르면 delay(ms) 동안 로딩 막이 떠 있고,
# 그 사이 구매 버튼을 누르면 고른 옵션이 아니라 기본 단품(230)이 주문서에 담긴다(실제 화면과 같은 동작)
NODE_CODE = r"""
const fs=require('fs');
const src=fs.readFileSync(process.argv[1],'utf8');
const delay=+process.argv[2];
const run=new (Object.getPrototypeOf(async function(){}).constructor)('page','tabs','sleep','args',src);
const U='https://www.lotteon.com/p/product/LE1211496889';
const HEAD=['URL: '+U,'TITLE: t','','NOTE: ids are stable across snapshots on this page.','INTERACTIVE ELEMENTS:'];
const SIZE={827:'240',830:'245',835:'235',845:'230'};
const OPTS=['[826] option "[품절] 270 71,560 품절"','[827] option "240 71,560"','[828] clickable "240"','[829] clickable "71,560"','[830] option "245 71,560 7개 남음"','[831] clickable "245"','[832] clickable "71,560"','[833] clickable "7개 남음"','[834] option "[품절] 225 71,560 품절"','[835] option "235 71,560"','[836] clickable "235"','[837] clickable "71,560"','[838] option "[품절] 250 71,560 품절"','[845] option "230 71,560"','[846] clickable "230"','[847] clickable "71,560"'];
let now=0,open=false,picked=null,doneAt=Infinity,pickAt=null,buyAt=null,sheet=null,stage='product',clicks=[];
const loading=()=>picked!==null&&now<doneAt;
const tree=(lines,text)=>({tree:HEAD.concat(lines).join('\n')+'\n\nPAGE TEXT:\n'+(text||'')});
const combo=()=>{const v=picked||'선택하세요.';return['[183] combobox "사이즈, '+v+'"','[184] clickable "사이즈"','[227] combobox "사이즈, '+v+'"','[228] clickable "사이즈"']};
const PAY=()=>'주문/결제 배송정보 상품정보 (1개) 상품정보 열기/닫기 롯데백화점 배송비 무료 나이키 [정상가: 159,000] W 에어맥스 90 DH8010-100 '+sheet+' 수량 1 71,560원 결제수단 신용카드 카카오페이 네이버페이 토스페이 L.PAY 총 결제금액 총 1건 71,560원';
const page={
  url:async()=>stage==='product'?U:stage==='step1'?'https://www.lotteon.com/p/order/orderSheet/one/orders/0':'https://www.lotteon.com/p/order/orderSheet/one/payments',
  title:async()=>'[나이키][정상가: 159,000] W 에어맥스 90 DH8010-100 : 롯데ON',
  waitFor:async()=>{now+=100;return true},
  get:async(o={})=>{
    now+=20;
    if(stage==='step1')return tree(['[400] button "계속하기"'],'배송/픽업 선택 택배배송받기 배송 요청사항 이전 계속하기');
    if(stage==='pay')return tree(['[500] button "결제하기"'],PAY());
    if(o.selector==='[role="combobox"]')return tree(combo());
    if(o.selector==='[role="option"]')return tree(open?OPTS:[]);
    if(o.selector==='.vld-overlay')return tree(loading()?['[850] clickable "Loading"']:[]);
    return tree(['[295] button "바로 구매하기"','[296] clickable "바로 구매하기"'],'시험계정님 로그아웃 판매자 롯데백화점 사이즈 바로 구매하기');
  },
  click:async id=>{
    now+=20;clicks.push(id);
    if(id===183){open=true;return'ok'}
    if(SIZE[id]){picked=SIZE[id];open=false;pickAt=now;doneAt=delay<0?Infinity:now+delay;return'ok'}
    if(id===295){buyAt=now;const busy=loading();sheet=busy?'230':picked;stage='step1';return busy?'ok; covered by div.vld-background':'ok'}
    if(id===400){stage='pay';return'ok'}
    return'ok';
  },
};
const tabs={
  open:async()=>'ok: tab t1',
  list:async()=>[{id:'t1',url:await page.url(),active:true,profile:'p',title:''}],
  switch:async()=>'ok: t1',
  close:async()=>'ok',
};
run(page,tabs,async ms=>{now+=ms},{sku:U,size:'245',qty:1,profile:'p',account:'p'})
  .then(out=>console.log(JSON.stringify({clicks,sheet,selected:out.selected,cost:out.cost,note:out.note||null,error:out.error||null,waited:buyAt-pickAt})))
  .catch(e=>{console.error(e);process.exit(1)});
"""


def _run(delay_ms: int, script: Path = SCRIPT) -> dict[str, object]:
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js required')
    result = subprocess.run(
        [node, '-e', NODE_CODE, str(script), str(delay_ms)],
        capture_output=True,
        text=True,
        encoding='utf-8',
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_waits_until_option_loading_ends_before_buy():
    """옵션 반영(로딩 막)이 1.5초 걸려도 끝난 뒤에 구매를 눌러 주문 옵션(245)이 주문서에 담긴다 — 기본 단품(230)이 담기면 안 된다."""
    out = _run(1500)
    assert out['clicks'] == [183, 830, 295, 400], out
    assert out['sheet'] == '245', out
    assert out['selected'] == '245', out
    assert out['cost'] == 71560, out


def test_slow_option_loading_is_still_waited_for():
    """반영이 5초 걸리는 느린 때(실기 07:09 두 번 연속 230)에도 끝날 때까지 기다린다."""
    out = _run(5000)
    assert out['sheet'] == '245', out
    assert out['selected'] == '245', out


def test_quick_loading_does_not_add_long_wait():
    """반영이 빨리 끝나면 오래 기다리지 않는다(옵션 누름 → 구매 누름 1초 이내)."""
    out = _run(100)
    assert out['selected'] == '245', out
    assert int(out['waited']) <= 1000, out  # type: ignore[call-overload]


def test_stuck_loading_does_not_hang_and_mismatch_stays_visible():
    """로딩 막이 끝내 안 사라져도 스크립트는 끝나고, 주문서에 담긴 글자(230)를 그대로 돌려줘 하네스 대조가 막는다."""
    out = _run(-1)
    assert int(out['waited']) <= 30000, out  # type: ignore[call-overload]
    assert out['sheet'] == '230', out
    assert '230' in str(out['selected']) and '245' not in str(out['selected']), out


def test_script_fits_app_limit():
    """앱 저장 한도(코드 8,000자)를 넘으면 save_script 가 거부한다."""
    assert len(SCRIPT.read_text(encoding='utf-8').rstrip('\n')) <= 8000
