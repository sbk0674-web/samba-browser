"""무신사 빠른 비교가 '옵션마다 값이 다른 상품'에서 주문 옵션의 값을 읽는지 확인한다.

실기 2026-11-30 20261130A1C864(푸마 태클 5867499, 주문 옵션 290, 정산금 43,680원):
옵션 칩이 '295 60% 43,310원'(쿠폰 29% 붙음)·'290 44% 60,990원'(쿠폰·등급 할인 불가)으로 값이 달랐다.
고르기 전 '나의 할인가'(37,910원)는 싼 옵션 기준인데 그 값과 290 주문서(56,730원)를 견줘
3계정 모두 '쿠폰 미적용 의심'으로 멈췄다. 290 칩을 누르면 화면도 56,730원(상품 쿠폰 사용가능 쿠폰 없음)이다.
"""

import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from samba_agent.agents.buyer import BuyerAgent
from samba_agent.agents.contracts import Assignment, OrderRef
from samba_agent.agents.registry import Registry
from samba_agent.settings import DEFAULT_ROOT

SCRIPT = Path(__file__).parents[1] / 'site-scripts' / 'musinsa_quick_price.js'

# 가짜 상품 화면 — mode: 'vary'(칩 값이 다름) · 'same'(칩 값이 모두 같음) · 'none'(칩 없는 보통 상품)
NODE_CODE = r"""
const fs=require('fs');
const src=fs.readFileSync(process.argv[1],'utf8');
const mode=process.argv[2],size=process.argv[3]||'';
const run=new (Object.getPrototypeOf(async function(){}).constructor)('page','tabs','sleep','args',src);
const HEAD='URL: https://www.musinsa.com/products/5867499\nTITLE: t\n\nINTERACTIVE ELEMENTS:\n';
const P=mode==='same'?{290:'60% 43,310원',280:'60% 43,310원'}:{290:'44% 60,990원',280:'44% 60,990원'};
const ALL=[[1812,'220','60% 43,310원'],[1828,'240',mode==='same'?'60% 43,310원':'44% 60,990원'],[1836,'250','품절'],[1837,'255','60% 43,310원 마지막 1개'],
  [2029,'280',P[280]],[2033,'285','품절'],[2034,'290',P[290]],[2038,'295','60% 43,310원']];
let more=false,picked=null,clicks=[],closed=0;
const chipLines=()=>mode==='none'?[]:ALL.filter(c=>more||c[0]<2000).map(c=>`[${c[0]}] button "${c[1]} ${c[2]}" value="${picked===c[1]?'on':'off'}"`);
const inter=()=>['[1806] button "혜택 상세 펼치기"','[1807] button "쿠폰받기"',...chipLines(),...(mode!=='none'&&!more?['[1843] button "4개 옵션 더보기"']:[]),
  '[1847] button "최대 적립 안내"','[1850] button "적립 상세 펼치기"','[1872] button "17개 혜택 더보기"'].join('\n');
const sizes=()=>mode==='none'?'':'사이즈 '+(picked?picked+' ':'')+ALL.map(c=>c[1]+' '+c[2]).join(' ')+' ';
const CARD='제휴카드 전용할인 무신사 삼성카드로 첫 결제 할인 (결제금액 31,000원 이상 사용 가능) -30,000원 무신사머니 최대 10% 적립 + 첫 결제 3만원 할인 무신사 삼성카드 결제 혜택 ';
// 고르기 전(싼 옵션 기준): 쿠폰 29% · 등급 할인 · 선할인이 들어 37,910원
const BEFORE='37,910원 나의 할인가 쿠폰받기 무신사 삼성카드 결제 시 7,910원 자세히 등급 할인 (LV.8 다이아몬드 · 3%) -1,290원 상품 쿠폰 푸마 무진장 26 겨울 블프 29% 쿠폰 쿠폰변경 -17,680원 적립금 사용 보유 적립금 사용 (현재 58,670원 보유) -2,940원 구매 적립 / 선할인 구매 적립 적립금 선할인 1,170원 -1,170원 '+CARD;
const BEFORE_RW='7,461원 최대 적립 LV.8 다이아몬드 자세히 기본 적립 등급 적립 (LV.8 다이아몬드 · 3%) 1,170원 후기 적립 2,500원 결제수단 적립 무신사 삼성카드 결제 시 무신사머니 포인트 10% 적립 3,791원 무신사머니 결제 시 3.5% 적립 1,310원 적용 안함';
// 290(쿠폰 안 붙는 옵션)을 고른 뒤: 56,730원
const AFTER='56,730원 나의 할인가 무신사 삼성카드 결제 시 26,730원 자세히 등급 할인 불가 상품 쿠폰 사용가능 쿠폰 없음 적립금 사용 보유 적립금 사용 (현재 58,670원 보유) -4,260원 구매 적립 / 선할인 구매 적립 적립금 선할인 불가 1,700원 '+CARD;
const AFTER_RW='9,873원 최대 적립 LV.8 다이아몬드 자세히 기본 적립 등급 적립 (LV.8 다이아몬드 · 3%) 1,700원 후기 적립 2,500원 결제수단 적립 무신사 삼성카드 결제 시 무신사머니 포인트 10% 적립 5,673원 무신사머니 결제 시 3.5% 적립 1,970원 적용 안함';
const costly=()=>mode==='vary'&&(picked==='290'||picked==='280'||picked==='240');
const text=()=>(costly()?AFTER:BEFORE)+sizes()+(costly()?AFTER_RW:BEFORE_RW);
const page={
  waitFor:async()=>true,
  get:async(o={})=>{
    if(o.selector==='[class*=Benefit]')return{tree:HEAD+(o.interactive?inter():'')+'\n\nPAGE TEXT:\n'+(o.interactive?'':text())};
    if(o.selector==='[class*=Price]')return{tree:HEAD+'\n\nPAGE TEXT:\n109,000원 44% 60,990원 선택 옵션에 따라 금액이 달라집니다.'};
    return{tree:HEAD+'[17] link "로그아웃"\n'+inter()+'\n\nPAGE TEXT:\n'+text()};
  },
  click:async id=>{
    clicks.push(id);
    if(id===1843)more=true;
    const c=ALL.find(x=>x[0]===id);
    if(c&&c[2]!=='품절')picked=c[1];
  },
};
const tabs={open:async()=>'opened tab T1 (profile p)',switch:async()=>{},close:async()=>{closed++}};
run(page,tabs,async()=>{},{sku:'https://www.musinsa.com/products/5867499',profile:'p',...(size?{size}:{})})
  .then(out=>console.log(JSON.stringify({clicks,closed,out})))
  .catch(e=>{console.error(e);process.exit(1)});
"""


def _run(mode: str, size: str = '') -> dict[str, object]:
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js required')
    result = subprocess.run(
        [node, '-e', NODE_CODE, str(SCRIPT), mode, size],
        capture_output=True,
        text=True,
        encoding='utf-8',
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_picks_order_option_chip_and_reads_its_price():
    r = _run('vary', '290')
    out = r['out']
    assert 1843 in r['clicks'], '옵션 더보기를 눌러 가려진 칩(290)을 드러내야 한다'
    assert 2034 in r['clicks'], '주문 옵션 290 칩을 눌러야 한다'
    assert out['option_priced'] is True
    assert out['option_picked'] == '290'
    # 290 을 고른 화면: 나의 할인가 56,730원 + 그 안에 든 적립금 4,260원 = 60,990원(주문서 총액 56,730원과 맞는다)
    assert out['shown_price'] == 56730
    assert out['points_in_price'] == 4260
    assert out['my_price'] == 60990
    assert out['max_reward'] == 1700 + 1970  # 선할인 불가 → 등급 적립 + 무신사머니 적립
    assert r['closed'] == 1


def test_without_order_option_reports_unpicked_so_harness_skips_gap_check():
    r = _run('vary')
    out = r['out']
    assert not [c for c in r['clicks'] if c in (1812, 1828, 1837, 2029, 2034, 2038)], '주문 옵션을 모르면 칩을 누르지 않는다'
    assert out['option_priced'] is True
    assert out['option_picked'] is None
    assert out['my_price'] == 37910 + 2940  # 고르기 전 값(싼 옵션 기준) — 순위에만 쓴다


def test_sold_out_chip_is_not_clicked():
    r = _run('vary', '285')
    assert 2033 not in r['clicks']
    assert r['out']['option_picked'] is None


def test_unknown_option_is_not_guessed():
    r = _run('vary', '29')  # '290'·'295' 의 앞머리 — 이름이 똑같은 칩만 누른다
    assert not [c for c in r['clicks'] if c in (2034, 2038)]
    assert r['out']['option_picked'] is None


def test_uniform_chip_prices_keep_old_behaviour():
    r = _run('same', '290')
    out = r['out']
    assert 2034 not in r['clicks'], '칩 값이 모두 같으면 고르지 않아도 화면가가 맞다'
    assert out['option_priced'] is False
    assert out['my_price'] == 37910 + 2940
    assert out['max_reward'] == 1310  # 선할인이 가격에 들었다 → 등급 적립 0 + 무신사머니 적립


def test_plain_product_without_chips_keeps_old_behaviour():
    r = _run('none', '290')
    out = r['out']
    assert r['clicks'] == [1806, 1850], '펼치기 두 개만 누른다'
    assert out['option_priced'] is False
    assert out['option_picked'] is None
    assert out['my_price'] == 37910 + 2940


def _agent(results: dict[str, str], calls: list[tuple[str, dict[str, object]]]) -> BuyerAgent:
    class Bridge:
        def with_lane(self, _lane):
            return self

        def scoped(self, _tools):
            return self

        def call(self, name, /, **kwargs):
            calls.append((name, kwargs))
            profile = json.loads(str(kwargs.get('args') or '{}')).get('profile', '')
            return SimpleNamespace(result=results.get(profile, '{}'))

    spec = Registry.load(DEFAULT_ROOT)['buyer.musinsa']
    agent = BuyerAgent(spec=spec, bridge=Bridge(), decide=lambda *_: None)
    agent.parallel_accounts = False
    agent.step = lambda *_: None
    return agent


def _task(option: str | None) -> Assignment:
    spec = Registry.load(DEFAULT_ROOT)['buyer.musinsa']
    return Assignment(
        rules='', allowed_tools=spec.tools,
        order=OrderRef(order_no='Q1', source='MUSINSA', seller='신세계몰', sku='5867499', option=option,
                       product_url='https://www.musinsa.com/products/5867499', qty=1),
    )


def test_quick_rank_sends_order_option_and_skips_unpicked_price_for_gap_check():
    calls: list[tuple[str, dict[str, object]]] = []
    notes: list[tuple[str, str]] = []
    agent = _agent(
        {
            # 주문 옵션 칩을 골라 그 옵션 값을 읽은 계정 — 쿠폰 검사에 쓴다
            'picked': json.dumps({'my_price': 60990, 'max_reward': 3670, 'option_priced': True, 'option_picked': '290'}),
            # 옵션마다 값이 다른데 칩을 못 고른 계정 — 화면가(싼 옵션 기준)는 순위에만 쓴다
            'unpicked': json.dumps({'my_price': 40850, 'max_reward': 1310, 'option_priced': True, 'option_picked': None}),
            # 보통 상품(옛 스크립트 응답 모양) — 그대로 쿠폰 검사에 쓴다
            'plain': json.dumps({'my_price': 50000, 'max_reward': 0}),
        },
        calls,
    )
    agent.note = lambda k, v: notes.append((k, v))
    ranked = agent._quick_rank(_task('290'), ['picked', 'unpicked', 'plain'])
    assert ranked == ['unpicked', 'plain', 'picked']
    sent = [json.loads(str(kw['args'])) for name, kw in calls if name == 'run_script']
    assert all(a['size'] == '290' for a in sent), '주문 옵션을 스크립트에 넘겨야 한다'
    assert agent._quick_my_prices == {'picked': 60990.0, 'plain': 50000.0}
    assert any('칩을 못 골랐다' in v and 'unpicked' in v for _, v in notes)


def test_quick_rank_without_option_sends_no_size():
    calls: list[tuple[str, dict[str, object]]] = []
    agent = _agent({'a': '{"my_price": 10000, "max_reward": 0}', 'b': '{"my_price": 9000, "max_reward": 0}'}, calls)
    agent.note = lambda *_: None
    assert agent._quick_rank(_task(None), ['a', 'b']) == ['b', 'a']
    sent = [json.loads(str(kw['args'])) for name, kw in calls if name == 'run_script']
    assert all('size' not in a for a in sent)
    assert agent._quick_my_prices == {'a': 10000.0, 'b': 9000.0}
