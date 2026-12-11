"use strict";
const $ = id => document.getElementById(id);
const set = (id, value) => { $(id).textContent = value; };
const el = (tag, text, cls) => {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (cls) node.className = cls;
  return node;
};
const svg = (tag, attrs, parent, text) => {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [k,v] of Object.entries(attrs)) node.setAttribute(k,v);
  if (text != null) node.textContent = text;
  parent.append(node);
  return node;
};
const fmt = n => Number.isFinite(n) ? n.toLocaleString("ru", {maximumFractionDigits:5}) : "—";
const time = s => !Number.isFinite(s) ? "—" : s < 60 ? fmt(Math.round(s))+" с" : Math.floor(s/60)+" мин "+Math.floor(s%60)+" с";
const labels = {ideation:"Генерация гипотез",implementation:"Написание кода",evaluation:"Оценка результатов",knowledge:"Поиск знаний",training:"Обучение",feedback:"Обратная связь",verification:"Проверка",setup:"Подготовка",harness_setup:"Подготовка среды",lens_planning:"Планирование"};
const states = {running:"В работе",starting:"Запуск",done:"Завершено",failed:"Ошибка"};
const head = n => n.idea.split("\n").map(x=>x.trim()).find(x=>x && !x.startsWith("#")) || n.branch_name || "Без описания";
let selected, data, signature;
function list(id, items, fallback){
  $(id).replaceChildren(...(items.length ? items : [fallback]).map(x=>el("li",x)));
}
function bar(box,title,v,text){
  const row=el("div",null,"bar"), rail=el("div",null,"rail"), fill=el("div",null,"fill");
  fill.style.width=Math.max(0,Math.min(100,v||0))+"%"; rail.append(fill);
  row.append(el("span",title),rail,el("span",text,"val"));box.append(row);
}
function pick(id,open){
  selected=id;
  const n=data.nodes.find(x=>x.node_id===id);
  if(!n)return;
  set("selected","#"+id+" · "+n.state+" · Score "+fmt(n.score));
  set("idea",n.idea||"Описание отсутствует");
  if(open)$("detail").open=true;
  for(const g of $("graph").querySelectorAll("[data-id]"))
    g.firstChild.setAttribute("stroke",g.dataset.id===String(id)?"#a7e9bc":"#505f60");
}
function graph(nodes){
  const box=$("graph");box.replaceChildren();
  if(!nodes.length){box.append(el("p","Пока нет записанных гипотез","empty"));set("selected","Гипотеза");set("idea","");return;}
  const positions=new Map(), byId=new Map(nodes.map(n=>[n.node_id,n])), levels=new Map();
  function depth(n){
    const chain=[], seen=new Set();
    while(n && !levels.has(n.node_id) && !seen.has(n.node_id)){
      chain.push(n);seen.add(n.node_id);n=byId.get(n.parent_node_id);
    }
    let level=n && levels.has(n.node_id)?levels.get(n.node_id)+1:0;
    for(const entry of chain.reverse()) levels.set(entry.node_id,level++);
  }
  const slots=new Map();let w=0,h=0;
  for(const n of nodes){depth(n);const d=levels.get(n.node_id),i=slots.get(d)||0;
    slots.set(d,i+1);const x=14+d*154,y=16+i*64;positions.set(n.node_id,[x,y]);
    w=Math.max(w,x+142);h=Math.max(h,y+58);}
  const canvas=svg("svg",{width:w,height:h,"aria-label":"Дерево гипотез"},box);
  for(const n of nodes){const parent=positions.get(n.parent_node_id);if(!parent)continue;
    const [x,y]=positions.get(n.node_id);svg("line",{x1:parent[0]+122,y1:parent[1]+22,x2:x,y2:y+22,stroke:"#76988b"},canvas);}
  for(const n of nodes){const [x,y]=positions.get(n.node_id);
    const g=svg("g",{transform:"translate("+x+","+y+")",tabindex:0,role:"button","aria-label":"Гипотеза "+n.node_id,"data-id":n.node_id},canvas);
    svg("rect",{width:122,height:46,rx:7,fill:"#20302d",stroke:"#505f60"},g);
    svg("text",{x:9,y:18},g,"#"+n.node_id+" · "+fmt(n.score));svg("text",{x:9,y:36},g,n.state);
    svg("title",{},g,head(n));g.onclick=()=>pick(n.node_id,true);
    g.onkeydown=e=>{if(["Enter"," "].includes(e.key)){e.preventDefault();g.onclick();}};
  }
  pick(byId.has(selected)?selected:nodes[nodes.length-1].node_id,false);
}
function chart(){
  const box=$("chart");box.replaceChildren();
  const key=$("metric").value;
  const points=data.nodes.map((n,i)=>({n,i,v:key==="score"?n.score:n.metrics[key]}))
    .filter(p=>p.n.evaluation_valid!==false && Number.isFinite(p.v));
  if(!points.length){box.append(el("p","Пока нет подтверждённых значений метрики","empty"));return;}
  const vals=points.map(p=>p.v),lo=Math.min(...vals),hi=Math.max(...vals);
  const x=i=>76+338*i/Math.max(1,data.nodes.length-1);
  const y=v=>hi===lo?85:143-115*(v-lo)/(hi-lo);
  const s=svg("svg",{viewBox:"0 0 450 175",width:"100%",role:"img","aria-label":"Значения метрики по экспериментам"},box);
  for(const v of new Set([hi,lo])){svg("line",{x1:70,x2:420,y1:y(v),y2:y(v),stroke:"#344342"},s);svg("text",{x:4,y:y(v)+4},s,fmt(v));}
  svg("polyline",{points:points.map(p=>x(p.i)+","+y(p.v)).join(" "),fill:"none",stroke:"#a7e9bc","stroke-width":2},s);
  points.forEach(p=>{const dot=svg("circle",{cx:x(p.i),cy:y(p.v),r:4,fill:"#a7e9bc"},s);
    svg("title",{},dot,"#"+p.n.node_id+" · "+fmt(p.v));});
  for(const p of new Set([points[0],points.at(-1)]))svg("text",{x:x(p.i),y:168},s,"#"+p.n.node_id);
}
function render(d){
  data=d;const s=d.status, nodes=d.nodes, runs=d.runs;
  set("name",d.name);const running=["running","starting"].includes(s.state);
  const age=(Date.now()-Date.parse(s.heartbeat_at))/1000;
  const stale=running && age>Math.max(30,3*(s.heartbeat_seconds||60));
  set("state",(states[s.state]||s.state||"Ожидание запуска")+(stale?" · давно нет heartbeat":""));
  set("phase",[labels[s.phase]||s.phase||"—", ...d.active.map(k=>labels[k])].join(" / "));
  const end=running&&!stale?Date.now():Date.parse(s.finished_at||s.heartbeat_at);
  set("timer",(running?"Текущий этап · ":"Последний этап · ")+time(Math.max(0,(end-Date.parse(s.phase_started_at))/1000)));
  set("warnings",d.warnings.join(" · "));set("count",nodes.length);
  const scores=nodes.filter(n=>n.evaluation_valid!==false && Number.isFinite(n.score)).map(n=>n.score);
  set("best",fmt(scores.length && typeof d.maximize==="boolean"?(d.maximize?Math.max(...scores):Math.min(...scores)):null));
  set("direction",d.maximize===true?"максимизация":d.maximize===false?"минимизация":"направление не записано");
  const tokens=runs.filter(r=>Number.isFinite(r.inp)&&Number.isFinite(r.out)), costs=runs.filter(r=>Number.isFinite(r.cost));
  set("tokens",tokens.length?fmt(tokens.reduce((s,r)=>s+r.inp+r.out,0)): "—");
  set("usage","Вход + выход · "+tokens.length+" из "+runs.length+" вызовов агента");
  set("cost",costs.length?"$"+fmt(costs.reduce((s,r)=>s+r.cost,0)):"—");
  set("coverage","С ценой · "+costs.length+" из "+runs.length+" вызовов агента");
  const p=$("phases");p.replaceChildren();const total=Object.values(d.durations).reduce((a,b)=>a+b,0);
  for(const phase of new Set(["ideation","knowledge","implementation","training","evaluation",...Object.keys(d.durations)])){
    const measured=d.substages[phase], val=measured??d.durations[phase];
    const elapsed=(end-Date.parse(s.started_at))/1000;
    const denominator=measured!=null?elapsed:total;
    const pct=denominator>0 && val!=null ? 100*val/denominator : null;
    bar(p,labels[phase]||phase,pct,val==null?"нет замера":time(val)+" · "+fmt(pct==null?null:Math.round(pct*10)/10)+"%"+(measured!=null?" кампании":""));
  }
  set("knowledge",Object.entries(d.knowledge).map(([k,v])=>k.replace(/_calls$/,"")+" × "+v).join(" · "));
  const hw=d.hardware,b=$("hardware");b.replaceChildren();set("host",hw.host+" · сейчас, вся система");
  for(const [k,v] of [["CPU",hw.cpu],["RAM",hw.ram],...(hw.gpu.length?hw.gpu.map((v,i)=>["GPU "+i,v]):[["GPU",null]])])
    bar(b,k,v,v==null?"нет данных":fmt(v)+"%");
  const sig=JSON.stringify(nodes);
  if(sig!==signature){
    signature=sig;graph(nodes);
    const select=$("metric"),old=select.value;
    select.replaceChildren(...[...new Set(["score",...nodes.flatMap(n=>Object.keys(n.metrics))])].map(k=>new Option(k,k)));
    if([...select.options].some(o=>o.value===old))select.value=old;
    chart();
    const rows=[...nodes].reverse().map(n=>{const tr=el("tr"),td=el("td"),btn=el("button","#"+n.node_id);
      btn.onclick=()=>{pick(n.node_id,true);$("detail").scrollIntoView({block:"center"});};td.append(btn);
      tr.append(td,...[head(n).slice(0,110),n.state,fmt(n.score),time(n.duration_seconds)].map(v=>el("td",v)));return tr;});
    $("history").replaceChildren(...rows);
  }
  const calls=[...runs].sort((a,b)=>(b.end||"").localeCompare(a.end||""));
  $("calls").replaceChildren(...calls.map(r=>{
    const row=el("tr");
    row.append(...[r.end,labels[r.phase]||r.phase,r.model,fmt(r.inp),fmt(r.out),fmt(r.cost)].map(v=>el("td",v??"—")));
    return row;
  }));
  list("events",[...(s.recent||[])].reverse().concat([...d.pulls].reverse().map(e=>
    [e.ts,"Поиск знаний",e.tool,e.session].join(" · "))),"События ещё не записаны");
  list("errors",[s.error,...nodes.flatMap(n=>n.errors.map(e=>"#"+n.node_id+" · "+e)),
    ...runs.filter(r=>r.error||["timeout","refused","error"].includes(r.exit)).map(r=>[r.phase,r.exit,r.error].filter(Boolean).join(" · "))].filter(Boolean),"В записях ошибок нет");
}
$("metric").onchange=chart;
async function poll(){
  try{const r=await fetch("/api/status",{signal:AbortSignal.timeout(15000)});if(!r.ok)throw Error(r.status);
    render(await r.json());set("connection","● Обновлено "+new Date().toLocaleTimeString("ru"));}
  catch(e){set("connection","Обновление недоступно · повтор через 3 с");}
  setTimeout(poll,3000);
}
poll();
