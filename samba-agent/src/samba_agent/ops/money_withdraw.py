"""무신사머니 잔액 알림이 나가면, 같은 계정의 무신사머니를 연결 계좌로 전액 인출한다.

사용자 2026-11-26: 알림이 뜬 경우 인출까지 실행. 모두 본인 계좌라 사고 위험 없음. 결제 진행 중인 창과 따로
별도 레인('money-withdraw')·별도 탭에서 독립으로 한다. 결제비밀번호는 앱의 fill_secret 이 키패드로 넣는다
(여기를 지나가지 않는다). 인출 가능 금액이 0원이면 누르지 않고 알리기만 한다.
SAMBA_MONEY_AUTO_WITHDRAW=1 일 때만 켜진다(money_alerts.observe 가 부른다).
"""

import json
import logging
import os
import re
import threading
import time
from collections.abc import Callable
from pathlib import Path

from samba_agent.bridge.client import BridgeClient, BridgeError

log = logging.getLogger(__name__)
LANE = 'money-withdraw'
TOOLS = ('run_js', 'find_elements', 'fill_secret', 'close_tab', 'list_tabs', 'switch_tab', 'get_page')
_LOCK = threading.Lock()  # 한 번에 한 계정씩 — 같은 앱·같은 키패드


def _auto_on() -> bool:
    """.env 의 SAMBA_MONEY_AUTO_WITHDRAW=1 확인 — pydantic 은 .env 를 os.environ 에 넣지 않아 직접 읽는다."""
    if os.environ.get('SAMBA_MONEY_AUTO_WITHDRAW') == '1':
        return True
    try:
        env = Path(__file__).resolve().parents[3] / '.env'
        for line in env.read_text(encoding='utf-8').splitlines():
            k, _, v = line.strip().partition('=')
            if k == 'SAMBA_MONEY_AUTO_WITHDRAW':
                return v.strip().strip('"').strip("'") == '1'
    except OSError:
        pass
    return False

OPEN_JS = r'''
const PROFILE = __PROFILE__
const out = {}
const id = (String(await tabs.open({url:'https://www.musinsa.com/mypage',profile:PROFILE})).match(/tab (\S+)/)||[])[1]
if (!id) return JSON.stringify({ok:false,why:'탭 열기 실패'})
out.tab = id
await tabs.switch(id)
try { await page.waitFor('무신사머니',10000) } catch(e) {}
let tr = String((await page.get({})).tree||'')
const m = tr.match(/^\[(\d+)\] button "무신사머니[^"]*"/m)
if (!m) return JSON.stringify({ok:false,tab:id,why:'마이페이지에서 무신사머니 버튼 없음(로그인 확인 필요)'})
await page.click(parseInt(m[1]))
try { await page.waitFor('머니 인출',12000) } catch(e) {}
await page.clickText('머니 인출')
await sleep(5000)
const tx = String((await page.get({})).tree||'').split('PAGE TEXT:')[1] || ''
const av = tx.match(/인출 가능 금액\s*([\d,]+)\s*원/)
const bank = tx.match(/(\S+은행|\S+뱅크)\s*\((\d{3,4})\)/)
out.ok = !!av
out.available = av ? Number(av[1].replace(/,/g,'')) : null
out.account_tail = bank ? bank[2] : null
out.bank = bank ? bank[1] : null
if (!av) out.why = '인출 화면 아님'
return JSON.stringify(out)
'''

# __AVAILABLE__ 는 인출 화면에서 읽은 인출 가능 금액(원, 정수). stage 로 어디서 멈췄는지 구분한다:
#   no_button·all_click_failed·amount_mismatch·go_click_rejected = 인출하기를 누르지 않았다
#   go_click_unknown = 인출하기 클릭 결과 불명(예외, 또는 'clicked but nothing changed') — 다시 누르지 않는다
#   clicked = 인출하기 클릭을 받아들였다(비밀번호 창은 파이썬이 따로 확인)
# 주의: 여기서 page.click 을 한 번 부르는 것과 앱(doClick)이 실제로 클릭한 횟수는 다르다. doClick 은 변화가 없으면
# 내부에서 다시 누를 수 있어, 이 코드가 재호출을 안 해도 '실제 클릭이 정확히 1번'이라고 말할 수 없다.
CLICK_JS = r'''
const AVAILABLE = __AVAILABLE__
const snap = async () => String((await page.get({interactive:1})).tree||'')
let tr = await snap()
// tr 은 화면이 바뀔 때마다 다시 읽는다 — 전액 클릭 뒤 버튼이 교체될 수 있어 옛 번호를 쓰지 않는다
const idOf = n => { const x = tr.match(new RegExp('^\\[(\\d+)\\] button "'+n+'"','m')); return x ? parseInt(x[1]) : 0 }
// page.click 의 거절 반환(error·refused·denied by user·no active tab 등)·예외는 실패로 본다. 반환이 없거나 그 밖의 문자열이면 받아들인 것
const rejected = r => (r && typeof r === 'object' && (r.ok === false || !!r.error)) || (typeof r === 'string' && /^\s*(error|refused|rejected|failed|blocked|denied|no active tab|not found|no such|stale|invalid)/i.test(r))
// 'clicked but nothing changed' = 앱이 내부에서 다시 눌렀을 수 있어 실제 클릭 여부·횟수를 알 수 없다
const nothingChanged = r => typeof r === 'string' && /clicked but nothing changed/i.test(r)
const say = r => String(typeof r === 'string' ? r : JSON.stringify(r)).slice(0, 80)
const all = idOf('전액')
if (!all || !idOf('인출하기')) return JSON.stringify({ok:false,stage:'no_button',why:'전액/인출하기 버튼 없음'})
let r1
try { r1 = await page.click(all) } catch (e) { return JSON.stringify({ok:false,stage:'all_click_failed',why:'전액 클릭 실패(예외): '+say(String(e))}) }
if (rejected(r1)) return JSON.stringify({ok:false,stage:'all_click_failed',why:'전액 클릭 거절: '+say(r1)})
await sleep(1200)
// 이전 화면 문구는 번호를 얻기 전에 읽는다 — 번호를 얻은 get 과 인출하기 클릭 사이에 page.get 을 넣지 않는다
const tx = String((await page.get({})).tree||'').split('PAGE TEXT:')[1] || ''
tr = await snap()
const go = idOf('인출하기')
if (!go) return JSON.stringify({ok:false,stage:'no_button',why:'전액 선택 뒤 인출하기 버튼이 사라짐(누르지 않음)'})
// 입력칸 금액 — 줄 앞의 [번호] 와 역할 이름을 떼고 숫자만 모은다. 읽을 수 있는데 인출 가능 금액이 없으면 보류
const vals = []
for (const ln of tr.split('\n')) {
  if (!/^\[\d+\]\s*(textbox|input|spinbutton|searchbox|combobox)\b/i.test(ln)) continue
  for (const m of ln.replace(/^\[\d+\]\s*\S+/, '').matchAll(/\d[\d,]*/g)) vals.push(Number(m[0].replace(/,/g,'')))
}
if (vals.length && !vals.includes(AVAILABLE)) {
  return JSON.stringify({ok:false,stage:'amount_mismatch',why:'입력 금액 '+vals.map(v=>v.toLocaleString('en-US')).join('/')+'원 ≠ 인출 가능 '+AVAILABLE.toLocaleString('en-US')+'원 (인출하기 누르지 않음)'})
}
// 여기서부터 인출하기 클릭까지 page.get 없음 — 위 snap() 이 마지막 읽기라 go 번호가 옛 번호가 되지 않는다
let r2
try { r2 = await page.click(go) } catch (e) { return JSON.stringify({ok:false,stage:'go_click_unknown',why:'인출하기 클릭 결과 불명(예외): '+say(String(e))}) }
if (rejected(r2)) return JSON.stringify({ok:false,stage:'go_click_rejected',why:'인출하기 클릭 거절: '+say(r2)})
if (nothingChanged(r2)) return JSON.stringify({ok:false,stage:'go_click_unknown',why:'인출하기 클릭 결과 불명(변화 없음 반환 — 앱 내부 재클릭 가능): '+say(r2)})
await sleep(2500)
return JSON.stringify({ok:true,stage:'clicked',checked:vals.length>0,before:tx.slice(0,200)})
'''

DONE_JS = r'''
await sleep(4000)
const tx = String((await page.get({})).tree||'').split('PAGE TEXT:')[1] || ''
return JSON.stringify({text:tx.slice(0,300), url:await page.url()})
'''


BALANCE_JS = r'''
const PROFILE = __PROFILE__
const id = (String(await tabs.open({url:'https://www.musinsa.com/mypage',profile:PROFILE})).match(/tab (\S+)/)||[])[1]
if (!id) return JSON.stringify({ok:false})
await tabs.switch(id)
try { await page.waitFor('무신사머니',10000) } catch(e) {}
await sleep(2000)
const tr = String((await page.get({})).tree||'')
const m = tr.match(/button \"무신사머니\s*([\d,]+)\s*원/)
return JSON.stringify({ok:!!m, tab:id, balance: m ? Number(m[1].replace(/,/g,'')) : null})
'''


WINDOW = 'withdraw'  # 주문처리 창(기본 창)과 떼어 낸 별도 앱 창 — 거기 탭 정리가 닿지 않는다(docs/bridge.md 다중 창)


class _WindowBridge(BridgeClient):
    def _headers(self) -> dict[str, str]:
        return {**super()._headers(), 'X-Samba-Window': WINDOW}

    def owned_window_id(self) -> int | None:
        """별칭 창(WINDOW)의 지금 번호 — GET /windows 로 읽기만 한다(창을 만들지 않는다). 없거나 기본 창이면 None."""
        r = self._client.get(f'{self._url}/windows', headers=self._headers())
        if r.status_code != 200:
            return None
        return _pick_window_id(r.json().get('windows'))

    def close_owned_window(self, window_id: int) -> str:
        """POST /windows/close — 앱이 번호·별칭이 둘 다 맞을 때만 닫는다. 결과 문자열(closed·not_found …)."""
        r = self._client.post(
            f'{self._url}/windows/close',
            headers=self._headers(),
            json={'id': window_id, 'name': WINDOW},
        )
        try:
            return str(r.json().get('result') or r.status_code)
        except ValueError:
            return str(r.status_code)


def _pick_window_id(windows: object) -> int | None:
    """창 목록에서 이 작업의 별칭 창 번호. 기본 창(주문처리)은 절대 고르지 않는다."""
    if not isinstance(windows, list):
        return None
    for w in windows:
        if isinstance(w, dict) and w.get('name') == WINDOW and not w.get('primary'):
            wid = w.get('id')
            if isinstance(wid, int) and not isinstance(wid, bool) and wid > 0:
                return wid
    return None


def _owned_window_id(c: BridgeClient) -> int | None:
    """전용 창 번호 조회. 브릿지가 지원하지 않거나(테스트 가짜·옛 앱) 실패하면 None — 인출 흐름은 막지 않는다."""
    fn = getattr(c, 'owned_window_id', None)
    if not callable(fn):
        return None
    try:
        v = fn()
        return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else None
    except Exception:  # noqa: BLE001
        return None


def _close_owned_window(c: BridgeClient, window_id: int | None) -> None:
    """끝난 뒤 전용 창을 닫는다. 정리 중에는 창을 만들지 않는다 — 도구 호출(X-Samba-Window)을 하지 않는다."""
    if window_id is None:
        return
    fn = getattr(c, 'close_owned_window', None)
    if not callable(fn):
        return
    try:
        res = fn(window_id)
        if res != 'closed':
            log.info('무신사머니 인출 창 #%s 닫지 않음: %s', window_id, res)
    except Exception as e:  # noqa: BLE001 — 창 정리 실패가 결과 보고를 막으면 안 된다
        log.warning('무신사머니 인출 창 닫기 실패: %s', type(e).__name__)


def _bridge() -> BridgeClient:
    token = os.environ.get('SAMBA_BRIDGE_TOKEN', '')
    port = os.environ.get('SAMBA_BRIDGE_PORT', '47811')
    if not token:
        from dotenv import dotenv_values

        env = dotenv_values(Path(__file__).resolve().parents[3] / '.env')
        token = str(env.get('SAMBA_BRIDGE_TOKEN') or '')
        port = str(env.get('SAMBA_BRIDGE_PORT') or port)
    return _WindowBridge(
        f'http://127.0.0.1:{port}', token, allowed=TOOLS, lane=LANE, busy_retries=150, busy_wait_s=1.0
    )


def _json(raw: str) -> dict:
    try:
        v = json.loads(raw)
        return v if isinstance(v, dict) else {}
    except ValueError:
        m = re.search(r'\{.*\}', raw, re.S)
        try:
            return json.loads(m.group(0)) if m else {}
        except ValueError:
            return {}


def _json_list(raw: str) -> list[dict]:
    try:
        v = json.loads(raw)
        return [t for t in v if isinstance(t, dict)] if isinstance(v, list) else []
    except ValueError:
        return []


def _balance_after(c: BridgeClient, account: str) -> str:
    """인출 뒤 마이페이지 무신사머니 잔액을 다시 읽는다(상품권 등 인출 불가분이 남아 있을 수 있음)."""
    t = None
    try:
        r = _json(c.call('run_js', code=BALANCE_JS.replace('__PROFILE__', json.dumps(account))).result)
        t = r.get('tab')
        if r.get('ok') and r.get('balance') is not None:
            return f'{int(r["balance"]):,}원'
        return '확인 못 함'
    except Exception:  # noqa: BLE001
        return '확인 못 함'
    finally:
        if t:
            try:
                c.call('close_tab', id=t)
            except Exception:  # noqa: BLE001
                pass


def _available_now(c: BridgeClient, account: str) -> int | None:
    """인출 화면을 새 탭으로 다시 열어 지금 '인출 가능 금액'을 읽는다(버튼은 누르지 않음). 못 읽으면 None."""
    t = None
    try:
        r = _json(c.call('run_js', code=OPEN_JS.replace('__PROFILE__', json.dumps(account))).result)
        t = r.get('tab')
        v = r.get('available')
        return int(v) if r.get('ok') and isinstance(v, int) and not isinstance(v, bool) else None
    except Exception:  # noqa: BLE001 — 확인 실패는 '확인 못 함'으로 남길 뿐 결과를 막지 않는다
        return None
    finally:
        if t:
            try:
                c.call('close_tab', id=t)
            except Exception:  # noqa: BLE001
                pass


def withdraw_all(account: str, bridge: BridgeClient | None = None) -> str:
    """한 계정을 전액 인출하고 슬랙에 남길 한 줄 결과를 돌려준다. 예외는 문구로 바꾼다."""
    c = bridge or _bridge()
    tab = None
    window_id: int | None = None
    try:
        raw_open = c.call('run_js', code=OPEN_JS.replace('__PROFILE__', json.dumps(account))).result
        r = _json(raw_open)
        # 첫 호출이 전용 창을 만들거나 찾은 직후 번호를 잡아 둔다 — 끝에 바로 이 창만 닫는다
        window_id = _owned_window_id(c)
        tab = r.get('tab')
        if not r.get('ok'):
            # [2026-12-15] '출금 못 함: 알 수 없음'만 와서 원인을 못 봤다 — 응답 앞부분을 같이 남긴다
            why = r.get('why') or f'인출 화면 응답 해석 못 함: {str(raw_open)[:80]}'
            return f'⚠️ {account} 출금 못 함: {why}'
        avail = r.get('available') or 0
        dest = f'{r.get("bank") or "연결계좌"}({r.get("account_tail") or "?"})'
        if avail <= 0:
            return f'ℹ️ {account} 출금 안 함: 인출 가능 금액 0원 (연결계좌 {dest})'
        # 인출하기는 이 호출 한 번에서만 누른다 — 어느 단계에서 멈추든 다시 누르지 않고 사람에게 넘긴다
        r2 = _json(c.call('run_js', code=CLICK_JS.replace('__AVAILABLE__', str(int(avail)))).result)
        # [2026-12-15] 클릭 결과 불명(겹친 창 등)·응답 못 읽음도 바로 포기하지 않고 비밀번호 창이 떴는지 본다.
        # 돈은 비밀번호를 넣어야만 나간다 — 창이 떴으면 클릭은 된 것이라 그대로 진행하고,
        # 안 떴으면 돈이 안 나간 것이 확실하니 '확인 필요' 대신 '안 나감, 다음 결제 뒤 다시'로 알린다.
        unsure = (not r2) or r2.get('stage') == 'go_click_unknown'
        if not unsure and not r2.get('ok'):
            return f'⚠️ {account} 출금 못 함: {r2.get("why") or "알 수 없음"}'
        # 비밀번호 키패드는 ePAY(niceepay) 팝업 창에 뜬다 — 그 창으로 옮겨 앱이 키패드를 누르게 한다
        popup = None
        for _ in range(20):
            tabs = _json_list(c.call('list_tabs').result)
            popup = next((t for t in tabs if t.get('kind') == 'popup' and t.get('openerId') == tab), None)
            if popup:
                break
            time.sleep(1)
        if not popup:
            if unsure:
                why = (r2 or {}).get('why') or '클릭 단계 응답을 읽지 못함'
                return (
                    f'⚠️ {account} 출금 안 됨(돈 안 나감): {why} → 비밀번호 창이 안 떠 인출되지 않음'
                    ' · 다음 결제 뒤 다시 시도'
                )
            # 클릭은 받아들여졌는데 창이 안 뜬 경우 — 비밀번호를 안 넣었으니 돈은 안 나갔다(다시 누르지 않는다)
            return (
                f'⚠️ {account} 출금 비밀번호 창이 안 뜸(인출하기 클릭은 됨 · 비밀번호 안 넣어 돈 안 나감'
                ' · 다음 결제 뒤 다시 시도)'
            )
        c.call('switch_tab', id=popup['id'])
        time.sleep(2)
        found = c.call('find_elements', query='가상키패드').result
        m = re.search(r'\[(\d+)\]', found)
        out = c.call(
            'fill_secret',
            elementId=int(m.group(1)) if m else 0,
            itemType='password',
            provider='site',  # 무신사머니(사이트 자체 결제) 비밀번호
            accountLabel=account,
        ).result
        if out.lstrip().lower().startswith(('handoff', 'refused', 'ambiguous', 'account not found', 'error')):
            return f'⚠️ {account} 출금 비밀번호 입력 실패(사람 확인 필요): {out[:80]}'
        time.sleep(3)
        try:
            c.call('switch_tab', id=tab)
        except BridgeError:
            pass
        r3 = _json(c.call('run_js', code=DONE_JS).result)
        text = str(r3.get('text') or '')
        ok = bool(re.search(r'완료|인출이 (신청|접수)|성공', text))
        # [2026-12-15] 완료 문구·입력칸 금액을 못 읽어 ❓·'이용내역 확인 필요'가 거의 매번 붙었다.
        # 인출 화면을 다시 열어 '인출 가능 금액'으로 결과를 확정한다(읽기만 함, 누르지 않음).
        left = _available_now(c, account)
        if left is not None and left < avail:
            head, tail = '✅', f' (인출 확인: 인출 가능 금액 {avail:,}원 → {left:,}원)'
        elif left is not None and left >= avail and not ok:
            head, tail = '⚠️', f' — 인출 안 된 것으로 보임(인출 가능 금액 {left:,}원 그대로 · 다음 결제 뒤 다시 시도)'
        else:
            head = '✅' if ok else '❓'
            tail = '' if ok else ' (완료 문구 확인 못 함 — 이용내역 확인 필요)'
            if (r2 or {}).get('checked') is False:
                tail += ' (입력 금액 확인 못 함 — 이용내역 확인 필요)'
        rest = _balance_after(c, account)
        return f'{head} {account} 무신사머니 {avail:,}원 → {dest} 인출{tail} · 인출 후 잔액 {rest}'
    except BridgeError as e:
        return f'⚠️ {account} 출금 중단: {e}'
    except Exception as e:  # noqa: BLE001 — 출금 실패가 알림·결제를 막으면 안 된다
        log.warning('무신사머니 인출 실패: %s', type(e).__name__)
        return f'⚠️ {account} 출금 중단: {type(e).__name__}'
    finally:
        # 정리 중에는 창을 만들지 않는다 — 별칭 창이 이미 사라졌는데 close_tab(X-Samba-Window)을 부르면
        # 앱이 그 별칭으로 새 창을 만든다. 잡아 둔 창이 그대로 있을 때만 탭 닫기 도구를 부른다
        current = _owned_window_id(c)
        window_gone = window_id is not None and current != window_id
        if tab and not window_gone:
            try:
                c.call('close_tab', id=tab)
            except Exception:  # noqa: BLE001
                pass
        # 첫 호출 도중 예외가 났으면 번호를 못 잡았다 — 읽기만 하는 목록에서 찾은 번호를 쓴다(만들지 않음)
        if window_id is None:
            window_id = current
        if window_gone:
            log.info('무신사머니 인출 창 #%s 이 이미 없음 — 닫지 않음', window_id)
        else:
            _close_owned_window(c, window_id)


def withdraw_after_alert(account: str, send: Callable[[str], object]) -> None:
    with _LOCK:
        msg = withdraw_all(account)
    try:
        send(f'💸 무신사머니 출금 결과\n{msg}')
    except Exception as e:  # noqa: BLE001
        log.warning('무신사머니 인출 결과 전송 실패: %s', type(e).__name__)


def start_after_alert(account: str, send: Callable[[str], object]) -> None:
    if not _auto_on():
        return
    threading.Thread(
        target=withdraw_after_alert, args=(account, send), name='money-withdraw', daemon=True
    ).start()


_RUNNING: set[str] = set()
_LAST: dict[str, float] = {}
MIN_GAP_S = 120.0  # 같은 계정은 2분 안에 다시 확인하지 않는다(결제가 연달아 끝나도 한 번만)


def _check_and_withdraw(account: str, send: Callable[[str], object]) -> None:
    try:
        with _LOCK:
            msg = withdraw_all(account)
        # 0원이라 건너뛴 경우(ℹ️)는 조용히 — 출금했거나 문제가 있을 때만 슬랙에 남긴다
        if not msg.startswith('ℹ️'):
            try:
                send(f'💸 무신사머니 출금 결과\n{msg}')
            except Exception as e:  # noqa: BLE001
                log.warning('무신사머니 인출 결과 전송 실패: %s', type(e).__name__)
    finally:
        _RUNNING.discard(account)
        _LAST[account] = time.monotonic()


def start_after_payment(account: str, send: Callable[[str], object]) -> None:
    if not _auto_on():
        return
    if account in _RUNNING or time.monotonic() - _LAST.get(account, -1e9) < MIN_GAP_S:
        return
    _RUNNING.add(account)
    threading.Thread(
        target=_check_and_withdraw, args=(account, send), name='money-withdraw', daemon=True
    ).start()
