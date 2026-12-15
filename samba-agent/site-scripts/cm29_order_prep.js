// 29CM 주문서 정돈(2026-11-29 신규) — 보유 적립금을 '모두 사용'으로 최대한 쓴다(사용자 2026-11-29: 보유 4만원을 안 쓰고 결제했다).
// 29CM 은 무신사의 '5만원 미만 0원' 규칙을 따르지 않는다(rules/poizon_playbook.md). 쿠폰은 주문서가 '최대 할인 적용'으로 붙이므로 읽기만 한다.
// args: profile(계정), tab(주문서 탭, 선택) · 결제하기는 누르지 않는다
// 반환 {ok, total, coupon, cart_coupon, points_balance, points_used, prepay:false, reward:0, note}
const CK = /29cm\.co\.kr\/order\/checkout/
const num = s => parseInt(String(s || '').replace(/[^\d]/g, ''), 10) || 0
const out = { ok: false, total: null, coupon: 0, cart_coupon: 0, points_balance: null, points_used: 0, prepay: false, reward: 0, profile: args.profile || null, note: null }
const text = async () => { const t = (await page.get({})).tree; return { t, tx: (t.split('PAGE TEXT:')[1] || '').replace(/\s+/g, ' ') } }
// 금액 줄 이름은 스냅샷·결제수단 견적 스크립트와 같은 모양으로 읽는다('총 결제금액'·'최종 결제 금액').
// 스냅샷은 '최종'도 읽어 원가를 주는데 여기는 '총'만 읽어, 같은 주문서에서 정돈만 실패했다(2026-11-30 새벽 9번 연속).
const TOTAL = /(?:총|최종) 결제 ?금액 ([\d,]+)원/
const read = tx => {
  out.total = num((tx.match(TOTAL) || [])[1]) || null
  out.coupon = num((tx.match(/ㄴ 상품 쿠폰 -?([\d,]+)원/) || [])[1])
  out.cart_coupon = num((tx.match(/ㄴ 장바구니 쿠폰 -?([\d,]+)원/) || [])[1])
  out.points_used = num((tx.match(/ㄴ 보유 적립금 사용 -?([\d,]+)원/) || [])[1])
}
let c = (await tabs.list()).filter(x => CK.test(x.url || ''))
if (args.tab) c = c.filter(x => x.id === String(args.tab))
if (args.profile && c.some(x => x.profile === args.profile)) c = c.filter(x => x.profile === args.profile || !x.profile)
if (!c.length) { out.note = 'no checkout tab'; return out }
const tab = c.length === 1 ? c[0] : (c.find(x => x.active) || c[c.length - 1])
await tabs.switch(tab.id)
await page.waitFor(/(?:총|최종) 결제 ?금액/, 8000).catch(() => {})
let { t, tx } = await text()
read(tx)
// 금액 숫자가 늦게 채워지는 때가 있다 — 조금 더 기다리며 다시 읽는다
for (let i = 0; i < 8 && !out.total; i++) { await sleep(500); ({ t, tx } = await text()); read(tx) }
if (!out.total) {
  // 그래도 못 읽으면 화면에 무엇이 보였는지 남긴다 — 주소·글자 수·주문서 탭 수·금액 줄 이름(정해진 낱말만, 이름·주소·전화는
  // 안 들어간다). 다음엔 원인(다른 탭을 읽었는지·화면이 덜 떴는지·줄 이름이 바뀌었는지)을 바로 알 수 있다
  const seen = [...tx.matchAll(/(?:총|최종)? ?(?:결제|주문) ?금액 ?[\d,]{0,9}원?/g)].map(m => m[0].trim()).slice(0, 3).join('|')
  const where = String(await page.url().catch(() => '')).replace(/^https?:\/\/[^/]+/, '').split('?')[0].slice(0, 20)
  out.note = '총 결제금액 못 읽음(' + where + ' ' + tx.length + '자 탭' + c.length + ', 금액 줄: ' + (seen || '없음') + ')'
  return out
}
const lim = tx.match(/사용 가능 ([\d,]+)원 ?\/ ?보유 ([\d,]+)원/)
out.points_balance = lim ? num(lim[2]) : null
const avail = lim ? num(lim[1]) : 0
if (/적립금 사용 제한|사용 제한 상품|적립금 사용 불가/.test(tx)) { out.ok = true; out.note = '적립금 사용 제한 상품'; return out }
if (!lim) { out.ok = true; out.note = '적립금 칸 못 읽음 — 그대로 둔다'; return out }
if (avail > 0 && avail >= out.total) { out.ok = true; out.note = '적립금이 결제액 이상이라 쓰지 않는다(전액 적립금 결제는 결제창이 없다)'; return out }
if (avail > 0 && out.points_used < avail) {
  const b = t.match(/^\[(\d+)\] button "모두 사용"/m)
  if (!b) { out.ok = true; out.note = '모두 사용 버튼 없음 — 그대로 둔다'; return out }
  await page.click(+b[1])
  // 적립금 줄이 먼저 바뀌고 총 결제금액은 잠깐 비었다 다시 채워진다 — 둘 다 읽힐 때까지 기다린다.
  // [2026-12-15 살로몬 XT 위스퍼] 적립금 5,450원만 읽고 총액을 못 읽은 채 끝나, 하네스가 '포인트 전액 결제 5,450원'으로
  // 오판해 무신사(204,710원) 대신 29CM 를 골랐다 — 실제 총액은 222,550원이었다
  for (let i = 0; i < 20; i++) { await sleep(400); ({ t, tx } = await text()); read(tx); if (out.points_used > 0 && out.total) break }
  if (!(out.points_used > 0)) { out.note = '모두 사용을 눌렀는데 적립금 사용이 0원이다'; return out }
  // 29CM 은 적립금이 결제액보다 적을 때만 '모두 사용'을 누른다(위 42줄) — 누른 뒤 총액은 반드시 0원보다 크다
  if (!out.total) { out.note = '적립금 사용 뒤 총 결제금액 못 읽음'; return out }
}
out.ok = !!out.total
out.note = out.points_used ? '적립금 ' + out.points_used + '원 사용' : null
return out
