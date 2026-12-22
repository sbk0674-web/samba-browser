// 탭 프로필(계정별 세션) 이름 규칙과 목록 만들기 — 메인(목록 조회)과 렌더러(새 프로필 이름 검사)가 같이 쓴다.
// 프로필은 세션 파티션 이름의 뒷부분이다(`persist:ws1-<프로필>` → userData/Partitions/ws1-<프로필>).

export const DEFAULT_PROFILE_NAME = 'default'
export const MAX_PROFILE_NAME = 40

// 하네스·앱이 내부용으로 만드는 프로필 — 사용자 목록에는 보이지 않는다
const INTERNAL_PROFILE = /^(__.*__|guest-\d+)$/

/** 새 프로필 이름으로 쓸 수 있는가 — 영문·숫자·한글과 . _ @ - 만, 폴더 이름이 되므로 다른 기호는 받지 않는다 */
export function isValidProfileName(name: string): boolean {
  const n = name.trim()
  if (!n || n.length > MAX_PROFILE_NAME) return false
  if (n === DEFAULT_PROFILE_NAME || INTERNAL_PROFILE.test(n)) return false
  return /^[0-9A-Za-z가-힣][0-9A-Za-z가-힣._@-]*$/.test(n)
}

// 한글 같은 글자는 폴더 이름에 퍼센트 인코딩으로 들어간다(`새프로필` → `%EC%83%88…`) — 풀어서 탭의 이름과 맞춘다
function decodeDirName(name: string): string {
  try {
    return decodeURIComponent(name)
  } catch {
    return name
  }
}

/** 같은 세션 폴더를 쓰는 이름인가 — 크로미움이 폴더 이름을 소문자로 만들어 'Abc' 와 'abc' 는 같은 프로필이다 */
export function sameProfile(a: string, b: string): boolean {
  return a.toLowerCase() === b.toLowerCase()
}

/** 이 작업공간에서 그 프로필이 쓰는 세션 폴더 이름들(보통 하나) */
export function profileDirsOf(
  partitionDirs: readonly string[],
  dirPrefix: string,
  profile: string
): string[] {
  return partitionDirs.filter(
    (d) => d.startsWith(dirPrefix) && sameProfile(decodeDirName(d.slice(dirPrefix.length)), profile)
  )
}

/** 프로필 지우기 결과 — deleted: 지움, pending: 목록에서 뺐고 폴더는 다음 시작 때, busy: 자동화가 쓰는 중이라 안 지움 */
export type ProfileDeleteResult = 'deleted' | 'pending' | 'busy'

/**
 * 파티션 폴더 이름과 열린 탭의 프로필에서 사용자에게 보여 줄 프로필 목록을 만든다.
 * - dirPrefix: 지금 작업공간의 폴더 접두사(`ws1-`). 다른 작업공간·E2E 폴더는 뺀다
 * - 기본 프로필과 내부용(임시 guest·탐지용)은 뺀다. 이름순(대소문자 무시)
 */
export function profileNames(
  partitionDirs: readonly string[],
  dirPrefix: string,
  openProfiles: readonly string[] = []
): string[] {
  const names = new Map<string, string>()
  for (const dir of partitionDirs) {
    if (dirPrefix && !dir.startsWith(dirPrefix)) continue
    const name = decodeDirName(dir.slice(dirPrefix.length))
    names.set(name.toLowerCase(), name)
  }
  // 열린 탭의 이름이 사람이 지은 원래 대소문자다 — 소문자 폴더 이름과 두 줄로 나오지 않게 하나로 합친다
  for (const p of openProfiles) names.set(p.toLowerCase(), p)
  return [...names.values()]
    .filter((n) => n && n !== DEFAULT_PROFILE_NAME && !INTERNAL_PROFILE.test(n))
    .sort((a, b) => a.localeCompare(b, undefined, { sensitivity: 'base' }))
}
