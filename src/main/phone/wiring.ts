// 3단계 폰 기능 배선. T9(문자 인증)·T10(결제 승인)·T5(화면 스트림)·T7(Visual)·T8(도구)가
// 각자 열어 둔 접점을 실제 구현에 묶는 유일한 곳이다. 여기 밖에서는 서로를 모른다.
//
// 안전 규칙(3단계 Global Constraints):
//  - 결제 비밀번호는 이 파일을 지나가지 않는다. 금고 핸들만 pay-secret 으로 넘긴다
//  - 결제는 권한 모드와 무관하게 확인 카드 1회 · 상한 검사 · 재시도 0(runPayApproval 안)
//  - 비밀번호 화면인 동안에는 화면 프레임을 전송·저장하지 않는다(SecretScreenGate)
//  - 인증번호·문자 본문은 진행 로그에도 남기지 않는다(자리수만 남긴다)

import { createHash } from 'node:crypto'
import { type PhoneAuthWaitingDto, type PhoneDto } from '../../shared/phone'
import type { AuthEventDto } from '../../shared/phone'
import type { PageSnapshot } from '../../shared/snapshot'
import type { PhoneScreen } from '../../shared/phone-snapshot'
import type { Settings } from '../../shared/settings'
import type { AccountDto, PaymentProvider, VaultItemType, VaultState } from '../../shared/vault'
import { normalizeHost } from '../../shared/host'
import { maskedNaverAccountMatches } from '../../shared/naverpay'
import type { KeypadLayout } from '../ai/visual'
import { extractCode } from '../ai/visual'
import type { HandoffResult } from '../agent/handoff'
import type { PayToolRequest, PhoneOps, SmsCodeOutcome } from '../agent/tools-phone'
import { execOutArgs, shellArgs, type AdbRunner } from './adb'
import { ensureAwake } from './input'
import { appLeaseOwner, arbiterConfig, createArbiterClient, type ArbiterClient } from './arbiter'
import { runSmsAuth } from './auth-flow'
import { runLotteArs } from './ars-flow'
import { keypadFromUiTree } from './pay-secret'
import type { PaySecretVault } from './pay-secret'
import {
  isSecretScreen,
  PAY_PROVIDERS,
  parseAppNotifications,
  runPayApproval,
  PAY_APP_ACCOUNT_HOST,
  PAY_APP_TO_PAYMENT_PROVIDER,
  swipePairFromRequest,
  type PayProvider,
  type PayResult,
  type PayRunDeps
} from './pay'
import { tr } from '../i18n'

// --- 비밀 화면 차단(T5 ScreenStream 훅) ---------------------------------------

/** 비밀번호 화면으로 본 뒤 이 시간 동안은 프레임을 내보내지 않는다 */
export const SECRET_SCREEN_TTL_MS = 5000

/** 결제 승인이 폰 열쇠를 기다리는 최대 시간 — 결제창은 몇 분 안에 끝내야 한다 */
export const PAY_LEASE_WAIT_MS = 60_000

/**
 * "지금 이 폰은 비밀번호 화면인가" 를 동기로 답하는 표식.
 * 결제 실행기가 화면을 볼 때마다 갱신하고, ScreenStream 이 프레임마다 물어본다.
 * 화면 자체는 담지 않는다 — 폰 serial 과 만료 시각뿐이다
 */
export class SecretScreenGate {
  private until = new Map<string, number>()

  constructor(
    private now: () => number = () => Date.now(),
    private ttlMs: number = SECRET_SCREEN_TTL_MS
  ) {}

  mark(serial: string): void {
    this.until.set(serial, this.now() + this.ttlMs)
  }

  clear(serial: string): void {
    this.until.delete(serial)
  }

  /** ScreenStreamDeps.isSecretScreen 에 그대로 꽂는다 */
  isSecret(serial: string): boolean {
    const t = this.until.get(serial)
    return t !== undefined && this.now() < t
  }
}

// --- 진행 로그 중계(PhoneService.onProgress → 채팅 StepLog) --------------------

/**
 * PhoneService 는 IPC 등록 시점에 만들어지고 StepLog 는 작업 1건마다 생긴다.
 * 그 사이를 잇는 한 칸짜리 중계다 — 작업이 도는 동안에만 sink 가 붙어 있다
 */
export class AgentProgressRelay {
  private sink: ((label: string, ok: boolean) => void) | null = null

  /** 작업이 시작될 때 붙이고, 돌려받은 함수로 뗀다 */
  bind(sink: (label: string, ok: boolean) => void): () => void {
    this.sink = sink
    return () => {
      if (this.sink === sink) this.sink = null
    }
  }

  emit(text: string): void {
    this.sink?.(text, true)
  }
}

// --- 결제 앱 띄우기 -----------------------------------------------------------

/** 딥링크로 앱을 앞으로 부르는 인자 */
export function amStartArgs(serial: string, deepLink: string): string[] {
  return shellArgs(serial, ['am', 'start', '-a', 'android.intent.action.VIEW', '-d', deepLink])
}

/** 딥링크가 막힌 폰에서 쓰는 폴백 — 런처로 앱만 띄운다 */
export function monkeyArgs(serial: string, packageName: string): string[] {
  return shellArgs(serial, [
    'monkey',
    '-p',
    packageName,
    '-c',
    'android.intent.category.LAUNCHER',
    '1'
  ])
}

// am 은 실패해도 종료 코드 0 을 주는 경우가 있어 출력으로도 판정한다
const LAUNCH_FAILED_RE = /Error(?::| type)|Exception|does not exist|no activities/i

/** 딥링크 → 실패하면 런처. 어느 쪽도 예외를 던지지 않는다(실행기가 화면으로 판정한다) */
export function createLaunchApp(
  adb: AdbRunner
): (serial: string, deepLink: string) => Promise<void> {
  return async (serial, deepLink) => {
    const spec = Object.values(PAY_PROVIDERS).find((p) => p.deepLink === deepLink)
    if (spec?.launchActivity) {
      // 결제 화면 액티비티를 바로 띄우는 앱(롯데카드 로카페이) — 딥링크·런처보다 확실하다
      const direct = await adb.run(
        shellArgs(serial, ['am', 'start', '-n', spec.launchActivity]),
        10000
      )
      if (direct.code === 0 && !LAUNCH_FAILED_RE.test(`${direct.stdout}\n${direct.stderr}`)) return
    }
    const res = await adb.run(amStartArgs(serial, deepLink), 10000)
    if (res.code === 0 && !LAUNCH_FAILED_RE.test(`${res.stdout}\n${res.stderr}`)) return
    if (!spec) return
    await adb.run(monkeyArgs(serial, spec.packageName), 10000)
  }
}

// 모바일 카카오 결제 스크립트가 기록한, 한 폰의 한 인증 화면에만 대응하는 지문.
export async function nativeLotteRequestFingerprint(adb: AdbRunner, serial: string): Promise<string | null> {
  const auth = 'com.lcacApp/.common.views.SimpleNumberAuthActivity'
  const request = 'com.lcacApp/.appcard.payment.request.views.PayRequestActivity'
  const read = async (...args: string[]) => {
    const result = await adb.run(shellArgs(serial, args), 8000)
    return result.code === 0 ? result.stdout.trim() : ''
  }
  const activities = await read('dumpsys', 'activity', 'activities')
  const resumed = [...activities.matchAll(
    /^\s*(?:topResumedActivity|mResumedActivity)\s*[:=]\s*ActivityRecord\{(\w+) \S+ ([\w./$]+)/gm
  )]
  const keys = new Set(resumed.map((m) => `${m[1]}:${m[2]}`))
  if (keys.size !== 1 || resumed[0]?.[2] !== auth) return null

  const records = [...activities.matchAll(
    /^\s*\* Hist\s+#(\d+):\s*ActivityRecord\{(\w+) \S+ ([\w./$]+)\}?\s+t(\d+)\b/gm
  )]
  const active = records.filter((m) => m[2] === resumed[0][1] && m[3] === auth)
  if (active.length !== 1) return null
  const [, index, authId, , task] = active[0]
  const requests = records.filter((m) => m[3] === request && m[4] === task && Number(m[1]) === Number(index) - 1)
  if (requests.length !== 1) return null

  const hardware = await read('getprop', 'ro.serialno')
  if (!/^[a-zA-Z0-9_-]{4,128}$/.test(hardware) || hardware.toLowerCase() === 'unknown') return null
  let boot = await read('cat', '/proc/sys/kernel/random/boot_id')
  if (!/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(boot)) {
    const count = await read('settings', 'get', 'global', 'boot_count')
    if (!/^[1-9][0-9]{0,9}$/.test(count)) return null
    boot = 'boot_count=' + count
  }
  return createHash('sha256').update([hardware, boot, task, requests[0][2], authId].join('\n')).digest('hex')
}

// --- 웹 결제창 성공 판정 ------------------------------------------------------

export const PAY_SUCCESS_URL_RE = /success|complete[ds]?|approved?|\/done|result=?ok|returnok/i
export const PAY_FAIL_URL_RE = /fail|cancel|error|denied?|reject/i
export const PAY_SUCCESS_TEXT_RE =
  /결제\s?(가\s?)?완료|결제\s?성공|주문(이)?\s?완료|승인\s?완료|payment (was )?(successful|completed?)/i

/** 결제창 주소가 성공으로 보이는가. 실패 낱말이 하나라도 있으면 성공으로 보지 않는다 */
export function isPaySuccessUrl(url: string): boolean {
  if (PAY_FAIL_URL_RE.test(url)) return false
  return PAY_SUCCESS_URL_RE.test(url)
}

/** 웹 팝업 성공 확인을 몇 번까지 다시 볼지(앱 완료보다 리다이렉트가 늦을 수 있다) */
// 폰 승인 뒤 웹 결제창이 주문 완료로 넘어가기까지 — 실기 2026-10-07 토스: 폰 승인 00:02 → 무신사 주문 완료 ~00:05.
// 8초로는 늘 verify-failed 였다. 3분까지 기다린다(성공은 보통 몇 초, 실패일 때만 길어진다)
export const WEB_SUCCESS_TRIES = 180
export const WEB_SUCCESS_INTERVAL_MS = 1000

// --- 화면 인증번호 읽기(로컬 OCR 1차 → Visual 2차) ---------------------------

export interface LocalOcrLike {
  hasModels: () => boolean
  recognize: (png: Buffer) => Promise<{ text: string }>
}

export interface CodeReaderDeps {
  /** 설정의 ocrEnabled. 꺼져 있으면 로컬 경로를 건너뛴다 */
  ocrEnabled: () => boolean
  /** 로컬 PP-OCRv5. 모델이 없으면 건너뛴다 */
  ocr: LocalOcrLike | null
  /** 2차 경로(ai/visual.ts). 키가 없으면 null 을 돌려준다 */
  visual: (png: Buffer) => Promise<string | null>
}

/**
 * 화면에서 인증번호를 읽는다. 로컬 OCR 로 먼저 시도하고 실패할 때만 Visual 을 부른다 —
 * 화면을 바깥으로 내보내는 횟수를 줄이기 위함이다
 */
export function createCodeReader(deps: CodeReaderDeps): (png: Buffer) => Promise<string | null> {
  return async (png) => {
    if (png.length === 0) return null
    if (deps.ocrEnabled() && deps.ocr?.hasModels()) {
      try {
        const code = extractCode((await deps.ocr.recognize(png)).text)
        if (code) return code
      } catch {
        // 로컬 인식 실패는 조용히 Visual 로 넘긴다 — 오류 객체에 화면이 실릴 수 있다
      }
    }
    return deps.visual(png)
  }
}

// --- 키패드 배치 읽기(Visual 폴백) --------------------------------------------

/**
 * 비밀번호 화면을 직접 캡처해 Visual 에게 "숫자 위치" 만 묻는다.
 *
 * 이 경로는 결제 키패드 원본 화면을 외부 AI 제공자에게 그대로 보낸다.
 * 그래서 기본값은 꺼짐이고(enabled 가 거짓이면 캡처조차 뜨지 않는다),
 * 꺼져 있으면 null 을 돌려줘 결제 실행기가 사람에게 넘기도록(handOff) 한다.
 * 좌표를 얻은 캡처는 렌더러로도 모델 대화로도 가지 않고 즉시 버린다
 */
export function createKeypadReader(deps: {
  adb: AdbRunner
  /** 설정의 phoneKeypadVisual. 기본은 꺼짐 */
  enabled: () => boolean
  screen: (serial: string) => Promise<PhoneScreen>
  readLayout: (png: Buffer, size: { width: number; height: number }) => Promise<KeypadLayout | null>
}): (serial: string) => Promise<KeypadLayout | null> {
  return async (serial) => {
    // 꺼져 있으면 화면을 뜨지 않는다 — 배치 없음과 같고, 호출부가 사람에게 넘긴다
    if (!deps.enabled()) return null
    try {
      const screen = await deps.screen(serial)
      const png = await deps.adb.runBinary(execOutArgs(serial, ['screencap', '-p']))
      if (png.length === 0) return null
      return await deps.readLayout(png, { width: screen.width, height: screen.height })
    } catch {
      // 캡처·인식 실패는 배치 없음과 같다(호출부가 사람에게 넘긴다)
      return null
    }
  }
}

// --- 배선 본체 ---------------------------------------------------------------

/** 작업 1건이 주는 문맥. 확인 카드·진행 로그·넘김 카드는 웹 도구와 같은 것을 쓴다 */
export interface PhoneRunContext {
  jobId: string
  confirm: (action: string, kind?: 'danger' | 'finish') => Promise<boolean>
  onStep: (label: string, ok: boolean) => void
  handoff: (req: {
    matched: string
    currentUrl: () => string
    stillBlocked: () => Promise<boolean>
    kind?: 'captcha' | 'keypad'
  }) => Promise<HandoffResult>
  cancelled: () => boolean
  /**
   * 이 호출이 보는 페이지(레인의 작업 탭). 없으면 배선부의 전역 작업 탭.
   * 레인(하네스·수동 레인) 호출이 전역 작업 탭을 보면 사람이 보던 탭의 호스트로 계정을 찾아
   * "계정을 특정할 수 없음" 으로 거부됐다(실기 2026-10-06)
   */
  page?: PagePort
}

/** PhoneService 에서 쓰는 것만 적는다(구조적 타입 — 순환 import 를 피한다) */
export interface WiringPhones {
  list: () => PhoneDto[]
  assignForJob: (accountId: number) => PhoneDto | null
  notifyAuthWaiting: (dto: PhoneAuthWaitingDto) => void
  watchArs: (siteHost: string) => () => void
}

/** PhoneRepo 에서 쓰는 것만 적는다 */
export interface WiringRepo {
  recordAuthEvent: (e: Omit<AuthEventDto, 'id'>) => void
}

/** VaultService 에서 쓰는 것만 적는다. 값 복호화는 pay-secret 안에서만 일어난다 */
export interface WiringVault extends PaySecretVault {
  state: () => VaultState
  listAccounts: (host?: string) => AccountDto[]
  /** 계정에 이 결제 수단의 결제 비밀번호 항목이 있는가(복호화 없음). 없으면 'password' 항목 유무로 본다 */
  hasPaymentItem?: (accountId: number, provider: PaymentProvider) => boolean
  /** 이 결제 수단으로 결제될 앱 계정 아이디(네이버페이 → 네이버 아이디). 없으면 null */
  paymentAccountUsername?: (accountId: number, provider: PaymentProvider) => string | null
  getSecretForFill: (
    accountId: number,
    type: VaultItemType,
    fieldKey?: string,
    jobId?: string
  ) => string | null
}

/** 활성 탭·결제 팝업에 닿는 통로(page-bridge 어댑터는 tab-port.ts 가 만든다) */
export interface PagePort {
  /** 활성 탭 호스트(정규화). 없으면 빈 문자열 */
  host: () => string
  /** 네이버페이 결제창(활성 탭 또는 그 팝업)에 보이는 마스킹된 로그인 아이디(mjki******). 창이 없으면 null */
  naverPayAccount?: () => Promise<string | null>
  /** 활성 탭의 프로필 이름(계정별 탭). 같은 사이트에 계정이 여럿일 때 고르는 기준. 없으면 빈 문자열 */
  profile?: () => string
  /** 활성 탭 id — 결제 팝업(openerId)을 되찾는 데 쓴다 */
  activeTabId: () => string | null
  snapshot: () => Promise<PageSnapshot>
  fillValue: (elementId: number, value: string) => Promise<string>
  submit: (elementId: number) => Promise<string>
  /** 이 탭이 연 결제 팝업(없으면 탭 자신)이 성공 화면에 닿았는가 */
  paymentSucceeded: (openerId: string | null) => Promise<boolean>
}

export interface PhoneWiringDeps {
  adb: AdbRunner
  phones: WiringPhones
  ops: PhoneOps
  repo: WiringRepo
  vault: WiringVault
  page: PagePort
  settings: () => Settings
  /** 화면에서 인증번호 읽기(createCodeReader) */
  readCode: (png: Buffer) => Promise<string | null>
  /** 비밀번호 키패드 배치 Visual 폴백(createKeypadReader) */
  readKeypad: (serial: string) => Promise<KeypadLayout | null>
  secretGate: SecretScreenGate
  progress: AgentProgressRelay
  now?: () => number
  sleep?: (ms: number) => Promise<void>
  /** 폰 관제탑(공용 폰 열쇠). 주지 않으면 환경변수·이 PC 열쇠 글로 만든다 */
  arbiter?: ArbiterClient
}

/** 폰 도구가 받는 두 함수. 나머지(phones/assigned)는 handlers 가 직접 넘긴다 */
export interface PhoneAgentBridge {
  waitForSmsCode: (ctx: PhoneRunContext, host?: string) => Promise<SmsCodeOutcome>
  approvePayment: (ctx: PhoneRunContext, req: PayToolRequest) => Promise<PayResult>
  /**
   * 폰을 직접 다루는 도구(phone_screen·phone_tap…)가 기본으로 쓸 폰.
   * 지금 탭의 사이트 계정에 담당 폰이 있고 붙어 있으면 그 폰, 아니면 연결된 첫 번째 폰.
   * 예전에는 늘 첫 번째 폰이라, 담당 폰을 골라 둬도 엉뚱한 폰에서 토스 알림을 찾았다(실기)
   */
  defaultSerial: () => string | null
}

const defaultSleep = (ms: number): Promise<void> =>
  new Promise((r) => {
    const t = setTimeout(r, ms)
    t.unref?.()
  })

export function createPhoneAgentBridge(deps: PhoneWiringDeps): PhoneAgentBridge {
  const now = deps.now ?? ((): number => Date.now())
  const sleep = deps.sleep ?? defaultSleep
  const arbiter = deps.arbiter ?? createArbiterClient(arbiterConfig())

  const online = (): PhoneDto[] => deps.phones.list().filter((p) => p.state === 'online')

  /** 이 사이트의 계정. 특정하지 못하면 null(결제는 시작하지 않는다) */
  const accountFor = (host: string, page: PagePort = deps.page): AccountDto | null => {
    if (!host) return null
    const accounts = deps.vault.listAccounts(host)
    if (accounts.length === 0) return null
    // 구매 계정이 여럿인 사이트(무신사의 bob·alice…)는 기본 계정이 없어 늘 "특정할 수 없음"으로
    // 끝났다(실기: 토스페이 결제 요청까지 가서 폰 승인이 거부됨). 계정별 프로필 탭의 이름으로 고른다.
    // 같은 이름의 계정이 로그인 도메인별로 여럿이면 결제 비밀번호를 가진 쪽이 먼저다
    const profile = page.profile?.() ?? ''
    if (profile) {
      const named = accounts.filter((a) => a.label === profile || a.username === profile)
      const picked = named.find((a) => a.itemTypes.includes('password')) ?? named[0]
      if (picked) return picked
    }
    return accounts.find((a) => a.isDefault) ?? (accounts.length === 1 ? accounts[0] : null)
  }

  /**
   * 결제 비밀번호를 넣을 계정. 네이버페이는 네이버 계정(naver.com)으로 결제되므로 그 계정 것을 쓴다. 순서:
   *  1) payAccount 로 지목했으면 앱 사이트 계정 중 그 아이디·라벨(없으면 no-account)
   *  2) 구매 사이트 계정에 그 결제 수단 항목(직접 값 또는 네이버 계정 연결)이 있으면 그 계정
   *  3) 앱 사이트 계정 중 그 결제 수단 비밀번호를 가진 것이 하나면 그 계정, 여럿이면 ambiguous(목록을 돌려준다)
   *  4) 그 밖에는 구매 사이트 계정(없으면 no-account). 토스·카카오·페이코는 2·4 만 해당한다
   */
  const payAccountFor = (
    siteHost: string,
    provider: PayProvider,
    wanted: string | undefined,
    page: PagePort = deps.page,
    /**
     * 찾을 금고 결제 수단 항목(롯데카드 로카페이의 카드 짝만 넘긴다). 없으면 결제앱의 기본 결제 수단 하나 —
     * 지금 동작 그대로다. 기본이 아닌 결제 수단('기타' 등)은 결제앱 자체 계정(lottecard.co.kr)에서만 센다:
     * 구매 사이트 계정의 '기타' 항목은 롯데카드 비밀번호가 아니다
     */
    vaultProviders?: readonly PaymentProvider[]
  ): {
    account: AccountDto | null
    ambiguous?: string[]
    missing?: string
    /** 고른 계정이 가진 첫 결제 수단 항목(vaultProviders 를 넘겼을 때만) */
    vaultProvider?: PaymentProvider
  } => {
    const paymentProvider = PAY_APP_TO_PAYMENT_PROVIDER[provider]
    const appHost = PAY_APP_ACCOUNT_HOST[provider]
    // 앱 계정이 따로 없는 결제 수단(토스·카카오·페이코)은 구매 사이트 계정만 본다
    const appAccounts = appHost === undefined ? [] : deps.vault.listAccounts(appHost)
    const providers = vaultProviders ?? [paymentProvider]
    const hasItem = (a: AccountDto, p: PaymentProvider): boolean => {
      if (p !== paymentProvider && !appAccounts.some((x) => x.id === a.id)) return false
      return deps.vault.hasPaymentItem
        ? deps.vault.hasPaymentItem(a.id, p)
        : p === paymentProvider && a.itemTypes.includes('password')
    }
    const hasSecret = (a: AccountDto): boolean => providers.some((p) => hasItem(a, p))
    const pick = (): { account: AccountDto | null; ambiguous?: string[]; missing?: string } => {
      const name = wanted?.trim() ?? ''
      if (name) {
        const named = appAccounts.filter((a) => a.username === name || a.label === name)
        const hit = named.find(hasSecret) ?? named[0]
        return hit ? { account: hit } : { account: null, missing: name }
      }
      const site = accountFor(siteHost, page)
      if (site && hasSecret(site)) return { account: site }
      const withSecret = appAccounts.filter(hasSecret)
      if (withSecret.length === 1) return { account: withSecret[0] }
      if (withSecret.length > 1) {
        const preferred = withSecret.find((a) => a.isDefault)
        if (preferred) return { account: preferred }
        return { account: null, ambiguous: withSecret.map((a) => a.username) }
      }
      return { account: site }
    }
    const picked = pick()
    if (vaultProviders === undefined || !picked.account) return picked
    // 짝 순서대로(기본 먼저) 고른 계정이 가진 첫 결제 수단 항목
    const account = picked.account
    const vp = providers.find((p) => hasItem(account, p))
    return vp === undefined ? picked : { ...picked, vaultProvider: vp }
  }

  /** 계정에 배정된 폰이 지금 붙어 있으면 그 폰만, 아니면 연결된 폰 전부 */
  const serialsFor = (accountId: number | null): string[] => {
    const list = online()
    if (accountId !== null) {
      const assigned = deps.phones.assignForJob(accountId)
      if (assigned && list.some((p) => p.serial === assigned.serial)) return [assigned.serial]
    }
    // 담당 폰이 없으면 설정의 기본 폰(붙어 있을 때). 없으면 연결된 폰 전부
    const fallback = deps.settings().defaultPhoneSerial
    if (fallback && list.some((p) => p.serial === fallback)) return [fallback]
    // 무선 디버깅으로 붙으면 이름이 'adb-<시리얼>-xxxx._adb-tls-connect._tcp' 로 바뀐다 — 정확히 같지 않아
    // 연결된 폰 전부로 넘어가 득물 전용 폰에서 결제 알림을 기다렸다(실기 2026-09-30). 시리얼을 품은 이름도 같은 폰으로 본다
    const wireless = fallback ? list.find((p) => p.serial.includes(fallback)) : undefined
    if (wireless) return [wireless.serial]
    return list.map((p) => p.serial)
  }

  const phoneIdOf = (serial: string): number | null =>
    deps.phones.list().find((p) => p.serial === serial)?.id ?? null

  // --- 1) wait_for_sms_code → runSmsAuth --------------------------------------
  const waitForSmsCode = async (ctx: PhoneRunContext, host?: string): Promise<SmsCodeOutcome> => {
    const page = ctx.page ?? deps.page
    const siteHost = normalizeHost(host ?? '') || page.host()
    const account = accountFor(siteHost, page)
    const serials = serialsFor(account?.id ?? null)
    // 인증 대기 중에만 ARS 감시를 켜고, 그 진행 로그를 이 작업의 StepLog 로 보낸다.
    // 중계를 먼저 붙인다 — 감시가 시작하자마자 알리는 경우가 있다
    const unbind = deps.progress.bind(ctx.onStep)
    const stopArs = deps.phones.watchArs(siteHost)
    // 자리수는 기록 콜백에서만 얻는다 — 인증번호 값은 여기서 보지 않는다
    let digits = 0
    try {
      const result = await runSmsAuth({
        adb: deps.adb,
        serials: () => serials,
        siteHost,
        jobId: ctx.jobId,
        snapshot: page.snapshot,
        fillValue: page.fillValue,
        submit: page.submit,
        autoSubmit: deps.settings().vaultAutoSubmit,
        screenshot: async (serial) => (await deps.ops.screenshot(serial)).png,
        readCodeFromImage: deps.readCode,
        record: (e) => {
          if (e.ok && e.code) digits = e.code.length
          deps.repo.recordAuthEvent(e)
        },
        notify: (dto) => deps.phones.notifyAuthWaiting(dto),
        now,
        sleep,
        cancelled: ctx.cancelled,
        phoneIdOf
      })
      return { filled: result.ok, digits: result.ok ? digits : 0 }
    } finally {
      stopArs()
      unbind()
    }
  }

  // --- 2) phone_approve_payment → runPayApproval -------------------------------
  const approvePayment = async (ctx: PhoneRunContext, req: PayToolRequest): Promise<PayResult> => {
    const page = ctx.page ?? deps.page
    const siteHost = page.host()
    // 롯데카드 로카페이: 카드 ↔ 금고 결제 수단 짝(LOCA Professional ↔ 'lottecard', SKYPASS 카드 ↔ 'other' = 키마스터 '기타'; 끝자리 무관).
    // 요청(vaultProvider → card)으로 정하고, 못 정하면 계정이 가진 항목으로 정한다(기본 짝 먼저). 다른 결제앱은 짝이 없다
    const swipe = PAY_PROVIDERS[req.provider].swipeCard
    const pairs = swipe?.pairs
    let pairProviders: PaymentProvider[] | undefined
    // 요청으로 정해진 짝의 결제 수단 — 계정에 그 항목이 없어도 다른 항목으로 바꾸지 않는다(비밀번호 not-found 로 끝난다)
    let requestedVaultProvider: PaymentProvider | undefined
    if (swipe && pairs) {
      const choice = swipePairFromRequest(swipe, req.vaultProvider, req.card)
      if (choice.kind === 'conflict') {
        ctx.onStep(tr('phone.payRejected', { reason: choice.detail }), false)
        return { ok: false, reason: 'card-not-found', detail: choice.detail }
      }
      if (choice.kind === 'pair') requestedVaultProvider = choice.pair.vaultProvider
      pairProviders =
        choice.kind === 'pair' ? [choice.pair.vaultProvider] : pairs.map((p) => p.vaultProvider)
    }
    const wantedSerial = req.phoneSerial?.trim() || ''
    const wantedPhone = wantedSerial
      ? online().find((p) => p.serial === wantedSerial || p.serial.includes(wantedSerial))
      : undefined
    if (wantedSerial && !wantedPhone) {
      ctx.onStep(
        tr('phone.payRejected', { reason: tr('phone.gateAssignedOffline', { name: wantedSerial }) }),
        false
      )
      return { ok: false, reason: 'no-phone', detail: `phone ${wantedSerial} not connected` }
    }
    const nativeKakao = req.nativeLotteRequest !== undefined
    if (nativeKakao && !wantedPhone) return { ok: false, reason: 'no-phone' }
    // 카카오 선물하기만 임성희폰에 연결된 무신사 계정의 기존 SKYPASS 비밀번호를 쓴다.
    // 기존 PC 로카페이의 사이트·계정 선택에는 적용하지 않는다.
    const nativeAccounts = nativeKakao
      ? deps.vault.listAccounts('musinsa.com').filter((account) =>
          account.agentAccess !== 'never' &&
          deps.phones.assignForJob(account.id)?.id === wantedPhone?.id &&
          deps.vault.hasPaymentItem?.(account.id, 'other')
        )
      : null
    if (nativeAccounts && nativeAccounts.length > 1) {
      return { ok: false, reason: 'pay-account-ambiguous' }
    }
    const picked: ReturnType<typeof payAccountFor> = nativeAccounts
      ? { account: nativeAccounts[0] ?? null }
      : payAccountFor(siteHost, req.provider, req.payAccount, page, pairProviders)
    const vaultProvider = requestedVaultProvider ?? picked.vaultProvider
    if (picked.ambiguous) {
      const list = picked.ambiguous.join(', ')
      ctx.onStep(
        tr('phone.payRejected', {
          reason: tr('phone.gatePayAccountAmbiguous', { app: req.methodLabel, list })
        }),
        false
      )
      return { ok: false, reason: 'pay-account-ambiguous', detail: `choose payAccount: ${list}` }
    }
    const account = picked.account
    if (!account) {
      const reason = picked.missing
        ? tr('phone.gatePayAccountMissing', { app: req.methodLabel, name: picked.missing })
        : tr('phone.gateNoAccount')
      ctx.onStep(tr('phone.payRejected', { reason }), false)
      return { ok: false, reason: 'no-account' }
    }
    // 네이버페이: 결제창이 키마스터에서 고른 네이버 계정으로 로그인돼 있는지 맞춘다(다른 계정으로 결제 금지)
    if (req.provider === 'naverpay') {
      const expected = deps.vault.paymentAccountUsername?.(account.id, 'naver') ?? null
      const shown = expected ? ((await page.naverPayAccount?.()) ?? null) : null
      if (expected && shown && !maskedNaverAccountMatches(shown, expected)) {
        ctx.onStep(
          tr('phone.payRejected', {
            reason: tr('phone.gatePayAccountMismatch', { shown, expected })
          }),
          false
        )
        return {
          ok: false,
          reason: 'pay-account-mismatch',
          detail: `Naver Pay window is signed in as ${shown}, expected ${expected}`
        }
      }
      if (expected && shown) ctx.onStep(tr('phone.payAccountChecked', { shown }), true)
    }
    // 결제 앱은 담당 폰에만 있다. 담당 폰이 끊겨 있으면 다른 폰으로 넘어가지 않는다 —
    // 남의 폰에서 결제 앱을 열고 한참 찾다가 stuck 으로 끝났다(실기)
    // 하네스가 폰을 골라 주면(무신사머니 상품권 채우기 --phone) 그 폰에서만 승인한다 — 없으면 다른 폰으로 넘어가지 않는다
    const assigned = deps.phones.assignForJob(account.id)
    if (!wantedPhone && assigned && !online().some((p) => p.serial === assigned.serial)) {
      const name = assigned.label || assigned.model || assigned.serial
      ctx.onStep(
        tr('phone.payRejected', { reason: tr('phone.gateAssignedOffline', { name }) }),
        false
      )
      return { ok: false, reason: 'no-phone' }
    }
    // 담당 폰이 없는 계정은 연결된 폰 중 **그 결제 앱이 깔린 폰**만 고른다 — 첫 폰으로 가면 결제 앱이 없는 폰
    // (다른 일에 쓰는 폰)에 결제 탭이 찍힐 수 있다(2026-09-29: 플립은 得物 전용, 결제 앱은 A426N 에만 있다)
    const candidates = wantedPhone ? [wantedPhone.serial] : serialsFor(account.id)
    const withApp: string[] = []
    for (const s of candidates) {
      const res = await deps.adb
        .run(shellArgs(s, ['pm', 'path', PAY_PROVIDERS[req.provider].packageName]), 8000)
        .catch(() => null)
      if (res && res.code === 0 && /package:/.test(res.stdout)) withApp.push(s)
    }
    const serial = withApp[0]
    if (candidates.length && !serial) {
      ctx.onStep(
        tr('phone.payRejected', {
          reason: `${PAY_PROVIDERS[req.provider].packageName} 가 깔린 폰이 없다`
        }),
        false
      )
      return { ok: false, reason: 'no-phone' }
    }
    if (!serial) {
      ctx.onStep(tr('phone.payRejected', { reason: tr('phone.gateNoPhone') }), false)
      return { ok: false, reason: 'no-phone' }
    }
    const spec = PAY_PROVIDERS[req.provider]
    const openerId = page.activeTabId()

    // 화면을 볼 때마다 비밀번호 화면 여부를 표식에 반영한다 — 화면 전송이 이 값을 본다
    const screen = async (s: string): Promise<PhoneScreen> => {
      const got = await deps.ops.screen(s)
      if (isSecretScreen(got, spec)) deps.secretGate.mark(s)
      else deps.secretGate.clear(s)
      return got
    }

    // 앱 완료 화면보다 웹 리다이렉트가 늦을 수 있어 몇 초 동안 다시 본다
    const webSuccess = async (): Promise<boolean> => {
      for (let i = 0; i < WEB_SUCCESS_TRIES; i++) {
        if (await page.paymentSucceeded(openerId)) return true
        if (ctx.cancelled()) return false
        await sleep(WEB_SUCCESS_INTERVAL_MS)
      }
      return false
    }

    const runDeps: PayRunDeps = {
      phones: {
        screen,
        tap: deps.ops.tap,
        screenshot: deps.ops.screenshot,
        // 시험 입력(dry-run)을 취소하고 키패드에서 빠져나올 때만 쓴다
        back: (s) => deps.ops.key(s, 'back'),
        // 결제창 숫자코드(롯데카드 앱카드) 입력 — 비밀 값은 지나가지 않는다
        typeText: (s, text) => deps.ops.typeText(s, text),
        // 롯데카드 로카페이 카드 캐러셀 넘기기(카드 그림을 누르면 이용내역이 열린다) — 기존 adb swipe
        swipe: (s, from, to, ms) => deps.ops.swipe(s, from, to, ms)
      },
      matchesNativeLotteRequest: async (s, fingerprint) =>
        (await nativeLotteRequestFingerprint(deps.adb, s)) === fingerprint,
      handleLotteArs: async (serial) => {
        const callStates = async (): Promise<string[]> => {
          const result = await deps.adb.run(shellArgs(serial, ['dumpsys', 'telephony.registry']), 10000)
          if (result.code !== 0) return []
          return [...result.stdout.matchAll(/mCallState=(\d)/g)].map((m) => m[1])
        }
        return runLotteArs({
          screen: () => screen(serial),
          tap: (point) => deps.ops.tap(serial, point.x, point.y),
          swipe: (from, to) => deps.ops.swipe(serial, from, to, 220),
          ringing: async () => (await callStates()).includes('1'),
          active: async () => (await callStates()).includes('2'),
          answer: async () => {
            const result = await deps.adb.run(shellArgs(serial, ['input', 'keyevent', 'KEYCODE_HEADSETHOOK']), 10000)
            if (result.code !== 0) return false
            for (let i = 0; i < 8; i++) {
              if ((await callStates()).includes('2')) return true
              await sleep(250)
            }
            return false
          },
          sleep
        })
      },
      // 폰이 잠들어 있으면 결제 앱 화면을 못 읽는다 — 앱을 부르기 전에 깨운다(실기 2026-09-30)
      launchApp: async (serial, link) => {
        await ensureAwake(deps.adb, serial).catch(() => {})
        await createLaunchApp(deps.adb)(serial, link)
      },
      // 결제 요청 알림을 누르는 것이 가장 짧은 길이다. 누를 알림은 알림 기록에서 **그 결제 앱이 올린 것**만 고르고
      // 제목이 정확히 같은 요소만 누른다 — 카카오톡의 "토스" 메시지 같은 남의 알림은 후보가 되지 않는다
      notifications: {
        open: async (serial) => {
          await ensureAwake(deps.adb, serial).catch(() => {})
          await deps.adb.run(shellArgs(serial, ['cmd', 'statusbar', 'expand-notifications']), 10000)
        },
        close: async (serial) =>
          void (await deps.adb.run(shellArgs(serial, ['cmd', 'statusbar', 'collapse']), 10000)),
        list: async (serial, packageName) =>
          parseAppNotifications(
            (
              await deps.adb.run(
                shellArgs(serial, ['dumpsys', 'notification', '--noredact']),
                15000
              )
            ).stdout,
            packageName
          )
      },
      confirm: (action) => ctx.confirm(action, 'danger'),
      vault: deps.vault,
      vaultUnlocked: () => deps.vault.state() === 'unlocked',
      keypad: { fromUiTree: keypadFromUiTree, fromVisual: deps.readKeypad },
      webSuccess,
      // 결제수단까지 남겨야 "새 (사이트 × 결제수단) 조합" 을 다음에 알아볼 수 있다
      record: (e) => deps.repo.recordAuthEvent({ ...e, payMethod: req.methodLabel }),
      // 실패 통지는 진행 로그 한 줄로만 남긴다(이미지는 채팅으로 내보내지 않는다)
      notify: (message) => ctx.onStep(message, false),
      onStep: ctx.onStep,
      now,
      sleep,
      handoff: ctx.handoff
    }

    // 폰 관제탑: 결제 승인은 가장 급한 일(pay) — 조회·선물 작업에 양보를 받고 열쇠를 쥔 채 승인한다.
    // 바깥에서 이미 열쇠를 쥔 호출(무신사머니 상품권 등)은 그 주인 이름(leaseOwner)으로 같이 쓴다(스스로를 기다리지 않게)
    const leaseOwner = req.leaseOwner?.trim() || appLeaseOwner('pay')
    const lease = await arbiter.acquire(serial, leaseOwner, 'pay', `결제 승인 ${req.methodLabel}`, PAY_LEASE_WAIT_MS)
    if (!lease.ok) {
      ctx.onStep(tr('phone.payRejected', { reason: `폰을 다른 작업이 쓰는 중(${lease.holder})` }), false)
      return { ok: false, reason: 'no-phone', detail: `phone busy: ${lease.holder}` }
    }
    try {
      return await runPayApproval(runDeps, {
        provider: req.provider,
        amountKrw: req.amountKrw,
        merchant: req.merchant,
        methodLabel: req.methodLabel,
        ...(req.card === undefined ? {} : { cardHint: req.card }),
        // 짝이 정해졌을 때만(롯데카드): 쓸어 고를 카드와 비밀번호를 읽을 결제 수단 항목이 이것으로 정해진다
        ...(vaultProvider === undefined ? {} : { vaultProvider }),
        ...(req.dryRunDigits === undefined ? {} : { dryRunDigits: req.dryRunDigits }),
        ...(req.code === undefined ? {} : { code: req.code }),
        ...(req.nativeLotteRequest === undefined ? {} : { nativeLotteRequest: req.nativeLotteRequest }),
        phoneLabel: deps.phones.list().find((p) => p.serial === serial)?.label ?? serial,
        accountId: account.id,
        phoneId: phoneIdOf(serial),
        serial,
        siteHost,
        jobId: ctx.jobId,
        confirmFirst: deps.settings().permissionMode !== 'full'
      })
    } finally {
      // 결제가 끝나면 화면 전송을 곧바로 되살린다(만료를 기다리지 않는다)
      deps.secretGate.clear(serial)
      // 우리가 받은 열쇠만 놓는다 — 바깥 주인(leaseOwner)의 열쇠는 그쪽이 놓는다
      if (!req.leaseOwner?.trim() && !('skipped' in lease)) await arbiter.release(serial, leaseOwner).catch(() => {})
    }
  }

  const defaultSerial = (): string | null =>
    serialsFor(accountFor(deps.page.host())?.id ?? null)[0] ?? null

  return { waitForSmsCode, approvePayment, defaultSerial }
}
