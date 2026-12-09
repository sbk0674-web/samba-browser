// 하네스 브릿지 — 밖의 LangGraph 하네스가 이 앱의 도구를 HTTP 로 부르는 문.
//
// 규칙
// - 127.0.0.1 에만 바인딩한다. 외부에서는 닿을 수 없다
// - 모든 요청은 X-Samba-Token 이 설정의 토큰과 같아야 한다(길이가 같을 때만 상수 시간 비교)
// - 요청마다 도구 세션을 열고 닫는다. 채팅 실행이 도는 중이거나 다른 요청이 도는 중이면 409
// - 응답에 비밀값은 없다 — 도구가 돌려주는 본문 그대로다(도구가 값을 돌려주지 않는다)
import { createServer, type IncomingMessage, type Server, type ServerResponse } from 'node:http'
import { timingSafeEqual } from 'node:crypto'
import type { ToolSession } from '../agent/runner'
import type { DaangnOrderCandidate, DaangnSaleSignal } from '../daangn/order-watch'
import type { OwnedWindowCloseResult } from '../browser/idle-windows'

/** 브릿지가 밖에 보여 주는 창 한 개(비밀값 없음) */
export interface BridgeWindowInfo {
  /** 앱 안 창 번호(앱 로그의 "[창] 열림 #n" 과 같다). 재시작하면 바뀐다 */
  id: number
  /** 별칭 — 재시작 뒤에도 같은 창을 가리키는 이름. X-Samba-Window 에 번호 대신 쓴다 */
  name: string | null
  title: string
  /** 탭 수(팝업 제외) */
  tabs: number
  /** 기본 창(가장 오래된 창) — X-Samba-Window 가 없는 호출이 쓰는 창 */
  primary: boolean
}

/** X-Samba-Window 가 가리킨 창이 없을 때 openSession 이 던진다 → 404 */
export class BridgeWindowNotFound extends Error {
  constructor(ref: number | string) {
    super(`window not found: ${ref}`)
  }
}

/** X-Samba-Window 값 — 창 번호(숫자) 또는 별칭(글자로 시작, 32자까지) */
/** 쿠키를 밖으로 내줄 수 있는 사이트(등록 도메인). 결제·카드사 등은 넣지 않는다 */
export const COOKIE_EXPORT_HOSTS: ReadonlySet<string> = new Set(['29cm.co.kr'])
/** 프로필 이름 — 탭 파티션 이름에 쓰는 글자만 */
export const COOKIE_PROFILE_RE = /^[A-Za-z0-9_.@-]{1,64}$/
export const WINDOW_REF_RE = /^(?:[0-9]{1,6}|[A-Za-z][A-Za-z0-9_.-]{0,31})$/

export interface BridgeDeps {
  /**
   * lane 이 있으면 그 레인 세션(다른 레인과 동시에 열린다).
   * window 가 있으면 그 창의 탭만 다루는 세션(new_tab·list_tabs·switch_tab 이 그 창에 작용). 없으면 기본 창
   */
  openSession: (
    onStep: (label: string, ok: boolean) => void,
    lane?: string,
    window?: string
  ) => ToolSession
  token: () => string
  /** 창 목록(GET /windows). 없으면 404 */
  windows?: () => BridgeWindowInfo[]
  /** 새 창 만들기(POST /windows {name?}) — 사람 탭 하나가 열린 빈 창. 같은 이름이 있으면 그 창. 없으면 404 */
  createWindow?: (name?: string) => BridgeWindowInfo
  /**
   * 호출자가 쓴 별칭 창 닫기(POST /windows/close {id, name}). 번호와 별칭이 둘 다 맞아야 닫는다.
   * 새 창을 만들지 않는다. 없으면 404
   */
  closeWindow?: (id: number, name: string) => OwnedWindowCloseResult
  /** 로그인된 당근 계정에서 최근 상품 채팅을 찾아 본문 확인 대상으로 전달한다. */
  daangnOrderCandidates?: () => DaangnOrderCandidate[]
  daangnInspectSale?: (accountId: number, roomId: string) => Promise<DaangnSaleSignal>
  /**
   * 프로필 하나의 사이트 로그인 쿠키를 `이름=값; …` 한 줄로 돌려준다(POST /cookies/site {profile, host}).
   * 하네스가 소싱처 로그인 쿠키를 삼바 서버에 옮길 때 쓴다(29CM 원가 갱신 — 접근 토큰 수명 1시간).
   * 그 프로필 세션이 아직 없으면 null(새 프로필을 만들지 않는다). 없으면 404
   */
  siteCookies?: (profile: string, host: string) => Promise<string | null>
  toolTimeoutMs?: number
  /** 폰을 기다리는 긴 도구(결제 승인·인증번호)의 제한 시간. 없으면 LONG_TOOL_TIMEOUT_MS */
  longToolTimeoutMs?: number
  /** 제한 시간 뒤에도 도구 호출이 안 끝나면 이만큼 더 기다렸다가 강제로 busy 를 푼다 */
  hangGraceMs?: number
}

const DEFAULT_TOOL_TIMEOUT_MS = 90_000
/**
 * 폰에서 사람·앱을 기다리는 도구는 90초를 훌쩍 넘긴다(토스 알림 → 앱 잠금 → 카드 선택 → 비밀번호 → 완료).
 * 실기 2026-10-06: 폰에서는 결제가 됐는데 90초 만에 504 가 나가 하네스가 bridge_down 으로 접고 결제창 탭을
 * 닫아 PC 쪽 주문이 마무리되지 않았다. 이 도구들은 7분까지 기다린다
 */
export const LONG_TOOL_TIMEOUT_MS = 7 * 60_000
export const LONG_TOOLS: ReadonlySet<string> = new Set([
  'phone_approve_payment',
  'wait_for_sms_code'
])
// 실기: 하네스가 죽어 응답을 못 받은 도구 호출이 영영 안 끝나 busy 가 풀리지 않았다(이후 모든 요청 409).
// 늦게 끝나는 호출은 지켜보되, 이 시간이 지나면 세션을 닫고 문을 연다
const DEFAULT_HANG_GRACE_MS = 60_000
const MAX_BODY_BYTES = 1024 * 1024

/** 마지막 브릿지 호출 뒤 이 시간 안이면 자동화가 도는 중으로 본다(페이지 대화상자 자동 처리) */
export const BRIDGE_ACTIVE_WINDOW_MS = 2 * 60_000

export class BridgeServer {
  private server: Server | null = null
  /** 지금 도구를 돌리는 중인가 — 한 손발이라 동시에 하나만 */
  private busy = false
  /** 지금 도는 레인들 — 레인이 다르면 동시에 돈다(하네스 계정 동시 처리) */
  private busyLanes = new Set<string>()
  private inspectingDaangn = false
  /** 마지막으로 도구 호출이 시작·끝난 시각(ms) — 호출 사이 틈에 뜬 페이지 대화상자도 자동화 중으로 본다 */
  private lastActivityAt = 0

  constructor(private readonly deps: BridgeDeps) {}

  /**
   * 하네스가 브릿지로 자동화를 돌리고 있는가. 호출 중이거나 마지막 호출 뒤 windowMs 안이면 true.
   * 페이지 대화상자 자동 처리 조건에 쓴다 — 실기 2026-09-25: 하네스가 도는 동안 무신사 "옵션을 선택해 주세요"
   * alert 20개가 닫히지 않고 쌓였다(AI 채팅 작업일 때만 자동 처리하고 있었다)
   */
  recentlyActive(windowMs = BRIDGE_ACTIVE_WINDOW_MS, now = Date.now()): boolean {
    if (this.busy || this.busyLanes.size > 0) return true
    return this.lastActivityAt > 0 && now - this.lastActivityAt < windowMs
  }

  listening(): boolean {
    return this.server?.listening === true
  }

  address(): { address: string; port: number } | null {
    const a = this.server?.address()
    return a && typeof a === 'object' ? { address: a.address, port: a.port } : null
  }

  async start(port: number): Promise<number> {
    await this.stop()
    this.busy = false
    const server = createServer((req, res) => {
      void this.handle(req, res).catch((e: unknown) => {
        json(res, 500, { ok: false, error: e instanceof Error ? e.message : String(e) })
      })
    })
    this.server = server
    await new Promise<void>((resolve, reject) => {
      server.once('error', reject)
      server.listen(port, '127.0.0.1', () => {
        server.off('error', reject)
        resolve()
      })
    })
    server.on('error', (e) => console.error('브릿지 서버 오류', e.message))
    const a = server.address()
    return a && typeof a === 'object' ? a.port : port
  }

  async stop(): Promise<void> {
    const server = this.server
    this.server = null
    if (!server) return
    await new Promise<void>((resolve) => {
      server.close(() => resolve())
      // keep-alive 소켓이 열려 있으면 close 콜백이 영영 안 온다 — 바로 끊는다
      server.closeAllConnections()
    })
  }

  private authorized(req: IncomingMessage): boolean {
    const given = req.headers['x-samba-token']
    const expected = this.deps.token()
    if (typeof given !== 'string' || expected === '') return false
    const givenBuf = Buffer.from(given)
    const expectedBuf = Buffer.from(expected)
    if (givenBuf.length !== expectedBuf.length) return false
    return timingSafeEqual(givenBuf, expectedBuf)
  }

  private async handle(req: IncomingMessage, res: ServerResponse): Promise<void> {
    if (!this.authorized(req)) return json(res, 401, { error: 'unauthorized' })
    const url = new URL(req.url ?? '/', 'http://127.0.0.1')
    if (req.method === 'GET' && url.pathname === '/health') return this.health(res)
    if (req.method === 'GET' && url.pathname === '/daangn/order-candidates') {
      if (!this.deps.daangnOrderCandidates) return json(res, 404, { error: 'not available' })
      return json(res, 200, { ok: true, candidates: this.deps.daangnOrderCandidates() })
    }
    if (req.method === 'POST' && url.pathname === '/daangn/inspect-sale') {
      if (!this.deps.daangnInspectSale) return json(res, 404, { error: 'not available' })
      if (this.inspectingDaangn) return json(res, 409, { error: 'busy' })
      let input: { accountId?: unknown; roomId?: unknown }
      try { input = JSON.parse(await readBody(req)) as typeof input } catch { return json(res, 400, { error: 'invalid json' }) }
      if (!Number.isSafeInteger(input.accountId) || (input.accountId as number) <= 0 ||
          typeof input.roomId !== 'string' || !/^[A-Za-z0-9_-]{1,200}$/.test(input.roomId))
        return json(res, 400, { error: 'invalid account or room' })
      this.inspectingDaangn = true
      try {
        const signal = await this.deps.daangnInspectSale(input.accountId as number, input.roomId)
        return json(res, 200, { ok: true, signal })
      } catch {
        return json(res, 503, { error: 'chat unavailable' })
      } finally { this.inspectingDaangn = false }
    }
    if (req.method === 'POST' && url.pathname === '/cookies/site') {
      if (!this.deps.siteCookies) return json(res, 404, { error: 'not available' })
      let input: { profile?: unknown; host?: unknown }
      try { input = JSON.parse(await readBody(req)) as typeof input } catch { return json(res, 400, { error: 'invalid json' }) }
      const host = typeof input.host === 'string' ? input.host.trim().toLowerCase().replace(/^www\./, '') : ''
      if (!COOKIE_EXPORT_HOSTS.has(host)) return json(res, 403, { error: 'host not allowed' })
      if (typeof input.profile !== 'string' || !COOKIE_PROFILE_RE.test(input.profile))
        return json(res, 400, { error: 'invalid profile' })
      const cookie = await this.deps.siteCookies(input.profile, host)
      if (cookie === null) return json(res, 404, { error: 'profile not open' })
      return json(res, 200, { ok: true, cookie })
    }
    // 자기 별칭 창 닫기 — 전용 창을 쓴 작업(무신사머니 인출 등)이 끝나면 창을 남기지 않게
    if (req.method === 'POST' && url.pathname === '/windows/close') {
      if (!this.deps.closeWindow) return json(res, 404, { error: 'not found' })
      let id: unknown
      let name: unknown
      try {
        const body = await readBody(req)
        const parsed = (body.trim() === '' ? {} : JSON.parse(body)) as { id?: unknown; name?: unknown }
        id = parsed.id
        name = parsed.name
      } catch {
        return json(res, 400, { error: 'invalid json' })
      }
      if (!Number.isSafeInteger(id) || (id as number) <= 0)
        return json(res, 400, { error: 'invalid window id' })
      // 별칭은 필수 — 번호만으로는 재시작 뒤 다른 창을 닫을 수 있다
      if (typeof name !== 'string' || !WINDOW_REF_RE.test(name) || /^[0-9]+$/.test(name))
        return json(res, 400, { error: 'invalid window name' })
      const result = this.deps.closeWindow(id as number, name)
      const status =
        result === 'closed' ? 200 : result === 'not_found' || result === 'name_mismatch' ? 404 : 409
      return json(res, status, { ok: result === 'closed', result })
    }
    // 창 목록·새 창 — 호출을 창 단위로 묶을 때(영상수익화 창 ≠ 주문처리 창) 창 번호를 고르는 데 쓴다
    if (url.pathname === '/windows') {
      if (req.method === 'GET' && this.deps.windows)
        return json(res, 200, { ok: true, windows: this.deps.windows() })
      if (req.method === 'POST' && this.deps.createWindow) {
        let name: string | undefined
        try {
          const body = await readBody(req)
          const parsed: unknown = body.trim() === '' ? {} : JSON.parse(body)
          const n = (parsed as { name?: unknown }).name
          if (n !== undefined) {
            if (typeof n !== 'string' || !WINDOW_REF_RE.test(n) || /^[0-9]+$/.test(n))
              return json(res, 400, { error: 'invalid window name' })
            name = n
          }
        } catch {
          return json(res, 400, { error: 'invalid json' })
        }
        return json(res, 200, { ok: true, window: this.deps.createWindow(name) })
      }
      return json(res, 404, { error: 'not found' })
    }
    const m = /^\/tool\/([a-z0-9_]{1,64})$/.exec(url.pathname)
    if (req.method === 'POST' && m) return this.tool(m[1], req, res)
    return json(res, 404, { error: 'not found' })
  }

  private async health(res: ServerResponse): Promise<void> {
    if (this.busy) return json(res, 409, { error: 'busy' })
    let session: ToolSession
    try {
      session = this.deps.openSession(() => {})
    } catch {
      return json(res, 409, { error: 'busy' })
    }
    try {
      json(res, 200, { ok: true, tools: session.names() })
    } finally {
      session.dispose()
    }
  }

  private async tool(name: string, req: IncomingMessage, res: ServerResponse): Promise<void> {
    const rawLane = req.headers['x-samba-lane']
    const lane =
      typeof rawLane === 'string' && /^[A-Za-z0-9_.@-]{1,64}$/.test(rawLane) ? rawLane : undefined
    // 창 번호 또는 별칭(X-Samba-Window). 모양이 틀리면 400 — 조용히 기본 창에 보내면 주문처리 창에 탭이 생긴다
    const rawWindow = req.headers['x-samba-window']
    let window: string | undefined
    if (rawWindow !== undefined) {
      if (typeof rawWindow !== 'string' || !WINDOW_REF_RE.test(rawWindow))
        return json(res, 400, { error: 'invalid window' })
      window = rawWindow
    }
    // 레인 없는 요청은 단독(다른 요청·레인이 없어야 한다). 레인 요청은 같은 레인만 겹치지 않으면 된다
    if (this.busy) return json(res, 409, { error: 'busy' })
    if (lane ? this.busyLanes.has(lane) : this.busyLanes.size > 0) {
      return json(res, 409, { error: 'busy' })
    }
    let body: string
    try {
      body = await readBody(req)
    } catch (e: unknown) {
      if (e instanceof BodyTooLarge) return json(res, 413, { error: 'body too large' })
      return json(res, 400, { error: 'invalid body' })
    }
    let args: Record<string, unknown>
    try {
      const parsed: unknown = body.trim() === '' ? {} : JSON.parse(body)
      const a = (parsed as { args?: unknown }).args
      args = a && typeof a === 'object' ? (a as Record<string, unknown>) : {}
    } catch {
      return json(res, 400, { error: 'invalid json' })
    }
    const steps: Array<{ label: string; ok: boolean }> = []
    let session: ToolSession
    try {
      session = this.deps.openSession((label, ok) => steps.push({ label, ok }), lane, window)
    } catch (e: unknown) {
      if (e instanceof BridgeWindowNotFound) return json(res, 404, { error: e.message })
      return json(res, 409, { error: 'busy' })
    }
    if (!session.names().includes(name)) {
      session.dispose()
      return json(res, 404, { error: `unknown tool: ${name}` })
    }
    const hold = (): void => {
      this.lastActivityAt = Date.now()
      if (lane) this.busyLanes.add(lane)
      else this.busy = true
    }
    const free = (): void => {
      this.lastActivityAt = Date.now()
      if (lane) this.busyLanes.delete(lane)
      else this.busy = false
    }
    hold()
    const timeoutMs = LONG_TOOLS.has(name)
      ? (this.deps.longToolTimeoutMs ?? LONG_TOOL_TIMEOUT_MS)
      : (this.deps.toolTimeoutMs ?? DEFAULT_TOOL_TIMEOUT_MS)
    let timer: NodeJS.Timeout | undefined
    const callPromise = session.call(name, args)
    // 제한 시간 뒤에도 callPromise 는 계속 돌 수 있다 — 늦게 끝나도 세션 정리와 busy 해제는 한 번만
    let settledByTimer = false
    try {
      const result = await Promise.race([
        callPromise,
        new Promise<never>((_, reject) => {
          timer = setTimeout(() => {
            settledByTimer = true
            reject(new BridgeTimeout())
          }, timeoutMs)
        })
      ])
      // 레인 요청이면 레인 이름을 돌려준다 — 하네스가 이 앱이 레인을 아는지 확인한다(예전 앱은 머리글을 무시한다)
      json(res, 200, {
        ok: true,
        result,
        steps,
        ...(lane ? { lane } : {}),
        ...(window !== undefined
          ? { window: /^[0-9]+$/.test(window) ? Number(window) : window }
          : {})
      })
    } catch (e: unknown) {
      if (settledByTimer) {
        // 504 를 먼저 보낸다 — 세션은 아직 안 닫는다, callPromise 가 끝날 때 정리한다
        json(res, 504, { ok: false, error: 'tool timeout' })
      } else {
        json(res, 500, { ok: false, error: e instanceof Error ? e.message : String(e) })
      }
    } finally {
      if (timer) clearTimeout(timer)
      if (settledByTimer) {
        // 세션 정리와 busy 해제는 한 번만 — 늦게 끝나거나(finally) 유예가 지나거나(grace) 먼저 오는 쪽이 한다
        let released = false
        const release = (why: string): void => {
          if (released) return
          released = true
          if (why !== 'finished')
            console.warn(`브릿지: 도구 호출이 안 끝나 강제로 세션을 닫는다 (${why})`)
          session.dispose()
          free()
        }
        const graceMs = this.deps.hangGraceMs ?? DEFAULT_HANG_GRACE_MS
        const grace = setTimeout(() => release('hang'), graceMs)
        callPromise
          .catch((e: unknown) => {
            const message = e instanceof Error ? e.message : String(e)
            console.warn('브릿지: 제한 시간 뒤 늦게 끝난 도구 호출 실패', message)
          })
          .finally(() => {
            clearTimeout(grace)
            release('finished')
          })
      } else {
        session.dispose()
        free()
      }
    }
  }
}

class BridgeTimeout extends Error {}
class BodyTooLarge extends Error {}

function json(res: ServerResponse, status: number, body: unknown): void {
  const text = JSON.stringify(body)
  res.writeHead(status, { 'content-type': 'application/json; charset=utf-8' })
  res.end(text)
}

function readBody(req: IncomingMessage): Promise<string> {
  return new Promise((resolve, reject) => {
    const chunks: Buffer[] = []
    let size = 0
    let settled = false
    req.on('data', (c: Buffer) => {
      size += c.length
      if (size > MAX_BODY_BYTES) {
        if (!settled) {
          settled = true
          // 소켓을 끊지 않는다 — 핸들러가 413 을 보낸 뒤 끝낸다. 남은 데이터는 흘려보낸다
          req.removeAllListeners('data')
          req.resume()
          reject(new BodyTooLarge())
        }
        return
      }
      chunks.push(c)
    })
    req.on('end', () => {
      if (!settled) resolve(Buffer.concat(chunks).toString('utf8'))
    })
    req.on('error', (e) => {
      if (!settled) {
        settled = true
        reject(e)
      }
    })
  })
}
