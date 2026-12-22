// 지운 프로필 관리 — 프로필 메뉴의 X 로 지운 프로필(세션 폴더)을 휴지통으로 보낸다.
// 한 번이라도 연 프로필의 폴더는 앱이 켜져 있는 동안 크로미움이 붙잡고 있어 옮길 수 없다. 그때는 이름만 적어 두고
// (목록에서는 바로 숨긴다) 다음에 앱이 켜질 때, 그 프로필을 열기 전에 옮긴다.
import { existsSync, mkdirSync, readFileSync, readdirSync, renameSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'

const PENDING_FILE = 'deleted-profiles.json'
const HOLD_DIR = 'deleted-profiles'

/** 폴더를 휴지통으로 보내는 함수(앱에서는 electron shell.trashItem) */
export type TrashFn = (path: string) => Promise<void>

export class DeletedProfiles {
  constructor(
    private readonly userData: string,
    private readonly trash: TrashFn
  ) {}

  /** 지우기로 했지만 아직 폴더가 남아 있는 세션 폴더 이름들 */
  pending(): string[] {
    try {
      const raw: unknown = JSON.parse(readFileSync(join(this.userData, PENDING_FILE), 'utf8'))
      return Array.isArray(raw) ? raw.filter(isSafeDirName) : []
    } catch {
      // 파일이 없거나 깨졌으면 지울 것이 없는 것으로 본다
      return []
    }
  }

  /** 세션 폴더들을 지운다. 바로 옮겼으면 true, 앱이 쓰는 중이라 다음 시작으로 미뤘으면 false */
  remove(dirs: readonly string[]): boolean {
    const left = dirs.filter((d) => isSafeDirName(d) && !this.moveOut(d))
    if (left.length > 0) this.save([...new Set([...this.pending(), ...left])])
    this.emptyHold()
    return left.length === 0
  }

  /** 지우기로 한 프로필을 사람이 다시 열었다 — 다음 시작 때 지우지 않는다 */
  restore(dirs: readonly string[]): void {
    const before = this.pending()
    const after = before.filter((d) => !dirs.includes(d))
    if (after.length !== before.length) this.save(after)
  }

  /** 앱 시작 때 한 번 — 어떤 프로필도 열기 전에 불러야 한다 */
  purgeOnStart(): void {
    const before = this.pending()
    if (before.length > 0) this.save(before.filter((d) => !this.moveOut(d)))
    this.emptyHold()
  }

  /** 세션 폴더를 보관 폴더로 옮긴다. 이미 없으면 옮긴 것으로 친다 */
  private moveOut(dir: string): boolean {
    const from = join(this.userData, 'Partitions', dir)
    if (!existsSync(from)) return true
    try {
      mkdirSync(join(this.userData, HOLD_DIR), { recursive: true })
      renameSync(from, join(this.userData, HOLD_DIR, `${dir}-${Date.now()}`))
      return true
    } catch (e: unknown) {
      console.warn('프로필 폴더 옮기기 미룸', dir, e instanceof Error ? e.message : String(e))
      return false
    }
  }

  /** 보관 폴더에 있는 것을 휴지통으로. 실패한 것은 남겨 두고 다음에 다시 보낸다 */
  private emptyHold(): void {
    const hold = join(this.userData, HOLD_DIR)
    if (!existsSync(hold)) return
    for (const name of readdirSync(hold)) {
      this.trash(join(hold, name)).catch((e: unknown) =>
        console.warn('프로필 휴지통 이동 실패', name, e instanceof Error ? e.message : String(e))
      )
    }
  }

  private save(dirs: string[]): void {
    writeFileSync(join(this.userData, PENDING_FILE), JSON.stringify(dirs), 'utf8')
  }
}

// 경로 구분자나 '..' 가 섞인 이름으로 Partitions 밖을 건드리지 못하게 한다
function isSafeDirName(v: unknown): v is string {
  return typeof v === 'string' && v !== '' && v !== '.' && v !== '..' && !/[\\/:]/.test(v)
}
