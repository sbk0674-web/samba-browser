import { existsSync, readFileSync, writeFileSync, renameSync, unlinkSync } from 'node:fs'
import { writeFile, rename, unlink } from 'node:fs/promises'
import { randomUUID } from 'node:crypto'
import initSqlJs, { type Database as SqlJsDatabase } from 'sql.js'
import { drizzle, type SQLJsDatabase as DrizzleSqlJsDatabase } from 'drizzle-orm/sql-js'
import * as schema from './schema'
import { runMigrations } from './migrate'
import { migrateVaultV2 } from './migrate-vault-v2'

export interface Db {
  drizzle: DrizzleSqlJsDatabase<typeof schema>
  // 디바운스 없이 즉시 저장(파일 없으면 아무것도 하지 않음)
  save: () => void
  // 300ms 뒤 저장을 예약. 그 사이 또 호출되면 타이머를 미룬다(여러 쓰기를 한 번의 저장으로 묶음)
  scheduleSave: () => void
  close: () => void
  // close() 가 이미 실행됐는지. 종료 순서가 겹칠 때(예: before-quit 과 창 close 이벤트 모두)
  // 닫힌 sql.js 핸들에 쿼리를 날려 죽는 것을 막기 위해 호출부가 이걸로 먼저 확인한다
  readonly isClosed: boolean
}

const SAVE_DEBOUNCE_MS = 300
// rename 실패 재시도 횟수·기본 간격(1초·2초·3초·4초·5초)
const SAVE_MAX_RETRIES = 5
const SAVE_RETRY_BASE_MS = 1000

// sql.js 는 wasm 을 별도로 로드해야 한다. dev/빌드(externalized deps) 어느 쪽이든
// node_modules 안의 실제 wasm 파일 경로를 그대로 알려주면 동작하므로 require.resolve 를 쓴다
function locateWasm(file: string): string {
  return require.resolve(`sql.js/dist/${file}`)
}

// filePath 가 ':memory:' 면 파일을 전혀 건드리지 않는 메모리 DB 를 연다
export async function openDatabase(filePath: string): Promise<Db> {
  const isMemory = filePath === ':memory:'
  const SQL = await initSqlJs({ locateFile: locateWasm })

  const fileExisted = !isMemory && existsSync(filePath)
  const raw: SqlJsDatabase = fileExisted
    ? new SQL.Database(readFileSync(filePath))
    : new SQL.Database()

  runMigrations(raw)
  // 금고 v1 → v2 데이터 변환(1회). 실패해도 앱은 계속 뜬다(기능 저하, 크래시 금지)
  const vaultV2 = migrateVaultV2(raw)
  if (!vaultV2.ok) console.error('금고 v2 마이그레이션 실패', vaultV2.error)

  const db = drizzle(raw, { schema })

  // close() 가 raw.close() 직후 true 로 바뀐다. save 계열은 이후 즉시 no-op 이 된다
  let closed = false

  // 동기 저장(save)을 할 때마다 1 씩 오른다. 뒤에서 쓰던 예약 저장은 이 값이 바뀌었으면 자기 파일을 버린다
  // (더 새 내용을 동기 저장이 이미 써 뒀는데 옛 내용으로 덮어쓰지 않게)
  let saveGen = 0

  // sql.js export() → 임시 파일 → rename 으로 원자적으로 저장한다(쓰다 만 파일이 남지 않도록)
  const save = (): void => {
    if (isMemory || closed) return
    saveGen += 1
    const tmpPath = `${filePath}.${randomUUID()}.tmp`
    const data = raw.export()
    writeFileSync(tmpPath, Buffer.from(data))
    try {
      renameSync(tmpPath, filePath)
    } catch (e: unknown) {
      // rename 실패 시 임시 파일이 남지 않게 정리
      try {
        unlinkSync(tmpPath)
      } catch {
        // 정리 실패는 무시 — 원래 에러를 그대로 던진다
      }
      throw e
    }
  }

  // 타이머에서 도는 저장은 예외를 던지면 메인 프로세스 Uncaught 로 앱이 죽는다.
  // Windows 에서는 백신·다른 프로세스가 data.db 를 잠깐 잡고 있으면 rename 이 EPERM 으로
  // 실패하므로, 실패하면 간격을 늘려 가며 다시 시도하고 끝내 안 되면 기록만 남긴다
  //
  // 예약 저장은 파일 쓰기를 뒤에서(비동기) 한다. 내용 꺼내기(export)는 메모리 복사라 빠르지만(130MB 약 20ms),
  // 디스크가 바쁘면 130MB 쓰기가 30초 넘게 걸린다 — 동기로 쓰면 그동안 앱 본체(브릿지·탭 제어 전부)가 멈췄다
  // (실기 2026-12-20: 저장 한 번 31~39초, 하네스 run_script 75초 시간초과 반복 → 주문 1건 10분)
  let saveTimer: ReturnType<typeof setTimeout> | undefined
  let retries = 0
  let inFlight: Promise<void> | undefined
  let againAfter = false

  const saveInBackground = async (): Promise<void> => {
    const gen = saveGen
    const tmpPath = `${filePath}.${randomUUID()}.tmp`
    const data = raw.export()
    await writeFile(tmpPath, Buffer.from(data))
    // 쓰는 사이 닫혔거나 동기 저장이 더 새 내용을 썼으면 이 파일은 버린다
    if (closed || gen !== saveGen) {
      await unlink(tmpPath).catch(() => undefined)
      return
    }
    try {
      await rename(tmpPath, filePath)
    } catch (e: unknown) {
      await unlink(tmpPath).catch(() => undefined)
      throw e
    }
  }

  const scheduleSave = (delay = SAVE_DEBOUNCE_MS): void => {
    if (isMemory || closed) return
    if (saveTimer) clearTimeout(saveTimer)
    saveTimer = setTimeout(() => {
      saveTimer = undefined
      if (closed) return
      // 이미 쓰는 중이면 끝난 뒤 한 번 더 쓴다(그 사이 바뀐 내용까지 담기게) — 동시에 두 번 쓰지 않는다
      if (inFlight) {
        againAfter = true
        return
      }
      inFlight = saveInBackground()
        .then(
          () => {
            retries = 0
          },
          (e: unknown) => {
            retries += 1
            if (retries <= SAVE_MAX_RETRIES) {
              scheduleSave(SAVE_RETRY_BASE_MS * retries)
            } else {
              retries = 0
              console.error('DB 저장 실패(재시도 소진)', e)
            }
          }
        )
        .finally(() => {
          inFlight = undefined
          if (againAfter) {
            againAfter = false
            scheduleSave()
          }
        })
    }, delay)
  }

  // 두 번 호출돼도 안전하다(예: before-quit 과 창 closed 이벤트 양쪽에서 종료 정리가 겹치는 경우)
  const close = (): void => {
    if (closed) return
    // 예약됐거나 뒤에서 쓰는 중인 저장이 있으면 지금 내용을 동기로 확실히 써 둔다
    // (뒤에서 쓰던 저장은 saveGen 이 바뀌어 자기 파일을 버린다)
    if (saveTimer || inFlight || againAfter) {
      if (saveTimer) clearTimeout(saveTimer)
      saveTimer = undefined
      againAfter = false
      save()
    }
    raw.close()
    closed = true
  }

  // 새로 만든 파일 DB 는 마이그레이션 직후 바로 디스크에 써 둔다(첫 쓰기 전까지 파일이 없으면 혼란스러움)
  if (!isMemory && !fileExisted) save()

  return {
    drizzle: db,
    save,
    scheduleSave,
    close,
    get isClosed() {
      return closed
    }
  }
}
