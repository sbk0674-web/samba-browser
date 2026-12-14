// 렉스몬드 배송지(2026-12-14 실기): 주문서(baskets/order_view)에서 '신규 배송지' → 받는 분 이름 →
// '우편번호 찾기' 팝업(zip_code_search)에서 도로명+건물번호 검색·선택 → 상세주소 → 확인(팝업 닫힘) → 주문서 값 다시 읽기
// 전화는 넣지 않는다(하네스가 phone_field_id 로 넣는다). 기본 배송지·주소록 저장 칸은 건드리지 않는다. 저장/결제 없음
const tree = async q => String((await page.get(q || {})).tree)
const lines = async q => (await tree(q)).split('PAGE TEXT')[0].split('\n').filter(l => /^\[\d+\]/.test(l))
const idl = l => parseInt(String(l).slice(1))
const val = l => ((l || '').match(/value="([^"]*)"/) || [])[1] || ''
const fail = (note, x) => ({ ok: false, note, ...(x || {}) })
const name = String(args.name || '').trim(), addr = String(args.address || '').trim()
let det = String(args.address_detail || '').trim()
const zipWant = String(args.postal_code || args.zip || '').replace(/\D/g, '')
if (!name || !addr) return fail('name/address missing')
// 검색어 = 도로명+건물번호만(시·구까지 넣으면 결과 0건, 실기), 나머지는 상세주소
const full = det.startsWith(addr) ? det : addr
const cut = full.match(/^(.*?(?:로|길)\s*\d+(?:-\d+)?)(?![\d-])[,\s]*(.*)$/)
const query = cut ? cut[1] : addr, kw = (query.match(/(\S+(?:로|길))\s*(\d+(?:-\d+)?)$/) || []).slice(1).join(' ') || query
if (!det || det.startsWith(addr)) det = cut ? cut[2].trim() : ''
const cand = (await tabs.list()).filter(t => /baskets\/order_view/.test(t.url) && (!args.tab || t.id === args.tab))
if (cand.length !== 1) return fail(cand.length ? `order form ambiguous: ${cand.length} tabs` : 'no order tab')
const tab = cand[0].id
const pops = async () => (await tabs.list()).filter(t => t.id !== tab && /zip_code_search|detail_addr/.test(t.url))
for (const t of await pops()) await tabs.close(t.id)
await tabs.switch(tab)
const field = async n => (await lines()).find(l => new RegExp(`name=${n}( |$)`).test(l))
// 신규 배송지 라디오
let nb = (await lines()).find(l => /radio "신규 배송지" name=my_address/.test(l))
if (!nb) return fail('신규 배송지 칸 없음', { order_tab: tab })
if (!/value="on"/.test(nb)) { await page.click(idl(nb)); await sleep(800) }
nb = (await lines()).find(l => /radio "신규 배송지" name=my_address/.test(l))
if (!/value="on"/.test(nb || '')) return fail('신규 배송지 선택 안 됨', { order_tab: tab })
const sb = await field('same_billing')
if (sb && /value="on"/.test(sb)) await page.click(idl(sb))
const nl = await field('recv_name')
if (!nl) return fail('받는 분 칸 없음', { order_tab: tab })
await page.type(idl(nl), name, false)
// 우편번호 팝업
const zl = (await lines()).find(l => /link "우편번호 찾기"/.test(l))
if (!zl) return fail('우편번호 찾기 없음', { order_tab: tab })
const old = new Set((await tabs.list()).map(t => t.id))
await page.click(idl(zl))
let pop = null
for (let i = 0; i < 20 && !pop; i++) { await sleep(300); pop = (await tabs.list()).find(t => !old.has(t.id)) }
if (!pop) return fail('우편번호 팝업 안 뜸', { order_tab: tab })
let why = null, road = ''
try {
  await tabs.switch(pop.id)
  await page.waitFor(/searchKeyword/, 6000)
  const q = (await lines()).find(l => /name=searchKeyword/.test(l))
  if (!q) throw new Error('검색칸 없음')
  await page.type(idl(q), kw, true)
  // 결과 = detail_addr 링크. 낱말(도로명·번호)이 모두 단어 단위로 맞는 것, 우편번호 주면 그것 우선
  const toks = kw.split(/\s+/).filter(w => /\d|(로|길)$/.test(w))
  const has = (l, w) => l.split(/[\s"(),]+/).includes(w)
  let hit = null
  for (let i = 0; i < 20 && !hit; i++) {
    await sleep(400)
    const rs = (await lines()).filter(l => /\] link /.test(l) && /detail_addr/.test(l) && toks.length && toks.every(w => has(l, w)))
    hit = rs.find(l => zipWant && l.includes(zipWant)) || rs[0]
  }
  if (!hit) throw new Error('주소 검색 결과 없음')
  await page.click(idl(hit))
  let dl = null
  for (let i = 0; i < 20 && !dl; i++) { await sleep(300); dl = (await lines()).find(l => /name=AddressDetail/.test(l)) }
  if (!dl) throw new Error('상세주소 칸 없음')
  road = val((await lines()).find(l => /textbox/.test(l) && !/AddressDetail|searchKeyword/.test(l) && /(로|길)\s*\d/.test(val(l))))
  if (det) await page.type(idl(dl), det, false)
  const ok = (await lines()).find(l => /^\[\d+\] link( "[^"]*")?$/.test(l) || /\] link "(확인|입력|주소 입력|등록)/.test(l))
  if (!ok) throw new Error('확인 버튼 없음')
  await page.click(idl(ok))
  const open = async () => (await tabs.list()).some(t => t.id === pop.id)
  for (let i = 0; i < 15 && (await open()); i++) await sleep(300)
  if (await open()) throw new Error('팝업이 안 닫힘')
} catch (e) { why = String(e && e.message || e).slice(0, 80) }
for (const t of await pops()) await tabs.close(t.id)
if (pop && (await tabs.list()).some(t => t.id === pop.id)) await tabs.close(pop.id)
await tabs.switch(tab)
if (why) return fail('우편번호 팝업: ' + why, { order_tab: tab })
const f = await lines(), got = n => val(f.find(l => new RegExp(`name=${n}( |$)`).test(l)))
const ra = got('recv_addr'), zip = got('recv_zip').replace(/\D/g, ''), ph = f.find(l => /name=recv_phone( |$)/.test(l))
if (!ra || !zip) return fail('주소가 주문서에 안 들어감', { order_tab: tab })
const base = road && ra.startsWith(road) ? road : (ra.match(/^(.*?(?:로|길)\s*\d+(?:-\d+)?)(?![\d-])/) || [ra])[0]
return {
  ok: true,
  name: got('recv_name'),
  address: base.trim(),
  address_detail: ra.slice(base.length).trim(),
  zip,
  phone_field_id: ph ? idl(ph) : null,
  phone_formats: ['digits'],
  order_tab: tab,
  note: val(ph) ? 'phone field not empty' : null
}
