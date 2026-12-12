"""29CM 저장 스크립트의 로그인 판정 — 비로그인 상품 화면에도 '보유 적립금 사용'이 보인다.

실기 2026-12-12 21315237697083299: 로그아웃 상태 프로필에서 그 글자만 보고 로그인으로 판정해 '바로 구매하기'를 눌렀고,
로그인 창이 떠 주문서로 못 넘어가 '모든 계정에서 살 수 없다'가 됐다. 비로그인 화면은 '첫 구매가'를 보여 준다.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).parents[1] / 'site-scripts'

GUEST = (
    '[30] button "쿠폰받기"\n[42] clickable "보유 적립금 사용"\n[193] button "구매하기"\n'
    'PAGE TEXT: 149,000원 51% 73,350원 쿠폰받기 58% 62,350원 첫 구매가 중복 쿠폰 적용 나의 구매 가능 가격 '
    '구매 적립금 최대 1,210원'
)

RUNNER = r'''
const fs = require('fs')
const source = fs.readFileSync(process.argv[1], 'utf8')
const tree = process.argv[2]
const clicks = []
const page = {
  get: async () => ({ tree }),
  click: async (id) => { clicks.push(id) },
  waitFor: async () => true,
  url: async () => 'https://www.29cm.co.kr/products/4335318',
}
const tabs = {
  list: async () => [], open: async () => 'ok: tab t1', switch: async () => {}, close: async () => {},
}
const Run = Object.getPrototypeOf(async function () {}).constructor
new Run('args', 'page', 'tabs', 'sleep', source)(
  { sku: '4335318', profile: 'acc', size: '235' }, page, tabs, async () => {},
).then((r) => console.log(JSON.stringify({ ...r, clicks })))
  .catch((e) => { console.error(e); process.exit(1) })
'''


def run(script: str, tree: str) -> dict[str, object]:
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js required')
    result = subprocess.run(
        [node, '-e', RUNNER, str(SCRIPTS / script), tree],
        capture_output=True, text=True, encoding='utf-8', timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_snapshot_reports_login_required_on_guest_page():
    out = run('cm29_product_snapshot.js', GUEST)
    assert out['error'] == 'login_required'
    assert out['clicks'] == []


def test_quick_price_hides_first_purchase_price_on_guest_page():
    out = run('cm29_quick_price.js', GUEST)
    assert out['logged_in'] is False
    assert out['my_price'] is None


def test_coupon_download_clicks_nothing_on_guest_page():
    out = run('cm29_coupon_download.js', GUEST)
    assert out['ok'] is False
    assert out['clicks'] == []


def test_snapshot_fits_app_save_limit():
    # 앱 저장 스크립트 한도(8,000자)
    assert len((SCRIPTS / 'cm29_product_snapshot.js').read_text(encoding='utf-8')) <= 8000
