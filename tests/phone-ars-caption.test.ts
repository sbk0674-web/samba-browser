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

  it('시간 초과와 번호 안내가 한 자막으로 합쳐져도 번호를 읽는다', () => {
    expect(readArsChallenge([], ['입력 시간이 초과되었습니다 18번호를 전화기에 입력해주세요'])).toBe('18')
    expect(readArsChallenge([], ['입력 시간이 초과되었습니다 영 구 번호를 전화기에 입력해주세요'])).toBe('09')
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
  it('삼성 통화의 키패드 열기 버튼 이름은 숨기지 않는다', () => {
    const xml = '<hierarchy><node resource-id="com.samsung.android.incallui:id/bixby_text_call_keypad_button" text="" content-desc="키패드 열기" class="android.widget.Button" clickable="true" bounds="[0,0][20,20]"/></hierarchy>'
    const button = parseUiXml(xml, 'phone', 'com.samsung.android.incallui').elements[0]
    expect(button.contentDesc).toBe('키패드 열기')
  })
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

  it('통화 앱 키패드의 resource-id가 keypad여도 숫자 버튼을 읽는다', () => {
    const xml = '<hierarchy><node resource-id="com.samsung.android.incallui:id/keypad_2" text="" content-desc="2&#10;A,B,C" class="android.widget.Button" clickable="true" bounds="[0,0][20,20]"/>' +
      '<node resource-id="com.samsung.android.incallui:id/keypad_7" text="" content-desc="7&#10;P,Q,R,S" class="android.widget.Button" clickable="true" bounds="[20,0][40,20]"/></hierarchy>'
    expect(planArsKeypad('27', parseUiXml(xml, 'phone', 'com.samsung.android.incallui').elements, true)).toEqual([
      { x: 10, y: 10 }, { x: 30, y: 10 }
    ])
  })

  it('영문 글자가 없는 통화 숫자 버튼의 끝 줄바꿈도 읽는다', () => {
    const xml = '<hierarchy><node resource-id="com.samsung.android.incallui:id/keypad_1" text="" content-desc="1&#10;" class="android.widget.Button" clickable="true" bounds="[0,0][20,20]"/>' +
      '<node resource-id="com.samsung.android.incallui:id/keypad_0" text="" content-desc="0&#10;+" class="android.widget.Button" clickable="true" bounds="[20,0][40,20]"/></hierarchy>'
    expect(planArsKeypad('10', parseUiXml(xml, 'phone', 'com.samsung.android.incallui').elements, true)).toEqual([
      { x: 10, y: 10 }, { x: 30, y: 10 }
    ])
  })

  it('통화 앱이라도 비밀번호 입력칸의 값은 드러내지 않는다', () => {
    const xml = '<hierarchy><node resource-id="com.samsung.android.incallui:id/secure_keypad" password="true" text="4" content-desc="4" class="android.widget.EditText" clickable="true" bounds="[0,0][20,20]"/></hierarchy>'
    const field = parseUiXml(xml, 'phone', 'com.samsung.android.incallui').elements[0]
    expect(field.text).toBe('')
    expect(field.contentDesc).toBeUndefined()
  })

  it('다른 앱의 키패드는 기존처럼 숨긴다', () => {
    const xml = '<hierarchy><node resource-id="com.example.bank:id/keypad_2" text="" content-desc="2&#10;A,B,C" class="android.widget.Button" clickable="true" bounds="[0,0][20,20]"/></hierarchy>'
    const field = parseUiXml(xml, 'phone', 'com.example.bank').elements[0]
    expect(field.contentDesc).toBeUndefined()
  })
})
