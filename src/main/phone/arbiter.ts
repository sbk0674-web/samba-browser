// 폰 관제탑 연결 — 공용 폰(임성희폰 등)을 하네스·andrew·다른 PC·사람과 번갈아 쓰기 위해 열쇠를 받는다.
// 관제탑: samba-agent/tools/phone_arbiter/arbiter.py (기본 http://127.0.0.1:47830, 헤더 X-Phone-Token).
// 다른 PC 에서는 PHONE_ARBITER_URL·PHONE_ARBITER_TOKEN 환경변수로 이 PC 관제탑을 가리킨다.
// 관제탑이 꺼져 있거나 닿지 않으면 예전처럼 그냥 진행한다(폰 작업이 통째로 서지 않게) — 그 사실은 로그로 남긴다.
//
// 급한 정도: pay(결제 승인) > human(사람) > gift(선물 수락) > batch(AI 폰 조작·조회)

import { readFileSync } from 'node:fs'
import { hostname } from 'node:os'

export type PhonePriority = 'pay' | 'gift' | 'batch'

export interface ArbiterConfig {
  url: string
  token: string
}

export type LeaseResult =
  | { ok: true; owner: string; skipped?: true }
  | { ok: false; holder: string }

const DEFAULT_URL = 'http://127.0.0.1:47830'
const TOKEN_FILE = 'C:\\Users\\canno\\workspace\\phone-locks\\arbiter.token'

/** 환경변수 → 이 PC 의 열쇠 글 파일 순으로 설정을 읽는다. 열쇠 글이 없으면 관제탑을 쓰지 않는다(null) */
export function arbiterConfig(env: NodeJS.ProcessEnv = process.env, read = readFileSync): ArbiterConfig | null {
  // 시험(vitest) 중에는 진짜 관제탑에 열쇠를 받지 않는다 — 실기 폰 작업을 막거나 양보시키면 안 된다
  if (env.VITEST && !env.PHONE_ARBITER_IN_TESTS) return null
  const url = (env.PHONE_ARBITER_URL || DEFAULT_URL).replace(/\/+$/, '')
  let token = env.PHONE_ARBITER_TOKEN ?? ''
  if (!token) {
    try {
      token = String(read(TOKEN_FILE, 'utf8')).trim()
    } catch {
      token = ''
    }
  }
  return token ? { url, token } : null
}

/** 이 앱의 열쇠 주인 이름 — 'name:pid:tid' 꼴이 아니라 다른 프로세스와 같은 주인으로 묶이지 않는다 */
export function appLeaseOwner(tag: string, pid = process.pid, host = hostname()): string {
  return `samba-browser@${host}#${pid}/${tag}`
}

type FetchLike = (url: string, init: { method: string; headers: Record<string, string>; body?: string; signal?: AbortSignal }) => Promise<{ ok: boolean; json: () => Promise<unknown> }>

export interface ArbiterClient {
  acquire: (serial: string, owner: string, priority: PhonePriority, purpose: string, waitMs: number) => Promise<LeaseResult>
  release: (serial: string, owner: string) => Promise<void>
}

/** 관제탑 serial 은 실기 일련번호다 — 무선 adb 이름('adb-R5CR30LFATY-xxx._adb-tls-connect._tcp')에서 꺼낸다 */
export function realSerialOf(adbSerial: string): string {
  const m = /^adb-([A-Za-z0-9]+)-/.exec(adbSerial)
  return m ? m[1] : adbSerial
}

export function createArbiterClient(
  cfg: ArbiterConfig | null,
  deps: { fetch?: FetchLike; log?: (msg: string) => void; now?: () => number } = {}
): ArbiterClient {
  const doFetch = deps.fetch ?? (globalThis.fetch as unknown as FetchLike)
  const log = deps.log ?? ((m: string) => console.warn(m))
  const now = deps.now ?? Date.now

  const call = async (path: string, body: object, timeoutMs: number): Promise<Record<string, unknown> | null> => {
    if (!cfg) return null
    const ac = new AbortController()
    const t = setTimeout(() => ac.abort(), timeoutMs)
    try {
      const res = await doFetch(cfg.url + path, {
        method: 'POST',
        headers: { 'X-Phone-Token': cfg.token, 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
        signal: ac.signal
      })
      if (!res.ok) return null
      return (await res.json()) as Record<string, unknown>
    } catch {
      return null
    } finally {
      clearTimeout(t)
    }
  }

  return {
    async acquire(serial, owner, priority, purpose, waitMs) {
      const real = realSerialOf(serial)
      const deadline = now() + Math.max(0, waitMs)
      for (;;) {
        const left = Math.max(0, deadline - now())
        const r = await call(
          '/acquire',
          { serial: real, owner, priority, purpose, minutes: priority === 'pay' ? 10 : 3, wait_s: Math.min(left / 1000, 55) },
          Math.min(left, 55_000) + 10_000
        )
        if (r === null) {
          log(`폰 관제탑에 닿지 않음 — 열쇠 없이 진행(${purpose})`)
          return { ok: true, owner, skipped: true }
        }
        if (r.granted === true) return { ok: true, owner }
        if (now() >= deadline) {
          const holder = (r.holder as { holder?: { owner?: string }; human?: { by?: string } } | undefined) ?? {}
          const who = holder.holder?.owner ?? (holder.human ? `사람(${holder.human.by ?? ''})` : '?')
          return { ok: false, holder: who }
        }
      }
    },
    async release(serial, owner) {
      await call('/release', { serial: realSerialOf(serial), owner }, 5_000)
    }
  }
}

/**
 * 앱 AI 폰 도구용 열쇠 함수 — 조회급(batch)으로 받아 3분 동안 쥔다(도구를 부를 때마다 연장).
 * 못 받으면 모델에게 돌려줄 거부 문구, 받으면 null
 */
export function createPhoneToolLease(
  arbiter: ArbiterClient,
  owner: string = appLeaseOwner('ai'),
  waitMs = 20_000
): (serial: string, label: string) => Promise<string | null> {
  return async (serial, label) => {
    const r = await arbiter.acquire(serial, owner, 'batch', label, waitMs)
    return r.ok ? null : `refused: phone busy - ${r.holder} is using the phone (phone arbiter). Try again later.`
  }
}
