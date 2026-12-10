/**
 * 프로필(파티션)별 프록시.
 *
 * 스니커덩크처럼 사무실 IP 를 막는 사이트는 그 사이트 전용 프로필에만 프록시를 건다(사용자 2026-09-28).
 * 설정은 userData/profile-proxies.json(저장소 밖) 또는 환경변수 SAMBA_PROFILE_PROXY_<프로필> 로 준다.
 *
 *   { "snkrdunk": { "proxyRules": "http=1.2.3.4:8080;https=1.2.3.4:8080", "proxyBypassRules": "<local>",
 *                   "username": "u", "password": "p" } }
 *   SAMBA_PROFILE_PROXY_SNKRDUNK=http://u:p@1.2.3.4:8080   (socks5://… 도 된다)
 *
 * 인증 프록시(407)는 app 'login' 이벤트에서 그 프록시 호스트일 때만 자격을 넘긴다. 비밀값은 로그에 남기지 않는다.
 */
import { app, type ProxyConfig, type Session } from 'electron'
import { existsSync, readFileSync, writeFileSync } from 'fs'
import { join } from 'path'

export interface ProfileProxy {
  proxyRules: string
  /** PAC 주소 — 있으면 proxyRules 대신 쓴다(특정 도메인만 프록시로 보낼 때. 예: ABC마트 전용 중계기 PAC) */
  pacScript?: string
  proxyBypassRules?: string
  username?: string
  password?: string
}

export type ProfileProxies = Record<string, ProfileProxy>

/** "http://u:p@host:port" · "socks5://host:port" → 프록시 설정(순수 함수). 못 읽으면 null */
export function parseProxyUrl(raw: string): ProfileProxy | null {
  const text = raw.trim()
  if (!text) return null
  try {
    const u = new URL(text.includes('://') ? text : `http://${text}`)
    if (!u.hostname) return null
    const scheme = u.protocol.replace(':', '').toLowerCase()
    const hostPort = `${u.hostname}${u.port ? `:${u.port}` : ''}`
    // Chromium 프록시 규칙: 'http=' 접두어는 http 요청, 'https=' 는 https 요청. socks 는 스킴을 그대로 쓴다
    const rules =
      scheme === 'socks5' || scheme === 'socks4' || scheme === 'socks'
        ? `${scheme}://${hostPort}`
        : `http=${hostPort};https=${hostPort}`
    const out: ProfileProxy = { proxyRules: rules, proxyBypassRules: '<local>' }
    if (u.username) out.username = decodeURIComponent(u.username)
    if (u.password) out.password = decodeURIComponent(u.password)
    return out
  } catch {
    return null
  }
}

/** 파티션 이름('persist:ws1-snkrdunk')에서 프로필 이름을 뗀다 */
export function profileOfPartition(partition: string, prefix: string): string {
  return partition.startsWith(prefix) ? partition.slice(prefix.length) : partition
}

/** 파일 + 환경변수를 합친다. 환경변수가 파일보다 우선한다. 프로필 이름은 소문자로 맞춘다 */
export function loadProfileProxies(
  userData: string,
  env: NodeJS.ProcessEnv = process.env
): ProfileProxies {
  const out: ProfileProxies = {}
  const file = join(userData, 'profile-proxies.json')
  if (existsSync(file)) {
    try {
      const parsed = JSON.parse(readFileSync(file, 'utf8')) as Record<string, unknown>
      for (const [name, value] of Object.entries(parsed)) {
        if (!value || typeof value !== 'object') continue
        const v = value as Record<string, unknown>
        const pac = typeof v.pacScript === 'string' && v.pacScript.trim() ? v.pacScript.trim() : ''
        if (!pac && (typeof v.proxyRules !== 'string' || !v.proxyRules.trim())) continue
        out[name.toLowerCase()] = {
          proxyRules: typeof v.proxyRules === 'string' ? v.proxyRules : '',
          ...(pac ? { pacScript: pac } : {}),
          ...(typeof v.proxyBypassRules === 'string' ? { proxyBypassRules: v.proxyBypassRules } : {}),
          ...(typeof v.username === 'string' ? { username: v.username } : {}),
          ...(typeof v.password === 'string' ? { password: v.password } : {})
        }
      }
    } catch (e: unknown) {
      console.error('profile-proxies.json 을 읽지 못했습니다', e instanceof Error ? e.message : e)
    }
  }
  for (const [key, value] of Object.entries(env)) {
    const m = /^SAMBA_PROFILE_PROXY_(.+)$/.exec(key)
    if (!m || !value) continue
    const cfg = parseProxyUrl(value)
    if (cfg) out[m[1].toLowerCase()] = cfg
  }
  return out
}

/** 프록시 호스트(host:port) — 'login' 이벤트의 authInfo.host/port 와 대조한다 */
function proxyHosts(rules: string): Set<string> {
  const hosts = new Set<string>()
  for (const part of rules.split(/[;,]/)) {
    const m = /(?:^|=)\s*(?:[a-z0-9]+:\/\/)?([^\s/]+?)(?::(\d+))?\s*$/i.exec(part.trim())
    if (m) hosts.add(`${m[1].toLowerCase()}:${m[2] ?? ''}`)
  }
  return hosts
}

const authRegistered = new Set<string>()

/** ERR_MANDATORY_PROXY_CONFIGURATION_FAILED — PAC 를 못 받아 프록시를 못 정한 페이지 로드 실패 코드 */
export const PROXY_CONFIG_FAILED_CODE = -131
/** 같은 프로필에 프록시를 다시 거는 최소 간격(ms) — 실패한 페이지가 연달아 떠도 한 번만 */
export const PROXY_REAPPLY_MIN_GAP_MS = 30_000

/** 마지막 재적용 뒤 충분히 지났으면 true(순수 함수). 처음(undefined)이면 true */
export function shouldReapplyProxy(lastAt: number | undefined, now: number): boolean {
  return lastAt === undefined || now - lastAt >= PROXY_REAPPLY_MIN_GAP_MS
}

// 프로필 이름이 같아도 워크스페이스마다 세션이 다르다 — 세션 객체로 구분한다
const reapplyHookRegistered = new WeakSet<Session>()
const lastReapplyAt = new WeakMap<Session, number>()

/**
 * PAC(중계기)가 잠깐 꺼진 사이 실패한 세션은 중계기가 다시 떠도 한동안 ERR_MANDATORY_PROXY_CONFIGURATION_FAILED 로
 * 고착된다(실기 2026-12-10: 중계기 08:15 재기동 뒤에도 cannonfort·hwangnol06·roasterydg 프로필 무신사 로그인 전부 실패,
 * 주문 3487040953 로그인 막힘). 그 코드로 로드가 실패하면 같은 설정으로 setProxy 를 다시 불러 PAC 를 다시 받게 한다.
 */
function registerReapplyOnProxyFailure(
  ses: Session,
  profile: string,
  config: () => ProxyConfig,
  onFailure?: () => void
): void {
  if (reapplyHookRegistered.has(ses)) return
  reapplyHookRegistered.add(ses)
  app.on('web-contents-created', (_event, wc) => {
    wc.on('did-fail-load', (_e, errorCode) => {
      if (errorCode !== PROXY_CONFIG_FAILED_CODE || wc.session !== ses) return
      const now = Date.now()
      if (!shouldReapplyProxy(lastReapplyAt.get(ses), now)) return
      lastReapplyAt.set(ses, now)
      onFailure?.()
      void ses
        .setProxy(config())
        .then(() => console.info(`프로필 프록시 다시 적용(PAC 실패 복구): ${profile}`))
        .catch((e: unknown) => console.error(`프로필 프록시 재적용 실패: ${profile}`, e instanceof Error ? e.message : e))
    })
  })
}

/*
 * PAC 내장(2026-12-10).
 * PAC 를 중계기 주소(http://127.0.0.1:18113/proxy.pac)로 걸면 중계기가 꺼진 동안 PAC 를 못 받아
 * ABC 뿐 아니라 모든 사이트가 ERR_MANDATORY_PROXY_CONFIGURATION_FAILED 로 막힌다
 * (실기 2026-12-10 04:11~08:15: 기본 프로필 네이버까지 빈 화면). 그래서 PAC 본문을 앱이 직접 받아
 * data: 주소로 세션에 넣고, 마지막으로 받은 본문을 userData 에 캐시해 다음 실행에도 쓴다.
 * 중계기가 꺼져도 PAC 는 앱 안에 있으니 ABC 도메인만 실패하고 나머지는 DIRECT 로 열린다.
 */

/** PAC 본문을 다시 받는 간격 — 중계기가 PAC 도메인 목록을 바꿨을 때 따라가려고 */
export const PAC_REFRESH_MS = 10 * 60_000
/** 아직 한 번도 PAC 본문을 못 받았을 때(캐시도 없음) 다시 시도하는 간격 */
export const PAC_RETRY_MS = 30_000
const PAC_FETCH_TIMEOUT_MS = 5_000
const PAC_CACHE_FILE = 'proxy-pac-cache.json'

/** 원격(http·https) PAC 주소인지 — data:·file: 은 이미 앱 안에 있으니 내장할 필요 없다 */
export function isRemotePacUrl(url: string): boolean {
  return /^https?:\/\//i.test(url.trim())
}

/** PAC 본문처럼 보이는지(중계기 오류 페이지 등을 PAC 로 넣지 않게) */
export function isPacText(text: string): boolean {
  return /function\s+FindProxyForURL\s*\(/.test(text)
}

/** PAC 본문 → 세션에 넣을 data: 주소 */
export function pacDataUrl(text: string): string {
  return `data:application/x-ns-proxy-autoconfig;base64,${Buffer.from(text, 'utf8').toString('base64')}`
}

/** 캐시에서 그 PAC 주소의 마지막 본문을 읽는다. 없거나 깨졌으면 null */
export function readPacCache(userData: string, pacUrl: string): string | null {
  const file = join(userData, PAC_CACHE_FILE)
  if (!existsSync(file)) return null
  try {
    const parsed = JSON.parse(readFileSync(file, 'utf8')) as Record<string, unknown>
    const text = parsed[pacUrl]
    return typeof text === 'string' && isPacText(text) ? text : null
  } catch {
    return null
  }
}

/** 그 PAC 주소의 본문을 캐시에 쓴다(다른 주소 항목은 그대로 둔다) */
export function writePacCache(userData: string, pacUrl: string, text: string): void {
  const file = join(userData, PAC_CACHE_FILE)
  let all: Record<string, unknown> = {}
  if (existsSync(file)) {
    try {
      all = JSON.parse(readFileSync(file, 'utf8')) as Record<string, unknown>
    } catch {
      all = {}
    }
  }
  all[pacUrl] = text
  writeFileSync(file, JSON.stringify(all, null, 2), 'utf8')
}

interface EmbeddedPac {
  url: string
  /** 마지막으로 받은(또는 캐시에서 읽은) PAC 본문. 없으면 원래 주소를 그대로 건다 */
  text: string | null
  /** 이 PAC 를 쓰는 세션 → 프로필 이름(로그용) */
  targets: Map<Session, string>
  inflight: Promise<void> | null
  timer: NodeJS.Timeout | null
}

const embeddedPacs = new Map<string, EmbeddedPac>()

function pacConfig(entry: EmbeddedPac): ProxyConfig {
  return { pacScript: entry.text ? pacDataUrl(entry.text) : entry.url }
}

function userDataDir(): string {
  try {
    return app.getPath('userData')
  } catch {
    return ''
  }
}

function schedulePacRefresh(entry: EmbeddedPac): void {
  if (entry.timer) clearTimeout(entry.timer)
  entry.timer = setTimeout(() => void refreshPac(entry), entry.text ? PAC_REFRESH_MS : PAC_RETRY_MS)
  entry.timer.unref?.()
}

/**
 * 중계기에서 PAC 본문을 받는다. Chromium net(세션 프록시=이 PAC)을 거치지 않게 Node fetch 를 쓴다.
 * 본문이 바뀌었으면 캐시에 쓰고 이 PAC 를 쓰는 모든 세션에 data: 주소로 다시 건다.
 * 실패하면 가진 본문(캐시)을 그대로 쓴다 — 중계기가 꺼져도 ABC 외 사이트는 막히지 않는다.
 */
function refreshPac(entry: EmbeddedPac): Promise<void> {
  if (entry.inflight) return entry.inflight
  entry.inflight = (async (): Promise<void> => {
    try {
      const res = await fetch(entry.url, { signal: AbortSignal.timeout(PAC_FETCH_TIMEOUT_MS) })
      if (!res.ok) throw new Error(`HTTP ${res.status}`)
      const text = await res.text()
      if (!isPacText(text)) throw new Error('PAC 본문이 아님')
      if (text === entry.text) return
      entry.text = text
      const dir = userDataDir()
      if (dir) {
        try {
          writePacCache(dir, entry.url, text)
        } catch (e: unknown) {
          console.error('PAC 캐시 저장 실패', e instanceof Error ? e.message : e)
        }
      }
      const config = pacConfig(entry)
      for (const [ses, profile] of entry.targets) {
        void ses
          .setProxy(config)
          .then(() => console.info(`프로필 프록시 PAC 내장 적용: ${profile} ← ${entry.url}`))
          .catch((e: unknown) => console.error(`프로필 프록시 PAC 내장 실패: ${profile}`, e instanceof Error ? e.message : e))
      }
    } catch (e: unknown) {
      console.warn(
        `PAC 받기 실패(${entry.text ? '캐시 본문 계속 사용' : '캐시 없음 — 원래 주소로 둠'}): ${entry.url}`,
        e instanceof Error ? e.message : e
      )
    } finally {
      entry.inflight = null
      schedulePacRefresh(entry)
    }
  })()
  return entry.inflight
}

function embeddedPacFor(url: string): EmbeddedPac {
  const existing = embeddedPacs.get(url)
  if (existing) return existing
  const dir = userDataDir()
  const entry: EmbeddedPac = {
    url,
    text: dir ? readPacCache(dir, url) : null,
    targets: new Map(),
    inflight: null,
    timer: null
  }
  embeddedPacs.set(url, entry)
  void refreshPac(entry)
  return entry
}

/**
 * 프로필 세션에 프록시를 건다. 설정에 없는 프로필은 건드리지 않는다(직접 연결 그대로).
 * 같은 세션에 두 번 불려도 setProxy 는 멱등이다
 */
export function applyProfileProxy(ses: Session, profile: string, proxies: ProfileProxies): boolean {
  // 프로필 전용 설정이 없으면 '*'(모든 프로필 기본값)를 쓴다 — ABC마트가 집 IP 를 막아 ABC 도메인만 중계기로 보내는 PAC(2026-11-11)
  const cfg = proxies[profile.toLowerCase()] ?? proxies['*']
  if (!cfg) return false
  // 원격 PAC 는 본문을 앱 안(data:)에 넣어 건다 — 중계기가 꺼져도 PAC 실패로 모든 사이트가 막히지 않게
  const pac = cfg.pacScript && isRemotePacUrl(cfg.pacScript) ? embeddedPacFor(cfg.pacScript) : null
  if (pac) pac.targets.set(ses, profile)
  const fixed: ProxyConfig = cfg.pacScript
    ? { pacScript: cfg.pacScript }
    : { proxyRules: cfg.proxyRules, proxyBypassRules: cfg.proxyBypassRules ?? '<local>' }
  const config = (): ProxyConfig => (pac ? pacConfig(pac) : fixed)
  void ses
    .setProxy(config())
    .then(() =>
      console.info(
        `프로필 프록시 적용: ${profile} → ${cfg.pacScript ?? cfg.proxyRules}${pac?.text ? ' (PAC 내장)' : ''}`
      )
    )
    .catch((e: unknown) => console.error(`프로필 프록시 실패: ${profile}`, e instanceof Error ? e.message : e))
  if (cfg.pacScript) {
    registerReapplyOnProxyFailure(ses, profile, config, pac ? () => void refreshPac(pac) : undefined)
  }
  if (cfg.username !== undefined && !authRegistered.has(profile.toLowerCase())) {
    authRegistered.add(profile.toLowerCase())
    const hosts = proxyHosts(cfg.proxyRules)
    app.on('login', (event, _wc, _details, authInfo, callback) => {
      if (!authInfo.isProxy) return
      const key = `${String(authInfo.host).toLowerCase()}:${authInfo.port ?? ''}`
      const keyNoPort = `${String(authInfo.host).toLowerCase()}:`
      if (!hosts.has(key) && !hosts.has(keyNoPort)) return
      event.preventDefault()
      callback(cfg.username ?? '', cfg.password ?? '')
    })
  }
  return true
}
