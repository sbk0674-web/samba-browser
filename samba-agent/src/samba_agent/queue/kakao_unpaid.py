"""카카오페이 미승인 주문이 정말 결제되지 않았는지 롯데온 주문내역으로 확인한다(사장님 2026-12-23).

결제 시도 기록(pay_guard)은 승인 요청 직전에 남고, 미승인이면 `attempted` 로 남아 큐가 그 주문을 막는다.
그래서 "1시간 뒤 자동 재요청" 이 실제로는 나가지 않았다(실기 2026-12-23 3488982910 2918589234).
주문내역을 읽어 안 산 것이 확실할 때만 잠금을 푼다. 조금이라도 모르면 잠금을 유지한다.
"""

import json
import re
import sqlite3
from collections.abc import Callable
from pathlib import Path

from samba_agent.queue import pay_guard

SOURCE = 'LOTTEON'
LANE = 'kakao-unpaid-check'
# 주문내역 한 건의 머리: '2026년 12월 23일 2026122310341738' — 상품명·송장번호의 숫자를 주문번호로 잘못 읽지 않게 날짜와 붙은 것만
_ORDER = re.compile(r'20\d\d년\s*\d{1,2}월\s*\d{1,2}일\s*(20\d{14})(?!\d)')
# 모양이 달라도 주문번호로 보이는 숫자 — 하나라도 주인을 모르면 잠금을 유지한다
_NUMBER = re.compile(r'(?<!\d)20\d{14}(?!\d)')

_LIST_JS = r"""const own=(String(await tabs.open({profile:__PROFILE__,url:'https://www.lotteon.com/p/order/mylotte/orderDeliveryList'})).match(/tab (\S+)/)||[])[1];
try{
 if(!own)return JSON.stringify({text:''});
 await tabs.switch(own);
 let text='';
 for(let i=0;i<10;i++){
  await sleep(2000);
  text=String((await page.get({})).tree||'').split('PAGE TEXT:')[1]||'';
  if(/20\d\d년\s*\d+월\s*\d+일\s*20\d{14}/.test(text))break;
 }
 return JSON.stringify({text});
}finally{if(own)await tabs.close(own).catch(()=>{});}"""


def make_order_list_reader(bridge) -> Callable[[str], str]:
    """그 계정의 롯데온 주문내역 글을 읽는 함수. 하네스 본 창과 다른 레인에서 새 탭으로 읽고 닫는다."""
    from samba_agent.ops.source_audit import run_js_json

    lane = bridge.scoped(['run_js']).with_lane(LANE)

    def read(account: str) -> str:
        code = _LIST_JS.replace('__PROFILE__', json.dumps(account))
        return str(run_js_json(lane.call('run_js', code=code, safety='no_pay').result).get('text') or '')

    return read


def decide(page: str, attempt: dict, paid: list[dict]) -> tuple[bool, str]:
    """(미결제 확실, 근거). paid = 결제 확정된 롯데온 시도들(account·source_order_no·resolved_at).

    롯데온 주문번호는 앞 8자리 날짜 + 전체 순번이라 뒤에 산 주문일수록 크다. 이 시도 직전에 결제한 주문번호를
    기준선으로 삼아, 그보다 뒤에 생긴 주문이 모두 다른 결제 시도의 것이면 이 시도는 결제되지 않았다.
    """
    listed = set(_ORDER.findall(page))
    if not listed:
        return False, '주문내역을 못 읽음'
    owner = {str(p['source_order_no']): p for p in paid}
    if not any(n in owner and owner[n]['account'] == attempt['account'] for n in listed):
        return False, '이 계정의 주문내역인지 확인 못 함'
    before = [n for n, p in owner.items() if re.fullmatch(r'20\d{14}', n) and str(p['resolved_at'] or '~') < attempt['at']]
    if not before:
        return False, '비교할 이전 주문 없음'
    base = max(before)
    if min(listed) > base:
        return False, '주문내역이 결제 시도 전까지 보이지 않음'
    strange = [n for n in listed | set(_NUMBER.findall(page)) if n > base and n not in owner]
    if strange:
        return False, f'주인을 모르는 주문 {len(strange)}건이 있음'
    return True, f'롯데온 주문내역 {len(listed)}건 확인, 시도 뒤 새 주문은 모두 다른 주문 것'


def release_if_unpaid(job, path: Path | str, read_list: Callable[[str], str] | None) -> tuple[bool, str]:
    """잠긴 결제 시도가 없거나, 미결제가 확실해 풀었으면 True. 나머지는 False(잠금 유지)."""
    attempt = pay_guard.unresolved(job.order_no, job.wave_id, path)
    if attempt is None:
        return True, ''
    if str(attempt['source'] or '').upper() != SOURCE or not attempt['account'] or read_list is None:
        return False, '주문내역 자동 확인 대상 아님'
    page = read_list(str(attempt['account']))
    conn = pay_guard.connect(path)
    try:
        # 화면을 읽은 뒤에 가져온다 — 읽는 사이 다른 주문이 결제돼도 주인을 알 수 있다
        paid = [
            dict(r)
            for r in conn.execute(
                "SELECT account, source_order_no, resolved_at FROM pay_attempts "
                "WHERE state='paid' AND source_order_no IS NOT NULL AND upper(source)=?",
                (SOURCE,),
            )
        ]
    finally:
        conn.close()
    unpaid, why = decide(page, attempt, paid)
    if not unpaid:
        return False, why
    try:
        pay_guard.resolve(
            int(attempt['id']),
            'unpaid_confirmed',
            note=f'자동: 카카오페이 미승인, {why}',
            path=path,
            expected_order=(attempt['order_no'], attempt['wave_id']),
            confirmed_unpaid=True,
        )
    except (ValueError, RuntimeError, sqlite3.Error) as exc:
        return False, f'잠금 해제 실패: {type(exc).__name__}'
    return True, why
