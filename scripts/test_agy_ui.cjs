// Antigravity CLI (agy) UI support: first-class avatar & title, chat transcript with edit_file diff
// and run_command, mode bar + Shift+Tab switching, slash commands, ask_question menu, /exit close,
// history filter + resume (`agy --conversation`), and 新建 sheet. Offline fake native bridge.
const {chromium}=require('playwright');
const {execFileSync}=require('node:child_process');
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
const root=path.resolve(__dirname,'..');
const RULE='─'.repeat(64);
const AGY_SCREENS={
 auto:['● 改好了。','',RULE,'> ',RULE,'? for shortcuts   auto · Gemini 4 Neon · high'].join('\n'),
 plan:['● 先整理方案。','',RULE,'> ',RULE,'? for shortcuts   plan · Gemini 4 Neon · high'].join('\n'),
};
const AGY_MODES=JSON.parse(execFileSync('python3',['-c',`
import importlib.util,json,sys
spec=importlib.util.spec_from_file_location('b',sys.argv[1]);b=importlib.util.module_from_spec(spec);spec.loader.exec_module(b)
print(json.dumps({k:b.screen_modes(v,'agy') for k,v in json.loads(sys.argv[2]).items()},ensure_ascii=False))`,
 path.join(root,'bridge/pocket_bridge.py'),JSON.stringify(AGY_SCREENS)],{encoding:'utf8'}));
assert.equal(AGY_MODES.auto.permission,'auto');
assert.equal(AGY_MODES.plan.permission,'plan');

(async()=>{
const html=require('./ui_bundle.cjs')(root);
const browser=await chromium.launch({headless:true,...(process.env.CHROME_BIN?{executablePath:process.env.CHROME_BIN}:{})});
const page=await browser.newPage({viewport:{width:390,height:844},deviceScaleFactor:2});
const errors=[];page.on('pageerror',e=>{errors.push(e.message);console.error('PAGE ERROR',e.message);});

await page.addInitScript(({screens,modes})=>{
 const now=Date.now()/1000,iso=s=>new Date((now-s)*1000).toISOString();
 const cid='11111111-2222-3333-4444-555555555555';
 const oldId='22222222-3333-4444-5555-666666666666';
 const rec={id:'a'.repeat(64),thread:cid,title:'适配 Antigravity CLI',provider:'agy',parent:null,cwd:'/work/pocket',modified:now-30};
 const oldRec={id:'b'.repeat(64),thread:oldId,title:'历史 Antigravity 对话',provider:'agy',parent:null,cwd:'/work/pocket',modified:now-3600};
 const agy={pane_id:'w1:p3',terminal_id:'term_agy',agent:'agy',agent_status:'idle',identity:'id-agy',
  cwd:'/work/pocket',foreground_cwd:'/work/pocket',terminal_title:'pocket: agy --dangerously-skip-permissions',
  terminal_title_stripped:'pocket: agy --dangerously-skip-permissions',workspace_id:'w1',tab_id:'w1:t1',
  history_ref:{status:'matched',source:'native-process',record_id:rec.id,thread:cid,record:rec}};
 const msgs=[
  {id:'0:0',kind:'user',text:'把配置改一下并跑测试',title:'',call_id:'',timestamp:iso(90)},
  {id:'1:0',kind:'tool',text:JSON.stringify({Path:'/work/pocket/app.js',Target:'const a=1;',Replacement:'const a=2;'}),title:'edit_file',call_id:'agy:2',timestamp:iso(80)},
  {id:'2:0',kind:'result',text:'Edited app.js',title:'执行结果',call_id:'agy:2',timestamp:iso(79)},
  {id:'3:0',kind:'tool',text:'npm test',title:'run_command',call_id:'agy:4',timestamp:iso(70)},
  {id:'4:0',kind:'result',text:'Command exited with code 0.\nPASS',title:'执行结果',call_id:'agy:4',timestamp:iso(65)},
  {id:'5:0',kind:'assistant',text:'已经改好并通过测试。',title:'',call_id:'',phase:'final_answer',timestamp:iso(60)},
 ];
 window.fx={modeKey:'auto',calls:[],keys:[],agents:[agy],rec,oldRec,msgs};
 const device={id:'fx',name:'测试电脑',user:'u',host:'fixture.invalid',port:22,remember:true};
 window.PocketNative={request(id,op,raw){const a=JSON.parse(raw);let data={};
  try{
  if(op==='devices')data={devices:[device],version:'test',connected:device};
  else if(op==='remote'){fx.calls.push({op:a.op,args:a});
   if(a.op==='sessions')data={sessions:[{name:'fx',running:true}]};
   else if(a.op==='agents')data=a.target?{follow:true,state:'same',agents:[agy],pane:null}:{agents:fx.agents};
   else if(a.op==='status')data={agents:fx.agents.map(({history_ref,...rest})=>rest)};
   else if(a.op==='read')data={text:screens[fx.modeKey],agent_status:agy.agent_status,modes:modes[fx.modeKey]};
   else if(a.op==='history')data={record:a.record_id===rec.id?rec:oldRec,messages:msgs,children:[],before:0,has_more:false};
   else if(a.op==='catalog')data={records:[rec,oldRec],total:2,next:null};
   else if(a.op==='glance')data={previews:{['fx/'+agy.identity]:{reply:{text:'已经改好并通过测试。',current:true},turn:{tools:2,files:1,failed:0},stamp:'s1',modified:now-30}}};
   else if(a.op==='key'){fx.keys.push(a.key);if(a.key==='shift+tab')fx.modeKey=fx.modeKey==='auto'?'plan':'auto';data={sent:true,receipt:a.id};}
   else if(a.op==='commands')data={provider:'agy',commands:[{name:'my-skill',kind:'skill',scope:'project'}]};
   else if(a.op==='closeInfo')data={pane_id:agy.pane_id,agent:'agy',agent_status:'idle',focused:false,workspace_label:'pocket',tab_label:'1',tab_panes:2,workspace_panes:2,exit_command:'/exit',ch:false,ch_session:null};
   else if(a.op==='createInfo')data={kinds:[{kind:'codex',found:true},{kind:'claude',found:true},{kind:'agy',found:true},{kind:'ch',found:false}],more:[],home:'/home/u',workspaces:[{workspace_id:'w1',label:'pocket',focused:true,dirs:[{path:'/work/pocket',agents:1,panes:1}]}],dirs:[{path:'/work/pocket',source:'pane',agents:1,workspace_id:'w1'}],ch_hosts:[]};
   else if(a.op==='hidden')data={ids:[]};
   else if(a.op==='account')data={ssh_user:'u',hostname:'fx'};
   else if(a.op==='tmux')data={available:false,panes:[]};
   else data={};}
  else if(['watchState','protect','setAlerts','settings','cachePut','dropImages','haptic'].includes(op))data={};
  else if(op==='cacheGet')data={value:null};
  else if(op==='inputInfo')data={physicalKeyboard:false};
  }catch(e){setTimeout(()=>nativeResult(id,{ok:false,error:e.message}),5);return;}
  setTimeout(()=>nativeResult(id,{ok:true,data}),5);}};
},{screens:AGY_SCREENS,modes:AGY_MODES});

await page.goto(require('./ui_bundle.cjs').url(html));
await page.evaluate(()=>{window.followInterval=()=>1e9;});

// 1. Live list: Antigravity avatar (first-class, not kind-other), real conversation title, glance preview.
const row=page.locator('.agent-row').filter({hasText:'适配 Antigravity CLI'}).first();
await row.waitFor();
assert.equal(await row.locator('.avatar').textContent(),'Ag');
assert.ok(!(await row.locator('.avatar').getAttribute('class')).includes('kind-other'),'agy gets its own first-class avatar');
await row.getByText('已经改好并通过测试。').waitFor();
console.log('PASS: Antigravity live row shows first-class avatar, conversation title, and glance preview');

// 2. Create sheet: Antigravity appears with 本机运行.
await page.getByRole('button',{name:'新建会话',exact:true}).click();
const newDialog=page.getByRole('dialog',{name:'新建会话'});
await newDialog.getByRole('radio',{name:'Antigravity',exact:true}).waitFor();
assert.match(await newDialog.getByRole('radio',{name:'Antigravity',exact:true}).textContent(),/本机运行/);
await page.keyboard.press('Escape');await page.evaluate(()=>closeSheet());
console.log('PASS: 新建 sheet offers Antigravity as a first-class local agent');

// 3. Open chat: opens on 对话 (not 终端), renders reply + edit_file work block + mode bar + Shift+Tab.
await row.click();
await page.getByText('已经改好并通过测试。').first().waitFor();
assert.equal(await page.getByRole('button',{name:'对话',exact:true}).getAttribute('aria-pressed'),'true','opens on 对话');
await page.locator('#mode-bar').waitFor();
await page.waitForFunction(()=>document.querySelector('#mode-bar .mode-chip')?.textContent==='自动模式');
await page.getByRole('button',{name:'切换模式（Shift+Tab）',exact:true}).click();
await page.waitForFunction(()=>document.querySelector('#mode-bar .mode-chip')?.textContent==='计划模式');
assert.deepEqual(await page.evaluate(()=>fx.keys),['shift+tab']);
console.log('PASS: Antigravity chat opens on 对话 with live mode bar and Shift+Tab switching');

// 4. Slash commands: "/" lists built-in agy commands + project skills.
const box=page.getByRole('textbox',{name:'消息输入框',exact:true});
await box.fill('/');
const pop=page.getByRole('listbox',{name:'可用命令'});
await pop.waitFor();
await pop.getByText('/antigravity-guide',{exact:true}).waitFor();
await pop.getByText('/my-skill',{exact:true}).waitFor();
await box.fill('');
console.log('PASS: Antigravity slash commands include built-ins and project skills');

// 5. Close sheet: offers 结束 Antigravity，保留终端 (/exit).
await page.getByRole('button',{name:'更多操作',exact:true}).click();
await page.getByRole('button',{name:/关闭会话/}).click();
const closeDlg=page.getByRole('dialog',{name:'关闭会话'});
await closeDlg.getByRole('radio',{name:'结束 Antigravity，保留终端',exact:true}).waitFor();
await page.keyboard.press('Escape');await page.evaluate(()=>closeSheet());
console.log('PASS: Close sheet offers graceful /exit for Antigravity');

// 6. History tab: Antigravity filter chip + resume command `agy --conversation`.
await page.getByRole('button',{name:'返回列表',exact:true}).click();
await page.getByRole('button',{name:'历史',exact:true}).click();
await page.getByRole('button',{name:/Antigravity/}).first().click();
await page.getByRole('button',{name:/历史 Antigravity 对话/}).click();
await page.getByRole('button',{name:'继续这个对话',exact:true}).click();
const pkDlg=page.getByRole('dialog',{name:'继续这个对话'});
await pkDlg.getByText(/agy --conversation 22222222/).waitFor();
console.log('PASS: History filter and resume sheet show agy --conversation');

assert.deepEqual(errors,[]);
await browser.close();
})();
