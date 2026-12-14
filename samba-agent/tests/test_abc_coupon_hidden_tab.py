"""ABC 주문서 쿠폰 — 뒤 탭(화면 크기 0)에서는 진짜 마우스 클릭이 안 나간다.

실기 2026-12-14 20261214104243919:001: 본창의 뒤 탭은 화면 크기가 0 이라 clickNative 가 'failed: click not sent'
였는데 스크립트가 결과를 안 보고 넘어갔다. 주문서에 5,000원 쿠폰이 있는데 6개 계정 모두 0원으로 읽었고,
'쿠폰 받았는데 0원' 재견적이 6번 더 돌아 작업 시간 상한을 넘겼다. 진단 레인 실측: 합성 클릭은 메뉴의 활성
항목('적용안함')을 다시 고른다 — 같은 쿠폰 사본을 차례로 누르면 골라진다.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / 'site-scripts' / 'abc_order_prep.js'

# 가짜 주문서 — 쿠폰 창은 jQuery UI 메뉴처럼 움직인다: 열면 '적용안함'이 활성 항목이라 첫 합성 클릭은 누른 것 대신
# 그것을 다시 고른다. 다음 클릭부터 누른 항목이 골라진다.
HARNESS = r"""
const fs=require('fs');
const source=fs.readFileSync(process.argv[1],'utf8');
const native=process.argv[2];
const run=new (Object.getPrototypeOf(async function(){}).constructor)('args','tabs','page','sleep',source);
(async()=>{
const COUPON='홀리데이 세일 5,000원 중복 쿠폰(~12/31)';
let popup=false,menu=false,active='적용안함',chosen='적용안함',clicks=[];
const won=()=>chosen===COUPON?5000:0;
const popupText=()=>`쿠폰적용 일반쿠폰 ${chosen} ${won().toLocaleString('en-US')}원 플러스쿠폰 적용안함 0원 쿠폰 할인금액 ${won().toLocaleString('en-US')}원 적용하기`;
const sheet=()=>`배송 상품 나이키 FLEX RUNNER 250 / 1개 사용가능 포인트 100P 총 결제예정금액 ${(44600-won()).toLocaleString('en-US')} 원`;
const tree=(rows,text)=>({tree:'INTERACTIVE ELEMENTS:\n'+rows.join('\n')+'\n\nPAGE TEXT:\n'+text});
const page={
  get:async o=>{
    const s=(o||{}).selector;
    if(s==='input[name=buyerEmailAddrText]')return tree(['[2] textbox value="p@x.com"'],'');
    if(s==='#tabPopupCoupon1')return tree(popup?['[10] label "일반쿠폰"',`[11] combobox "${chosen}"`,`[12] clickable "${chosen}"`,'[13] button "적용하기"']:[],popup?popupText():'');
    if(s==='[role=listbox]')return tree(menu||popup?['[20] option "적용안함"',`[21] option "${COUPON}"`,`[22] option "${COUPON}"`,`[23] option "${COUPON}"`]:[],'');
    if(s)return tree([],'');
    return tree([],sheet());
  },
  idOf:async t=>t==='쿠폰적용'?1:-1,
  find:async()=>'no element matches',
  click:async id=>{
    clicks.push(id);
    if(id===1)popup=true;
    if(id===12){menu=true;active='적용안함';}
    // 20('적용안함')은 플러스 칸 것이라 일반 칸을 안 바꾼다
    // 첫 클릭은 활성 항목('적용안함')을 다시 고른다(실측) — 그다음 사본에서 골라진다. 진짜 클릭 창은 첫 사본이 먹는다
    if(id>=21&&id<=23){chosen=active!==null?active:COUPON;menu=false;active=null;}
    if(id===13)popup=false;
    return 'ok';
  },
  clickNative:async id=>{
    if(native!=='ok')return 'failed: click not sent';
    active=null;return page.click(id);
  },
  dismissOverlay:async()=>{},
};
const tabs={list:async()=>[{id:'t1',url:'https://abcmart.a-rt.com/order',profile:'p'}],switch:async()=>'ok'};
const result=await run({profile:'p'},tabs,page,async()=>{});
console.log(JSON.stringify({result,clicks}));
})().catch(e=>{console.error(e);process.exit(1)});
"""


def run_script(native: str) -> dict:
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js required for saved browser script test')
    done = subprocess.run(
        [node, '-e', HARNESS, str(SCRIPT), native],
        capture_output=True,
        text=True,
        encoding='utf-8',
        timeout=120,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_coupon_applies_when_native_click_is_not_sent():
    """뒤 탭이라 진짜 클릭이 안 나가도 쿠폰을 골라 할인된 총액을 돌려준다."""
    out = run_script('failed')
    assert out['result']['ok'] is True, out['result']
    assert out['result']['coupon'] == 5000, out['result']
    assert out['result']['total'] == 39600


def test_native_click_path_is_unchanged():
    """진짜 클릭이 되는 창에서는 다른 사본을 누르는 우회 없이 예전처럼 고른다."""
    out = run_script('ok')
    assert out['result']['coupon'] == 5000, out['result']
    assert 22 not in out['clicks']


def test_script_stays_within_app_code_limit():
    """앱 저장 스크립트는 8,000자까지다(save_script 한도)."""
    assert len(SCRIPT.read_text(encoding='utf-8')) <= 8000
