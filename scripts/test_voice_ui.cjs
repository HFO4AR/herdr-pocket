// Hold-to-speak voice input UI checks (offline). Covers hold & live partial results, slide-up
// cancel with hysteresis, brief-tap hint, smart text insertion (never auto-sent), dialog fallback,
// permission flow, keyboard accessibility, pocketBack cancellation, and narrow/dark layouts.
const {chromium}=require('playwright');
const path=require('node:path'),assert=require('node:assert/strict');
const root=path.resolve(__dirname,'..');

(async()=>{
const html=require('./ui_bundle.cjs')(root);
const browser=await chromium.launch({headless:true,...(process.env.CHROME_BIN?{executablePath:process.env.CHROME_BIN}:{})});
const errors=[];

const ctx=await browser.newContext({viewport:{width:390,height:844},deviceScaleFactor:2,hasTouch:true});
const page=await ctx.newPage();
page.on('pageerror',e=>{errors.push(e.message);console.error('PAGE ERROR',e.message);});
await page.addInitScript(()=>{
 window.vx={calls:[],mode:'inline',failStart:null};
 window.PocketNative={
  haptic(k){(window.haptics=window.haptics||[]).push(k);},
  request(id,op,raw){
   const args=JSON.parse(raw);
   vx.calls.push({op,args});
   const ok=data=>setTimeout(()=>nativeResult(id,{ok:true,data}),10);
   const fail=(error,code)=>setTimeout(()=>nativeResult(id,{ok:false,error,code}),10);
   if(['devices','demo','disconnect','protect','watchState','settings','cacheGet','cachePut'].includes(op)){
    return ok(op==='devices'?{devices:[]}:{});
   }
   if(op==='voiceStart'){
    if(vx.failStart){const e=vx.failStart;vx.failStart=null;return fail(e.message,e.code);}
    return ok({mode:vx.mode,id:args.id});
   }
   if(op==='voiceStop'||op==='voiceCancel'||op==='openAppSettings'||op==='voiceEngineSettings'||op==='showKeyboard')return ok({});
   throw Error('Forbidden native call in voice UI test: '+op);
  }
 };
});
await page.goto(require('./ui_bundle.cjs').url(html));

// Enter demo mode and open an idle chat.
await page.getByRole('button',{name:'体验聊天演示',exact:true}).click();
await page.locator('.agent-row',{hasText:'把移动端做成真正的聊天工具'}).click();
const mic=page.getByRole('button',{name:'按住语音输入',exact:true});
const input=page.getByRole('textbox',{name:'消息输入框'});
const send=page.getByRole('button',{name:'发送消息',exact:true});
await mic.waitFor();

// Helper to dispatch pointer events on mic / window cleanly.
const pDown=async(y=780,id=1)=>page.evaluate(({y,id})=>{
 const b=document.querySelector('#composer .voice-btn');
 b.dispatchEvent(new PointerEvent('pointerdown',{bubbles:true,cancelable:true,pointerId:id,clientX:310,clientY:y,button:0}));
},{y,id});
const pMove=async(y,id=1)=>page.evaluate(({y,id})=>{
 window.dispatchEvent(new PointerEvent('pointermove',{bubbles:true,cancelable:true,pointerId:id,clientX:310,clientY:y}));
},{y,id});
const pUp=async(y=780,id=1)=>page.evaluate(({y,id})=>{
 window.dispatchEvent(new PointerEvent('pointerup',{bubbles:true,cancelable:true,pointerId:id,clientX:310,clientY:y}));
},{y,id});

// 1. Touch target & layout check (no overflow).
const overflow=()=>page.evaluate(()=>document.documentElement.scrollWidth-document.documentElement.clientWidth);
assert.equal(await overflow(),0,'no overflow with voice button on 390px');
const micHit=await mic.evaluate(n=>{
 const r=n.getBoundingClientRect(),x=r.left+r.width/2;
 const top=document.elementFromPoint(x,r.top-2),bottom=document.elementFromPoint(x,r.bottom+2);
 return {w:r.width,h:r.height,top:top===n||n.contains(top),bottom:bottom===n||n.contains(bottom)};
});
assert.ok(micHit.h>=40&&micHit.top&&micHit.bottom,'mic button keeps >= 44px vertical touch target: '+JSON.stringify(micHit));

// 2. Brief tap shows hold hint, cancels native recognizer, leaves draft empty.
await pDown(780,1);
await page.waitForTimeout(30);
await pUp(780,1);
await page.getByText('按住麦克风说话，松开转文字（上滑取消）',{exact:true}).waitFor();
await page.waitForFunction(()=>vx.calls.some(c=>c.op==='voiceCancel'));
assert.equal(await input.inputValue(),'');
assert.equal(await page.locator('#voice-hud').count(),0);
console.log('PASS: brief tap hints hold gesture and cancels cleanly');

// 3. Hold -> partial live transcription -> release -> final result inserted into draft (never auto-sent).
await pDown(780,2);
await page.locator('#voice-hud').waitFor();
await page.waitForFunction(()=>VOICE.phase==='listening');
const sid1=await page.evaluate(()=>VOICE.id);
await page.evaluate(id=>{
 nativeEvent({type:'voice',id,state:'ready'});
 nativeEvent({type:'voice',id,state:'level',level:75});
 nativeEvent({type:'voice',id,state:'partial',text:'帮我看一下登录页'});
},sid1);
await page.locator('#voice-hud .voice-live').getByText('帮我看一下登录页',{exact:true}).waitFor();
await page.waitForTimeout(280);
await pUp(780,2);
await page.locator('#voice-hud .voice-status').getByText('正在转写…',{exact:true}).waitFor();
await page.waitForFunction(id=>vx.calls.some(c=>c.op==='voiceStop'&&c.args.id===id),sid1);
await page.evaluate(id=>nativeEvent({type:'voice',id,state:'result',text:'帮我看一下登录页的报错'}),sid1);
await page.waitForFunction(()=>!document.getElementById('voice-hud'));
assert.equal(await input.inputValue(),'帮我看一下登录页的报错');
assert.equal(await send.isDisabled(),false,'send button enabled after voice fills draft');
assert.equal(await page.evaluate(()=>S.outbox.length),0,'voice input must never auto-send');
console.log('PASS: hold-to-speak streams partial text and fills draft on release');

// 4. Slide up to cancel (with hysteresis back down and back up) leaves draft untouched.
await pDown(780,3);
await page.locator('#voice-hud').waitFor();
await page.waitForFunction(()=>VOICE.phase==='listening');
const sid2=await page.evaluate(()=>VOICE.id);
await page.evaluate(id=>nativeEvent({type:'voice',id,state:'partial',text:'这段不要'}),sid2);
await pMove(710,3);// dy = 70 >= 56 -> cancelling
await page.locator('#voice-hud.cancelling').waitFor();
await page.locator('#voice-hud .voice-status').getByText('松开取消',{exact:true}).waitFor();
await pMove(750,3);// dy = 30 < 40 -> back to listening
await page.waitForFunction(()=>!document.querySelector('#voice-hud.cancelling'));
await pMove(700,3);// dy = 80 >= 56 -> cancelling again
await page.locator('#voice-hud.cancelling').waitFor();
await pUp(700,3);
await page.waitForFunction(()=>!document.getElementById('voice-hud'));
await page.waitForFunction(id=>vx.calls.some(c=>c.op==='voiceCancel'&&c.args.id===id),sid2);
await page.getByText('已取消语音输入',{exact:true}).waitFor();
assert.equal(await input.inputValue(),'帮我看一下登录页的报错','draft unchanged after cancel');
console.log('PASS: slide-up cancel with hysteresis discards voice cleanly');

// 5. Smart text merging: Chinese, English spacing, and mid-cursor splice.
const merges=await page.evaluate(()=>({
 zh:voiceMergeText('帮我看一下','报错',null),
 en:voiceMergeText('fix login','bug',null),
 mid:voiceMergeText('请修复bug问题','严重',{start:3,end:3}),
 midEn:voiceMergeText('fix bug','auth',{start:4,end:4}),
}));
assert.deepEqual(merges.zh,{text:'帮我看一下报错',cursor:7});
assert.deepEqual(merges.en,{text:'fix login bug',cursor:13});
assert.deepEqual(merges.mid,{text:'请修复严重bug问题',cursor:5});
assert.deepEqual(merges.midEn,{text:'fix auth bug',cursor:8});
console.log('PASS: smart text merge handles Chinese, English spacing, and cursor splice');

// 6. System dialog fallback mode (no inline SpeechRecognizer).
await input.fill('');
await page.evaluate(()=>{vx.mode='dialog';});
await pDown(780,4);
await page.waitForFunction(()=>VOICE.phase==='dialog');
const sid3=await page.evaluate(()=>VOICE.id);
assert.equal(await page.locator('#voice-hud').count(),0,'dialog mode hides inline HUD');
// Touch release / pointercancel while system dialog is open must not cancel dialog session.
await pUp(780,4);
await page.evaluate(id=>nativeEvent({type:'voice',id,state:'result',text:'系统弹窗识别结果'}),sid3);
assert.equal(await input.inputValue(),'系统弹窗识别结果');
console.log('PASS: RecognizerIntent dialog fallback inserts result into draft');

// 7. Permission flow: granted toast and permanent denial opens settings sheet.
await page.evaluate(()=>{vx.mode='permission';});
await pDown(780,5);
await page.waitForFunction(()=>!VOICE.active&&!!VOICE.awaitingPerm);
const pid1=await page.evaluate(()=>VOICE.awaitingPerm);
await page.evaluate(id=>nativeEvent({type:'voice',id,state:'permission_granted'}),pid1);
await page.getByText('麦克风权限已开启，按住麦克风说话',{exact:true}).waitFor();

await pDown(780,6);
await page.waitForFunction(()=>!VOICE.active&&!!VOICE.awaitingPerm);
const pid2=await page.evaluate(()=>VOICE.awaitingPerm);
await page.evaluate(id=>nativeEvent({type:'voice',id,state:'permission_denied',permanent:true}),pid2);
await page.getByRole('dialog',{name:'需要麦克风权限',exact:true}).waitFor();
await page.getByRole('button',{name:'去设置',exact:true}).click();
await page.waitForFunction(()=>vx.calls.some(c=>c.op==='openAppSettings'));
console.log('PASS: permission granted toast and permanent denial settings sheet');

// 8. No engine works: a sheet says what was tried and why, opens that engine's own settings (Xiaomi:
// the vendor engine lacks the microphone, not this app), and offers the keyboard's voice key.
await page.evaluate(()=>{vx.mode='inline';vx.failStart={code:'voice_unavailable',message:'这台手机上没有能用的系统语音识别'};});
await pDown(780,7);
const help=page.getByRole('dialog',{name:'这台手机的语音识别用不了',exact:true});await help.waitFor();
assert.ok((await help.innerText()).includes('一个也没有找到'));
assert.equal(await page.evaluate(()=>VOICE.active),false);
await page.evaluate(()=>closeSheet());await pUp(780,7);
await pDown(780,8);await page.waitForFunction(()=>VOICE.phase==='listening');
await page.evaluate(()=>nativeEvent({type:'voice',id:VOICE.id,state:'error',code:'unusable',message:'x',info:{tried:[
 {name:'系统语音引擎',package:'com.vendor.speech',error:9,reason:'它自己没有麦克风权限'},{name:'Google',package:'com.google.app',error:2,reason:'连不上它的服务器'}]}}));
await help.waitFor();
let said=await help.innerText();
assert.ok(said.includes('系统语音引擎')&&said.includes('它自己没有麦克风权限')&&said.includes('连不上它的服务器')&&said.includes('不是 Herdr Pocket'),said);
await help.getByRole('button',{name:'去开权限',exact:true}).click();
await page.waitForFunction(()=>vx.calls.some(c=>c.op==='voiceEngineSettings'&&c.args.package==='com.vendor.speech'));
await help.getByRole('button',{name:'用键盘的语音',exact:true}).click();
await page.waitForFunction(()=>vx.calls.some(c=>c.op==='showKeyboard'));
assert.equal(await page.evaluate(()=>document.activeElement?.tagName),'TEXTAREA','the draft has the cursor for the keyboard voice key');
await pUp(780,8);
console.log('PASS: no usable engine explains what was tried, opens its settings, offers the keyboard');

// 8b. An engine that failed mid-way is replaced: say so, keep the chat; a consent page over the app
// ends the session with a hint instead of silence.
await pDown(780,9);await page.waitForFunction(()=>VOICE.phase==='listening');
await page.evaluate(()=>nativeEvent({type:'voice',id:VOICE.id,state:'error',code:'engine_switched',message:'「甲」用不了，已换另一个语音引擎，按住再说一遍'}));
await page.getByText('已换另一个语音引擎',{exact:false}).waitFor();await pUp(780,9);
await pDown(780,10);await page.waitForFunction(()=>VOICE.phase==='listening');
await page.evaluate(()=>nativeEvent({type:'voice',id:VOICE.id,state:'cancelled',interrupted:true}));
await page.getByText('刚才弹出了别的界面',{exact:false}).waitFor();await pUp(780,10);
assert.equal(await page.evaluate(()=>VOICE.active),false);
console.log('PASS: engine switch and interruption are explained');

// 9. Keyboard accessibility (Space toggle) and pocketBack cancels recording without leaving chat.
await mic.focus();
await page.keyboard.press('Space');
await page.locator('#voice-hud.keyboard').waitFor();
await page.waitForFunction(()=>VOICE.phase==='listening');
await page.evaluate(()=>window.pocketBack());
await page.waitForFunction(()=>!document.getElementById('voice-hud'));
assert.ok(await page.evaluate(()=>!!S.chat),'pocketBack cancelled voice without leaving chat');
console.log('PASS: keyboard toggle and pocketBack cancellation');

// 10. Narrow 320px dark mode check (no overflow).
await page.setViewportSize({width:320,height:640});
await page.evaluate(()=>{document.documentElement.dataset.theme='dark';});
assert.equal(await overflow(),0,'no overflow on 320px dark viewport');
await ctx.close();

assert.deepEqual(errors,[]);
console.log('PASS: all voice input UI checks passed');
await browser.close();
})().catch(e=>{console.error(e);process.exit(1);});
