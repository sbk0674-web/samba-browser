const fs = require('node:fs');
const assert = require('node:assert/strict');
const { test } = require('node:test');
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
const code = fs.readFileSync(require('node:path').join(__dirname, '../site-scripts/cm29_order_detail.js'), 'utf8');
const address = '서울 중구 시험로 47';

async function readRecipient(rows, masked = 'P*******R') {
  let active = '', modal = false;
  const opened = new Map(); let seq = 0;
  const tabs = {
    open: async ({ url }) => { const id = String(++seq); opened.set(id, url); active = id; return `tab ${id}`; },
    switch: async id => { active = id; },
    close: async id => { opened.delete(id); },
    list: async () => [],
  };
  const page = {
    waitFor: async () => true,
    click: async () => { modal = true; },
    get: async opts => {
      if (opts?.interactive) return { tree: '[8] button "배송지 정보변경"' };
      if (modal) return { tree: `PAGE TEXT: 배송지 변경 배송지 추가 ${rows}` };
      if (opened.get(active)?.endsWith('/list')) {
        return { tree: '[1] link "주문상세" href=https://www.29cm.co.kr/order/my-order/detail/123\nPAGE TEXT: 2026. 12. 03 주문상세' };
      }
      return { tree: `PAGE TEXT: 주문번호 ORD20261203-TEST 장바구니 담기 배송준비 [테스트] 블랙 220 100원 / 수량 1개 구매자정보 결제정보 결제금액 100원 페이코 100원 배송지정보 받는사람 ${masked} 전화번호 010-0000-0000 주소 ${address} 배송요청사항 문 앞 유의사항` };
    },
  };
  const result = await new AsyncFunction('args', 'page', 'tabs', 'sleep', code)(
    { source_order_no: 'ORD20261203-TEST' }, page, tabs, async () => {});
  assert.equal(opened.size, 0, '자체 주문내역 탭은 모두 닫는다');
  return result.shipping.name;
}

const row = (name, addr = address) => `${name} (12345) ${addr} 010-0000-0000 수정 삭제`;

test('영문 이름의 공백까지 가려져도 같은 주소록의 실제 이름을 읽는다', async () => {
  assert.equal(await readRecipient(row('PORTAL KR / PORTAL KR')), 'PORTAL KR');
});
test('기존 한글 수취인도 같은 주소록에서 읽는다', async () => {
  assert.equal(await readRecipient(row('시험인 / 시험인'), '시*인'), '시험인');
});
test('다른 주소·다른 이름은 마스킹을 해제하지 않는다', async () => {
  assert.equal(await readRecipient(row('PORTAL KR', '서울 중구 다른로 47')), 'P*******R');
  assert.equal(await readRecipient(row('OTHER NAME')), 'P*******R');
});
test('같은 가림 패턴·주소에 서로 다른 실명이 있으면 미확인으로 남긴다', async () => {
  assert.equal(await readRecipient(row('PORTAL KR') + ' ' + row('PENCIL KR')), 'P*******R');
});
test('긴 실명의 뒷부분이나 주소록 이름표를 수취인으로 읽지 않는다', async () => {
  assert.equal(await readRecipient(row('OTHER PORTAL KR')), 'P*******R');
  assert.equal(await readRecipient(row('PORTAL KR / OTHER NAME')), 'P*******R');
});
