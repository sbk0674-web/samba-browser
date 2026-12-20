// 폰·인증 이벤트·계정 매핑 저장소 — 전부 동기화 제외 대상임을 함께 단언한다

import { describe, it, expect, beforeEach, afterEach } from 'vitest'
import { openDatabase, type Db } from '../src/main/db/client'
import { PhoneRepo, defaultLabel, computeState } from '../src/main/phone/repo'
import { SYNC_TABLES } from '../src/shared/sync'

describe('PhoneRepo', () => {
  let db: Db
  let repo: PhoneRepo

  beforeEach(async () => {
    db = await openDatabase(':memory:')
    repo = new PhoneRepo(db)
  })

  afterEach(() => {
    db.close()
  })

  it('처음 보는 serial 에 기본 별칭과 country: KR 로 행을 만든다', () => {
    const row = repo.upsertSeen({
      serial: 'ABCD1234',
      model: '',
      transport: 'usb',
      state: 'online',
      at: 1000
    })
    expect(row.serial).toBe('ABCD1234')
    expect(row.label).toBe(defaultLabel('ABCD1234', ''))
    expect(row.label).toBe('폰 1234')
    expect(row.country).toBe('KR')

    const withModel = repo.upsertSeen({
      serial: 'ZZZZ9999',
      model: 'Galaxy S24',
      transport: 'usb',
      state: 'online',
      at: 1000
    })
    expect(withModel.label).toBe('Galaxy S24')
  })

  it('같은 serial 을 다시 보면 행이 늘지 않고 lastSeenAt·transport·model 만 갱신된다', () => {
    repo.upsertSeen({ serial: 'S1', model: '', transport: 'usb', state: 'online', at: 1000 })
    repo.setLabel(repo.list()[0].id, '내 폰', 'KR')

    const updated = repo.upsertSeen({
      serial: 'S1',
      model: 'Pixel 8',
      transport: 'wifi',
      state: 'online',
      at: 2000
    })

    expect(repo.list()).toHaveLength(1)
    expect(updated.lastSeenAt).toBe(2000)
    expect(updated.transport).toBe('wifi')
    expect(updated.model).toBe('Pixel 8')
    // 사용자가 정한 별칭은 재연결로 덮어쓰지 않는다
    expect(updated.label).toBe('내 폰')
  })

  it('같은 폰을 계속 보기만 하면 매번 디스크에 저장하지 않는다(5분에 한 번)', () => {
    // 실기 2026-12-20: 폰 폴링(몇 초마다)마다 131MB data.db 를 통째로 다시 써서, 디스크가 바쁠 때
    // 저장 한 번이 30초 넘게 걸리고 그동안 앱 본체가 멈춰 하네스 run_script 가 75초 시간초과로 실패했다
    let saves = 0
    const orig = db.scheduleSave
    db.scheduleSave = () => {
      saves += 1
      orig()
    }
    repo.upsertSeen({ serial: 'S1', model: 'M', transport: 'wifi', state: 'online', at: 1000 })
    expect(saves).toBe(1)
    // 몇 초 간격 폴링 — 메모리 값은 바뀌지만 저장은 안 한다
    for (let t = 6000; t < 1000 + 4 * 60_000; t += 5000) {
      repo.upsertSeen({ serial: 'S1', model: 'M', transport: 'wifi', state: 'online', at: t })
    }
    expect(saves).toBe(1)
    expect(repo.list()[0].lastSeenAt).toBeGreaterThan(1000 + 3 * 60_000)
    // 5분이 지나면 한 번 저장한다
    repo.upsertSeen({ serial: 'S1', model: 'M', transport: 'wifi', state: 'online', at: 1000 + 5 * 60_000 })
    expect(saves).toBe(2)
    // 연결 방식이 바뀌면 바로 저장한다
    repo.upsertSeen({ serial: 'S1', model: 'M', transport: 'usb', state: 'online', at: 1000 + 5 * 60_000 + 3000 })
    expect(saves).toBe(3)
  })

  it('앱을 새로 켜서 처음 본 폰은 최근에 본 폰이어도 한 번은 저장한다', async () => {
    repo.upsertSeen({ serial: 'S1', model: 'M', transport: 'wifi', state: 'online', at: 1000 })
    // 같은 DB 를 쓰는 새 저장소(앱 재시작과 같다)
    const fresh = new PhoneRepo(db)
    let saves = 0
    const orig = db.scheduleSave
    db.scheduleSave = () => {
      saves += 1
      orig()
    }
    fresh.upsertSeen({ serial: 'S1', model: 'M', transport: 'wifi', state: 'online', at: 4000 })
    expect(saves).toBe(1)
  })

  it('markMissing 은 lastSeenAt 을 유지하고, 오래된 lastSeenAt 은 disconnected 로 계산된다', () => {
    repo.upsertSeen({ serial: 'S1', model: '', transport: 'usb', state: 'online', at: 1000 })
    repo.markMissing(['S1'], 20000)

    const row = repo.list()[0]
    expect(row.lastSeenAt).toBe(1000)
    expect(computeState(row.lastSeenAt, 20000)).toBe('disconnected')
    expect(computeState(row.lastSeenAt, 1500)).toBe('online')
  })

  it('setLabel·setSmsQueryOk·setWifiAddress 가 반영된다', () => {
    const row = repo.upsertSeen({
      serial: 'S1',
      model: '',
      transport: 'usb',
      state: 'online',
      at: 1000
    })
    repo.setLabel(row.id, '작업용', 'JP')
    repo.setSmsQueryOk(row.id, true)
    repo.setWifiAddress(row.id, '192.168.0.10:5555')

    const updated = repo.list()[0]
    expect(updated.label).toBe('작업용')
    expect(updated.country).toBe('JP')
    expect(updated.smsQueryOk).toBe(true)
    expect(updated.wifiAddress).toBe('192.168.0.10:5555')
  })

  it('assignAccount 로 계정 ↔ 폰을 연결하고 해제한다', () => {
    const phone = repo.upsertSeen({
      serial: 'S1',
      model: '',
      transport: 'usb',
      state: 'online',
      at: 1000
    })

    repo.assignAccount(1, phone.id)
    expect(repo.phoneForAccount(1)?.serial).toBe('S1')

    repo.assignAccount(1, null)
    expect(repo.phoneForAccount(1)).toBeNull()
  })

  it('recordAuthEvent 는 본문도 인증번호 평문도 저장하지 않는다(I20)', () => {
    repo.recordAuthEvent({
      jobId: 'job-1',
      phoneId: null,
      kind: 'sms',
      siteHost: 'example.com',
      ok: true,
      method: 'sms_query',
      elapsedMs: 1200,
      code: '123456',
      senderTail: '1234',
      at: 1000
    })

    const events = repo.listAuthEvents()
    expect(events).toHaveLength(1)
    // 평문은 남지 않고 자리수만 남는다
    expect(events[0].code).toBe('••••••')
    expect(events[0].code).not.toContain('1')
    expect(events[0].senderTail).toBe('1234')
    // 문자 본문(body)을 담는 컬럼이 있어서는 안 된다
    expect(Object.keys(events[0])).not.toContain('body')
  })

  it('purgeStoredCodes 는 예전에 평문으로 남은 인증번호를 자리수 표시로 바꾼다', () => {
    repo.recordAuthEvent({
      jobId: 'job-2',
      phoneId: null,
      kind: 'sms',
      siteHost: 'example.com',
      ok: true,
      method: 'sms_query',
      elapsedMs: 900,
      code: '654321',
      senderTail: '1234',
      at: 2000
    })
    // 저장 시점에 이미 가려지므로 더 지울 것이 없다
    expect(repo.purgeStoredCodes()).toBe(0)
    expect(repo.listAuthEvents()[0].code).not.toMatch(/[0-9]/)
  })

  it('unattendedRate 가 kind·기간별 total·ok 를 센다', () => {
    repo.recordAuthEvent({
      jobId: null,
      phoneId: null,
      kind: 'sms',
      siteHost: 'a.com',
      ok: true,
      method: 'sms_query',
      elapsedMs: 100,
      code: '1',
      senderTail: '1',
      at: 1000
    })
    repo.recordAuthEvent({
      jobId: null,
      phoneId: null,
      kind: 'sms',
      siteHost: 'a.com',
      ok: false,
      method: 'manual',
      elapsedMs: 100,
      code: null,
      senderTail: null,
      at: 2000
    })
    repo.recordAuthEvent({
      jobId: null,
      phoneId: null,
      kind: 'app_approve',
      siteHost: 'b.com',
      ok: true,
      method: 'visual',
      elapsedMs: 100,
      code: null,
      senderTail: null,
      at: 3000
    })

    expect(repo.unattendedRate('sms', 0)).toEqual({ total: 2, ok: 1 })
    expect(repo.unattendedRate('sms', 1500)).toEqual({ total: 1, ok: 0 })
    expect(repo.unattendedRate('app_approve', 0)).toEqual({ total: 1, ok: 1 })
  })

  it('phones·auth_events·account_phones 는 동기화 대상이 아니다', () => {
    const tables: readonly string[] = SYNC_TABLES
    expect(tables).not.toContain('phones')
    expect(tables).not.toContain('auth_events')
    expect(tables).not.toContain('account_phones')
  })
})

describe('PhoneRepo.mergeAlias — 전송 이름으로 만들어진 줄 합치기', () => {
  let db: Db
  let repo: PhoneRepo
  const seen = (serial: string, transport: 'usb' | 'wifi' = 'wifi'): number =>
    repo.upsertSeen({ serial, model: 'SM A155N', transport, state: 'online', at: 1 }).id

  beforeEach(async () => {
    db = await openDatabase(':memory:')
    repo = new PhoneRepo(db)
  })
  afterEach(() => db.close())

  it('실제 시리얼 줄이 없으면 시리얼만 바꾼다(붙여 둔 이름·담당 계정 유지)', () => {
    const id = seen('192.168.45.212:5555')
    repo.setLabel(id, '김사무', 'KR')
    repo.assignAccount(7, id)
    repo.mergeAlias('192.168.45.212:5555', 'R3CR50QEJJN')
    expect(repo.list().map((r) => [r.serial, r.label])).toEqual([['R3CR50QEJJN', '김사무']])
    expect(repo.phoneForAccount(7)?.id).toBe(id)
  })

  it('실제 시리얼 줄이 있으면 담당 계정을 옮기고 옛 줄을 지운다', () => {
    const real = seen('RF9X4021NHD', 'usb')
    const alias = seen('adb-RF9X4021NHD-iEPG7p._adb-tls-connect._tcp')
    repo.assignAccount(9, alias)
    repo.mergeAlias('adb-RF9X4021NHD-iEPG7p._adb-tls-connect._tcp', 'RF9X4021NHD')
    expect(repo.list().map((r) => r.serial)).toEqual(['RF9X4021NHD'])
    expect(repo.phoneForAccount(9)?.id).toBe(real)
  })

  it('없는 줄이면 아무 일도 하지 않는다', () => {
    seen('RF9X4021NHD', 'usb')
    repo.mergeAlias('10.0.0.1:5555', 'RF9X4021NHD')
    expect(repo.list()).toHaveLength(1)
  })
})
