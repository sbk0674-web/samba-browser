import json
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / 'site-scripts' / 'cm29_coupon_download.js'

# 저장 스크립트를 가짜 page·tabs 로 돌린다. pages[0] = 상품 화면, pages[1] = 쿠폰 창
RUNNER = r'''
const fs = require('fs')
const source = fs.readFileSync(process.argv[1], 'utf8')
const pages = JSON.parse(process.argv[2])
let state = 0
const clicks = []
// 실제 앱처럼 query 없는 읽기는 화면 요소 일부만 준다 — '@query' 로 시작하는 줄은 query 로 찾아야 나온다
const page = {
  get: async (o) => ({
    tree: pages[state].split('\n')
      .filter((l) => (o && o.query ? l.includes(o.query) : !l.startsWith('@query ')))
      .map((l) => l.replace('@query ', '')).join('\n'),
  }),
  click: async (id) => { clicks.push(id); state = id === 33 ? 1 : id === 90 ? 2 : state },
}
const tabs = { list: async () => [], open: async () => {}, close: async () => {} }
const Run = Object.getPrototypeOf(async function () {}).constructor
new Run('args', 'page', 'tabs', 'sleep', source)({ sku: '3917093', profile: 'acc' }, page, tabs, async () => {})
  .then((r) => console.log(JSON.stringify({ ...r, clicks })))
  .catch((e) => { console.error(e); process.exit(1) })
'''


def run(pages: list[str]) -> dict[str, object]:
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js required')
    result = subprocess.run(
        [node, '-e', RUNNER, str(SCRIPT), json.dumps(pages)],
        capture_output=True, text=True, encoding='utf-8',
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_logged_in_page_without_logout_text_still_downloads_coupons():
    # 29CM 상품 화면에는 '로그아웃' 글자가 없다 — '보유중' 쿠폰·'보유 적립금 사용' 이 로그인 표시다(실기 2026-12-12)
    product = '[33] button "쿠폰받기"\n[39] button "보유중"\n[57] clickable "보유 적립금 사용"'
    sheet = '[90] button "쿠폰 모두 받기"'
    done = '[33] button "받은 쿠폰"\n[39] button "보유중"'
    out = run([product, sheet, done])
    assert out['ok'] is True
    assert out['clicked'] is True
    assert out['clicks'] == [33, 90]


def test_logged_out_page_clicks_nothing():
    out = run(['[5] button "로그인/회원가입"\n[33] button "쿠폰받기"'])
    assert out['ok'] is False
    assert out['clicks'] == []


def test_download_all_button_beyond_first_elements_is_found_by_query():
    # 쿠폰 창의 '쿠폰 모두 받기'는 요소 150개 밖(247번)이라 그냥 읽으면 안 보인다(실기 2026-12-12)
    product = '[33] button "쿠폰받기"\n[39] button "보유중"'
    sheet = '[47] button "받기"\n@query [90] button "쿠폰 모두 받기"'
    done = '[33] button "받은 쿠폰"\n[39] button "보유중"'
    out = run([product, sheet, done])
    assert out['clicks'] == [33, 90]
    assert out['note'] is None
