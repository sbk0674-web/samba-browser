// SSG 선물하기 진입(2026-09-29 수동 성공 2건 이식): 상품 주소(애드픽 경유면 ckwhere 가 붙은 주소 그대로)를 새 탭으로 열고
// 옵션 → '선물' → 선물 정보 화면(pay.ssg.com/cart/giftInfoDiv). 결제·주문 없음.
// 인자 {product_url, option, profile}  반환 {ok, gift_tab, error?, note, options?}
const nz = s => String(s || '').replace(/\s+/g, ' ').trim()
const R = { ok: false, gift_tab: null, note: null }
if (!args.product_url) return { ...R, note: 'product_url 필요' }  // 옵션 없는 상품(선글라스 등)은 option 이 비어도 된다(2026-10-16)
const lines = async o => { for (let i = 0; i < 4; i++) { try { const g = await page.get(o || {}); if (g && g.tree) return g.tree.split('PAGE TEXT')[0].split('\n').filter(l => /^\[\d+\]/.test(l)) } catch (e) {} await sleep(400) } return [] }
const idL = l => parseInt(l.slice(1))
const lab = l => nz((l.match(/^\[\d+\] \w+ "([^"]*)"/) || [])[1])
await tabs.open({ url: String(args.product_url), ...(args.profile ? { profile: args.profile } : {}) })
try { await page.waitFor(/선물|바로구매|일시품절/, 12000) } catch (e) {}
let ls = await lines({ interactive: true })
if (ls.some(l => / link "일시품절"/.test(l))) return { ...R, error: 'sold_out', note: '상품 일시품절' }
// 옵션: '100 (남은수량:4)' 또는 'L' — 주문서 옵션 글자(snap.selected)와 앞부분이 정확히 같은 것 하나
const opt = nz(args.option).replace(/\s*\(남은수량[^)]*\)\s*$/, '')
// 선택 칸이 둘(색·사이즈)이면 주문서 옵션 '색/사이즈'를 칸 순서대로 하나씩 고른다(2026-10-02 다이나핏 '라이트 블루(B1)/L')
// '쇼핑백 신청'·추가옵션 칸은 상품 옵션이 아니다 — 세면 '색/사이즈'를 둘로 쪼개 'Z1' 만 찾다 실패한다(2026-10-05 다이나핏 조끼)
const selN = (await lines({ query: '선택하세요' })).filter(l => / (?:link|button) "[^"]*선택하세요\.?"/.test(l) && !/쇼핑백|추가|포장/.test(l)).length
let parts = opt ? [opt] : []
if (selN > 1 && opt.includes('/')) {
  const raw = opt.split('/').map(nz).filter(Boolean)
  parts = raw.length > 2 ? [raw.slice(0, -1).join('/'), raw[raw.length - 1]] : raw
} else if (selN > 1 && / /.test(opt)) {
  // 주문서 옵션이 '색 사이즈'(띄어쓰기)로 올 때 — 마지막 낱말을 사이즈 칸으로(2026-11-07 다이나핏 '블랙(Z1) 270')
  const k = opt.lastIndexOf(' ')
  parts = [opt.slice(0, k), opt.slice(k + 1)]
}
let opened = false
for (const [pi, opt] of parts.entries()) {
  const selAll = (await lines({ query: '선택하세요' })).filter(l => / (?:link|button) "[^"]*선택하세요\.?"/.test(l) && !/쇼핑백|추가|포장/.test(l))
  const sel = selAll.find(l => !/ (?:link|button) "선택하세요\."/.test(l)) || selAll[0]
  if (!sel && !opened) break
  if (!opened) { await page.click(idL(sel)); await sleep(1500) }
  opened = false
  ls = [...await lines({ interactive: true }), ...await lines({ query: opt || '선택' })]
  // 칸이 하나뿐이고 그 안에 '색 / 사이즈' 가 합쳐져 있으면 쪼개지 말고 통째로 고른다 — '퍼플' 만 찾으면 '퍼플 / M'·'퍼플 / L'… 여럿이 걸린다
  // (실기 2026-11-17 SSG 다이나핏 반팔티: 숨은 '선택하세요' 칸 때문에 칸이 둘로 세어져 옵션을 쪼갰다)
  // 반복 변수 opt 는 쪼갠 조각이다 — 통째 옵션은 args.option 으로 본다
  if (parts.length > 1) {
    const fk = s => s.replace(/\s*\(남은수량[^)]*\)\s*$/, '').replace(/[\s/]+/g, '')
    const fu = [...new Map(ls.map(l => [idL(l), l])).values()].filter(l => /^\[\d+\] (?:link|button) "/.test(l) && fk(lab(l)) === fk(nz(args.option)))
    if (fu.length === 1) {
      if (/품절|매진/.test(lab(fu[0]))) return { ...R, error: 'sold_out', note: '옵션 품절: ' + nz(args.option) }
      await page.click(idL(fu[0]))
      await sleep(1800)
      ls = await lines({ interactive: true })
      break
    }
  }
  // 전체 목록·검색 결과에 같은 항목이 두 번 잡힌다 — 요소 번호로 하나씩만
  const eq = l => lab(l).replace(/\s*\(남은수량[^)]*\)\s*$/, '') === opt
  let cand = [...new Map(ls.map(l => [idL(l), l])).values()].filter(l => /^\[\d+\] (?:link|button) "/.test(l) && eq(l))
  // 똑같은 글자가 없으면 포함으로 — '블랙(Z1)' ↔ 'Z1', 'Z1/M' ↔ 'M'(2026-10-05)
  if (!cand.length) cand = [...new Map(ls.map(l => [idL(l), l])).values()].filter(l => /^\[\d+\] (?:link|button) "/.test(l) && lab(l).includes(opt) && !/^(선택|전체)/.test(lab(l)))
  // 선물 페이지 색 이름에 괄호 코드가 없으면('블랙(Z1)' ↔ '블랙') 괄호를 뗀 이름으로 찾는다(2026-11-21 다이나핏 아노락 블랙(Z1)/M)
  if (!cand.length) { const o2 = opt.replace(/\s*\([^)]*\)\s*/g, '').trim(); if (o2 && o2 !== opt) cand = [...new Map(ls.map(l => [idL(l), l])).values()].filter(l => /^\[\d+\] (?:link|button) "/.test(l) && lab(l).replace(/\s*\(남은수량[^)]*\)\s*$/, '') === o2) }
  // 'L' 처럼 짧은 사이즈는 'XL'·'LOGIN' 에도 들어 있다 — 경계가 맞는 항목('L (품절)'·'L 남은수량')만 남기고, 그래도 여럿이면 옵션 줄(남은수량·품절)만 본다(2026-10-09 지오다노 '08네이비+화이트 스트라이프/L' 후보 27곳)
  // 상품 설명 iframe(요소 번호 100000~) 안의 사이즈 버튼 그림 글자는 옵션이 아니다(2026-11-14 아르마니 셔츠 XL 2곳)
  if (cand.length > 1 && cand.some(l => idL(l) < 100000)) cand = cand.filter(l => idL(l) < 100000)
  if (cand.length > 1) {
    const esc = opt.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
    const bnd = new RegExp('(^|[^A-Za-z0-9가-힣])' + esc + '($|[^A-Za-z0-9가-힣])')
    const b = cand.filter(l => bnd.test(lab(l)))
    if (b.length) cand = b
    if (cand.length > 1) { const o = cand.filter(l => /남은수량|품절|매진/.test(lab(l))); if (o.length) cand = o }
  }
  // 목록이 숫자 사이즈뿐이면 색 칸이 없는 상품(색=품번) — 색 조각은 건너뛰고 열린 목록에서 사이즈를 고른다(2026-11-24 아디다스 JQ0352 '블랙 / 275')
  if (cand.length !== 1 && pi < parts.length - 1 && !cand.some(l => /남은수량|품절|매진/.test(lab(l))) && ls.some(l => /^\[\d+\] (?:link|button) "\d{2,3}( \(남은수량[^)]*\))?"/.test(l))) { opened = true; continue }
  if (cand.length !== 1) {
    const all = ls.filter(l => /^\[\d+\] (?:link|button) "/.test(l) && /남은수량|품절|매진/.test(l)).map(lab).slice(0, 12)
    return { ...R, error: 'option_not_found', note: '옵션 ' + opt + ' 을 하나로 못 찾음(' + cand.length + ')', options: all }
  }
  if (/품절|매진/.test(lab(cand[0]))) return { ...R, error: 'sold_out', note: '옵션 품절: ' + opt }
  await page.click(idL(cand[0]))
  await sleep(1800)
  ls = await lines({ interactive: true })
}
// 주문 옵션을 고른 뒤에도 고를 칸이 남았고 그 칸에 고를 것이 하나뿐이면(청바지 '길이 76') 그것을 고른다(2026-12-22)
for (let k = 0; k < 2 && parts.length; k++) {
  const rest = (await lines({ query: '선택하세요' })).filter(l => / (?:link|button) "[^"]*선택하세요\.?"/.test(l) && !/쇼핑백|추가|포장/.test(l) && idL(l) < 100000)
  if (!rest.length) break
  const seen = new Set((await lines({ interactive: true })).map(idL))
  await page.click(idL(rest[0]))
  await sleep(1500)
  const fresh = (await lines({ interactive: true })).filter(l => !seen.has(idL(l)) && idL(l) < 100000 && /^\[\d+\] (?:link|button) "/.test(l) && lab(l) && !/선택하세요|닫기/.test(lab(l)))
  if (new Set(fresh.map(lab)).size !== 1 || /품절|매진/.test(lab(fresh[0]))) break
  await page.click(idL(fresh[0]))
  await sleep(1800)
  ls = await lines({ interactive: true })
}
const g = ls.find(l => /^\[\d+\] (?:link|button) "선물"/.test(l)) || (await lines({ query: '선물' })).find(l => /^\[\d+\] (?:link|button) "선물"/.test(l))
if (!g) return { ...R, error: 'no_gift_button', note: '선물 버튼 없음' }
page.click(idL(g)).catch(() => {})
let loginSeen = null
// 로그인 팝업은 이미 로그인돼 있으면 저절로 닫히고 선물 화면으로 넘어간다 — 팝업을 봤으면 더 기다린다(2026-10-02)
for (let i = 0; i < (loginSeen ? 75 : 30); i++) {
  await sleep(600)
  const ts = await tabs.list()
  const gi = ts.find(t => /pay\.ssg\.com\/cart\/giftInfo/.test(t.url || ''))
  if (gi) { await tabs.switch(gi.id); try { await page.waitFor(/배송지 대신 입력하기/, 8000) } catch (e) {} return { ...R, ok: true, gift_tab: gi.id } }
  const lg = ts.find(t => t.kind === 'popup' && /popupLogin|member\/login/.test(t.url || ''))
  if (lg) loginSeen = lg.id
}
if (loginSeen) return { ...R, error: 'login_required', note: 'SSG 로그인 팝업(선물 화면 안 뜸)', login_popup: loginSeen }
return { ...R, note: '선물 정보 화면이 안 뜸' }
