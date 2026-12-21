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

CART_RUNNER = r"""
const fs = require('fs')
const [file, argsJson] = process.argv.slice(2)
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor
const fn = new AsyncFunction('args', 'page', 'tabs', 'sleep', fs.readFileSync(file, 'utf8'))
const page = { get: async () => ({ tree: 'PAGE TEXT: 담긴 상품이 없습니다' }), waitFor: async () => true }
const tabs = { list: async () => [], switch: async () => {}, close: async () => {}, open: async () => 'tab b1' }
fn(JSON.parse(argsJson), page, tabs, async () => {}).then(r => console.log(JSON.stringify(r)), e => console.log(JSON.stringify({ thrown: String(e) })))
"""

SHORT = (
    '상품 정찰가 할인가 회원 혜택 옵션별 비고 120,000 117,600 0 0 즉시할인 적용 적용 안 함 총액 117,600 '
    '선택한 상품 (1) 할인가 117,600 총 할인금액 0 옵션별 비고 0 배송비 +4,000 최종 결제금액 121,600 121,600원 결제하기 '
    '55,920원 이상의 상품 추가 시 회원 전용 할인 & 무료배송 혜택이 제공됩니다.'
)
MET = (
    '회원 등급 추가 할인: -21,760 0 삭제 즉시할인 적용 적용 안 함 총액 87,040 '
    '회원 등급 추가 할인: -21,760 0 삭제 즉시할인 적용 적용 안 함 총액 87,040 선택한 상품 (2) 할인가 217,600 총 할인금액 43,520 옵션별 비고 0 배송비 0 '
    '최종 결제금액 174,080 174,080원 결제하기'
)


# 실기(2026-12-14 19:4x) 2줄 혜택 적용 쇼핑백 — 할인금액에 음수 부호가 붙는다
REAL = (
    '[Rab]텍톤 자켓 우먼 (Dark Fig Green) (QFG-91-DFG) 옵션 : Dark Fig Green / SIZE 8 옵션변경 - + 변경 110,000 107,800 '
    '회원 등급 추가 할인: -21,560 0 삭제 즉시할인 적용 적용 안 함 총액 86,240 품절임박여성 [Rab]텍톤 후디 우먼 (Dark Fig Green) '
    '(QFG-90-DFG) 옵션 : Dark Fig Green / SIZE 10 옵션변경 - + 변경 120,000 117,600 회원 등급 추가 할인: -23,520 0 삭제 '
    '즉시할인 적용 적용 안 함 총액 94,080 선택한 상품 (2) 할인가 225,400 총 할인금액 -45,080 추가할인 내역 회원 등급별 추가 할인 '
    '-45,080 옵션별 비고 0 배송비 0 최종 결제금액 180,320 180,320원 결제하기 회원 전용 할인 & 무료배송 혜택이 적용되었습니다.'
)


def _real(tmp_path: Path, text: str) -> dict:
    return _basket(tmp_path, {'tab': 'b1', 'go': True}, {'rows': ['1', '2'], 'sel': {}, 'total': 180320, 'text': text})


@pytest.mark.parametrize('minus', ['-', '−'])
def test_basket_real_negative_discount_goes(tmp_path: Path, minus: str) -> None:
    r = _real(tmp_path, REAL.replace('-', minus) if minus != '-' else REAL)['r']
    assert r['ok'] is True and r['went'] is True, r
    assert r['discount'] == 45080 and r['sale'] == 225400 and r['total'] == 180320 and r['ship_fee'] == 0
    assert r['line_discounts'] == [21560, 23520] and r['applied'] is True


def test_basket_discount_falls_back_to_sale_minus_total(tmp_path: Path) -> None:
    r = _real(tmp_path, REAL.replace('총 할인금액 -45,080', '총 할인금액'))['r']
    assert r['ok'] is True and r['discount'] == 45080, r


@pytest.mark.parametrize('second', ['', '회원 등급 추가 할인: 0 0 삭제'])
def test_basket_line_without_discount_stops(tmp_path: Path, second: str) -> None:
    """총 할인금액이 있어도 줄 하나에 회원 할인이 없으면 주문서로 가지 않는다."""
    o = _real(tmp_path, REAL.replace('회원 등급 추가 할인: -23,520 0 삭제', second))
    assert o['r']['ok'] is False and o['r']['error'] == 'discount_not_applied', o
    assert 55 not in o['clicks']


@pytest.mark.parametrize(('lines', 'ok'), [([{'key': 'a', 'sku': '', 'qty': 2}], False), ([], True)])
def test_cart_reports_basket_count_mismatch(tmp_path: Path, lines: list, ok: bool) -> None:
    """담긴 줄 수가 요청 줄 수와 다르면 ok:false — 실기: 구매 한도로 수량 2가 안 담겼는데 ok:true 였다."""
    runner = tmp_path / 'cart.js'
    runner.write_text(CART_RUNNER, encoding='utf-8')
    out = subprocess.run(
        [NODE, str(runner), str(SCRIPTS / 'rexmonde_bundle_cart.js'), json.dumps({'mode': 'cart', 'lines': lines})],
        capture_output=True,
        text=True,
        encoding='utf-8',
        check=False,
    )
    assert out.returncode == 0, out.stderr
    r = json.loads(out.stdout.strip().splitlines()[-1])
    assert r['ok'] is ok and r['in_basket'] == 0 and r['basket_tab'] == 'b1', r
    assert r.get('error') == (None if ok else 'basket_count')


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
    o = _basket(tmp_path, {'tab': 'b1', 'go': True}, {'rows': ['1', '2'], 'sel': {'1': 'off'}, 'total': 174080, 'text': text})
    assert o['r']['ok'] is False and o['r']['error'] == 'discount_not_applied', o
    assert 55 not in o['clicks']


def test_basket_go_false_never_clicks_order(tmp_path: Path) -> None:
    o = _basket(tmp_path, {'tab': 'b1'}, {'rows': ['1', '2'], 'sel': {'1': 'on', '2': 'on'}, 'total': 174080, 'text': MET})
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


@pytest.mark.parametrize(('amount', 'seen', 'error'), [
    (160000, '149,999', 'below 150000'), (160000, '159,999', '!= expected'),
    (160000, '160,001', '!= expected'),
])
def test_rexmonde_checkout_minimum_and_exact_amount(tmp_path, amount, seen, error):
    items = [
        {'name': '[Rab] 텍톤 후디 우먼', 'option': 'SIZE 10', 'qty': 1},
        {'name': '[Rab] 키네틱 재킷', 'option': 'Black-L', 'qty': 2},
    ]
    args = {'card': '카카오페이', 'dryRun': True, 'amount': amount, 'expect': {'items': items}}
    result = _checkout(tmp_path, args, TWO.replace('160,000', seen))
    assert result['ok'] is False and error in result['note']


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


# 실기(2026-12-14 19:5x) 2줄 묶음 주문서 — 배송비 뒤에 '원'·'무료'·':' 이 없다
ORDER_FORM = (
    '주문/결제(2품목) [Rab]텍톤 자켓 우먼 옵션 : Dark Fig Green / SIZE 8 수량 : 1개 '
    '[Rab]텍톤 후디 우먼 옵션 : Dark Fig Green / SIZE 10 수량 : 1개 '
    '회원 등급별 추가 할인 -45,080 적립금 0 옵션별 비고 0 배송비 0 최종 결제금액 180,320 180,320원 결제하기'
)


@pytest.mark.parametrize(
    ('text', 'fee'),
    [
        (ORDER_FORM, 0),
        (ORDER_FORM.replace('배송비 0', '배송비 +4,000'), 4000),
        (ORDER_FORM.replace('배송비 0', '배송비 4,000원'), 4000),
        (ORDER_FORM.replace('배송비 0', '배송비 : 무료'), 0),
        # 안내 문구의 '배송비 무료' 가 있어도 결제 요약 칸 값을 따른다
        ('15만원 이상 배송비 무료 ' + ORDER_FORM.replace('배송비 0', '배송비 +4,000'), 4000),
        (ORDER_FORM.replace('배송비 0', ''), None),
    ],
)
def test_order_form_read_ship_fee(tmp_path: Path, text: str, fee: int | None) -> None:
    runner = tmp_path / 'run.js'
    runner.write_text(RUNNER, encoding='utf-8')
    out = subprocess.run(
        [NODE, str(runner), str(SCRIPTS / 'rexmonde_bundle_cart.js'), json.dumps({'mode': 'read'}), text, '[]'],
        capture_output=True,
        text=True,
        encoding='utf-8',
        check=False,
    )
    assert out.returncode == 0, out.stderr
    r = json.loads(out.stdout.strip().splitlines()[-1])
    assert r['ok'] is True and r['cnt'] == 2 and r['total'] == 180320, r
    assert r['ship_fee'] == fee, r


@pytest.mark.parametrize(
    'name', ['rexmonde_bundle_cart', 'rexmonde_basket_check', 'rexmonde_price_read', 'checkout_enter_rexmonde']
)
def test_description_fits_app_limit(name: str) -> None:
    """앱 save_script 는 description 240자 초과를 거부한다."""
    index = json.loads((SCRIPTS / 'index.json').read_text(encoding='utf-8'))
    assert len(next(x for x in index if x['name'] == name)['description']) <= 240
