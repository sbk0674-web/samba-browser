"""롯데온 상품 화면이 '현재 판매 중인 상품이 아닙니다'면 스냅샷이 상품 전체 품절로 돌려주는지 확인한다.

실기 2026-12-05 20261205A94381:1144129453(지오다노 반팔 티셔츠 LE1221293782):
상품이 판매 종료돼 화면에 '현재 판매 중인 상품이 아닙니다'만 떴다. 스크립트는 판매자 칸을 못 찾아
'seller-read-failed'(판매자를 읽지 못했다)로 돌려줬고, 하네스는 품절 대체(다른 소싱처 찾기)도 못 가고
사람 확인(needs_ai)으로 이틀 멈췄다. 판매 종료는 품절이다 — 품절 길(대체 소싱처 → 확정 품절)로 가야 한다.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from samba_agent.agents.buyer import snapshot_sold_out

SCRIPT = Path(__file__).parents[1] / 'site-scripts' / 'lotteon_product_snapshot.js'

# 가짜 롯데온 화면 — mode 가 'ended' 면 판매 종료 화면, 'live' 면 판매자 롯데백화점이 있는 정상 화면
NODE_CODE = r"""
const fs=require('fs');
const src=fs.readFileSync(process.argv[1],'utf8');
const mode=process.argv[2];
const run=new (Object.getPrototypeOf(async function(){}).constructor)('page','tabs','sleep','args',src);
const U='https://www.lotteon.com/p/product/LE1221293782';
const HEAD=['URL: '+U,'TITLE: t','','NOTE: ids are stable across snapshots on this page.','INTERACTIVE ELEMENTS:'];
const tree=(lines,text)=>({tree:HEAD.concat(lines).join('\n')+'\n\nPAGE TEXT:\n'+(text||'')});
const ENDED=tree(['[1] button "이전 페이지 이동"','[3] button "홈으로 가기"'],'현재 판매 중인 상품이 아닙니다. 이전 페이지 이동 홈으로 가기');
const LIVE=tree(['[295] button "바로 구매하기"'],'시험계정님 로그아웃 판매자 롯데백화점 바로 구매하기');
let clicks=[];
const page={
  url:async()=>U,
  title:async()=>'[지오다노]남자 라운드넥 그래픽 프린트 반팔 티셔츠 096510 : 롯데ON',
  waitFor:async()=>true,
  get:async(o={})=>{
    if(mode==='ended')return ENDED;
    if(o.selector)return tree([]);
    return LIVE;
  },
  click:async id=>{clicks.push(id);return 'ok'},
};
const tabs={open:async()=>'ok: tab t1',list:async()=>[{id:'t1',url:U,active:true,profile:'p',title:''}],switch:async()=>'ok: t1',close:async()=>'ok'};
run(page,tabs,async()=>{},{sku:U,size:'11 화이트 / M',qty:2,profile:'p',account:'p',required_seller:'롯데백화점'})
  .then(out=>console.log(JSON.stringify({...out,clicks})))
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


def test_ended_product_is_reported_as_sold_out_not_seller_failure():
    """판매 종료 화면은 판매자 읽기 실패가 아니라 상품 전체 품절이다 — 하네스가 품절 대체 길로 간다."""
    out = _run('ended')
    assert out.get('error') is None, out
    assert out['sold_out'] is True, out
    assert snapshot_sold_out(out), out
    assert out['clicks'] == [], out  # 구매 버튼을 누르지 않는다


def test_live_product_still_reads_seller():
    """정상 판매 화면은 그대로 판매자(롯데백화점)를 읽는다 — 품절로 잘못 보내지 않는다."""
    out = _run('live')
    assert out.get('seller') == '롯데백화점', out
    assert not out.get('sold_out'), out
    assert out.get('error') != 'seller-read-failed', out
