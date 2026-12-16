"use strict";
const $ = (s, el = document) => el.querySelector(s);
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const nf = new Intl.NumberFormat("zh-CN",{minimumFractionDigits:2,maximumFractionDigits:2});
const num = (n, signed=false) => n==null ? "—" : (signed && n>0?"+":"")+nf.format(n);
const pct = (n,signed=false,d=2) => n==null ? "—" : (signed && n>0?"+":"")+(100*n).toFixed(d)+"%";
const sign = n => n>0?"up":n<0?"down":"";
const paint = (value, label) => `<span class="${sign(value)}">${label}</span>`;
const dot = color => `<i class="dot" style="background:${color}"></i>`;
const chip = (text,kind="neutral") => `<span class="tag ${kind}">${esc(text)}</span>`;
const time = date => date ? esc(date.slice(5,16).replace("T"," ")) : "暂无";
const dayLabel = date => date ? date.slice(5).replace("-","/") : "待定";
const empty = label => `<div class="empty">${esc(label)}</div>`;
const sym = r => `<div class="security"><strong>${esc(r.name)}</strong><small>${esc(r.code)}</small></div>`;
const total = (rows,fn) => rows.reduce((x,r)=>x+fn(r),0);
const pages = {overview:"总览",positions:"持仓",activity:"交易",model:"模型",risk:"风险",health:"系统"};
const headings = {overview:"账户总览",positions:"持仓明细",activity:"交易记录",model:"模型观察",risk:"风险监测",health:"系统状态"};
const labels = {C1:"月度低价","C1-W":"周度低价",C2:"分层随机",C3:"模型过滤",B1:"中证转债",B2:"合格池等权"};
const paths = {
  overview:"M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z",
  positions:"M20 13a8.7 8.7 0 1 1-9-9v9z M14 2a9 9 0 0 1 8 8h-8z",
  activity:"M3 7h17l-4-4M21 17H4l4 4",
  model:"M3 19V5M3 19h18 M7 15l4-5 3 2 6-8 M16 4h4v4",
  risk:"M12 2l8 3v6q0 7-8 11-8-4-8-11V5zM12 7v5m0 4v.1",
  health:"M1 12h5l4-9 4 18 4-9h5",
  refresh:"M20 6v5h-5 M4 18v-5h5 M5 8a8 8 0 0 1 15 3 M19 16a8 8 0 0 1-15-3",
  calendar:"M4 5h16v16H4z M4 10h16 M8 3v4 M16 3v4",
  cash:"M4 7V5a2 2 0 0 1 2-2h12v4 M4 7h16v13H4z M20 11h-5v5h5",
  arrow:"M5 12h14 M14 7l5 5-5 5", next:"M9 6l6 6-6 6",
  search:"M11 4a7 7 0 1 0 .01 0 M16 16l5 5",
  down:"M4 5v14h16 M7 8l4 4 3-3 6 7m0-5v5h-5",
  check:"M4 12l5 5L20 6", close:"M6 6l12 12M6 18L18 6",
  x:"M7 10l5 5 5-5", clock:"M12 2a10 10 0 1 0 .01 0 M12 6v6l4 2",
};
const icon = (k,size=18) => `<svg aria-hidden="true" width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round" stroke-linecap="round"><path d="${paths[k]}"/></svg>`;
const tones = ["#3763eb","#19a79b","#ebb052","#8777d6","#83a4e4","#de849b","#9aabba"];
const colors = {selected:"#325ee7",B1:"#8996ae",B2:"#e7a23b"};
const filter = {search:"",sort:"weight",desc:true,history:"all",scope:"one",model:"recent",chart:"rate",limit:40};
let data,health,page="overview",kind="C1",capital=20,loaded=false,toastTimer;
const id = (k=kind,c=capital) => k+"-"+c+"k";
const current = () => data.accounts[id()];
const kindOf = key => key.slice(0,key.lastIndexOf("-"));
const allCandidates = () => Object.keys(data.accounts).filter(k=>k.startsWith("C"));
const allPending = () => allCandidates().flatMap(k=> data.accounts[k].pending.map(r=>({...r,account:k})));
const activeModel = () => filter.model==="effective" ? data.models.find(x=>x.day===data.signal) : data.models[0];
const matches = row => !filter.search || [row.code,row.name,row.industry,row.account,row.reason].some(v=>String(v??"").toLowerCase().includes(filter.search.toLowerCase()));
const btn = (name,text,extra="") => `<button class="link" data-page="${name}" ${extra}>${text} ${icon("arrow",16)}</button>`;
const account = k=> `<code>${esc(k)}</code>`;
const tabs = (key,items,selected) => `<div class="switch">${Object.entries(items).map(([v,t])=>`<button data-${key}="${v}" aria-pressed="${v===selected}">${t}</button>`).join("")}</div>`;
const head = (title,action="",aside="") => `<div class="panelhead"><h2>${title}${aside?`<small>${aside}</small>`:""}</h2>${action}</div>`;
const panel = (contents,style="")=>`<section class="panel ${style}">${contents}</section>`;
const footnote = s=>`<div class="note">${s}</div>`;
const keyval = (k,v,small="")=>`<div class="kv"><span>${esc(k)}</span><strong>${v}</strong>${small?`<small>${small}</small>`:""}</div>`;
const search = text => `<label class="search">${icon("search",16)}<input id="search" type="search" autocomplete="off" value="${esc(filter.search)}" placeholder="${esc(text)}" aria-label="${esc(text)}"></label>`;
const row = cells=>`<tr>${cells.map(c=>`<td>${c}</td>`).join("")}</tr>`;
function table(headers,rows,style="",msg="暂无记录"){
  return rows.length?`<div class="scroll"><div class="swipe">向左滑动查看更多 →</div><table class="${style}"><thead><tr>${headers.map(h=>`<th>${h}</th>`).join("")}</tr></thead><tbody>${rows.join("")}</tbody></table></div>`:empty(msg);
}
function toast(message){
  const n=$("#notice");
  n.textContent=message;n.hidden=false;
  clearTimeout(toastTimer);toastTimer=setTimeout(()=>n.hidden=true,3200);
}
function metrics(items){
  return `<div class="meters">${items.map(([label,value,note,ico],i)=>`<article class="meter ${i===0?"emphasis":""}"><div class="label">${label} ${icon(ico,19)}</div><div class="number">${value}</div><div class="meta">${note}</div></article>`).join("")}</div>`;
}
function toolbar(){
  const day = new Date(data.through+"T00:00:00+08:00");
  const weekday=new Intl.DateTimeFormat("zh-CN",{weekday:"short",timeZone:"Asia/Shanghai"}).format(day);
  const menu=`<div class="select"><select aria-label="选择模拟策略" id="strategy">${["C1","C1-W","C2","C3"].map(k=>`<option ${kind===k?"selected":""} value="${k}">${k} · ${labels[k]}</option>`).join("")}</select>${icon("x",16)}</div>`;
  const controls=(page==="health"||(page==="activity"&&filter.scope==="all"))?"":`<div class="controls">${page==="model"?"":menu}${tabs("capital",{20:"2 万",40:"4 万"},String(capital))}</div>`;
  return `<div><h1>${headings[page]}</h1><div class="date">${icon("calendar",15)}${esc(data.through)} ${weekday}收盘 <i></i> 前向第 ${data.days.length} 个交易日</div></div>${controls}`;
}

function summary(){
  const a=current(),excess=a.cumulative-data.accounts[id("B1")].cumulative;
  return metrics([
    ["总资产（元）",num(a.nav),`现金 ${num(a.cash)} <i></i> 仓位 ${pct(1-a.cash/a.nav,false,1)}`,"cash"],
    ["今日盈亏（元）",paint(a.pnl,num(a.pnl,true)),`日收益 ${paint(a.daily,pct(a.daily,true))}`,"activity"],
    ["累计收益率",paint(a.cumulative,pct(a.cumulative,true)),`相对 B1 ${paint(excess,num(100*excess,true)+" 个百分点")}`,"model"],
    ["最大回撤",pct(a.drawdown),`持仓 ${a.count} 只 <i></i> 初始本金 ${capital/10} 万元`,"down"]
  ]);
}
function values(k){
  const series=data.series[id(k)],start=capital*1000;
  let high=start;
  return series.map(([v])=>{
    high=Math.max(high,v);
    return filter.chart==="nav"?v:filter.chart==="dd"?100*(1-v/high):100*(v/start-1);
  });
}
function spark(k){
  const points=data.series[id(k)].map(s=>s[0]);
  const hi=Math.max(...points),lo=Math.min(...points);
  const xy=points.map((v,i)=>[2+i*64/Math.max(1,points.length-1),23-20*(hi===lo ? .5 : (v-lo)/(hi-lo))].join(","));
  return `<svg viewBox="0 0 68 26" class="spark ${sign(points.at(-1)-capital*1000)}" aria-hidden="true"><polyline points="${xy.join(" ")}" stroke="currentColor" stroke-width="1.8" fill="none" stroke-linejoin="round" stroke-linecap="round"/></svg>`;
}
function contrast(){
  const rows=Object.entries(labels).map(([k,label])=>{
    const a=data.accounts[id(k)],isBase=k.startsWith("B");
    const text=`<strong>${k}</strong><span>${label}</span>`;
    return `<div class="peer ${k===kind?"picked":""} ${k==="B1"?"base":""}">
      ${isBase?`<div>${text}</div>`:`<button class="choice" data-kind="${k}" aria-label="切换到${k}">${text}</button>`}
      ${spark(k)}<b>${paint(a.cumulative,pct(a.cumulative,true))}</b><span>${pct(a.drawdown)}</span></div>`;
  }).join("");
  return panel(head("策略对比",chip(capital/10+" 万本金","soft"))+`<div class="peers"><div class="peer small"><div>组合</div><span>走势</span><b>累计收益</b><span>最大回撤</span></div>${rows}</div>`,"compare");
}
function chartPanel(){
  return panel(head("净值走势",tabs("chart",{rate:"收益率",nav:"资产",dd:"回撤"},filter.chart))+
    `<div class="legend">${[[colors.selected,kind],[colors.B1,"B1 中证转债"],[colors.B2,"B2 合格池"]].map(([c,n])=>`<span>${dot(c)}${n}</span>`).join("")}</div>
     <div id="plot" tabindex="0" role="img" aria-label="策略及两项基准的历史曲线，可用左右方向键查看每日数值"></div>`,"graph");
}

function drawChart(){
  const el=$("#plot");if(!el||!el.clientWidth)return;
  const w=el.clientWidth,h=el.clientHeight,dates=data.days;
  const nav=filter.chart==="nav",L=nav?64:47,R=20,T=12,B=29;
  const keys=[kind,"B1","B2"],palette=[colors.selected,colors.B1,colors.B2],series=keys.map(values);
  const all=series.flat(),lo=Math.min(...all,nav?capital*1000:0),hi=Math.max(...all,nav?capital*1000:0);
  const range=hi-lo||1, rough=range/4,order=10**Math.floor(Math.log10(rough));
  const step=([1,1.25,1.5,2,2.5,3,4,5,6,7.5,8,10].find(x=>x*order>=rough)||10)*order;
  let bottom=Math.floor(lo/step)*step,top=Math.ceil(hi/step)*step;
  if(top===bottom){top+=2*step;bottom-=2*step;}
  const x=i=>L+(w-L-R)*(dates.length>1?i/(dates.length-1):.5);
  const y=v=>T+(h-T-B)*(top-v)/(top-bottom);
  const precision=step>=1?1:Math.min(5,Math.max(1,Math.ceil(-Math.log10(step))+1));
  const fmt=v=>nav?num(v):num(v,true)+"%";
  let svg=`<svg width="${w}" height="${h}" viewBox="0 0 ${w} ${h}" aria-hidden="true"><defs><linearGradient id="shade" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="#3c65f0" stop-opacity=".15"/><stop offset="100%" stop-color="#3c65f0" stop-opacity=".012"/></linearGradient></defs>`;
  for(let i=0;i<=Math.round((top-bottom)/step);i++){
    const v=top-i*step;
    const label=nav?Math.round(v).toLocaleString("zh-CN"):(Math.abs(v)<1e-8?"0":v.toFixed(precision).replace(/(\.\d*?)0+$/,"$1").replace(/\.$/,""))+"%";
    svg+=`<line x1="${L}" x2="${w-R}" y1="${y(v)}" y2="${y(v)}" stroke="${Math.abs(v)<1e-8?"#cbd4e6":"#e7ecf4"}" stroke-dasharray="4 4"/><text x="${L-9}" y="${y(v)+4}" text-anchor="end">${label}</text>`;
  }
  const ticks=Math.min(dates.length,Math.max(3,Math.floor((w-L)/62)));
  for(let t=0;t<ticks;t++){
    const i=ticks===1?0:Math.round(t*(dates.length-1)/(ticks-1));
    svg+=`<text x="${x(i)}" y="${h-4}" text-anchor="middle">${dayLabel(dates[i])}</text>`;
  }
  for(const k of [1,2,0]){
    const line=series[k].map((v,i)=>`${i?"L":"M"}${x(i).toFixed(2)},${y(v).toFixed(2)}`).join(" ");
    if(!k)svg+=`<path d="${line} L${x(dates.length-1)},${h-B} L${x(0)},${h-B}Z" fill="url(#shade)"/>`;
    svg+=`<path d="${line}" stroke="${palette[k]}" fill="none" stroke-width="${k===0?2.8:1.9}" stroke-linejoin="round" ${k===1?'stroke-dasharray="5,4"':""}/>`;
    series[k].forEach((v,i)=>{
      if(i===dates.length-1||dates.length<=10)
        svg+=`<circle cx="${x(i)}" cy="${y(v)}" r="${k===0?3.8:3}" fill="${palette[k]}" stroke="white" stroke-width="1.5"/>`;
    });
  }
  el.innerHTML=svg+'<g id="hover"></g></svg><div class="tooltip" hidden></div>';
  let idx=dates.length-1;
  const tip=$(".tooltip",el),pointer=$("#hover",el);
  function display(i){
    idx=Math.max(0,Math.min(dates.length-1,i));
    const offset=x(idx);
    pointer.innerHTML=`<line x1="${offset}" x2="${offset}" y1="8" y2="${h-B}" stroke="#8797ad"/>`+series.map((s,j)=>`<circle cx="${offset}" cy="${y(s[idx])}" r="4" fill="${palette[j]}" stroke="white" stroke-width="2"/>`).join("");
    tip.innerHTML=`<strong>${esc(dates[idx])}</strong>`+keys.map((k,j)=>`<div>${dot(palette[j])}${k} <b>${fmt(series[j][idx])}</b></div>`).join("");
    tip.hidden=false;tip.style.left=Math.max(0,Math.min(w-160,offset>w/2?offset-173:offset+12))+"px";
  }
  el.onpointermove=el.onpointerdown=e=>display(Math.round((e.clientX-el.getBoundingClientRect().left-L)/(w-L-R)*(dates.length-1)));
  el.onpointerleave=el.onblur=()=>{tip.hidden=true;pointer.innerHTML=""};
  el.onkeydown=e=>{if(["ArrowLeft","ArrowRight"].includes(e.key)){e.preventDefault();display(idx+(e.key==="ArrowLeft"?-1:1));}};
}

function allocation(){
  const a=current(),m=new Map();
  for(const h of a.positions)m.set(h.industry,(m.get(h.industry)||0)+h.weight);
  let shares=[...m].sort((a,b)=>b[1]-a[1]);
  if(shares.length>5)shares=shares.slice(0,5).concat([["其他行业",total(shares.slice(5),v=>v[1])]]);
  shares.push(["现金",a.cash/a.nav]);
  let angle=0;
  const bands=shares.map(([name,v],i)=>{
    const c=i===shares.length-1?"#e1e7f2":tones[i],start=angle;angle+=v*360;
    return {name,v,c,range:`${c} ${start}deg ${angle}deg`};
  });
  return panel(head("资产分布",btn("positions","持仓明细"))+`<div class="allocation">
    <div class="donut" style="background:conic-gradient(${bands.map(x=>x.range).join(",")})"><div><strong>${a.count}<small> 只</small></strong><span>收盘持仓</span></div></div>
    <div class="slices">${bands.map(x=>`<div>${dot(x.c)}${esc(x.name)}<b>${pct(x.v,false,1)}</b></div>`).join("")}</div></div>`);
}
function action(r){
  const buy=r.side==="buy";
  return chip((r.carry?"续挂":r.type==="fills"?"已":"待")+(buy?"买":"卖"),buy?"rose":"green");
}
function upcoming(){
  const orders=allPending(),n=orders.filter(r=>r.side==="buy").length;
  return panel(head("下一交易日",btn("activity","查看交易", 'data-scope="all" data-history="pending"'),esc(data.next||"开盘待定"))+
    `<div class="hintline">全部模拟账户 <b>${n}</b> 笔待买 · <b>${orders.length-n}</b> 笔待卖，待开盘撮合</div>`+
    table(["账户","转债","方向","手数","原因"],orders.slice(0,5).map(r=>row([account(r.account),sym(r),action(r),r.lots+" 手",esc(r.reason)])),"pending","暂无待执行指令")+
    (orders.length>5?`<div class="more">${btn("activity",`查看全部 ${orders.length} 笔挂单`,'data-scope="all" data-history="pending"')}</div>`:""));
}
function alertsByBond(){
  const out=new Map();
  for(const key of allCandidates()){
    for(const holding of data.accounts[key].positions){
      const w=holding.watch;
      if(!w||!(w.lowSince||w.lossSince))continue;
      if(!out.has(holding.code))out.set(holding.code,[]);
      out.get(holding.code).push({...holding,account:key});
    }
  }
  return [...out.values()].sort((a,b)=>Number(!!b[0].watch.lowSince)-Number(!!a[0].watch.lowSince)||a[0].code.localeCompare(b[0].code));
}
function watchView(detail=false){
  if(data.watchVersion!==1)return "";
  const groups=alertsByBond();
  const count=new Set(groups.flat().map(r=>r.account)).size;
  const title=`${groups.length} 只转债 · ${count} 个账户`;
  if(!detail){
    if(!groups.length)return "";
    const names=groups.slice(0,3).map(g=>esc(g[0].name)).join("、")+(groups.length>3?" 等":"");
    return `<button data-page="risk" class="warnbox" aria-label="单券预警 ${title}，查看详情"><span>${icon("risk")} <strong>单券预警　${title}</strong> ${names}</span>${icon("next")}</button>`;
  }
  return panel(head("单券预警",chip(title,groups.length?"amber":"neutral"),"全部模拟账户")+
    (groups.length?groups.map(rows=>{
      const top=rows[0],fresh=top.watch.asOf===data.through;
      return `<div class="watch-group"><div class="between">${sym(top)} <b>${fresh?"收盘 "+top.mark.toFixed(3)+" 元":"无有效收盘 · 保留上次提示"}</b></div>`+
        table(["账户","手数","含费成本","含息损益","收益率","触发条件及起始日"],rows.map(r=>{
          const w=r.watch;
          const info=(w.lowSince?chip("低于 90 元 · "+esc(w.lowSince),"amber"):"")+(w.lossSince?chip("亏损 ≥ 10% · "+esc(w.lossSince),"rose"):"");
          return row([account(r.account),r.lots,r.cost.toFixed(4),paint(w.net,num(w.net,true)),paint(w.rate,pct(w.rate,true)),info]);
        }),"book")+"</div>";
    }).join(""):empty("暂无单券预警"))+
    footnote("按有效收盘价和剩余持仓的含费成本核对，收益包含归属该持仓的税后票息。仅提醒，不生成卖单。"));
}
function overview(){
  return summary()+watchView()+`<div class="split">${chartPanel()}${contrast()}${upcoming()}${allocation()}</div>`;
}
function positions(){
  const a=current();
  const floating=total(a.positions,h=>h.floating);
  return panel(head("收盘持仓",search("搜索转债、代码或行业"),a.count+" 只")+
    `<div class="strip">${keyval("持仓市值",num(a.nav-a.cash))}${keyval("浮动盈亏",paint(floating,num(floating,true)))}${keyval("仓位",pct(1-a.cash/a.nav))}${keyval("可用现金",num(a.cash))}</div>
    <div id="list"></div>`+footnote("成本按买入含佣金的加权均价计算。卖出按比例移除成本。浮动盈亏不含票息、已实现盈亏和未来卖出费用。"));
}
function holdingTable(){
  const rows=current().positions.filter(matches).sort((a,b)=>(filter.desc?-1:1)*(a[filter.sort]-b[filter.sort]));
  const sortable=(key,title)=>`<button data-sort="${key}">${title} ${filter.sort===key?(filter.desc?"↓":"↑"):"↕"}</button>`;
  return table(["转债",sortable("weight","权重"),sortable("floating","浮动盈亏"),"含息收益率","手数","买入成本","收盘价","市值","行业","评级","转股溢价率"],
    rows.map(r=>row([sym(r),pct(r.weight),paint(r.floating,num(r.floating,true)),paint(r.watch?.rate,pct(r.watch?.rate,true)),r.lots,r.cost.toFixed(3),r.mark.toFixed(3),num(r.value),
      esc(r.industry),esc(r.rating),r.premium==null?"—":num(r.premium)+"%"])),"book","未找到持仓");
}
function activity(){
  const items=data.activity.filter(r=>r.type==="fills"&&(filter.scope==="all"||r.account===id()));
  const p=allPending().filter(r=>filter.scope==="all"||r.account===id());
  return panel(head("交易流水",tabs("scope",{one:"当前账户",all:"全部账户"},filter.scope))+
    `<div class="strip">${keyval("累计模拟成交",items.length+" 笔")}${keyval("累计佣金",num(total(items,r=>r.fee)))}${keyval("累计滑点",num(total(items,r=>r.slippage)))}${keyval("待执行",p.length+" 笔")}</div>
    <div class="filters">${tabs("history",{all:"全部",pending:"挂单",fills:"成交",missed:"未成交",flows:"现金流"},filter.history)}${search("搜索转债、账户或原因")}</div>
    <div id="list"></div>`+footnote("挂单是下一开盘窗口的模拟指令。实际成交价已含滑点，佣金另扣。下方仅列候选模拟账户，不含指数与等权基准。"));
}
function trades(){
  const past=[...data.activity].reverse();
  const items=[...allPending().map(r=>({...r,day:data.next,type:"pending"})),...past]
    .filter(r=>(filter.scope==="all"||r.account===id())&&(filter.history==="all"||filter.history===r.type)&&matches(r));
  const html=table(["转债","状态","账户","执行窗口","手数","成交价","佣金","滑点","金额","原因 / 处理","信号日"],
    items.slice(0,filter.limit).map(r=>row([sym(r),r.type==="flows"?chip(r.kind,"soft"):r.type==="missed"?chip("未成交"+(r.side==="buy"?" · 买":" · 卖"),"amber"):action(r),
      account(r.account),esc(r.day||"待定"),r.lots??"—",r.price==null?"—":r.price.toFixed(6),num(r.fee),num(r.slippage),num(r.amount),
      esc(r.reason||(r.estimated?"估算":"—")),esc(r.signal||"—")])),"book","没有符合条件的记录");
  return html+(items.length>filter.limit?`<div class="more"><button class="link" data-more="1">继续查看（剩余 ${items.length-filter.limit} 条）</button></div>`:"");
}

function model(){
  const m=activeModel(),ic=data.ic.filter(r=>r.signal==="model_score"&&r.value!=null);
  const c=data.comparisons.filter(r=>r.candidate===id("C3")).at(-1);
  const compare=`<div class="strip">${keyval("C3 相对 C1",paint(c.difference,num(c.difference*100,true)+" 点"),num(c.net_yuan_difference,true)+" 元")}${keyval("持仓重叠",pct(c.overlap),"有仓日均值")}${keyval("避开亏损",paint(c.avoided_loss,num(c.avoided_loss*100,true)+" 点"),"被过滤券")}${keyval("错过收益",paint(c.missed_profit,num(c.missed_profit*100,true)+" 点"),"被过滤券")}</div>`;
  const icTable=table(["周末","有效券数","模型 Rank IC","价格 Rank IC"],
    [...data.ic].reverse().filter(r=>r.signal==="model_score").map(r=>{
      const price=data.ic.find(v=>v.signal==="price_score"&&v.day===r.day);
      return row([esc(r.day),r.pairs,r.value==null?chip("待观察"):r.value.toFixed(4),price?.value==null?"—":price.value.toFixed(4)]);
    }),"","暂无完整周截面");
  return panel(head("LightGBM · C3 月度过滤",chip((c.complete?"已结月":"月中观察")+" · "+c.month,"soft"))+
    `<p class="intro">上次调仓信号日 <strong>${esc(data.signal)}</strong>。C3 剔除模型分最低的 30%（向下取整），再按 C1 排序。每周打分用于观察，只有调仓日的过滤会影响挂单。</p>`+compare+
    footnote(`百分点按各账户月初资产折算，包含独有持仓与共同券数量差异。当前结果不足以单独证明过滤带来的因果收益。`))+
    `<div class="halves">${panel(head("周度秩相关",chip(ic.length+" 个有效周"))+icTable+footnote("使用下一周的可执行开盘收益。没有完整的进出价格时显示待观察。"))}
    ${panel(head("打分分布",data.models.length>1?tabs("model",{recent:"最近截面",effective:"调仓时"},filter.model):"")+
      `<div class="strip compact">${keyval("合格池",m.eligible+" 只")}${keyval(filter.model==="recent"&&m.day!==data.signal?"末尾组":"调仓剔除",m.rejected+" 只")}${keyval("保留",m.eligible-m.rejected+" 只")}</div>`+
      histogram(m.scores)+footnote(`${esc(m.day)} · 分数代表相对排序，不代表收益率。橙色为末尾组。`))}</div>`+
    panel(head("逐券模型分",search("搜索转债、代码或行业"),esc(m.day))+'<div id="list"></div>');
}
function histogram(scores){
  if(!scores.length)return empty("暂无模型分");
  const min=scores.at(-1).score,max=scores[0].score;
  const bins=Array.from({length:14},()=>[0,0]);
  for(const r of scores)bins[Math.min(13,Math.floor((r.score-min)/(max-min||1)*14))][r.rejected?0:1]++;
  const unit=100/Math.max(1,...bins.map(([a,b])=>a+b));
  return `<div class="hist">${bins.map(([a,b])=>`<div title="${a+b} 只"><i style="height:${b*unit}%"></i><b style="height:${a*unit}%"></b></div>`).join("")}</div>
    <div class="hist-label"><span>${min.toFixed(4)}</span><span>${max.toFixed(4)}</span></div>`;
}
function modelTable(){
  const m=activeModel();
  return table(["排名","转债","模型分",m.day===data.signal?"调仓过滤":"观察分组","收盘价","转股溢价率","行业"],
    m.scores.map((r,i)=>matches(r)?row([i+1,sym(r),r.score.toFixed(6),r.rejected?chip(m.day===data.signal?"剔除":"末尾组","amber"):chip(m.day===data.signal?"保留":"前段组","soft"),r.close?.toFixed(3)??"—",r.premium==null?"—":num(r.premium)+"%",esc(r.industry)]):"").filter(Boolean));
}
function risk(){
  const a=current();
  const rows=[...a.positions].sort((x,y)=>y.flags.length-x.flags.length||y.weight-x.weight);
  const flagged=rows.filter(r=>r.flags.length);
  const exits=a.pending.filter(o=>o.side==="sell");
  return watchView(true)+`<div class="split">${panel(head("持仓风险",chip(a.stopped?"安全停止":"模拟中",a.stopped?"rose":"green"))+
    `<div class="strip compact">${keyval("需关注",flagged.length+" 只")}${keyval("单券最高权重",pct(Math.max(0,...rows.map(r=>r.weight))))}${keyval("已挂卖单",exits.length+" 笔")}</div>`+
    (flagged.length?flagged.map(r=>`<div class="flag">${sym(r)}<span>${esc(r.flags.join(" · "))}</span>${exits.some(t=>t.code===r.code)?chip("已挂卖单","amber"):chip("暂无卖单")}</div>`).join(""):empty("本账户没有触发持仓提示"))+
    footnote("价格超出选券范围不等于即时卖出。实际执行以封存挂单和次日模拟成交为准。"))}${allocation()}</div>`+
    panel(head("逐券风险明细",search("搜索转债、代码或行业"))+'<div id="list"></div>'+
    footnote("剩余年限按收盘截面计算，强赎栏只显示已归档状态。空值不代表没有风险。"));
}
function riskTable(){
  const a=current(),rows=[...a.positions].filter(matches).sort((x,y)=>y.flags.length-x.flags.length||y.weight-x.weight);
  return table(["转债","评级","转债价格","距到期","余额（亿元）","赎回公告状态","持仓提示"],
    rows.map(r=>row([sym(r),esc(r.rating),r.mark.toFixed(3),r.years==null?"—":r.years.toFixed(2)+" 年",num(r.remaining),esc(r.call||"—"),r.flags.map(x=>chip(x,"amber")).join(" ")||"—"])),"book");
}
function serviceIssues(){
  const stale=Date.now()-Date.parse(health.at)>20*60*1000;
  const out=health.through!==data.through||health.revision!==data.revision;
  const failed=health.incidents.length||health.sendErrors||health.auditErrors||health.publicFailures||health.jobs.some(j=>j.status==="failed");
  const probeLate=!health.probe||Date.now()-Date.parse(health.probe)>30*3600000;
  return stale?"状态更新延迟":out?"账本待同步":failed?"运行需复核":health.pending?"等待估值":probeLate?"权限待核实":!Object.values(health.apis).every(Boolean)?"接口异常":"运行正常";
}
function healthPage(){
  const h=health,q=data.quality,ok=Object.values(h.apis).filter(Boolean).length;
  const programs={daily:["每日收盘","每天 18:00"],weekly:["周检查","周一至周五 20:00"],monthly:["月报","每月首个周末 10:00"],registration:["签署核验","工作日定时"]};
  const backup=h.reserve,daysToExpiry=h.estimated?Math.round((Date.parse(h.estimated)-Date.parse(h.at.slice(0,10)))/86400000):null;
  const probe=Object.entries(h.apis).map(([k,v])=>`<span>${chip(k,v?"green":"rose")}</span>`).join("");
  const jobs=h.jobs.map(j=>row([esc(programs[j.kind]?.[0]||j.kind),esc(programs[j.kind]?.[1]||"—"),time(j.at),
    j.status==="ok"?chip("正常","green"):chip(({failed:"失败",running:"运行中",skipped:"跳过",waiting:"等待"})[j.status]||"待核实","amber")]));
  const matched=h.matched.length&&h.matched.every(m=>m.passed);
  return metrics([
      ["账户日核验",q.checks+" / "+q.accounts,"B1 基准 "+q.b1+" 条","check"],
      ["行情双源核对",matched?h.matched[0].count+" 只":"待核实",h.matched.length+" 份对账回执","model"],
      ["飞书待重试",String(h.sendErrors+h.queued),"上次投递 "+time(h.lastSent),"activity"],
      ["未恢复事件",String(h.incidents.length),"等待估值 "+h.pending+" 天","health"]
    ])+`<div class="halves">${panel(head("任务调度",chip("北京时间"))+table(["任务","计划","最近执行","结果"],jobs)+footnote("周检查仅在该周最后一个实际交易日生成周报。估值尚未就绪时延后封存。"))}
      ${panel(head("Tushare 主源",chip(ok+" / "+Object.keys(h.apis).length+" 可读",ok===11?"green":"amber"))+
        `<div class="api">${probe}</div><p class="intro">权限探测 ${time(h.probe)} · 备用凭据通过 ${h.alternate} 项。</p>`+
        footnote(`预计到期日 ${esc(h.estimated||"未知")}${daysToExpiry!=null&&daysToExpiry<=7?"，需确认续期情况":""}。当前可读不代表到期后仍有权限。`))}</div>`+
    panel(head("备用数据源",chip(backup.excluded?"摘牌已复核":backup.retrospective?"历史复核":backup.ready?"已归档":backup.date?"分项检查":"等待采集",backup.ready?"green":"amber"))+
      `<div class="strip">${keyval("最近交易日",esc(backup.date||"—"))}${keyval("转债行情",backup.bonds??"—")}${keyval("正股行情",backup.equities??"—")}${keyval("指数行情",backup.indices??"—")}</div>`+
      footnote(`与主源核对 ${backup.verified??"—"} 条，差异 ${backup.divergences??"—"} 条。${backup.excluded?esc(backup.excluded)+" 只正股对应的转债已摘牌，未补造报价，该批次正股不作自动接续。":""}${q.stockReserve?"本期正股日线已实际采用三源备份。":"本期未使用三源正股备份。"}历史复核与低精度指数仅供核对。`))+
    panel(head("数据质量",chip("截至 "+data.through))+
      `<div class="strip">${keyval("合格转债",q.eligible+" 只")}${keyval("余额未知",q.f4_unknown.length+" 只")}${keyval("未决终止",q.unresolved_delist.length+" 只")}${keyval("随机对照",q.random.toLocaleString()+" 组")}</div>`+
      footnote(`余额待核 ${esc(q.f4_review.join("、")||"无")} · 累计 ${q.fills} 笔成交（含 B2） · 核验时间 ${time(q.audit)} · 快照 ${esc(data.source.slice(0,12))}`));
}

function markScrolling(){
  document.querySelectorAll(".scroll").forEach(el=>{
    el.classList.toggle("can-scroll",el.scrollWidth>el.clientWidth+1);
  });
}
function repaintList(){
  const list=$("#list");
  if(list)list.innerHTML=({positions:holdingTable,activity:trades,model:modelTable,risk:riskTable})[page]();
  markScrolling();
}
function navigate(next,reset=true){
  if(!Object.hasOwn(pages,next))next="overview";
  if(reset){filter.search="";filter.limit=40;}
  page=next;
  if(location.hash.slice(1)!==page)history.replaceState(null,"","#"+page);
  render();
  window.scrollTo(0,0);
}
function render(){
  if(!data)return;
  document.title=headings[page]+" · 转债观察";
  $("#nav").innerHTML=Object.entries(pages).map(([k,n])=>`<button data-page="${k}" ${k===page?'aria-current="page"':""}>${icon(k,17)}${n}</button>`).join("");
  $("#toolbar").innerHTML=toolbar();
  const state=serviceIssues();
  $("#status").innerHTML=`<i class="led ${state==="运行正常"?"":"warn"}"></i>${state}`;
  $("#view").innerHTML=({overview,positions,activity,model,risk,health:healthPage})[page]();
  $("#view").setAttribute("aria-busy","false");
  $("#footer").innerHTML=`<span>仅供前向模拟观察 · 只读账本 · 北京时间</span><span>状态更新 ${time(health.at)} · ${esc(data.revision)}</span>`;
  repaintList();
  requestAnimationFrame(drawChart);
}
async function fetchRecord(name){
  const response=await fetch(name+".json",{cache:"no-store",credentials:"same-origin"});
  if(!response.ok)throw new Error(String(response.status));
  const item=await response.json();
  if(item.version!==1)throw new Error("bad version");
  return item;
}
async function refresh(manual=false){
  if($("#refresh").disabled)return;
  const warning=$("#warning");
  $("#refresh").disabled=true;
  try{
    const nextHealth=await fetchRecord("health");
    const nextData=!data||manual||data.through!==nextHealth.through||data.revision!==nextHealth.revision?await fetchRecord("snapshot"):data;
    const changed=nextData!==data;
    data=nextData;health=nextHealth;
    warning.hidden=true;
    if(!loaded){
      navigate(location.hash.slice(1));
      loaded=true;
    }else if(changed||page==="health"){
      render();
    }else{
      const state=serviceIssues();
      $("#status").innerHTML=`<i class="led ${state==="运行正常"?"":"warn"}"></i>${state}`;
    }
    if(manual)toast("已同步至 "+data.through+" 收盘");
  }catch(error){
    warning.hidden=false;
    warning.textContent="数据更新失败，请检查连接或登录状态后刷新。"+(data?"当前仍显示上次快照。":"");
    $("#status").innerHTML='<i class="led warn"></i>连接异常';
    if(!data)$("#view").innerHTML=empty("暂无可用快照");
  }finally{$("#refresh").disabled=false;}
}
document.addEventListener("click",e=>{
  const b=e.target.closest("button");if(!b)return;
  const d=b.dataset;
  if(b.id==="refresh"){refresh(true);return;}
  if(d.kind)kind=d.kind;
  if(d.capital)capital=Number(d.capital);
  for(const key of ["chart","model","history","scope"])if(d[key])filter[key]=d[key];
  if(d.page){if(d.page==="activity"&&!d.scope){filter.history="all";filter.scope="one";}navigate(d.page);return;}
  if(d.sort){filter.desc=filter.sort===d.sort?!filter.desc:true;filter.sort=d.sort;repaintList();return;}
  if(d.more){filter.limit+=50;repaintList();return;}
  filter.limit=40;filter.search="";render();
});
document.addEventListener("input",e=>{
  if(e.target.id==="search"){filter.search=e.target.value.trim();filter.limit=40;repaintList();}
});
document.addEventListener("change",e=>{
  if(e.target.id==="strategy"){kind=e.target.value;filter.search="";filter.scope="one";filter.limit=40;render();}
});
window.addEventListener("hashchange",()=>navigate(location.hash.slice(1)));
window.addEventListener("resize",()=>{drawChart();markScrolling();});
document.addEventListener("visibilitychange",()=>{if(!document.hidden)refresh();});
setInterval(()=>{if(!document.hidden)refresh();},180000);
$("#refresh").innerHTML=icon("refresh");
refresh();
