/* Плашка «Печать»: ход печати Canon MP220 на всех страницах панели (/ и /queue). */
(function(){
const css=`#mpPrintBar{position:fixed;bottom:14px;right:14px;z-index:80;width:360px;max-width:calc(100% - 28px);background:#1b202b;border:1px solid #3a4253;border-radius:12px;box-shadow:0 8px 28px rgba(0,0,0,.45);color:#e8ecf3;font:13px/1.4 system-ui,Segoe UI,sans-serif;display:none}
#mpPrintBar.on{display:block}#mpPrintBar.min .pb-body{display:none}
#mpPrintBar .pb-head{display:flex;align-items:center;gap:8px;padding:8px 12px;cursor:pointer;user-select:none}
#mpPrintBar .pb-dot{width:10px;height:10px;border-radius:50%;background:#7c8698;flex:none}
#mpPrintBar .pb-dot.ok{background:#3ccf7a}#mpPrintBar .pb-dot.wait{background:#f0a43a;animation:pbp 1.2s infinite}#mpPrintBar .pb-dot.err{background:#ff5a5a;animation:pbp .7s infinite}#mpPrintBar .pb-dot.flip{background:#5aa2ff}
@keyframes pbp{50%{opacity:.35}}
#mpPrintBar .pb-h{flex:1;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}#mpPrintBar .pb-mini{font-variant-numeric:tabular-nums;opacity:.85}
#mpPrintBar .pb-body{padding:0 12px 12px}
#mpPrintBar .pb-job{display:flex;gap:10px;margin-top:6px}#mpPrintBar .pb-prev{width:84px;height:60px;flex:none;border-radius:6px;background:#0f1218 center/contain no-repeat;border:1px solid #2c3343}
#mpPrintBar .pb-info{flex:1;min-width:0}#mpPrintBar .pb-t{font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#mpPrintBar .pb-sub{opacity:.75;font-size:12px}
#mpPrintBar .pb-bar{position:relative;height:9px;background:#0f1218;border-radius:6px;overflow:hidden;margin:8px 0 4px}
#mpPrintBar .pb-bar i{position:absolute;left:0;top:0;bottom:0;background:#3a4a66}#mpPrintBar .pb-bar b{position:absolute;left:0;top:0;bottom:0;background:#f0a43a;transition:width .6s}
#mpPrintBar .pb-bar.err b{background:#ff5a5a}#mpPrintBar .pb-bar.done b{background:#3ccf7a}
#mpPrintBar .pb-row{display:flex;justify-content:space-between;gap:8px;font-size:12px;font-variant-numeric:tabular-nums}
#mpPrintBar .pb-st{margin-top:6px;padding:6px 8px;border-radius:8px;background:#232a37;font-size:12px}#mpPrintBar .pb-st.err{background:#4a1f24;color:#ffd0d0}#mpPrintBar .pb-st.ok{background:#1e3a2a}#mpPrintBar .pb-st.wait{background:#3e321c}
#mpPrintBar .pb-acts{display:flex;gap:6px;justify-content:flex-end;margin-top:8px}
#mpPrintBar button{background:#2a3242;color:#e8ecf3;border:1px solid #3a4253;border-radius:8px;padding:5px 10px;cursor:pointer;font:inherit}#mpPrintBar button:hover{background:#34405a}#mpPrintBar button.danger{border-color:#7a3036;color:#ffb8b8}
#mpPrintBar .pb-s{font-weight:600}#mpPrintBar .pb-s.ok{color:#7fe0a5}#mpPrintBar .pb-s.wait{color:#f0c070}#mpPrintBar .pb-s.err{color:#ff9a9a}
#mpPrintBar .pb-note{font-size:11px;opacity:.6;margin-top:6px}
#mpPrintBar details{margin-top:8px}#mpPrintBar summary{cursor:pointer;opacity:.85}
#mpPrintBar .pb-hist{max-height:180px;overflow:auto;margin-top:4px}#mpPrintBar .pb-hi{display:flex;justify-content:space-between;gap:8px;padding:3px 0;border-bottom:1px solid #262d3a;font-size:12px}
#mpPrintBar .pb-hi span:first-child{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}#mpPrintBar .pb-hi .s-done{color:#7fe0a5}#mpPrintBar .pb-hi .s-failed,#mpPrintBar .pb-hi .s-cancelled{color:#ff9a9a}`;
const st=document.createElement('style');st.textContent=css;document.head.appendChild(st);
const el=document.createElement('div');el.id='mpPrintBar';el.className=localStorage.getItem('mp_pbar_min')==='1'?'min':'';document.body.appendChild(el);
const E=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const T=s=>{if(s==null)return'—';s=Math.max(0,Math.round(s));const m=Math.floor(s/60),x=s%60;return m?`${m} мин ${String(x).padStart(2,'0')} с`:`${x} с`};
const STATE={rendering:'отправка листов в спулер',spooled:'в очереди спулера',printing:'печать',paused:'пауза',error:'ошибка',done:'готово',failed:'сбой',cancelled:'отменено'};
let S=null,timer=null,lastHist=localStorage.getItem('mp_pbar_hist')==='1';
async function post(u,b){const r=await fetch(u,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b)});const j=await r.json();if(!r.ok||j.error)throw new Error(j.error||r.status);return j}
function prState(p){if(!p)return['wait','принтер: нет данных'];return p.ok?['ok','принтер: '+(p.message||'готов')]:['err','принтер: '+(p.message||'ошибка')]}
function jobHtml(j){
  /* t303: только состояние, текущий лист, сколько напечатано / осталось; без истории и пояснений (история - в /queue) */
  const tot=j.total||0,pr=j.printed||0,sn=j.sent||0,err=j.state==='error',left=Math.max(0,tot-pr),pc=tot?pr/tot*100:0,ps=tot?sn/tot*100:0;
  const sc=err?'err':(j.state==='paused'||j.state==='rendering'||j.state==='spooled')?'wait':'ok';
  return `<div class="pb-t" title="${E(j.title)}">${E(j.title)}</div>
  <div class="pb-row" style="margin-top:4px"><span class="pb-s ${sc}">${E(STATE[j.state]||j.state)}</span><span>${j.current_sheet?`лист ${j.current_sheet}`:''}</span></div>
  <div class="pb-bar ${err?'err':''}"><i style="width:${ps}%"></i><b style="width:${pc}%"></b></div>
  <div class="pb-row"><span>напечатано ${pr}</span><span>осталось ${left}</span></div>
  ${err&&(j.errors||[]).length?`<div class="pb-st err">${E(j.errors[0])}</div>`:''}
  <div class="pb-acts">${j.state==='paused'?`<button data-op="resume" data-id="${j.id}">▶ Продолжить</button>`:`<button data-op="pause" data-id="${j.id}">⏸ Пауза</button>`}
   <button class="danger" data-op="cancel" data-id="${j.id}">✕ Отмена</button></div>`}
function render(){
  if(!S){el.classList.remove('on');return}
  const a=S.active||[],fl=(S.pending_flip||[]).filter(x=>!x.stale),stl=(S.pending_flip||[]).filter(x=>x.stale),ext=S.external||[];
  if(!a.length&&!fl.length&&!stl.length&&!ext.length){el.classList.remove('on');return}
  const [pc,pt]=prState(S.printer);let dot='wait',head='Печать',mini='';
  if(a.length){const j=a[0];dot=j.state==='error'?'err':'wait';head=(j.state==='error'?'Ошибка: ':'Печатается: ')+j.title;mini=`${j.printed||0}/${j.total||0}`}
  else if(fl.length){dot='flip';head='Ждёт переворота: '+(fl[0].title||'')}
  else if(stl.length){dot='wait';head='Висящая печать (сама не продолжится): '+(stl[0].title||'')}
  else{dot='wait';head='Ждёт: '+(ext[0].document||'')}
  if(pc==='err'&&dot!=='flip')dot='err';
  let body='';
  if(a.length)body+=a.map(jobHtml).join('<hr style="border:0;border-top:1px solid #2c3343;margin:10px 0">');
  else if(fl.length)body+=`<div class="pb-row"><span class="pb-s wait">ждёт переворота</span><span>обороты: ${(fl[0].back_sheets||[]).length} л.</span></div>`+(stl.length?`<div class="pb-row"><span>висящих печатей: ${stl.length} (не продолжаются сами)</span></div>`:'');
  else if(stl.length)body+=`<div class="pb-row"><span class="pb-s wait">не активна</span><span>${E(stl[0].title||'')} · листов: ${stl[0].paper??'?'}${stl.length>1?' · ещё '+(stl.length-1):''}</span></div><div class="pb-row"><span>Возобновить — только вручную кнопкой в панели печати</span></div>`;
  else body+=`<div class="pb-row"><span class="pb-s wait">ждёт</span><span>в очереди принтера: ${ext.length}</span></div>`;
  if(pc==='err')body+=`<div class="pb-st err" style="margin-top:6px">${E(pt)}</div>`;
  if(a.length||fl.length||stl.length)body+=`<div class="pb-acts" style="justify-content:space-between;align-items:center"><span class="pb-note" style="margin:0">сбрасывает только очередь панели; принтер и очередь Windows не трогает</span><button class="danger" data-clear="1" title="Пометить задания как отменённые и прервать ждущие дуплексы/тетради. К принтеру не обращается, работает и при недоступном принтере">🧹 Очистить очередь</button></div>`;
  el.innerHTML=`<div class="pb-head"><span class="pb-dot ${dot}"></span><span class="pb-h">${E(head)}</span><span class="pb-mini">${E(mini)}</span><span>${el.classList.contains('min')?'▾':'▴'}</span></div><div class="pb-body">${body}</div>`;
  el.classList.add('on');
}
function toast(t,bad){let x=document.getElementById('mpPbToast');if(!x){x=document.createElement('div');x.id='mpPbToast';x.style.cssText='position:fixed;right:14px;bottom:14px;z-index:90;max-width:420px;padding:10px 14px;border-radius:10px;font:13px/1.4 system-ui,Segoe UI,sans-serif;color:#e8ecf3;box-shadow:0 8px 28px rgba(0,0,0,.45);white-space:pre-line';document.body.appendChild(x)}
  x.style.background=bad?'#4a1f24':'#1e3a2a';x.style.border='1px solid '+(bad?'#7a3036':'#2f6b49');x.textContent=t;x.style.display='block';clearTimeout(x._t);x._t=setTimeout(()=>{x.style.display='none'},12000)}
async function clearQueue(){
  const a=(S&&S.active)||[],pf=((S&&S.pending_flip)||[]);
  const msg=`Очистить очередь печати панели?\n\nБудет сброшено: заданий печати — ${a.length}, ждущих переворота (дуплекс/тетради) — ${pf.length}.\n`
   +'Задания помечаются «отменено», файлы и листы НЕ удаляются; состояние перед очисткой сохраняется в бэкап.\n'
   +'Принтер и очередь Windows эта кнопка НЕ трогает (работает и при недоступном принтере). Уже отправленные принтеру листы могут всё равно выйти.';
  if(!confirm(msg))return;
  try{const j=await post('/api/print/clear-queue',{confirm:true});
    toast(`Очередь очищена: заданий ${j.jobs}, ждущих переворота ${j.pending}`+(j.tetrad_runs?`, заходов по тетрадям ${j.tetrad_runs}`:'')+`.\nБэкап состояния: ${j.backup}`);
    poll();if(typeof window.loadFlip==='function'){try{window.loadFlip()}catch(x){}}}
  catch(x){toast('Не удалось очистить очередь: '+x.message,true)}}
window.mpClearQueue=clearQueue;
el.addEventListener('click',async e=>{
  const cb=e.target.closest('button[data-clear]');
  if(cb){e.stopPropagation();clearQueue();return}
  const b=e.target.closest('button[data-op]');
  if(b){e.stopPropagation();const op=b.dataset.op;
    if(op==='cancel'&&!confirm('Отменить задание печати? Уже переданные принтеру листы могут всё равно выйти.'))return;
    try{await post('/api/print/job',{id:b.dataset.id,op,confirm:op==='cancel'?true:undefined});poll()}catch(x){alert('Не удалось: '+x.message)}return}
  if(e.target.closest('.pb-head')){el.classList.toggle('min');localStorage.setItem('mp_pbar_min',el.classList.contains('min')?'1':'0');render()}});
async function poll(){clearTimeout(timer);try{S=await (await fetch('/api/print/status')).json()}catch(e){}render();
  timer=setTimeout(poll,S&&(S.active||[]).length?1500:document.hidden?15000:5000)}
window.mpPrintbarPoll=poll;poll();
async function restartPanel(force){
  const btn=document.getElementById('restartBtn');
  if(!force&&!confirm('Перезапустить панель?\nСтраница обновится сама через несколько секунд.\nИдущая загрузка после перезапуска продолжится. Печать сама не повторится.'))return;
  let r,j={};
  try{
    r=await fetch('/api/restart',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({confirm:true,force:!!force})});
    j=await r.json();
  }catch(e){alert('Панель не ответила: '+e.message);return}
  if(r.status===409&&j.need_confirm==='busy'&&!force){
    if(confirm(j.error+'\n\nВсё равно перезапустить? Текущая задача прервётся.'))return restartPanel(true);
    return;
  }
  if(!r.ok){alert(j.error||('Не удалось перезапустить: '+r.status));return}
  if(btn)btn.disabled=true;
  const t0=Date.now();let down=false;
  const tick=async()=>{
    if(Date.now()-t0>30000){location.reload();return}
    try{
      const x=await fetch('/api/busy',{cache:'no-store'});
      if(x.ok&&down){location.reload();return}
    }catch(e){down=true}
    setTimeout(tick,400);
  };
  setTimeout(tick,800);
}
const rb=document.getElementById('restartBtn');
if(rb)rb.addEventListener('click',()=>restartPanel(false));
})();
