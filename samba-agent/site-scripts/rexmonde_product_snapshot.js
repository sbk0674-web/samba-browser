// 렉스몬드 스냅샷(결제 없음, 2026-12-14 실기). 번호 sku 는 view?no= 로 연다
// 즉시구매는 쇼핑백에도 담김 — 같은 상품이 남아 '수량 초과'면 그 줄만 지우고 1회 재시도
const H = 'https://www.rexmonde.com'
const num = s => parseInt(String(s || '').replace(/[^\d]/g, ''), 10) || 0
const tree = async q => String((await page.get(q || {})).tree)
const lines = async q => (await tree(q)).split('PAGE TEXT')[0].split('\n').filter(l => /^\[\d+\]/.test(l))
const txt = async q => ((await tree(q)).split('PAGE TEXT:')[1] || '').replace(/\s+/g, ' ').trim()
const norm = s => String(s || '').toLowerCase().replace(/품절\s*임박|\[품절\]/g, '').replace(/[\s/·,()_:-]+/g, '')
const toks = s => String(s || '').toLowerCase().split(/[\s/·,()_:-]+/).filter(Boolean)
const idl = l => parseInt(String(l).slice(1))
const sku = String(args.sku || '').trim(), want = String(args.size || '').trim()
const qty = Math.max(1, parseInt(args.qty) || 1)
for (const x of await tabs.list()) if (/order_view/.test(x.url)) await tabs.close(x.id)
const open = async u => { const t = (String(await tabs.open({ profile: args.profile, url: u })).match(/tab (\S+)/) || [])[1]; if (t) await tabs.switch(t); return t }
let pno = (sku.match(/[?&]no=(\d+)/) || [])[1] || (/^\d{4,}$/.test(sku) ? sku : null)
if (!pno && !/^http/.test(sku)) return { error: 'no_product' }
const tid = await open(pno ? `${H}/products/view?no=${pno}` : sku)
await page.waitFor(/즉시구매|품절/, 10000)
const product_url = await page.url()
pno = pno || (product_url.match(/no=(\d+)/) || [])[1]
const product_name = String(await page.title()).replace(/\s*\|\s*렉스몬드\s*$/, '')
const base = { already_ordered: null, methods: [], product_url, product_no: pno, product_name, product_tab: tid }
if (!/LOGOUT/.test(await tree())) return { ...base, options: [], error: 'login_required' }
// 옵션표 칸: 색상·택사이즈·실측·가격
const rows = []
for (let i = 1; i <= 60; i++) {
  const c = []
  for (let j = 1; j <= 4; j++) c.push(await txt({ selector: `#ProductOPTList tbody tr:nth-child(${i}) td:nth-child(${j})` }))
  if (!c.some(Boolean)) break
  if (/구매가능한/.test(c.join(''))) continue
  const tag = c[1].replace(/품절\s*임박/g, '').trim()
  rows.push({ color: c[0], tag, real: (c[2].match(/^[\d.]+/) || [''])[0], label: (c[0] ? c[0] + '-' : '') + tag, raw: c, sold: /품절(?!\s*임박)/.test(c[1] + c[3]) })
}
const options = rows.map(r => r.sold ? r.label + ' [품절]' : r.label)
const skip = (note, x) => ({ ...base, options, note, ...(x || {}) })
if (!rows.length) return skip('옵션 없음', /즉시구매/.test(await txt()) ? {} : { sold_out: true, error: 'sold_out' })
// 매칭: 전체 > 택사이즈 > 실측 숫자 > 낱말 모두. 품절 제외
let pick = null, why = null
if (want) {
  const w = norm(want), wt = toks(want)
  for (const f of [r => norm(r.label) === w, r => norm(r.tag) === w, r => r.real === w,
    r => { const s = new Set([...toks(r.color), ...toks(r.tag), norm(r.tag), r.real]); return wt.length && wt.every(x => s.has(x)) }]) {
    const all = rows.filter(f)
    if (!all.length) continue
    const ok = all.filter(r => !r.sold)
    if (ok.length === 1) pick = ok[0]
    else why = (ok.length ? 'option ambiguous: ' : 'size not available(품절): ') + want
    break
  }
  if (!pick && !why) why = `size not available: ${want}`
} else if (rows.filter(r => !r.sold).length === 1) pick = rows.find(r => !r.sold)
else why = 'option ambiguous: size 없음'
if (!pick) return skip(why)
const SQ = { selector: '#sel_product_container' }, SEL = { ...SQ, interactive: true }
const selState = async () => { const st = await txt(SQ); return { n: (await lines(SEL)).filter(l => /=Count/.test(l)).length, ok: norm(st).includes(norm(pick.label)) && !/선택하세요/.test(st) } }
const col = pick.raw[2] ? 2 : 0, m = rows.filter(r => r.raw[col] === pick.raw[col]).indexOf(pick)
const row = async () => { for (let n = 0, k = 0, id; (id = await page.idOfExact(pick.raw[col], n)) >= 0; n++) if ((await page.ancestorsOf(id)).includes('ProductOPTList') && k++ === m) return id; return -1 }
// 실측(없으면 색상) 칸 글자로 클릭. 표가 닫혀 있으면 열기 칸 진짜 클릭(첫 클릭 안 먹기도)
const clickRow = async () => {
  let id = await row(), op = await page.idOf('사이즈를 선택하세요', 0)
  if (id < 0) await page.scroll('down', op)
  for (let t = 0; id < 0 && t < 3; t++) { await page.clickNative(op); for (let i = 0; i < 5 && (id = await row()) < 0; i++) await sleep(400) }
  if (id < 0) return false
  await page.click(id)
  for (let i = 0; i < 10 && !(await selState()).n; i++) await sleep(300)
  return true
}
let ss = await selState()
if (ss.n > 1 || (ss.n === 1 && !ss.ok)) return skip('다른 옵션 골라짐', { error: 'preselected' })
if (!ss.n) { if (!(await clickRow())) return skip('옵션 행 없음', { error: 'no_row' }); ss = await selState() }
if (!(ss.n === 1 && ss.ok)) return skip('옵션 선택 안 됨', { error: 'not_selected' })
for (let i = 1; i < qty; i++) { const up = (await lines(SEL)).find(l => /name=upEA/.test(l)); if (!up) break; await page.click(idl(up)); await sleep(400) }
if (num(((await lines(SEL)).find(l => /name=Count/.test(l)) || '').split('value=')[1]) !== qty) return skip('수량 실패', { error: 'qty' })
const buy = async () => {
  const b = (await lines()).find(l => /name=BuyAway/.test(l))
  if (!b) return 'none'
  await page.click(idl(b))
  return (await page.waitFor(/주문\/결제\(/, 7000)) ? 'ok' : 'stay'
}
const notes = []
const r1 = await buy()
if (r1 === 'none') return skip('즉시구매 없음', { error: 'no_checkout' })
if (r1 === 'stay') {
  // 쇼핑백에서 이 상품 줄만 삭제
  const bt = await open(`${H}/baskets/basket_view`)
  let removed = 0
  const W = /쇼핑백\(\d+품목\)|담긴 상품이 없/
  await page.waitFor(W, 10000)
  for (let k = 0; k < 5; k++) {
    let hit = null
    for (const m of (await tree()).matchAll(/name=BasketPrdQty\[(\d+)\]/g)) {
      const rl = await lines({ selector: '#Prd' + m[1], interactive: true })
      if (rl.some(l => l.includes(`link "${product_name}"`)) && (hit = rl.find(l => /\] link "삭제"/.test(l)))) break
    }
    if (!hit) break
    await page.click(idl(hit)); removed++
    await sleep(1500); await page.waitFor(W, 8000)
  }
  await tabs.close(bt)
  await tabs.switch(tid)
  if (!removed) return skip('주문서 안 열림', { error: 'no_checkout' })
  notes.push(`쇼핑백 ${removed}줄 삭제·재시도`)
  if (!(await selState()).ok) await clickRow()
  if ((await buy()) !== 'ok') return skip('재시도 실패', { error: 'no_checkout' })
}
let tx = ''
for (let i = 0; i < 30; i++) {
  tx = await txt()
  if (!/\(0품목\)/.test(tx) && num((tx.match(/최종 결제금액 ([\d,]+)/) || [])[1])) break
  await sleep(400)
}
const items = [...tx.matchAll(/(\[[^\]]+\][^[]*?) 옵션 : (.+?) 수량 : (\d+)개/g)].map(m => ({ name: m[1].trim(), option: m[2].trim(), qty: num(m[3]) }))
const it = items[0], selected = it ? it.option : null
const bad = items.length !== 1 || !/주문\/결제\(1품목\)/.test(tx) ? `items ${items.length}` : norm(it.name) !== norm(product_name) ? 'name' : norm(selected) !== norm(pick.label) ? `option ${selected}` : it.qty !== qty ? `qty ${it.qty}` : null
if (bad) return { ...skip('주문서 불일치: ' + bad), selected, order_tab: tid, product_tab: null, error: 'order_form_mismatch' }
const cost = num((tx.match(/최종 결제금액 ([\d,]+)/) || [])[1]) || null
const methods = (await lines()).map(l => (l.match(/^\[\d+\] radio "([^"]+)" name=payment_method/) || [])[1]).filter(Boolean)
// 중복: 주문내역 같은 상품 3일 안·취소 아님 → true(행 형식 미실측)
let already_ordered = null
const ot = await open(`${H}/mypage/order_list`)
if (await page.waitFor(/주문 내역|내역이 없/, 10000)) {
  const lt = await txt()
  already_ordered = false
  for (let k = lt.indexOf(product_name); k >= 0; k = lt.indexOf(product_name, k + 1)) {
    const a = Math.max(0, k - 400), d = [...lt.slice(a, k).matchAll(/(20\d\d)\D(\d\d)\D(\d\d)/g)].pop()
    if (!d) { already_ordered = null; continue }
    if (Date.now() - new Date(d[1], d[2] - 1, d[3]) < 3 * 864e5 && !/취소|환불/.test(lt.slice(a, k + 300))) { already_ordered = true; break }
  }
} else notes.push('주문내역 못 읽음')
if (ot) await tabs.close(ot)
await tabs.switch(tid)
return { ...base, product_tab: null, options, selected, cost, qty, pay_amount: cost, coupons: {}, methods, order_tab: tid, order_item: `${it.name} 옵션 ${it.option} 수량 ${it.qty} (${pno})`, already_ordered, note: notes.join(' / ') || null }
