// ch approvals and permissions inside the chat: the card above the composer (this session's own
// request in full, 700 ms, second step for rules), other sessions' requests in a sheet, the
// 「ch 权限」 sheet scoped to one session, and the list's badge and banner that lead there.
// Offline: native SSH and the bridge are strict fakes; nothing leaves the page.
const {chromium}=require('playwright');
const path=require('node:path'),assert=require('node:assert/strict');

(async()=>{
const root=path.resolve(__dirname,'..');
const html=require('./ui_bundle.cjs')(root);
const browser=await chromium.launch({headless:true,...(process.env.CHROME_BIN?{executablePath:process.env.CHROME_BIN}:{})});
const page=await browser.newPage({viewport:{width:390,height:844},deviceScaleFactor:2});
const errors=[];page.on('pageerror',e=>{errors.push(e.message);console.error('PAGE ERROR',e.message);});
await page.addInitScript(()=>{
 const now=()=>Math.floor(Date.now()/1000),MINE='33333333-3333-4333-8333-333333333333',OTHER='44444444-4444-4444-8444-444444444444';
 const D={id:'A',name:'工作站',user:'u',host:'box.invalid',port:22,remember:true};
 const uid=n=>String(n).repeat(8)+'-'+String(n).repeat(4)+'-4'+String(n).repeat(3)+'-8'+String(n).repeat(3)+'-'+String(n).repeat(12);
 const agent=(pane,extra)=>({pane_id:pane,identity:'id-'+pane,terminal_id:'t'+pane,agent:'claude',agent_status:'idle',cwd:'/home/u/project',
   terminal_title:'改登录页 '+pane,history_ref:{status:'pending'},...extra});
 window.fx={MINE,OTHER,uid,calls:[],fail:null,oldCh:false,approvals:[],modes:[],paused:false,
  agents:[agent('w1:p1',{ch_session:MINE}),agent('w1:p2',{ch_session:OTHER}),agent('w1:p3',{})],
  item:(n,extra={})=>({id:uid(n),session:MINE,expires_at:now()+90,queued_ms:n,account:'local',project:'/home/u/project',project_name:'project',
   asks:'读 /tmp/x '+n,text:'命令： cat /etc/hosts\n第 '+n+' 条',truncated:false,ports:[],standing:null,bridge_state:'open',approvable:true,approve_reason:null,...extra}),
  summary:()=>({available:true,paused:'running',count:fx.approvals.length,first:fx.approvals[0]?.id||null,expires_at:fx.approvals[0]?.expires_at||null,server:false,
   waiting:fx.approvals.map(x=>({id:x.id,session:x.session}))}),
  rules:[{id:uid(9),kind:'port',port:4444,session:MINE,project:'/home/u/project',account:'local'},{id:uid(8),kind:'port',port:7777,session:OTHER,project:'/home/u/other',account:'local'}],
  ports:[{id:'e1',session:MINE,project:'/home/u/project',account:'local',ports:[{id:'p1',port:3333,expires_at_ms:Date.now()+600000,origin:'console'}]},
   {id:'e2',session:OTHER,project:'/home/u/other',account:'local',ports:[{id:'p2',port:5555,expires_at_ms:Date.now()+600000,origin:'console'}]}],
  state:()=>({now:now(),session_modes:true,paused:fx.paused?'paused':'running',pending:fx.approvals,pending_total:fx.approvals.length,ports:{held_by_us:true,state:'open',sessions:fx.ports},
   standing:{rules:fx.rules,error:null,modes:fx.modes},guardian:{active:false},bridges:[],
   candidates:[{key:'b'.repeat(32),session:OTHER,project:'/home/u/other',account:'local'},{key:'a'.repeat(32),session:MINE,project:'/home/u/project',account:'local'}]})};
 window.PocketNative={request(id,op,raw){
  const a=raw?JSON.parse(raw):{};let data={};
  try{
   if(op==='devices')data={devices:[D],version:'test',connected:D,connections:[D]};
   else if(op==='remote'){fx.calls.push(a);
    if(a.op==='sessions')data={herdr:true,sessions:[{name:'default',running:true}],ch:fx.summary()};
    else if(a.op==='agents'||a.op==='status')data={agents:fx.agents,ch:fx.summary()};
    else if(a.op==='chApprovals')data={available:true,paused:'running',approvals:fx.approvals,count:fx.approvals.length,truncated:false,modes:[],server:false};
    else if(a.op==='chConsole'){
     if(fx.oldCh)throw Error('电脑上的 ch 还没有手机控制台，更新 ch 后再试');
     if(fx.fail){const error=fx.fail;fx.fail=null;data={v:1,id:a.request_id,ok:false,error};}
     else{if(a.approval_id)fx.approvals=fx.approvals.filter(x=>x.id!==a.approval_id);
      if(a.action==='ports_open')fx.ports[0].ports.push({id:'p9',port:a.ports[0],expires_at_ms:Date.now()+900000,origin:'console'});
      if(a.action==='mode_add')fx.modes.push({session:a.ch_session,kind:a.kind,active:true,id:uid(4),project:'/home/u/project',expires_at_ms:a.minutes?Date.now()+60000*a.minutes:null});
      if(a.action==='mode_remove')fx.modes=fx.modes.filter(x=>x.id!==a.id);
      if(a.action==='standing_remove')fx.rules=fx.rules.filter(x=>x.id!==a.id);
      data={v:1,id:a.request_id,ok:true,result:a.action==='list'?fx.state():{decision:a.decision||'allow',won:true,approval_id:a.approval_id,state:fx.state()}};}}
    else if(a.op==='history')data={messages:[],has_more:false,before:0};
    else if(a.op==='read')data={text:'$ '};
    else if(a.op==='glance')data={previews:{}};
    else if(a.op==='catalog')data={records:[],total:0,next:null};
    else if(a.op==='native')data={sessions:[]};
    else if(a.op==='tmux')data={available:false,panes:[]};
    else if(a.op==='hidden')data={ids:[]};
    else if(['prompt','key','answer','create','closePane'].includes(a.op))throw Error('no input may reach an agent in this test: '+a.op);
   }
   else if(op==='cacheGet')data={value:null};
   else if(op==='settings')data={theme:'system',dark:false,textZoom:100,alerts:true,notifications:true,keepAlive:false,version:'test',versionCode:1,update:null};
  }catch(e){setTimeout(()=>nativeResult(id,{ok:false,error:e.message}),5);return;}
  setTimeout(()=>nativeResult(id,{ok:true,data}),5);
 }};
});
await page.goto(require('./ui_bundle.cjs').url(html));
const calls=(op,action)=>page.evaluate(([o,a])=>fx.calls.filter(c=>c.op===o&&(!a||c.action===a)),[op,action]);
const queue=async items=>{await page.evaluate(list=>{fx.approvals=list.map(([n,x])=>fx.item(n,x.other?{...x,session:fx.OTHER,project_name:'other'}:x));return refreshStatus();},items);await page.waitForTimeout(60);};
const card=page.locator('#ch-chat .ch-ask'),b=(where,name)=>where.getByRole('button',{name,exact:true});
const open=i=>page.evaluate(i=>openAgent(S.agents[i]),i);
await page.waitForTimeout(300);await page.evaluate(()=>setTab('live'));await page.locator('.agent-row').first().waitFor();

// The list says which conversation waits; the banner opens it when it is the only one.
await queue([[1,{}]]);
assert.equal(await page.locator('.ch-wait-tag').count(),1,'one row carries the badge');
await page.locator('.ch-banner').getByRole('button',{name:'查看',exact:true}).click();
await card.waitFor();
assert.equal(await page.evaluate(()=>S.chat?.agent?.pane_id),'w1:p1','the banner opened the chat of that session');
assert.equal((await calls('chConsole')).length,0,'showing a request never starts the console service');

// The whole command, the reading pause, then one decision for exactly this request.
assert.ok((await card.locator('.ch-text').innerText()).includes('cat /etc/hosts'));
assert.equal(await b(card,'批准').isEnabled(),false,'approve waits for the reading pause');
assert.equal(await b(card,'拒绝').isEnabled(),true);
assert.ok(await page.locator('#composer textarea').isVisible(),'the composer stays');
await page.waitForTimeout(760);
await queue([[1,{}],[2,{}]]);
assert.ok((await card.innerText()).includes('共 2 条'));
await b(card,'批准').click();
await page.waitForFunction(()=>document.querySelector('#ch-chat .ch-text')?.textContent.includes('第 2 条'));
let done=await calls('chConsole');
assert.deepEqual(done.map(c=>[c.action,c.decision,c.approval_id]),[['decide','allow',await page.evaluate(()=>fx.uid(1))]]);
assert.equal(await b(card,'批准').isEnabled(),false,'the next request starts its own pause: a double tap cannot approve it');
await page.waitForTimeout(450);// the toast has slid in
assert.equal(await page.evaluate(()=>{const t=document.getElementById('toast').getBoundingClientRect(),k=document.querySelector('#ch-chat').getBoundingClientRect();return t.bottom<=k.top||t.top>=k.bottom;}),true,'the toast does not cover the next request');
await b(card,'拒绝').click();await card.waitFor({state:'detached'});
done=await calls('chConsole');
assert.deepEqual([done.at(-1).decision,done.at(-1).approval_id],['deny',await page.evaluate(()=>fx.uid(2))]);

// Redrawing the chat (switching views) puts the text on screen again: the pause starts over.
await queue([[3,{}]]);await card.waitFor();await page.waitForTimeout(760);
await page.locator('.chat-tabs').getByRole('button',{name:'终端',exact:true}).click();
assert.ok(await card.isVisible(),'the card is there in every view');
assert.equal(await b(card,'批准').isEnabled(),false);
await page.locator('.chat-tabs').getByRole('button',{name:'对话',exact:true}).click();

// A failure stays on the card and nothing is sent twice.
await page.evaluate(()=>{fx.fail='结果未知：控制台没有回答';});await page.waitForTimeout(760);
const before=(await calls('chConsole')).length;await b(card,'批准').click();
await card.getByText('结果未知：控制台没有回答',{exact:true}).waitFor();await page.waitForTimeout(300);
assert.equal((await calls('chConsole','decide')).length+(await calls('chConsole','decide_and_open')).length+(await calls('chConsole','decide_standing')).length,before+1);

// Ports: 15 minutes for this session. Not approvable: the button never opens, the reason is shown.
await queue([[4,{ports:[8080]}]]);await page.waitForTimeout(760);
await b(card,'放行端口 15 分钟').click();await card.waitFor({state:'detached'});
assert.equal((await calls('chConsole','decide_and_open')).length,1);
await queue([[5,{approvable:false,approve_reason:'这个桥已暂停或关闭，不能批准'}]]);await page.waitForTimeout(800);
assert.equal(await b(card,'批准').isEnabled(),false,'a refused request cannot be approved after the pause either');
assert.ok((await card.innerText()).includes('这个桥已暂停或关闭'));

// Full access still takes the second step.
await queue([[6,{standing:{full:true},asks:'完全访问'}]]);await page.waitForTimeout(760);
await b(card,'批准完全访问').click();
const sheet=page.locator('.sheet');await sheet.getByText('完全访问会撤掉这个会话的沙箱',{exact:false}).waitFor();
assert.equal((await calls('chConsole','decide_standing')).length,0);
await page.waitForTimeout(780);await b(sheet,'确认开启完全访问').click();await card.waitFor({state:'detached'});
assert.equal((await calls('chConsole','decide_standing')).length,1);

// Typing: a request arrives as one line and does not take the keyboard; opening it starts the pause.
await page.locator('#composer textarea').click();await page.keyboard.type('写到一半');
await queue([[7,{}]]);await card.waitFor();
assert.equal(await card.locator('.ch-text').count(),0,'folded while writing');
assert.equal(await page.evaluate(()=>document.activeElement?.tagName),'TEXTAREA');
await card.locator('.ch-ask-head').click();
assert.equal(await b(card,'批准').isEnabled(),false);
await page.waitForTimeout(760);assert.equal(await b(card,'批准').isEnabled(),true);
assert.equal(await page.locator('#composer textarea').inputValue(),'写到一半','the draft is kept');
await card.locator('.ch-ask-head').click();assert.equal(await card.locator('.ch-actions').count(),0,'folded again');

// Another session's request is one line; its sheet decides it without leaving the chat.
await queue([[1,{other:true,id:'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'}]]);
assert.equal(await card.count(),0,'another session is never shown as this chat');
await page.locator('.ch-others').click();await sheet.locator('.ch-row').click();
assert.equal(await b(sheet,'批准').isEnabled(),false);await page.waitForTimeout(760);
await b(sheet,'批准').click();await sheet.getByText('都处理完了',{exact:false}).waitFor();
assert.equal(await page.evaluate(()=>!!S.chat),true);await page.evaluate(()=>closeSheet());

// A long command scrolls inside the card; the buttons stay in view on a small phone, light and dark.
await page.setViewportSize({width:320,height:640});
await page.evaluate(()=>document.activeElement?.blur?.());
await queue([[2,{id:'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb',ports:[8080,8081],text:Array.from({length:80},(_,i)=>'第 '+i+' 行 very-long-token-'+'x'.repeat(60)).join('\n')}]]);
await card.locator('.ch-text').waitFor();
for(const theme of ['light','dark']){await page.evaluate(t=>{document.documentElement.dataset.theme=t;},theme);
 const m=await page.evaluate(()=>{const r=n=>document.querySelector(n).getBoundingClientRect(),c=r('#ch-chat .ch-ask'),a=r('#ch-chat .ch-actions'),k=r('#composer');
  return {wide:document.documentElement.scrollWidth>innerWidth,actions:a.bottom<=c.bottom+1&&a.top>=c.top,composer:k.bottom<=innerHeight+1&&k.top>=c.bottom-1,
   text:document.querySelector('#ch-chat .ch-text').clientHeight,body:r('.chat-body-wrap').height};});
 assert.ok(!m.wide&&m.actions&&m.composer&&m.text>=60&&m.body>=60,theme+' 320 px: '+JSON.stringify(m));}
if(process.env.SHOT)await page.screenshot({path:process.env.SHOT+'-320.png'});
await page.setViewportSize({width:390,height:844});await page.evaluate(()=>{document.documentElement.dataset.theme='light';});
if(process.env.SHOT)await page.screenshot({path:process.env.SHOT+'-card.png'});
await queue([]);

// 「ch 权限」 from the footer: this session only, open a port, delete a rule, back in the same sheet.
await b(page.locator('#foot-rail'),'ch 权限：端口、常开规则和会话模式').click();
await sheet.locator('.ch-port').first().waitFor();
let text=await sheet.innerText();
assert.ok(text.includes('3333')&&text.includes('4444')&&!text.includes('5555')&&!text.includes('7777'),'only this session: '+text);
assert.equal(await b(sheet,'全部关闭临时端口').count(),0,'nothing here acts on other sessions');
if(process.env.SHOT)await page.screenshot({path:process.env.SHOT+'-perm.png'});
await page.setViewportSize({width:320,height:640});
assert.equal(await sheet.evaluate(s=>s.scrollWidth>s.clientWidth+1),false);
await b(sheet,'开启完全访问').click();
assert.equal(await b(sheet,'确认开启完全访问').isEnabled(),false);
assert.equal(await b(sheet,'15 分钟').getAttribute('aria-pressed'),'true');
assert.ok(!(await sheet.innerText()).includes('/other'));
await b(sheet,'不限时').click();
assert.equal(await b(sheet,'确认开启完全访问').isEnabled(),false);
await b(sheet,'取消').click();
assert.equal((await calls('chConsole','mode_add')).length,0);
for(const [kind,name,minutes] of [['full','完全访问',60],['workspace','工作区 Git',0],['guardian','看护模式',0]]){
 await b(sheet,'开启'+name).click();
 if(minutes)await b(sheet,'1 小时').click();
 await b(sheet,'确认开启'+name).click();
 await b(sheet,'关闭'+name).waitFor();
 const add=(await calls('chConsole','mode_add')).at(-1);
 assert.deepEqual([add.ch_session,add.candidate,add.kind,add.minutes,add.confirmed],[await page.evaluate(()=>fx.MINE),'a'.repeat(32),kind,minutes,true]);
 if(kind==='full'){
   await page.evaluate(()=>{fx.paused=true;return chPermLoad();});
   assert.equal(await b(sheet,'开启工作区 Git').isEnabled(),false);
 }
 await b(sheet,'关闭'+name).click();await b(sheet,'确认关闭'+name).click();
 await b(sheet,'开启'+name).waitFor();
 const remove=(await calls('chConsole','mode_remove')).at(-1);
 assert.deepEqual([remove.ch_session,remove.kind,remove.id,remove.confirmed],[add.ch_session,kind,await page.evaluate(()=>fx.uid(4)),true]);
 if(kind==='full')await page.evaluate(()=>{fx.paused=false;return chPermLoad();});
}
await b(sheet,'开启完全访问').click();
await page.evaluate(()=>{fx.fail='结果未知';});
await b(sheet,'确认开启完全访问').click();await b(sheet,'开启完全访问').waitFor();
assert.equal((await calls('chConsole','mode_add')).length,4,'no retry after an unknown result');
await page.setViewportSize({width:390,height:844});
await b(sheet,'开放端口…').click();
assert.equal(await sheet.locator('.ch-pick-row').count(),1);
await sheet.locator('.ch-input').fill('9000');await page.waitForTimeout(760);await b(sheet,'开放').click();
await sheet.getByText('端口 9000',{exact:true}).waitFor();
assert.equal((await calls('chConsole','ports_open'))[0].candidate,'a'.repeat(32),'opened for this chat’s session');
await sheet.locator('.ch-rule-row').getByRole('button',{name:'删除',exact:true}).click();
await page.waitForFunction(()=>!document.querySelector('.sheet .ch-rule-row'));
assert.equal((await calls('chConsole','standing_remove')).length,1);
await page.evaluate(()=>{fx.oldCh=true;closeSheet();chatMenu();});
await sheet.locator('.menu-item',{hasText:'ch 权限'}).click();
await sheet.getByText('现在只能查看',{exact:false}).waitFor();
assert.equal(await b(sheet,'开放端口…').count(),0,'an old ch is read-only');
await page.evaluate(()=>{fx.oldCh=false;closeSheet();});

// A chat that is not ch has neither; a title that names a ch session wins over an older reading.
await open(2);await page.waitForTimeout(60);
assert.equal(await page.locator('#foot-rail .t-ch').count(),0);
await page.evaluate(()=>chatMenu());assert.equal(await sheet.locator('.menu-item',{hasText:'ch 权限'}).count(),0);await page.evaluate(()=>closeSheet());
assert.equal(await page.evaluate(()=>{const a={...S.agents[0],pane_id:'w9:p9',terminal_title:'x: ch --host box resume '+fx.OTHER};return chSessionOf(a)===fx.OTHER;}),true);

// Tablet: the card sits in the chat pane.
await page.setViewportSize({width:1100,height:800});await open(0);await queue([[3,{id:'cccccccc-cccc-4ccc-8ccc-cccccccccccc'}]]);await card.waitFor();
assert.equal(await page.evaluate(()=>document.querySelectorAll('#ch-chat').length),1);
if(process.env.SHOT)await page.screenshot({path:process.env.SHOT+'-tablet.png'});
// An expired request leaves by itself.
await page.evaluate(()=>{CHC.items[0].expires_at=Math.floor(Date.now()/1000)-1;});await card.waitFor({state:'detached',timeout:3000});

assert.deepEqual(errors,[]);
await browser.close();
console.log('PASS: ch in the chat — card, pause, failures, ports, full access, typing, other sessions, permissions, old ch, 320 px, dark, tablet');
})().catch(e=>{console.error(e);process.exit(1);});
