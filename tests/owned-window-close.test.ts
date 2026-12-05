// 자기 별칭 창 닫기(POST /windows/close) — 번호·별칭이 둘 다 맞을 때만, 기본 창·호출 중인 창은 거부, 창을 만들지 않는다
import { describe, it, expect, afterEach } from 'vitest'
import {
  closeOwnedWindow,
  type OwnedWindowCloseResult,
  type OwnedWindowTarget
} from '../src/main/browser/idle-windows'
import { BridgeServer } from '../src/main/bridge/server'
import type { ToolSession } from '../src/main/agent/runner'

function target(over: Partial<OwnedWindowTarget> = {}): {
  t: OwnedWindowTarget
  closedTabs: string[]
  closed: () => number
} {
  const closedTabs: string[] = []
  let closed = 0
  const t: OwnedWindowTarget = {
    name: 'withdraw',
    primary: false,
    inflight: 0,
    automationTabIds: [],
    closeTab: (id) => closedTabs.push(id),
    close: () => {
      closed += 1
    },
    ...over
  }
  return { t, closedTabs, closed: () => closed }
}

describe('closeOwnedWindow', () => {
  it('별칭이 같은 전용 창은 남은 자동화 탭을 먼저 닫고 창을 닫는다', () => {
    const x = target({ automationTabIds: ['t1', 't2'] })
    expect(closeOwnedWindow(x.t, 'withdraw')).toBe('closed')
    expect(x.closedTabs).toEqual(['t1', 't2'])
    expect(x.closed()).toBe(1)
  })

  it('없는 번호는 not_found — 아무것도 닫지 않는다', () => {
    expect(closeOwnedWindow(null, 'withdraw')).toBe('not_found')
  })

  it('번호가 다른 창을 가리키면(stale) name_mismatch — 다른 창을 닫지 않는다', () => {
    for (const name of ['video', null]) {
      const x = target({ name, automationTabIds: ['t1'] })
      expect(closeOwnedWindow(x.t, 'withdraw')).toBe('name_mismatch')
      expect(x.closed()).toBe(0)
      expect(x.closedTabs).toEqual([])
    }
  })

  it('빈 별칭으로는 닫지 않는다', () => {
    const x = target({ name: '' })
    expect(closeOwnedWindow(x.t, '')).toBe('name_mismatch')
    expect(x.closed()).toBe(0)
  })

  it('기본(주문처리) 창은 별칭이 같아도 닫지 않는다', () => {
    const x = target({ primary: true })
    expect(closeOwnedWindow(x.t, 'withdraw')).toBe('primary')
    expect(x.closed()).toBe(0)
  })

  it('브릿지 호출이 진행 중이면 busy — 탭도 창도 그대로', () => {
    const x = target({ inflight: 1, automationTabIds: ['t1'] })
    expect(closeOwnedWindow(x.t, 'withdraw')).toBe('busy')
    expect(x.closed()).toBe(0)
    expect(x.closedTabs).toEqual([])
  })

  it('탭 닫기가 던져도 창은 닫는다', () => {
    const x = target({
      automationTabIds: ['gone'],
      closeTab: () => {
        throw new Error('tab gone')
      }
    })
    expect(closeOwnedWindow(x.t, 'withdraw')).toBe('closed')
    expect(x.closed()).toBe(1)
  })
})

const TOKEN = 'b'.repeat(64)
const H = { 'X-Samba-Token': TOKEN, 'content-type': 'application/json' }
let server: BridgeServer | null = null
afterEach(async () => {
  await server?.stop()
  server = null
})

async function up(
  closeWindow?: (id: number, name: string) => OwnedWindowCloseResult,
  extra: { createWindow?: () => never; openSession?: () => ToolSession } = {}
): Promise<string> {
  server = new BridgeServer({
    openSession:
      extra.openSession ??
      ((): ToolSession => {
        throw new Error('창 닫기는 도구 세션을 열지 않는다')
      }),
    token: () => TOKEN,
    ...(closeWindow ? { closeWindow } : {}),
    ...(extra.createWindow ? { createWindow: extra.createWindow } : {})
  })
  const port = await server.start(0)
  return `http://127.0.0.1:${port}`
}

describe('BridgeServer — POST /windows/close', () => {
  it('번호·별칭을 그대로 넘기고, 닫혔으면 200', async () => {
    const seen: Array<[number, string]> = []
    const base = await up(
      (id, name) => {
        seen.push([id, name])
        return 'closed'
      },
      {
        createWindow: () => {
          throw new Error('닫기 중에는 창을 만들지 않는다')
        }
      }
    )
    const r = await fetch(`${base}/windows/close`, {
      method: 'POST',
      headers: H,
      body: JSON.stringify({ id: 7, name: 'withdraw' })
    })
    expect(r.status).toBe(200)
    expect(await r.json()).toEqual({ ok: true, result: 'closed' })
    expect(seen).toEqual([[7, 'withdraw']])
  })

  it('결과별 상태 코드 — 없음·별칭 다름 404, 기본 창·진행 중 409', async () => {
    const cases: Array<[OwnedWindowCloseResult, number]> = [
      ['not_found', 404],
      ['name_mismatch', 404],
      ['primary', 409],
      ['busy', 409]
    ]
    for (const [result, status] of cases) {
      const base = await up(() => result)
      const r = await fetch(`${base}/windows/close`, {
        method: 'POST',
        headers: H,
        body: JSON.stringify({ id: 3, name: 'withdraw' })
      })
      expect(r.status).toBe(status)
      expect(await r.json()).toEqual({ ok: false, result })
      await server?.stop()
    }
  })

  it('번호·별칭 모양이 틀리면 400, 별칭 없이 번호만이면 400 — 닫기 함수를 부르지 않는다', async () => {
    let calls = 0
    const base = await up(() => {
      calls += 1
      return 'closed'
    })
    const bodies = [
      { id: 0, name: 'withdraw' },
      { id: -1, name: 'withdraw' },
      { id: 1.5, name: 'withdraw' },
      { id: '7', name: 'withdraw' },
      { id: 7 },
      { id: 7, name: '12' },
      { id: 7, name: '!!bad' }
    ]
    for (const b of bodies) {
      const r = await fetch(`${base}/windows/close`, {
        method: 'POST',
        headers: H,
        body: JSON.stringify(b)
      })
      expect(r.status).toBe(400)
    }
    const bad = await fetch(`${base}/windows/close`, { method: 'POST', headers: H, body: '{' })
    expect(bad.status).toBe(400)
    expect(calls).toBe(0)
  })

  it('토큰 없으면 401, 배선이 없으면 404', async () => {
    const base = await up(() => 'closed')
    const r = await fetch(`${base}/windows/close`, {
      method: 'POST',
      body: JSON.stringify({ id: 7, name: 'withdraw' })
    })
    expect(r.status).toBe(401)
    await server?.stop()
    const base2 = await up()
    const r2 = await fetch(`${base2}/windows/close`, {
      method: 'POST',
      headers: H,
      body: JSON.stringify({ id: 7, name: 'withdraw' })
    })
    expect(r2.status).toBe(404)
  })
})
