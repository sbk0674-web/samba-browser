// 29CM 쿠폰 받기(2026-11-29 신규) — 상품 페이지의 '쿠폰받기' 버튼 → 사용 가능 쿠폰 레이어 '쿠폰 모두 받기'.
// 받을 쿠폰이 없으면 버튼이 '받은 쿠폰' 으로 바뀌어 있다(이미 다 받은 계정). 장바구니 쿠폰(이구위크 앙코르특가 25% 등)은
// 계정마다 직접 받아야 주문서에 붙는다 — 안 받으면 79,200 원 그대로 결제됐다(실기 2026-11-29 언더아머 6010132-001).
// args: sku(상품 URL·상품번호), profile(계정) · 반환 {ok, clicked, issued:[쿠폰 이름], note}
const sku = String(args.sku || '')
const url = /^http/.test(sku) ? sku : 'https://www.29cm.co.kr/products/' + sku
if (!/^http/.test(sku) && !/^\d{5,}$/.test(sku)) return { ok: false, clicked: false, issued: [], note: 'bad sku' }
const before = new Set(((await tabs.list()) || []).map(t => t.id))
const close = async () => { try { for (const t of (await tabs.list()) || []) if (!before.has(t.id)) { try { await tabs.close(t.id) } catch (e) {} } } catch (e) {} }
const tmo = (p, ms) => Promise.race([p, sleep(ms).then(() => { throw new Error('timeout') })])
const rd = async () => { for (let i = 0; i < 2; i++) { try { return (await tmo(page.get({}), 12000)).tree } catch (e) { await sleep(1000) } } return '' }
// 쿠폰 창은 쿠폰이 많아 '모두 받기'가 화면 요소 150개 밖이다(2026-12-12: 247번) — query 로 따로 찾는다
const find = async q => { try { return (await tmo(page.get({ query: q }), 12000)).tree } catch (e) { return '' } }
const BTN = /^\[(\d+)\] button "쿠폰\s?받기"/m
const ALL = /^\[(\d+)\] button "쿠폰 모두 받기"/m
try {
  await tmo(tabs.open({ url, profile: args.profile || undefined }), 20000)
  let t = ''
  for (let i = 0; i < 10; i++) { await sleep(1000); t = await rd(); if (/\] button "(쿠폰\s?받기|받은 쿠폰)"/.test(t) || /로그인\/회원가입/.test(t)) break }
  // 29CM 상품 화면엔 '로그아웃' 글자가 없다(2026-12-12) — 로그인 표시는 스냅샷과 같이 보유 쿠폰·적립금 칸으로 본다.
  // '보유 적립금 사용'은 비로그인 화면에도 있어 '첫 구매가'가 같이 보이면 비로그인으로 본다
  if (!/로그아웃|\] button "(보유중|받은 쿠폰)"/.test(t) && (/첫 구매가/.test(t) || !/보유 적립금 사용/.test(t))) { await close(); return { ok: false, clicked: false, issued: [], note: '로그인 안 됨(' + (args.profile || '') + ')' } }
  const m = t.match(BTN)
  if (!m) { await close(); return { ok: true, clicked: false, issued: [], note: /\] button "받은 쿠폰"/.test(t) ? '이미 다 받음' : '쿠폰받기 버튼 없음' } }
  await tmo(page.click(+m[1]), 10000)
  let g = ''
  for (let i = 0; i < 8; i++) { await sleep(700); g = await rd(); if (!ALL.test(g)) g += '\n' + await find('모두 받기'); if (ALL.test(g)) break }
  const names = [...g.matchAll(/^\[\d+\] button "((?:장바구니|상품) 쿠폰[^"]*?)\s*(?:최소 주문|최대 할인|20\d\d년)[^"]*"/gm)].map(x => x[1].replace(/\s+/g, ' ').trim())
  const a = g.match(ALL)
  if (!a) { const c0 = g.match(/^\[(\d+)\] button "닫기"/m); if (c0) { try { await tmo(page.click(+c0[1]), 8000) } catch (e) {} } await close(); return { ok: true, clicked: true, issued: [], note: '쿠폰 모두 받기 버튼 없음(레이어 구조 바뀜?)' } }
  await tmo(page.click(+a[1]), 10000)
  await sleep(2000)
  g = await rd()
  const c = g.match(/^\[(\d+)\] button "닫기"/m)
  if (c) { try { await tmo(page.click(+c[1]), 8000) } catch (e) {} await sleep(500) }
  // 받았는지 되읽기 — 다시 열었을 때 버튼이 '받은 쿠폰' 으로 바뀌어야 한다
  await sleep(800)
  const after = await rd()
  const done = /\] button "받은 쿠폰"/.test(after)
  await close()
  return { ok: true, clicked: true, issued: names, note: done ? null : '받은 뒤에도 쿠폰받기 버튼이 남아 있음(일부만 받았을 수 있다)' }
} catch (e) { try { await close() } catch (_) {} return { ok: false, clicked: false, issued: [], note: String((e && e.message) || e) } }
