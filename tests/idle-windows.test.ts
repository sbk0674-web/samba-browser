// 방치된 별칭 창 정리 — 별칭 창만, 오래 안 쓴 것만, 쓰는 중인 창은 건드리지 않는다

import { describe, it, expect } from 'vitest'
import {
  IDLE_BLANK_WINDOW_MS,
  IDLE_USED_WINDOW_MS,
  WindowUsage,
  isBlankUrl,
  pickIdleWindows,
  type IdleWindowCandidate
} from '../src/main/browser/idle-windows'

const NOW = 10_000_000_000

function cand(over: Partial<IdleWindowCandidate> = {}): IdleWindowCandidate {
  return {
    id: 2,
    name: 'hermes_read',
    primary: false,
    focused: false,
    lastUsedAt: NOW - IDLE_BLANK_WINDOW_MS,
    inflight: 0,
    blank: true,
    ...over
  }
}

describe('pickIdleWindows', () => {
  it('빈 별칭 창은 10분 방치되면 닫는다', () => {
    expect(pickIdleWindows([cand()], NOW)).toEqual([2])
    expect(pickIdleWindows([cand({ lastUsedAt: NOW - IDLE_BLANK_WINDOW_MS + 1 })], NOW)).toEqual([])
  })

  it('사이트를 연 별칭 창은 60분이 지나야 닫는다', () => {
    const c = cand({ blank: false, lastUsedAt: NOW - IDLE_BLANK_WINDOW_MS * 2 })
    expect(pickIdleWindows([c], NOW)).toEqual([])
    expect(pickIdleWindows([{ ...c, lastUsedAt: NOW - IDLE_USED_WINDOW_MS }], NOW)).toEqual([2])
  })

  it('이름 없는 창·기본 창·포커스 창·호출 진행 중인 창은 닫지 않는다', () => {
    const old = NOW - IDLE_USED_WINDOW_MS * 2
    expect(pickIdleWindows([cand({ name: null, lastUsedAt: old })], NOW)).toEqual([])
    expect(pickIdleWindows([cand({ primary: true, lastUsedAt: old })], NOW)).toEqual([])
    expect(pickIdleWindows([cand({ focused: true, lastUsedAt: old })], NOW)).toEqual([])
    expect(pickIdleWindows([cand({ inflight: 1, lastUsedAt: old })], NOW)).toEqual([])
  })

  it('여러 창 중 방치된 것만 번호로 돌려준다', () => {
    const list = [
      cand({ id: 1, name: null, primary: true }),
      cand({ id: 2 }),
      cand({ id: 3, lastUsedAt: NOW }),
      cand({ id: 4, name: 'withdraw' })
    ]
    expect(pickIdleWindows(list, NOW)).toEqual([2, 4])
  })
})

describe('WindowUsage', () => {
  it('begin 은 호출이 끝날 때까지 진행 중으로 세고, 끝낼 때 쓴 시각도 갱신한다', () => {
    let t = 1000
    const u = new WindowUsage(() => t)
    const end = u.begin(5)
    expect(u.inflightOf(5)).toBe(1)
    t = 5000
    end()
    end() // 두 번 불러도 한 번만 센다
    expect(u.inflightOf(5)).toBe(0)
    expect(u.lastUsedAt(5)).toBe(5000)
  })

  it('기록 없는 창은 처음 본 시각을 쓴 시각으로 친다(재시작 직후 곧바로 닫히지 않게)', () => {
    let t = 1000
    const u = new WindowUsage(() => t)
    expect(u.lastUsedAt(9)).toBe(1000)
    t = 9999
    expect(u.lastUsedAt(9)).toBe(1000)
    u.forget(9)
    expect(u.lastUsedAt(9)).toBe(9999)
  })
})

describe('isBlankUrl', () => {
  it('빈 주소·about:·samba:// 는 빈 페이지, 사이트 주소는 아니다', () => {
    expect(isBlankUrl('')).toBe(true)
    expect(isBlankUrl('about:blank')).toBe(true)
    expect(isBlankUrl('samba://newtab')).toBe(true)
    expect(isBlankUrl('https://www.musinsa.com/')).toBe(false)
  })

  it('홈 주소 그대로인 탭도 빈 것으로 본다(새 창은 홈 주소로 열린다 — 2026-11-30 네이버 창이 안 닫힘)', () => {
    expect(isBlankUrl('https://www.naver.com/', 'https://www.naver.com')).toBe(true)
    expect(isBlankUrl('https://www.naver.com/news', 'https://www.naver.com')).toBe(false)
    expect(isBlankUrl('https://www.naver.com/')).toBe(false)
  })
})
