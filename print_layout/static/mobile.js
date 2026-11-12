
const $=id=>document.getElementById(id);
let Q=null, PEND=null, STATUS=null, BUSY=null, TET=null, lastPrinter=null, busyBtn=false;
function toast(m,err){const t=$('toast');t.textContent=m;t.className='toast on'+(err?' err':'');clearTimeout(t._t);t._t=setTimeout(()=>t.classList.remove('on'),4500)}
function esc(s){return String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
async function api(path, body){
  const opt={credentials:'same-origin',headers:{}};
  if(body!==undefined){opt.method='POST';opt.headers['Content-Type']='application/json';opt.body=JSON.stringify(body)}
  const r=await fetch(path,opt);
  let j={}; try{j=await r.json()}catch(e){}
  if(r.status===401){showLogin();throw new Error(j.message||j.error||'нужен PIN')}
  if(!r.ok) throw new Error(j.message||j.error||('HTTP '+r.status));
  return j;
}
function showLogin(){$('login').hidden=false;$('app').hidden=true;$('logout').hidden=true}
function showApp(){$('login').hidden=true;$('app').hidden=false;$('logout').hidden=false}
async function withLock(btn, fn){
  if(busyBtn) return; busyBtn=true;
  const buttons=btn?[btn]:[];
  if(btn) btn.disabled=true;
  try{await fn()}catch(e){toast(e.message,true);throw e}finally{busyBtn=false;if(btn)btn.disabled=false}
}
$('loginForm').onsubmit=async e=>{e.preventDefault();$('loginErr').hidden=true;
  try{await withLock($('loginBtn'), async()=>{await api('/api/mobile/login',{pin:$('pin').value});$('pin').value='';showApp();await load()})}
  catch(err){$('loginErr').hidden=false;$('loginErr').textContent=err.message}};
$('logout').onclick=()=>withLock($('logout'), async()=>{await api('/api/mobile/logout',{});showLogin()});
$('refresh').onclick=()=>withLock($('refresh'), load);
$('qPause').onclick=()=>withLock($('qPause'), async()=>{
  await api('/api/queue/settings',{paused:!(Q&&Q.counts&&Q.counts.paused)}); await load();
});

async function qAct(id, action, label){
  if(action==='cancel'||action==='print_now'){
    if(!confirm(action==='cancel'?('Отменить «'+label+'»?'):('Печатать сейчас «'+label+'»?\nПоложите бумагу в лоток.'))) return;
  }
  await api('/api/queue/action',{id,action}); await load();
}
async function flip(op, rec){
  if(op==='back'||op==='cancel'){
    if(!confirm(op==='cancel'?'Обороты не нужны — отменить ожидание переворота?':'Перевернули пачку? Печатать обороты?')) return;
  }
  const body={id:rec.id, job_id:rec.id, op};
  if(rec.tetrad) body.tetrad=rec.tetrad.t;
  if(rec.title) body.expect_title=rec.title;
  const j=await api('/api/print/flip', body);
  if(rec.printer) lastPrinter=rec.printer;
  if(j.tetrad_done) TET=j.tetrad_done; else if(op!=='resume') TET=null;
  await load();
}
async function jobOp(id, op){
  if(op==='cancel'&&!confirm('Отменить задание в спулере принтера?')) return;
  await api('/api/print/job',{id,op,confirm:op==='cancel'?true:undefined}); await load();
}

function currentFlip(){
  const all=(PEND&&PEND.pending)||[];
  const live=all.filter(x=>!x.stale);
  return live[0]||null;
}

function render(){
  const c=(Q&&Q.counts)||{};
  $('sum').textContent=`идёт ${c.running||0} · ждёт ${c.waiting||0} · подтвердить ${c.confirm||0}`+(c.paused?' · пауза':'')+(c.hold?' · hold':'');
  $('busy').textContent=(BUSY&&(BUSY.busy||BUSY.print_jobs))?'занято':'свободно';
  $('busy').className='pill'+(BUSY&&(BUSY.busy||BUSY.print_jobs)?' busy':'');
  $('qPause').textContent=(c.paused)?'▶ Возобновить очередь':'⏸ Пауза очереди';

  const cur=currentFlip();
  const stale=((PEND&&PEND.pending)||[]).filter(x=>x.stale);
  if(cur){
    if(cur.printer) lastPrinter=cur.printer;
    $('flipCard').hidden=false;
    const tet=cur.tetrad?` · тетр. ${cur.tetrad.t}/${cur.tetrad.n}`:'';
    let html=`<div><b>${esc(cur.title||cur.name)}</b><div class="mut">${esc(cur.printer||'?')}${tet} · бумаги ${cur.paper??'?'} · ${esc(cur.created_at||'')}</div>
      <div class="mut">${esc(cur.instruction||'')}</div></div><div class="acts">`;
    const fc=cur.front_chunk;
    if(fc && !fc.done){
      html+=`<button class="btn primary" data-f="front_continue">Продолжить лицевую</button>`;
    } else {
      const ch=cur.chunk;
      if(ch && ch.next!=null && ch.next < (cur.backs||[]).length){
        html+=`<button class="btn primary" data-f="continue">Продолжить обороты</button>`;
      } else {
        html+=`<button class="btn primary" data-f="back">Перевернул, печатать обороты</button>`;
      }
      html+=`<button class="btn danger" data-f="cancel">Обороты не нужны</button>`;
    }
    html+=`</div>`;
    $('flipBox').innerHTML=html;
    $('flipBox').querySelectorAll('[data-f]').forEach(b=>b.onclick=()=>withLock(b, ()=>flip(b.dataset.f, cur)));
  } else if(stale[0]){
    $('flipCard').hidden=false;
    const s=stale[0];
    $('flipBox').innerHTML=`<div class="warn">Неактивная печать: ${esc(s.title||s.name)} — ${esc(s.stale_reason||'stale')}</div>
      <div class="acts"><button class="btn primary" id="staleResume">Возобновить</button></div>`;
    $('staleResume').onclick=()=>withLock($('staleResume'), ()=>flip('resume', s));
  } else {
    $('flipCard').hidden=true; $('flipBox').innerHTML='';
  }

  const jlist=(STATUS&&STATUS.jobs)||[];
  if(jlist.length){
    $('jobCard').hidden=false;
    $('jobBox').innerHTML=jlist.map(j=>`<div class="task"><b>${esc(j.title||j.name||j.id)}</b>
      <div class="mut">${esc(j.printer||'')} · ${esc(j.side||'')} · ${esc(j.state||'')}</div>
      <div class="acts">
        <button class="btn" data-j="pause" data-id="${esc(j.id)}">Пауза</button>
        <button class="btn" data-j="resume" data-id="${esc(j.id)}">Продолжить</button>
        <button class="btn danger" data-j="cancel" data-id="${esc(j.id)}">Отмена</button>
      </div></div>`).join('');
    $('jobBox').querySelectorAll('[data-j]').forEach(b=>b.onclick=()=>withLock(b, ()=>jobOp(b.dataset.id, b.dataset.j)));
  } else $('jobCard').hidden=true;

  const tasks=(Q&&Q.tasks)||[];
  $('tasks').innerHTML=tasks.length?tasks.map(t=>{
    const acts=[];
    if(t.kind==='print'&&t.state==='confirm') acts.push(['print_now','🖨 Печатать','primary']);
    if(['waiting','scheduled'].includes(t.state) || (t.state==='running'&&t.kind==='download')) acts.push(['pause','⏸ пауза','']);
    if(t.state==='paused') acts.push(['resume','▶ продолжить','']);
    if(t.state!=='running' || t.kind==='download'){ if(!t.stopping) acts.push(['cancel','✕ отмена','danger']); }
    return `<div class="task"><b>${esc(t.title)}</b>
      <div class="mut">${t.kind==='print'?'🖨 печать':esc(t.kind)} · ${esc(t.state_label||t.state)}${t.printer?' · '+esc(t.printer):''}</div>
      <div class="acts">${acts.map(([a,l,c])=>`<button class="btn ${c}" data-a="${a}" data-id="${esc(t.id)}" data-t="${esc(t.title)}">${l}</button>`).join('')}</div></div>`;
  }).join(''):'<div class="mut">Очередь пуста</div>';
  $('tasks').querySelectorAll('[data-a]').forEach(b=>b.onclick=()=>withLock(b, ()=>qAct(b.dataset.id, b.dataset.a, b.dataset.t)));

  const hist=((Q&&Q.history)||[]).slice(0,12);
  $('hist').innerHTML=hist.length?hist.map(t=>`<div class="task"><b>${esc(t.title)}</b>
    <div class="mut">${esc(t.state_label||t.state)} · ${esc(t.finished_at||'')}${t.printer?' · '+esc(t.printer):''}</div>
    <div class="acts"><button class="btn" data-r="${esc(t.id)}" data-t="${esc(t.title)}">${t.kind==='print'?'↻ снова (с подтверждением)':'↻ повтор'}</button></div></div>`).join(''):'Пока пусто';
  $('hist').querySelectorAll('[data-r]').forEach(b=>b.onclick=()=>withLock(b, ()=>qAct(b.dataset.r,'retry',b.dataset.t)));

  if(TET && TET.next){
    $('tetCard').hidden=false;
    $('tetBox').innerHTML=`<div>Тетрадь <b>${TET.t}/${TET.n}</b> готова. Дальше — ${TET.next}/${TET.n}.</div>
      <div class="acts">
        <button class="btn" id="tetStop">■ Остановиться</button>
        <button class="btn primary" id="tetNext">▶ Следующая — тетрадь ${TET.next}/${TET.n}</button>
      </div>`;
    $('tetStop').onclick=()=>withLock($('tetStop'), async()=>{
      const done=TET;
      await api('/api/tetrads',{chapter:done.chapter, layout_key:done.layout_key||undefined, dry:!!done.dry_run, op:'stop'});
      toast('Остановлено после тетради '+done.t); TET=null; await load();
    });
    $('tetNext').onclick=()=>withLock($('tetNext'), async()=>{
      const done=TET;
      if(!confirm('Печатать лица следующей тетради '+done.next+'/'+done.n+'?')) return;
      let pr=lastPrinter;
      if(!pr && Q){ const t=[...(Q.tasks||[]),...(Q.history||[])].find(x=>x.kind==='print'&&x.printer); pr=t&&t.printer }
      if(!pr){ toast('Нет принтера в задании — продолжите тетрадь с ПК', true); return }
      const j=await api('/api/print',{chapter:done.chapter, layout_key:done.layout_key||undefined, tetrad:done.next, printer:pr, dry_run:!!done.dry_run, duplex:'manual', reprint_ok:true});
      TET=null; toast('Отправлены лица тетради '+done.next+(j.descreen_notice?('\n'+j.descreen_notice):'')); await load();
    });
  } else if(TET && !TET.next){
    $('tetCard').hidden=false;
    $('tetBox').innerHTML=`<div class="ok">Все тетради напечатаны (${TET.t}/${TET.n}).</div>`;
  } else $('tetCard').hidden=true;
}

async function load(){
  BUSY=await api('/api/busy');
  Q=await api('/api/queue');
  PEND=await api('/api/print/pending');
  try{STATUS=await api('/api/print/status')}catch(e){STATUS=null}
  render();
}
(async()=>{
  try{ await api('/api/busy'); showApp(); await load(); }
  catch(e){ showLogin(); }
  setInterval(()=>{ if(!document.hidden && !$('app').hidden && !busyBtn) load().catch(()=>{}); }, 3000);
})();
