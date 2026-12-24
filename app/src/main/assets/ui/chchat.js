'use strict';
// ch approvals and permissions inside the chat, so answering a request never means leaving it.
//  · The card above the composer shows the oldest request of this chat's own ch session in full,
//    with the console's buttons, 700 ms reading pause and second step for standing rules.
//    Requests of other sessions are one line below it; that opens them in a sheet.
//  · Showing requests reads the queue only (`chApprovals`). `chConsole`, which starts ch's console
//    service on the computer, runs when the person decides something or opens 「ch 权限」.
//  · Nothing is approved by itself, and there is no "approve all".
// Which requests wait comes with every status answer (chNoteStatus); the text is read once per change.
const CHC={items:[],paused:'',device:'',reading:false,again:false,failedAt:0,fold:'',open:'',id:'',shownAt:0,errors:new Map(),sheet:null,perm:null};

// The ch session behind a chat. The pane's title names it while ch attaches and is always current;
// otherwise the bridge read it from the running ch process (`ch_session`).
function chSessionOf(agent){
 if(!agent||agent.tmux)return '';
 const a=S.agents.find(x=>x.pane_id===agent.pane_id&&x.identity===agent.identity)||agent;
 const id=PK_TITLE_CH.exec(String(a.terminal_title||a.terminal_title_stripped||''))?.[2]||a.ch_session||a.ch_resume?.session||'';
 return PK_ID.test(id)?id:'';}
function chChatAgent(){const c=S.chat;return c?.agent&&!c.stale&&S.device&&!S.demo&&!CH.view?c.agent:null;}
function chWaitingFor(agent){const id=chSessionOf(agent),s=chSummaryData();return id&&s?s.waiting.filter(x=>x.session===id).length:0;}
// The one chat every waiting request belongs to, if there is one (the list's banner opens it).
function chWaitingChat(){
 const s=chSummaryData(),ids=new Set((s?.waiting||[]).map(x=>x.session));if(ids.size!==1||s.count!==s.waiting.length)return null;
 const found=S.agents.filter(a=>chSessionOf(a)===[...ids][0]);return found.length===1?found[0]:null;}

// ─── The queue ──────────────────────────────────────────────────────────────
function chLive(items){const now=Date.now()/1000;return items.filter(x=>!CH.gone.has(x.id)&&Number(x.expires_at)>now);}
// Reads the texts when the set of waiting requests (or the pause) is not the one already here.
function chChatSync(force=false){
 const s=chSummaryData();
 if(CHC.device!==chDevice()){CHC.device=chDevice();CHC.items=[];CHC.paused='';CHC.errors.clear();}
 if(!s||!s.count||!chChatAgent()&&!CHC.sheet){if(s&&!s.count)CHC.items=[];chChatPaint();return;}
 const have=new Set(CHC.items.map(x=>x.id)),want=new Set(s.waiting.map(x=>x.id));
 CHC.items=CHC.items.filter(x=>want.has(x.id));
 if(force||s.paused!==CHC.paused||[...want].some(id=>!have.has(id)))chChatRead();
 chChatPaint();}
async function chChatRead(){
 if(CHC.reading){CHC.again=true;return;}
 if(Date.now()-CHC.failedAt<2000)return;
 CHC.reading=true;const dev=chDevice(),seen=chSummaryData();
 try{const r=await remote('chApprovals');if(dev!==chDevice())return;
  CHC.items=(r?.approvals||[]).filter(x=>typeof x?.id==='string');CHC.paused=seen?.paused||r?.paused||'';CHC.failedAt=0;
 }catch(_){CHC.failedAt=Date.now();/* the next status asks again */}
 finally{CHC.reading=false;chChatPaint();if(CHC.again){CHC.again=false;chChatRead();}}}
function chChatFailed(id,why){if(why)CHC.errors.set(id,why);else CHC.errors.delete(id);chChatPaint();}

// ─── The card ───────────────────────────────────────────────────────────────
function chChatBox(){
 const footer=document.getElementById('composer');if(!footer)return null;
 let box=document.getElementById('ch-chat');
 // A new box (the chat was drawn again) has shown nothing yet: the reading pause starts over.
 if(!box||box.nextElementSibling!==footer){box?.remove();box=el('div','ch-chat');box.id='ch-chat';footer.before(box);CHC.id='';}
 return box;}
// Folded while the person writes, on a short screen, or over an open question card: one line then.
function chChatFolded(item){
 if(CHC.fold===item.id)return true;if(CHC.open===item.id)return false;
 const t=document.activeElement,f=document.getElementById('composer');
 return innerHeight<=560||t instanceof HTMLTextAreaElement&&!!t.closest('#composer')||!!f?.classList.contains('asking');}
function chChatPaint(){
 chSheetPaint();
 const agent=chChatAgent(),box=agent?chChatBox():document.getElementById('ch-chat');if(!box)return;
 const mine=agent?chSessionOf(agent):'',live=agent?chLive(CHC.items):[];
 const own=live.filter(x=>x.session===mine),others=live.filter(x=>x.session!==mine),item=own[0]||null;
 if((item?.id||'')!==CHC.id){CHC.id=item?.id||'';CHC.shownAt=0;}
 // Folding and unfolding is the person's, or settled when the card appears; typing later never moves it.
 const folded=!!item&&(CHC.shownAt?box.dataset.folded==='1'&&CHC.open!==item.id||CHC.fold===item.id:chChatFolded(item));
 const sig=JSON.stringify([item&&[item.id,folded,item.approvable,item.approve_reason,CHC.errors.get(item.id)||'',CH.busy===item.id],own.length,others.map(x=>x.id)]);
 if(box.dataset.sig===sig)return;
 // The reading pause starts over whenever the text comes (back) on screen.
 if(item&&(!CHC.shownAt||box.dataset.folded==='1'&&!folded))CHC.shownAt=Date.now();
 box.dataset.sig=sig;box.dataset.folded=folded?'1':'0';
 const top=box.querySelector('.ch-text')?.scrollTop||0,same=box.dataset.id===(item?.id||'');box.dataset.id=item?.id||'';
 box.replaceChildren();
 if(item){
  const card=el('section','ch-ask'+(folded?' folded':''));card.setAttribute('role','alert');card.setAttribute('aria-label','ch 审批');
  const head=btn('','ch-ask-head',()=>chChatToggle(item,!folded));head.setAttribute('aria-expanded',String(!folded));
  const t=el('span','grow');t.append(el('strong','',item.asks||'命令审批'));
  t.append(el('small','','ch 审批'+(own.length>1?' · 第 1 条，共 '+own.length+' 条':'')));
  const left=el('span','ch-left');left.dataset.exp=item.expires_at;
  head.append(icon(item.standing?'lock':'alert'),t,left,folded?el('span','ch-ask-more','查看'):icon('down'));card.append(head);
  if(!folded){const body=el('div','ch-ask-body');body.append(chApprovalTags(item),chDetail(item,CHC.shownAt));
   // Sent: the answer takes a moment (the first one also starts ch's console service).
   if(CH.busy===item.id)chBusy(body);
   const why=CHC.errors.get(item.id);if(why)body.querySelector('.ch-actions').before(el('p','ch-warn',why));
   card.append(body);}
  box.append(card);}
 if(others.length){const names=[...new Set(others.map(chProjectName).filter(Boolean))];
  const line=btn('','ch-others',chOthersOpen,'alert');line.append(el('span','grow','其他会话有 '+others.length+' 条 ch 审批'+(names.length?' · '+names.slice(0,2).join('、')+(names.length>2?' 等':''):'')),el('span','ch-ask-more','查看'));box.append(line);}
 if(same&&top){const pre=box.querySelector('.ch-text');if(pre)pre.scrollTop=top;}
 // 「已批准这一条」 must not lie over the next request's buttons.
 const t=document.getElementById('toast');if(t?.classList.contains('show'))toastSpot(t);
 chUpdateTimes();}
function chBusy(box){box.querySelectorAll('.ch-actions button').forEach(b=>{b.disabled=true;});box.querySelector('.ch-actions').prepend(el('span','spinner mini'),el('span','ch-fine grow','正在处理…'));}
function chChatToggle(item,fold){
 CHC.fold=fold?item.id:'';CHC.open=fold?'':item.id;
 // Reading a command needs the room the keyboard takes.
 if(!fold&&document.activeElement instanceof HTMLTextAreaElement)document.activeElement.blur();
 chChatPaint();}

// ─── Other sessions' requests, in a sheet over the chat ─────────────────────
function chOthersOpen(){
 const box=sheet('其他会话的 ch 审批'),list=el('div','ch-sheet-list');box.append(list);
 CHC.sheet={list,open:'',shownAt:0,sig:'',mine:chSessionOf(S.chat?.agent)};chSheetPaint();}
function chSheetPaint(){
 const s=CHC.sheet;if(!s)return;if(!s.list.isConnected){CHC.sheet=null;return;}
 const items=chLive(CHC.items).filter(x=>x.session!==s.mine);
 const sig=JSON.stringify([s.open,items.map(x=>[x.id,x.approvable,CHC.errors.get(x.id)||'',CH.busy===x.id])]);if(sig===s.sig)return;s.sig=sig;
 s.list.replaceChildren();
 if(!items.length){s.list.append(el('p','muted','都处理完了，或者已经过期。'));return;}
 s.list.append(el('p','ch-note','最早的在前，每一条只代表一条命令。'));
 const card=el('div','card ch-list');
 items.forEach(item=>{const open=item.id===s.open;
  card.append(chApprovalRow(item,open,()=>{s.open=open?'':item.id;s.shownAt=Date.now();chSheetPaint();}));
  if(open){const d=chDetail(item,s.shownAt);if(CH.busy===item.id)chBusy(d);const why=CHC.errors.get(item.id);if(why)d.querySelector('.ch-actions').before(el('p','ch-warn',why));card.append(d);}});
 s.list.append(card);chUpdateTimes();}

// ─── 「ch 权限」: this session's ports, rules and modes ─────────────────────
function chPermOpen(agent){
 const id=chSessionOf(agent);if(!id){toast('这个对话不是 ch 会话');return;}
 const box=sheet('ch 权限');box.classList.add('ch-perm-sheet');
 const body=el('div','ch-perm');body.append(el('div','loading','正在读取这个会话的权限…'));box.append(body);
 CH.data=null;CH.readOnly='';CH.readOnlyReason='';
 CHC.perm={agent,id,body,seq:0};chPermLoad();}
function chPermHere(){const p=CHC.perm;if(p&&!p.body.isConnected)CHC.perm=null;return CHC.perm;}
async function chPermLoad(){
 const p=chPermHere();if(!p)return;const seq=++p.seq,dev=chDevice(),stale=()=>chPermHere()!==p||p.seq!==seq||dev!==chDevice();
 let why='';
 try{const r=await remote('chConsole',{action:'list',request_id:uuid()});if(stale())return;
  if(r?.ok){CH.data=r.result;CH.readOnly='';chPermPaint(p);return;}why=r?.error||'这台电脑上的 ch 还没有手机控制台。';
 }catch(e){why=e.message||String(e);if(stale())return;}
 try{const ro=await remote('chApprovals');if(stale())return;CH.data=chReadOnlyData(ro);CH.readOnly=CH.readOnlyReason=why;chPermPaint(p);}
 catch(e){if(!stale())p.body.replaceChildren(el('p','note error',e.message||String(e)),btn('重试','secondary wide',()=>chPermLoad()));}}
// The console's 「端口与 SSH」 page, cut down to one session.
function chPermData(data,id){
 const mine=x=>x.session===id,ports=data.ports||{},standing=data.standing||{};
 return {...data,only:id,ports:{...ports,sessions:(ports.sessions||[]).filter(mine)},candidates:(data.candidates||[]).filter(mine),
  standing:{...standing,rules:(standing.rules||[]).filter(mine),modes:(standing.modes||[]).filter(mine)}};}
function chPermPaint(p){
 const top=p.body.closest('.sheet')?.scrollTop||0;p.body.replaceChildren();
 p.body.append(el('p','muted','只管这个对话的 ch 会话（'+shortChId(p.id)+(projectOf(p.agent)?' · '+projectOf(p.agent):'')+'）。'));
 if(CH.readOnly)p.body.append(el('p','ch-warn',CH.readOnlyReason+' 现在只能查看。'));
 if(CH.data.paused==='paused')p.body.append(el('p','ch-warn','ch 已暂停：不能批准，等待中的请求会被拒绝。到 ch 控制台恢复。'));
 paintPorts(p.body,chPermData(CH.data,p.id));
 p.body.append(btn('全部会话和桥 · ch 控制台','secondary wide',()=>chConsoleOpen('ports'),'settings'));
 const box=p.body.closest('.sheet');if(box)box.scrollTop=top;chUpdateTimes();}
// 开放端口 / 添加常开 replace this sheet with their own; afterwards the list shows the result.
function chPermReturn(data){if(!data.only||CH.view||overlay.childElementCount)return;const a=chChatAgent();if(a&&chSessionOf(a)===data.only)chPermOpen(a);}

// ─── Hooks ──────────────────────────────────────────────────────────────────
(function(){
 const baseChat=renderChat,baseMenu=chatMenu,baseRow=agentRow;
 renderChat=function(...args){const r=baseChat(...args);chChatSync();return r;};
 chatMenu=function(){baseMenu();const a=chChatAgent(),box=overlay.querySelector('.sheet');if(!a||!box||!chSessionOf(a))return;
  const item=menuItem(box,'ch 权限',()=>chPermOpen(a),'lock','临时端口、常开规则和会话模式'),after=box.querySelectorAll('.menu-item')[0];if(after)after.after(item);};
 agentRow=function(a){const row=baseRow(a),n=chWaitingFor(a);if(n){const meta=row.querySelector('.card-meta');
  if(meta)meta.prepend(el('span','tag ch-wait-tag','ch 审批 '+n));}return row;};
})();
// A request that ran out leaves the card by itself.
setInterval(()=>{if(S.active&&CHC.items.length&&(chChatAgent()||CHC.sheet))chChatPaint();},1000);
