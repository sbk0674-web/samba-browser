const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const AsyncFunction = Object.getPrototypeOf(async function(){}).constructor;
const code = fs.readFileSync(path.join(__dirname, '../site-scripts/checkout_enter_lotteon.js'), 'utf8');
for (const [card, issuer, expected] of [
  ['네이버페이', '현대카드', '네이버페이'],
  ['카카오페이', '현대카드', '카카오페이'],
  ['토스페이', '현대카드', '토스페이'],
  ['간편결제', '롯데카드', '간편결제'],
  ['신용카드', '현대카드', '신용카드'],
]) {
  test(`${card} / ${issuer}: 선택 수단을 카드사로 바꾸지 않는다`, async () => {
    const stop = new Error('stop before any payment');
    let selected;
    const page = {
      url: async () => 'https://www.lotteon.com/p/order/orderSheet/one/payment',
      get: async () => ({tree:'결제수단'}),
      idOf: async () => -1,
      clickText: async text => { selected=text; throw stop; },
    };
    await assert.rejects(new AsyncFunction('args','page','tabs','sleep',code)(
      {card,issuer}, page, {list:async()=>[]}, async()=>{}
    ), e=>e===stop);
    assert.equal(selected, expected);
  });
}

// 실기 2026-12-16 765388169953303: 네이버 결제창이 떠도 20초를 더 기다려 75초 상한을 넘겼다
for (const [label, popup] of [['같은 탭', false], ['팝업', true]]) {
  test(`네이버페이 결제창이 ${label}으로 뜨면 곧장 넘긴다`, async () => {
    let clicked = false, waited = 0;
    const page = {
      url: async () => clicked && !popup
        ? 'https://orders.pay.naver.com/order/payment'
        : 'https://www.lotteon.com/p/order/orderSheet/one/payment',
      get: async () => ({tree:'URL: https://www.lotteon.com/p/order/orderSheet\n결제수단'}),
      idOf: async q => q === '결제하기' ? 5 : -1,
      click: async id => { if (id === 5) clicked = true; return 'ok'; },
      clickText: async () => 'ok',
    };
    const tabs = {list: async () => clicked && popup
      ? [{id:'p1', kind:'popup', url:'https://orders.pay.naver.com/order/payment'}] : []};
    const out = await new AsyncFunction('args','page','tabs','sleep',code)(
      {card:'네이버페이', issuer:'현대카드'}, page, tabs, async ms => { waited += ms; }
    );
    assert.equal(clicked, true);
    assert.equal(out.naver_card_required, true);
    assert.ok(waited < 10000, `결제하기 뒤 기다린 시간 ${waited}ms`);
  });
}

// 실기 2026-12-19 20261219104566988: 카카오페이 결제창이 떠도 20초를 더 기다려 75초 상한을 넘겼다
for (const [label, popup] of [['같은 탭', false], ['새 탭', true]]) {
  test(`카카오페이 결제창이 ${label}으로 뜨면 곧장 넘긴다`, async () => {
    let clicked = false, waited = 0;
    const sheet = 'https://www.lotteon.com/p/order/orderSheet/one/payment';
    const kakao = 'https://online-payment.kakaopay.com/bridge/pc/pg/one-time/payment/abc';
    const page = {
      url: async () => clicked && !popup ? kakao : sheet,
      get: async () => ({tree:'URL: https://www.lotteon.com/p/order/orderSheet\n결제수단'}),
      idOf: async q => q === '결제하기' ? 5 : -1,
      click: async id => { if (id === 5) clicked = true; return 'ok'; },
      clickText: async () => 'ok',
    };
    const tabs = {list: async () => clicked
      ? (popup ? [{id:'s1', url:sheet}, {id:'p1', kind:'tab', url:kakao}] : [{id:'s1', url:kakao}])
      : [{id:'s1', url:sheet}]};
    const out = await new AsyncFunction('args','page','tabs','sleep',code)(
      {card:'카카오페이', issuer:'현대카드'}, page, tabs, async ms => { waited += ms; }
    );
    assert.equal(clicked, true);
    assert.equal(out.ok, true);
    assert.ok(waited < 10000, `결제하기 뒤 기다린 시간 ${waited}ms`);
  });
}
