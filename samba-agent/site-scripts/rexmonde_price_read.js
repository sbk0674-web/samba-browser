// 렉스몬드 상품 화면에서 맞춤가(회원 등급 추가할인)·할인가를 읽는다(읽기 전용, 결제·장바구니 없음, 2026-12-14 묶음 구매용)
// args.lines [{key, sku(상품번호·URL)}], profile. 반환 {ok, prices:[{key, product_no, name, custom, sale}]} — 못 읽은 값은 null
const H = 'https://www.rexmonde.com'
const num = s => parseInt(String(s || '').replace(/[^\d]/g, ''), 10) || 0
const tree = async () => String((await page.get({})).tree)
const L = Array.isArray(args.lines) ? args.lines : []
const won = (t, re) => { const m = String(t).match(re); return m ? num(m[1]) : null }
const prices = []
for (const ln of L) {
  const s = String(ln.sku || '').trim(), pno = (s.match(/[?&]no=(\d+)/) || [])[1] || (/^\d{4,}$/.test(s) ? s : null)
  if (!pno) { prices.push({ key: ln.key, error: 'no_product' }); continue }
  const t = (String(await tabs.open({ profile: args.profile, url: `${H}/products/view?no=${pno}` })).match(/tab (\S+)/) || [])[1]
  if (t) await tabs.switch(t)
  await page.waitFor(/즉시구매|품절/, 10000)
  const tr = await tree(), tx = (tr.split('PAGE TEXT:')[1] || '').replace(/\s+/g, ' ')
  if (!/LOGOUT/.test(tr)) { if (t) await tabs.close(t); return { ok: false, error: 'login_required', prices } }
  prices.push({
    key: ln.key, product_no: pno, name: String(await page.title()).replace(/\s*\|\s*렉스몬드\s*$/, ''),
    custom: won(tx, /맞춤가\s*:?\s*([\d,]+)\s*원/), sale: won(tx, /(?:할인가|판매가)\s*:?\s*([\d,]+)\s*원/),
  })
  if (t) await tabs.close(t)
}
return { ok: true, prices }
