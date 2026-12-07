// Simulate scanner UI decisions without connecting to real bookings or a camera.
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const html=fs.readFileSync(process.argv[2]||require('path').join(__dirname,'../static/scanner.html'),'utf8');
const script=html.split('<script>')[1].split('</script>')[0];
const ids=Array.from(html.matchAll(/id="([^"]+)"/g),x=>x[1]);
const nodes={};for(const id of ids)nodes[id]={style:{},hidden:['camera','result','loginPanel','installHint'].includes(id),textContent:'',value:'',disabled:false,events:{},classList:{toggle(){}},focus(){},blur(){},select(){},appendChild(){},replaceChildren(){},scrollIntoView(){},setAttribute(){},addEventListener(name,fn){this.events[name]=fn}};
let answer={allowed:true,card:'123456',remaining_ms:5000,legs:[{origin:'Камп',destination:'Магазин',origin_tr:'Kamp',destination_tr:'Mağaza',date:'2026-11-14',departure:'14:30',window_start:'2026-11-14T14:10:00+03:00',window_end:new Date(Date.now()+120000).toISOString()}]};
let timers=[],offline=false,visibility=null,stopped=false,installPrompt=null,registered=null;
nodes.video.readyState=0;nodes.video.play=async()=>{assert.strictEqual(nodes.camera.hidden,false)};
let clockOffset=0;
class TestDate extends Date {static now(){return Date.now()+clockOffset}}
const context={document:{hidden:false,documentElement:{},createElement:()=>({appendChild(){},addEventListener(){}}),getElementById:id=>nodes[id],addEventListener:(name,fn)=>{if(name==='visibilitychange')visibility=fn}},window:{addEventListener:(name,fn)=>{if(name==='beforeinstallprompt')installPrompt=fn}},
 navigator:{serviceWorker:{register:async(url,opts)=>{registered={url,scope:opts.scope}}},mediaDevices:{getUserMedia:async()=>({getTracks:()=>[{stop:()=>{stopped=true}}]})}},localStorage:{getItem:()=>null,setItem(){},removeItem(){}},matchMedia:()=>({matches:false}),performance:{now:()=>0},
 Intl,Date:TestDate,AbortController,crypto:require('node:crypto').webcrypto,setTimeout:(fn,ms)=>{timers.push({fn,ms});return timers.length},clearTimeout(){},
 fetch:async(url,options)=>{if(offline)throw Error('offline');return {ok:true,status:200,json:async()=>url.endsWith('/session')?{id:1,login:'driver01',display_name:'BUS 01'}:{...answer,event_id:JSON.parse(options.body).event_id}}}};
vm.createContext(context);vm.runInContext(script,context);
(async()=>{
 await context.restoreSession();
 assert.deepStrictEqual(registered,{url:'/bus/scanner/sw.js',scope:'/bus/scanner/'});
 let prompted=false;installPrompt({preventDefault(){},prompt:async()=>{prompted=true}});await nodes.installBtn.events.click();assert(prompted);
 // Without durable storage the UI must stop before making a recording request.
 let posts=0;
 const fetch=context.fetch;
 context.fetch=(url,opts)=>{if(url.endsWith('/boardings'))posts++;return fetch(url,opts)};
 await context.verifyCode('cannot-save');
 assert.equal(posts,0);assert(nodes.result.className.includes('bad'));
 assert.equal(vm.runInContext('last.reason',context),'storageError');
 // This VM exercises UI decisions. The Chromium test covers the actual IndexedDB transactions.
 const entries=new Map();
 context.syncLegacy=async()=>{};
 context.readArchive=async()=>null; // Chromium tests supply the server-issued snapshot.
 context.refreshArchive=async()=>{};
 context.queueTransaction=async(mode,work)=>work({add(entry){entries.set(entry.event_id,entry)}});
 context.readQueue=async owner=>[...entries.values()].filter(row=>row.driver_id===owner);
 context.readEntry=async id=>entries.get(id);
 context.changeEntry=async(id,owner,state,transform)=>{
  const row=entries.get(id);
  if(!row||row.driver_id!==owner||row.state!==state)return;
  const next=transform(row);
  if(next===null)entries.delete(id);else if(next!==undefined)entries.set(id,next);
  return next;
 };
 context.settleEvent=async(entry,result)=>context.changeEntry(entry.event_id,entry.driver_id,entry.state,saved=>
   result.allowed?null:{...saved,state:'rejected',reason:result.reason});
 await context.verifyCode('valid-fixture');assert(nodes.result.className.includes('good'));assert(nodes.resultTitle.textContent.includes('Посадка разрешена'));assert(nodes.resultCard.textContent.includes('123456'));
 nodes.langBtn.events.click();assert(nodes.resultTitle.textContent.includes('Binişe izin verildi'));assert(nodes.resultDetail.textContent.includes('Kamp → Mağaza'));
 const expiry=timers.find(x=>x.ms===5000);assert(expiry);expiry.fn();assert(nodes.result.className.includes('bad'));
 // Trigger the original ten-second abort while the device still reports online.
 const workingFetch=context.fetch;
 let timedOutRequest;
 context.fetch=(_url,options)=>new Promise((_resolve,reject)=>{
  timedOutRequest=JSON.parse(options.body);
  options.signal.addEventListener('abort',()=>reject(Error('timeout')));
 });
 const hanging=context.verifyCode('slow-connection');
 while(!timedOutRequest)await Promise.resolve();
 timers.findLast(timer=>timer.ms===10000).fn();
 await hanging;
 assert.equal(entries.get(timedOutRequest.event_id).state,'pending');
 assert.equal(nodes.resultTitle.textContent,'İnternet yok');
 let retried;
 context.fetch=(url,options)=>{retried=JSON.parse(options.body);return workingFetch(url,options)};
 await context.syncQueue();
 assert.equal(retried,undefined,'Fallback lease must protect the live attempt');
 clockOffset+=16000;
 await context.syncQueue();
 assert.deepEqual(retried,{...timedOutRequest,reconcile_only:true});
 assert(!entries.has(timedOutRequest.event_id));
 context.fetch=workingFetch;
 answer={allowed:false,reason:'outside_window',card:'123456',legs:[]};await context.verifyCode('too-early');assert(nodes.result.className.includes('bad'));assert(!nodes.resultTitle.textContent.includes('izin verildi'));
 offline=true;context.navigator.onLine=false;
 const beforeOffline=entries.size;
 await context.verifyCode('offline');
 assert.equal(nodes.resultTitle.textContent,'İnternet yok');assert.equal(entries.size,beforeOffline);
 nodes.langBtn.events.click();assert.equal(nodes.resultTitle.textContent,'Нет интернета');nodes.langBtn.events.click();
 offline=false;context.navigator.onLine=true;
 const originalFetch=context.fetch;
 context.fetch=async()=>({ok:true,status:200,json:async()=>({allowed:true,event_id:'unrelated-ack'})});
 await context.verifyCode('wrong-ack');
 assert([...entries.values()].some(row=>row.token==='wrong-ack' && row.state==='pending'));
 assert.equal(nodes.resultTitle.textContent,'Sunucu kaydı onaylamadı');
 context.fetch=originalFetch;
 await context.startCamera();assert.strictEqual(nodes.camera.hidden,false);assert(timers.some(x=>x.ms===250));assert.equal(nodes.scanBtn.textContent,'QR');assert(nodes.stopBtn.textContent.includes('kapat'));assert(!nodes.stopBtn.hidden);
 nodes.stopBtn.events.click();assert(stopped);assert(nodes.camera.hidden);await context.startCamera('pass');assert.equal(vm.runInContext('scanMode',context),'pass');nodes.stopBtn.events.click();
 await context.startCamera();context.document.hidden=true;visibility();assert(stopped);assert.strictEqual(nodes.camera.hidden,true);assert(nodes.result.hidden);
 context.document.hidden=false;let resolve;
 context.fetch=(_url,opts)=>new Promise(done=>{resolve=()=>done({ok:true,json:async()=>({event_id:JSON.parse(opts.body).event_id,allowed:true,card:'123456',remaining_ms:10000,legs:[]})})});
 let pending=context.verifyCode('pending');while(!resolve)await Promise.resolve();context.document.hidden=true;visibility();resolve();await pending;assert(nodes.result.hidden);
 context.document.hidden=false;stopped=false;let cameraResolve;context.navigator.mediaDevices.getUserMedia=()=>new Promise(r=>{cameraResolve=r});let opening=context.startCamera();context.document.hidden=true;visibility();cameraResolve({getTracks:()=>[{stop:()=>{stopped=true}}]});await opening;assert(stopped&&nodes.camera.hidden);
 context.document.hidden=false;
 let resolveLogin;const authCalls=[];
 context.fetch=(url)=>{authCalls.push(url);if(url.endsWith('/login'))return new Promise(r=>{resolveLogin=r});return Promise.resolve({ok:true,status:200,json:async()=>({ok:true})})};
 nodes.loginInput.value='driver02';nodes.loginPassword.value='synthetic-password';const login=context.signIn();
 while(!resolveLogin)await Promise.resolve();
 assert.strictEqual(nodes.loginPassword.value,'');const logout=context.signOut();resolveLogin({ok:true,status:200,json:async()=>({id:2,login:'driver02',display_name:'BUS 02'})});await Promise.all([login,logout]);
 assert.strictEqual(vm.runInContext('currentDriver',context),null);assert(nodes.loginPanel.hidden===false);assert(authCalls.at(-1).endsWith('/logout'));
 console.log('PASS: scanner RU/TR results, expiry, offline, camera/verification races and login/logout ordering');
})().catch(e=>{console.error(e);process.exit(1)});
