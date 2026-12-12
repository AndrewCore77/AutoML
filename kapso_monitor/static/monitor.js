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
const labels = {honor:"Honor · код и оценка",done:"Кампания завершена",train_eval:"Обучение и оценка",ideation:"Генерация гипотез",implementation:"Написание кода",evaluation:"Оценка результатов",knowledge:"Поиск знаний",training:"Обучение",feedback:"Обратная связь",verification:"Проверка",setup:"Подготовка",harness_setup:"Подготовка среды",lens_planning:"Планирование"};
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
  if(open){
    $("detail").open=true;
    if(data.honor)chooseJob(n.branch_name);
  }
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
  set("timer",s.state==="done"?"Вся кампания · "+time((end-Date.parse(s.started_at))/1000):(running?"Текущий этап · ":"Последний этап · ")+time(Math.max(0,(end-Date.parse(s.phase_started_at))/1000)));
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
    if(d.honor && ["training","evaluation"].includes(phase))continue;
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
  if(d.honor)showHonor(d.honor);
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
const eventNames={
  invalid_reply:"Некорректный ответ стратега", invalid_result:"Отклонён результат Honor",
  waiting:"Подготовлен запрос стратегии", reply:"Обнаружен ответ стратега",
  send:"Отправка задания", connection_error:"Ошибка SSH или тайм-аут",
  received:"Задание принято", coding:"Запуск Qwen", answered:"Ответ Qwen записан",
  validated:"Конструктор модели проверен", train_eval:"Запуск обучения и проверки",
  scored:"Получена оценка", finished:"Результат записан", returned:"Ответ Honor проверен",
  saved:"Сохранён прогресс кампании"
};
const tabs=["Стратег","Qwen Coder","Код predict.py","Результат"];
let tab=0, jobKey, current, version, sequence=0, journalSig, optionsSig, follow=true;
tabs.forEach((name,i)=>{
  const btn=el("button",name);
  btn.onclick=()=>{tab=i;showFiles();};
  $("tabs").append(btn);
});
function showFiles(){
  [...$("tabs").children].forEach((btn,i)=>btn.setAttribute("aria-pressed",i===tab));
  const box=$("artifacts"); box.replaceChildren();
  set("origin","");
  if(!current){box.append(el("small","Загрузка данных…"));return;}
  const j=current;
  function block(name,value){
    if(value==null)return;
    const section=el("div");
    section.append(el("h3",name),el("pre",typeof value==="string"?value:JSON.stringify(value,null,2)));
    box.append(section);
  }
  if(tab===0){
    set("origin",j.reconstructed?"Старый запрос не сохранился. Ниже только восстановленные поля из истории.":"Данные, подготовленные для Dot. Внутренние инструкции сервиса недоступны.");
    block("Ответ стратега · инструкция",j.reply?.instruction??j.result?.instruction);
    block("Запрос стратегии",j.request);block("Границы параметров",j.bounds);
    block("Задание, полученное на Honor",j.sent);
    block("Инструкция для Dot · текущий шаблон DOT.md",j.guide);
  }else if(tab===1){
    set("origin",j.legacy?"Промпт восстановлен по шаблону и файлам Honor. Ответ прочитан из answer.txt.":"Текст, переданный обвязке Claude Code на Honor");
    block("Системная инструкция",j.system);block("Промпт кодера",j.prompt);
    block("Ответ Qwen",j.answer);block("После проверки параметров",j.expression);
  }else if(tab===2){
    set("origin","Qwen предлагает выражение модели. Воркер проверяет его и собирает файл для запуска.");
    block("predict.py · Honor",j.code);
  }else{
    block("Результат и идентификатор коммита",j.result);
  }
  if(!box.children.length)box.append(el("p","Данных пока нет. Проверьте этап и связь с Honor.","empty"));
}
async function chooseJob(key,automatic=false){
  const row=data.honor.rows.find(r=>r.key===key);
  if(!row)return;
  if(!automatic)follow=false;
  jobKey=key;$("job").value=follow?"latest":key;
  set("jobKey","#"+row.index+" · "+key);
  showJournal();
  const stamp=JSON.stringify([key,row.revision,row.status]);
  if(stamp===version)return;
  version=stamp;
  const id=++sequence;
  current=null;showFiles();
  try{
    const response=await fetch("/api/job/"+key,{signal:AbortSignal.timeout(6000)});
    if(!response.ok)throw Error();
    const obj=await response.json();
    if(id===sequence){current=obj;showFiles();}
  }catch{
    if(id===sequence){version=null;set("origin","Не удалось прочитать запись. Повтор при обновлении.");}
  }
}
$("job").onchange=()=>{
  if($("job").value==="latest"){follow=true;chooseJob(data.honor.rows.at(-1)?.key,true);}
  else chooseJob($("job").value);
};
$("filter").onchange=showJournal;
function showJournal(){
  const rows=data.honor.journal.filter(e=>$("filter").value==="all"||e.key===jobKey);
  const sig=JSON.stringify(rows);
  if(sig===journalSig)return;
  journalSig=sig;
  $("journal").replaceChildren(...rows.map(e=>{
    const row=el("tr"), button=el("button","#"+e.index),cell=el("td");
    button.onclick=()=>{chooseJob(e.key);$("audit").scrollIntoView();};
    cell.append(button);
    const message=[eventNames[e.event]||"Запись файла "+e.event,e.attempt?"попытка "+e.attempt:null,
      e.score!=null?"ROC AUC "+fmt(e.score):null,e.status,e.failure].filter(Boolean).join(" · ");
    row.append(el("td",new Date(e.at*1000).toLocaleString("ru")),cell,el("td",e.source),el("td",message));
    return row;
  }));
}
function showHonor(h){
  $("remote").hidden=false;
  const hw=h.hardware,b=$("remoteBars"),box=$("trend");
  b.replaceChildren();box.replaceChildren();
  set("link",h.online===null?"Подключение…":h.online?"● На связи":"Нет связи · повтор автоматически");
  $("link").style.color=h.online?"var(--mint)":"#efc29d";
  set("remoteHost",hw?[hw.host,h.online?"Замер":"Последний замер",new Date(hw.at*1000).toLocaleTimeString("ru"),
    hw.temperature!=null?fmt(hw.temperature)+" °C":null].filter(Boolean).join(" · "):"Ожидание первого замера");
  if(hw){
    for(const [name,value] of [["CPU",hw.cpu],["RAM",hw.ram],["GPU",hw.gpu[0]]])
      bar(b,name,value,value==null?"нет данных":fmt(value)+"%");
    set("models","Свободно "+fmt(hw.available)+" из "+fmt(hw.total)+" ГиБ · "+
      (hw.models?.map(m=>m.name+" · контекст "+fmt(m.context)).join(", ")||
      (hw.models?"модель выгружена":"Ollama недоступна")));
    const start=h.samples[0].at,span=hw.at-start;
    set("range",time(span)+" · 0–100%");
    const canvas=svg("svg",{viewBox:"0 0 450 120",role:"img","aria-label":"Нагрузка Honor в процентах"},box);
    for(const y of [10,60,110])svg("line",{x1:6,x2:444,y1:y,y2:y,stroke:"#354142"},canvas);
    ["cpu","ram","gpu"].forEach((k,i)=>{
      let prev;
      for(const m of h.samples){
        const v=k==="gpu"?m.gpu[0]:m[k];
        if(!Number.isFinite(v)){prev=null;continue;}
        const x=6+438*(m.at-start)/(span||1),y=110-v,color=["#a7e9bc","#8dcadd","#eabe87"][i];
        if(prev && m.at-prev.at<25)svg("line",{x1:prev.x,y1:prev.y,x2:x,y2:y,stroke:color,"stroke-width":2},canvas);
        const point=svg("circle",{cx:x,cy:y,r:2.5,fill:color},canvas);
        svg("title",{},point,k.toUpperCase()+" "+fmt(v)+"% · "+new Date(m.at*1000).toLocaleTimeString("ru"));
        prev={x,y,at:m.at};
      }
    });
  }
  const sig=JSON.stringify(h.rows.map(r=>[r.key,r.status]));
  if(sig!==optionsSig){
    optionsSig=sig;
    $("job").replaceChildren(new Option("Следить за новой","latest"),...[...h.rows].reverse().map(r=>
      new Option("#"+r.index+" · "+(r.status==="pending"?"в работе":r.status==="ok"?fmt(r.score):"ошибка"),r.key)));
  }
  chooseJob(follow?h.rows.at(-1)?.key:jobKey,true);
  if(h.rows.at(-1)?.status==="pending" && data.status.phase==="honor" && h.online){
    const e=h.journal.find(x=>x.key===h.rows.at(-1).key && x.source==="Honor");
    if(e && eventNames[e.event])set("phase","Honor · "+eventNames[e.event]);
  }
}
poll();
