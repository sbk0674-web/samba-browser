"""렉스몬드 묶음 구매 스크립트 — node 로 구문을 확인하고, 결제 진입 스크립트의 묶음 품목 대조를 가짜 페이지로 돌려 본다."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / 'site-scripts'
NODE = shutil.which('node')

pytestmark = pytest.mark.skipif(NODE is None, reason='node 없음')

# 앱 저장 스크립트처럼 async 함수 몸통으로 감싸 page·tabs 가짜를 넣어 돌린다
RUNNER = r"""
const fs = require('fs')
const [file, argsJson, pageText, tabsJson] = process.argv.slice(2)
const src = fs.readFileSync(file, 'utf8')
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor
const fn = new AsyncFunction('args', 'page', 'tabs', 'sleep', src)
const tree = `[1] radio "카카오페이" name=payment_method value="on"\n[2] link "${(pageText.match(/최종 결제금액 ([\d,]+)/) || [])[1]}원 결제하기"\nPAGE TEXT: ${pageText}`
const page = {
  get: async () => ({ tree }), waitFor: async () => true, url: async () => 'https://www.rexmonde.com/baskets/order_view',
  click: async () => { throw new Error('clicked') }, title: async () => '',
}
const T = JSON.parse(tabsJson)
const tabs = { list: async () => T, switch: async () => {}, close: async () => {}, open: async () => 'tab x' }
fn(JSON.parse(argsJson), page, tabs, async () => {}).then(r => console.log(JSON.stringify(r)), e => console.log(JSON.stringify({ thrown: String(e) })))
"""


@pytest.mark.parametrize(
    'name', ['rexmonde_bundle_cart.js', 'rexmonde_basket_check.js', 'rexmonde_price_read.js', 'checkout_enter_rexmonde.js']
)
def test_script_syntax(name: str) -> None:
    code = (
        "const s=require('fs').readFileSync(process.argv[1],'utf8');"
        "new (Object.getPrototypeOf(async function(){}).constructor)('args','page','tabs','sleep',s)"
    )
    out = subprocess.run([NODE, '-e', code, str(SCRIPTS / name)], capture_output=True, text=True, check=False)
    assert out.returncode == 0, out.stderr


def test_index_lists_new_scripts() -> None:
    names = {x['name'] for x in json.loads((SCRIPTS / 'index.json').read_text(encoding='utf-8'))}
    assert {'rexmonde_bundle_cart', 'rexmonde_basket_check', 'rexmonde_price_read', 'checkout_enter_rexmonde'} <= names


@pytest.mark.parametrize(
    'name', ['rexmonde_bundle_cart.js', 'rexmonde_basket_check.js', 'rexmonde_price_read.js', 'checkout_enter_rexmonde.js']
)
def test_script_fits_app_limit(name: str) -> None:
    """앱 저장 상한 8000자."""
    assert len((SCRIPTS / name).read_text(encoding='utf-8')) <= 8000


# 쇼핑백 가짜 — 실기 트리 모양: 줄마다 따옴표 이름 없는 즉시할인 라디오 둘(value 는 고정, on=적용·off=적용 안 함).
# 'N원 결제하기' 누르면 주문서로 바뀐다
BASKET_RUNNER = r"""
const fs = require('fs')
const [file, argsJson, stateJson] = process.argv.slice(2)
const src = fs.readFileSync(file, 'utf8')
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor
const fn = new AsyncFunction('args', 'page', 'tabs', 'sleep', src)
const S = JSON.parse(stateJson)
const clicks = []
let url = 'https://www.rexmonde.com/baskets/basket_view'
const ids = {}
const tree = () => {
  const L = []
  let n = 10
  for (const r of S.rows) {
    ids[++n] = { row: r, v: 'on' }; L.push(`[${n}] radio name=discount_apply_${r} value="on"`)
    ids[++n] = { row: r, v: 'off' }; L.push(`[${n}] radio name=discount_apply_${r} value="off"`)
    L.push(`[${++n}] label "적용 안 함"`)
  }
  L.push(`[55] link "${S.total.toLocaleString('en-US')}원 결제하기" href=#`)
  return L.join('\n') + '\nPAGE TEXT: ' + S.text
}
const page = {
  get: async () => ({ tree: tree() }), waitFor: async () => true, url: async () => url, title: async () => '',
  click: async id => { clicks.push(id); if (id === 55) { url = 'https://www.rexmonde.com/baskets/order_view'; return } const x = ids[id]; if (x && !S.stuck) S.sel[x.row] = x.v },
}
const tabs = { list: async () => [{ id: 'b1', url, active: true }], switch: async () => {}, close: async () => {} }
fn(JSON.parse(argsJson), page, tabs, async () => {}).then(r => console.log(JSON.stringify({ r, clicks, sel: S.sel })), e => console.log(JSON.stringify({ thrown: String(e) })))
"""

SHORT = (
    '상품 정찰가 할인가 회원 혜택 옵션별 비고 120,000 117,600 0 0 즉시할인 적용 적용 안 함 총액 117,600 '
    '선택한 상품 (1) 할인가 117,600 총 할인금액 0 옵션별 비고 0 배송비 +4,000 최종 결제금액 121,600 121,600원 결제하기 '
    '55,920원 이상의 상품 추가 시 회원 전용 할인 & 무료배송 혜택이 제공됩니다.'
)
MET = (
    '즉시할인 적용 적용 안 함 선택한 상품 (2) 할인가 217,600 총 할인금액 43,520 옵션별 비고 0 배송비 0 '
    '최종 결제금액 174,080 174,080원 결제하기'
)


def _basket(tmp_path: Path, args: dict, state: dict) -> dict:
    runner = tmp_path / 'basket.js'
    runner.write_text(BASKET_RUNNER, encoding='utf-8')
    out = subprocess.run(
        [NODE, str(runner), str(SCRIPTS / 'rexmonde_basket_check.js'), json.dumps(args), json.dumps(state, ensure_ascii=False)],
        capture_output=True,
        text=True,
        encoding='utf-8',
        check=False,
    )
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_basket_short_reads_need_more_and_does_not_go(tmp_path: Path) -> None:
    """실기 쇼핑백 문구 — 55,920원 추가 필요·배송비 4,000·할인 0. '적용' 은 고르되 주문서로 가지 않는다."""
    o = _basket(tmp_path, {'tab': 'b1', 'go': True}, {'rows': ['1'], 'sel': {'1': 'off'}, 'total': 121600, 'text': SHORT})
    r = o['r']
    assert r['ok'] is True and r['need_more'] == 55920 and r['discount'] == 0 and r['ship_fee'] == 4000
    assert r['sale'] == 117600 and r['total'] == 121600 and r['went'] is False
    assert o['sel'] == {'1': 'on'} and 55 not in o['clicks']


def test_basket_met_selects_apply_and_goes_to_order_form(tmp_path: Path) -> None:
    o = _basket(
        tmp_path, {'tab': 'b1', 'go': True}, {'rows': ['1', '2'], 'sel': {'1': 'off', '2': 'on'}, 'total': 174080, 'text': MET}
    )
    r = o['r']
    assert r['ok'] is True and r['went'] is True and r['order_tab'] == 'b1', r
    assert r['need_more'] is None and r['discount'] == 43520 and r['ship_fee'] == 0
    assert o['sel'] == {'1': 'on', '2': 'on'} and o['clicks'][-1] == 55


def test_basket_zero_discount_without_need_more_stops(tmp_path: Path) -> None:
    """추가 금액 문구가 없는데 총 할인금액이 0 이면 적용 실패로 보고 주문서로 가지 않는다."""
    text = MET.replace('총 할인금액 43,520', '총 할인금액 0')
    o = _basket(tmp_path, {'tab': 'b1', 'go': True}, {'rows': ['1'], 'sel': {'1': 'off'}, 'total': 174080, 'text': text})
    assert o['r']['ok'] is False and o['r']['error'] == 'discount_not_applied', o
    assert 55 not in o['clicks']


def test_basket_go_false_never_clicks_order(tmp_path: Path) -> None:
    o = _basket(tmp_path, {'tab': 'b1'}, {'rows': ['1'], 'sel': {'1': 'on'}, 'total': 174080, 'text': MET})
    assert o['r']['ok'] is True and o['r']['went'] is False and 55 not in o['clicks']


def _checkout(tmp_path: Path, args: dict, text: str) -> dict:
    runner = tmp_path / 'run.js'
    runner.write_text(RUNNER, encoding='utf-8')
    tabs = [{'id': 't1', 'url': 'https://www.rexmonde.com/baskets/order_view', 'active': True}]
    out = subprocess.run(
        [NODE, str(runner), str(SCRIPTS / 'checkout_enter_rexmonde.js'), json.dumps(args), text, json.dumps(tabs)],
        capture_output=True,
        text=True,
        encoding='utf-8',
        check=False,
    )
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


TWO = (
    '주문/결제(2품목) [Rab] 텍톤 후디 우먼 옵션 : SIZE 10 수량 : 1개 '
    '[Rab] 키네틱 재킷 옵션 : Black-L 수량 : 2개 최종 결제금액 160,000'
)


def test_checkout_bundle_items_match_dry_run(tmp_path: Path) -> None:
    items = [
        {'name': '[Rab] 텍톤 후디 우먼', 'option': 'SIZE 10', 'qty': 1},
        {'name': '[Rab] 키네틱 재킷', 'option': 'Black-L', 'qty': 2},
    ]
    r = _checkout(tmp_path, {'card': '카카오페이', 'dryRun': True, 'expect': {'name': '텍톤 후디', 'items': items}}, TWO)
    assert r.get('ok') is True and r.get('dry') is True, r
    assert r.get('total') == 160000


def test_checkout_bundle_qty_mismatch_stops(tmp_path: Path) -> None:
    items = [
        {'name': '[Rab] 텍톤 후디 우먼', 'option': 'SIZE 10', 'qty': 1},
        {'name': '[Rab] 키네틱 재킷', 'option': 'Black-L', 'qty': 1},
    ]
    r = _checkout(tmp_path, {'card': '카카오페이', 'dryRun': True, 'expect': {'name': '텍톤 후디', 'items': items}}, TWO)
    assert r.get('ok') is False and 'mismatch' in str(r.get('note')), r


def test_checkout_multi_item_without_items_stops(tmp_path: Path) -> None:
    """묶음 계획(items) 없이 여러 품목 주문서면 결제하지 않는다(예전 단일 품목 계약 그대로)."""
    r = _checkout(
        tmp_path,
        {'card': '카카오페이', 'dryRun': True, 'expect': {'name': '텍톤 후디', 'selected': 'SIZE 10'}},
        TWO,
    )
    assert r.get('ok') is False, r
