let pm=(args.sku+'').match(/^(\d+)$|products\/(\d+)/),pid=pm&&(pm[1]||pm[2])
if(!pid)return{options:[],note:'bad'}
let G=page,S=sleep,P=s=>s.split(/\s+/).pop(),U=()=>G.url(),z=()=>S(1200),K='products/'+pid,oo=/order-form/.test(await U())
if(!oo&&!(await U()).includes(K)){await tabs.open({url:'https://www.musinsa.com/'+K,profile:args.profile||args.account});for(let i=0;i<15&&!(await U()).includes(K);i++)await z()}
if(!oo)await G.waitFor('구매하기',6e3).catch(z)
let PN=oo?'':String(await G.title()).replace(/\s+-\s+사이즈.*$|\s*\|\s*무신사$/,'').trim(),sf=async(fn,d)=>{for(let i=0;i<3;i++){try{return await fn()}catch{await z()}}return d},
tx=async s=>{let t=(await G.get({selector:s})).tree;return t.slice(t.indexOf('PAGE TEXT'))},
it=async s=>(await sf(()=>G.get({interactive:!0,selector:s}),{tree:''})).tree.split('\n'),
H=(L,re)=>L.some(l=>re.test(l)),rf=async()=>{for(let i=0;i<3&&/옵션 정보를 불러오지 못/.test(await sf(tx,''));i++){await sf(()=>G.clickText('새로고침'));await S(2e3)}},DD='[class*=dropdown]',ia=async()=>(await it()).concat(await it(DD)),ln=await ia(),BY=/button "(?![^"]*장바구니)[^"]*구매하기/,ID=l=>+l.match(/^\[(\d+)\]/)[1],ck=i=>G.click(i),iL=(a,re)=>{let l=a.find(x=>re.test(x));return l&&ID(l)},bf=async q=>iL((await sf(()=>G.find(q+'구매하기'),'')).split('\n'),BY)||!q&&iL(await it(),BY),nb=!oo&&!await bf(''),
CL=/선택 목록 닫기/,dl=async()=>/\] button "옵션 삭제/.test(await G.find('옵션 삭제')),CM=/^\[(\d+)\] clickable "([^"]+)"/,il=async(L,D)=>(L=await it(),D=await it(DD),H(D,CM)?D:L),
o1=async L=>{let o=iL(L,/선택 목록 열기/);if(o){await ck(o);await z()}},hs=!oo&&H(ln,/선택 목록 [열닫]기/),op=[],cho='',pk=!hs
if(nb&&!hs&&H(ln,/button "(일시)?품절"/))return{options:op,sold_out:!0,note:'so'}
let v=ln.find(l=>/button ".*판매예정"/.test(l));if(nb&&v)return{options:[],sale_scheduled:v}
let A=String(args.size||'').trim(),NN=!A||/^\(?없음\)?$/.test(A),nz=s=>s.toLowerCase().replace(/[\s_·()-]/g,'').replace(/xxl/g,'2xl'),w=nz(A),we=w.replace(/블랙|화이트|그레이|베이지|네이비|아이보리|샌드|크림/g,k=>({블랙:'black',화이트:'white',그레이:'grey',베이지:'beige',네이비:'navy',아이보리:'ivory',샌드:'sand',크림:'cream'})[k]),cw=we.match(/black|white|grey|beige|navy/g)||[],ch=n=>{n=nz(n).replace(/^\d+\./,'');return n&&((w+'|'+we).includes(n)||TK.some(a=>TK.some(b=>a!=b&&a+b==n))||cw.some(c=>n.includes(c)))},oz=nz(P(A)),W=s=>s.toLowerCase().match(/[a-z0-9가-힣]+/g),TK=W(A)||[],KM={95:'s',100:'m',105:'l',110:'xl',115:'2xl',60:'xs',65:'s',70:'m',75:'l'}[+oz],_=KM&&TK.map(t=>/^(x?[sml]|2xl)$/.test(t)&&(KM=t)),cs=nm=>{let p=nm.split('-').map(nz),c=p[0],y=p.slice(1).join('')
if(p.length<2||!c||!y||!ch(c))return 0
return y==oz||y=={s:'sm',m:'md',l:'lg'}[oz]?300:0},SZ=/^(xs|s|m|l|xl|2xl|f|free|\d{2,3})$/,ci=L=>L.findIndex(l=>/textbox "(색상|컬러|허리)/i.test(l)),
si=L=>{let i=L.findIndex(l=>/textbox "(사이즈|size|[a-z]+|바지길이|선택)/i.test(l));return i<0?ci(L):i},af=L=>{let a=L.slice(si(L)+1),e=a.findIndex(l=>/button "(좋아요|장바구니|[^"]*구매하기)/.test(l));return e<0?a:a.slice(0,e)},
avl=L=>af(L).filter(l=>/clickable "([^"]*((발송|도착) 예정|도착보장)|\d{2,3}")/.test(l)).map(ID),
rd1=async()=>{let t=await tx(DD);t=/도착보장|(발송|도착) 예정/.test(t)?t.replace(/^PAGE TEXT:\s*/,""):"";let l=t||(await tx()).split(/장바구니\s+(?:\S+\s+)?구매하기/)[0],d=-1,e,n,f=/(?<![\d,+])[\d,]+원/g;for(;n=f.exec(l);)/(예정|도착보장|출발)\s*$/.test(l.slice(n.index-30,n.index))||(d=n.index+n[0].length);d<0&&(d=l.lastIndexOf("LV.")+1);let i=t||l.slice(d),m=i.lastIndexOf("더보기");m>=0&&/발송|도착/.test(i.slice(m))?i=i.slice(m+3):i=i.replace(/^.*?LV\.\d+\s*\S+\s*/,a=>a.length<200?"":a);let p=/(.+?)\s*(?:(?:\S+\([^)]*\)\s+(?:이내\s+)?)?(?:(?:발송|도착) 예정|도착보장|출발)(?:\s*오늘출발)?|\(품절\))/g,s=[];for(;e=p.exec(i);){let a=e[1].replace(/재입고 알림|마지막 \d+개|\d+개 남음/g,"").trim().replace(/^.*?추가\s*적립\s*/,"").replace(/\s*\(\+[\d,]+원\)$|^(\d+%\s*)?[\d,]+원\s+/g,"");t&&s.some(c=>c.name==a)||s.push({name:a,so:/\(품절\)/.test(e[0])})}if(t&&s.length>1){let a=s[0].name,c=s.slice(1).map(r=>r.name).find(r=>a.endsWith(" "+r));return c&&(s[0].name=c),s.filter((r,h)=>s.findIndex(x=>x.name==r.name)==h)}return s},rd2=t=>{let l=[];for(let d of af(t)){let e=d.match(CM);if(!e||/^(\d+개 남음|마지막 \d+개)$/.test(e[2]))continue;let n=/\(품절\)/.test(e[2]);l.push({id:+e[1],name:!n&&/도착|발송|배송|출고/.test(e[2])?"(옵션"+(l.length+1)+")":e[2].replace(/\(품절\)/,"").trim(),so:n})}return l},sO=L=>{let a=ci(L),b=si(L);return L.slice(a+1,b>a?b:a+8)},pc=async()=>{for(let e=0;e<2;e++){let a=await ia(),c=ci(a);if(c<0||/textbox "[^"]+" value="[^"]+"/.test(a[c]))return;H(sO(a),CL)||(await o1(sO(a)),a=await it());let i=sO(a).map(t=>t.match(CM)).filter(Boolean).map(t=>({id:+t[1],name:t[2]})),n=i.filter(t=>ch(t.name)).sort((t,l)=>nz(l.name).length-nz(t.name).length)[0]||i.length==1&&i[0];if(!n)return;await(e?G.clickNative(n.id):ck(n.id)),await z()}}
if(hs){
if(!NN){await pc();let c=(await G.find(P(A))).match(RegExp(`(\\d+)] button "${P(A)} .*off`));c&&await ck(+c[1])}
for(let at=0;at<3&&!pk;at++){
await rf()
ln=await ia()
if(await dl()){pk=1;break}
if(!H(af(ln),CL))await o1(af(ln))
ln=await il()
let ids=L=>af(L).filter(l=>/clickable "(.*(?:(?:발송|도착) 예정|도착보장)|.*\(품절\))"/.test(l)).map(ID),ri=ids(ln),R=await sf(rd1,[])
if(!R.length||R.length<ri.length){R=rd2(ln);ri=R.map(r=>r.id)}
op=op[0]?op:R.filter(r=>NN||/안함/.test(w)||!/선택\s?안함$/.test(r.name)).map(r=>r.name+(r.so?' (품절)':''))
let txo=!ri.length&&R.length&&!R.some(r=>/^\(옵션\d+\)$/.test(r.name)),ot=KM&&!R.some(r=>/\d{2,3}/.test(r.name))?KM:oz,B=-1,bs=0
R.forEach((r,i)=>{
if(r.so)return
let n=nz(r.name).replace(/^0+(?=[a-z])/,''),s=cs(r.name)||(n&&n==ot?500:n&&(n.length<3?TK.includes(n):w.includes(n))?100+n.length:(r.name.replace(/mm$/i,'').match(/\w+/g)||[]).filter(t=>TK.includes(t.toLowerCase())).length),lw=nz(P(r.name))
if(SZ.test(ot)&&SZ.test(lw))s=lw==ot?s+50:0
if(s<1&&(R.length==1||/^(free|f|프리)/.test(n)&&/프리|free/.test(w)))s=150
if(NN)s=/선택\s?안함|없음/.test(r.name)?600:0
if(s>bs){bs=s;B=i}})
if(bs<1)break
let sb=R.slice(0,B).filter(r=>r.so).length
if(txo){
let k=B-sb,L3=await il()
if(!H(L3,CL)){await o1(af(L3));L3=await il()}
let ti=avl(L3)[k]
if(!ti)break
await ck(ti)
}else if(R[B].id)await ck(R[B].id)
else{let all=[],tg=0,soM=R.some(r=>r.so),idf=soM?avl:ids,bx=soM||ri.length<R.length?B-sb:B
for(let k=0;k<20;k++){
let cur=idf(ln)
cur.forEach(i=>all.includes(i)||all.push(i))
all.sort((a,b)=>a-b)
if(cur.includes(all[bx]))tg=all[bx]
let an=(cur.length?cur:ids(ln)).at(-1)
if(tg||!an)break
try{await G.scroll('down',an)}catch{break}
ln=await il()}
if(!tg)break
await ck(tg)}
cho=R[B].name
for(let q=0;q<6&&!(pk=await dl());q++)await z()}}
if(!pk)return{options:op,note:'nopick'}
let QL=oo||+args.qty<2?[]:(await G.get({selector:'[class*=ount]'})).tree.split('\n'),qi=QL.findIndex(l=>/x value="\d/.test(l))
for(let n=+QL[qi]?.split('"')[1];n<+args.qty;n++){await ck(ID(QL[qi])+1);await z()}
if(!oo)for(let q of['','바로 ']){let i=await bf(q);i&&await ck(i);await z()}
let t=''
for(let i=0;i<12;i++){await z()
t=await sf(()=>tx('body'),'')
if(/주문 상품/.test(t)&&/총 결제 금액/.test(t))break}
let cm=t.match(/총 결제 금액\s*(?:\d+%)?\s*([\d,]+)\s*원/),cost=cm?+cm[1].replace(/,/g,''):null,tl=t.slice(t.indexOf('주문 상품')),sm=tl.match(/(\S+(?:\s*·\s*\S+)+)\s*\/\s*\d+개/)||t.match(/주문 상품 \d+개\s*(.+?)\s*\/\s*\d+개/),sel=sm?sm[1]:''
if(sm&&/·/.test(sm[1])){let b=tl.slice(0,tl.indexOf(sm[0])).trim().split(/\s+/),e=[];for(let i=b.length-1;i>=0&&!/_|^·$/.test(b[i])&&nz(b[i])&&ch(b[i]);i--)e.unshift(b[i]);if(e.length)sel=e.concat(sm[1]).join(' ')}
else if(sel){let b=sel.split(/\s+/),e=[];for(let i=b.length-1;i>=0&&(TK.includes(b[i].toLowerCase())||ch(b[i]));i--)e.unshift(b[i]);sel=e.join(' ')||b.pop()}
let pn=(A.match(/[A-Z][A-Z0-9]{5,}\s*$/)||[])[0]
if(sel&&pn&&!sel.includes(pn)&&(W(sel)||[0]).every(x=>TK.includes(x)))sel=A
if(cs(P(sel)))sel+=' '+A
if(KM&&nz(P(sel))==KM){sel+=' '+oz;op=op.map(o=>nz(o)==KM?o+' '+A:o)}
let ms=t.slice(t.lastIndexOf('결제 수단')).slice(0,400),methods='무신사머니 무신사페이 토스페이 카카오페이 페이코 네이버페이 카드'.split(' ').filter(n=>ms.includes(n))
if(!op.length)op=sel?[P(sel)]:[]
return{product_name:PN,cost,options:op,methods,selected:sel,chosen:cho||op[0]||'',lim:/1인당 최대 \d/.test(t),qty:+(tl.match(/\/\s*(\d+)개/)||[])[1]||null}
