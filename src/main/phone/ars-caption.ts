// 통화 자막에서 확인된 형식만 읽는다. 인증번호와 통화 내용은 기록하지 않는다.
import type { PhoneElement } from '../../shared/phone-snapshot'

const CHALLENGE = /^\s*(?:입력\s*시간이\s*(?:초과|추가)되었습니다[.!]?\s*)?([0-9영공일이삼사오육륙칠팔구])\s*([0-9영공일이삼사오육륙칠팔구])\s*번호를\s*전화기에\s*입력해\s*주세요[.!]?\s*$/u
const KOREAN_DIGITS: Record<string, string> = {
  영: '0', 공: '0', 일: '1', 이: '2', 삼: '3', 사: '4', 오: '5', 육: '6', 륙: '6', 칠: '7', 팔: '8', 구: '9'
}

/** 통화 시작 전에 없던 자막에서 서로 같은 한 개의 두 자리 안내만 허용한다. */
export function readArsChallenge(before: readonly string[], current: readonly string[]): string | null {
  const old = new Set(before)
  const found = new Set<string>()
  for (const line of current) {
    if (old.has(line)) continue
    const match = CHALLENGE.exec(line)
    if (match) found.add((KOREAN_DIGITS[match[1]] ?? match[1]) + (KOREAN_DIGITS[match[2]] ?? match[2]))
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
    const isKey = (value: string): boolean => {
      const text = value.replace(/&#(?:10|13|x0*[ad]);/gi, ' ').trim()
      return new RegExp(`^${digit}(?:\\s+[A-Z,+]+)?$`).test(text)
    }
    const matches = elements.filter((e) => e.clickable && (isKey(e.text) || isKey(e.contentDesc ?? '')))
    if (matches.length !== 1) return null
    points.push({ ...matches[0].center })
  }
  return points
}
