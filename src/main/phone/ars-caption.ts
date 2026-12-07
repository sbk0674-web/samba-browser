// 통화 자막에서 확인된 형식만 읽는다. 인증번호와 통화 내용은 기록하지 않는다.
import type { PhoneElement } from '../../shared/phone-snapshot'

const CHALLENGE = /^\s*([0-9])\s*([0-9])\s*번호를\s*전화기에\s*입력해\s*주세요[.!]?\s*$/u

/** 통화 시작 전에 없던 자막에서 서로 같은 한 개의 두 자리 안내만 허용한다. */
export function readArsChallenge(before: readonly string[], current: readonly string[]): string | null {
  const old = new Set(before)
  const found = new Set<string>()
  for (const line of current) {
    if (old.has(line)) continue
    const match = CHALLENGE.exec(line)
    if (match) found.add(match[1] + match[2])
  }
  return found.size === 1 ? [...found][0] : null
}

/** 대상 통화와 각 키가 정확히 확인되지 않으면 아무 위치도 반환하지 않는다. */
export function planArsKeypad(
  challenge: string,
  elements: readonly PhoneElement[],
  verifiedCall: boolean
): { x: number; y: number }[] | null {
  if (!verifiedCall || !/^[0-9]{2}$/.test(challenge)) return null
  const points: { x: number; y: number }[] = []
  for (const digit of challenge) {
    const isKey = (value: string): boolean => new RegExp(`^${digit}(?:\\s+[A-Z,+]+)?$`).test(value.trim())
    const matches = elements.filter((e) => e.clickable && (isKey(e.text) || isKey(e.contentDesc ?? '')))
    if (matches.length !== 1) return null
    points.push({ ...matches[0].center })
  }
  return points
}
