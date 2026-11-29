r"""notify_andrew.py — 막힌 주문(결제 전)이 생기면 즉시 andrew 를 깨운다. 예약 작업이 1분마다 1회 실행한다.

1) 새로 막힌 결제 전 주문을 찾는다(autofix 가 시킬 수 있는 것과 같은 기준 — 결제 후·미확정·일본·로그인·마진·확정 품절은 제외).
2) supervisor/andrew_inbox.jsonl 에 적는다(andrew 정기 점검도 읽을 수 있다).
3) supervisor/andrew_notify.json 에 {"url": "...", "secret": "..."} 가 있으면 andrew 의 Hermes 웹훅으로 보낸다(github 서명 방식).
   없으면 보내지 않는다 — 서버에 웹훅을 만든 뒤 이 파일을 채우면 켜진다.
같은 (잡, 멈춘 시각)은 한 번만 알린다. 고치는 일은 하지 않는다 — andrew 가 autofix_run.py 로 시킨다.
"""
import hashlib
import hmac
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import autofix_watch as aw  # noqa: E402

CONF = HERE / 'andrew_notify.json'
INBOX = HERE / 'andrew_inbox.jsonl'
SENT = HERE / 'andrew_notify_state.json'


def send(conf: dict, payload: dict) -> str:
    import httpx  # noqa: PLC0415

    body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    sig = 'sha256=' + hmac.new(str(conf['secret']).encode(), body, hashlib.sha256).hexdigest()
    r = httpx.post(
        str(conf['url']),
        content=body,
        headers={'Content-Type': 'application/json', 'X-Hub-Signature-256': sig, 'X-GitHub-Event': 'harness_stuck'},
        timeout=20,
    )
    return f'{r.status_code}'


def main() -> int:
    sent = aw.load_json(SENT, {})
    conf = aw.load_json(CONF, {})
    new = []
    for order_no, jid, agent, reason, category in aw.list_candidates({}):
        key = f'{jid}'
        if sent.get(order_no) == key:
            continue
        new.append((order_no, jid, agent, reason, category))
    for order_no, jid, agent, reason, category in new:
        payload = {
            'event': 'harness_stuck',
            'order_no': order_no,
            'category': category,
            'agent': agent,
            'reason': reason[:300],
            'how': 'SUPERVISOR.md 3-2 — run.sh autofix_run.py <order_no> 로 Claude 에게 수리를 시킨다(--status 로 확인)',
        }
        result = 'no-config'
        if conf.get('url') and conf.get('secret'):
            try:
                result = send(conf, payload)
            except Exception as e:  # noqa: BLE001
                result = f'err:{type(e).__name__}'
        with open(INBOX, 'a', encoding='utf-8') as f:
            f.write(json.dumps({'at': aw.now_utc().isoformat(), **payload, 'sent': result}, ensure_ascii=False) + '\n')
        if result.startswith('2') or result == 'no-config':
            sent[order_no] = f'{jid}'  # 설정이 없을 때도 쌓이지 않게 기록한다(설정 뒤에는 새 막힘만 알린다)
        print(order_no, category, result)
    SENT.write_text(json.dumps(sent, ensure_ascii=False, indent=1), encoding='utf-8')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
