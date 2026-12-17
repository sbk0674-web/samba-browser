// 간편결제 앱 승인 흐름. 상한 검사·확인 카드·상태 전이와 "재시도 없음" 을 단언한다

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'

// SDK 의 tool() 을 얇게 대체해 도구 핸들러를 직접 부른다(다른 agent 테스트와 같은 방식)
vi.mock('@anthropic-ai/claude-agent-sdk', () => ({
  tool: (
    name: string,
    description: string,
    schema: unknown,
    handler: (args: Record<string, unknown>) => Promise<unknown>
  ) => ({ name, description, schema, handler }),
  createSdkMcpServer: (o: unknown) => o
}))

import {
  PAY_APP_TO_PAYMENT_PROVIDER,
  PAY_PROVIDERS,
  cardNameOf,
  cardPatternOf,
  findPayNotification,
  parseAppNotifications,
  checkPaymentGate,
  isSecretScreen,
  nextPayState,
  runPayApproval,
  type PayRequest,
  type PayResult,
  type PayRunDeps,
  cardStep,
  selectedCardOf,
  swipeCardWant,
  swipePairFromRequest,
  swipeSelectedCard
} from '../src/main/phone/pay'
import { createPayTool, PAY_TOOL_NAME, PHONE_TOOL_NAMES } from '../src/main/agent/tools-phone'
import { SAMBA_TOOL_NAMES } from '../src/main/agent/tools'
import { keypadFromUiTree } from '../src/main/phone/pay-secret'
import { runLotteArs } from '../src/main/phone/ars-flow'

// 사용자가 설정에 적어 넣은 상한(테스트용 값). 기본값은 둘 다 없음(0)이다
import type { PhoneElement, PhoneScreen } from '../src/shared/phone-snapshot'
import type { KeypadLayout } from '../src/main/ai/visual'

const SERIAL = 'R3CRA05HY3R'
const TOSS = PAY_PROVIDERS.toss

function el(id: number, text: string, extra: Partial<PhoneElement> = {}): PhoneElement {
  return {
    id,
    text,
    className: 'android.widget.Button',
    clickable: true,
    bounds: { l: 0, t: id * 100, r: 200, b: id * 100 + 60 },
    center: { x: 100, y: id * 100 + 30 },
    isSecret: false,
    ...extra
  }
}

function screen(app: string, elements: PhoneElement[] = []): PhoneScreen {
  return { serial: SERIAL, width: 720, height: 1600, app, elements }
}

const fullLayout: KeypadLayout = {
  digits: Object.fromEntries(
    ['0', '1', '2', '3', '4', '5', '6', '7', '8', '9'].map((d) => [
      d,
      { x: Number(d) * 10, y: 500 }
    ])
  )
}

function request(over: Partial<PayRequest> = {}): PayRequest {
  return {
    provider: 'toss',
    amountKrw: 12_000,
    merchant: '삼바상회',
    methodLabel: '토스페이',
    phoneLabel: '내 폰',
    accountId: 7,
    phoneId: 1,
    serial: SERIAL,
    siteHost: 'shop.example.com',
    jobId: 'job-1',
    ...over
  }
}

interface Harness {
  deps: PayRunDeps
  screens: PhoneScreen[]
  taps: Array<[string, number, number]>
  /** typeText 로 친 글자(숫자코드) */
  typed: string[]
  /** 뒤로 키를 누른 폰 목록(시험 입력 취소) */
  backs: string[]
  /** 가로 쓸기(로카페이 카드 캐러셀) */
  swipes: Array<{ from: { x: number; y: number }; to: { x: number; y: number } }>
  confirm: ReturnType<typeof vi.fn>
  tapPassword: ReturnType<typeof vi.fn>
  records: Array<{ kind: string; ok: boolean; dryRunDigits?: number }>
  notices: Array<{ message: string; hasImage: boolean }>
  steps: Array<{ label: string; ok: boolean }>
}

/** screens 를 순서대로 돌려주고, 다 쓰면 마지막 화면을 계속 돌려준다 */
function harness(
  opts: {
    screens?: PhoneScreen[]
    confirmResult?: boolean
    vaultUnlocked?: boolean
    webSuccess?: boolean
    password?: 'ok' | 'locked' | 'not-found' | 'ambiguous' | 'layout-incomplete'
    uiKeypad?: KeypadLayout | null
    visualKeypad?: KeypadLayout | null
    screenshotSecret?: boolean
  } = {}
): Harness {
  const screens = opts.screens ?? [screen('viva.republica.toss')]
  const taps: Array<[string, number, number]> = []
  const backs: string[] = []
  const swipes: Harness['swipes'] = []
  const typed: string[] = []
  const records: Array<{ kind: string; ok: boolean; dryRunDigits?: number }> = []
  const notices: Array<{ message: string; hasImage: boolean }> = []
  const steps: Array<{ label: string; ok: boolean }> = []
  const confirm = vi.fn(async () => opts.confirmResult ?? true)
  const tapPassword = vi.fn(async () => opts.password ?? 'ok')
  let idx = 0
  let clock = 1000

  const deps: PayRunDeps = {
    phones: {
      screen: async () => screens[Math.min(idx++, screens.length - 1)],
      tap: async (serial, x, y) => {
        taps.push([serial, x, y])
      },
      screenshot: async () =>
        opts.screenshotSecret
          ? { png: Buffer.alloc(0), secret: true }
          : { png: Buffer.from([1, 2, 3]), secret: false },
      back: async (serial) => {
        backs.push(serial)
      },
      typeText: async (_serial, text) => {
        typed.push(text)
        return 'ok'
      },
      swipe: async (_serial, from, to) => {
        swipes.push({ from, to })
      }
    },
    launchApp: vi.fn(async () => {}),
    confirm,
    vault: {
      state: () => 'unlocked',
      getPaymentSecretForFill: () => ({ value: '149072' })
    },
    vaultUnlocked: () => opts.vaultUnlocked ?? true,
    keypad: {
      fromUiTree: () => (opts.uiKeypad === undefined ? fullLayout : opts.uiKeypad),
      fromVisual: async () => opts.visualKeypad ?? null
    },
    webSuccess: async () => opts.webSuccess ?? true,
    record: (e) =>
      records.push({
        kind: e.kind,
        ok: e.ok,
        ...(e.dryRunDigits === undefined ? {} : { dryRunDigits: e.dryRunDigits })
      }),
    notify: (message, png) => notices.push({ message, hasImage: png !== undefined }),
    onStep: (label, ok) => steps.push({ label, ok }),
    now: () => (clock += 10),
    sleep: async () => {},
    tapPassword
  }
  return { deps, screens, taps, backs, swipes, typed, confirm, tapPassword, records, notices, steps }
}

describe('롯데카드 앱카드(lottecard)', () => {
  const LC = PAY_PROVIDERS.lottecard
  const APP = 'com.lcacApp'
  // 로카페이 홈(실기 2026-11-30 uiautomator): 캐러셀 카드 순서 LOCA → SKYPASS → 모바일이즐.
  // 세 카드 모두 desc 에 '선택됨' 이 붙어 있다 — 선택 카드는 tv_select_card_name + tv_select_card_number 로만 안다
  const CARDS: Array<[string, string]> = [
    ['LOCA Professional', '1832'],
    ['SKYPASS롯데 플래티넘 체크카드', '7053'],
    ['모바일이즐', '2818']
  ]
  const CARD_XS = [46, 360, 674]
  const NUMBER_CODE = { x: 561, y: 727 }
  const rid = (n: string): string => `com.lcacApp:id/${n}`
  const lcHome = (selected: number): PhoneScreen => {
    const views: PhoneElement[] = []
    for (let slot = -1; slot <= 1; slot++) {
      const card = CARDS[selected + slot]
      if (!card) continue
      const x = CARD_XS[slot + 1]
      const y = slot === 0 ? 397 : 411
      views.push(
        el(40 + slot + 1, '', {
          className: 'android.widget.FrameLayout',
          resourceId: rid('c_card_root_view'),
          contentDesc: `선택됨, ${card[0]} ${card[1]}, 버튼, 이용내역 보기`,
          center: { x, y },
          bounds: { l: x - 150, t: y - 90, r: x + 150, b: y + 90 }
        })
      )
    }
    return {
      ...screen(APP, [
        el(31, '로카페이', { clickable: false, resourceId: rid('tv_title') }),
        el(32, CARDS[selected][0], { clickable: false, resourceId: rid('tv_select_card_name') }),
        el(33, CARDS[selected][1], { clickable: false, resourceId: rid('tv_select_card_number') }),
        ...views,
        el(35, '현장결제', { resourceId: rid('tv_offline_pay') }),
        el(36, 'QR스캔', { resourceId: rid('tv_qr_pay') }),
        el(37, '숫자 코드', {
          resourceId: rid('tv_number_code_pay'),
          center: NUMBER_CODE,
          bounds: { l: 480, t: 690, r: 640, b: 764 }
        })
      ]),
      height: 1500
    }
  }
  const home = lcHome(0)
  /** 카드 그림(c_card_root_view)을 누른 적이 있는가 — 누르면 이용내역 웹뷰가 열린다 */
  const tappedCardView = (h: Harness): boolean =>
    h.taps.some(([, x, y]) => CARD_XS.includes(x) && (y === 397 || y === 411))
  // 숫자코드 화면: 안내 문구 + 키패드 뷰(눌러야 키패드가 뜬다)
  const codeIntro = screen(APP, [
    el(4, '숫자코드 입력', { clickable: false }),
    el(5, 'PC 화면의 숫자코드를 입력해주세요.', { clickable: false }),
    el(6, '', { contentDesc: '숫자코드(7자리) 입력 키패드, 버튼' })
  ])
  // 숫자코드 키패드 화면(실기 2026-11-30 덤프): 제목 '숫자코드 입력' + 자리 표시 동그라미 circle_password_btn 7개
  // (resource-id 때문에 isSecret 로 잡힌다 — 이것 때문에 비밀번호 화면으로 오판했다) + 섞인 키패드(desc 0~9·삭제·입력완료)
  const digits = ['2', '8', '6', '9', '7', '3', '1', '4', '0', '5']
  const codeKeypad = screen(APP, [
    el(1, '', { className: 'android.view.ViewGroup', clickable: false, resourceId: rid('cl_root_view') }),
    el(2, '', {
      className: 'android.widget.RelativeLayout',
      clickable: false,
      resourceId: rid('transKeypad_main')
    }),
    el(7, '숫자코드 입력', {
      className: 'android.widget.TextView',
      clickable: false,
      resourceId: rid('input_auth_title')
    }),
    ...Array.from({ length: 7 }, (_, k) =>
      el(50 + k, '', {
        resourceId: rid('circle_password_btn'),
        clickable: false,
        isSecret: true,
        center: { x: 100 + k * 70, y: 300 },
        bounds: { l: 80 + k * 70, t: 280, r: 120 + k * 70, b: 320 }
      })
    ),
    ...digits.map((d, i) => el(10 + i, '', { className: 'android.widget.ImageView', contentDesc: d })),
    el(29, '', { className: 'android.widget.ImageView', contentDesc: '삭제' }),
    el(30, '', { className: 'android.widget.ImageView', contentDesc: '입력완료' })
  ])
  const password = screen(APP, [
    el(8, '결제 비밀번호 6자리', { clickable: false }),
    el(9, '', { isSecret: true })
  ])
  const done = screen(APP, [el(10, '결제가 완료되었습니다', { clickable: false })])

  const withCodeKeypad = (h: Harness): void => {
    // 코드 키패드는 화면에서 읽는다(안내 화면엔 키패드가 없다) — 비밀번호 키패드만 시험용 배치.
    // 숫자코드 화면에도 비밀 칸(circle_password_btn)이 있으니 isSecret 가 아니라 제목 글자로 가른다
    h.deps.keypad.fromUiTree = (s) =>
      s.elements.some((e) => e.text.includes('숫자코드')) ? keypadFromUiTree(s) : fullLayout
  }
  /** 코드 입력 뒤 [입력완료]를 누르기까지: 코드 친 화면 + 남아 있는 화면 3번(3번째에 누름) */
  const codeThenDone = [codeKeypad, codeKeypad, codeKeypad, codeKeypad]

  it.each([true, false])('rechecks the mobile LOCA request even when the keypad has no password title (%s)', async (same) => {
    const h = harness({ screens: [screen(APP, [el(9, '', { isSecret: true })])] })
    const launch = vi.fn()
    h.deps.launchApp = launch
    h.deps.matchesNativeLotteRequest = vi.fn().mockResolvedValueOnce(true).mockResolvedValueOnce(same)
    const result = await runPayApproval(h.deps, request({
      provider: 'lottecard',
      amountKrw: 50_000,
      merchant: '카카오 선물하기',
      cardHint: 'SKYPASS',
      vaultProvider: 'other',
      nativeLotteRequest: 'a'.repeat(64)
    }))
    expect(result.ok).toBe(same)
    expect(launch).not.toHaveBeenCalled()
    expect(h.tapPassword).toHaveBeenCalledTimes(same ? 1 : 0)
    if (same) expect(h.tapPassword).toHaveBeenCalledWith(expect.objectContaining({ provider: 'other' }))
  })

  it('LOCA 가 이미 선택돼 있으면 쓸지 않고 숫자 코드 → 키패드 뷰 → 코드 → 입력완료 → 결제 비밀번호 → 완료(appOnly)', async () => {
    const h = harness({ screens: [home, codeIntro, ...codeThenDone, password, done] })
    withCodeKeypad(h)
    const r = await runPayApproval(h.deps, request({ provider: 'lottecard', code: '7826101' }))
    expect(r).toEqual({ ok: true })
    expect(h.swipes).toEqual([])
    expect(tappedCardView(h)).toBe(false)
    // 경로: 숫자 코드(561,727) → 키패드 뷰(6)
    expect(h.taps[0].slice(1)).toEqual([NUMBER_CODE.x, NUMBER_CODE.y])
    const ys = h.taps.map((t) => t[2])
    expect(ys[1]).toBe(630)
    // 코드 7826101 자리를 키패드 배치대로: 7→id14, 8→11, 2→10, 6→12, 1→16, 0→18, 1→16
    expect(ys.slice(2, 9)).toEqual([1430, 1130, 1030, 1230, 1630, 1830, 1630])
    // 그다음 [입력완료](30)
    expect(ys[9]).toBe(3030)
    expect(h.typed).toEqual([])
    expect(h.tapPassword).toHaveBeenCalledTimes(1)
    expect(h.tapPassword.mock.calls[0][0]).toMatchObject({ provider: 'lottecard' })
    expect(h.steps.some((s) => s.label.includes('LOCA Professional 1832'))).toBe(true)
  })

  it('cardHint 가 지금 선택된 카드(SKYPASS)면 쓸지 않고 숫자 코드를 누른다', async () => {
    for (const hint of ['SKYPASS', '7053', 'SKYPASS롯데 플래티넘 체크카드 7053', 'skypass 롯데']) {
      const h = harness({ screens: [lcHome(1), codeIntro] })
      await runPayApproval(h.deps, request({ provider: 'lottecard', code: '7826101', cardHint: hint }))
      expect(h.swipes).toEqual([])
      expect(h.taps[0].slice(1)).toEqual([NUMBER_CODE.x, NUMBER_CODE.y])
      expect(tappedCardView(h)).toBe(false)
    }
  })

  it('cardHint 가 없으면 LOCA Professional 1832 — SKYPASS 가 선택돼 있으면 왼쪽 카드로 쓴 뒤 숫자 코드', async () => {
    const h = harness({ screens: [lcHome(1), lcHome(0), codeIntro] })
    await runPayApproval(h.deps, request({ provider: 'lottecard', code: '7826101' }))
    // 왼쪽 카드를 가운데로: 손가락 왼→오(720 폭 기준 216 → 518), 높이는 가운데 카드 y
    expect(h.swipes).toEqual([{ from: { x: 216, y: 397 }, to: { x: 518, y: 397 } }])
    expect(h.taps[0].slice(1)).toEqual([NUMBER_CODE.x, NUMBER_CODE.y])
    expect(tappedCardView(h)).toBe(false)
  })

  it('카드사 이름뿐인 지시("롯데카드")는 기본 카드(LOCA 1832)로 본다', async () => {
    const h = harness({ screens: [lcHome(1), lcHome(0), codeIntro] })
    await runPayApproval(
      h.deps,
      request({ provider: 'lottecard', code: '7826101', cardHint: '롯데카드' })
    )
    expect(h.swipes).toHaveLength(1)
    expect(h.swipes[0].from.x).toBeLessThan(h.swipes[0].to.x)
  })

  it('오른쪽 카드(모바일이즐 2818)를 원하면 오→왼으로 쓴다', async () => {
    const h = harness({ screens: [lcHome(1), lcHome(2), codeIntro] })
    await runPayApproval(h.deps, request({ provider: 'lottecard', code: '7826101', cardHint: '2818' }))
    expect(h.swipes).toEqual([{ from: { x: 518, y: 397 }, to: { x: 216, y: 397 } }])
    expect(h.taps[0].slice(1)).toEqual([NUMBER_CODE.x, NUMBER_CODE.y])
  })

  it('두 칸 떨어진 카드는 두 번 쓴다(LOCA → SKYPASS → 모바일이즐)', async () => {
    const h = harness({ screens: [lcHome(0), lcHome(1), lcHome(2), codeIntro] })
    await runPayApproval(
      h.deps,
      request({ provider: 'lottecard', code: '7826101', cardHint: '모바일이즐' })
    )
    expect(h.swipes).toHaveLength(2)
    expect(h.swipes.every((s) => s.from.x > s.to.x)).toBe(true)
    expect(h.taps[0].slice(1)).toEqual([NUMBER_CODE.x, NUMBER_CODE.y])
  })

  it('원하는 카드가 없으면 쓸기 상한(6회) 뒤 card-not-found — 숫자 코드도 카드 그림도 누르지 않는다', async () => {
    const h = harness({ screens: [lcHome(1)] })
    const r = await runPayApproval(
      h.deps,
      request({ provider: 'lottecard', code: '7826101', cardHint: '현대 9999' })
    )
    expect(r.ok).toBe(false)
    expect(r.reason).toBe('card-not-found')
    expect(h.swipes).toHaveLength(6)
    // 안 보이는 카드: 먼저 오른쪽, 선택 카드가 그대로면(끝) 한 번 방향을 뒤집는다
    expect(h.swipes[0].from.x).toBeGreaterThan(h.swipes[0].to.x)
    expect(h.swipes[1].from.x).toBeLessThan(h.swipes[1].to.x)
    expect(h.taps).toEqual([])
    expect(h.tapPassword).not.toHaveBeenCalled()
  })

  it('쓸기를 못 하는 실행기면 card-not-found(다른 카드로 결제하지 않는다)', async () => {
    const h = harness({ screens: [lcHome(1)] })
    delete h.deps.phones.swipe
    const r = await runPayApproval(h.deps, request({ provider: 'lottecard', code: '7826101' }))
    expect(r.reason).toBe('card-not-found')
    expect(h.taps).toEqual([])
  })

  it('선택 카드 글자를 못 읽는 화면(이용내역 웹뷰 등)에서는 아무것도 누르지 않는다 — 숫자코드 키패드가 보여도', async () => {
    const webview = screen(APP, [el(50, '', { resourceId: rid('webview_other') })])
    const h = harness({ screens: [webview, codeKeypad] })
    h.deps.keypad.fromUiTree = (s) => keypadFromUiTree(s)
    const r = await runPayApproval(h.deps, request({ provider: 'lottecard', code: '7826101' }))
    expect(r.reason).toBe('stuck')
    expect(h.taps).toEqual([])
    expect(h.swipes).toEqual([])
    expect(h.tapPassword).not.toHaveBeenCalled()
  })

  // --- 숫자코드 화면 ≠ 결제 비밀번호 화면(실기 2026-11-30: 코드 7칸 중 6칸에 결제 비밀번호가 눌림) ---------------

  /** 비밀번호 입력이 불렸을 때까지 누른 탭 수를 남긴다 */
  const trackPasswordAt = (h: Harness): number[] => {
    const at: number[] = []
    h.tapPassword.mockImplementation(async () => {
      at.push(h.taps.length)
      return 'ok'
    })
    return at
  }
  const CODE_YS = [1430, 1130, 1030, 1230, 1630, 1830, 1630]
  const DONE_Y = 3030

  it('숫자코드 화면은 캡처 차단 판정(isSecretScreen)은 그대로 비밀 화면이다', () => {
    expect(isSecretScreen(codeKeypad, LC)).toBe(true)
  })

  it('① 자리 표시 동그라미(isSecret)가 있는 숫자코드 화면에서 결제 비밀번호가 아니라 코드 7자리를 누른다', async () => {
    const h = harness({ screens: [home, codeKeypad, password, done] })
    withCodeKeypad(h)
    const vaultGet = vi.fn(() => ({ value: '149072' }))
    h.deps.vault.getPaymentSecretForFill = vaultGet
    const at = trackPasswordAt(h)
    await runPayApproval(h.deps, request({ provider: 'lottecard', code: '7826101' }))
    const ys = h.taps.map((t) => t[2])
    expect(ys[0]).toBe(NUMBER_CODE.y)
    expect(ys.slice(1, 8)).toEqual(CODE_YS)
    // 비밀번호는 코드 7자리를 다 누른 뒤에야(코드 화면이 사라진 뒤) 한 번 — 그 전엔 금고 조회도 없다
    expect(at).toEqual([8])
    expect(vaultGet).not.toHaveBeenCalled()
    expect(h.steps.some((s) => s.label === '결제창 숫자코드 입력')).toBe(true)
  })

  it('② 코드를 넣은 뒤 숫자코드 화면이 계속 남아 있으면 비밀번호를 누르지 않고 기다리다 stuck', async () => {
    const h = harness({ screens: [home, codeKeypad] })
    withCodeKeypad(h)
    const r = await runPayApproval(h.deps, request({ provider: 'lottecard', code: '7826101' }))
    expect(r.reason).toBe('stuck')
    expect(h.tapPassword).not.toHaveBeenCalled()
    const ys = h.taps.map((t) => t[2])
    expect(ys.slice(1, 8)).toEqual(CODE_YS)
    // ③ 남아 있는 동안 [입력완료]는 한 번만
    expect(ys.filter((y) => y === DONE_Y)).toHaveLength(1)
    expect(ys).toHaveLength(9)
  })

  it('롯데 비밀번호 뒤 완료 화면을 놓치면 화면 내용 없이 상태만 기록한다', async () => {
    const waiting = screen(APP, [el(99, '개인정보는 기록하지 않음')])
    const h = harness({ screens: [home, codeIntro, ...codeThenDone, password, waiting] })
    withCodeKeypad(h)
    const r = await runPayApproval(h.deps, request({ provider: 'lottecard', code: '7826101' }))
    expect(r.reason).toBe('verify-failed')
    const diagnostic = h.steps.find((s) => s.label.startsWith('롯데 승인 진단:'))?.label
    expect(diagnostic).toContain('앱화면=true')
    expect(diagnostic).toContain('완료표식=false')
    expect(diagnostic).not.toContain('개인정보')
  })

  it('③ [입력완료]는 코드 화면이 2폴링 넘게 남을 때만 — 2폴링 안에 넘어가면 누르지 않는다', async () => {
    const quick = harness({ screens: [home, codeKeypad, codeKeypad, codeKeypad, password, done] })
    withCodeKeypad(quick)
    expect(
      await runPayApproval(quick.deps, request({ provider: 'lottecard', code: '7826101' }))
    ).toEqual({ ok: true })
    expect(quick.taps.map((t) => t[2])).not.toContain(DONE_Y)

    const slow = harness({ screens: [home, ...codeThenDone, codeKeypad, password, done] })
    withCodeKeypad(slow)
    const at = trackPasswordAt(slow)
    expect(
      await runPayApproval(slow.deps, request({ provider: 'lottecard', code: '7826101' }))
    ).toEqual({ ok: true })
    const ys = slow.taps.map((t) => t[2])
    // 숫자 코드 → 코드 7자리 → (2폴링 대기) → 입력완료 한 번 → (남아 있어도 다시 안 누름) → 비밀번호
    expect(ys).toEqual([NUMBER_CODE.y, ...CODE_YS, DONE_Y])
    expect(at).toEqual([9])
  })

  it('④ 코드 뒤 비밀번호 화면(codeHint 글자 없음)에서 other 항목으로 비밀번호를 누르고 완료', async () => {
    const h = harness({ screens: [lcHome(1), ...codeThenDone, password, done] })
    withCodeKeypad(h)
    const at = trackPasswordAt(h)
    const r = await runPayApproval(
      h.deps,
      request({ provider: 'lottecard', code: '7826101', vaultProvider: 'other' })
    )
    expect(r).toEqual({ ok: true })
    expect(h.swipes).toEqual([])
    expect(h.tapPassword).toHaveBeenCalledTimes(1)
    expect(h.tapPassword.mock.calls[0][0]).toMatchObject({ provider: 'other', accountId: 7 })
    expect(at).toEqual([9])
  })

  it('⑤ dryRunDigits 를 줘도 숫자코드는 전부 넣고, 비밀번호만 일부 누른 뒤 취소한다', async () => {
    const h = harness({ screens: [home, codeKeypad, password, password] })
    withCodeKeypad(h)
    const r = await runPayApproval(
      h.deps,
      request({ provider: 'lottecard', code: '7826101', dryRunDigits: 2 })
    )
    expect(r.ok).toBe(false)
    expect(r.reason).toBe('dry-run')
    expect(h.taps.map((t) => t[2]).slice(1, 8)).toEqual(CODE_YS)
    expect(h.tapPassword).toHaveBeenCalledTimes(1)
    expect(h.tapPassword.mock.calls[0][0]).toMatchObject({ maxDigits: 2 })
    expect(h.backs).toEqual([SERIAL])
  })

  it('코드 키패드가 떴는데 요청에 code 가 없으면 아무것도 누르지 않고 code-missing', async () => {
    // 홈의 [숫자 코드]·키패드 뷰는 누르지만, 코드 자리는 하나도 누르지 않는다
    const h = harness({ screens: [home, codeKeypad] })
    h.deps.keypad.fromUiTree = (s) => keypadFromUiTree(s)
    const r = await runPayApproval(h.deps, request({ provider: 'lottecard' }))
    expect(r.ok).toBe(false)
    expect(r.reason).toBe('code-missing')
    expect(h.taps).toEqual([[SERIAL, NUMBER_CODE.x, NUMBER_CODE.y]])
  })

  it('swipeCardWant·swipeSelectedCard', () => {
    const sw = LC.swipeCard
    expect(sw).toBeDefined()
    if (!sw) return
    expect(swipeCardWant(sw, undefined)).toBe('LOCA Professional')
    expect(swipeCardWant(sw, '  ')).toBe('LOCA Professional')
    expect(swipeCardWant(sw, '롯데')).toBe('LOCA Professional')
    expect(swipeCardWant(sw, 'SKYPASS')).toBe('SKYPASS')
    expect(swipeSelectedCard(lcHome(1), sw)).toBe('SKYPASS롯데 플래티넘 체크카드 7053')
    expect(swipeSelectedCard(codeIntro, sw)).toBeNull()
    // 경로 첫 단계는 카드 그림이 아니라 [숫자 코드]다
    expect(LC.appPath?.[0].test('숫자 코드')).toBe(true)
    expect(LC.appPath?.some((re) => re.test('선택됨, LOCA Professional 1832, 버튼'))).toBe(false)
  })

  // --- 카드 ↔ 금고 결제 수단 짝(사장님 2026-11-30: 결제 수단 '기타' = SKYPASS 카드) ---------------

  /** LOCA 가 선택된 홈 → SKYPASS 로 쓸기 → 숫자코드 → 결제 비밀번호 → 완료 */
  const skypassScreens = (): PhoneScreen[] => [
    lcHome(0),
    lcHome(1),
    codeIntro,
    codeKeypad,
    codeKeypad,
    password,
    done
  ]

  it('10만원 이상 무신사 결제에서 ARS를 처리하고 기존 승인 확인을 이어간다', async () => {
    const ars = screen(LC.packageName, [el(31, 'ARS인증', { clickable: false }), el(32, 'ARS 전화요청')])
    const h = harness({ screens: [lcHome(0), lcHome(1), codeIntro, codeKeypad, codeKeypad, password, ars, done, done] })
    withCodeKeypad(h)
    h.deps.handleLotteArs = vi.fn(async () => true)
    const r = await runPayApproval(h.deps, request({ provider: 'lottecard', amountKrw: 300_000,
      merchant: '무신사', siteHost: 'sps.lottecard.co.kr', code: '7826101', vaultProvider: 'other' }))
    expect(h.deps.handleLotteArs).toHaveBeenCalledTimes(1)
    expect(r).toEqual({ ok: true })
  })

  it('ARS 입력에 실패하면 성공 처리하지 않는다', async () => {
    const ars = screen(LC.packageName, [el(31, 'ARS인증', { clickable: false }), el(32, 'ARS 전화요청')])
    const h = harness({ screens: [lcHome(0), lcHome(1), codeIntro, codeKeypad, codeKeypad, password, ars, done] })
    withCodeKeypad(h)
    h.deps.handleLotteArs = vi.fn(async () => false)
    const r = await runPayApproval(h.deps, request({ provider: 'lottecard', amountKrw: 300_000,
      merchant: '무신사', code: '7826101', vaultProvider: 'other' }))
    expect(r).toMatchObject({ ok: false, reason: 'verify-failed' })
  })

  it('전화 자막 처리기가 완료되면 기존 폰 승인 성공까지 이어진다', async () => {
    const ars = screen(LC.packageName, [el(31, 'ARS인증', { clickable: false }), el(32, 'ARS 전화요청')])
    const caller = el(40, '롯데카드', { clickable: false })
    const h = harness({ screens: [lcHome(0), lcHome(1), codeIntro, codeKeypad, codeKeypad, password,
      ars, ars,
      screen('phone', [caller, el(41, '통화 어시스트')]),
      screen('phone', [caller, el(42, '텍스트 통화, 버튼')]),
      screen('phone', [caller, el(43, '이 칠 번호를 전화기에 입력해 주세요.', { clickable: false }), el(44, '키패드 열기')]),
      screen('phone', [caller, el(45, '2\nA,B,C'), el(46, '7\nP,Q,R,S')]), done, done] })
    withCodeKeypad(h)
    h.deps.handleLotteArs = async (serial) => runLotteArs({
      screen: () => h.deps.phones.screen(serial), tap: (point) => h.deps.phones.tap(serial, point.x, point.y),
      ringing: async () => true, answer: async () => true,
      // 번호 입력 후 실제 통화가 종료되는 상황을 재현한다.
      active: async () => !h.taps.some(([, , y]) => y === 4630), sleep: async () => {}
    })
    const result = await runPayApproval(h.deps, request({ provider: 'lottecard', amountKrw: 300_000,
      merchant: '무신사', code: '7826101', vaultProvider: 'other' }))
    expect(result).toEqual({ ok: true })
    expect(h.taps.slice(-2)).toEqual([[SERIAL, 100, 4530], [SERIAL, 100, 4630]])
  })

  it('7만원권 기존 결제는 ARS 처리기를 호출하지 않는다', async () => {
    const h = harness({ screens: skypassScreens() })
    withCodeKeypad(h)
    h.deps.handleLotteArs = vi.fn(async () => true)
    const result = await runPayApproval(h.deps, request({ provider: 'lottecard', amountKrw: 70_000,
      merchant: '무신사', code: '7826101', vaultProvider: 'other' }))
    expect(h.deps.handleLotteArs).not.toHaveBeenCalled()
    expect(result).toEqual({ ok: true })
  })

  it('a) vaultProvider=other 면 SKYPASS 로 쓸어 고르고 금고 결제 수단 other 로 비밀번호를 누른다', async () => {
    const h = harness({ screens: skypassScreens() })
    withCodeKeypad(h)
    const r = await runPayApproval(
      h.deps,
      request({ provider: 'lottecard', code: '7826101', vaultProvider: 'other' })
    )
    expect(r).toEqual({ ok: true })
    // LOCA(왼쪽) → SKYPASS(오른쪽 카드를 가운데로): 손가락 오→왼 한 번
    expect(h.swipes).toEqual([{ from: { x: 518, y: 397 }, to: { x: 216, y: 397 } }])
    expect(tappedCardView(h)).toBe(false)
    expect(h.tapPassword).toHaveBeenCalledTimes(1)
    expect(h.tapPassword.mock.calls[0][0]).toMatchObject({ provider: 'other', accountId: 7 })
    // 어느 카드·어느 결제 수단 항목인지 진행 로그 한 줄(요청은 이름만), 실제 고른 카드는 화면 글자(이름+끝자리) 그대로
    expect(
      h.steps.some(
        (s) => s.label.includes('SKYPASS롯데 플래티넘 체크카드') && s.label.includes('기타(other)')
      )
    ).toBe(true)
    expect(h.steps.some((s) => s.label.includes('SKYPASS롯데 플래티넘 체크카드 7053'))).toBe(true)
  })

  it('b) vaultProvider 없이 card=SKYPASS 면 SKYPASS 짝 — 비밀번호도 other 항목', async () => {
    for (const hint of ['SKYPASS', '7053', 'SKYPASS롯데 플래티넘 체크카드 7053']) {
      const h = harness({ screens: skypassScreens() })
      withCodeKeypad(h)
      const r = await runPayApproval(
        h.deps,
        request({ provider: 'lottecard', code: '7826101', cardHint: hint })
      )
      expect(r).toEqual({ ok: true })
      expect(h.swipes).toHaveLength(1)
      expect(h.tapPassword.mock.calls[0][0]).toMatchObject({ provider: 'other' })
    }
  })

  it('b) card=LOCA 나 vaultProvider=lottecard 는 기본 짝(LOCA Professional·lottecard 항목)', async () => {
    const cases: Array<Partial<PayRequest>> = [{ cardHint: 'LOCA' }, { vaultProvider: 'lottecard' }]
    for (const over of cases) {
      const h = harness({ screens: [lcHome(1), lcHome(0), codeIntro, codeKeypad, codeKeypad, password, done] })
      withCodeKeypad(h)
      const r = await runPayApproval(
        h.deps,
        request({ provider: 'lottecard', code: '7826101', ...over })
      )
      expect(r).toEqual({ ok: true })
      // SKYPASS → LOCA(왼쪽 카드를 가운데로)
      expect(h.swipes).toEqual([{ from: { x: 216, y: 397 }, to: { x: 518, y: 397 } }])
      expect(h.tapPassword.mock.calls[0][0]).toMatchObject({ provider: 'lottecard' })
    }
  })

  it('c) 둘 다 없으면 지금 동작 그대로 — LOCA 1832, lottecard 항목', async () => {
    const h = harness({ screens: [home, codeIntro, codeKeypad, codeKeypad, password, done] })
    withCodeKeypad(h)
    const r = await runPayApproval(h.deps, request({ provider: 'lottecard', code: '7826101' }))
    expect(r).toEqual({ ok: true })
    expect(h.swipes).toEqual([])
    expect(h.tapPassword.mock.calls[0][0]).toMatchObject({ provider: 'lottecard' })
    expect(h.steps.some((s) => s.label.includes('롯데카드(lottecard)'))).toBe(true)
  })

  it('짝 밖의 카드(모바일이즐 2818)는 cardHint 대로 고르고 금고 결제 수단은 넘어온 값', async () => {
    const h = harness({ screens: [lcHome(1), lcHome(2), codeIntro] })
    await runPayApproval(
      h.deps,
      request({ provider: 'lottecard', code: '7826101', cardHint: '2818', vaultProvider: 'lottecard' })
    )
    expect(h.swipes).toEqual([{ from: { x: 518, y: 397 }, to: { x: 216, y: 397 } }])
    expect(h.taps[0].slice(1)).toEqual([NUMBER_CODE.x, NUMBER_CODE.y])
  })

  it('d) vaultProvider 와 card 가 서로 다른 짝이면 앱을 열지 않고 card-not-found(detail)', async () => {
    const cases = [
      { vaultProvider: 'lottecard' as const, cardHint: 'SKYPASS' },
      { vaultProvider: 'other' as const, cardHint: 'LOCA Professional 1832' }
    ]
    for (const over of cases) {
      const h = harness({ screens: [lcHome(0)] })
      const r = await runPayApproval(
        h.deps,
        request({ provider: 'lottecard', code: '7826101', ...over })
      )
      expect(r.ok).toBe(false)
      expect(r.reason).toBe('card-not-found')
      expect(r.detail).toContain('vaultProvider')
      expect(h.confirm).not.toHaveBeenCalled()
      expect(h.deps.launchApp).not.toHaveBeenCalled()
      expect(h.taps).toEqual([])
      expect(h.swipes).toEqual([])
      expect(h.tapPassword).not.toHaveBeenCalled()
    }
  })

  // --- 서병기폰(SM-S916N, 1080 폭): 카드 끝자리가 임성희폰과 다르다(사장님 2026-12-01) ---------------
  // LOCA Professional 9641 · SKYPASS롯데 플래티넘 체크카드 0865 · 모바일이즐 2776

  const SEO_CARDS: Array<[string, string]> = [
    ['LOCA Professional', '9641'],
    ['SKYPASS롯데 플래티넘 체크카드', '0865'],
    ['모바일이즐', '2776']
  ]
  const SEO_W = 1080
  const SEO_XS = [69, 540, 1011]
  const SEO_Y = 595
  const SEO_NUMBER_CODE = { x: 842, y: 1090 }
  const seoHome = (
    selected: number,
    opts: { cards?: Array<[string, string]>; width?: number } = {}
  ): PhoneScreen => {
    const cards = opts.cards ?? SEO_CARDS
    const views: PhoneElement[] = []
    for (let slot = -1; slot <= 1; slot++) {
      const card = cards[selected + slot]
      if (!card) continue
      const x = SEO_XS[slot + 1]
      views.push(
        el(40 + slot + 1, '', {
          className: 'android.widget.FrameLayout',
          resourceId: rid('c_card_root_view'),
          contentDesc: `선택됨, ${card[0]} ${card[1]}, 버튼, 이용내역 보기`,
          center: { x, y: SEO_Y },
          // 화면 밖으로 나간 옆 카드는 uiautomator 가 화면 안으로 잘라 준다
          bounds: { l: Math.max(0, x - 225), t: SEO_Y - 135, r: Math.min(SEO_W, x + 225), b: SEO_Y + 135 }
        })
      )
    }
    return {
      serial: 'R3CW60F49RY',
      width: opts.width ?? SEO_W,
      height: 2340,
      app: APP,
      elements: [
        el(31, '로카페이', { clickable: false, resourceId: rid('tv_title') }),
        el(32, cards[selected][0], { clickable: false, resourceId: rid('tv_select_card_name') }),
        el(33, cards[selected][1], { clickable: false, resourceId: rid('tv_select_card_number') }),
        ...views,
        el(37, '숫자 코드', {
          resourceId: rid('tv_number_code_pay'),
          center: SEO_NUMBER_CODE,
          bounds: { l: 722, t: 1035, r: 962, b: 1145 }
        })
      ]
    }
  }
  const seoTappedCardView = (h: Harness): boolean =>
    h.taps.some(([, x, y]) => SEO_XS.includes(x) && y === SEO_Y)

  it('서병기폰: vaultProvider=other 면 SKYPASS 0865 로 쓸어 고르고(1080 폭 좌표) other 항목 비밀번호', async () => {
    const h = harness({
      screens: [seoHome(0), seoHome(1), codeIntro, codeKeypad, codeKeypad, password, done]
    })
    withCodeKeypad(h)
    const r = await runPayApproval(
      h.deps,
      request({ provider: 'lottecard', code: '7826101', vaultProvider: 'other' })
    )
    expect(r).toEqual({ ok: true })
    // 1080 폭: 손가락 오→왼(778 → 324), 높이는 가운데 카드 y
    expect(h.swipes).toEqual([{ from: { x: 778, y: SEO_Y }, to: { x: 324, y: SEO_Y } }])
    expect(seoTappedCardView(h)).toBe(false)
    expect(h.taps[0].slice(1)).toEqual([SEO_NUMBER_CODE.x, SEO_NUMBER_CODE.y])
    expect(h.tapPassword).toHaveBeenCalledTimes(1)
    expect(h.tapPassword.mock.calls[0][0]).toMatchObject({ provider: 'other' })
    // 진행 로그는 실제 화면의 카드 이름 + 끝자리
    expect(h.steps.some((s) => s.label.includes('SKYPASS롯데 플래티넘 체크카드 0865'))).toBe(true)
  })

  it('서병기폰: 지정 없으면 LOCA(9641) — SKYPASS 가 선택돼 있으면 왼쪽 카드로 쓴다', async () => {
    const h = harness({ screens: [seoHome(1), seoHome(0), codeIntro] })
    await runPayApproval(h.deps, request({ provider: 'lottecard', code: '7826101' }))
    expect(h.swipes).toEqual([{ from: { x: 324, y: SEO_Y }, to: { x: 778, y: SEO_Y } }])
    expect(h.taps[0].slice(1)).toEqual([SEO_NUMBER_CODE.x, SEO_NUMBER_CODE.y])
    expect(h.steps.some((s) => s.label.includes('LOCA Professional 9641'))).toBe(true)
  })

  it('서병기폰: 예전 끝자리 요청(LOCA 1832·SKYPASS 7053)도 이름으로 맞춘다', async () => {
    const loca = harness({ screens: [seoHome(0), codeIntro] })
    await runPayApproval(
      loca.deps,
      request({ provider: 'lottecard', code: '7826101', cardHint: 'LOCA Professional 1832' })
    )
    expect(loca.swipes).toEqual([])
    expect(loca.taps[0].slice(1)).toEqual([SEO_NUMBER_CODE.x, SEO_NUMBER_CODE.y])

    const sky = harness({
      screens: [seoHome(0), seoHome(1), codeIntro, codeKeypad, codeKeypad, password, done]
    })
    withCodeKeypad(sky)
    const r = await runPayApproval(
      sky.deps,
      request({
        provider: 'lottecard',
        code: '7826101',
        cardHint: 'SKYPASS롯데 플래티넘 체크카드 7053',
        vaultProvider: 'other'
      })
    )
    expect(r).toEqual({ ok: true })
    expect(sky.swipes).toHaveLength(1)
    expect(sky.tapPassword.mock.calls[0][0]).toMatchObject({ provider: 'other' })
  })

  it('서병기폰: 짝 밖의 카드(모바일이즐 2776)도 끝자리 붙은 요청을 이름으로 고른다', async () => {
    const h = harness({ screens: [seoHome(1), seoHome(2), codeIntro] })
    await runPayApproval(
      h.deps,
      request({ provider: 'lottecard', code: '7826101', cardHint: '모바일이즐 2818', vaultProvider: 'lottecard' })
    )
    expect(h.swipes).toEqual([{ from: { x: 778, y: SEO_Y }, to: { x: 324, y: SEO_Y } }])
    expect(h.taps[0].slice(1)).toEqual([SEO_NUMBER_CODE.x, SEO_NUMBER_CODE.y])
  })

  it('숫자뿐인 요청(0865): 금고 결제 수단이 안 정해졌으면 화면 카드의 짝(other)으로 정한다', async () => {
    const h = harness({
      screens: [seoHome(0), seoHome(1), codeIntro, codeKeypad, codeKeypad, password, done]
    })
    withCodeKeypad(h)
    const r = await runPayApproval(
      h.deps,
      request({ provider: 'lottecard', code: '7826101', cardHint: '0865' })
    )
    expect(r).toEqual({ ok: true })
    expect(h.tapPassword.mock.calls[0][0]).toMatchObject({ provider: 'other' })
  })

  it('화면 카드의 짝과 금고 결제 수단이 어긋나면(0865 + lottecard) 숫자 코드도 비밀번호도 누르지 않고 card-not-found', async () => {
    const h = harness({ screens: [seoHome(0), seoHome(1), codeIntro] })
    const r = await runPayApproval(
      h.deps,
      request({ provider: 'lottecard', code: '7826101', cardHint: '0865', vaultProvider: 'lottecard' })
    )
    expect(r.ok).toBe(false)
    expect(r.reason).toBe('card-not-found')
    expect(r.detail).toContain('vaultProvider')
    expect(h.taps).toEqual([])
    expect(h.tapPassword).not.toHaveBeenCalled()
  })

  it('서병기폰에 SKYPASS 가 없으면 다른 카드로 결제하지 않고 card-not-found', async () => {
    const noSky: Array<[string, string]> = [
      ['LOCA Professional', '9641'],
      ['모바일이즐', '2776']
    ]
    const h = harness({ screens: [seoHome(0, { cards: noSky })] })
    const r = await runPayApproval(
      h.deps,
      request({ provider: 'lottecard', code: '7826101', vaultProvider: 'other' })
    )
    expect(r.reason).toBe('card-not-found')
    expect(h.taps).toEqual([])
    expect(h.tapPassword).not.toHaveBeenCalled()
  })

  it('화면 크기가 덤프에 없으면(width 0) 요소 오른쪽 끝으로 폭을 짐작한다 — 1080 폭 좌표', async () => {
    const h = harness({ screens: [seoHome(1, { width: 0 }), seoHome(0), codeIntro] })
    await runPayApproval(h.deps, request({ provider: 'lottecard', code: '7826101' }))
    expect(h.swipes[0]).toEqual({ from: { x: 324, y: SEO_Y }, to: { x: 778, y: SEO_Y } })
  })

  it('cardNameOf: 끝 4자리만 떼고, 숫자뿐인 글자는 그대로', () => {
    expect(cardNameOf('LOCA Professional 1832')).toBe('LOCA Professional')
    expect(cardNameOf('SKYPASS롯데 플래티넘 체크카드 0865')).toBe('SKYPASS롯데 플래티넘 체크카드')
    expect(cardNameOf('LOCA Professional')).toBe('LOCA Professional')
    expect(cardNameOf('2818')).toBe('2818')
    expect(cardNameOf(' 0865 ')).toBe('0865')
  })

  it('swipePairFromRequest·swipePairForAccount', () => {
    const sw = LC.swipeCard
    if (!sw) throw new Error('swipeCard 없음')
    const loca = { card: 'LOCA Professional', vaultProvider: 'lottecard' }
    const sky = { card: 'SKYPASS롯데 플래티넘 체크카드', vaultProvider: 'other' }
    expect(swipePairFromRequest(sw, 'other', undefined)).toEqual({ kind: 'pair', pair: sky })
    expect(swipePairFromRequest(sw, undefined, 'skypass 롯데')).toEqual({ kind: 'pair', pair: sky })
    expect(swipePairFromRequest(sw, 'other', '7053')).toEqual({ kind: 'pair', pair: sky })
    // 끝 4자리가 붙은 예전 요청도 이름으로 — 어느 폰의 끝자리든
    for (const hint of ['LOCA Professional 1832', 'LOCA Professional 9641']) {
      expect(swipePairFromRequest(sw, undefined, hint)).toEqual({ kind: 'pair', pair: loca })
    }
    for (const hint of ['SKYPASS롯데 플래티넘 체크카드 7053', 'SKYPASS롯데 플래티넘 체크카드 0865']) {
      expect(swipePairFromRequest(sw, undefined, hint)).toEqual({ kind: 'pair', pair: sky })
    }
    // 숫자뿐인 요청은 짝을 정하지 않는다(폰마다 끝자리가 달라 숫자로 짝을 못 정한다 — 화면 카드로 정한다)
    expect(swipePairFromRequest(sw, undefined, '1832')).toEqual({ kind: 'none' })
    expect(swipePairFromRequest(sw, undefined, '0865')).toEqual({ kind: 'none' })
    // 카드사 이름뿐·짝 밖의 카드·빈 값은 요청만으로 못 정한다
    expect(swipePairFromRequest(sw, undefined, '롯데카드')).toEqual({ kind: 'none' })
    expect(swipePairFromRequest(sw, undefined, '모바일이즐')).toEqual({ kind: 'none' })
    expect(swipePairFromRequest(sw, undefined, undefined)).toEqual({ kind: 'none' })
    expect(swipePairFromRequest(sw, 'lottecard', 'SKYPASS').kind).toBe('conflict')
    // 짝이 없는 결제 수단
    expect(swipePairFromRequest(sw, 'toss', undefined).kind).toBe('conflict')
    // 짝 순서: 기본(lottecard) 먼저 — 계정 항목으로 정할 때(c) 이 순서로 본다
    expect(sw.pairs?.map((p) => p.vaultProvider)).toEqual(['lottecard', 'other'])
  })

  it('매핑·계정 호스트가 있다', () => {
    expect(LC.appOnly).toBe(true)
    expect(LC.launchActivity).toContain('AppCardActivity')
    expect(PAY_APP_TO_PAYMENT_PROVIDER.lottecard).toBe('lottecard')
  })
})

describe('PAY_APP_TO_PAYMENT_PROVIDER', () => {
  it('결제앱 4종이 모두 금고 결제 수단으로 이어진다', () => {
    expect(PAY_APP_TO_PAYMENT_PROVIDER).toEqual({
      toss: 'toss',
      payco: 'payco',
      kakaopay: 'kakao',
      naverpay: 'naver',
      alipay: 'alipay',
      lottecard: 'lottecard'
    })
    // 앱 목록과 매핑표가 어긋나면(새 앱 추가 후 매핑 누락) 여기서 걸린다
    expect(Object.keys(PAY_APP_TO_PAYMENT_PROVIDER).sort()).toEqual(
      Object.keys(PAY_PROVIDERS).sort()
    )
  })
})

describe('checkPaymentGate', () => {
  it('금액이 양수고 금고가 열려 있으면 ok — 금액 상한은 두지 않는다', () => {
    expect(checkPaymentGate({ amountKrw: 10_000, vaultUnlocked: true })).toBe('ok')
    expect(checkPaymentGate({ amountKrw: 10_000_000, vaultUnlocked: true })).toBe('ok')
  })

  it('금액이 0 이하면 bad-amount', () => {
    expect(checkPaymentGate({ amountKrw: 0, vaultUnlocked: true })).toBe('bad-amount')
  })

  it('금고가 잠겨 있으면 vault-locked', () => {
    expect(checkPaymentGate({ amountKrw: 10_000, vaultUnlocked: false })).toBe('vault-locked')
  })
})

describe('nextPayState', () => {
  it('앱 패키지가 뜨면 app_steps 로 가고 확인 버튼 번호를 함께 돌려준다', () => {
    const s = screen('viva.republica.toss', [
      el(1, '결제하기'),
      el(90, '결제수단 변경 ・ 설정', { clickable: false })
    ])
    expect(nextPayState('await_app', s, TOSS)).toEqual({ state: 'app_steps', tapElementId: 1 })
  })

  it('앱이 아직 안 떴으면 await_app 을 유지한다', () => {
    const s = screen('com.android.chrome', [el(1, '결제하기')])
    expect(nextPayState('await_app', s, TOSS)).toEqual({ state: 'await_app' })
  })

  it('비밀번호 화면 표식이 보이면 password', () => {
    const s = screen('viva.republica.toss', [el(1, '간편비밀번호 입력', { clickable: false })])
    expect(nextPayState('app_steps', s, TOSS)).toEqual({ state: 'password' })
  })

  it('비밀 입력칸만 있어도 password 로 본다', () => {
    const s = screen('viva.republica.toss', [el(1, '', { isSecret: true, clickable: false })])
    expect(nextPayState('app_steps', s, TOSS)).toEqual({ state: 'password' })
  })

  it('성공 표식이 보이면 verify', () => {
    const s = screen('viva.republica.toss', [el(1, '결제 완료', { clickable: false })])
    expect(nextPayState('app_steps', s, TOSS)).toEqual({ state: 'verify' })
  })

  it('verify 에서 성공 표식을 다시 보면 done', () => {
    const s = screen('viva.republica.toss', [el(1, '결제가 완료되었습니다', { clickable: false })])
    expect(nextPayState('verify', s, TOSS)).toEqual({ state: 'done' })
  })

  it('아무 표식이 없으면 상태를 유지하고 누를 곳을 주지 않는다', () => {
    const s = screen('viva.republica.toss', [el(1, '주문 내역')])
    expect(nextPayState('app_steps', s, TOSS)).toEqual({ state: 'app_steps' })
  })
})

describe('runPayApproval', () => {
  const okScreens = [
    screen('viva.republica.toss', [
      el(1, '결제하기'),
      el(90, '결제수단 변경 ・ 설정', { clickable: false })
    ]),
    screen('viva.republica.toss', [el(2, '간편비밀번호', { clickable: false })]),
    screen('viva.republica.toss', [el(3, '결제 완료', { clickable: false })])
  ]

  it('권한 모드와 무관하게 확인 카드를 정확히 1회 띄운다', async () => {
    const h = harness({ screens: okScreens })
    const r = await runPayApproval(h.deps, request())

    expect(r).toEqual({ ok: true })
    expect(h.confirm).toHaveBeenCalledTimes(1)
    // 카드에 금액·가맹점·결제수단·폰 별칭이 모두 들어간다
    const card = String(h.confirm.mock.calls[0][0])
    expect(card).toContain('12,000')
    expect(card).toContain('삼바상회')
    expect(card).toContain('토스페이')
    expect(card).toContain('내 폰')
  })

  it('사용자가 거부하면 아무것도 누르지 않고 declined', async () => {
    const h = harness({ screens: okScreens, confirmResult: false })
    const r = await runPayApproval(h.deps, request())

    expect(r).toEqual({ ok: false, reason: 'declined' })
    expect(h.taps).toEqual([])
    expect(h.tapPassword).not.toHaveBeenCalled()
    expect(h.deps.launchApp).not.toHaveBeenCalled()
  })

  it('금고가 잠겨 있으면 비밀번호를 건드리지 않는다', async () => {
    const h = harness({ screens: okScreens, vaultUnlocked: false })
    const r = await runPayApproval(h.deps, request())

    expect(r).toEqual({ ok: false, reason: 'vault-locked' })
    expect(h.tapPassword).not.toHaveBeenCalled()
  })

  it('알리페이 결제창이 이미 떠 있으면 앱을 다시 열지 않고 웹 확인 없이 끝낸다', async () => {
    // 실기 2026-10-01: 得物 앱이 띄운 알리페이 결제창 — 제목은 'CVV를 입력하세요'지만 6자리 결제 비밀번호다
    const ali = 'com.eg.android.AlipayGphone'
    const h = harness({
      screens: [
        screen(ali, [el(2, 'CVV를 입력하세요', { clickable: false })]),
        screen(ali, [el(2, 'CVV를 입력하세요', { clickable: false })]),
        screen(ali, [el(3, '결제 성공', { clickable: false })]),
        screen(ali, [el(3, '결제 성공', { clickable: false })])
      ],
      webSuccess: false
    })
    const r = await runPayApproval(h.deps, request({ provider: 'alipay' }))

    expect(r).toEqual({ ok: true })
    expect(h.deps.launchApp).not.toHaveBeenCalled()
    expect(h.tapPassword.mock.calls[0][0]).toMatchObject({ provider: 'alipay' })
  })

  it('淘宝 안에 뜬 알리페이 결제창이 앞에 있으면 알리페이 앱을 다시 열지 않는다', async () => {
    // 실기 2026-10-07: 淘宝 결제창(MspContainerActivity)은 com.taobao.taobao 안에서 뜬다 — 알리페이 앱을 열면 가려져 stuck
    const tb = 'com.taobao.taobao'
    const h = harness({
      screens: [
        screen(tb, [el(2, 'CVV를 입력하세요', { clickable: false })]),
        screen(tb, [el(2, 'CVV를 입력하세요', { clickable: false })]),
        screen(tb, [el(3, '결제 성공', { clickable: false })]),
        screen(tb, [el(3, '결제 성공', { clickable: false })])
      ],
      webSuccess: false
    })
    const r = await runPayApproval(h.deps, request({ provider: 'alipay' }))

    expect(r).toEqual({ ok: true })
    expect(h.deps.launchApp).not.toHaveBeenCalled()
  })

  it('淘宝 알리페이 결제창은 중국어 글자와 숫자 키패드로 비밀 화면을 알아보고, 제목의 支付成功 안내에 속지 않는다', () => {
    const tb = 'com.taobao.taobao'
    const digits = '1234567890'.split('').map((d, i) => el(10 + i, d, { clickable: true }))
    const pw = screen(tb, [
      el(1, '支付成功得15积分', { clickable: false }),
      el(2, '订单金额', { clickable: false }),
      ...digits
    ])
    expect(isSecretScreen(pw, PAY_PROVIDERS.alipay)).toBe(true)
    expect(nextPayState('await_app', pw, PAY_PROVIDERS.alipay).state).toBe('password')
    // 키패드 없는 결제 완료 화면은 비밀 화면이 아니다
    const done = screen(tb, [
      el(1, '支付成功', { clickable: false }),
      el(2, '订单金额', { clickable: false })
    ])
    expect(isSecretScreen(done, PAY_PROVIDERS.alipay)).toBe(false)
  })

  it('결제앱에 맞는 금고 결제 수단을 비밀번호 입력기에 넘긴다', async () => {
    const h = harness({ screens: okScreens })
    await runPayApproval(h.deps, request({ provider: 'toss' }))

    expect(h.tapPassword).toHaveBeenCalledTimes(1)
    // 계정의 결제 비밀번호 아무거나가 아니라 이 앱(토스)의 항목만 읽게 좁혀 넘긴다
    expect(h.tapPassword.mock.calls[0][0]).toMatchObject({ provider: 'toss', accountId: 7 })
  })

  it('롯데카드 밖의 결제앱은 vaultProvider 를 받아도 무시한다(토스 항목 그대로)', async () => {
    const h = harness({ screens: okScreens })
    await runPayApproval(h.deps, request({ provider: 'toss', vaultProvider: 'other' }))
    expect(h.tapPassword.mock.calls[0][0]).toMatchObject({ provider: 'toss' })
    // 카드·결제 수단 로그 줄은 롯데카드에서만
    expect(h.steps.some((s) => s.label.includes('금고 결제 수단'))).toBe(false)
  })

  it('어느 결제 비밀번호인지 좁히지 못하면 password-ambiguous 로 멈춘다', async () => {
    const h = harness({ screens: okScreens, password: 'ambiguous' })
    const r = await runPayApproval(h.deps, request())

    expect(r).toEqual({ ok: false, reason: 'password-ambiguous' })
  })

  it('비밀번호를 넣었는데 성공 표식이 안 뜨면 재시도 없이 verify-failed', async () => {
    const stuck = [
      screen('viva.republica.toss', [el(2, '간편비밀번호', { clickable: false })]),
      screen('viva.republica.toss', [el(2, '간편비밀번호', { clickable: false })])
    ]
    const h = harness({ screens: stuck })
    const r = await runPayApproval(h.deps, request())

    expect(r).toEqual({ ok: false, reason: 'verify-failed' })
    expect(h.tapPassword).toHaveBeenCalledTimes(1)
  })

  it('앱 완료 화면만 보이고 웹 팝업이 성공하지 않으면 실패로 본다', async () => {
    const h = harness({ screens: okScreens, webSuccess: false })
    const r = await runPayApproval(h.deps, request())

    expect(r).toEqual({ ok: false, reason: 'verify-failed' })
  })

  it('성공·실패 모두 app_approve 를 1건만 남긴다', async () => {
    const good = harness({ screens: okScreens })
    await runPayApproval(good.deps, request())
    expect(good.records).toEqual([{ kind: 'app_approve', ok: true }])

    const bad = harness({ screens: okScreens, webSuccess: false })
    await runPayApproval(bad.deps, request())
    expect(bad.records).toEqual([{ kind: 'app_approve', ok: false }])
  })

  it('실패 통지에 스크린샷을 붙이되 비밀번호 화면이면 이미지를 빼고 보낸다', async () => {
    // 일반 화면에서 막힌 경우 — 이미지를 붙인다
    const plain = harness({ screens: [screen('viva.republica.toss', [el(1, '주문 내역')])] })
    await runPayApproval(plain.deps, request())
    expect(plain.notices).toHaveLength(1)
    expect(plain.notices[0].hasImage).toBe(true)

    // 비밀번호 화면에서 막힌 경우 — 이미지 없이 글만 보낸다
    const secret = harness({
      screens: [screen('viva.republica.toss', [el(2, '간편비밀번호', { clickable: false })])],
      webSuccess: false,
      screenshotSecret: true
    })
    await runPayApproval(secret.deps, request())
    expect(secret.notices).toHaveLength(1)
    expect(secret.notices[0].hasImage).toBe(false)
  })

  it('같은 요소를 두 번 연속 탭하지 않는다', async () => {
    // 확인 버튼만 계속 보이는 화면 — 한 번 누른 뒤에는 다시 누르지 않는다
    const h = harness({
      screens: [
        screen('viva.republica.toss', [
          el(1, '결제하기'),
          el(90, '결제수단 변경 ・ 설정', { clickable: false })
        ])
      ]
    })
    const r = await runPayApproval(h.deps, request())

    expect(h.taps).toHaveLength(1)
    expect(r.ok).toBe(false)
  })

  it('UI 트리로 배치를 못 구하면 Visual 로 받아 입력한다', async () => {
    const h = harness({ screens: okScreens, uiKeypad: null, visualKeypad: fullLayout })
    const r = await runPayApproval(h.deps, request())

    expect(r).toEqual({ ok: true })
    expect(h.tapPassword).toHaveBeenCalledTimes(1)
  })

  it('두 경로 모두 배치를 못 구하면 사람에게 넘긴다', async () => {
    const handoff = vi.fn(async () => ({ outcome: 'timeout' as const, url: '' }))
    const h = harness({
      screens: [screen('viva.republica.toss', [el(2, '간편비밀번호', { clickable: false })])],
      uiKeypad: null,
      visualKeypad: null
    })
    const r = await runPayApproval({ ...h.deps, handoff }, request())

    expect(handoff).toHaveBeenCalledTimes(1)
    expect(r).toEqual({ ok: false, reason: 'layout-incomplete' })
    expect(h.tapPassword).not.toHaveBeenCalled()
  })
})

describe('runPayApproval — 시험 입력(dry-run)', () => {
  // 결제 화면 → 비밀번호 화면 → (취소 뒤) 다시 결제 화면
  const dryScreens = [
    screen('viva.republica.toss', [
      el(1, '결제하기'),
      el(90, '결제수단 변경 ・ 설정', { clickable: false })
    ]),
    screen('viva.republica.toss', [el(2, '간편비밀번호', { clickable: false })]),
    screen('viva.republica.toss', [
      el(1, '결제하기'),
      el(90, '결제수단 변경 ・ 설정', { clickable: false })
    ])
  ]

  it('지정한 자리수만 누르고 뒤로 키로 빠져나온 뒤 dry-run 으로 끝낸다', async () => {
    const h = harness({ screens: dryScreens })
    const r = await runPayApproval(h.deps, request({ dryRunDigits: 3 }))

    expect(r).toEqual({
      ok: false,
      reason: 'dry-run',
      detail: 'typed 3 digits then cancelled'
    })
    // 비밀번호 입력기에 자리수 상한이 그대로 전달된다(재시도 없이 1회)
    expect(h.tapPassword).toHaveBeenCalledTimes(1)
    expect(h.tapPassword.mock.calls[0][0]).toMatchObject({ maxDigits: 3 })
    // 키패드에서 빠져나온다
    expect(h.backs).toEqual([SERIAL])
    // 확인 카드는 시험 입력에서도 그대로 1회
    expect(h.confirm).toHaveBeenCalledTimes(1)
    // 결과 이벤트에 시험 입력 자리수가 남는다(성공은 아니다)
    expect(h.records).toEqual([{ kind: 'app_approve', ok: false, dryRunDigits: 3 }])
    expect(h.steps.some((x) => x.label.includes('시험 입력 취소') && x.ok)).toBe(true)
  })

  it('취소했는데 결제 완료 문구가 보이면 곧바로 알린다', async () => {
    const h = harness({
      screens: [
        dryScreens[0],
        dryScreens[1],
        screen('viva.republica.toss', [el(3, '결제가 완료되었습니다', { clickable: false })])
      ]
    })
    const r = await runPayApproval(h.deps, request({ dryRunDigits: 3 }))

    expect(r.reason).toBe('dry-run')
    expect(h.notices).toHaveLength(1)
    expect(h.notices[0].message).toContain('결제 완료 문구')
    // 비밀번호 화면 근처의 통지에는 이미지를 붙이지 않는다
    expect(h.notices[0].hasImage).toBe(false)
    expect(h.steps.some((x) => !x.ok && x.label.includes('결제 완료 문구'))).toBe(true)
  })

  it('앱 잠금 화면(토스)의 비밀번호는 끝까지 풀고 결제 비밀번호만 절반 누른다', async () => {
    const lock = screen('viva.republica.toss', [
      el(2, '앱을 켜려면 비밀번호를 눌러주세요', { clickable: false })
    ])
    const h = harness({ screens: [lock, dryScreens[0], dryScreens[1], dryScreens[2]] })
    const r = await runPayApproval(h.deps, request({ dryRunDigits: 3 }))

    expect(r.reason).toBe('dry-run')
    expect(h.tapPassword).toHaveBeenCalledTimes(2)
    // 잠금 해제에는 자리수 상한이 없고, 결제 비밀번호에만 걸린다
    expect(h.tapPassword.mock.calls[0][0].maxDigits).toBeUndefined()
    expect(h.tapPassword.mock.calls[1][0]).toMatchObject({ maxDigits: 3 })
  })

  it('시험 입력이 아니면 뒤로 키를 누르지 않는다', async () => {
    const h = harness({ screens: dryScreens })
    await runPayApproval(h.deps, request())
    expect(h.backs).toEqual([])
  })
})

describe('phone_approve_payment 도구', () => {
  interface ToolStub {
    name: string
    handler: (args: Record<string, unknown>) => Promise<{ content: Array<{ text: string }> }>
  }

  function buildTool(opts: { over?: string | null; result?: PayResult } = {}): {
    tool: ToolStub
    run: ReturnType<typeof vi.fn>
    steps: Array<{ label: string; ok: boolean }>
  } {
    const run = vi.fn(async () => opts.result ?? { ok: true })
    const steps: Array<{ label: string; ok: boolean }> = []
    const built = createPayTool({
      tick: () => opts.over ?? null,
      onStep: (label, ok) => steps.push({ label, ok }),
      run
    })
    return { tool: built as unknown as ToolStub, run, steps }
  }

  const args = {
    provider: 'toss',
    amountKrw: 12_000,
    merchant: '삼바상회',
    methodLabel: '토스페이'
  }

  it('dryRunDigits 는 1~3 만 받고, 실행기에 그대로 넘긴다', async () => {
    const built = buildTool({
      result: { ok: false, reason: 'dry-run', detail: 'typed 3 digits then cancelled' }
    })
    const shape = built.tool.schema as Record<
      string,
      { safeParse: (v: unknown) => { success: boolean } }
    >
    expect(shape.dryRunDigits.safeParse(3).success).toBe(true)
    expect(shape.dryRunDigits.safeParse(1).success).toBe(true)
    expect(shape.dryRunDigits.safeParse(0).success).toBe(false)
    expect(shape.dryRunDigits.safeParse(4).success).toBe(false)
    expect(shape.dryRunDigits.safeParse(1.5).success).toBe(false)
    expect(shape.dryRunDigits.safeParse(undefined).success).toBe(true)

    const r = await built.tool.handler({ ...args, dryRunDigits: 3 })
    expect(built.run).toHaveBeenCalledWith(expect.objectContaining({ dryRunDigits: 3 }))
    expect(r.content[0].text).toBe('refused: dry-run (typed 3 digits then cancelled)')
  })

  it('dryRunDigits 를 주지 않으면 실행기에도 넘기지 않는다', async () => {
    const built = buildTool()
    await built.tool.handler({ ...args })
    expect(built.run.mock.calls[0][0]).not.toHaveProperty('dryRunDigits')
  })

  it('도구 이름은 phone_approve_payment 이며 폰 도구 목록과 분리돼 있다', () => {
    expect(buildTool().tool.name).toBe(PAY_TOOL_NAME)
    expect(PHONE_TOOL_NAMES).not.toContain(PAY_TOOL_NAME)
    expect(SAMBA_TOOL_NAMES).toContain(`mcp__samba__${PAY_TOOL_NAME}`)
  })

  it('실행기 결과를 상태 이름으로만 돌려준다', async () => {
    const good = buildTool()
    expect((await good.tool.handler(args)).content[0].text).toBe('ok')

    const bad = buildTool({ result: { ok: false, reason: 'declined' } })
    expect((await bad.tool.handler(args)).content[0].text).toBe('refused: declined')
  })

  it('호출 상한에 걸리면 실행기를 부르지 않는다', async () => {
    const t = buildTool({ over: 'refused: tool call limit reached' })
    const out = await t.tool.handler(args)

    expect(out.content[0].text).toContain('limit')
    expect(t.run).not.toHaveBeenCalled()
  })

  it('지시문에 카드사가 적혀 있는데 card 없이 부르면 실행기를 부르지 않고 거부한다(실기: 현대카드 지시 → 롯데로 결제)', async () => {
    const run = vi.fn(async () => ({ ok: true }))
    const steps: Array<{ label: string; ok: boolean }> = []
    const built = createPayTool({
      tick: () => null,
      onStep: (label, ok) => steps.push({ label, ok }),
      run,
      requiredCard: '현대카드'
    }) as unknown as ToolStub
    const out = await built.handler(args)
    expect(out.content[0].text).toContain('card-required')
    expect(run).not.toHaveBeenCalled()
    expect(steps[0]?.ok).toBe(false)
    // card 를 넘기면 그대로 실행한다
    expect((await built.handler({ ...args, card: '현대' })).content[0].text).toBe('ok')
    expect(run).toHaveBeenCalledTimes(1)
  })

  it('도구 문맥에 금고가 없다', () => {
    type PayCtxKeys = keyof import('../src/main/agent/tools-phone').PayToolContext
    const hasVault: Extract<PayCtxKeys, 'vault'> extends never ? true : false = true
    expect(hasVault).toBe(true)
  })
})

describe('결제 요청이 푸시 알림으로만 와 있을 때 — 알림창에서 연다', () => {
  const shade = (elements: PhoneElement[]): PhoneScreen => screen('com.android.systemui', elements)
  const tossHome = screen(TOSS.packageName, [el(1, '홈', { clickable: true })])
  const payAsk = screen(TOSS.packageName, [
    el(2, '결제하기'),
    el(90, '결제수단 변경 ・ 설정', { clickable: false })
  ])
  const keypad = screen(TOSS.packageName, [el(3, '비밀번호를 눌러주세요', { clickable: false })])
  const done = screen(TOSS.packageName, [el(4, '결제가 완료되었습니다', { clickable: false })])
  const TOSS_PUSH = { title: '무신사 결제하기', text: '알림을 누르고 결제를 완료해주세요.' }

  // 알림 우선 규칙 자체를 검증하는 묶음 — 토스는 앱을 바로 열므로(openBy: 'app') 여기서만 알림 우선으로 되돌린다
  beforeEach(() => {
    PAY_PROVIDERS.toss.openBy = 'notification'
  })
  afterEach(() => {
    PAY_PROVIDERS.toss.openBy = 'app'
  })

  // 실기 그대로: 카카오톡으로 온 "토스" 채널 메시지(제목이 토스)와 토스 앱의 결제 알림이 함께 떠 있다
  const DUMP = [
    '    NotificationRecord(0x0e5267b9: pkg=com.kakao.talk user=UserHandle{0} id=2 tag=49 importance=4 key=0|com.kakao.talk|2',
    '                android.title=String (토스)',
    '                android.text=String ([토스] 결제 혜택이 시작됐어요.',
    '    NotificationRecord(0x08447035: pkg=viva.republica.toss user=UserHandle{0} id=2010044086 tag=null importance=4',
    '                android.title=String (무신사 결제하기)',
    '                android.text=String (알림을 누르고 결제를 완료해주세요.',
    '    NotificationRecord(0x057392be: pkg=viva.republica.toss user=UserHandle{0} id=511393872 tag=null importance=4',
    '                android.title=null',
    '                android.text=null',
    '    NotificationRecord(0x01: pkg=viva.republica.toss user=UserHandle{0} id=7 tag=null importance=3',
    '                android.title=String (오늘의 혜택)',
    '                android.text=String (만보기 포인트를 받아 가세요)'
  ].join('\n')

  it('parseAppNotifications: 그 앱이 올린 결제 알림만 뽑는다(카카오톡의 "토스" 메시지·토스의 광고 알림 제외)', () => {
    expect(parseAppNotifications(DUMP, 'viva.republica.toss')).toEqual([TOSS_PUSH])
  })

  it('findPayNotification: 제목이 정확히 같은 알림만 고른다 — "토스" 글자가 들어간 남의 알림은 누르지 않는다', () => {
    const s = shade([
      el(1, '카카오톡', { clickable: false }),
      el(2, '토스', { clickable: false }),
      el(3, '[토스] 결제 혜택이 시작됐어요.', { clickable: false }),
      el(4, '토스', { clickable: false }),
      el(5, '무신사 결제하기', { clickable: false }),
      el(6, '알림을 누르고 결제를 완료해주세요.', { clickable: false })
    ])
    expect(findPayNotification(s, [TOSS_PUSH])).toBe(5)
    // 결제 알림 글자가 화면에 없으면 아무것도 고르지 않는다
    expect(
      findPayNotification(shade([el(1, '카카오톡'), el(2, '토스'), el(3, '[토스] 결제 혜택')]), [
        TOSS_PUSH
      ])
    ).toBeUndefined()
    expect(findPayNotification(s, [])).toBeUndefined()
  })

  it('토스도 결제 알림을 먼저 누른다 — 앱을 바로 열면 홈이라 결제 화면이 안 뜨고 덤프도 안 됐다(실기 2026-10-06)', async () => {
    // 기본 openBy(알림 우선 — 'app' 이 아니다). 알림을 누르면 바로 결제 화면이다
    expect(PAY_PROVIDERS.toss.openBy).not.toBe('app')
    const h = harness({
      screens: [shade([el(1, '무신사 결제하기')]), payAsk, payAsk, keypad, done, done]
    })
    const calls: string[] = []
    h.deps.notifications = {
      open: async () => void calls.push('open'),
      close: async () => void calls.push('close'),
      list: async () => {
        calls.push('list')
        return [TOSS_PUSH]
      }
    }
    const r = await runPayApproval(h.deps, request())
    expect(r).toEqual({ ok: true })
    // 알림을 눌러 들어갔으니 앱을 따로 열지 않는다
    expect(h.deps.launchApp).not.toHaveBeenCalled()
    expect(calls.slice(0, 2)).toEqual(['list', 'open'])
  })

  it('그 앱이 올린 결제 알림이 있으면 앱을 열기 전에 그 알림부터 누른다(가장 짧은 길)', async () => {
    const screens = [
      shade([
        el(2, '토스', { clickable: false }),
        el(3, '[토스] 결제 혜택이 시작됐어요.'),
        el(11, '무신사 결제하기', { clickable: false })
      ]),
      payAsk,
      payAsk,
      keypad,
      done,
      done
    ]
    const h = harness({ screens })
    const calls: string[] = []
    h.deps.notifications = {
      open: async () => void calls.push('open'),
      close: async () => void calls.push('close'),
      list: async (_serial, pkg) => {
        calls.push(`list:${pkg}`)
        return [TOSS_PUSH]
      }
    }
    const r = await runPayApproval(h.deps, request())
    expect(r).toEqual({ ok: true })
    expect(calls).toEqual(['list:viva.republica.toss', 'open'])
    // 토스 결제 알림(11) → 결제하기(2). 카카오톡의 토스 메시지(3)는 누르지 않았고, 앱을 따로 열지도 않았다
    expect(h.taps.map((t) => t[2])).toEqual([11 * 100 + 30, 2 * 100 + 30])
    expect(h.deps.launchApp).not.toHaveBeenCalled()
  })

  it('알림이 묶음으로 접혀 있으면 첫 탭은 펼치기만 한다 — 같은 제목을 다시 눌러 연다', async () => {
    const folded = shade([
      el(9, '토스', { clickable: false }),
      el(11, '무신사 결제하기', { clickable: false })
    ])
    const unfolded = shade([
      el(9, '토스', { clickable: false }),
      el(12, '무신사 결제하기', { clickable: false })
    ])
    const h = harness({ screens: [folded, unfolded, payAsk, payAsk, keypad, done, done] })
    h.deps.notifications = {
      open: async () => {},
      close: async () => {},
      list: async () => [TOSS_PUSH]
    }
    const r = await runPayApproval(h.deps, request())
    expect(r).toEqual({ ok: true })
    expect(h.taps.map((t) => t[2])).toEqual([11 * 100 + 30, 12 * 100 + 30, 2 * 100 + 30])
  })

  it('그 앱이 올린 결제 알림이 없으면 알림창을 열지 않고 앱을 직접 연다', async () => {
    const h = harness({ screens: [payAsk, keypad, done, done] })
    const calls: string[] = []
    h.deps.notifications = {
      open: async () => void calls.push('open'),
      close: async () => void calls.push('close'),
      list: async () => []
    }
    const r = await runPayApproval(h.deps, request())
    expect(r).toEqual({ ok: true })
    expect(calls).toEqual([])
    expect(h.deps.launchApp).toHaveBeenCalledTimes(1)
  })

  it('알림 기록에는 있는데 알림창에서 같은 글자를 못 찾으면 아무것도 누르지 않고 알림창을 올린 뒤 앱을 연다', async () => {
    const h = harness({ screens: [shade([el(1, '카카오톡'), el(2, '토스')]), tossHome] })
    const calls: string[] = []
    h.deps.notifications = {
      open: async () => void calls.push('open'),
      close: async () => void calls.push('close'),
      list: async () => [TOSS_PUSH]
    }
    const r = await runPayApproval(h.deps, request())
    expect(r.ok).toBe(false)
    expect(calls).toEqual(['open', 'close'])
    expect(h.taps).toEqual([])
    expect(h.deps.launchApp).toHaveBeenCalledTimes(1)
  })
})

describe('결제 확인 카드는 권한 모드를 따른다', () => {
  const flow = [
    screen(TOSS.packageName, [
      el(2, '결제하기'),
      el(90, '결제수단 변경 ・ 설정', { clickable: false })
    ]),
    screen(TOSS.packageName, [el(3, '비밀번호를 눌러주세요', { clickable: false })]),
    screen(TOSS.packageName, [el(4, '결제가 완료되었습니다', { clickable: false })]),
    screen(TOSS.packageName, [el(4, '결제가 완료되었습니다', { clickable: false })])
  ]

  it('자동(full) 모드에서는 묻지 않고 진행한다', async () => {
    const h = harness({ screens: flow })
    const r = await runPayApproval(h.deps, request({ confirmFirst: false }))
    expect(r).toEqual({ ok: true })
    expect(h.confirm).not.toHaveBeenCalled()
  })

  it('guard 모드(기본)에서는 확인 카드를 한 번 띄운다', async () => {
    const h = harness({ screens: flow })
    await runPayApproval(h.deps, request())
    expect(h.confirm).toHaveBeenCalledTimes(1)
  })
})

describe('토스 앱 잠금 — 앱을 켤 때도 비밀번호를 묻는다', () => {
  const lock = screen(TOSS.packageName, [
    el(1, '앱을 켜려면\n비밀번호를 눌러주세요', { clickable: false })
  ])
  const payAsk = screen(TOSS.packageName, [
    el(2, '결제하기'),
    el(90, '결제수단 변경 ・ 설정', { clickable: false })
  ])
  const payPw = screen(TOSS.packageName, [el(3, '비밀번호를 눌러주세요', { clickable: false })])
  const done = screen(TOSS.packageName, [el(4, '결제가 완료되었습니다', { clickable: false })])

  it('잠금 1회 + 결제 1회, 비밀번호를 두 번 넣고 끝까지 간다', async () => {
    const h = harness({ screens: [lock, lock, payAsk, payPw, done, done] })
    const r = await runPayApproval(h.deps, request())
    expect(r).toEqual({ ok: true })
    expect(h.tapPassword).toHaveBeenCalledTimes(2)
  })

  it('잠금 화면이 한참 뒤에도 그대로면(오답) 다시 넣지 않고 멈춘다', async () => {
    const h = harness({ screens: [lock] })
    const r = await runPayApproval(h.deps, request())
    expect(r).toEqual({ ok: false, reason: 'verify-failed' })
    expect(h.tapPassword).toHaveBeenCalledTimes(1)
  })

  it('결제 비밀번호 화면이 두 번째로 보이면 예전처럼 멈춘다(재시도 없음)', async () => {
    const h = harness({ screens: [payAsk, payPw, payPw, payPw] })
    const r = await runPayApproval(h.deps, request())
    expect(r).toEqual({ ok: false, reason: 'verify-failed' })
    expect(h.tapPassword).toHaveBeenCalledTimes(1)
  })
})

describe('토스 결제 화면(실기 구조) — 글자와 눌리는 영역이 따로인 [결제하기], 카드 바꾸기', () => {
  // 실기: 글자는 클릭 불가 TextView, 눌리는 영역은 글자 없는 View 다
  const payScreen = (card: string): PhoneScreen =>
    screen(TOSS.packageName, [
      el(1, '무신사', { clickable: false }),
      el(2, '', { clickable: true }),
      el(3, card, { clickable: false }),
      el(4, '일시불 결제', { clickable: false }),
      el(5, '결제수단 변경 ・ 설정', { clickable: false }),
      el(6, '개인(신용)정보 제3자 제공 동의 필수 항목에 동의합니다', { clickable: false }),
      el(7, '', { clickable: true }),
      el(8, '결제하기', { clickable: false })
    ])
  const sheet = screen(TOSS.packageName, [
    el(1, '닫기', { clickable: true }),
    el(2, '결제수단 선택', { clickable: false }),
    el(3, 'LOCA Professional', { clickable: false }),
    el(4, '넥슨현대UNLIMITED', { clickable: false }),
    el(5, 'zgm.streaming카드', { clickable: false })
  ])
  const pw = screen(TOSS.packageName, [el(9, '비밀번호를 눌러주세요', { clickable: false })])
  const done = screen(TOSS.packageName, [el(10, '결제가 완료되었습니다', { clickable: false })])

  it('클릭 불가 TextView 인 [결제하기]도 누른다 — 동의 문장 같은 본문은 누르지 않는다', async () => {
    const h = harness({ screens: [payScreen('LOCA Professional'), pw, done, done] })
    const r = await runPayApproval(h.deps, request())
    expect(r).toEqual({ ok: true })
    expect(h.taps.map((t) => t[2])).toEqual([8 * 100 + 30])
  })

  it('카드를 지정하면 결제하기 전에 [결제수단 변경] → 그 카드 → 결제하기 순서로 누른다', async () => {
    const h = harness({
      screens: [
        payScreen('LOCA Professional'),
        sheet,
        payScreen('넥슨현대UNLIMITED'),
        pw,
        done,
        done
      ]
    })
    const r = await runPayApproval(h.deps, request({ cardHint: '현대' }))
    expect(r).toEqual({ ok: true })
    expect(h.taps.map((t) => t[2])).toEqual([5 * 100 + 30, 4 * 100 + 30, 8 * 100 + 30])
  })

  it('지정한 카드가 이미 선택돼 있으면 바꾸지 않고 바로 결제한다', async () => {
    const h = harness({ screens: [payScreen('넥슨현대UNLIMITED'), pw, done, done] })
    const r = await runPayApproval(h.deps, request({ cardHint: '현대' }))
    expect(r).toEqual({ ok: true })
    expect(h.taps.map((t) => t[2])).toEqual([8 * 100 + 30])
  })

  it('카드 목록에 그 카드가 없으면 다른 카드로 결제하지 않고 멈춘다', async () => {
    const h = harness({ screens: [payScreen('LOCA Professional'), sheet] })
    const r = await runPayApproval(h.deps, request({ cardHint: '삼성' }))
    expect(r).toEqual({ ok: false, reason: 'card-not-found' })
    expect(h.tapPassword).not.toHaveBeenCalled()
    // [결제수단 변경]만 눌렀고 결제하기는 누르지 않았다
    expect(h.taps.map((t) => t[2])).toEqual([5 * 100 + 30])
  })

  it('실기: 화면 다른 곳에 "현대" 글자(혜택 안내)가 있어도 선택된 카드가 LOCA 면 바꾼다 — 롯데로 결제되지 않는다', async () => {
    const promo = (card: string): PhoneScreen =>
      screen(TOSS.packageName, [
        el(1, '무신사', { clickable: false }),
        el(2, '', { clickable: true }),
        el(3, card, { clickable: false }),
        el(4, '일시불 결제', { clickable: false }),
        el(5, '결제수단 변경 ・ 설정', { clickable: false }),
        el(6, '현대카드로 결제하면 3개월 무이자', { clickable: false }),
        el(7, '', { clickable: true }),
        el(8, '결제하기', { clickable: false })
      ])
    const h = harness({
      screens: [promo('LOCA Professional'), sheet, promo('넥슨현대UNLIMITED'), pw, done, done]
    })
    const r = await runPayApproval(h.deps, request({ cardHint: '현대' }))
    expect(r).toEqual({ ok: true })
    // [결제수단 변경](5) → 목록의 넥슨현대(4) → 결제하기(8)
    expect(h.taps.map((t) => t[2])).toEqual([5 * 100 + 30, 4 * 100 + 30, 8 * 100 + 30])
    expect(h.steps.map((x) => x.label)).toEqual(
      expect.arrayContaining([
        '카드 맞추기: [결제수단 변경 ・ 설정] 누름',
        '카드 확인: 넥슨현대UNLIMITED 일시불 결제'
      ])
    )
  })

  it('카드를 지정하지 않으면 앱에 선택된 카드를 진행 로그에 남기고 그대로 결제한다', async () => {
    const h = harness({ screens: [payScreen('LOCA Professional'), pw, done, done] })
    const r = await runPayApproval(h.deps, request())
    expect(r).toEqual({ ok: true })
    expect(h.steps.map((x) => x.label)).toContain(
      '카드 미지정 — 앱에 선택된 카드로 결제: LOCA Professional 일시불 결제'
    )
  })

  it('실기 2026-10-06: 결제 화면에 카드 행이 두 줄 보이면 지정 카드 행을 바로 눌러 고른다 — 할부 줄 위가 선택된 카드', async () => {
    // LOCA 가 선택된 상태: 선택된 행(LOCA) 바로 아래에 할부 줄이 온다
    const before = screen(TOSS.packageName, [
      el(1, '1% 할인 (최대 1,000원)', { clickable: false }),
      el(2, '넥슨현대UNLIMITED', { clickable: false }),
      el(3, 'LOCA Professional', { clickable: false }),
      el(4, '할부 선택 ・ 일시불', { clickable: false }),
      el(5, '결제수단 변경 ・ 설정', { clickable: false }),
      el(6, '결제하기', { clickable: false })
    ])
    // 넥슨현대 행을 누른 뒤: 선택된 행(넥슨현대) 아래로 할부 줄이 옮겨 오고, 화면이 내려가 [결제수단 변경]은 안 보인다
    const after = screen(TOSS.packageName, [
      el(1, '1% 할인 (최대 1,000원)', { clickable: false }),
      el(2, '넥슨현대UNLIMITED', { clickable: false }),
      el(3, '할부 선택 ・ 일시불', { clickable: false }),
      el(4, '할인 유의사항', { clickable: false }),
      el(5, 'LOCA Professional', { clickable: false }),
      el(6, '결제하기', { clickable: false })
    ])
    expect(selectedCardOf(before, TOSS)).toBe('LOCA Professional')
    expect(selectedCardOf(after, TOSS)).toBe('넥슨현대UNLIMITED')
    const step = cardStep(before, TOSS, cardPatternOf('현대'))
    expect(step).toMatchObject({ kind: 'tap', label: '넥슨현대UNLIMITED' })

    const h = harness({ screens: [before, after, pw, done, done] })
    const r = await runPayApproval(h.deps, request({ cardHint: '현대' }))
    expect(r).toEqual({ ok: true })
    // 넥슨현대 행(2) → 결제하기(6). [결제수단 변경]은 누르지 않는다
    expect(h.taps.map((t) => t[2])).toEqual([2 * 100 + 30, 6 * 100 + 30])
  })

  it('selectedCardOf: [결제수단 변경] 바로 위 줄만 카드로 본다', () => {
    expect(selectedCardOf(payScreen('LOCA Professional'), TOSS)).toBe(
      'LOCA Professional 일시불 결제'
    )
    expect(selectedCardOf(screen(TOSS.packageName, [el(1, '홈')]), TOSS)).toBe('')
  })

  it('selectedCardOf: 카드 줄과 [결제수단 변경] 사이에 글자 없는 클릭 요소가 끼어 있어도 카드 이름을 읽는다', () => {
    // 실기 2026-10-06 토스: 체크 원·행 틀 같은 빈 요소가 사이에 있어 '넥슨현대UNLIMITED' 가 범위 밖으로 밀렸다
    const s = screen(TOSS.packageName, [
      el(1, '토스페이머니 충전'),
      el(2, '넥슨현대UNLIMITED'),
      el(3, '', { className: 'android.widget.ImageView' }),
      el(4, '', { className: 'android.view.ViewGroup' }),
      el(5, '', { className: 'android.view.ViewGroup' }),
      el(6, '할부 선택 ・ 일시불'),
      el(7, '', { className: 'android.view.ViewGroup' }),
      el(8, '결제수단 변경 ・ 설정')
    ])
    expect(selectedCardOf(s, TOSS)).toContain('넥슨현대UNLIMITED')
    expect(cardPatternOf('현대카드').test(selectedCardOf(s, TOSS))).toBe(true)
    // 다른 카드를 지정하면 이미 선택됨으로 보지 않는다
    expect(cardPatternOf('롯데카드').test(selectedCardOf(s, TOSS))).toBe(false)
  })
})

describe('결제 화면이 아닌 곳에서는 아무것도 누르지 않는다(실기: 토스 홈의 버튼을 눌러 용돈 화면으로 들어감)', () => {
  it('토스 홈·다른 서비스 화면의 [확인]·[다음]·[결제하기]는 누르지 않는다', async () => {
    const other = screen(TOSS.packageName, [
      el(1, '다음'),
      el(2, '확인'),
      el(3, '결제하기'),
      el(4, '용돈 보내기')
    ])
    const h = harness({ screens: [other] })
    const r = await runPayApproval(h.deps, request({ cardHint: '현대' }))
    expect(r).toEqual({ ok: false, reason: 'stuck' })
    expect(h.taps).toEqual([])
  })

  it('카드 이름은 카드사 이름으로 맞춘다 — "현대카드"는 넥슨현대UNLIMITED, "롯데카드"는 LOCA', () => {
    expect(cardPatternOf('현대카드').test('넥슨현대UNLIMITED')).toBe(true)
    expect(cardPatternOf('현대').test('LOCA Professional')).toBe(false)
    expect(cardPatternOf('롯데카드').test('LOCA Professional')).toBe(true)
    expect(cardPatternOf('KB국민카드').test('KB국민 톡톡')).toBe(true)
  })
})

describe('runPayApproval — 알리페이 국제카드(唯品会) 다단계', () => {
  const ali = 'com.eg.android.AlipayGphone'
  // 실기 2026-10-03: 결제 비밀번호 → 현대카드 인증 안내(앱카드/PIN 고르기) → PIN 보안 키패드 → 결제 완료
  const cvv = screen(ali, [
    el(1, 'CVV를 입력하세요', { clickable: false }),
    el(2, '주문금액: ¥ 427.00', { clickable: false })
  ])
  const pw = screen(ali, [el(2, '주문금액: ¥ 427.00', { clickable: false })])
  const stepUp = screen(ali, [
    el(3, 'Cruise API - Step Up', { clickable: false }),
    el(4, '앱카드 결제'),
    el(5, 'PIN번호 결제')
  ])
  const pinPad = screen(ali, [
    el(6, 'Cruise API - Step Up', { clickable: false }),
    el(7, '', { isSecret: true, clickable: false })
  ])
  const done = screen(ali, [el(8, '결제 완료', { clickable: false })])

  it('비밀번호 뒤 카드사 인증 안내에서 PIN번호 결제를 누르고, PIN 키패드에 결제 비밀번호를 한 번 더 넣는다', async () => {
    const h = harness({
      screens: [cvv, cvv, stepUp, stepUp, pinPad, pinPad, done, done],
      webSuccess: false
    })
    const r = await runPayApproval(h.deps, request({ provider: 'alipay' }))

    expect(r).toEqual({ ok: true })
    // 'CVV를 입력하세요' 화면 = 결제 비밀번호 → 카드사 PIN(결제 비밀번호). CVC 는 넣지 않는다
    expect(h.tapPassword).toHaveBeenCalledTimes(2)
    expect(h.tapPassword.mock.calls[0][0].secret).not.toBe('card-cvc')
    expect(h.tapPassword.mock.calls[1][0]).toMatchObject({ provider: 'alipay', secret: 'payment' })
    // 'PIN번호 결제' 버튼(5) 을 눌렀다
    expect(h.taps.some(([, x, y]) => x === 100 && y === 530)).toBe(true)
  })

  it('안내 화면(PIN번호 결제 고르기)은 비밀번호 화면이 아니다 — 버튼을 누른다', () => {
    const next = nextPayState('verify', stepUp, PAY_PROVIDERS.alipay)
    expect(next).toEqual({ state: 'app_steps', tapElementId: 5 })
  })

  it('알리페이가 시스템 바쁨 오류를 띄우면 누르지 않고 blocked-by-app 으로 멈춘다', async () => {
    const blocked = screen(ali, [el(9, '身份验证 系统正忙，稍后再试', { clickable: false })])
    const h = harness({ screens: [pw, pw, blocked, blocked], webSuccess: false })
    const r = await runPayApproval(h.deps, request({ provider: 'alipay' }))
    expect(r).toMatchObject({ ok: false, reason: 'blocked-by-app' })
    expect(h.tapPassword).toHaveBeenCalledTimes(1)
  })
})

describe('runPayApproval — 알리페이 CVV 는 금고 카드 항목에서', () => {
  it("'CVV를 입력하세요' 제목이어도 알리페이는 결제 비밀번호를 넣는다(카드 CVC 가 아니다)", async () => {
    const ali = 'com.eg.android.AlipayGphone'
    const cvv = screen(ali, [
      el(1, 'CVV를 입력하세요', { clickable: false }),
      el(2, '주문금액: ¥ 427.00', { clickable: false })
    ])
    const h = harness({ screens: [cvv, cvv, cvv], password: 'not-found', webSuccess: false })
    const r = await runPayApproval(h.deps, request({ provider: 'alipay' }))
    expect(r).toMatchObject({ ok: false, reason: 'password-failed' })
    expect(h.tapPassword.mock.calls[0][0].secret).not.toBe('card-cvc')
  })
})
