'use strict';
// Devices, first run and the connection lifecycle: device form, password prompt, SSH host-key
// trust, bridge install/update, connection banners and the reconnect pill, and several computers
// connected at the same time (switcher, per-computer views).
// Loaded before app.js: only declarations at top level (S and the helpers are defined later).
// Security: the fingerprint is pinned only by the native layer, only after an explicit tap on
// 「信任并连接」, and only if it is the exact key the last connect attempt saw. A changed key is
// always refused; forgetting it needs a second explicit confirmation and leads back here.

function obIcons(){if(paths.eye)return;Object.assign(paths,{
 eye:'M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7S2 12 2 12zM12 15a3 3 0 1 0 0-6 3 3 0 0 0 0 6',
 eyeOff:'M3 3l18 18M10.6 5.1A10 10 0 0 1 12 5c6.4 0 10 7 10 7a17 17 0 0 1-3.2 4M6.6 6.6A17 17 0 0 0 2 12s3.6 7 10 7a9.6 9.6 0 0 0 5.4-1.6M9.9 9.9a3 3 0 0 0 4.2 4.2',
 shield:'M12 3l8 3v6c0 5-3.5 8-8 9-4.5-1-8-4-8-9V6z',key:'M15 8a4 4 0 1 1-3.6 5.7L4 21H2v-3l1-1h2v-2h2l2.3-2.3A4 4 0 0 1 15 8zM16 7h.01',
 wifi:'M2 9a15 15 0 0 1 20 0M5.5 12.5a10 10 0 0 1 13 0M9 16a5 5 0 0 1 6 0M12 19.5h.01'});}

// ─── Small form helpers ─────────────────────────────────────────────────────
let obSeq=0;
// A labelled input with an inline error line. Keyboard hints: o.mode (inputmode), o.enter (enterkeyhint).
function obField(box,title,o={}){
 obIcons();const label=el('label','ob-label',title);const input=el('input','field');input.type=o.type||'text';input.value=o.value??'';
 input.placeholder=o.placeholder||'';input.autocomplete='off';input.setAttribute('aria-label',title);input.setAttribute('autocapitalize','none');input.spellcheck=false;
 if(o.mode)input.inputMode=o.mode;if(o.enter)input.enterKeyHint=o.enter;
 let wrap=input;
 if(o.type==='password'){wrap=el('div','pw-wrap');const t=ib('eye','显示密码',()=>{const show=input.type==='password';input.type=show?'text':'password';t.setAttribute('aria-label',show?'隐藏密码':'显示密码');t.title=t.getAttribute('aria-label');t.replaceChildren(icon(show?'eyeOff':'eye'));});t.classList.add('pw-toggle');wrap.append(input,t);}
 const err=el('p','field-error');err.id='ob-err-'+(++obSeq);input.setAttribute('aria-describedby',err.id);
 label.append(wrap);if(o.hint)label.append(el('span','field-hint',o.hint));label.append(err);
 input.addEventListener('input',()=>obError(input,''));input.errorNode=err;box.append(label);return input;}
function obError(input,msg){input.errorNode.textContent=msg||'';input.classList.toggle('invalid',!!msg);if(msg)input.setAttribute('aria-invalid','true');else input.removeAttribute('aria-invalid');}
// Kept for other modules: plain labelled input without inline errors.
function field(box,title,value='',type='text',placeholder=''){return obField(box,title,{value,type,placeholder});}

// Validation mirrors SecureProfiles.save, with a reason per field.
function obValidate(v){const e={};
 if(!v.host)e.host='填电脑的地址：域名或 IP';
 else if(/\s/.test(v.host))e.host='地址里不能有空格';
 else if(/:\/\/|\//.test(v.host))e.host='只填域名或 IP，不要带 ssh:// 或路径';
 else if(v.host.includes('@'))e.host='用户名填到下面的「SSH 用户名」里';
 else if(v.host.length>253)e.host='地址太长了';
 if(!/^\d{1,5}$/.test(v.port)||+v.port<1||+v.port>65535)e.port='1–65535';
 if(!v.user)e.user='填登录电脑用的用户名';else if(/[\s@]/.test(v.user)||v.user.length>128)e.user='用户名里不能有空格或 @';
 return e;}
// Accepts what people paste from a terminal: "user@host", "host:port", "ssh://user@host:port".
function obSplitAddress(raw){const m=String(raw).trim().match(/^(?:ssh:\/\/)?(?:([^@\s/]+)@)?([^@\s/:\[\]]+)(?::(\d{1,5}))?\/?$/);
 if(!m||(!m[1]&&!m[3]))return null;return {user:m[1]||'',host:m[2],port:m[3]||''};}

// ─── Devices page ───────────────────────────────────────────────────────────
// Every computer appears once. The one on screen leads, with what it is connected to (address, jump
// route, login, host name, bridge version) and its actions; the other connected computers follow
// (one tap switches), then the saved computers that are not connected, compact (two columns when wide).
function devicesPage(main){
 obIcons();rpc('protect').catch(error);
 const shown=S.device&&!S.demo?S.device.id:'';
 if(S.device){
  const others=S.demo?[]:linkDevices().filter(d=>d.id!==shown);
  main.append(obHead(S.demo?'演示':others.length?'已连接 · '+(others.length+1)+' 台':'已连接'));
  main.append(S.demo?demoCard():currentCard(S.devices.find(d=>d.id===shown)||S.device));
  if(others.length){const g=el('div','device-grid');others.forEach(d=>g.append(deviceCard(d)));main.append(g);}}
 if(!S.devices.length){main.append(firstRunGuide());return;}
 const rest=S.devices.filter(d=>S.demo||d.id!==shown&&!linkConnected(d.id));
 main.append(obHead(shown?'其他设备':'保存的设备',ib('plus','添加设备',()=>deviceForm())));
 const g=el('div','device-grid');rest.forEach(d=>g.append(deviceCard(d)));
 if(!rest.length){const add=btn('','device-add',()=>deviceForm(),'plus');add.append(el('span','','再添加一台电脑'));g.append(add);}
 main.append(g,keyRow());
 if(!S.demo)main.append(btn('体验聊天演示','secondary wide',startDemo));
 main.append(el('p','fine','设备资料、勾选保存的密码和登录密钥都用 Android Keystore 加密，只存在这台手机上。'));}
function obHead(label,action){const h=el('div','section-head');h.append(el('span','section-label',label));if(action)h.append(action);return h;}

function firstRunGuide(){
 const card=el('section','card ob-guide');const top=el('div','ob-guide-icon');top.append(icon('device'));
 card.append(top,el('h2','',S.demo?'连上你自己的电脑':'连上你的电脑'),el('p','muted','Herdr Pocket 通过 SSH 连到你的电脑，在手机上看 Agent 在做什么、回它的消息，也能直接用终端。'));
 const steps=el('ol','ob-steps');
 const step=(title,detail)=>{const li=el('li');const t=el('div');t.append(el('strong','',title),el('span','',detail));li.append(t);steps.append(li);return li;};
 step('电脑开着 SSH','能用用户名和密码登录；只允许密钥的话，选「密钥」登录。');
 step('装好 Python 3.9+','App 会在电脑上放一个小的桥接程序，靠 Python 运行。');
 // Herdr is not required any more: a tmux-only computer lists its tmux panes (tmux.js).
 step('装好 Herdr 或 tmux','Codex、Claude 和其他 Agent 用 Herdr；只用终端，或者 Claude / Codex 跑在 tmux 里，有 tmux 就够了。');
 const net=step('手机能访问到电脑','不知道填什么地址？看下面。');
 const more=el('details','ob-net');const sum=el('summary','','怎么填地址');more.append(sum);
 [['同一个 Wi-Fi','填电脑的局域网 IP，比如 192.168.1.20，端口 22。'],['不在一起：Tailscale','两边都登录 Tailscale，填 100. 开头的地址或 xxx.ts.net。'],['不在一起：frp 等转发','填服务器地址和映射出来的端口（不是 22）。']]
  .forEach(([k,v])=>{const r=el('div','ob-net-row');r.append(el('strong','',k),el('span','',v));more.append(r);});
 net.querySelector('div').append(more);
 card.append(steps,btn('添加第一台设备','primary wide',()=>deviceForm()));if(!S.demo)card.append(btn('体验聊天演示','secondary wide',startDemo));
 const wrap=el('div');wrap.append(card,el('p','fine center','设备资料和密码用 Android Keystore 加密，只存在这台手机上。'));return wrap;}

// At most one filled 连接设备 among the saved computers, on the one you most likely want (the one that
// just failed, else the last one used, else the first); the rest get a quieter outlined button. While a
// computer is on screen its card on top holds the filled button (回到会话), so no saved card is filled.
// Kept in this WebView's storage (falls back to memory when storage is unavailable).
let obLast='';
function obLastId(v){if(v===undefined){try{return localStorage.getItem('hp.dev.last')||obLast;}catch(_){return obLast;}}obLast=v;try{localStorage.setItem('hp.dev.last',v);}catch(_){}return v;}
function obFocusId(){
 // A computer on screen, or 核对指纹 waiting in the banner (its own filled button): no filled card.
 if(S.device&&!S.demo||S.connectFail?.code==='hostkey_new'&&S.connectError)return '';const ids=S.devices.map(d=>d.id);
 const f=S.connectFail?.device,last=obLastId();
 return ids.includes(f)?f:ids.includes(last)?last:ids[0]||'';}
function obAuthText(d){return d.auth==='key'?'用这台手机的密钥登录':d.remember?'密码已加密保存':'连接时输入密码';}
// "host" plus ":port" only when it is not 22, kept apart so the host reads (and is found) on its own.
// The jump route "a → b", wrapping only at the arrows on a narrow screen.
function obRoute(d){const n=el('span','dev-route');(d.jumps||[]).forEach((h,i)=>{if(i)n.append(document.createTextNode(' → '));n.append(el('span','dev-hop',h.host));});n.title='经 '+hopRoute(d)+' → '+d.host;return n;}
function obAddress(d){const n=el('span','dev-addr');n.append(el('span','',d.host));if(Number(d.port)!==22)n.append(el('span','dev-port',':'+d.port));return n;}

// A saved computer that is not on screen: connected in the background (switch / 断开), or not connected.
function deviceCard(d){
 const linked=!S.demo&&linkConnected(d.id);const card=el('section','card device-card'+(linked?' linked':''));
 const row=el('div','row');row.append(avatar('',linked?'ok':''));const text=el('div','grow');const title=el('div','card-title');title.append(el('span','truncate',d.name));
 if(linked)title.append(el('span','link-badge','已连接'));
 text.append(title,el('div','card-meta truncate',d.user+'@'+d.host+(Number(d.port)===22?'':':'+d.port)));row.append(text,ib('edit','编辑 '+d.name,()=>deviceForm(d)));card.append(row);
 const line=el('div','device-line');line.append(icon(d.auth==='key'?'key':'lock'),document.createTextNode(obAuthText(d)));card.append(line);
 if(d.jumps?.length)card.append(hopLine(d));
 // Connecting this one: its card says so once, in place of its buttons (no resume row, no page
 // banner on this page, see connectionBanner) and the progress line follows the native stages.
 if(S.loading&&S.connecting?.id===d.id||resumeBusy(d.id)){card.append(obConnecting(d));return card;}
 resumeLine(card,d);
 const actions=el('div','device-actions');
 const connect=btn(linked?'切换到这台':'连接设备',!linked&&d.id===obFocusId()?'primary':'secondary',()=>linked?switchDevice(d):connectDevice(d));connect.disabled=S.loading;
 actions.append(connect);
 if(linked)actions.append(btn('断开','link-btn device-unlink',()=>obUnlink(d)));
 actions.append(obDeleteBtn(d,linked));
 card.append(actions);return card;}

function obConnecting(d){
 const auto=resumeBusy(d.id),here=S.loading&&S.connecting?.id===d.id;
 const box=el('div','dev-connecting');box.setAttribute('role','status');box.setAttribute('aria-live','polite');
 const t=el('div','grow');t.append(el('strong','',auto?'正在自动连接…':'正在连接…'),el('span','',here?S.connectStage||'正在建立 SSH 连接并验证身份…':'上次连着，在后台连；连好可以切过去'));
 box.append(el('span','spinner'),t);return box;}
// Is a saved computer's own card on the 设备 page right now (devicesPage's "rest")?
function obCardShown(id){const shown=S.device&&!S.demo?S.device.id:'';return !!id&&S.devices.some(x=>x.id===id&&(S.demo||x.id!==shown&&!linkConnected(x.id)));}

// The computer on screen: what it is connected to, and everything that can be done with it.
function currentCard(d){
 const key=d.auth==='key',many=LINKS.ids.length>1,[net,state]=obNetState();
 const card=el('section','card device-card account-card current');
 const top=el('div','row');top.append(avatar('',net));const t=el('div','grow');const title=el('div','card-title');title.append(el('span','truncate',d.name));
 if(many)title.append(el('span','link-badge on','正在看'));
 t.append(title,el('div','card-meta dev-state '+net,state));top.append(t,ib('edit','编辑 '+d.name,()=>deviceForm(d)));card.append(top);
 const facts=el('div','dev-facts');const a=S.account;
 const fact=(k,v,extra)=>{const n=el('div','setting-row dev-fact');n.append(el('span','',k));const val=typeof v==='string'?el('span','dev-value',v):v;val.classList.add('dev-value');n.append(val);if(extra)n.append(extra);facts.append(n);};
 fact('主机地址',obAddress(d));
 if(d.jumps?.length)fact('跳板机',obRoute(d));
 fact('SSH 用户',a?.ssh_user||d.user);
 fact('电脑主机名',a?.hostname||'读取中…');
 fact('登录方式',key?'这台手机的密钥':d.remember?'密码 · 已加密保存':'密码 · 连接时输入');
 // 文件 (sftp.js): upload / download over this same SSH connection.
 if(typeof filesOpen==='function'){const go=btn('打开','link-btn dev-action',()=>filesOpen({device:d}));go.setAttribute('aria-label','打开文件：上传、下载');fact('文件','上传、下载',go);}
 // The bridge the app runs is the file named after the SHA-256 of the copy bundled with it, and a
 // connect only finishes once that file answers `hello` (MainActivity.connect: else the install /
 // 更新桥接程序 sheet comes first). So a version here is the matching one and there is nothing to
 // update: reinstalling stays one tap away under 「…」. Only a bridge that stopped answering gets a
 // visible button.
 if(!a)fact('桥接程序','读取中…');
 else if(a.bridge){const v=el('span','dev-bridge');v.append(el('span','',a.bridge),el('span','dev-match','配套'));
  const more=ib('more','桥接程序选项',()=>obBridgeMenu(a.bridge));more.classList.add('dev-action');fact('桥接程序',v,more);}
 else{const up=btn('重新安装','link-btn dev-action',()=>setupBridge({manual:true}));up.setAttribute('aria-label','重新安装桥接程序');fact('桥接程序','没回应',up);}
 card.append(facts);
 if(!key)card.append(keyCallout());
 const actions=el('div','device-actions');
 actions.append(btn('回到会话','primary',()=>setTab('live')),btn('断开','secondary device-unlink-main',()=>obUnlink(d)),obDeleteBtn(d,true));
 card.append(actions);return card;}
function obBridgeMenu(version){
 const box=sheet('桥接程序');
 box.append(el('p','muted close-sub','电脑上运行的是 '+version+'，就是这个 App 自带的那份（文件按内容的 SHA-256 命名），不用更新。App 更新后，连接时会提示换成配套的新版本。'));
 menuItem(box,'重新安装桥接程序',()=>setupBridge({manual:true}),'refresh','一般用不到：把 App 自带的版本再传一遍并校验');}
// The offline demo has nothing to update or disconnect: one plain way out, and what it is.
function demoCard(){
 const d=S.device;const card=el('section','card device-card account-card current demo-card');
 const top=el('div','row');top.append(avatar('','ok'));const t=el('div','grow');t.append(el('div','card-title',d.name),el('div','card-meta','离线演示 · 示例数据'));top.append(t);card.append(top);
 const facts=el('div','dev-facts');
 [['主机地址',obAddress(d)],['SSH 用户',S.account?.ssh_user||d.user],['电脑主机名',S.account?.hostname||'—']].forEach(([k,v])=>{const n=el('div','setting-row dev-fact');n.append(el('span','',k));const val=typeof v==='string'?el('span','',v):v;val.classList.add('dev-value');n.append(val);facts.append(n);});
 card.append(facts,btn('退出演示','secondary wide demo-exit',()=>{disconnect().catch(error);toast('已退出演示');}));
 card.append(el('p','fine','演示里的电脑、会话和对话都是示例，不连接任何电脑，也不会发出消息。'));return card;}
// 断开 one computer: with others connected only this one goes (the screen hands over to another).
function obUnlink(d){const many=LINKS.ids.length>1;
 confirmAction('断开 '+d.name+'？',(many?'只断开这台电脑，其他连着的不受影响。':'')+'电脑上的 Agent 会继续运行。','断开',()=>(many?disconnectDevice(d.id,false).then(render):disconnect()).catch(error),true);}
function obDeleteBtn(d,linked){
 return btn('删除','link-btn danger device-delete',()=>confirmAction('删除 '+d.name+'？',linked?'会先断开这台电脑，再移除它和保存的密码。':'会移除这台设备和保存的密码。','删除',async()=>{
  try{const r=await rpc('deleteDevice',{id:d.id});if(linked)await linkGone(d.id);S.devices=r.devices;if(S.connectFail?.device===d.id)S.connectFail=null;render();}catch(e){error(e);}},true));}

// ─── Device form ────────────────────────────────────────────────────────────
// Focus a field once the sheet is up, unless the person already tapped into one: on a slow phone the
// timer can fire late and would otherwise pull the cursor (and what is being typed) into another field.
function obAutofocus(box,field){setTimeout(()=>{const a=document.activeElement;if(box.isConnected&&(!a||a===document.body||!box.contains(a)))field.focus();},60);}
function deviceForm(d={}){
 rpc('protect').catch(error);const editing=!!d.id;const box=sheet(editing?'编辑设备':'添加设备');box.classList.add('ob-form');
 // Order follows what a first-time user has at hand: the address (often pasted as user@host:port,
 // which fills three fields), the login, and last an optional name that defaults to the address.
 const grid=el('div','form-grid');box.append(grid);
 const host=obField(grid,'主机地址',{value:d.host||'',placeholder:'域名或 IP',mode:'url',enter:'next'});
 const port=obField(grid,'端口',{value:String(d.port||22),mode:'numeric',enter:'next'});port.maxLength=5;
 const user=obField(box,'SSH 用户名',{value:d.user||'',placeholder:'登录电脑用的用户名',enter:'next'});
 const pass=obField(box,'登录密码',{type:'password',placeholder:d.remember?'已保存；留空保留原密码':'SSH 密码',enter:'next'});
 const check=el('label','check');const remember=el('input');remember.type='checkbox';remember.checked=d.remember!==false;check.append(remember,document.createTextNode('记住密码 · 本机加密保存'));box.append(check);
 const passParts=[pass.closest('label'),check];
 if(editing){const note=el('p','fine','改了主机、端口、用户名或跳板机，要重新输入密码。');box.append(note);passParts.push(note);}
 // 密码 stays the default: it is what works on a fresh computer; 密钥 needs the public key installed first.
 const auth=keyAuthChoice(box,passParts[0],d,passParts);
 // Empty is fine (SecureProfiles names it after the host); the placeholder shows that name.
 const name=obField(box,'设备名称',{value:d.name||'',placeholder:'例如：家里的电脑',enter:'done',hint:'可不填，不填就用主机地址'});name.classList.add('ob-name');
 const namePh=()=>{const h=host.value.trim();name.placeholder=h&&!/[\s@\/]/.test(h)?h:'例如：家里的电脑';};namePh();host.addEventListener('input',namePh);
 // Optional jump hosts (hops.js), between the login choice and the buttons.
 const hopAnchor=el('div');box.append(hopAnchor);const hops=hopEditor(box,d,hopAnchor,()=>name.value.trim()||host.value.trim(),()=>auth.get());
 // Pasted "user@host:port" is split into the three fields.
 const split=()=>{const s=obSplitAddress(host.value);if(!s)return;host.value=s.host;obError(host,'');if(s.port){port.value=s.port;obError(port,'');}if(s.user&&!user.value.trim())user.value=s.user;if(user.value.trim())obError(user,'');if(s.user&&user.value.trim()!==s.user)return;toast('已拆成地址'+(s.user?'、用户名':'')+(s.port?'和端口':''));};
 host.addEventListener('change',()=>{split();namePh();});host.addEventListener('paste',()=>setTimeout(()=>{split();namePh();},0));
 const values=()=>({id:d.id||'',name:name.value.trim(),host:host.value.trim(),port:port.value.trim(),user:user.value.trim()});
 // A tap on the dimmed page must not throw away what was typed (a long form with jump hosts); × still closes.
 const typedNow=()=>JSON.stringify([values(),auth.get(),hops.path()]);const typedAt=typedNow();box.keepOpen=()=>!!pass.value||typedNow()!==typedAt;
 const check1=()=>{split();const v=values();const e=obValidate(v);obError(host,e.host);obError(port,e.port);obError(user,e.user);
  const first=[['host',host],['port',port],['user',user]].find(([k])=>e[k]);if(first){first[1].focus();return null;}return v;};
 const save=async(andConnect)=>{const v=check1();if(!v)return;const jumps=hops.check();if(!jumps)return;buttons.forEach(b=>b.disabled=true);
  const key=auth.get()==='key';const typed=key?'':pass.value;
  try{const r=await rpc('saveDevice',{...v,port:Number(v.port),auth:key?'key':'password',password:typed,remember:!key&&remember.checked,jumps});pass.value='';hops.wipe();S.devices=r.devices;closeSheet();
   const saved=r.devices.find(x=>x.id===(r.id||d.id));render();
   if(andConnect&&saved){if(typed)doConnect(saved,typed,remember.checked);else connectDevice(saved);}else toast('设备已保存');}
  catch(e){toast(e.message||String(e));}finally{buttons.forEach(b=>b.disabled=false);}};
 // Enter walks the form in its visual order (the password is skipped for key login); the name saves.
 [host,port,user].forEach((n,i,all)=>n.addEventListener('keydown',e=>{if(e.key==='Enter'){e.preventDefault();(all[i+1]||(auth.get()==='key'?name:pass)).focus();}}));
 pass.addEventListener('keydown',e=>{if(e.key==='Enter'){e.preventDefault();name.focus();}});
 name.addEventListener('keydown',e=>{if(e.key==='Enter'){e.preventDefault();save(!editing);}});
 const actions=el('div','sheet-actions');let buttons;
 if(editing)buttons=[btn('取消','secondary',closeSheet),btn('保存设备','primary',()=>save(false))];
 else buttons=[btn('保存设备','secondary',()=>save(false)),btn('保存并连接','primary',()=>save(true))];
 actions.append(...buttons);box.append(actions);
 if(!editing)obAutofocus(box,d.host?pass:host);}

// ─── Password prompt ────────────────────────────────────────────────────────
function connectionPassword(d,problem=''){
 const box=sheet('连接 '+d.name);box.append(el('p','muted ob-sub',d.user+' @ '+d.host+':'+d.port));
 const pass=obField(box,'本次登录密码',{type:'password',enter:'go'});if(problem)obError(pass,problem);
 const label=el('label','check');const remember=el('input');remember.type='checkbox';remember.checked=true;remember.setAttribute('aria-label','记住本次登录密码');label.append(remember,document.createTextNode('记住密码 · 登录成功后加密保存'));box.append(label);
 const actions=el('div','sheet-actions');
 const go=()=>{if(!pass.value){obError(pass,'先输入密码');pass.focus();return;}const value=pass.value,save=remember.checked;pass.value='';closeSheet();doConnect(d,value,save);};
 pass.onkeydown=e=>{if(e.key==='Enter')go();};actions.append(btn('取消','secondary',closeSheet),btn('连接','primary',go));box.append(actions);obAutofocus(box,pass);}

// ─── Connecting ─────────────────────────────────────────────────────────────
function connectDevice(d){if(!resumeAllow(d))return;if(S.loading){toast('正在连接，请稍候');return;}if(S.device?.id===d.id&&!S.demo){setTab('live');return;}if(!S.demo&&linkConnected(d.id)){switchDevice(d);return;}if(d.auth!=='key'&&!d.remember)connectionPassword(d);else doConnect(d);}
// Titles and next steps for the error codes the native layer sends (ConnectErrors.kt).
const OB_FAIL={auth:'密码不对',auth_method:'这台电脑不让用密码登录',dns:'找不到这台电脑',refused:'端口没开',timeout:'连不上，超时了',unreachable:'手机到不了这台电脑',
 tunnel:'转发通了，电脑没回应',algorithm:'SSH 握手失败',network:'网络出错了',python_missing:'电脑上还差 Python',python_old:'电脑上的 Python 太旧',
 install_failed:'桥接程序没装上',hostkey_new:'等你核对指纹',hostkey_changed:'电脑指纹变了，已拒绝',
 key_rejected:'电脑没接受密钥',key_method:'这台电脑不让用密钥登录',key_missing:'还没有登录密钥',too_many:'连着的电脑太多了',jump_forward:'跳板机转不过去'};
// o.auto: 启动时自动重连 (resume.js); never opens a password, fingerprint or install sheet.
async function doConnect(d,password='',remember,o={}){
 if(S.loading)return;
 // Another computer stays connected: its view is parked (viewPark) and this one starts blank.
 let back='';
 if(S.device&&!S.demo&&S.device.id!==d.id){
  if(!linkConnected(d.id)&&LINKS.ids.length>=LINK_MAX){toast('最多同时连 '+LINK_MAX+' 台电脑，先断开一台');return;}
  if(viewBusy()){toast('还有消息在发，发完再连别的电脑');return;}
  back=S.device.id;viewPark();viewTake(d.id);}
 S.loading=true;S.connecting=d;S.connectError='';S.connectFail=null;S.hostIssue=null;S.connectStage='正在建立 SSH 连接并验证身份…';netBanner(null);render();cacheConnecting(d);
 try{if(S.demo){S.demo=false;S.device=null;}
  const r=await rpc('connect',{id:d.id,password,...(remember===undefined?{}:{remember}),...(o.auto?{auto:true}:{})},stage=>{S.connectStage=stage;render();});
  S.loading=false;clearTerminals();S.device=r.device;if(r.devices)S.devices=r.devices;S.account=null;S.records=[];S.statusSupported=true;hostCheck(r.host);linkAdd(r.device);obLastId(r.device?.id||d.id);
  if(r.ready){if(!cacheResume())setTab('live');}else{render();setupBridge({upgrade:!!r.upgrade,fromConnect:true});}
 }catch(e){S.loading=false;S.device=null;S.connectError=e.message||String(e);S.connectFail={device:d.id,d,code:e.code||'',info:e.info||null,password,remember};cacheAbandon();
  // The password is only kept (in memory) while a host-key decision is pending.
  if(!/^hostkey/.test(e.code||''))S.connectFail.password='';
  // The computer shown before is still connected: back to it, with the failure on the devices page.
  if(back&&linkConnected(back)){viewTake(back);S.tab='devices';}
  render();
  if(o.auto)return;
  if(e.code==='hostkey_new')trustSheet(S.connectFail);
  else if(e.code==='hostkey_changed')changedSheet(S.connectFail);
  else if(!e.info?.jump&&(e.code==='auth'||(!e.code&&/auth fail|authentication/i.test(S.connectError))))connectionPassword(d,'密码不对，再试一次');}
 finally{S.loading=false;}}
function retryConnect(){const f=S.connectFail;if(!f)return;if(S.device&&!S.demo)setupBridge({fromConnect:true});else if(f.code==='hostkey_new')trustSheet(f);else if(f.code==='hostkey_changed')changedSheet(f);else connectDevice(S.devices.find(x=>x.id===f.d.id)||f.d);}

// ─── SSH host key ───────────────────────────────────────────────────────────
function obKeyFile(type){const t=String(type||'');return t.includes('ed25519')?'ed25519':t.startsWith('ecdsa')?'ecdsa':t.includes('rsa')?'rsa':'ed25519';}
function obKeyName(type){const t=obKeyFile(type);return t==='ed25519'?'ED25519':t==='ecdsa'?'ECDSA':'RSA';}
function fingerprintBox(label,fp,type){const b=el('div','ob-fp');const head=el('div','ob-fp-head');head.append(el('span','',label+(type?' · '+obKeyName(type):'')),ib('copy','复制指纹',()=>copyText(fp)));b.append(head,el('code','ob-fp-value',fp));return b;}
function howToCheck(box,type,where='电脑'){const d=el('details','ob-how');d.append(el('summary','','在'+where+'上怎么看指纹'));const cmd='ssh-keygen -lf /etc/ssh/ssh_host_'+obKeyFile(type)+'_key.pub';
 const row=el('div','ob-cmd');row.append(el('code','',cmd),ib('copy','复制命令',()=>copyText(cmd)));d.append(el('p','muted','在'+where+'的终端里运行，输出里的 SHA256:… 应该和上面一字不差：'),row);box.append(d);}
function trustSheet(f){
 const i=f.info||{};const box=sheet(i.jump?'核对跳板机指纹':'核对电脑指纹');box.classList.add('ob-trust');
 const lead=el('div','ob-lead');lead.append(icon('shield'),el('p','','第一次连'+(i.jump?'':' ')+hopWhere(i,f.d)+'。确认下面的指纹和'+(i.jump?'跳板机':'电脑')+'上的一致，再信任它。以后指纹变了，App 会拒绝连接。'));box.append(lead);
 box.append(fingerprintBox((i.jump?'跳板机':'电脑')+'给出的指纹',i.fingerprint||'',i.type));howToCheck(box,i.type,i.jump?'跳板机':'电脑');
 const actions=el('div','sheet-actions');const ok=btn('信任并连接','primary',async()=>{ok.disabled=true;
  try{await rpc('trustHost',{id:f.d.id,fingerprint:i.fingerprint});closeSheet();S.connectFail=null;S.connectError='';const d=S.devices.find(x=>x.id===f.d.id)||f.d;doConnect(d,f.password,f.remember);}
  catch(e){ok.disabled=false;closeSheet();toast(e.message||String(e));}});
 actions.append(btn('取消','secondary',()=>{closeSheet();obCancelTrust();}),ok);box.append(actions);}
function obCancelTrust(){if(S.connectFail)S.connectFail.password='';S.connectFail=null;S.connectError='';render();toast('已取消，没有信任这台电脑');}
function changedSheet(f){
 const i=f.info||{};const box=sheet(i.jump?'跳板机指纹变了':'电脑指纹变了');box.classList.add('ob-trust');
 const lead=el('div','ob-lead danger');lead.append(icon('alert'),el('p','',hopWhere(i,f.d)+' 这次给出的指纹和你之前信任的不一样，已拒绝连接。重装系统、换了电脑或改了 SSH 配置都会这样；也可能有人在中间冒充。没确认之前别连。'));box.append(lead);
 if(i.previous)box.append(fingerprintBox('之前信任的',i.previous,''));
 box.append(fingerprintBox('现在收到的',i.fingerprint||'',i.type));howToCheck(box,i.type,i.jump?'跳板机':'电脑');
 const actions=el('div','sheet-actions');
 actions.append(btn('先不连','secondary',()=>{closeSheet();obCancelTrust();}),btn('重新核对','secondary danger',()=>confirmAction('忘掉旧指纹？','只有确定电脑那边确实换了密钥才这样做。之后会重新连接，你要再核对一次新指纹。','忘掉并重新核对',async()=>{
  try{await rpc('forgetHost',{id:f.d.id});const d=S.devices.find(x=>x.id===f.d.id)||f.d;S.connectFail=null;S.connectError='';doConnect(d,f.password,f.remember);}catch(e){error(e);}},true)));
 box.append(actions);}

// ─── Bridge install / update ────────────────────────────────────────────────
function setupBridge(o={}){
 const upgrade=!!o.upgrade&&!o.manual;const box=sheet(o.manual?'重新安装桥接程序':upgrade?'更新桥接程序':'安装配套桥接程序');
 box.append(el('p','muted',upgrade?'App 更新了，电脑上的桥接程序也要换成配套的新版本。旧版本留着不动。':o.manual?'把 App 自带的桥接程序重新传到电脑上，并校验内容。':'Herdr Pocket 要在电脑上放一个小程序，用来读取会话和转发你发的消息。'));
 const list=el('ul','ob-facts');
 ['装在 ~/.herdr-pocket，只有当前 SSH 用户能读写','只读 Codex / Claude 的会话记录，不碰登录资料','开源，用 Python 3.9+ 运行，传完会校验内容']
  .forEach(t=>{const li=el('li');li.append(icon('check'),el('span','',t));list.append(li);});box.append(list);
 const actions=el('div','sheet-actions');
 actions.append(btn(o.fromConnect?'先不装，断开':'取消','secondary',()=>{closeSheet();if(o.fromConnect&&S.device&&!S.demo){disconnectDevice(S.device.id,false).then(render).catch(error);toast('没装桥接程序，已断开');}}),
  btn(upgrade?'更新并进入':o.manual?'重新安装':'安装并进入','primary',()=>{closeSheet();installBridge();}));
 box.append(actions);}
async function installBridge(){
 if(S.loading)return;S.loading=true;S.connecting=S.device;S.connectError='';S.connectFail=null;S.connectStage='正在把桥接程序传到电脑上并校验…';render();
 try{const r=await rpc('install');S.loading=false;S.statusSupported=true;hostCheck(r?.host);setTab('live');}
 catch(e){S.loading=false;S.connectError=e.message||String(e);S.connectFail={device:S.device?.id,d:S.device,code:e.code||'install_failed',info:null};render();}}

// ─── Herdr on the computer ──────────────────────────────────────────────────
// `doctor` (bridge) says whether Herdr is installed and running; problems show as a calm banner.
// No Herdr is not a problem: the computer is used for its tmux sessions only (tmux.js), no banner.
function hostCheck(h){if(!h){S.hostIssue=null;return;}if('tmux' in h)S.hostTmux=h.tmux;
 if(h.herdr===false){S.herdr=false;S.hostIssue=null;return;}
 S.herdr=true;if(h.error)S.hostIssue={title:'Herdr 读不到',text:h.error};
 else if(h.running===0)S.hostIssue={title:'Herdr 没在运行',text:'在电脑上打开 Herdr（至少开一个会话），再点「重新检查」。'};
 else S.hostIssue=null;}
async function recheckHost(b){if(b)b.disabled=true;try{hostCheck(await remote('doctor'));if(!S.hostIssue){toast(S.herdr===false?(S.hostTmux===false?'还是没找到 Herdr 和 tmux':'没装 Herdr，只用 tmux'):'Herdr 正常');if(S.tab==='live')loadLive();}else toast(S.hostIssue.title);}catch(e){error(e);}finally{if(b)b.disabled=false;if(!S.chat)render();}}

// ─── Banners ────────────────────────────────────────────────────────────────
// Under the top bar of list pages: connecting progress, a failed connect, or a host problem.
function connectionBanner(root){
 const f=S.connectFail;
 // On the 设备 page the card of the computer being connected carries the progress (obConnecting).
 if(S.loading&&S.tab==='devices'&&!S.chat&&obCardShown(S.connecting?.id))return;
 if(S.loading){const box=el('div','connection-status');box.setAttribute('role','status');box.append(el('span','spinner'));const t=el('div','grow');t.append(el('strong','','正在连接 '+(S.connecting?.name||S.device?.name||'')),el('div','',S.connectStage));box.append(t);root.append(box);return;}
 if(S.connectError){
  // 第一次核对指纹 is a normal step: a calm info banner. Red stays for real failures and a changed key.
  const first=f?.code==='hostkey_new';const box=el('div','connection-status '+(first?'info':'failed'));box.setAttribute('role',first?'status':'alert');box.append(icon(first?'shield':'alert'));const t=el('div','grow');
  t.append(el('strong','',obFailTitle(f)),el('div','',obFailText(f)));
  const acts=el('div','ob-banner-actions');const d=f?.d;
  const saved=d&&(S.devices.find(x=>x.id===d.id)||d);
  // A jump host failed: its settings live in the device form, never in the device's password prompt.
  const jump=!/^hostkey/.test(f?.code||'')&&!!(f?.info?.jump||f?.code==='jump_forward');
  if(f?.code==='auth'&&d&&!jump)acts.append(btn('重新输入密码','secondary small',()=>connectionPassword(d,'')));
  else if(f?.code==='key_rejected'||f?.code==='key_missing')acts.append(btn(f.code==='key_missing'?'生成密钥':'查看公钥','secondary small',()=>keysSheet()),btn('重试','secondary small',()=>retryConnect()));
  else if(f?.code==='hostkey_new')acts.append(btn('核对指纹','primary small',()=>trustSheet(f)));
  else if(f?.code==='hostkey_changed')acts.append(btn('查看详情','secondary small',()=>changedSheet(f)));
  else if(f||S.connecting)acts.append(btn('重试','secondary small',()=>f?retryConnect():connectDevice(S.connecting)));
  if(d&&!S.device&&jump)acts.append(btn('改跳板机','secondary small',()=>deviceForm(saved)));
  if(d&&!S.device&&!jump&&f.code==='auth_method')acts.append(btn('改用密钥登录','secondary small',()=>deviceForm({...saved,auth:'key'})));
  if(d&&!S.device&&!jump&&['key_rejected','key_method'].includes(f.code))acts.append(btn('改用密码','secondary small',()=>deviceForm({...saved,auth:'password'})));
  if(d&&!S.device&&!jump&&['auth_method','dns','refused','timeout','unreachable','tunnel'].includes(f.code))acts.append(btn('改设置','secondary small',()=>deviceForm(saved)));
  acts.append(btn('怎么回事','link-btn help-why',()=>helpOpen(helpTopicFor(f?.code))));
  t.append(acts);box.append(t,ib('close','知道了',()=>{S.connectError='';S.connectFail=null;render();}));root.append(box);return;}
 if(S.hostIssue&&S.device&&!S.demo){const box=el('div','connection-status warn');box.setAttribute('role','status');box.append(icon('alert'));const t=el('div','grow');t.append(el('strong','',S.hostIssue.title),el('div','',S.hostIssue.text));
  const acts=el('div','ob-banner-actions');const b=btn('重新检查','secondary small',()=>recheckHost(b));acts.append(b);acts.append(btn('怎么回事','link-btn help-why',()=>helpOpen('faq-herdr')));t.append(acts);box.append(t,ib('close','知道了',()=>{S.hostIssue=null;render();}));root.append(box);}}

function obFailTitle(f){if(f?.code==='hostkey_changed')return (f.info?.jump?'跳板机':'电脑')+'指纹变了，已拒绝连接';return (f?.info?.jump&&f.code!=='jump_forward'?'跳板机：':'')+(OB_FAIL[f?.code]||'连接未完成');}
// A changed key: the native message only repeats the title, so the banner says which computer, what
// it can mean and what to do next.
function obFailText(f){if(f?.code!=='hostkey_changed')return S.connectError;const i=f.info||{};
 const who=i.jump?'跳板机 '+(i.host||''):f.d?.name||'这台电脑';
 return who+'：重装系统、换了电脑或改过 SSH 配置都会这样，也可能有人在中间冒充。先别连，点「查看详情」对比新旧指纹。';}

// A floating pill for silent reconnects; it lives outside #app so re-renders keep it.
// state: null | 'reconnecting' | 'failed' | 'hostkey' | 'ok'
let obNetTimer;
function netBanner(state,detail=''){
 S.net=state;S.netDetail=detail;clearTimeout(obNetTimer);let n=document.getElementById('net-banner');netSync();
 if(!state){n?.remove();return;}
 if(!n){n=el('div','net-banner');n.id='net-banner';n.setAttribute('role','status');n.setAttribute('aria-live','polite');document.body.append(n);}
 netFill(n,state,detail);
 if(state==='ok')obNetTimer=setTimeout(()=>netBanner(null),2200);}
function netFill(n,state,detail){
 n.className=n.className.replace(/ (reconnecting|ok|failed|hostkey)\b/g,'')+' '+state;n.replaceChildren();
 // Several computers connected: say which one (its switcher chip spins too, see deviceSwitcher).
 const who=S.device&&!S.demo&&LINKS.ids.length>1?S.device.name:'';
 if(state==='reconnecting'){n.append(el('span','spinner'),el('span','grow',who?who+' 断了，正在重连…':'连接断了，正在重连…'));}
 else if(state==='ok'){n.append(icon('check'),el('span','grow',who?who+' 已重新连上':'已重新连上'));}
 else{n.append(icon('alert'));const t=el('span','grow',(who?who+'：':'')+(state==='hostkey'?'电脑指纹变了，已停止自动重连':'连不上电脑'));t.title=detail;n.append(t);
  if(state==='hostkey')n.append(btn('去设备页','net-action',()=>{netBanner(null);if(typeof T!=='undefined')leaveTerminal();(S.device&&LINKS.ids.length>1?disconnectDevice(S.device.id):disconnect()).catch(error);}));
  else n.append(btn('重试','net-action',()=>netRetry()));}}
async function netRetry(){if(!S.device||S.demo||S.net==='reconnecting'){netBanner(null);return;}netBanner('reconnecting');
 try{await rpc('reconnect');netBanner('ok');refreshStatus();if(S.chat?.record&&!S.paused)fetchHistory();else if(S.tab==='live'&&!S.chat&&S.liveError)loadLive();}
 catch(e){if(S.net==='reconnecting')netBanner(e.code==='hostkey_changed'?'hostkey':'failed',e.message);}}
// Native connection events (PocketCore.reconnect). Events about a computer that is connected but not
// on screen only get a short note; its own banner state belongs to its view.
function netEvent(e){
 if(e.device&&S.device&&!S.demo&&e.device!==S.device.id){linkEvent(e);return;}
 if(e.type==='reconnecting'){S.reconnecting=true;netBanner('reconnecting');}
 else if(e.type==='reconnected'){S.reconnecting=false;netBanner('ok');if(typeof termReconnected==='function')termReconnected();}
 else if(e.type==='reconnect_failed'){S.reconnecting=false;netBanner('failed',e.detail);}
 else if(e.type==='hostkey_changed'){S.reconnecting=false;netBanner('hostkey',e.detail);}
 else if(e.type==='keyboard'){if(window.HWKB){const p=e.detail==='1';if(HWKB.physical!==p){HWKB.physical=p;if(typeof T!=='undefined'&&T.view)renderTerminal();}}}
 else if(e.type==='voice'){if(typeof voiceEvent==='function')voiceEvent(e);}}
// Back from the background: a failed reconnect gets one quiet retry.
function netForeground(){if(S.net==='failed')netRetry();}

// ─── Disconnect ─────────────────────────────────────────────────────────────
async function disconnect(show=true){await rpc('disconnect');clearTerminals();netBanner(null);[...LINKS.views.keys()].forEach(viewDrop);LINKS.ids=[];LINKS.devs.clear();Object.assign(S,{device:null,loading:false,connecting:null,connectError:'',connectFail:null,hostIssue:null,herdr:null,hostTmux:null,liveLoading:false,liveError:'',demo:false,records:[],agents:[],account:null,chat:null,outbox:[],activity:'',fromCache:false});S.drafts.clear();S.bindings.clear();queueClear();S.epoch++;if(show)setTab('devices');}

// ─── Several computers at once ──────────────────────────────────────────────
// Every connected computer keeps its own SSH session (native PocketCore links, at most LINK_MAX).
// The page shows one at a time (S.device, the "active" one natively); the others' lists, chats,
// drafts, attachments and send queues are parked in LINKS.views and come back as they were when
// switching back, with no reconnect. Device-bound requests name their computer (app.js rpc), and a
// queued message carries the computer it was written for (it.dev): it is only ever sent there.
const LINK_MAX=4;
const LINKS={ids:[],devs:new Map(),views:new Map()};
// Per-computer state on S. Everything else on S is global (tab, devices, settings, connect banner).
const VIEW_KEYS=['device','account','agents','session','sessions','records','next','total','catalogQuery','catalogCached','catalogPending','chat','chatMode','messages','children','before','more','chatStack',
 'drafts','bindings','outbox','activity','since','unread','stick','unseen','liveAt','liveProject','fromCache','hostIssue','herdr','hostTmux','statusSupported','liveError','terminalText','terminalAnsi',
 'qaHidden','qaShown','qaBar','qaMenu','qaAsked','historyNote','search','pendingPane','net','reconnecting'];
function viewBlank(){return {device:null,account:null,agents:[],session:'',sessions:[],records:[],next:null,total:0,catalogQuery:'',catalogCached:false,catalogPending:undefined,chat:null,chatMode:'conversation',
 messages:[],children:[],before:0,more:false,chatStack:[],drafts:new Map(),bindings:new Map(),outbox:[],activity:'',since:new Map(),unread:new Set(),stick:true,unseen:0,liveAt:0,liveProject:'',
 fromCache:false,hostIssue:null,herdr:null,hostTmux:null,statusSupported:true,liveError:'',terminalText:'',terminalAnsi:'',qaHidden:'',qaShown:'',qaBar:'',qaMenu:null,qaAsked:'',historyNote:'',search:'',pendingPane:null,net:null,reconnecting:false};}
// Keyed by draft key (session/agent identity): queue, attached pictures and files, slash command cards.
function viewMaps(){return [Q,IMG,FILES,SL.cards];}
function linkConnected(id){return !!id&&LINKS.ids.includes(id);}
function linkDevices(){return LINKS.ids.map(id=>S.devices.find(d=>d.id===id)||LINKS.devs.get(id)).filter(Boolean);}
function linkAdd(d){if(!d?.id)return;LINKS.ids=LINKS.ids.filter(x=>x!==d.id).concat(d.id);LINKS.devs.set(d.id,d);}
// After boot (the activity can be recreated while the watcher kept the sessions).
function linkBoot(r){const list=Array.isArray(r.connections)&&r.connections.length?r.connections:r.connected?[r.connected]:[];list.forEach(linkAdd);if(r.connected)linkAdd(r.connected);}
// A message going out right now must finish where it started before the view changes.
function viewBusy(){return !!S.sendBusy||!!S.slashChecking||S.outbox.some(o=>o.state==='sending')||[...Q.values()].some(q=>q.inflight);}
function viewPark(){
 const d=S.device;if(!d||S.demo)return;const v={};VIEW_KEYS.forEach(k=>{v[k]=S[k];});
 v.maps=viewMaps().map(m=>{const c=new Map(m);m.clear();return c;});
 // An interactive SSH shell is tied to the screen; it is closed rather than left running unseen.
 if(typeof T!=='undefined'){const sh=T.shell;if(sh&&sh.kind==='ssh'&&!sh.demo&&!sh.ended)rpc('shellClose',{terminalId:sh.id,device:d.id}).catch(()=>{});clearTerminals();}
 LINKS.views.set(d.id,v);}
// Shows a computer's parked view (or a blank one). In-flight reads of the previous one are dropped by the epoch.
function viewTake(id){
 const v=LINKS.views.get(id)||viewBlank();LINKS.views.delete(id);const blank=viewBlank();
 VIEW_KEYS.forEach(k=>{S[k]=k in v?v[k]:blank[k];});
 const maps=viewMaps();maps.forEach(m=>m.clear());(v.maps||[]).forEach((m,i)=>m.forEach((x,k)=>maps[i].set(k,x)));
 Object.assign(S,{liveLoading:false,catalogLoading:false,polling:false,statusBusy:false,reading:null,readAgain:null,paused:false});
 if(typeof FOLLOW!=='undefined')FOLLOW.okAt=0;S.epoch++;
 const n=document.getElementById('net-banner');if(n)n.remove();}
// A parked view is thrown away: release the pictures and files its queue still holds.
function viewDrop(id){const v=LINKS.views.get(id);LINKS.views.delete(id);const q=v?.maps?.[0];if(!q)return;
 q.forEach(x=>x.items.forEach(it=>{if(it.pics.length)rpc('dropImages',{ids:it.pics.map(p=>p.id)}).catch(()=>{});if(it.docs?.length)rpc('dropFiles',{ids:it.docs.map(f=>f.id)}).catch(()=>{});}));}
// Switch the screen to a computer that is already connected: instant, cached state first, then a refresh.
async function switchDevice(d,o={}){
 if(!d)return;if(S.loading){toast('正在连接，请稍候');return;}
 if(!linkConnected(d.id)||S.demo){connectDevice(d);return;}
 if(S.device?.id===d.id){if(o.list)setTab('live');else if(S.tab==='devices')setTab('live');return;}
 if(viewBusy()){toast('还有消息在发，发完再切换');return;}
 try{await rpc('activate',{device:d.id});}catch(e){await linkGone(d.id);error(e);return;}
 closeSheet();viewPark();viewTake(d.id);if(!S.device)S.device=LINKS.devs.get(d.id)||d;obLastId(d.id);
 if(o.list){S.chat=null;S.chatStack=[];}
 if(S.chat){render();refreshStatus();if(S.chat.record&&S.chatMode!=='terminal')fetchHistory();else if(S.chat.agent)fetchTerminal(true);}
 else setTab(['devices','settings'].includes(S.tab)?'live':S.tab);
 if(!o.quiet)toast('切到 '+S.device.name);}
// One computer disconnects; the others stay. The one on screen hands over to the most recent other one.
async function disconnectDevice(id,show=true){
 const others=LINKS.ids.filter(x=>x!==id);
 if(!id||S.demo||!others.length||!linkConnected(id))return disconnect(show);
 const shown=S.device?.id===id;
 if(shown&&viewBusy()){toast('还有消息在发，发完再断开');return;}
 await rpc('disconnect',{device:id});await linkGone(id,show);}
// Forget a computer that is no longer connected natively (disconnected or deleted).
async function linkGone(id,show=false){
 LINKS.ids=LINKS.ids.filter(x=>x!==id);LINKS.devs.delete(id);
 if(S.device?.id!==id){viewDrop(id);return;}
 if(!LINKS.ids.length){clearTerminals();netBanner(null);queueClear();Object.assign(S,viewBlank());S.epoch++;if(show)setTab('devices');return;}
 if(typeof T!=='undefined')clearTerminals();queueClear();netBanner(null);
 const next=LINKS.ids[LINKS.ids.length-1];try{await rpc('activate',{device:next});}catch(_){}
 viewTake(next);if(!S.device)S.device=LINKS.devs.get(next)||null;
 if(show)setTab('devices');else if(S.tab==='live'&&!S.chat)loadLive();else if(S.tab==='devices'&&!S.account)loadAccount();}
function linkEvent(e){const d=LINKS.devs.get(e.device);const name=d?.name||'另一台电脑';
 if(e.type==='reconnect_failed')toast(name+'：连不上了，切过去时会再试');
 else if(e.type==='hostkey_changed')toast(name+'：电脑指纹变了，已停止自动重连');}
// With the device switcher on screen the floating pill would sit on its chips: the state goes into the
// page instead, as a strip right under the switcher (CSS hides the pill), and the chip on screen spins.
function netSync(){
 obNetPaint();
 document.querySelectorAll('.dev-pill').forEach(b=>{const on=b.classList.contains('active')&&S.net==='reconnecting';
  b.classList.toggle('reconnecting',on);b.querySelector('.dot,.spinner')?.replaceWith(el('span',on?'spinner':'dot'));});
 const row=document.querySelector('.dev-switch');if(row)netStrip(row);}
// row may still be detached (render builds the page before swapping it in).
function netStrip(row){let n=row.nextElementSibling?.classList.contains('net-inline')?row.nextElementSibling:null;
 if(!S.net){n?.remove();return;}
 if(!n){n=el('div','net-banner net-inline');n.setAttribute('role','status');n.setAttribute('aria-live','polite');row.after(n);}
 netFill(n,S.net,S.netDetail||'');}
// The 设备 page's card on top follows the reconnect state without a re-render.
function obNetState(){return S.net==='reconnecting'?['work','连接断了，正在重连…']:S.net==='failed'||S.net==='hostkey'?['alert','连接断了']:['ok','SSH 已连接'];}
function obNetPaint(){const c=document.querySelector('.account-card.current:not(.demo-card)');if(!c)return;const [k,text]=obNetState();
 const st=c.querySelector('.dev-state');if(st){st.className='card-meta dev-state '+k;st.textContent=text;}const dot=c.querySelector('.avatar .status-dot');if(dot)dot.className='status-dot '+k;}
// Under the top bar of the 会话 list when several computers are connected: one tap switches.
function deviceSwitcher(root){
 if(S.demo||LINKS.ids.length<2||S.tab!=='live')return;
 const row=el('div','dev-switch');row.setAttribute('role','group');row.setAttribute('aria-label','切换设备');
 for(const d of linkDevices()){const on=S.device?.id===d.id;const b=btn('','pill dev-pill'+(on?' active':''),()=>switchDevice(d));b.setAttribute('aria-pressed',String(on));
  const re=on&&S.net==='reconnecting';if(re)b.classList.add('reconnecting');
  b.append(el('span',re?'spinner':'dot'),el('span','truncate',d.name));row.append(b);}
 root.append(row);netStrip(row);}
// Tapping the device chip with several connected: pick one, or go to the devices page.
function deviceSheet(){
 if(S.demo||LINKS.ids.length<2){setTab('devices');return;}
 const box=sheet('切换设备');
 for(const d of linkDevices()){const on=S.device?.id===d.id;const b=menuItem(box,d.name,()=>switchDevice(d),on?'check':'device',on?'正在看':'已连接 · '+d.user+'@'+d.host);if(on)b.classList.add('current');}
 menuItem(box,'管理设备',()=>setTab('devices'),'settings','连接、断开或添加电脑');}
