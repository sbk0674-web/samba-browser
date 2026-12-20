"""무신사 결제창 진입 스크립트의 주문서 대조 — 'M · KR 95' 주문서는 글자만 보인다.

실기 2026-12-17 21315239755113299: 주문서 '블랙 M' 인데 'size 95/95 not in order form' 으로 결제창을 열지 못했다.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / 'site-scripts' / 'checkout_enter_musinsa.js'
NAME = '뉴에라 바시티 자켓 로스앤젤레스 다저스 재킷 검정 [블랙 M · KR 95]'
ITEM = '뉴에라 MLB LA다저스 스타디움 재킷 블랙 '

# 대조 함수(mismatch)만 잘라 실행한다
HARNESS = r"""
const source=require('fs').readFileSync(process.argv[1],'utf8');
const body=source.slice(source.indexOf('const GEN'),source.indexOf('// 1)'));
const head="const nz=s=>String(s||'').replace(/\\s+/g,' ').trim(),lc=s=>nz(s).toLowerCase();";
const run=new Function('ex','seg',head+body+'return mismatch(seg,"");');
console.log(JSON.stringify(run(...JSON.parse(process.argv[2]))));
"""


def mismatch(option: str, selected: str, seg: str) -> str | None:
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js required for saved browser script test')
    ex = {'name': NAME, 'option': option, 'selected': selected}
    done = subprocess.run(
        [node, '-e', HARNESS, str(SCRIPT), json.dumps([ex, seg], ensure_ascii=False)],
        capture_output=True,
        text=True,
        encoding='utf-8',
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_letter_only_sheet_passes_for_kr_order() -> None:
    assert mismatch('블랙 M · KR 95', '블랙 M 95', ITEM + 'M') is None


@pytest.mark.parametrize(
    'seg',
    [
        ITEM + 'S',  # 다른 글자
        ITEM + 'M · 100',  # 글자 뒤에 다른 치수가 보인다
        ITEM + 'XL',
    ],
)
def test_other_size_is_blocked(seg: str) -> None:
    assert mismatch('블랙 M · KR 95', '블랙 M 95', seg) is not None


def test_number_only_order_still_needs_number() -> None:
    assert mismatch('블랙 KR 95', '블랙 M', ITEM + 'M') is not None


def test_saved_script_fits_app_limit() -> None:
    assert len(SCRIPT.read_text(encoding='utf-8')) <= 8000


def _mismatch_named(name: str, option: str, selected: str, seg: str) -> str | None:
    global NAME
    saved, NAME = NAME, name
    try:
        return mismatch(option, selected, seg)
    finally:
        NAME = saved


YONEX = '요넥스 다크 그린 남녀공용 플리스 재킷'
YONEX_SEG = '요넥스 253JJ009U 다크 그린 공용 전면 포켓 플리스 자켓 DG095'


def test_color_code_with_zero_padded_size_passes() -> None:
    # 실기 2026-12-20 21315241169173299: 주문 '다크 그린 95' · 주문서 'DG095' 인데 'size 95 not in order form'
    assert _mismatch_named(YONEX, '다크 그린 95', 'DG095', YONEX_SEG) is None


@pytest.mark.parametrize('seg', [YONEX_SEG.replace('DG095', 'DG100'), YONEX_SEG.replace('DG095', 'DG0105')])
def test_color_code_other_size_is_blocked(seg: str) -> None:
    assert _mismatch_named(YONEX, '다크 그린 95', 'DG095', seg) is not None
