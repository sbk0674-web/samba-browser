// 렉스몬드 주문서(baskets/order_view)에서 결제수단 라디오를 고르고 'N원 결제하기'로 결제창을 연다(실결제 진입). 2026-12-14 실기.
// 안전장치: 시험(dryRun·dry_run 참)은 결제하기 직전에서 멈춘다. 실결제는 expect(옵션 또는 상품명)·amount·tab 이 없으면 누르지 않는다.
//  주문서 품목은 하나여야 하고 옵션(selected)·상품명 낱말이 맞아야 한다(주문서엔 상품번호가 없다). 최종 결제금액이 15만원 미만이거나 amount와 다르면 멈춤, 누르기 직전 재대조
//  '결제수단 다음에도 이용' 저장 칸은 켜지 않는다. 별도 동의 칸 없음(실기)
//  묶음 구매(2026-12-14)는 expect.items 로 여러 품목을 하나씩 대조한다 — items 없이 여러 품목이면 결제하지 않는다
// args: card(네이버페이·카카오페이·토스페이·페이코·삼성페이·렉스몬드페이·신용카드·계좌이체·무통장·휴대폰), profile, dryRun, expect{name,option,selected,product_no,items?}, amount, tab
// 반환 {ok,method,popup_url,dry?,total,order_tab,order_item,pay_button?,note,why?}
const OV = /rexmonde\.com\/baskets\/order_view/
const num = s => parseInt(String(s || '').replace(/[^\d]/g, ''), 10) || 0
const lines = async () => String((await page.get({})).tree).split('PAGE TEXT')[0].split('\n').filter(l => /^\[\d+\]/.test(l))
const idl = l => parseInt(String(l).slice(1))
const card = String(args.card || '')
const R = { ok: false, method: null, popup_url: null }
const fail = (note, x) => ({ ...R, note, ...(x || {}) })
const on = v => v != null && v !== false && !/^(false|0|no|)$/i.test(String(v).trim())
const dry = on(args.dryRun) || on(args.dry_run)
const norm = s => String(s || '').toLowerCase().replace(/품절\s*임박|\[품절\]/g, '').replace(/[\s/·,()_:-]+/g, '')
let e = args.expect
e = typeof e === 'string' ? { name: e } : e && typeof e === 'object' ? e : {}
const opt = String(e.selected || e.option || '').trim()
const words = String(e.name || '').split(/[\s/()[\],·_:-]+/).filter(w => w && !/^\d+$/.test(w) && ((/[가-힣]/.test(w) && w.length >= 2) || w.length >= 4))
const amount = Math.round(Number(args.amount) || 0)
if (!dry && !(opt || words.length)) return fail('no expect', { why: 'need option or name' })
if (!dry && !(amount > 0)) return fail('no amount')
if (!dry && !args.tab) return fail('no tab')
// 결제수단 이름(라디오 글자). 간편결제 이름을 일반 카드보다 먼저 본다
const MAP = [[/네이버|naver/i, '네이버페이'], [/카카오|kakao/i, '카카오페이'], [/토스|toss/i, '토스페이'], [/페이코|payco/i, 'PAYCO'],
  [/삼성\s*페이|samsung\s*pay/i, '삼성페이'], [/렉스몬드/, '렉스몬드페이'], [/계좌이체/, '실시간 계좌이체'], [/무통장/, '무통장입금'],
  [/휴대폰|핸드폰/, '휴대폰 결제'], [/카드|신용|card/i, '신용카드']]
const label = (MAP.find(([re]) => re.test(card)) || [])[1]
if (!label) return fail('unknown pay method: ' + card)

async function formInfo() {
  let tx = ''
  for (let i = 0; i < 25; i++) {
    tx = (String((await page.get({})).tree).split('PAGE TEXT:')[1] || '').replace(/\s+/g, ' ')
    if (!/\(0품목\)/.test(tx) && num((tx.match(/최종 결제금액 ([\d,]+)/) || [])[1])) break
    await sleep(400)
  }
  const items = [...tx.matchAll(/(\[[^\]]+\][^[]*?) 옵션 : (.+?) 수량 : (\d+)개/g)].map(m => ({ name: m[1].trim(), option: m[2].trim(), qty: num(m[3]) }))
  return { items, cnt: num((tx.match(/주문\/결제\((\d+)품목\)/) || [])[1]), total: num((tx.match(/최종 결제금액 ([\d,]+)/) || [])[1]), item: items.map(i => `${i.name} 옵션 ${i.option} 수량 ${i.qty}`).join(' / ') }
}
// 묶음 구매(2026-12-14): expect.items [{name, option, qty}] 를 주면 주문서 품목이 그 목록과 하나씩 정확히 같아야 한다(이름·옵션·수량)
const want = Array.isArray(e.items) ? e.items.filter(x => x && x.name) : []
function mismatch(f) {
  if (want.length) {
    if (f.items.length !== want.length || f.cnt !== want.length) return `bundle items ${f.items.length}/${f.cnt} != ${want.length}`
    const left = f.items.slice()
    for (const w of want) {
      const k = left.findIndex(it => norm(it.name) === norm(w.name) && norm(it.option) === norm(w.option) && it.qty === Number(w.qty))
      if (k < 0) return `bundle item missing: ${w.name} / ${w.option} x ${w.qty}`
      left.splice(k, 1)
    }
    return null
  }
  if (f.items.length !== 1 || f.cnt !== 1) return `order items ${f.items.length}/${f.cnt}`
  const it = f.items[0]
  if (opt && norm(it.option) !== norm(opt) && !norm(it.option).includes(norm(opt))) return `option ${it.option} != ${opt}`
  if (words.length && !words.some(w => norm(it.name).includes(norm(w)))) return `name ${words.slice(0, 4)} not in ${it.name}`
  return null
}
const act = (await tabs.list()).find(t => t.active)
const c = (await tabs.list()).filter(t => OV.test(t.url || '') && (!args.tab || t.id === args.tab))
if (!c.length) return fail('no order tab')
if (!(opt || words.length) && c.length > 1) return fail('order form ambiguous', { why: `${c.length} order tabs, no expect` })
const ok = []
let why = null
for (const x of c) {
  await tabs.switch(x.id)
  await page.waitFor(/최종 결제금액/, 8000)
  const f = await formInfo(), m = mismatch(f)
  if (m) why = m; else ok.push({ id: x.id, ...f })
}
if (ok.length !== 1) return fail(ok.length ? 'order form ambiguous' : 'order form mismatch', { why })
const F = ok[0]
await tabs.switch(F.id)
if (act && OV.test(act.url || '') && act.id !== F.id) return fail('order form mismatch', { why: 'active order tab is not the matched one' })
Object.assign(R, { order_tab: F.id, order_item: F.item, total: F.total })
if (!(F.total > 0)) return fail(`total ${F.total}`)
if (F.total < 150000) return fail('total below 150000')
if (amount > 0 && F.total !== amount) return fail(`total ${F.total} != expected ${amount}`)

// 결제수단 라디오 — 글자가 정확히 같은 것 하나
const radio = async () => (await lines()).find(l => l.includes(`radio "${label}" name=payment_method`))
let rl = await radio()
if (!rl) return fail('pay radio not found: ' + label)
if (!/value="on"/.test(rl)) { await page.click(idl(rl)); for (let i = 0; i < 8 && !/value="on"/.test((rl = await radio()) || ''); i++) await sleep(300) }
if (!/value="on"/.test(rl || '')) return fail('pay radio not selected: ' + label)
R.method = label
const sv = (await lines()).find(l => /name=save_payment_method/.test(l))
if (sv && /value="on"/.test(sv)) { await page.click(idl(sv)); await sleep(300) }

const f2 = await formInfo(), m2 = mismatch(f2)
if (m2) return fail('order form mismatch', { why: 'before pay: ' + m2 })
if (f2.total !== F.total) return fail(`total changed ${F.total} -> ${f2.total}`)
const pb = (await lines()).find(l => /\] link "[\d,]+원 결제하기"/.test(l))
if (!pb) return fail('pay button not found')
if (num((pb.match(/"([\d,]+)원/) || [])[1]) !== f2.total) return fail('pay button amount != total', { why: pb.slice(0, 60) })
if (dry) return { ...R, ok: true, dry: true, dryRun: true, pay_button: idl(pb), note: 'dryRun: 결제하기 전 멈춤' }

// 실결제 — 결제하기를 누르고 새 창(PG) 또는 주소 이동을 기다린다
const before = new Set((await tabs.list()).map(t => t.id))
await page.click(idl(pb))
let popup = null
for (let i = 0; i < 40 && !popup; i++) {
  await sleep(300)
  popup = (await tabs.list()).find(t => !before.has(t.id)) || null
  if (!popup && !OV.test(await page.url())) break
}
if (popup) return { ...R, ok: true, popup_url: popup.url || null, note: null }
const u = String(await page.url())
if (!OV.test(u)) return { ...R, ok: true, popup_url: null, pay_in_tab: true, note: 'pay page in same tab: ' + u.replace(/^https?:\/\//, '').split('?')[0].slice(0, 60) }
return { ...R, ok: false, note: 'no payment popup' }
