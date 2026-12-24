'use strict';
// Hold-to-speak voice input (VoiceInput.kt): Android SpeechRecognizer live transcription with
// RecognizerIntent dialog fallback. Results are inserted into the composer draft for review —
// never sent automatically. Loaded before app.js: declarations and document listeners only.

const VOICE_CANCEL_ENTER=56;// px upward from pointerdown to enter cancel state
const VOICE_CANCEL_LEAVE=40;// px upward hysteresis to return to recording
const VOICE_MIN_HOLD_MS=260;// brief taps show a hold hint instead of failing with no_speech
const VOICE_BAR_WEIGHTS=[0.45,0.78,1.0,0.72,0.48];
let voiceSeq=0;

const VOICE={
 active:false,
 phase:'idle',// 'idle' | 'starting' | 'listening' | 'finishing' | 'dialog'
 id:'',
 key:'',
 sel:null,
 pointerId:null,
 keyboard:false,
 startY:0,
 startedAt:0,
 cancelling:false,
 releasedEarly:'',// '' | 'short' | 'cancel' | 'stop'
 awaitingPerm:'',
 partial:'',
 level:0,
 hud:null,
 btn:null,
 timer:null,
};

function voiceIsAsciiWord(c){return !!c&&/[A-Za-z0-9]/.test(c);}

// Pure helper: inserts recognized text into an existing draft at [sel.start, sel.end], adding a
// single space only when two ASCII words touch directly.
function voiceMergeText(existing,incoming,sel){
 const add=String(incoming||'').trim();
 const base=String(existing||'');
 if(!add)return {text:base,cursor:base.length};
 const hasSel=sel&&Number.isInteger(sel.start)&&Number.isInteger(sel.end)&&sel.start>=0&&sel.end>=sel.start&&sel.end<=base.length;
 const before=hasSel?base.slice(0,sel.start):base;
 const after=hasSel?base.slice(sel.end):'';
 const padBefore=before.length&&voiceIsAsciiWord(before[before.length-1])&&voiceIsAsciiWord(add[0])?' ':'';
 const padAfter=after.length&&voiceIsAsciiWord(add[add.length-1])&&voiceIsAsciiWord(after[0])?' ':'';
 const text=before+padBefore+add+padAfter+after;
 const cursor=(before+padBefore+add).length;
 return {text,cursor};
}

function voiceFmtTime(ms){
 const s=Math.max(0,Math.floor(ms/1000));
 const m=Math.floor(s/60);
 return m+':'+String(s%60).padStart(2,'0');
}

function voiceInsert(key,text,sel){
 const clean=String(text||'').trim();
 if(!clean)return;
 const cur=S.drafts.get(key)||'';
 const merged=voiceMergeText(cur,clean,sel);
 S.drafts.set(key,merged.text);
 const compose=document.querySelector('#composer .composer');
 if(compose&&compose.dataset.key===key){
  const input=compose.querySelector('textarea');
  const send=compose.querySelector('.send');
  if(input){
   input.value=merged.text;
   try{input.setSelectionRange(merged.cursor,merged.cursor);}catch(_){}
   compose.grow?.();
   if(typeof slashSuggest==='function')slashSuggest(compose,input);
  }
  if(send)send.disabled=compose.classList.contains('offline')||(!merged.text.trim()&&!attCount(key));
 }
 haptic('tick');
}

function voiceBuildButton(compose,input,key){
 const b=ib('mic','按住语音输入',()=>{});
 b.classList.add('voice-btn');
 b.title='按住说话，松开转文字（上滑取消）';
 b.setAttribute('aria-pressed','false');
 b.oncontextmenu=e=>e.preventDefault();
 b.onpointerdown=e=>{
  if(e.button&&e.button!==0)return;
  e.preventDefault();
  if(VOICE.active)return;
  const sel=document.activeElement===input?{start:input.selectionStart,end:input.selectionEnd}:null;
  try{b.setPointerCapture(e.pointerId);}catch(_){}
  voiceStart(b,key,sel,{pointerId:e.pointerId,startY:e.clientY,keyboard:false});
 };
 // Keyboard / TalkBack accessibility: Enter or Space toggles recording on/off.
 b.onkeydown=e=>{
  if(e.key==='Escape'&&VOICE.active){e.preventDefault();voiceCancel(false);return;}
  if(e.key!=='Enter'&&e.key!==' ')return;
  e.preventDefault();
  if(VOICE.active&&VOICE.keyboard){voiceRelease();return;}
  if(VOICE.active)return;
  const sel=document.activeElement===input?{start:input.selectionStart,end:input.selectionEnd}:null;
  voiceStart(b,key,sel,{pointerId:null,startY:0,keyboard:true});
 };
 // Synthetic accessibility click (detail === 0) without pointerdown toggles recording.
 b.onclick=e=>{
  if(e.detail!==0)return;
  if(VOICE.active&&VOICE.keyboard){voiceRelease();return;}
  if(VOICE.active)return;
  const sel=document.activeElement===input?{start:input.selectionStart,end:input.selectionEnd}:null;
  voiceStart(b,key,sel,{pointerId:null,startY:0,keyboard:true});
 };
 return b;
}

function voiceStart(button,key,sel,opts){
 if(VOICE.active)return;
 const id='v'+(++voiceSeq);
 VOICE.active=true;
 VOICE.phase='starting';
 VOICE.id=id;
 VOICE.key=key;
 VOICE.sel=sel;
 VOICE.pointerId=opts.pointerId;
 VOICE.keyboard=!!opts.keyboard;
 VOICE.startY=opts.startY||0;
 VOICE.startedAt=Date.now();
 VOICE.cancelling=false;
 VOICE.releasedEarly='';
 VOICE.awaitingPerm='';
 VOICE.partial='';
 VOICE.level=0;
 VOICE.btn=button;
 haptic('tick');
 voicePaintButton();
 voiceShowHud();
 voiceStartTimer();
 rpc('voiceStart',{id}).then(r=>{
  const mode=r?.mode||'inline';
  if(VOICE.id!==id){
   // Cancelled before voiceStart resolved: stop native inline capture so the mic never stays open.
   if(mode==='inline')rpc('voiceCancel',{id}).catch(()=>{});
   return;
  }
  if(mode==='permission'){
   VOICE.awaitingPerm=id;
   voiceReset(true);
   return;
  }
  if(mode==='dialog'){
   // System dialog handles recording on its own Activity; hide our inline HUD and wait for result.
   VOICE.active=true;
   VOICE.phase='dialog';
   VOICE.releasedEarly='';
   VOICE.cancelling=false;
   voiceHideHud();
   voiceStopTimer();
   voicePaintButton();
   return;
  }
  // mode === 'inline'
  if(VOICE.releasedEarly==='cancel'||VOICE.releasedEarly==='short'){
   const short=VOICE.releasedEarly==='short';
   rpc('voiceCancel',{id}).catch(()=>{});
   voiceReset(false);
   if(short)toast('按住麦克风说话，松开转文字（上滑取消）');
   return;
  }
  if(VOICE.releasedEarly==='stop'){
   VOICE.phase='finishing';
   voicePaintButton();
   voicePaintHud();
   rpc('voiceStop',{id}).catch(()=>{});
   return;
  }
  VOICE.phase='listening';
  voicePaintButton();
  voicePaintHud();
 }).catch(e=>{
  if(VOICE.id!==id)return;
  voiceReset(false);
  if(e?.code==='voice_unavailable'){voiceHelpSheet(key,e.info);return;}
  toast(e?.message||'语音输入启动失败');
 });
}

function voiceMove(clientY){
 if(VOICE.phase!=='starting'&&VOICE.phase!=='listening')return;
 const dy=VOICE.startY-clientY;
 if(!VOICE.cancelling&&dy>=VOICE_CANCEL_ENTER){
  VOICE.cancelling=true;
  haptic('tick');
  voicePaintButton();
  voicePaintHud();
 }else if(VOICE.cancelling&&dy<VOICE_CANCEL_LEAVE){
  VOICE.cancelling=false;
  voicePaintButton();
  voicePaintHud();
 }
}

function voiceRelease(){
 if(!VOICE.active||VOICE.releasedEarly)return;
 if(VOICE.phase==='dialog'||VOICE.phase==='finishing')return;
 const id=VOICE.id;
 if(VOICE.cancelling){
  if(VOICE.phase==='starting'){VOICE.releasedEarly='cancel';voiceHideHud();voiceStopTimer();voicePaintButton(true);return;}
  voiceCancel(false);
  return;
 }
 const held=Date.now()-VOICE.startedAt;
 if(!VOICE.keyboard&&held<VOICE_MIN_HOLD_MS&&!VOICE.partial){
  if(VOICE.phase==='starting'){VOICE.releasedEarly='short';voiceHideHud();voiceStopTimer();voicePaintButton(true);return;}
  rpc('voiceCancel',{id}).catch(()=>{});
  voiceReset(false);
  toast('按住麦克风说话，松开转文字（上滑取消）');
  return;
 }
 if(VOICE.phase==='starting'){
  VOICE.releasedEarly='stop';
  VOICE.phase='finishing';
  voicePaintButton();
  voicePaintHud();
  return;
 }
 VOICE.phase='finishing';
 voiceStopTimer();
 voicePaintButton();
 voicePaintHud();
 rpc('voiceStop',{id}).catch(()=>{});
}

function voiceCancel(silent){
 const id=VOICE.id;
 if(id&&(VOICE.phase==='starting'||VOICE.phase==='listening'||VOICE.phase==='finishing')){
  rpc('voiceCancel',{id}).catch(()=>{});
 }
 const wasActive=VOICE.active;
 voiceReset(false);
 if(wasActive&&!silent)toast('已取消语音输入');
}

function voiceReset(keepPerm){
 VOICE.active=false;
 VOICE.phase='idle';
 VOICE.id='';
 VOICE.key='';
 VOICE.sel=null;
 VOICE.pointerId=null;
 VOICE.keyboard=false;
 VOICE.startY=0;
 VOICE.startedAt=0;
 VOICE.cancelling=false;
 VOICE.releasedEarly='';
 if(!keepPerm)VOICE.awaitingPerm='';
 VOICE.partial='';
 VOICE.level=0;
 voiceStopTimer();
 voiceHideHud();
 voicePaintButton(true);
 VOICE.btn=null;
}

function voiceStartTimer(){
 voiceStopTimer();
 VOICE.timer=setInterval(()=>{
  if(!VOICE.active||!VOICE.hud)return;
  const t=VOICE.hud.querySelector('.voice-time');
  if(t)t.textContent=voiceFmtTime(Date.now()-VOICE.startedAt);
 },250);
}
function voiceStopTimer(){if(VOICE.timer){clearInterval(VOICE.timer);VOICE.timer=null;}}

function voicePaintButton(clear=false){
 const b=VOICE.btn||document.querySelector('#composer .voice-btn');
 const c=b?.closest?.('.composer');
 if(!b)return;
 const on=!clear&&VOICE.active&&(VOICE.phase==='starting'||VOICE.phase==='listening'||VOICE.phase==='finishing');
 const cancel=on&&VOICE.cancelling;
 const finishing=on&&VOICE.phase==='finishing';
 b.classList.toggle('recording',on&&!cancel&&!finishing);
 b.classList.toggle('cancelling',cancel);
 b.classList.toggle('finishing',finishing);
 b.setAttribute('aria-pressed',on?'true':'false');
 if(c){
  c.classList.toggle('voice-active',on&&!cancel);
  c.classList.toggle('voice-cancel',cancel);
 }
}

function voiceShowHud(){
 voiceHideHud();
 const hud=el('div','voice-hud'+(VOICE.keyboard?' keyboard':''));
 hud.id='voice-hud';
 hud.setAttribute('role','status');
 hud.setAttribute('aria-live','polite');
 const top=el('div','voice-top');
 const bars=el('span','voice-bars');
 bars.setAttribute('aria-hidden','true');
 VOICE_BAR_WEIGHTS.forEach(()=>bars.append(el('span','voice-bar')));
 const cancelIc=icon('x');cancelIc.classList.add('voice-cancel-ic');
 const status=el('span','voice-status','准备麦克风…');
 const time=el('span','voice-time','0:00');
 top.append(bars,cancelIc,status,time);
 const live=el('div','voice-live empty','请说话…');
 const hint=el('div','voice-hint');
 const actions=el('div','voice-actions');
 actions.append(btn('取消','secondary small',()=>voiceCancel(false)),btn('完成','primary small',()=>voiceRelease()));
 hud.append(top,live,hint,actions);
 VOICE.hud=hud;
 document.body.append(hud);
 voicePositionHud();
 voicePaintHud();
}

function voicePositionHud(){
 if(!VOICE.hud)return;
 const footer=document.getElementById('composer');
 const below=footer?Math.round(footer.getBoundingClientRect().height)+12:84;
 VOICE.hud.style.bottom=below+'px';
}

function voicePaintHud(){
 const hud=VOICE.hud;
 if(!hud)return;
 const cancel=VOICE.cancelling;
 const finishing=VOICE.phase==='finishing';
 hud.classList.toggle('cancelling',cancel);
 const status=hud.querySelector('.voice-status');
 if(status){
  status.textContent=cancel?'松开取消':finishing?'正在转写…':VOICE.phase==='starting'?'准备麦克风…':'正在聆听…';
 }
 const live=hud.querySelector('.voice-live');
 if(live){
  const has=!!VOICE.partial;
  live.classList.toggle('empty',!has);
  live.textContent=has?VOICE.partial:(finishing?'正在整理识别结果…':'请说话…');
  live.scrollTop=live.scrollHeight;
 }
 const hint=hud.querySelector('.voice-hint');
 if(hint){
  hint.replaceChildren();
  if(cancel){
   hint.append(document.createTextNode('松开手指，取消本次语音输入'));
  }else if(finishing){
   hint.append(document.createTextNode('识别完成后会填入输入框，确认后再发'));
  }else if(VOICE.keyboard){
   hint.append(document.createTextNode('点「完成」或按空格结束，Esc 取消'));
  }else{
   hint.append(icon('send'),document.createTextNode('松开填入输入框 · 上滑取消'));
  }
 }
 voicePaintBars();
 voicePositionHud();
}

function voicePaintBars(){
 const hud=VOICE.hud;
 if(!hud)return;
 const bars=hud.querySelectorAll('.voice-bar');
 const lvl=VOICE.phase==='listening'&&!VOICE.cancelling?VOICE.level:0;
 bars.forEach((bar,i)=>{
  const h=Math.round(6+lvl/100*16*VOICE_BAR_WEIGHTS[i]);
  bar.style.height=h+'px';
 });
}

function voiceHideHud(){
 if(VOICE.hud){VOICE.hud.remove();VOICE.hud=null;}
}

function voicePermissionSheet(){
 const box=sheet('需要麦克风权限');
 box.append(el('p','','系统已关闭 Herdr Pocket 的麦克风权限，无法使用语音输入。前往应用设置打开「麦克风」权限后，回来按住麦克风按钮即可说话。'));
 const row=el('div','sheet-actions');
 row.append(btn('取消','secondary',closeSheet),btn('去设置','primary',()=>{closeSheet();rpc('openAppSettings').catch(error);}));
 box.append(row);
}

// No engine of this phone works: what was tried and why, the way to repair it, and the keyboard's own
// voice key, which needs none of them.
function voiceHelpSheet(key,info){
 const tried=(Array.isArray(info?.tried)?info.tried:[]).filter(x=>x&&typeof x.name==='string');
 const box=sheet('这台手机的语音识别用不了');
 box.append(el('p','','语音输入用的是手机系统自带的语音识别。'+(tried.length?'下面这些都试过了：':'这台手机上一个也没有找到。')));
 if(tried.length){const list=el('div','voice-tried');
  tried.forEach(x=>{const row=el('div','voice-engine'),t=el('div','grow');t.append(el('strong','',x.name),el('small','',String(x.reason||'用不了')));row.append(t);
   if(x.package)row.append(btn(x.error===9?'去开权限':'打开设置','secondary small',()=>rpc('voiceEngineSettings',{package:x.package}).catch(error)));list.append(row);});
  box.append(list);
  if(tried.some(x=>x.error===9))box.append(el('p','fine','「没有麦克风权限」说的是那个语音引擎自己，不是 Herdr Pocket。小米手机上通常是小爱同学或系统语音引擎：点「去开权限」，把麦克风设为允许，回来再按住说话。'));}
 box.append(el('p','','不想折腾的话，用输入法的语音也一样：点下面的按钮弹出键盘，按键盘上的麦克风（搜狗、百度、讯飞、Gboard 都有），说完看一眼再发送。'));
 const row=el('div','sheet-actions');
 row.append(btn('关闭','secondary',closeSheet),btn('用键盘的语音','primary',()=>{closeSheet();
  const compose=document.querySelector('#composer .composer');if(!compose||compose.dataset.key!==key)return;
  compose.querySelector('textarea')?.focus();rpc('showKeyboard').catch(()=>{});}));
 box.append(row);
}

// Handles native events emitted by VoiceInput.kt ({type:'voice', id, state, ...}).
function voiceEvent(e){
 if(!e||e.type!=='voice')return;
 if(e.state==='permission_granted'){
  VOICE.awaitingPerm='';
  toast('麦克风权限已开启，按住麦克风说话');
  return;
 }
 if(e.state==='permission_denied'){
  VOICE.awaitingPerm='';
  if(e.permanent)voicePermissionSheet();
  else toast('需要麦克风权限才能语音输入');
  return;
 }
 if(!VOICE.active||e.id!==VOICE.id)return;
 if(e.state==='ready'||e.state==='speaking'){
  if(VOICE.phase==='starting'||VOICE.phase==='listening'){
   VOICE.phase='listening';
   voicePaintButton();
   voicePaintHud();
  }
  return;
 }
 if(e.state==='level'){
  VOICE.level=Math.max(0,Math.min(100,Number(e.level)||0));
  voicePaintBars();
  return;
 }
 if(e.state==='partial'){
  VOICE.partial=String(e.text||'').trim();
  if(VOICE.phase==='starting')VOICE.phase='listening';
  voicePaintHud();
  return;
 }
 if(e.state==='finishing'){
  if(!VOICE.cancelling&&VOICE.phase!=='dialog'){
   VOICE.phase='finishing';
   voiceStopTimer();
   voicePaintButton();
   voicePaintHud();
  }
  return;
 }
 if(e.state==='fallback_dialog'){
  VOICE.phase='dialog';
  VOICE.cancelling=false;
  VOICE.releasedEarly='';
  voiceHideHud();
  voiceStopTimer();
  voicePaintButton();
  return;
 }
 if(e.state==='result'){
  const key=VOICE.key,sel=VOICE.sel,text=String(e.text||'').trim();
  voiceReset(false);
  if(text)voiceInsert(key,text,sel);
  else toast('没听清，按住再说一遍');
  return;
 }
 if(e.state==='cancelled'){
  voiceReset(false);
  // Something came up over the app while it listened: often the engine's own first-use consent page.
  if(e.interrupted)toast('刚才弹出了别的界面，语音停了。处理完再按住说一遍');
  return;
 }
 if(e.state==='error'){
  const key=VOICE.key;
  voiceReset(false);
  if(e.code==='unusable'){voiceHelpSheet(key,e.info);return;}
  toast(e.message||'语音识别失败');
 }
}

// Called by pocketBack(): cancels active inline recording before leaving the chat.
function voiceBack(){
 if(!VOICE.active||VOICE.phase==='dialog')return false;
 voiceCancel(false);
 return true;
}

// Cancel inline recording if the chat switches away (never interrupts a system dialog).
function voiceSyncChat(key){
 if(VOICE.active&&VOICE.phase!=='dialog'&&VOICE.key&&VOICE.key!==key)voiceCancel(true);
}

// Window-level pointer tracking: works both with setPointerCapture (events bubble from button)
// and without it (older WebViews / synthetic tests), firing exactly once per event.
window.addEventListener('pointermove',e=>{
 if(!VOICE.active||VOICE.keyboard||e.pointerId!==VOICE.pointerId)return;
 voiceMove(e.clientY);
});
window.addEventListener('pointerup',e=>{
 if(!VOICE.active||VOICE.keyboard||e.pointerId!==VOICE.pointerId)return;
 try{if(VOICE.btn?.hasPointerCapture?.(e.pointerId))VOICE.btn.releasePointerCapture(e.pointerId);}catch(_){}
 voiceRelease();
});
window.addEventListener('pointercancel',e=>{
 if(!VOICE.active||VOICE.keyboard||e.pointerId!==VOICE.pointerId)return;
 if(VOICE.phase==='dialog'||VOICE.awaitingPerm)return;
 voiceCancel(true);
});
window.addEventListener('resize',()=>{if(VOICE.hud)voicePositionHud();});
