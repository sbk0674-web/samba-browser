// 렉스몬드 쇼핑백 판정(결제 없음, 2026-12-14 실기). 줄마다 즉시할인 '적용' 라디오를 고르고 되읽은 뒤 회원 혜택 문구·할인·배송비를 읽는다
// args.tab(쇼핑백 탭), profile, go — go 참이고 혜택 조건(추가 금액 문구 없음·총 할인금액>0·배송비 0)이 모두 맞을 때만
//  'N원 결제하기' 링크(결제가 아니라 주문서 order_view 로 가는 버튼)를 누른다. 혜택 미달이면 누르지 않는다(비우기는 호출부가 cart mode=clear)
// 반환 {ok, rows, need_more, discount, sale, ship_fee, total, selected, went, order_tab, error?, why?}
const num = s => parseInt(String(s || '').replace(/[^\d]/g, ''), 10) || 0
const tree = async () => String((await page.get({})).tree)
const lines = async () => (await tree()).split('PAGE TEXT')[0].split('\n').filter(l => /^\[\d+\]/.test(l))
const txt = async () => ((await tree()).split('PAGE TEXT:')[1] || '').replace(/\s+/g, ' ').trim()
const idl = l => parseInt(String(l).slice(1))
const won = (t, re) => { const m = String(t).match(re); return m ? num(m[1]) : null }
const BV = /baskets\/basket_view/, OV = /baskets\/order_view/
if (args.tab) await tabs.switch(args.tab)
if (!BV.test(await page.url())) return { ok: false, error: 'not_basket' }
await page.waitFor(/최종 결제금액/, 10000)
// 줄번호별 즉시할인 라디오 — '적용 안 함' 이 아닌 쪽이 적용
const groups = async () => {
  const g = {}
  for (const l of await lines()) {
    const m = l.match(/\] radio "([^"]*)" name=discount_apply_(\d+)/)
    if (m) (g[m[2]] = g[m[2]] || []).push({ l, off: /적용\s*안\s*함/.test(m[1]), on: /value="on"/.test(l) })
  }
  return g
}
let g = await groups()
const rows = Object.keys(g)
if (!rows.length) return { ok: false, error: 'no_discount_radio' }
for (const k of rows) {
  // 누를 때마다 화면이 다시 그려질 수 있어 매번 새로 읽는다
  const ap = ((await groups())[k] || []).find(r => !r.off)
  if (!ap) return { ok: false, error: 'no_apply_radio', why: 'row ' + k }
  // 이미 골라져 보여도 누른다(고른 라디오를 다시 눌러도 그대로다)
  await page.click(idl(ap.l)); await sleep(800)
}
await sleep(500)
g = await groups()
const notOn = rows.filter(k => !(g[k] || []).some(r => !r.off && r.on) || (g[k] || []).some(r => r.off && r.on))
if (notOn.length) return { ok: false, error: 'discount_not_applied', why: 'rows ' + notOn.join(',') }
let tx = ''
for (let i = 0; i < 10; i++) { tx = await txt(); if (/최종 결제금액 [\d,]+/.test(tx)) break; await sleep(400) }
const sm = tx.match(/배송비\s*(무료|\+?\s*[\d,]+)\s*(?:원\s*)?최종 결제금액/)
const R = {
  ok: true, rows: rows.length,
  need_more: won(tx, /([\d,]+)\s*원\s*이상의 상품 추가 시 회원 전용 할인/),
  discount: won(tx, /총 할인금액\s*([\d,]+)/), sale: won(tx, /선택한 상품 \(\d+\) 할인가\s*([\d,]+)/),
  ship_fee: sm ? (/무료/.test(sm[1]) ? 0 : num(sm[1])) : null, total: won(tx, /최종 결제금액\s*([\d,]+)/),
  selected: won(tx, /선택한 상품 \((\d+)\)/), went: false, order_tab: null,
}
const benefit = R.need_more === null && R.discount > 0 && R.ship_fee === 0
if (!args.go || !benefit) return R
// 주문서로 — 'N원 결제하기' 금액이 최종 결제금액과 같아야 누른다
const ob = (await lines()).find(l => /\] link "[\d,]+원 결제하기"/.test(l))
if (!ob) return { ...R, ok: false, error: 'no_order_button' }
if (num((ob.match(/"([\d,]+)원/) || [])[1]) !== R.total) return { ...R, ok: false, error: 'order_button_amount', why: ob.slice(0, 60) }
const before = new Set((await tabs.list()).map(t => t.id))
await page.click(idl(ob))
for (let i = 0; i < 30 && !R.order_tab; i++) {
  await sleep(400)
  const nt = (await tabs.list()).find(t => !before.has(t.id) && OV.test(t.url || ''))
  if (nt) R.order_tab = nt.id; else if (OV.test(await page.url())) R.order_tab = args.tab || (((await tabs.list()).find(t => t.active) || {}).id) || null
}
if (!R.order_tab) return { ...R, ok: false, error: 'no_order_form' }
R.went = true
return R
