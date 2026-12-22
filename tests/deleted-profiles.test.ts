import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { DeletedProfiles } from '../src/main/browser/deleted-profiles'
import { profileDirsOf } from '../src/shared/profiles'

let root = ''
const trash = vi.fn(async (p: string) => rmSync(p, { recursive: true, force: true }))
const part = (dir: string): string => join(root, 'Partitions', dir)

beforeEach(() => {
  root = mkdtempSync(join(tmpdir(), 'samba-prof-'))
  trash.mockClear()
  for (const d of ['ws1-a', 'ws1-b']) {
    mkdirSync(part(d), { recursive: true })
    writeFileSync(join(part(d), 'Cookies'), d)
  }
})
afterEach(() => rmSync(root, { recursive: true, force: true }))

describe('DeletedProfiles', () => {
  it('고른 프로필 폴더만 휴지통으로 보낸다', () => {
    const d = new DeletedProfiles(root, trash)
    expect(d.remove(['ws1-a'])).toBe(true)
    expect(existsSync(part('ws1-a'))).toBe(false)
    expect(readFileSync(join(part('ws1-b'), 'Cookies'), 'utf8')).toBe('ws1-b')
    expect(trash).toHaveBeenCalledTimes(1)
    expect(d.pending()).toEqual([])
  })

  it('미뤄 둔 프로필은 다음 시작 때 옮긴다', () => {
    writeFileSync(join(root, 'deleted-profiles.json'), JSON.stringify(['ws1-a']))
    const d = new DeletedProfiles(root, trash)
    expect(d.pending()).toEqual(['ws1-a'])
    d.purgeOnStart()
    expect(existsSync(part('ws1-a'))).toBe(false)
    expect(existsSync(part('ws1-b'))).toBe(true)
    expect(d.pending()).toEqual([])
  })

  it('다시 연 프로필은 시작 때 지우지 않는다', () => {
    writeFileSync(join(root, 'deleted-profiles.json'), JSON.stringify(['ws1-a']))
    const d = new DeletedProfiles(root, trash)
    d.restore(['ws1-a'])
    d.purgeOnStart()
    expect(existsSync(part('ws1-a'))).toBe(true)
  })

  it('Partitions 밖을 가리키는 이름과 깨진 파일은 무시한다', () => {
    const d = new DeletedProfiles(root, trash)
    d.remove(['..', '..\\Partitions', '../x', ''])
    expect(existsSync(part('ws1-a'))).toBe(true)
    writeFileSync(join(root, 'deleted-profiles.json'), '{깨짐')
    expect(d.pending()).toEqual([])
    d.purgeOnStart()
    expect(existsSync(part('ws1-a'))).toBe(true)
  })
})

describe('profileDirsOf', () => {
  it('지금 작업공간의 그 프로필 폴더만 찾는다', () => {
    const dirs = ['ws1-a', 'ws2-a', 'ws1-ab', 'ws1-%EA%B0%80']
    expect(profileDirsOf(dirs, 'ws1-', 'a')).toEqual(['ws1-a'])
    expect(profileDirsOf(dirs, 'ws1-', 'A')).toEqual(['ws1-a']) // 폴더 이름은 소문자로 만들어진다
    expect(profileDirsOf(dirs, 'ws1-', '가')).toEqual(['ws1-%EA%B0%80'])
  })
})
