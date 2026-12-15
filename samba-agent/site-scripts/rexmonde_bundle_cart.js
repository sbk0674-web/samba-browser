// 렉스몬드 묶음 장바구니(결제 없음, 2026-12-14). mode=cart 쇼핑백 비우고 여러 줄 담아 쇼핑백 탭(basket_tab)까지 · clear 비우기만 · read 주문서 다시 읽기
// 즉시할인·혜택 판정·주문서 가기는 rexmonde_basket_check, 맞춤가는 rexmonde_price_read
// args.lines [{key, sku, size, qty}], profile, tab(read). 옵션 고르기는 rexmonde_product_snapshot 과 같다
const H = 'https://www.rexmonde.com'
const num = s => parseInt(String(s || '').replace(/[^\d]/g, ''), 10) || 0
const tree = async q => String((await page.get(q || {})).tree)
const lines = async q => (await tree(q)).split('PAGE TEXT')[0].split('\n').filter(l => /^\[\d+\]/.test(l))
const txt = async q => ((await tree(q)).split('PAGE TEXT:')[1] || '').replace(/\s+/g, ' ').trim()
const norm = s => String(s || '').toLowerCase().replace(/품절\s*임박|\[품절\]/g, '').replace(/[\s/·,()_:-]+/g, '')
const toks = s => String(s || '').toLowerCase().split(/[\s/·,()_:-]+/).filter(Boolean)
const idl = l => parseInt(String(l).slice(1))
const mode = String(args.mode || 'cart'), L = Array.isArray(args.lines) ? args.lines : []
const open = async u => { const t = (String(await tabs.open({ profile: args.profile, url: u })).match(/tab (\S+)/) || [])[1]; if (t) await tabs.switch(t); return t }
const shut = async t => { if (t) await tabs.close(t) }
const pnoOf = s => (String(s || '').match(/[?&]no=(\d+)/) || [])[1] || (/^\d{4,}$/.test(String(s || '').trim()) ? String(s).trim() : null)
const won = (t, re) => { const m = String(t).match(re); return m ? num(m[1]) : null }
const title = async () => String(await page.title()).replace(/\s*\|\s*렉스몬드\s*$/, '')
async function form() {
  let tx = ''
  for (let i = 0; i < 30; i++) { tx = await txt(); if (!/\(0품목\)/.test(tx) && num((tx.match(/최종 결제금액 ([\d,]+)/) || [])[1])) break; await sleep(400) }
  const items = [...tx.matchAll(/(\[[^\]]+\][^[]*?) 옵션 : (.+?) 수량 : (\d+)개/g)].map(m => ({ name: m[1].trim(), option: m[2].trim(), qty: num(m[3]) }))
  // 결제 요약 칸('배송비 0'·'+4,000' 뒤에 바로 '최종 결제금액')이 우선 — 없을 때만 '무료'·'N원' 표기, 여럿이면 큰 값
  const sum = tx.match(/배송비\s*:?\s*(무료|\+?\s*[\d,]+)\s*(?:원\s*)?최종 결제금액/)
  const ships = (sum ? [sum] : [...tx.matchAll(/배송비\s*:?\s*(무료|\+?\s*[\d,]+\s*원)/g)]).map(m => /무료/.test(m[1]) ? 0 : num(m[1]))
  const methods = (await lines()).map(l => (l.match(/^\[\d+\] radio "([^"]+)" name=payment_method/) || [])[1]).filter(Boolean)
  const disc = [...tx.matchAll(/(?:맞춤가|등급|회원\s*할인|쿠폰).{0,50}/g)].map(m => m[0]).slice(0, 6).join(' | ')
  return { items, cnt: num((tx.match(/주문\/결제\((\d+)품목\)/) || [])[1]), total: num((tx.match(/최종 결제금액 ([\d,]+)/) || [])[1]), ship_fee: ships.length ? Math.max(...ships) : null, ship_fees: ships, discount_text: disc, methods }
}
if (mode === 'read') {
  if (args.tab) await tabs.switch(args.tab)
  if (!/order_view/.test(await page.url())) return { ok: false, error: 'not_order_form' }
  return { ok: true, mode, order_tab: args.tab || null, ...(await form()) }
}
// 지난번에 남긴 주문서·쇼핑백 탭은 닫고 시작한다 — 쇼핑백 탭(basket_tab)은 부른 쪽이 쓰라고 남기는데,
// 실패·시험 호출이 닫지 않아 2026-12-15 쇼핑백 탭 19개가 쌓였다(사장님 "탭 왜 이렇게 많이 써?")
for (const x of await tabs.list()) if (/order_view|baskets\/basket_view/.test(x.url)) await tabs.close(x.id)
// cart 1) 쇼핑백 비우기(남은 줄이 묶음 주문서에 섞이지 않게)
const W = /쇼핑백\(\d+품목\)|담긴 상품이 없/
let bt = null
const basket = async () => { await shut(bt); bt = await open(`${H}/baskets/basket_view`); await page.waitFor(W, 10000) }
await basket()
let cleared = 0
for (let k = 0; k < 40; k++) {
  const m = (await tree()).match(/name=BasketPrdQty\[(\d+)\]/)
  if (!m) break
  const del = (await lines({ selector: '#Prd' + m[1], interactive: true })).find(l => /\] link "삭제"/.test(l))
  if (!del) return { ok: false, error: 'basket_not_empty', note: '삭제 버튼 없음' }
  await page.click(idl(del)); cleared++
  await sleep(1500); await page.waitFor(W, 8000)
}
if (/name=BasketPrdQty\[/.test(await tree())) return { ok: false, error: 'basket_not_empty' }
if (mode === 'clear') return { ok: true, mode, cleared, basket_tab: bt }
// 2) 줄마다 옵션·수량을 골라 담는다
const res = []
for (const ln of L) {
  const R = { key: ln.key, ok: false }
  res.push(R)
  const pno = pnoOf(ln.sku), want = String(ln.size || '').trim(), qty = Math.max(1, parseInt(ln.qty) || 1)
  R.qty = qty
  if (!pno) { R.why = 'no_product'; continue }
  const tid = await open(`${H}/products/view?no=${pno}`)
  await page.waitFor(/즉시구매|품절/, 10000)
  R.name = await title()
  if (!/LOGOUT/.test(await tree())) return { ok: false, error: 'login_required', lines: res }
  const rows = []
  for (let i = 1; i <= 60; i++) {
    const c = []
    for (let j = 1; j <= 4; j++) c.push(await txt({ selector: `#ProductOPTList tbody tr:nth-child(${i}) td:nth-child(${j})` }))
    if (!c.some(Boolean)) break
    if (/구매가능한/.test(c.join(''))) continue
    const tag = c[1].replace(/품절\s*임박/g, '').trim()
    rows.push({ color: c[0], tag, real: (c[2].match(/^[\d.]+/) || [''])[0], label: (c[0] ? c[0] + '-' : '') + tag, raw: c, sold: /품절(?!\s*임박)/.test(c[1] + c[3]) })
  }
  let pick = null
  if (want) {
    const w = norm(want), wt = toks(want)
    for (const f of [r => norm(r.label) === w, r => norm(r.tag) === w, r => r.real === w,
      r => { const s = new Set([...toks(r.color), ...toks(r.tag), norm(r.tag), r.real]); return wt.length && wt.every(x => s.has(x)) }]) {
      const all = rows.filter(f)
      if (!all.length) continue
      const ok = all.filter(r => !r.sold)
      if (ok.length === 1) pick = ok[0]; else R.why = (ok.length ? 'option ambiguous: ' : 'sold out: ') + want
      break
    }
  } else if (rows.filter(r => !r.sold).length === 1) pick = rows.find(r => !r.sold)
  if (!pick) { R.why = R.why || (rows.length ? 'option not found: ' + want : 'no options'); await shut(tid); continue }
  R.label = pick.label
  const SQ = { selector: '#sel_product_container' }, SEL = { ...SQ, interactive: true }
  const st = async () => { const s = await txt(SQ); return { n: (await lines(SEL)).filter(l => /=Count/.test(l)).length, ok: norm(s).includes(norm(pick.label)) && !/선택하세요/.test(s) } }
  const col = pick.raw[2] ? 2 : 0, mi = rows.filter(r => r.raw[col] === pick.raw[col]).indexOf(pick)
  const row = async () => { for (let n = 0, k = 0, id; (id = await page.idOfExact(pick.raw[col], n)) >= 0; n++) if ((await page.ancestorsOf(id)).includes('ProductOPTList') && k++ === mi) return id; return -1 }
  let s0 = await st()
  if (!s0.n) {
    let id = await row(), op = await page.idOf('사이즈를 선택하세요', 0)
    if (id < 0) await page.scroll('down', op)
    for (let t = 0; id < 0 && t < 3; t++) { await page.clickNative(op); for (let i = 0; i < 5 && (id = await row()) < 0; i++) await sleep(400) }
    if (id >= 0) { await page.click(id); for (let i = 0; i < 10 && !(await st()).n; i++) await sleep(300) }
    s0 = await st()
  }
  if (!(s0.n === 1 && s0.ok)) { R.why = 'option not selected'; await shut(tid); continue }
  for (let i = 1; i < qty; i++) { const up = (await lines(SEL)).find(l => /name=upEA/.test(l)); if (!up) break; await page.click(idl(up)); await sleep(400) }
  if (num(((await lines(SEL)).find(l => /name=Count/.test(l)) || '').split('value=')[1]) !== qty) { R.why = 'qty'; await shut(tid); continue }
  // 담기 버튼(name 에 Basket·Cart) → 버튼 글자 → 즉시구매(즉시구매도 쇼핑백에 담긴다)
  const all = await lines()
  const b = all.find(l => /name=\w*(Basket|Cart)\w*/i.test(l) && !/BuyAway/.test(l)) || all.find(l => /\] button "[^"]*(쇼핑백|장바구니)[^"]*"/.test(l)) || all.find(l => /name=BuyAway/.test(l))
  if (!b) { R.why = 'no cart button'; await shut(tid); continue }
  R.via = /BuyAway/.test(b) ? 'buy' : 'cart'
  await page.click(idl(b)); await sleep(2000)
  R.ok = true
  await shut(tid)
}
// 3) 쇼핑백을 다시 열어 둔다(혜택 판정·주문서는 rexmonde_basket_check)
await basket()
const inBag = [...(await tree()).matchAll(/name=BasketPrdQty\[(\d+)\]/g)].length
// 담긴 줄 수가 요청과 다르면 실패(구매 한도로 안 담겨도 줄은 ok 로 남는다)
return { ok: inBag === L.length, error: inBag === L.length ? undefined : 'basket_count', mode, lines: res, in_basket: inBag, cleared, basket_tab: bt }
