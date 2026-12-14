'use strict';
const names = {ask:'等我决定',ready:'准备回复',preview:'试跑未发送',ignored:'已忽略',handled:'你已回复',taken:'等你继续处理',sent:'已自动回复',uncertain:'回执待核对'};
const $ = (id) => document.getElementById(id);
let items = [], selected = null, filter = 'all', token = '', revision = 0, sequence = 0, editing = false, timer;
function el(tag, text, cls) {
  const n = document.createElement(tag);
  if (text !== undefined) n.textContent = text;
  if (cls) n.className = cls;
  return n;
}
function btn(label, fn, cls) {
  const n = el('button', label, cls);
  n.addEventListener('click', fn); return n;
}
function notify(text) {
  clearTimeout(timer); $('notice').textContent = text; $('notice').hidden = false;
  timer = setTimeout(() => { $('notice').hidden = true; }, 6500);
}
const stamp = (at) => new Date(at * 1000).toLocaleString('zh-CN', {month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false});
const source = (m) => m.kind === 'p2p' ? `${m.name} · 私聊` : `${m.label || '群聊'}${m.topic ? ' · 话题' : ''} · ${m.name}`;
const badge = (s) => el('span', names[s], 'status ' + s);
const stages={route:'路由来信',lookup:'查资料',search:'选择资料和检索词',instruction:'处理你的指示',match:'匹配本人回复',check:'发送前复查'};
const outcomes={reply:'回复',ask:'问你',lookup:'查资料',ignore:'结束',wait:'暂缓'};
const seeMatter=n=>{const a=el('a','#'+n);a.href='#structure/'+n;return a;};
let structureVersion='';
function disclosure(key,label,open=false) {
  const d=el('details'); d.dataset.key=key; d.open=open; d.append(el('summary',label));return d;
}
function callView(call,open,expanded) {
  const {inputs,result,runtime}=call;
  const elapsed=call.status==='interrupted'?'服务已中断':call.status==='running'?'进行中':call.status==='failed'?'失败':((call.finished-call.started).toFixed(1)+' 秒');
  const node=disclosure('call-'+call.id,`调用 ${call.id} · ${stages[call.stage]} · ${elapsed}`,open);
  node.className='model-call';
  if(inputs.candidates){
    const candidates=el('p',inputs.candidates.length?'参考事项 ':'当时没有候选事项。','sub');
    inputs.candidates.forEach((n,index)=>{if(index)candidates.append('、');candidates.append(seeMatter(n));});node.append(candidates);
  }
  if(inputs.history!==undefined)node.append(el('p',`本批 ${inputs.messages.length} 条来信，带入 ${inputs.history} 条前文。`,'sub'));
  if(inputs.task)node.append(el('p',inputs.task),el('p','提供的资料：'+inputs.sources.join('、'),'sub'));
  for(const g of result.groups || []) {
    const dest=el('p',(g.title || '来信')+' · ');
    if(g.assigned.length)g.assigned.forEach(n=>{dest.append(inputs.candidates?.includes(n)?'归入已有事项 ':'新建事项 ',seeMatter(n),' ');});
    else dest.append('待归入事项');dest.append(' · '+(outcomes[g.action] || '待核实'));node.append(dest);
    node.append(el('p',g.reason || '', 'sub'));
    if(g.matter && !g.assigned.includes(g.matter)) node.append(el('p',`模型建议事项 #${g.matter}，最终归属按收件记录显示。`,'sub'));
  }
  if(call.stage==='search' && Array.isArray(result.terms))node.append(el('p','检索词：'+result.terms.join('、'),'sub'));
  if(result.matches)node.append(el('p',result.matches.length?'本人回复匹配到 '+result.matches.map(m=>'#'+m.matter).join('、'):'没有匹配到已处理事项。'));
  if(result.action)node.append(el('p',[outcomes[result.action] || result.action,result.reason].filter(Boolean).join(' · ')));
  if(call.stage==='check' && call.status==='completed')node.append(el('p',result.owner_reply?'找到本人回复。':result.uncertain?'归属待确认。':'未找到对应的本人回复。'));
  if(runtime.thread){
    const run=disclosure('runtime-'+call.id,'运行详情',expanded.has('runtime-'+call.id));
    run.append(el('p',`thread/sample · ${runtime.model} · RPC ${runtime.rpc}`,'sub'),el('p','后台线程 '+runtime.thread,'sub'),el('p','起始轮次 '+runtime.turn,'sub'));node.append(run);
  }
  if(Object.keys(inputs.anchors || {}).length) {
    for(const [mid,n] of Object.entries(inputs.anchors || {}))node.append(el('p',`引用 ${mid} 已关联事项 #${n}`,'sub'));
  }
  return node;
}
async function refreshStructure(force=false) {
  const hash=location.hash;
  if(!hash.startsWith('#structure'))return;
  const target=$('structure');
  try {
    const data=await api('/api/structure');if(location.hash!==hash)return;
    const version=JSON.stringify(data);if(!force && version===structureVersion)return;
    const expanded=new Set([...target.querySelectorAll('details[open]')].map(x=>x.dataset.key));
    const first=force || !structureVersion;structureVersion=version;
    const focus=Number(hash.split('/')[1]);
    const sources=data.sources.sort((a,b)=>(b.matters[0]?.updated || 0)-(a.matters[0]?.updated || 0));
    const head=el('div',undefined,'detailhead');const back=el('a','返回收件箱');back.href='#';head.append(el('h1','会话结构'),back);
    target.replaceChildren(head,el('p','按飞书来源展开，可以看每条消息归到了哪件事。后台模型从同一个初始化轮次分别取样，每次只带入本次材料。你主动展开讨论时，才会建立事项专属的 Codex 会话。','intro'));
    for(const scope of sources) {
      const ids=new Map(scope.calls.map(c=>[c.id,c]));const key=scope.chat+'/'+scope.topic;
      const group=disclosure(key,`${scope.label} · ${scope.kind==='p2p'?'私聊':scope.topic?'群话题':'群聊'} · ${scope.matters.length} 件事项`,expanded.has(key)||(first && (focus?scope.matters.some(m=>m.id===focus):scope===sources[0])));
      group.className='source-tree';group.append(el('p',scope.topic?'飞书话题 '+scope.topic:'飞书会话 '+scope.chat,'sub'));
      for(const m of scope.matters) {
        const itemKey='matter-'+m.id;
        const item=disclosure(itemKey,`#${m.id} ${m.title} · ${names[m.status]}`,expanded.has(itemKey)||(first && m.id===focus));
        for(const msg of m.messages) item.append(el('p',stamp(msg.at)+' · '+msg.text,'source-msg'));
        const routed=new Set(m.calls.flatMap(id=>ids.get(id)?.stage==='route'?ids.get(id).inputs.messages:[]));
        const missing=m.messages.filter(msg=>!routed.has(msg.id)).length;
        if(missing)item.append(el('p',`${missing} 条来信只有归属记录，未保存当时的路由调用。`,'sub'));
        for(const id of [...m.calls].reverse())item.append(callView(ids.get(id),expanded.has('call-'+id)||(first && m.id===focus && ids.get(id).stage==='route'),expanded));
        if(m.receipts)item.append(el('p',`飞书已确认收到 mute 的 ${m.receipts} 条回复。`,'sub'));
        if(m.discussion){const link=el('a','打开关联的 Codex 讨论 ↗');link.href='codex://threads/'+m.discussion;item.append(link);} else item.append(el('p','尚未展开独立 Codex 讨论。','sub'));
        item.append(btn('查看事项',async()=>{filter='all';location.hash='';await select(m.id,true);},'small'));group.append(item);
      }
      for(const msg of scope.pending)group.append(el('p','待归类 · '+msg.text,'source-msg'));
      const linked=new Set(scope.matters.flatMap(m=>m.calls));
      for(const c of scope.calls)if(!linked.has(c.id))group.append(callView(c,expanded.has('call-'+c.id),expanded));
      target.append(group);
    }
    if(!sources.length)target.append(el('p','收到来信后，这里会显示来源和事项。','empty'));
  } catch(e) { notify(e.message); }
}
function showView(){
  const visible=location.hash.startsWith('#structure'); $('structure').hidden=!visible;
  document.querySelector('main').hidden=visible; $('structure-link').hidden=visible;
  if(visible)refreshStructure(true);
}
async function api(path, opts) {
  const r = await fetch(path, opts), data = await r.json();
  if (!r.ok) throw Error(data.error || '请求失败');
  return data;
}
function filtered() { return items.filter(i => filter === 'all' || i.status === filter || (filter==='ask' && i.status==='uncertain')); }
function drawList() {
  const root = $('list'); root.replaceChildren(); const rows = filtered();
  for (const i of rows) {
    const row = btn('', () => select(i.id, true), 'row' + (i.id === selected ? ' active' : ''));
    const top = el('div', undefined,'rowtop'); top.append(badge(i.status), el('span',stamp(i.updated),'date'));
    row.append(top,el('span',i.title,'rowtitle'),el('span',source(i),'sub')); root.append(row);
  }
  if (!rows.length) root.append(el('p', filter === 'ask' ? '没有需要你决定的事项。' : '还没有收到来信。','empty'));
  for (const b of document.querySelectorAll('[data-filter]')) b.setAttribute('aria-pressed', String(b.dataset.filter === filter));
}
async function refresh(force=false, followItem=null) {
  try {
    const data = await api('/api/inbox'); token = data.token; items = data.items;
    $('mode').textContent = data.live ? '自动发送已开启' : data.scoped_live ? '仅指定会话实发' : '只读试跑';
    $('total').textContent = `${items.length} 件`; $('askcount').textContent = String(items.filter(i=>['ask','uncertain'].includes(i.status)).length);
    $('sync').textContent = data.error ? `同步遇到问题 · ${data.error}` : `${data.working ? '同步中' : '上次收件'}${data.sync ? ' · '+stamp(Number(data.sync)) : ''}${data.pending ? ' · '+data.pending+' 条待归类' : ''}`;
    if (selected && filter==='ask' && (selected===followItem || document.body.classList.contains('show-detail')) && items.some(i=>i.id===selected && !['ask','uncertain'].includes(i.status))) filter='all';
    const rows=filtered();
    if (!rows.some(i=>i.id===selected)) { selected = rows[0]?.id || null; revision = 0; editing=false; }
    drawList();
    if (!selected) { $('detail').replaceChildren(el('p','当前筛选下没有事项。','empty')); return; }
    const current=rows.find(i=>i.id===selected);
    if (force || (current?.revision!==revision && (!editing || ['handled','sent','ignored'].includes(current?.status)))) await select(selected,false);
  } catch(e) { $('sync').textContent=e.message; }
}
async function select(id, focus) {
  const n=++sequence; selected=id; drawList();
  try {
    const item = await api('/api/items/'+id);
    if(n!==sequence || selected!==id) return;
    revision=item.revision; editing=false; render(item);
    if (focus) document.body.classList.add('show-detail');
  } catch(e) { notify(e.message); }
}
async function act(item, action, text='') {
  try {
    const data = await api(`/api/items/${item.id}/${action}`, {method:'POST',headers:{'Content-Type':'application/json','X-Mute-Token':token},body:JSON.stringify({revision:item.revision,text})});
    if(action==='discuss') { location.href=data.url; return; }
    editing=false;
    await refresh(true, item.id);
    const status=items.find(row=>row.id===item.id)?.status;
    const results={sent:'mute 已在飞书回复。',handled:'你已在飞书回复，事项已处理。',ask:'mute 还需要你补充情况。',
      preview:'试跑已完成，回复仅在本机显示。',taken:'mute 会等待这件事的后续进展。',ignored:'这件事已结束。'};
    notify(results[status] || '已交给 mute。');
  } catch(e) { notify(e.message); }
}
function instructionPanel(item) {
  const box=el('section',undefined,'panel question');
  box.append(el('h3',item.status==='ask'?'需要你决定':'告诉 mute'));
  if(item.question) box.append(el('p',item.question,'body'));
  if(item.reason && item.status!=='preview') box.append(el('p',item.reason,'sub'));
  const input=el('textarea');
  input.placeholder='告诉 mute 该怎么处理，或补充情况';
  input.setAttribute('aria-label',input.placeholder);
  input.maxLength=2400;
  const submit=btn('交给 mute 处理',async () => {
    if(input.readOnly || !input.value.trim()) return;
    input.readOnly=true; submit.disabled=true; submit.textContent='mute 处理中…';
    try { await act(item,'decide',input.value); }
    finally { input.readOnly=false; submit.disabled=!input.value.trim(); submit.textContent='交给 mute 处理'; }
  },'primary small');
  submit.disabled=true;
  input.oninput=()=>{ editing=Boolean(input.value); submit.disabled=!input.value.trim(); };
  const tools=el('div',undefined,'actions'); tools.append(submit);
  box.append(input,tools,el('p',item.can_send?'需要回复时，mute 会直接回复这个飞书会话。':'这件事仅在本机试跑。','sub'));
  return box;
}
function render(i) {
  const root=$('detail'); root.replaceChildren();
  const target = i.messages.find(m=>m.id===i.target), top=el('div',undefined,'detailhead');
  top.append(badge(i.status),btn('返回列表',()=>document.body.classList.remove('show-detail'),'back small')); root.append(top,el('h2',i.title));
  const meta=el('div',undefined,'sourceline'), link=el('a','打开飞书原消息 ↗');
  const url=new URL('https://applink.feishu.cn/client/chat/open'); url.searchParams.set('openChatId',target.chat);if(target.position) url.searchParams.set('position',target.position); else url.searchParams.set('messageId',target.id);
  link.href=target.link || url.href; link.target='_blank';link.rel='noreferrer'; meta.append(el('span',source(target),'sub'),link);root.append(meta);
  const thread=el('section');thread.append(el('h3','来信与回复'));
  const lines=[...i.messages.map(m=>({who:m.name,at:m.at,text:m.text})),...i.events.filter(e=>['本人回复','自动回复'].includes(e.kind)).map(e=>({who:e.kind,at:e.at,text:e.text,own:true}))].sort((a,b)=>a.at-b.at);
  for(const m of lines) { const row=el('div',undefined,'line'+(m.own?' own':''));row.append(el('small',m.who+' · '+stamp(m.at)),el('p',m.text));thread.append(row); } root.append(thread);
  if(i.status==='preview' && i.draft) {
    const box=el('section',undefined,'panel');box.append(el('h3','试跑结果 · 未发送'),el('p',i.draft,'body'));root.append(box);
  }
  if(['ask','taken','ready','preview'].includes(i.status)) {
    root.append(instructionPanel(i));
  } else if(i.reason || i.question) {
    const box=el('section',undefined,'panel');box.append(el('h3','处理结果'));
    if(i.reason) box.append(el('p',i.reason,'body')); if(i.question) box.append(el('p',i.question,'body'));
    root.append(box);
  }
  if(i.refs.length) { const box=el('section',undefined,'panel');box.append(el('h3','引用资料'));for(const r of i.refs)box.append(el('b',r.name),el('p',r.quote,'quote'));root.append(box); }
  const more=el('details');more.append(el('summary','处理记录'));for(const e of i.events) more.append(el('p',stamp(e.at)+' · '+e.kind+' · '+e.text,'sub'));root.append(more);
  const actions=el('section',undefined,'actions');
  const structureLink=el('a','查看会话结构');structureLink.href='#structure/'+i.id; actions.append(structureLink);
  actions.append(btn(i.discussion?'回到 Codex 讨论 ↗':'在 Codex 展开讨论 ↗',()=>act(i,'discuss'),'small'));root.append(actions);
}
for(const b of document.querySelectorAll('[data-filter]')) b.addEventListener('click',()=>{filter=b.dataset.filter;selected=null;document.body.classList.remove('show-detail');refresh(true);});
window.addEventListener('hashchange',showView);
showView();refresh(true);setInterval(()=>{refresh();refreshStructure();},10000);
