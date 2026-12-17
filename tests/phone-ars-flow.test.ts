import { describe, expect, it } from 'vitest'
import { runLotteArs } from '../src/main/phone/ars-flow'
import type { PhoneElement, PhoneScreen } from '../src/shared/phone-snapshot'

function node(id: number, text: string, clickable = false): PhoneElement {
  return { id, text, clickable, className: 'Button', isSecret: false,
    bounds: { l: id, t: id, r: id + 1, b: id + 1 }, center: { x: id, y: id } }
}
function screen(...elements: PhoneElement[]): PhoneScreen {
  return { serial: 'phone', app: 'phone', width: 100, height: 100, elements }
}

describe('롯데카드 ARS', () => {
  it('통화 어시스트 없이 텍스트 통화가 바로 보이면 그 버튼으로 진행한다', async () => {
    let phase = 0
    const taps: number[] = []
    const ok = await runLotteArs({
      screen: async () => {
        if (phase === 0) return screen(node(1, 'ARS인증'), node(2, 'ARS 전화요청', true))
        if (phase === 1) return screen(node(3, '롯데카드'), node(5, '텍스트 통화', true))
        if (phase === 2) return screen(node(3, '롯데카드'), node(6, '18번호를 전화기에 입력해 주세요.'), node(7, '키패드 열기', true))
        return screen(node(3, '롯데카드'), node(8, '1', true), node(9, '8', true))
      },
      tap: async (p) => { taps.push(p.x); if ([2, 5, 7].includes(p.x)) phase++ },
      ringing: async () => true, answer: async () => true,
      active: async () => !taps.includes(9), sleep: async () => {}, maxSteps: 15
    })
    expect(ok).toBe(true)
    expect(taps).toEqual([2, 5, 7, 8, 9])
  })
  it('150초가 지나도 통화가 끝날 때까지 인증번호를 재입력한다', async () => {
    let phase = 0
    let pairs = 0
    let clock = 1
    const ok = await runLotteArs({
      now: () => clock,
      screen: async () => {
        if (phase === 0) return screen(node(1, 'ARS인증'), node(2, 'ARS 전화요청', true))
        if (phase === 1) return screen(node(3, '롯데카드'), node(4, '통화 어시스트', true))
        if (phase === 2) return screen(node(3, '롯데카드'), node(5, '텍스트 통화', true))
        if (phase === 3) return screen(node(3, '롯데카드'), node(6, '18번호를 전화기에 입력해 주세요.'), node(7, '키패드 열기', true))
        return screen(node(3, '롯데카드'), node(8, '1', true), node(9, '8', true))
      },
      tap: async (p) => { if ([2, 4, 5, 7].includes(p.x)) phase++; if (p.x === 9) { pairs++; if (pairs === 1) clock += 151_000 } },
      ringing: async () => true, answer: async () => true, active: async () => pairs < 3,
      sleep: async (ms) => { clock += ms }
    })
    expect(ok).toBe(true)
    expect(pairs).toBe(3)
  })
  it('시간 초과 문구가 없어도 통화 중이면 번호를 두 번 넘게 반복한다', async () => {
    let phase = 0
    let pairs = 0
    let clock = 1
    const ok = await runLotteArs({
      now: () => clock,
      screen: async () => {
        if (phase === 0) return screen(node(1, 'ARS인증'), node(2, 'ARS 전화요청', true))
        if (phase === 1) return screen(node(3, '롯데카드'), node(4, '통화 어시스트', true))
        if (phase === 2) return screen(node(3, '롯데카드'), node(5, '텍스트 통화', true))
        if (phase === 3) return screen(node(3, '롯데카드'), node(6, '18번호를 전화기에 입력해 주세요.'), node(7, '키패드 열기', true))
        return screen(node(3, '롯데카드'), node(8, '1', true), node(9, '8', true))
      },
      tap: async (p) => { if ([2, 4, 5, 7].includes(p.x)) phase++; if (p.x === 9) pairs++ },
      ringing: async () => true, answer: async () => true, active: async () => pairs < 4,
      sleep: async (ms) => { clock += ms }, maxSteps: 100
    })
    expect(ok).toBe(true)
    expect(pairs).toBe(4)
  })
  it('새 시간 초과 안내가 반복되면 두 번을 넘어 계속 입력한다', async () => {
    let phase = 0
    let pairs = 0
    const taps: number[] = []
    const ok = await runLotteArs({
      screen: async () => {
        if (phase === 0) return screen(node(1, 'ARS인증'), node(2, 'ARS 전화요청', true))
        if (phase === 1) return screen(node(3, '롯데카드'), node(4, '통화 어시스트', true))
        if (phase === 2) return screen(node(3, '롯데카드'), node(5, '텍스트 통화, 버튼', true))
        if (phase === 3) return screen(node(3, '롯데카드'), node(6, '18번호를 전화기에 입력해 주세요.'), node(7, '키패드 열기', true))
        const timeouts = Array.from({ length: Math.max(0, pairs - 0) }, (_, i) =>
          node(20 + i, '입력 시간이 초과되었습니다 18번호를 전화기에 입력해주세요'))
        return screen(node(3, '롯데카드'), node(6, '18번호를 전화기에 입력해 주세요.'),
          ...timeouts, node(8, '1', true), node(9, '8\nT,U,V', true))
      },
      tap: async (p) => { taps.push(p.x); if ([2, 4, 5, 7].includes(p.x)) phase++; if (p.x === 9) pairs++ },
      ringing: async () => true, answer: async () => true, active: async () => pairs < 4,
      sleep: async () => {}, maxSteps: 20
    })
    expect(ok).toBe(true)
    expect(pairs).toBe(4)
    expect(taps.filter((x) => x === 9)).toHaveLength(4)
  })
  it('첫 번호 입력 뒤 새 시간 초과 안내가 오면 같은 번호를 다시 입력한다', async () => {
    let phase = 0
    let pairs = 0
    const taps: number[] = []
    const ok = await runLotteArs({
      screen: async () => {
        if (phase === 0) return screen(node(1, 'ARS인증'), node(2, 'ARS 전화요청', true))
        if (phase === 1) return screen(node(3, '롯데카드'), node(4, '통화 어시스트', true))
        if (phase === 2) return screen(node(3, '롯데카드'), node(5, '텍스트 통화, 버튼', true))
        if (phase === 3) return screen(node(3, '롯데카드'), node(6, '18번호를 전화기에 입력해 주세요.'), node(7, '키패드 열기', true))
        return screen(node(3, '롯데카드'), node(6, '18번호를 전화기에 입력해 주세요.'),
          ...(pairs ? [node(11, '입력 시간이 초과되었습니다 18번호를 전화기에 입력해주세요')] : []),
          node(8, '1', true), node(9, '8\nT,U,V', true))
      },
      tap: async (p) => { taps.push(p.x); if ([2, 4, 5, 7].includes(p.x)) phase++; if (p.x === 9) pairs++ },
      ringing: async () => true, answer: async () => true, active: async () => pairs < 2,
      sleep: async () => {}, maxSteps: 15
    })
    expect(ok).toBe(true)
    expect(taps).toEqual([2, 4, 5, 7, 8, 9, 8, 9])
  })
  it('텍스트 통화가 켜진 뒤 통화 화면에서 자막 화면으로 넘긴다', async () => {
    let phase = 0
    let swiped = false
    const taps: number[] = []
    const ok = await runLotteArs({
      screen: async () => {
        if (phase === 0) return screen(node(1, 'ARS인증'), node(2, 'ARS 전화요청', true))
        if (phase === 1) return screen(node(3, '롯데카드'), node(4, '통화 어시스트', true))
        if (phase === 2) return screen(node(3, '롯데카드'), node(5, '텍스트 통화, 버튼', true))
        if (!swiped) return screen(node(3, '롯데카드'), node(6, '키패드', true))
        if (phase === 3) return screen(node(3, '롯데카드'), node(7, '09번호를 전화기에 입력해 주세요.'), node(8, '키패드 열기', true))
        return screen(node(3, '롯데카드'), node(9, '0', true), node(10, '9\nW,X,Y,Z', true))
      },
      tap: async (p) => { taps.push(p.x); if ([2, 4, 5, 8].includes(p.x)) phase++ },
      swipe: async () => { swiped = true },
      ringing: async () => true, answer: async () => true, active: async () => true,
      sleep: async () => {}, maxSteps: 12
    })
    expect(ok).toBe(true)
    expect(taps).toEqual([2, 4, 5, 8, 9, 10])
  })
  it('ARS 요청부터 전화·텍스트 통화·번호 입력을 한 번씩 진행한다', async () => {
    const snapshots = [
      screen(node(1, 'ARS인증'), node(2, 'ARS 전화요청', true)),
      screen(node(3, '롯데카드'), node(4, '통화 어시스트', true)),
      screen(node(3, '롯데카드'), node(5, '텍스트 통화, 버튼', true)),
      screen(node(3, '롯데카드'), node(6, '이 칠 번호를 전화기에 입력해 주세요.'), node(7, '키패드 열기', true)),
      screen(node(3, '롯데카드'), node(8, '2\nA,B,C', true), node(9, '7\nP,Q,R,S', true))
    ]
    const taps: number[] = []
    let idx = 0
    const ok = await runLotteArs({ screen: async () => snapshots[Math.min(idx++, snapshots.length - 1)],
      tap: async (p) => { taps.push(p.x) }, ringing: async () => true,
      answer: async () => true, active: async () => taps.filter((x) => x === 9).length === 0, sleep: async () => {} })
    expect(ok).toBe(true)
    expect(taps).toEqual([2, 4, 5, 7, 8, 9])
  })
  it('롯데카드 통화가 확인되지 않으면 번호를 입력하지 않는다', async () => {
    const taps: number[] = []
    const ok = await runLotteArs({ screen: async () => screen(node(1, '다른 발신자'), node(2, '2 7번호를 전화기에 입력해 주세요.')),
      tap: async (p) => { taps.push(p.x) }, ringing: async () => false,
      answer: async () => false, active: async () => false, sleep: async () => {}, maxSteps: 2 })
    expect(ok).toBe(false)
    expect(taps).toEqual([])
  })

  it('키패드를 연 뒤 통화가 끝나면 숫자를 누르지 않는다', async () => {
    const snapshots = [
      screen(node(1, 'ARS인증'), node(2, 'ARS 전화요청', true)),
      screen(node(3, '롯데카드'), node(4, '통화 어시스트', true)),
      screen(node(3, '롯데카드'), node(5, '텍스트 통화, 버튼', true)),
      screen(node(3, '롯데카드'), node(6, '2 7번호를 전화기에 입력해 주세요.'), node(7, '키패드 열기', true)),
      screen(node(3, '롯데카드'), node(8, '2\nA,B,C', true), node(9, '7\nP,Q,R,S', true))
    ]
    const taps: number[] = []
    let idx = 0
    let activeChecks = 0
    const ok = await runLotteArs({ screen: async () => snapshots[Math.min(idx++, snapshots.length - 1)],
      tap: async (p) => { taps.push(p.x) }, ringing: async () => true, answer: async () => true,
      active: async () => ++activeChecks < 4, sleep: async () => {}, maxSteps: 8 })
    expect(ok).toBe(false)
    expect(taps).toEqual([2, 4, 5, 7])
  })

  it('전화가 끊기면 자막을 계속 기다리지 않고 종료한다', async () => {
    const snapshots = [screen(node(1, 'ARS인증'), node(2, 'ARS 전화요청', true)),
      screen(node(3, '롯데카드'), node(4, '통화 어시스트', true))]
    let idx = 0
    let reads = 0
    const ok = await runLotteArs({ screen: async () => { reads++; return snapshots[Math.min(idx++, 1)] },
      tap: async () => {}, ringing: async () => true, answer: async () => true,
      active: async () => false, sleep: async () => {}, maxSteps: 20 })
    expect(ok).toBe(false)
    expect(reads).toBe(1)
  })
})
