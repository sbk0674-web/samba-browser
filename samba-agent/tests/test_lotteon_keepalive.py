# 롯데온 주문 프로필 로그인 세션 유지 — 작업 사이에 90분마다 홈을 한 번 열어 로그인이 살아 있는지 본다
# (실기 2026-12-02 760223811616771: 롯데온을 6.5시간 안 쓴 밤사이 서버 세션이 끝나 '기존 로그인 미확인'으로 멈췄다)
import json
import logging

from samba_agent.ops.lotteon_keepalive import INTERVAL_S, RETRY_S, LotteonKeepalive
from samba_agent.queue.worker import Worker, WorkerDeps

ALIVE = '{"signed_in": true, "ms": 1800}'
DEAD = '{"signed_in": false, "ms": 8300}'


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def make(answers: list[object], profiles: tuple[str, ...] = ('acct1',)):
    calls: list[str] = []
    clock = Clock()

    def run_js(code: str) -> str:
        calls.append(code)
        a = answers.pop(0) if answers else ALIVE
        if isinstance(a, Exception):
            raise a
        return str(a)

    return LotteonKeepalive(run_js, profiles, clock=clock), calls, clock


def test_기동_뒤_첫_틈에_한_번_열고_90분_안에는_다시_열지_않는다():
    keep, calls, clock = make([ALIVE])
    keep()
    assert len(calls) == 1
    assert keep.last == {'acct1': True}
    clock.t += INTERVAL_S - 1
    keep()
    assert len(calls) == 1
    clock.t += 2
    keep()
    assert len(calls) == 2


def test_주문_프로필로_홈을_새로_열고_아무것도_입력하지_않는다():
    keep, calls, _ = make([ALIVE], profiles=('acct"1',))
    keep()
    code = calls[0]
    assert 'const profile=' + json.dumps('acct"1') + ';' in code
    assert "tabs.open({url:'https://www.lotteon.com/',profile})" in code
    assert 'tabs.close(owned)' in code
    # 로그인 도구·입력·클릭이 없다(비밀번호는 사용자만 넣는다)
    for banned in ('page.click', 'page.fill', 'page.type', 'login(', 'password', 'Password'):
        assert banned not in code


def test_로그인이_끊겨_있으면_경고만_남기고_다음_주기에_다시_본다(caplog):
    keep, calls, clock = make([DEAD])
    with caplog.at_level(logging.WARNING):
        keep()
    assert keep.last == {'acct1': False}
    assert '로그인 끊김' in caplog.text
    assert '비밀번호는 넣지 않는다' in caplog.text
    clock.t += INTERVAL_S - 1
    keep()
    assert len(calls) == 1


def test_브릿지_호출이_실패해도_예외를_내지_않고_10분_뒤_다시_본다(caplog):
    keep, calls, clock = make([RuntimeError('브릿지가 계속 busy 다')])
    with caplog.at_level(logging.WARNING):
        keep()
    assert keep.last == {'acct1': None}
    assert '확인 못 함(RuntimeError)' in caplog.text
    clock.t += RETRY_S - 1
    keep()
    assert len(calls) == 1
    clock.t += 2
    keep()
    assert len(calls) == 2
    assert keep.last == {'acct1': True}


def test_화면이_안_떠_판정을_못_하면_10분_뒤_다시_본다(caplog):
    keep, calls, clock = make(['{"signed_in": null, "why": "no-header", "ms": 10400}'])
    with caplog.at_level(logging.WARNING):
        keep()
    assert keep.last == {'acct1': None}
    assert '판정 못 함(no-header)' in caplog.text
    clock.t += RETRY_S + 1
    keep()
    assert len(calls) == 2


def test_결과_앞에_페이지_알림_줄이_붙어도_읽는다():
    keep, _, _ = make(['page dialog: "잠시 후 다시 시도해 주세요"\n' + ALIVE])
    keep()
    assert keep.last == {'acct1': True}


def test_결과가_JSON_이_아니면_판정_못_함으로_둔다():
    keep, _, _ = make(['Error: page busy'])
    keep()
    assert keep.last == {'acct1': None}


def test_프로필이_없으면_아무것도_부르지_않는다():
    keep, calls, _ = make([], profiles=())
    keep()
    assert calls == []


class _EmptyQueue:
    def __init__(self, order: list[str]) -> None:
        self.order = order

    def claim(self):
        self.order.append('claim')


def _worker(hook, order: list[str]) -> Worker:
    return Worker(
        WorkerDeps(
            queue=_EmptyQueue(order),  # type: ignore[arg-type]
            graph=object(),
            version='v-test',
            report=lambda job, msg: None,
            parse_order=lambda job: None,  # type: ignore[arg-type,return-value]
            between_jobs=hook,
        )
    )


def test_워커는_큐를_집기_전에_작업_사이_일을_부른다():
    order: list[str] = []
    assert _worker(lambda: order.append('between'), order).tick() is None
    assert order == ['between', 'claim']


def test_작업_사이_일이_예외를_내도_큐는_집는다():
    order: list[str] = []

    def boom() -> None:
        raise RuntimeError('세션 유지 고장')

    assert _worker(boom, order).tick() is None
    assert order == ['claim']
