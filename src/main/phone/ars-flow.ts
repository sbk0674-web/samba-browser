// 롯데카드 ARS 화면에서만 실행한다. 자막과 인증번호는 기록하지 않는다.
import type { PhoneElement, PhoneScreen } from '../../shared/phone-snapshot'
import { planArsKeypad, readArsChallenge } from './ars-caption'

interface ArsDeps {
  screen: () => Promise<PhoneScreen>
  tap: (point: { x: number; y: number }) => Promise<void>
  swipe?: (from: { x: number; y: number }, to: { x: number; y: number }) => Promise<void>
  ringing: () => Promise<boolean>
  answer: () => Promise<boolean>
  active: () => Promise<boolean>
  sleep: (ms: number) => Promise<void>
  now?: () => number
  maxSteps?: number
}

const label = (e: PhoneElement): string => e.text.trim() || (e.contentDesc ?? '').trim()
const find = (screen: PhoneScreen, text: RegExp): PhoneElement | null => {
  const matches = screen.elements.filter((e) => e.clickable && text.test(label(e)))
  return matches.length === 1 ? matches[0] : null
}

export async function runLotteArs(deps: ArsDeps): Promise<boolean> {
  let phase: 'request' | 'ring' | 'assist' | 'text' | 'caption' | 'keypad' | 'confirm' = 'request'
  let code: string | null = null
  let repeated = false
  let openedCaption = false
  let timeoutLines: string[] = []
  const now = deps.now ?? Date.now
  const deadline = now() + 150_000
  let lastEntryAt = 0
  for (let i = 0; (deps.maxSteps === undefined || i < deps.maxSteps) &&
    (phase === 'confirm' || now() < deadline); i++) {
    if (phase === 'ring') {
      if (await deps.ringing() && await deps.answer()) phase = 'assist'
      await deps.sleep(300)
      continue
    }
    if (phase !== 'request' && !(await deps.active())) return phase === 'confirm'
    const screen = await deps.screen()
    const texts = screen.elements.map(label)
    if (phase === 'request') {
      const button = find(screen, /^ARS 전화요청(?:, 버튼)?$/)
      if (texts.some((s) => s === 'ARS인증') && button) {
        await deps.tap(button.center)
        phase = 'ring'
      }
    } else if (texts.some((s) => s.includes('롯데카드'))) {
      if (phase === 'assist') {
        const button = find(screen, /^통화 어시스트(?:, 버튼)?$/)
        if (button) { await deps.tap(button.center); phase = 'text' }
        else {
          const direct = find(screen, /^텍스트 통화(?:, 버튼)?$/)
          if (direct) { await deps.tap(direct.center); phase = 'caption' }
        }
      } else if (phase === 'text') {
        const button = find(screen, /^텍스트 통화(?:, 버튼)?$/)
        if (button) { await deps.tap(button.center); phase = 'caption' }
      } else if (phase === 'caption') {
        code = readArsChallenge([], texts)
        const button = find(screen, /^키패드 열기(?:, 버튼)?$/)
        if (code && button) { await deps.tap(button.center); phase = 'keypad' }
        else if (!openedCaption && deps.swipe && find(screen, /^키패드(?:, 버튼)?$/)) {
          openedCaption = true
          await deps.swipe({ x: Math.round(screen.width * 0.8), y: Math.round(screen.height * 0.47) },
            { x: Math.round(screen.width * 0.15), y: Math.round(screen.height * 0.47) })
        }
        else if (!code && !repeated) {
          const retry = screen.elements.find((e) => label(e) === '다시 말씀해 주세요')
          if (retry) { await deps.tap(retry.center); repeated = true }
        }
      } else if (phase === 'keypad' && code) {
        const keys = planArsKeypad(code, screen.elements, true)
        if (keys) {
          timeoutLines = texts.filter((t) => /입력\s*시간이\s*초과되었습니다/.test(t))
          for (const point of keys) {
            if (!(await deps.active())) return false
            await deps.tap(point)
          }
          lastEntryAt = now()
          phase = 'confirm'
        }
      } else if (phase === 'confirm' && code) {
        const currentTimeouts = texts.filter((t) => /입력\s*시간이\s*초과되었습니다/.test(t))
        const newTimeout = currentTimeouts.length > timeoutLines.length ||
          currentTimeouts.some((t) => !timeoutLines.includes(t))
        const shownCode = readArsChallenge([], texts)
        const keys = (newTimeout || now() - lastEntryAt >= 5000) && (shownCode === null || shownCode === code)
          ? planArsKeypad(code, screen.elements, true) : null
        if (keys) {
          timeoutLines = currentTimeouts
          for (const point of keys) {
            if (!(await deps.active())) return true
            await deps.tap(point)
          }
          lastEntryAt = now()
        }
      }
    }
    await deps.sleep(300)
  }
  return phase === 'confirm'
}
