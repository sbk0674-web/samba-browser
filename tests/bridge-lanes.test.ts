// 브릿지 레인 — 레인이 다르면 동시에, 같은 레인·레인 없는 요청은 겹치지 않는다
import { describe, it, expect, afterEach } from 'vitest'
import { BridgeServer } from '../src/main/bridge/server'
import type { ToolSession } from '../src/main/agent/runner'
import { laneTabs, newLaneState } from '../src/main/agent/lane-tabs'
import type { TabManager } from '../src/main/browser/tab-manager'

const TOKEN = 'a'.repeat(64)
let server: BridgeServer | null = null
afterEach(async () => {
  await server?.stop()
  server = null
})

function slowSessions(ms: number): {
  make: (onStep: (l: string, ok: boolean) => void, lane?: string) => ToolSession
  lanes: Array<string | undefined>
} {
  const lanes: Array<string | undefined> = []
  return {
    lanes,
    make: (_onStep, lane) => {
      lanes.push(lane)
      return {
        names: () => ['get_page'],
        call: async () => {
          await new Promise((r) => setTimeout(r, ms))
          return `ok ${lane ?? '-'}`
        },
        dispose: () => {}
      }
    }
  }
}

async function up(ms: number): Promise<{ base: string; lanes: Array<string | undefined> }> {
  const s = slowSessions(ms)
  server = new BridgeServer({ openSession: s.make, token: () => TOKEN })
  const port = await server.start(0)
  return { base: `http://127.0.0.1:${port}`, lanes: s.lanes }
}

const call = (base: string, lane?: string): Promise<Response> =>
  fetch(`${base}/tool/get_page`, {
    method: 'POST',
    headers: {
      'X-Samba-Token': TOKEN,
      'content-type': 'application/json',
      ...(lane ? { 'X-Samba-Lane': lane } : {})
    },
    body: '{}'
  })

describe('브릿지 레인', () => {
  it('레인이 다르면 동시에 돈다', async () => {
    const { base, lanes } = await up(150)
    const [a, b] = await Promise.all([call(base, 'edelvise06'), call(base, 'cannonfort')])
    expect([a.status, b.status]).toEqual([200, 200])
    expect(lanes.sort()).toEqual(['cannonfort', 'edelvise06'])
  })

  it('같은 레인이 겹치면 409, 레인 중에는 레인 없는 요청도 409', async () => {
    const { base } = await up(150)
    const first = call(base, 'edelvise06')
    await new Promise((r) => setTimeout(r, 30))
    expect((await call(base, 'edelvise06')).status).toBe(409)
    expect((await call(base)).status).toBe(409)
    expect((await first).status).toBe(200)
  })
})

describe('레인 탭 보기', () => {
  it('각 레인은 자기 작업 탭의 경고만 받고 다른 탭의 경고는 건드리지 않는다', () => {
    const tabs = [{ id: 'visible' }, { id: 'a' }, { id: 'b' }]
    const messages = new Map([['visible', '사람 경고'], ['a', '상품 한도'], ['b', '다른 레인 경고']])
    const real = {
      list: () => tabs,
      listTargets: () => tabs.map((t) => ({ ...t, kind: 'tab', title: '', url: '', active: false })),
      get: (id: string) => tabs.find((t) => t.id === id) ?? null,
      takeDialogMessage: (id?: string) => {
        const key = id ?? 'visible'
        const value = messages.get(key) ?? null
        messages.delete(key)
        return value
      }
    } as unknown as TabManager
    const stateA = newLaneState(); stateA.owned.add('a'); stateA.current = 'a'
    const stateB = newLaneState(); stateB.owned.add('b'); stateB.current = 'b'
    const a = laneTabs(real, stateA); const b = laneTabs(real, stateB)
    expect(a.takeDialogMessage()).toBe('상품 한도')
    expect(a.takeDialogMessage('b')).toBeNull()
    expect(b.takeDialogMessage()).toBe('다른 레인 경고')
    expect(real.takeDialogMessage()).toBe('사람 경고')
  })

  it('작업 탭의 자식과 손자 탭을 추적하고 사용자 탭은 보존한다', () => {
    const tabs = [
      { id: 'root', openerId: undefined },
      { id: 'child', openerId: 'root' },
      { id: 'grandchild', openerId: 'child' },
      { id: 'user', openerId: undefined }
    ]
    const real = {
      list: () => tabs,
      listTargets: () => tabs.map((t) => ({ ...t, kind: 'tab', title: '', url: '', active: false })),
      get: (id: string) => tabs.find((t) => t.id === id) ?? null,
      targetTab: (id: string) => tabs.find((t) => t.id === id) ?? null,
      close: (id: string) => {
        const index = tabs.findIndex((t) => t.id === id)
        if (index >= 0) tabs.splice(index, 1)
      }
    } as unknown as TabManager
    const state = newLaneState()
    state.owned.add('root')
    const lane = laneTabs(real, state)
    expect(lane.list().map((t) => t.id)).toEqual(['root', 'child', 'grandchild'])
    lane.focusTarget('child')
    expect(lane.active()?.id).toBe('child')
    lane.close('root')
    expect(lane.list().map((t) => t.id)).toEqual(['child', 'grandchild'])
    lane.close('user')
    expect(real.get('user')).not.toBeNull()
  })

  it('레인은 자기가 연 탭만 보고 작업 창도 따로 쥔다', () => {
    const tabs: Array<{ id: string; url: string }> = []
    let n = 0
    const real = {
      list: () => tabs.map((t) => ({ ...t, title: '', active: false })),
      listTargets: () =>
        tabs.map((t) => ({ id: t.id, kind: 'tab', title: '', url: t.url, active: false })),
      get: (id: string) => (tabs.some((t) => t.id === id) ? ({ id } as never) : null),
      targetTab: (id: string) => (tabs.some((t) => t.id === id) ? ({ id } as never) : null),
      create: (o: { url?: string }) => {
        const t = { id: `t${++n}`, url: o.url ?? '' }
        tabs.push(t)
        return { ...t, title: '', active: true }
      },
      close: (id: string) => {
        const i = tabs.findIndex((t) => t.id === id)
        if (i >= 0) tabs.splice(i, 1)
      }
    } as unknown as TabManager
    const a = laneTabs(real, newLaneState())
    const b = laneTabs(real, newLaneState())
    a.create({ url: 'https://musinsa.com/a' })
    b.create({ url: 'https://musinsa.com/b' })
    expect(a.list().map((t) => t.url)).toEqual(['https://musinsa.com/a'])
    expect(b.list().map((t) => t.url)).toEqual(['https://musinsa.com/b'])
    expect((a.agentTarget() as unknown as { id: string }).id).toBe('t1')
    expect((b.agentTarget() as unknown as { id: string }).id).toBe('t2')
    // 폰 배선이 보는 작업 탭(workingTab)도 레인 것이다
    expect((a.workingTab() as unknown as { id: string }).id).toBe('t1')
    expect((b.workingTab() as unknown as { id: string }).id).toBe('t2')
    // 남의 탭은 닫지 못한다
    a.close('t2')
    expect(tabs.length).toBe(2)
  })

  it('작업 창이 결제 팝업이면 workingTab 은 그 팝업을 연 탭이다 — 폰 승인이 구매 사이트 계정을 찾는다', () => {
    // 실기 2026-10-06: 토스 결제창(pay.toss.im 팝업)으로 switch_tab 한 직후 phone_approve_payment 가 host 를 비워 no-account
    const tabs = [{ id: 't1', url: 'https://www.musinsa.com/order' }]
    const popups = [{ id: 'p1', openerId: 't1', url: 'https://pay.toss.im/' }]
    const real = {
      list: () => tabs.map((t) => ({ ...t, title: '', active: false })),
      listTargets: () => [
        ...tabs.map((t) => ({ id: t.id, kind: 'tab', title: '', url: t.url, active: false })),
        ...popups.map((p) => ({
          id: p.id,
          kind: 'popup',
          openerId: p.openerId,
          title: '',
          url: p.url,
          active: false
        }))
      ],
      get: (id: string) => (tabs.some((t) => t.id === id) ? ({ id } as never) : null),
      targetTab: (id: string) => ({ id }) as never,
      create: (o: { url?: string }) => {
        const t = { id: 't1', url: o.url ?? '' }
        return { ...t, title: '', active: true }
      }
    } as unknown as TabManager
    const lane = laneTabs(real, newLaneState())
    lane.create({ url: 'https://www.musinsa.com/order' })
    expect((lane.workingTab() as unknown as { id: string }).id).toBe('t1')
    lane.focusTarget('p1')
    expect((lane.workingTab() as unknown as { id: string }).id).toBe('t1')
  })
})
