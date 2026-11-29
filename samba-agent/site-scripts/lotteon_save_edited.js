const A=args||{};const name=String(A.name||'').trim().replace(/\*/g,'O');const addr=String(A.address||'').trim();
if(A.tab)await tabs.switch(String(A.tab));
const pe=t=>t.split('\n').map(l=>l.match(/^\[(\d+)\]\s+(\S+)(?:\s+"([^"]*)")?(?:\s+name=(\S+))?(?:\s+value="([^"]*)")?/)).filter(Boolean).map(m=>({id:+m[1],role:m[2],text:m[3]||'',name:m[4]||'',value:m[5]}));
const DSEL='[role=dialog]';// 라디오 name 이 deliveryAddress→memberDeliveryRadio 로 바뀌어 라디오0(2026-11-12) — 둘 다 받는다
const DN=/^(deliveryAddress|memberDeliveryRadio)$/;
// 화면 요소는 150개까지만 나온다 — 할인 창·배송지 220여 줄이 함께면 배송지 라디오가 잘렸다(2026-11-05 라디오0). '배송지' 글자로 걸러 읽고 name=deliveryAddress 라디오만 쓴다(앞쪽 줄이면 충분 — 덮어쓰는 칸은 둘째 줄)
let RQL='';
const RQ=async()=>{const t=String((await page.get({query:'배송지',interactive:true})).tree||'');const ls=t.split('\n');const D=pe(String((await page.get({selector:DSEL,interactive:true})).tree||''));const rc={};D.forEach(e=>{const k=e.role+(e.role==='button'||e.role==='radio'?':'+e.text.slice(0,6):'');rc[k]=(rc[k]||0)+1});RQL=ls.filter(l=>/radio/.test(l)).slice(0,3).join(' | ').slice(0,120)+' 총'+ls.length+' 창'+JSON.stringify(rc).slice(0,300);const all=pe(t).concat(D);return all.filter((e,i)=>e.role==='radio'&&DN.test(e.name)&&all.findIndex(x=>x.id===e.id)===i);};
const dl=async()=>pe((await page.get({selector:DSEL,interactive:true})).tree);
const s=pe((await page.get({query:'저장'})).tree).filter(e=>e.role==='button'&&e.text==='저장').pop();
if(!s)return{ok:false,note:'저장 버튼 없음'};
const ag=pe((await page.get({query:'수취인정보'})).tree).filter(e=>e.role==='checkbox').pop();
if(ag&&ag.value!=='on'){await page.click(ag.id);await sleep(400);}
await page.click(s.id);
try{await page.waitFor('선택완료',8000);}catch(e){await sleep(2500);}
await sleep(500);
const nm=x=>x.replace(/\s+/g,'');
const norm=nm(name);
const road=(addr.match(/[가-힣A-Za-z0-9.]+(?:로|길)\s*\d+(?:-\d+)?/)||[''])[0].replace(/\s+/g,'');
const words=addr.split(/\s+/).filter(Boolean);
const keys=words.filter((w,i)=>i>0&&!/\d/.test(w)&&!/(시|도|군|구)$/.test(w));
const okRow=seg=>(road&&seg.includes(road))||(keys.length>0&&keys.every(k=>seg.includes(nm(k))))||seg.includes(nm(addr));
const clean=n=>n.replace(/기본배송지$/,'').replace(/^기본배송지/,'');
const parseRows=txt=>{let t=txt.replace(/\s+/g,' ');const out=[];
let re=/(\S+)\s+수정\s+(?:삭제\s+)?\[(\d{5})\]\s+(.*?)\s+01\d-[\d*]{3,4}-[\d*]{4}/g;let m;
while((m=re.exec(t))){out.push({name:nm(clean(m[1])),seg:nm('['+m[2]+']'+m[3])});}
if(out.length)return out;
const hd=/배송지 선택\s+Checked/.test(t.slice(0,60));
re=/(\S+)\s+(?:기본배송지\s+)?\[(\d{5})\]\s+(.*?)\s+01\d-[\d*]{3,4}-[\d*]{4}/g;
while((m=re.exec(t))){out.push({name:nm(m[1]),seg:nm('['+m[2]+']'+m[3])});}
return hd?out.slice(1):out;};
const generic=x=>/^(기본)?배송지$/.test(x);
// 주문할인혜택 창(할인 라디오)이 같이 열려 있으면 배송지 라디오와 섞여 순서가 어긋났다(2026-11-05) — 배송지 라디오만 센다
const getRadios=L=>{const out=[];L.forEach((e,i)=>{if(e.role!=='radio'||(e.name&&!DN.test(e.name)))return;
let n=null;
if(!generic(e.text)){n=nm(e.text);}else{for(let j=i+1;j<L.length;j++){const x=L[j];if(x.role==='radio'||x.role==='button')break;if(x.role==='label'&&!generic(x.text)){n=nm(x.text);break;}}}
if(n===null)return;
if(!generic(e.text)&&!L.slice(i+1,i+5).some(x=>x.role==='button'&&x.text==='수정'))return;
out.push({id:e.id,text:n});});return out;};
let r=null,found=0,second=null,dbg='',radios0=false;
for(let k=0;k<8&&!r;k++){
if(k)await sleep(1000);
const radios=(await RQ()).map(e=>({id:e.id,text:generic(e.text)?null:nm(e.text)}));radios0=radios.length>0;
const tx=String((await page.get({selector:DSEL})).tree).split('PAGE TEXT:')[1]||'';
const rows=parseRows(tx);
// 원인 확인용(개인정보 없이 개수·일치 여부만) — 2026-11-05 '저장한 배송지 줄 없음' 반복
dbg=`라디오${radios.length}·줄${rows.length}·이름같은줄${rows.filter(x=>x.name===norm).length}·라디오이름일치${radios.filter((x,i)=>rows[i]&&x.text===rows[i].name).length}`;
const cands=[];
for(let i=0;i<radios.length&&i<rows.length;i++){
if(radios[i].text!==null&&radios[i].text!==rows[i].name)continue;
if(rows[i].name===norm){found++;if(okRow(rows[i].seg))cands.push(radios[i]);else if(i===(Number.isInteger(A.row_index)?A.row_index:2)&&!road)second=radios[i];}
}
// 라디오 글자가 고객 이름이 되고 '배송지' 글자 필터에 안 걸려 라디오0·줄 순서 어긋남(2026-11-12) — 이름이 하나뿐인 줄이면 그 라디오
if(!cands.length){const rr=rows.filter(x=>x.name===norm),rd=radios.filter(x=>x.text===norm);if(rr.length===1&&rd.length===1&&(okRow(rr[0].seg)||!road))cands.push(rd[0]);}
if(cands.length)r=cands[0];
// 지번 주소('…면 …리 123')는 롯데온이 도로명으로 바꿔 저장해 글자로 못 맞춘다(실기 2026-11-03 4101) — 방금 덮어쓴 둘째 줄이 이름까지 같으면 그 줄이다
else if(second&&k>=2)r=second;
}
// 저장하면 목록 창 없이 바로 주문서로 돌아가는 화면이 생겼다(2026-11-05 라디오0) — 주문서 배송지 칸을 직접 읽어 되돌려 준다
if(!found&&!radios0){const tx0=(String((await page.get({})).tree).split('PAGE TEXT:')[1]||'').replace(/\s+/g,' ');const m0=tx0.match(/(?:받는 분|배송지)\s+(?:배송지\s+)?(.{0,120}?)\s*(?:변경|배송지 선택하기|배송지 수정하기)/);const seg0=m0?nm(m0[1]):'';if(seg0&&seg0.includes(norm)&&okRow(seg0)){if(A.gift){let q=pe((await page.get({query:'빠른 선물'})).tree).find(e=>e.role==='checkbox');if(q&&q.value!=='on'){await page.click(q.id);await sleep(900);q=pe((await page.get({query:'빠른 선물'})).tree).find(e=>e.role==='checkbox');}if(!q||q.value!=='on')return{ok:false,note:'빠른 선물 못 켬'};return{ok:true,name,address:addr,gift:true,quick_gift:true};}return{ok:true,name,zip:(m0[1].match(/^\[(\d{5})\]/)||[])[1]||null,address:m0[1].replace(/^\[\d{5}\]\s*/,'').replace(/01\d[-\d*]+.*/,'').trim()};}}
if(!found)return{ok:false,note:'저장한 배송지 줄 없음('+dbg+')'};
if(!r){const wt=String((await page.get({selector:DSEL})).tree||'');const wl=String((await page.get({selector:DSEL,interactive:true})).tree||'').split(String.fromCharCode(10));return{ok:false,note:'검색창'+(/주소 검색/.test(wt)?1:0)+' 결과'+wl.filter(l=>/\[[0-9]{5}\]/.test(l)).length+' 사용'+wl.filter(l=>/"사용"/.test(l)).length+' 줄'+parseRows(wt.split('PAGE TEXT:')[1]||'').filter(x=>x.name===norm).map(x=>x.seg.slice(0,6)).join('/')+' '+dbg+' ¦ '+wl.filter(l=>!/dialog/.test(l)&&/[0-9]{5}|사용|검색/.test(l)).map(l=>l.trim().slice(0,70)).join(' ¦ ').slice(0,450)}}
await page.click(r.id);await sleep(600);
if(!(await RQ()).some(e=>e.id===r.id&&e.value==='on'))return{ok:false,note:'배송지 줄 선택 안 됨'};
// 선물 결제 직전 검증(사장님 2026-11-27): '빠른 선물'을 켜기 전에 목록에서 선택된 줄을 한 번 더 읽어 이름과 도로명 주소가 고객 것과 같은지 본다 — 다르면 켜지 않고 멈춘다
if(A.gift){const g1=(await RQ()).filter(e=>e.value==='on');const rd=(await RQ()).map(e=>({id:e.id,text:generic(e.text)?null:nm(e.text),value:e.value}));
const tx2=String((await page.get({selector:DSEL})).tree).split('PAGE TEXT:')[1]||'';const rw2=parseRows(tx2);
const ix=rd.findIndex(e=>e.value==='on');const row=ix>=0?rw2[ix]:null;
if(g1.length!==1||!row)return{ok:false,note:'선물 선택 줄 재확인 불가(선택 '+g1.length+'·줄 '+rw2.length+') — 빠른 선물 안 켬'};
if(row.name!==norm)return{ok:false,note:'선물 선택 줄 재확인: 이름 불일치 — 빠른 선물 안 켬'};
const dist=words.filter(w=>/(시|군|구)$/.test(w));
const addrOk=road?row.seg.includes(road):(dist.length>0&&dist.every(d=>row.seg.includes(nm(d))));
if(!addrOk)return{ok:false,note:'선물 선택 줄 재확인: '+(road?'도로명':'시군구')+' 주소 불일치 — 빠른 선물 안 켬'};}
const ok=pe((await page.get({query:'선택완료'})).tree).concat(pe((await page.get({query:'확인'})).tree)).filter(e=>e.role==='button'&&/^(선택완료|확인)$/.test(e.text))[0];
if(!ok)return{ok:false,note:'확인 버튼 없음'};
await page.click(ok.id);
try{await page.waitFor('빠른 선물',8000);}catch(e){await sleep(1800);}
if(A.gift){
let q=pe((await page.get({query:'빠른 선물'})).tree).find(e=>e.role==='checkbox');
if(q&&q.value!=='on'){await page.click(q.id);await sleep(900);q=pe((await page.get({query:'빠른 선물'})).tree).find(e=>e.role==='checkbox');}
if(!q||q.value!=='on')return{ok:false,note:'빠른 선물 못 켬'};
return{ok:true,name,address:addr,gift:true,quick_gift:true};
}
const txt=(String((await page.get({})).tree).split('PAGE TEXT:')[1]||'').replace(/\s+/g,' ');
const m=txt.match(/배송지\s+(?:배송지\s+)?(.{0,90}?)\s*변경/);
return{ok:!!m,name,zip:m?((m[1].match(/^\[(\d{5})\]/)||[])[1]||null):null,address:m?m[1].replace(/^\[\d{5}\]\s*/,'').replace(/01\d[-\d*]+.*/,'').trim():null,note:m?null:'주문서 배송지 못 읽음'};