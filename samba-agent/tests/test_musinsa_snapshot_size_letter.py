"""무신사 상품 스냅샷 스크립트 — 주문에 글자 사이즈가 있으면 KR 숫자 변환표보다 글자가 우선이다.

실기 2026-12-17 21315239755113299: 주문 '블랙 M · KR 95' 인데 'KR 95 = S' 표로 S 를 담았다. 이 상품(뉴에라)의
품질표시 라벨은 90(S) 라 95 는 M 이다. 결제 직전 대조가 ['M'] ↔ ['M','S'] 로 막았다.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / 'site-scripts' / 'musinsa_product_snapshot.js'

# 'let A=' 부터 숫자 → 글자 환산(KM)까지만 잘라 실행한다
HARNESS = r"""
const source=require('fs').readFileSync(process.argv[1],'utf8');
const body=source.slice(source.indexOf('let A='),source.indexOf('cs=nm=>')).replace(/,\s*$/,';');
const run=new Function('args','const P=s=>s.split(/\\s+/).pop();'+body+'return KM||null;');
console.log(JSON.stringify(run(JSON.parse(process.argv[2]))));
"""


def letter_for(size: str) -> str | None:
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js required for saved browser script test')
    done = subprocess.run(
        [node, '-e', HARNESS, str(SCRIPT), json.dumps({'size': size}, ensure_ascii=False)],
        capture_output=True,
        text=True,
        encoding='utf-8',
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


@pytest.mark.parametrize(
    ('size', 'letter'),
    [
        ('블랙 M · KR 95', 'm'),  # 실기 — S 를 담던 주문
        ('블랙 L · KR 100', 'l'),
        ('XL · KR 105', 'xl'),
        ('네이비 XXL · KR 115', '2xl'),
    ],
)
def test_order_letter_beats_number_table(size: str, letter: str) -> None:
    assert letter_for(size) == letter


def test_number_only_order_still_uses_table() -> None:
    assert letter_for('블랙 KR 100') == 'm'


@pytest.mark.parametrize('size', ['블랙 M', 'S-M', 'Black 05(M)'])
def test_order_without_kr_number_is_not_mapped(size: str) -> None:
    assert letter_for(size) is None


# 'if(cs(P(sel)))' 부터 결제수단 읽기 앞까지 — 담긴 옵션에 주문 치수를 덧붙이는 부분
APPEND = r"""
const source=require('fs').readFileSync(process.argv[1],'utf8');
const body=source.slice(source.indexOf('if(cs(P(sel)))'),source.indexOf('let ms='));
const run=new Function('sel','KM','oz','A',
  'const P=s=>s.split(/\\s+/).pop(),nz=s=>s.toLowerCase().replace(/[\\s_·()-]/g,""),cs=()=>0;let op=["S","M"];'
  +body+'return sel;');
console.log(JSON.stringify(run(...JSON.parse(process.argv[2]))));
"""


@pytest.mark.parametrize(
    ('sheet', 'out'),
    [
        ('M', 'M 95'),
        ('블랙 M', '블랙 M 95'),  # 2단 옵션 주문서 — 치수를 안 붙이면 '95 가 주문서에 없다'로 막힌다
        ('화이트 M', '화이트 M 95'),  # 색 이름은 덧붙이지 않는다(색 대조가 가려지지 않게)
        ('블랙 S', '블랙 S'),
    ],
)
def test_sheet_option_gets_number_only_when_letter_matches(sheet: str, out: str) -> None:
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js required for saved browser script test')
    done = subprocess.run(
        [node, '-e', APPEND, str(SCRIPT), json.dumps([sheet, 'm', '95', '블랙 M · KR 95'])],
        capture_output=True,
        text=True,
        encoding='utf-8',
    )
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == out
