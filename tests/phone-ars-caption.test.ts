import { describe, expect, it } from 'vitest'
import { planArsKeypad, readArsChallenge } from '../src/main/phone/ars-caption'
import { parseUiXml } from '../src/main/phone/uitree'
import type { PhoneElement } from '../src/shared/phone-snapshot'

describe('ARS 안내 자막', () => {
  it('새 안내에서 입력 요청이 붙은 두 자리만 읽는다', () => {
    expect(readArsChallenge(['이전 안내'], ['이전 안내', '2 7번호를 전화기에 입력해 주세요.'])).toBe('27')
  })

  it('실제 텍스트 통화의 한글 숫자와 숫자 혼합도 읽는다', () => {
    expect(readArsChallenge([], ['오 사 번호를 전화기에 입력해 주세요.'])).toBe('54')
    expect(readArsChallenge([], ['공 칠번호를 전화기에 입력해 주세요.'])).toBe('07')
    expect(readArsChallenge([], ['3 육번호를 전화기에 입력해 주세요.'])).toBe('36')
  })

  it('같은 문구가 통화 전에 이미 있었다면 무시한다', () => {
    const old = ['2 7번호를 전화기에 입력해 주세요.']
    expect(readArsChallenge(old, old)).toBeNull()
  })

  it('서로 다른 두 개의 안내가 있으면 추측하지 않는다', () => {
    expect(readArsChallenge([], [
      '2 7번호를 전화기에 입력해 주세요.', '4 8번호를 전화기에 입력해 주세요.'
    ])).toBeNull()
  })

  it('전화번호, 시간, 안내 없는 숫자와 잘린 한 자리는 거부한다', () => {
    for (const line of ['00:30', '1588-1234', '입력 시간이 추가되었습니다', '2번호를 전화기에 입력해 주세요.',
      '123번호를 전화기에 입력해 주세요.', '2 7번 전화가 왔습니다']) {
      expect(readArsChallenge([], [line])).toBeNull()
    }
  })
})

describe('통화 키패드', () => {
  const button = (digit: string, x: number): PhoneElement => ({
    id: x, text: digit, className: 'Button', clickable: true, isSecret: false,
    bounds: { l: x, t: 1, r: x + 10, b: 11 }, center: { x: x + 5, y: 6 }
  })

  it('대상 통화가 확인되고 숫자 버튼이 유일할 때만 입력 위치를 정한다', () => {
    expect(planArsKeypad('27', [button('2', 10), button('7', 20)], true)).toEqual([
      { x: 15, y: 6 }, { x: 25, y: 6 }
    ])
    expect(planArsKeypad('27', [button('2', 10), button('7', 20)], false)).toBeNull()
  })

  it('버튼이 없거나 겹치면 추측하지 않는다', () => {
    expect(planArsKeypad('27', [button('2', 10)], true)).toBeNull()
    expect(planArsKeypad('27', [button('2', 10), button('2', 20), button('7', 30)], true)).toBeNull()
    expect(planArsKeypad('123', [button('1', 10)], true)).toBeNull()
  })

  it('삼성 통화 키패드의 숫자와 영문이 줄바꿈된 버튼을 읽는다', () => {
    const two = { ...button('2', 10), text: '', contentDesc: '2\nA,B,C' }
    const seven = { ...button('7', 20), text: '', contentDesc: '7\nP,Q,R,S' }
    expect(planArsKeypad('27', [two, seven], true)).toEqual([
      { x: 15, y: 6 }, { x: 25, y: 6 }
    ])
  })

  it('안드로이드 XML의 줄바꿈 코드가 포함된 키패드를 읽는다', () => {
    const xml = '<hierarchy><node text="" content-desc="2&#10;A,B,C" class="android.widget.Button" clickable="true" bounds="[0,0][20,20]"/>' +
      '<node text="" content-desc="7&#10;P,Q,R,S" class="android.widget.Button" clickable="true" bounds="[20,0][40,20]"/></hierarchy>'
    expect(planArsKeypad('27', parseUiXml(xml, 'phone', 'incall').elements, true)).toEqual([
      { x: 10, y: 10 }, { x: 30, y: 10 }
    ])
  })
})
