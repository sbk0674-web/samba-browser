// 플레이북 'PC 제한'(deviceOnly) — 다른 PC 에서는 절차 대신 안내만, 저장·되읽기에서 값이 살아남는다
import { describe, expect, it } from 'vitest'
import { localizePlaybooks, playbookSchema, type PlaybookDto } from '../src/shared/playbook'
import { PlaybookStore } from '../src/main/playbooks/store'

const base: PlaybookDto = {
  id: 'p1',
  name: '취반품 수거 처리',
  triggers: ['취반품'],
  instructions: '1. 삼바에서 가져오기\n6. 휴대폰 문자에서 반송장',
  enabled: true,
  updatedAt: 1
}
const HUB = { id: 'dev-hub', name: 'PLAYAUTO-HUB' }

describe('localizePlaybooks', () => {
  it('keeps the steps on the allowed PC', () => {
    const [p] = localizePlaybooks([{ ...base, deviceOnly: HUB }], 'dev-hub')
    expect(p.instructions).toBe(base.instructions)
  })

  it('replaces the steps with a notice on another PC', () => {
    const [p] = localizePlaybooks([{ ...base, deviceOnly: HUB }], 'dev-other')
    expect(p.instructions).not.toContain('휴대폰 문자')
    expect(p.instructions).toContain('PLAYAUTO-HUB PC 에서만')
    expect(p.triggers).toEqual(base.triggers)
  })

  it('leaves playbooks without a limit alone', () => {
    const [p] = localizePlaybooks([base], 'dev-other')
    expect(p).toBe(base)
  })
})

describe('deviceOnly storage', () => {
  it('survives the schema and a broken value only drops the limit', () => {
    expect(playbookSchema.parse({ ...base, deviceOnly: HUB }).deviceOnly).toEqual(HUB)
    const broken = playbookSchema.parse({ ...base, deviceOnly: { id: '' } })
    expect(broken.deviceOnly).toBeUndefined()
    expect(broken.name).toBe(base.name)
  })

  it('put sets, keeps and clears the limit', () => {
    let saved: { playbooks: PlaybookDto[] } = { playbooks: [base] }
    const store = new PlaybookStore(
      {
        get: () => saved as never,
        set: (patch: { playbooks: PlaybookDto[] }) => {
          saved = { ...saved, ...patch }
          return saved as never
        }
      } as never,
      () => 2,
      () => 'new'
    )
    const input = { id: 'p1', name: base.name, triggers: base.triggers, instructions: base.instructions, enabled: true }
    expect(store.put({ ...input, deviceOnly: HUB })?.deviceOnly).toEqual(HUB)
    expect(store.put(input)?.deviceOnly).toEqual(HUB)
    expect(store.put({ ...input, deviceOnly: null })?.deviceOnly).toBeUndefined()
  })
})
