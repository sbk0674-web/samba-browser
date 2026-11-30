// 방치된 별칭 창 정리 — 하네스·스크립트가 X-Samba-Window 별칭으로 만든 창이 아무도 안 닫아 5~6개(최대 45개)로 늘던 문제.
// 별칭 창은 브릿지가 부르는 순간마다 '쓴 시각'을 갱신하고, 오래 안 쓰면 닫는다.
// 주문처리 창(기본 창)·사람이 보고 있는 창·호출이 진행 중인 창은 건드리지 않는다.

/** 아무것도 안 한 별칭 창(빈 새 탭뿐)을 닫기까지의 유휴 시간 */
export const IDLE_BLANK_WINDOW_MS = 10 * 60 * 1000

/** 사이트를 열어 둔 별칭 창을 닫기까지의 유휴 시간 — 사람이 보던 창일 수 있어 훨씬 길게 둔다 */
export const IDLE_USED_WINDOW_MS = 60 * 60 * 1000

/** 정리 검사 주기 */
export const IDLE_SWEEP_INTERVAL_MS = 60 * 1000

export interface IdleWindowCandidate {
  id: number
  /** 별칭 — 없으면(사람이 연 창) 정리 대상이 아니다 */
  name: string | null
  /** 기본 창(주문처리) */
  primary: boolean
  /** 지금 포커스된 창 */
  focused: boolean
  /** 마지막으로 브릿지가 부르거나 포커스를 받은 시각(ms) */
  lastUsedAt: number
  /** 진행 중인 브릿지 호출 수 */
  inflight: number
  /** 사람 탭이 전부 빈 페이지·새 탭 페이지인가 */
  blank: boolean
}

/** 지금 닫아도 되는 별칭 창 번호 */
export function pickIdleWindows(
  candidates: readonly IdleWindowCandidate[],
  now: number,
  limits: { blankMs?: number; usedMs?: number } = {}
): number[] {
  const blankMs = limits.blankMs ?? IDLE_BLANK_WINDOW_MS
  const usedMs = limits.usedMs ?? IDLE_USED_WINDOW_MS
  return candidates
    .filter((c) => {
      if (c.name === null || c.primary || c.focused || c.inflight > 0) return false
      return now - c.lastUsedAt >= (c.blank ? blankMs : usedMs)
    })
    .map((c) => c.id)
}

/**
 * 사람 탭 주소가 빈 페이지·새 탭 페이지·홈 주소인가 — 사용자가 열어 둔 사이트가 아니다.
 * 새 창은 설정의 홈 주소(예: 네이버)로 열리므로 홈 주소 그대로인 탭도 '건드리지 않은 것'으로 본다
 */
export function isBlankUrl(url: string, home = ''): boolean {
  if (url === '' || url.startsWith('about:') || url.startsWith('samba://')) return true
  const strip = (u: string): string => u.replace(/\/+$/, '')
  return home !== '' && strip(url) === strip(home)
}

/** 창별 '쓴 시각'·진행 중 호출 수 기록 */
export class WindowUsage {
  private lastUsed = new Map<number, number>()
  private inflight = new Map<number, number>()

  constructor(private readonly now: () => number = Date.now) {}

  touch(id: number): void {
    this.lastUsed.set(id, this.now())
  }

  /** 호출 시작 — 끝낼 때 돌려주는 함수를 부른다 */
  begin(id: number): () => void {
    this.touch(id)
    this.inflight.set(id, (this.inflight.get(id) ?? 0) + 1)
    let done = false
    return () => {
      if (done) return
      done = true
      this.inflight.set(id, Math.max(0, (this.inflight.get(id) ?? 1) - 1))
      this.touch(id)
    }
  }

  /** 기록이 없는 창은 지금 처음 본 것으로 친다(재시작 뒤 되살린 창이 곧바로 닫히지 않게) */
  lastUsedAt(id: number): number {
    const v = this.lastUsed.get(id)
    if (v !== undefined) return v
    const t = this.now()
    this.lastUsed.set(id, t)
    return t
  }

  inflightOf(id: number): number {
    return this.inflight.get(id) ?? 0
  }

  forget(id: number): void {
    this.lastUsed.delete(id)
    this.inflight.delete(id)
  }
}
