"""구매 done과 분리한 SSG 선물 재검증. 구매·결제 그래프를 다시 실행하지 않는다."""

import importlib.util
import json
import logging
import os
import re
import threading
import time
from collections.abc import Callable
from contextlib import ExitStack, contextmanager

from samba_agent.agents.base import split_page_dialogs
from samba_agent.agents.source_detail import detail_check, detail_script
from samba_agent.ops.masking import mask_text
from samba_agent.ops.ssg_gift_accept import gift_order_of, source_order_no_of
from samba_agent.queue.db import GIFT_FOLLOWUP_KEY, Job, JobQueue


class GiftFollowupStopped(ValueError):
    """취소·반품·만료 주문에는 수락 동작을 하지 않는다."""


@contextmanager
def _turn_lease(minutes: int = 30):
    """선물 수락 한 턴 동안 쥐는 바깥 열쇠. 다른 작업이 쥐고 있으면 기다리지 않고 False(다음 회차에)."""
    from samba_agent.ops import phone_arbiter_client as arbiter
    from samba_agent.ops.ssg_gift_accept import DEFAULT_PHONE

    serial = os.environ.get('SAMBA_PAY_PHONE') or DEFAULT_PHONE
    owner = f'ssg-gift-drain:{os.getpid()}:{threading.get_ident()}'
    try:
        got = arbiter.acquire(serial, owner, priority='gift', purpose='SSG 선물 수락 한 턴', wait_s=0)
    except Exception:  # noqa: BLE001 — 관제탑 문제로 선물 수락이 서지 않게(안쪽 잠금이 순서를 지킨다)
        got, owner = True, ''
    try:
        yield got
    finally:
        if got and owner:
            try:
                arbiter.release(serial, owner)
            except Exception:
                logging.getLogger(__name__).warning('선물 수락 열쇠 놓기 실패', exc_info=True)


def _shared_phone_lock(serial: str, owner: str):
    spec = importlib.util.spec_from_file_location(
        'ssg_shared_phone_lock', r'C:\Users\canno\workspace\phone-locks\phone_lock.py'
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.PhoneLock(
        serial, owner, minutes=10, wait=0, note='SSG 선물 수락·독립 재확인', priority='gift'
    )


def make_phone_session():
    """수락과 재확인 전체 동안 같은 실기기 잠금을 유지한다."""
    from samba_agent.ops.ssg_gift_accept import (
        DEFAULT_ADB,
        DEFAULT_PHONE,
        KAKAO,
        PHONE_BUSY,
        SSG_APP,
        GiftAcceptError,
        Phone,
        find_phone_serial,
        wait_foreground,
    )

    adb = os.environ.get('SAMBA_ADB') or DEFAULT_ADB
    want = os.environ.get('SAMBA_PAY_PHONE') or DEFAULT_PHONE

    @contextmanager
    def locked():
        serial = find_phone_serial(adb, want)
        if not serial:
            raise GiftAcceptError('선물 확인 폰 연결 없음')
        phone = Phone(adb, serial)
        real = phone._run('shell', 'getprop', 'ro.serialno').strip()
        if not real or not (real == want or real in want or serial == want):
            raise GiftAcceptError('선물 확인 실기기 일련번호 불일치')
        owner = f'ssg-gift-followup:{os.getpid()}:{threading.get_ident()}'
        with _shared_phone_lock(real, owner):
            with PHONE_BUSY.priority('gift', 'SSG 선물 수락·재확인'):
                got = PHONE_BUSY.acquire(timeout=0)
            if not got:
                raise GiftAcceptError('다른 하네스 폰 작업 중')
            try:
                calls = re.findall(
                    r'mCallState\s*=\s*(\d+)', phone._run('shell', 'dumpsys', 'telephony.registry')
                )
                if not calls or any(state != '0' for state in calls):
                    raise GiftAcceptError('통화 중이거나 통화 상태 미확인')
                foreground = phone.top_package()
                if 'alipay' in foreground.lower():
                    raise GiftAcceptError('알리페이 화면 사용 중 — 선물 확인 보류')
                power = phone._run('shell', 'dumpsys', 'power')
                allowed = (
                    KAKAO,
                    SSG_APP,
                    'com.sec.android.app.launcher',
                    'com.android.launcher',
                    'com.android.launcher3',
                    'launcher',
                )
                if 'mWakefulness=Awake' in power and foreground not in allowed:
                    # 다른 앱이 떠 있어도 기다리지 않고 카카오톡을 앞으로 띄워 확인한다 — 선물확인이 최우선
                    # (사용자 2026-11-04 "화면상관없이 찾아서 해야지", 53B45C 가 '폰 화면 사용 중' 으로 계속 밀렸다)
                    phone.launch(KAKAO)
                    if not wait_foreground(phone, KAKAO, 25):
                        raise GiftAcceptError('카카오톡 진입 미확인')
                if 'mWakefulness=Awake' not in power:
                    if not re.search(r'mWakefulness=(?:Asleep|Dozing)', power):
                        raise GiftAcceptError('폰 화면 상태 미확인')
                    phone.wake()
                    if any(
                        any(
                            key in (node.rid + ' ' + node.text).lower()
                            for key in (
                                'pinentry',
                                'passwordentry',
                                'lockpattern',
                                'pin 입력',
                                '비밀번호 입력',
                            )
                        )
                        for node in phone.nodes()
                    ):
                        raise GiftAcceptError('폰 잠금 확인 필요')
                    phone.launch(KAKAO)
                    if not wait_foreground(phone, KAKAO, 25):
                        raise GiftAcceptError('카카오톡 진입 미확인')
                yield
            finally:
                PHONE_BUSY.release()

    return locked


def detail_reader(bridge):
    """이미 쓰는 소싱처 상세 저장 스크립트만 호출한다. 수리·구매·결제 도구는 노출하지 않는다."""
    reader = bridge.with_lane('ssg-gift-followup').scoped(['run_script'])
    # 상세가 로그인을 요구하면(세션 만료) 키마스터로 다시 로그인한다 — 값은 앱만 넣는다(실기 2026-11-04: 'login required' 로
    # 선물 4건이 업무폰 확인까지 못 가고 하루 종일 '대조 실패' 로 밀렸다)
    loginer = bridge.with_lane('ssg-gift-followup').scoped(['new_tab', 'login', 'wait', 'close_tab'])

    def _relogin(profile: str) -> None:
        out = str(loginer.call('new_tab', url='https://member.ssg.com/member/login.ssg', profile=profile).result)
        tab = re.search(r'tab ([0-9a-fA-F-]{8,})', out)
        try:
            loginer.call('wait', ms=4000)
            for _ in range(2):
                said = str(loginer.call('login', accountLabel=profile).result)
                if said.startswith('already'):
                    break
                loginer.call('wait', ms=5000)
        finally:
            if tab:
                loginer.call('close_tab', id=tab.group(1))

    def _read_once(task):
        result = reader.call(
            'run_script',
            name=detail_script('SSG'),
            args=json.dumps(
                {
                    'source_order_no': task['source_order_no'],
                    'profile': task['profile'],
                },
                ensure_ascii=False,
            ),
        )
        body, _ = split_page_dialogs(result.result)
        detail = json.loads(body)
        if not isinstance(detail, dict):
            raise TypeError('소싱처 상세 형식 불명')
        return detail

    def read(task):
        detail = _read_once(task)
        if detail.get('note') == 'login required' and task.get('profile'):
            _relogin(str(task['profile']))
            detail = _read_once(task)
        return detail

    return read


def source_of_followup(job: Job) -> tuple[str, str]:
    """구매 때 확정해 저장한 상품만 수락 함수에 전달한다. 나중 소싱처 재지정과 섞지 않는다."""
    task = job.options.get(GIFT_FOLLOWUP_KEY)
    if not isinstance(task, dict) or not task.get('sku'):
        raise ValueError('선물 수락 대상 상품 확인 필요')
    return 'SSG', str(task['sku'])


def make_verify_only():
    """수락을 하지 않는 새 주문 검색·상품 대조·이미 완료 화면 확인만 재사용한다."""
    from samba_agent.ops.ssg_gift_accept import (
        DEFAULT_ADB,
        DEFAULT_PHONE,
        PHONE_BUSY,
        GiftAcceptError,
        Phone,
        find_phone_serial,
    )

    adb = os.environ.get('SAMBA_ADB') or DEFAULT_ADB
    want = os.environ.get('SAMBA_PAY_PHONE') or DEFAULT_PHONE

    def verify(task: dict) -> bool:
        from samba_agent.agents.buyer import model_code_of
        from samba_agent.ops.ssg_gift_search import accept_ssg_gift_by_search

        serial = find_phone_serial(adb, want)
        if serial is None:
            raise GiftAcceptError('선물 독립 확인 폰 연결 없음')
        with PHONE_BUSY.priority('gift', 'SSG 선물 독립 확인'), PHONE_BUSY:
            try:
                line = accept_ssg_gift_by_search(
                    Phone(adb, serial),
                    task['source_order_no'],
                    sku=task['sku'],
                    model_code=model_code_of(task['sku']) or '',
                    verify_only=True,
                )
            except GiftAcceptError as exc:
                if '독립 재확인에서 선물 수락 완료 미확인' in str(exc):
                    return False
                raise
        return line.startswith('이미 받은 선물(상품 대조·완료 화면)')

    return verify


class GiftFollowup:
    def __init__(
        self,
        queue: JobQueue,
        *,
        accept: Callable,
        source_of_job: Callable,
        read_detail: Callable,
        verify_only: Callable | None = None,
        now: Callable = time.time,
        add_memo: Callable | None = None,
        phone_session: Callable | None = None,
        read_order: Callable | None = None,
    ):
        self.queue, self.accept, self.source_of_job = queue, accept, source_of_job
        self.read_detail, self.now = read_detail, now
        self.verify_only, self.add_memo = verify_only, add_memo
        self.phone_session = phone_session
        self.read_order = read_order

    def prepare(self, job: Job, out: dict) -> dict | None:
        if not gift_order_of(out):
            return None
        # 원래 소싱처가 아닌 실제 구매한 buyer를 따른다(교차 비교로 SSG를 샀을 수 있다).
        results = out.get('results') or {}
        bought = results.get('buyer.ssg')
        if bought is None:
            # 교차 비교로 SSG 에서 샀으면 결과는 원래 소싱처 이름(buyer.lotteon 등)에 buy_source='SSG' 로 남는다
            # (실기 2026-11-09 롯데온 주문 751331601956915·751351004692509: SSG 선물로 샀는데 선물확인이 안 잡혀 수락 누락)
            for name, r in results.items():
                pl = r.get('payload', {}) if isinstance(r, dict) else getattr(r, 'payload', {})
                if str(name).startswith('buyer.') and str((pl or {}).get('buy_source') or '').upper() == 'SSG':
                    bought = r
                    break
        payload = (
            bought.get('payload', {})
            if isinstance(bought, dict)
            else getattr(bought, 'payload', {})
        )
        if payload.get('order_type') != 'gift':
            return None
        try:
            _, sku = self.source_of_job(job)
        except Exception:  # noqa: BLE001 — 조회 장애에도 확인 대기는 보존하되 상품 불명이면 수락하지 않는다
            sku = ''
        profile = str(payload.get('account') or '')
        order = out.get('order')
        if not profile and order is not None:
            profile = (
                str(order.get('account') or '')
                if isinstance(order, dict)
                else str(getattr(order, 'account', '') or '')
            )
        return {
            'state': 'pending',
            'phase': 'accept',
            'source_order_no': source_order_no_of(out),
            'profile': profile,
            'sku': sku,
            'attempts': 0,
            'next_at': self.now(),
            'created_at': self.now(),
        }

    def __call__(self, job: Job, out: dict) -> str | None:
        current = self.queue.get_by_id(job.id)
        task = current.options.get(GIFT_FOLLOWUP_KEY) if current else None
        if not isinstance(task, dict):
            return None
        return self._process(current, dict(task))

    def _save(self, job: Job, task: dict) -> None:
        self.queue.mark_option(job.id, GIFT_FOLLOWUP_KEY, task)

    def _check(self, task: dict, before_phone: Callable = lambda: None) -> bool:
        detail = self.read_detail(task)
        if not isinstance(detail, dict) or detail_check(task['source_order_no'])(detail):
            raise ValueError('소싱 주문번호/결제 상세 대조 실패')
        profile = detail.get('profile') or detail.get('account')
        if profile and profile != task['profile']:
            raise ValueError('소싱 주문 계정 불일치')
        status = str(detail.get('status') or '') + ' ' + str(detail.get('gift_status') or '')
        if any(
            word in status.lower()
            for word in (
                '취소',
                '반품',
                '만료',
                '거절',
                'cancelled',
                'canceled',
                'returned',
                'expired',
                'rejected',
            )
        ):
            raise GiftFollowupStopped('취소·반품·만료·거절 주문 — 선물 수락 금지')
        # 상품준비중·삼바 메모·폰 완료 문구는 수락의 독립 증거가 아니다.
        accepted = detail.get('gift_accepted') is True or detail.get('gift_status') in (
            '수락완료',
            '선물 수락 완료',
            '선물 받기 완료',
        )
        if accepted:
            return True
        if self.verify_only is not None:
            before_phone()
            return self.verify_only(task) is True
        return False

    def _process(self, job: Job, task: dict) -> str:
        with ExitStack() as stack:
            entered = False

            def before_phone():
                nonlocal entered
                if not entered and self.phone_session is not None:
                    stack.enter_context(self.phone_session())
                    entered = True

            return self._process_locked(job, task, before_phone)

    def _process_locked(self, job: Job, task: dict, before_phone: Callable) -> str:
        task['attempts'] = int(task.get('attempts', 0)) + 1
        task['next_at'] = self.now() + min(3600, 300 * 2 ** min(task['attempts'] - 1, 4))
        self._save(job, task)  # 호출 도중 종료되어도 대기·백오프가 남는다
        reason = '원본 주문 상세의 수락 증거 없음'
        try:
            if self.now() - float(task.get('created_at', self.now())) >= 7 * 86400:
                raise GiftFollowupStopped('선물 확인 대기 7일 초과 — 원본 기한 수동 확인 필요')
            if not task.get('source_order_no') or not task.get('profile') or not task.get('sku'):
                raise ValueError('소싱 주문번호/계정/상품 확인 필요')
            if self.read_order is not None:
                current = self.read_order(job.wave_id or job.order_no)
                field = (
                    current.get
                    if isinstance(current, dict)
                    else lambda key: getattr(current, key, None)
                )
                status = str(field('status') or '').lower()
                if not status:
                    raise ValueError('판매 주문 현재 상태 미확인')
                if any(
                    word in status for word in ('cancel', 'return', '취소', '반품', '만료', '거절')
                ):
                    raise GiftFollowupStopped('판매 주문 취소·반품 상태 — 선물 수락 금지')
                saved_no = re.sub(
                    r'[^0-9A-Za-z]', '', str(field('sourcing_order_number') or '')
                ).upper()
                expected_no = re.sub(r'[^0-9A-Za-z]', '', task['source_order_no']).upper()
                if not saved_no or saved_no != expected_no:
                    raise GiftFollowupStopped('현재 소싱 주문번호 불일치 — 선물 수락 금지')
            verified = self._check(task, before_phone)
            if not verified and task.get('phase') == 'verify':
                # 수락 도중 하네스가 재시작되면 'verify' 로 남아 확인만 되풀이하고 수락을 다시 안 눌렀다
                # (실기 2026-11-15 2026111579BDC1: 원본 '결제완료'·수락 없음인데 확인만 5회). 원본이 두 번 연속
                # 수락 없음이면 수락 단계로 되돌린다 — 수락 화면도 '이미 받은 선물'이면 다시 누르지 않는다
                task['verify_misses'] = int(task.get('verify_misses', 0)) + 1
                if task['verify_misses'] >= 2:
                    task['phase'] = 'accept'
                    task['verify_misses'] = 0
                self._save(job, task)
            elif not verified and task.get('phase') == 'accept':
                # 수락 직후 프로세스가 죽으면 먼저 원본만 재확인한다. 무조건 다시 누르지 않는다.
                task['phase'] = 'verify'
                self._save(job, task)
                out = {
                    'results': {
                        'buyer.ssg': {
                            'payload': {'order_type': 'gift', 'account': task['profile']}
                        },
                        'payer': {'payload': {'source_order_no': task['source_order_no']}},
                    }
                }
                try:
                    before_phone()
                    line = self.accept(job, out) or ''
                except Exception:
                    # 수락 도중 오류(폰 잠금·연결 등)면 수락 단계로 되돌린다 — 'verify' 로 남으면 다음부터 확인만
                    # 하고 수락을 다시 시도하지 않는다(실기 2026-11-10 3481570461 수락 0회·확인만 6회)
                    task['phase'] = 'accept'
                    self._save(job, task)
                    raise
                if '완료' not in line or '실패' in line or '못 함' in line:
                    task['phase'] = 'accept'
                    reason = mask_text(line)[:200] or reason
                verified = self._check(task, before_phone)
            if verified:
                task['state'] = 'verified'
                task['reason'] = '선물 원본 수락 독립 재확인'
                self._save(job, task)
                return 'SSG 선물 수락 완료 — 선물 원본 독립 재확인'
        except GiftFollowupStopped as exc:
            task['state'] = 'needs_ai'
            reason = str(exc)
        except Exception as exc:  # noqa: BLE001 — 완료된 구매를 되돌리지 않는다
            reason = mask_text(str(exc))[:200]
        task['reason'] = reason
        if task['state'] == 'pending' and any(
            word in reason
            for word in ('폰 화면 사용 중', '다른 하네스 폰 작업', '통화 중', '폰 연결 없음')
        ):
            # 폰을 사람이 쓰는 중이면 시도로 세지 않고 3분 뒤 다시 본다 — 늘어나는 대기(최대 1시간)로
            # 선물 수락이 40분씩 밀렸다(실기 2026-11-04 53B45C, 사용자 "선물확인이 최우선")
            # 폰 연결이 없는 것도 같다 — 연결 없음을 실패 8회로 세어 needs_ai 로 포기하면 폰이 다시 붙어도 아무도
            # 수락하지 않았다(실기 2026-11-22 노호월 SSG 선물 2건이 12시간 방치, 사용자 "연결되면 다시 시도하면 되는데")
            task['attempts'] -= 1
            task['next_at'] = self.now() + 180
        if task['attempts'] >= 8:
            task['state'] = 'needs_ai'
        self._save(job, task)
        return f'SSG 선물 수락 실패 — 별도 확인 {task["state"]}: {reason} · 재결제 금지'

    # 한 턴에 처리하는 최대 건수 — 기한이 된 선물 수락을 한꺼번에 처리하되 폰을 너무 오래 잡지 않게
    DRAIN_MAX = 10

    def drain(self) -> bool:
        due = self.queue.pending_gift_followups(self.now())
        if not due:
            return False
        # 한 턴(기한이 된 건 전부, 최대 DRAIN_MAX 건) 동안 폰 관제탑 열쇠를 통째로 쥔다 — 건마다 놓으면
        # 그 사이에 다른 폰 작업이 끼어든다(사장님 2026-12-01 "건건이 하니까 겹치잖아").
        # 건마다 잡는 안쪽 잠금(ssg-gift-followup:pid, harness-phone:pid)은 같은 프로세스라 그대로 지나간다
        with _turn_lease() as got:
            if not got:
                return False  # 다른 작업이 폰을 쓰는 중 — 다음 회차에
            done = 0
            while due and done < self.DRAIN_MAX:
                job = due[0]
                line = self._process(job, dict(job.options[GIFT_FOLLOWUP_KEY]))
                if self.add_memo:
                    self.add_memo(job.key, f'[선물 재검증] {line}')
                done += 1
                nxt = self.queue.pending_gift_followups(self.now())
                # 같은 건이 다시 맨 앞이면(다음 시도 시각이 안 바뀜) 끝없이 돌지 않게 멈춘다
                if nxt and nxt[0].id == job.id:
                    break
                due = nxt
        return True
