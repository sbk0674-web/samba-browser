"""무신사 상품 스냅샷 스크립트 — 색 낱말 순서가 뒤집힌 색 이름도 같은 색으로 고른다.

실기 2026-12-12 21315237572013299: 주문 '스톤 그레이 M' ↔ 무신사 색 선택지 ['그레이스톤', '샌드리프트'].
색을 못 골라 사이즈 칸이 안 열렸고 옵션이 [] 로 읽혀 '옵션 불일치 []' 로 세 번 멈췄다(실제로는 M 품절).
"""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(
    os.environ.get('MUSINSA_SNAPSHOT_SCRIPT')
    or Path(__file__).parents[1] / 'site-scripts' / 'musinsa_product_snapshot.js'
)

# 색 이름 판정(ch)만 잘라 실행한다
HARNESS = r"""
const source=require('fs').readFileSync(process.argv[1],'utf8');
const body=source.slice(source.indexOf('let A='),source.indexOf('KM={')).replace(/,\s*$/,';');
// P = 스크립트 앞줄의 '마지막 낱말' 도우미
const run=new Function('args','const P=s=>s.split(/\\s+/).pop();'+body+'return args.names.filter(n=>ch(n));');
console.log(JSON.stringify(run(JSON.parse(process.argv[2]))));
"""


def matched(size: str, names: list[str]) -> list[str]:
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js required for saved browser script test')
    payload = json.dumps({'size': size, 'names': names}, ensure_ascii=False)
    done = subprocess.run(
        [node, '-e', HARNESS, str(SCRIPT), payload],
        capture_output=True,
        text=True,
        encoding='utf-8',
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_reversed_color_words_match_same_color() -> None:
    assert matched('스톤 그레이 M', ['그레이스톤', '샌드리프트']) == ['그레이스톤']


@pytest.mark.parametrize(
    ('size', 'name'),
    [('스톤 그레이 M', '스톤베이지'), ('스톤 그레이 M', '그레이시'), ('샌드 M', '샌드샌드')],
)
def test_other_color_does_not_match(size: str, name: str) -> None:
    assert matched(size, [name]) == []


def test_saved_script_fits_app_limit() -> None:
    assert len(SCRIPT.read_text(encoding='utf-8')) <= 8000
