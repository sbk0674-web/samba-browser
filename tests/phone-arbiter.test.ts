// 폰 관제탑 연결(src/main/phone/arbiter.ts) — 열쇠 받기·기다리기·관제탑 없음·실기 일련번호 꺼내기
import { describe, expect, it } from 'vitest'
import {
  appLeaseOwner,
  arbiterConfig,
  createArbiterClient,
  createPhoneToolLease,
  realSerialOf
} from '../src/main/phone/arbiter'

type Reply = Record<string, unknown> | 'down'

function fakeFetch(replies: Reply[]) {
  const calls: { url: string; body: Record<string, unknown> }[] = []
  const fetch = async (url: string, init: { body?: string }) => {
    calls.push({ url, body: JSON.parse(init.body ?? '{}') })
    const r = replies.shift() ?? 'down'
    if (r === 'down') throw new Error('ECONNREFUSED')
    return { ok: true, json: async () => r }
  }
  return { fetch, calls }
}

const cfg = { url: 'http://arb', token: 't' }

describe('phone arbiter client', () => {
  it('grants and sends the real serial', async () => {
    const f = fakeFetch([{ granted: true }])
    const c = createArbiterClient(cfg, { fetch: f.fetch, log: () => {} })
    const r = await c.acquire('adb-R5CR30LFATY-mPzLR3._adb-tls-connect._tcp', 'o', 'pay', '결제', 1000)
    expect(r).toEqual({ ok: true, owner: 'o' })
    expect(f.calls[0].url).toBe('http://arb/acquire')
    expect(f.calls[0].body.serial).toBe('R5CR30LFATY')
    expect(f.calls[0].body.priority).toBe('pay')
  })

  it('returns the holder when the wait runs out', async () => {
    let t = 0
    const f = fakeFetch([{ granted: false, holder: { holder: { owner: 'harness-phone:1:2' } } }])
    const c = createArbiterClient(cfg, { fetch: f.fetch, log: () => {}, now: () => (t += 5000) })
    const r = await c.acquire('R5CR30LFATY', 'o', 'batch', 'x', 1000)
    expect(r).toEqual({ ok: false, holder: 'harness-phone:1:2' })
  })

  it('names a human holder', async () => {
    let t = 0
    const f = fakeFetch([{ granted: false, holder: { human: { by: 'touch' } } }])
    const c = createArbiterClient(cfg, { fetch: f.fetch, log: () => {}, now: () => (t += 5000) })
    const r = await c.acquire('R5CR30LFATY', 'o', 'batch', 'x', 1000)
    expect(r).toEqual({ ok: false, holder: '사람(touch)' })
  })

  it('goes ahead without a lease when the arbiter is down', async () => {
    const logs: string[] = []
    const c = createArbiterClient(cfg, { fetch: fakeFetch(['down']).fetch, log: (m) => logs.push(m) })
    const r = await c.acquire('R5CR30LFATY', 'o', 'pay', '결제', 1000)
    expect(r).toEqual({ ok: true, owner: 'o', skipped: true })
    expect(logs[0]).toContain('닿지 않음')
  })

  it('does nothing without a config', async () => {
    const c = createArbiterClient(null, { log: () => {} })
    expect((await c.acquire('S', 'o', 'pay', 'x', 0)).ok).toBe(true)
  })

  it('tool lease returns a refusal text only when busy', async () => {
    let t = 0
    const f = fakeFetch([{ granted: true }, { granted: false, holder: { holder: { owner: 'pay-1' } } }])
    const lease = createPhoneToolLease(
      createArbiterClient(cfg, { fetch: f.fetch, log: () => {}, now: () => (t += 30_000) }),
      'ai',
      1000
    )
    expect(await lease('R5CR30LFATY', 'tap')).toBeNull()
    expect(await lease('R5CR30LFATY', 'tap')).toMatch(/phone busy - pay-1/)
  })
})

describe('arbiter config and names', () => {
  it('is off in tests unless asked', () => {
    expect(arbiterConfig({ VITEST: 'true' }, () => 'tok')).toBeNull()
    expect(arbiterConfig({ VITEST: 'true', PHONE_ARBITER_IN_TESTS: '1' }, () => 'tok')).toEqual({
      url: 'http://127.0.0.1:47830',
      token: 'tok'
    })
  })

  it('reads url and token from env first', () => {
    expect(arbiterConfig({ PHONE_ARBITER_URL: 'http://10.0.0.5:47830/', PHONE_ARBITER_TOKEN: 'x' }, () => 'file')).toEqual({
      url: 'http://10.0.0.5:47830',
      token: 'x'
    })
  })

  it('no token means no arbiter', () => {
    expect(
      arbiterConfig({}, () => {
        throw new Error('no file')
      })
    ).toBeNull()
  })

  it('app owner never looks like name:pid:tid (no same-process sharing)', () => {
    const o = appLeaseOwner('ai', 1234, 'PLAYAUTO-HUB')
    expect(o).toBe('samba-browser@PLAYAUTO-HUB#1234/ai')
    expect(/^[\w.-]+:(\d+):\d+$/.test(o)).toBe(false)
  })

  it('pulls the real serial out of a wireless adb name', () => {
    expect(realSerialOf('adb-R5CR30LFATY-mPzLR3._adb-tls-connect._tcp')).toBe('R5CR30LFATY')
    expect(realSerialOf('192.168.45.222:5555')).toBe('192.168.45.222:5555')
    expect(realSerialOf('R5CR30LFATY')).toBe('R5CR30LFATY')
  })
})
