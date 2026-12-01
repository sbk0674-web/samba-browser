const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const load = (name) => new Function("args", "tabs", "page", "sleep", `return (async()=>{${fs.readFileSync(path.join(__dirname, "../site-scripts", `${name}.js`), "utf8")}})()`);
const prod = "https://www.lotteon.com/p/product/LE1222858371?mall_no=2";
const order = "https://www.lotteon.com/p/order/orderSheet/one/payments";
const args = { tab: "t", profile: "test-profile", name: "Test", address: "Example" };
const idle = async () => {};
(async () => {
  const run = load("lotteon_set_shipping");
  const tabs = (url, profile="test-profile") => ({ list: async()=>[{id:"t", url, profile}], switch: async()=>"ok: switched" });
  const forbidden = async () => { throw new Error("shipping DOM touched before order-sheet verification"); };
  for (const [listed, actual, profile] of [[prod,prod], [order,prod], [order,order,"other-profile"], [order,order,""]]) {
    const r = await run(args, tabs(listed,profile), {url:async()=>actual, get:forbidden,waitFor:forbidden,click:forbidden,type:forbidden}, idle);
    assert.equal(r.error,"order-tab-mismatch");
  }
  for (const gift of [false,true]) {
    const form = {url:async()=>order, waitFor:idle, get:async(q)=>({tree:gift&&q.query==="받는 분을 입력" ? "[1] textbox \"받는 분\"" : ""}), type:async()=>{throw new Error("verified gift worksheet reached")}};
    if(gift) await assert.rejects(run(args,tabs(order),form,idle), /verified gift worksheet reached/);
    else assert.equal((await run(args,tabs(order),form,idle)).error,"chg");
  }
  const snapshot = load("lotteon_product_snapshot");
  for(const mode of ["same","popup","none","old","ambiguous"]){
    const rows = mode==="old" ? [{id:"old",url:order,profile:"test-profile"}] : [];
    let active;
    const tabApi={open:async()=>{active={id:"product",url:prod,profile:"test-profile"};rows.push(active)},list:async()=>rows.map(t=>({...t,active:t===active})),switch:async(id)=>{active=rows.find(t=>t.id===id);return "ok: switched"}};
    const ui={url:async()=>active.url,title:async()=>"Product",waitFor:idle,
      get:async(q)=>({tree:q.query==="판매자"?"구매하기":q.query==="바로 구매하기"?"[1] button \"바로 구매하기\"":q.query==="결제수단"?"총 결제금액 30,000원 수량 1 카카오페이": ""}),
      click:async()=>{if(mode==="same")active.url=order;
        if(mode==="popup"||mode==="ambiguous")rows.push({id:"new",url:order,profile:"test-profile"});
        if(mode==="ambiguous")rows.push({id:"another",url:order,profile:"test-profile"});}};
    const r=await snapshot({sku:prod,profile:"test-profile"},tabApi,ui,idle);
    if(mode==="same"||mode==="popup")assert.equal(r.order_tab,mode==="same"?"product":"new");
    else {assert.equal(r.error,"no-sheet");assert.equal(r.cost,null);}
  }
  console.log("11 checkout/shipping guard cases passed");
})().catch((error)=>{console.error(error); process.exitCode=1});
