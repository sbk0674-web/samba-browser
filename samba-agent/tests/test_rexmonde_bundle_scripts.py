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
    'name', ['rexmonde_bundle_cart.js', 'rexmonde_price_read.js', 'checkout_enter_rexmonde.js']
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
    assert {'rexmonde_bundle_cart', 'rexmonde_price_read', 'checkout_enter_rexmonde'} <= names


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
