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
 Intl,Date:TestDate,AbortController,crypto:require('node:crypto').webcrypto,setTimeout:(fn,ms)=>{timers.push({fn,ms,cancelled:false});return timers.length},clearTimeout(id){if(timers[id-1])timers[id-1].cancelled=true},
 fetch:async(url,options)=>{if(offline)throw Error('offline');return {ok:true,status:200,json:async()=>url.endsWith('/session')?{id:1,login:'driver01',display_name:'BUS 01'}:{...answer,event_id:JSON.parse(options.body).event_id}}}};
vm.createContext(context);vm.runInContext(script,context);
function activeTimers(milliseconds){return timers.filter(timer=>timer.ms===milliseconds&&!timer.cancelled)}
async function runTimer(timer){timer.cancelled=true;await timer.fn();await Promise.resolve()}
function state(expression){return vm.runInContext(expression,context)}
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
 const expiry=timers.find(x=>x.ms===5000);assert(expiry);expiry.fn();assert.equal(state('last.reason'),'recorded');assert(nodes.resultCard.textContent.includes('123456'));
 // A successful camera scan keeps its result and starts the next scan after two seconds.
 state('clearTimeout(retryTimer);retryTimer=null'); // Discard the bootstrap retry from the no-storage fixture.
 const admitted={...answer,remaining_ms:10000};
 await context.startCamera('qr');
 const cameraStream=state('stream');
 await context.verifyCode('camera-first');
 assert.equal(state('scanning'),false);
 assert.equal(state('stream'),cameraStream);
 assert.equal(nodes.stopBtn.hidden,false,'The camera must remain stoppable during the pause');
 assert.equal(activeTimers(2000).length,1);
 assert.equal(nodes.result.hidden,false);
 await runTimer(activeTimers(2000)[0]);
 assert.equal(state('scanning'),true);
 assert.equal(state('stream'),cameraStream);
 assert(nodes.resultCard.textContent.includes('123456'));
 assert(nodes.resultTitle.textContent.includes('Binişe izin verildi'));
 context.frameCodes=['camera-first'];
 state('detector={detect:async()=>frameCodes.map(rawValue=>({rawValue}))}');
 nodes.video.readyState=2;
 const beforeRepeatedQr=posts;
 await context.readFrame();
 assert.equal(posts,beforeRepeatedQr,'A QR left in the frame must not submit another boarding');
 assert.equal(state('scanning'),true);
 nodes.video.readyState=0;state('detector=null');
 // Stop cancels both a waiting restart and a restart scheduled by a late response.
 await context.verifyCode('camera-stop');
 nodes.stopBtn.events.click();
 assert.equal(activeTimers(2000).length,0);
 assert.equal(state('scanning'),false);
 assert.equal(state('stream'),null);
 assert(nodes.resultCard.textContent.includes('123456'));
 await context.startCamera('qr');
 const cameraFetch=context.fetch;
 let respondToScan;
 context.fetch=(url,options)=>url.endsWith('/boardings')?new Promise(resolve=>{
  respondToScan=()=>resolve({ok:true,status:200,json:async()=>({...admitted,event_id:JSON.parse(options.body).event_id})});
 }):cameraFetch(url,options);
 const slowScan=context.verifyCode('camera-slow');
 while(!respondToScan)await Promise.resolve();
 nodes.stopBtn.events.click();respondToScan();await slowScan;
 assert.equal(activeTimers(2000).length,0,'A response after Stop must not restart the camera');
 assert.equal(state('stream'),null);
 context.fetch=cameraFetch;
 await context.startCamera('qr');await context.verifyCode('camera-switch');
 await context.selectScanner('pass');
 assert.equal(activeTimers(2000).length,0);
 assert.equal(state('scanMode'),'pass');assert.equal(state('scanning'),true);
 nodes.stopBtn.events.click();
 await context.startCamera('qr');await context.verifyCode('camera-change-driver');
 nodes.pinBtn.events.click();
 assert.equal(activeTimers(2000).length,0);assert.equal(state('stream'),null);
 await context.restoreSession();
 await context.startCamera('qr');await context.verifyCode('camera-hide');
 context.document.hidden=true;visibility();
 assert.equal(activeTimers(2000).length,0);
 assert.equal(state('scanning'),false);assert.equal(state('stream'),null);
 context.document.hidden=false;
 // Exercise OCR through its normal entry point so the pending request cannot block the next passenger.
 nodes.video.videoWidth=1280;nodes.video.videoHeight=720;
 nodes.video.getBoundingClientRect=()=>({width:640,height:360});
 nodes.scanFrame.getBoundingClientRect=()=>({width:480,height:100});
 nodes.canvas.getContext=()=>({drawImage(){}});
 nodes.canvas.toBlob=callback=>callback({});
 context.fetch=(url,options)=>url.endsWith('/read-pass')?
  Promise.resolve({ok:true,status:200,json:async()=>({card:'123456'})}):cameraFetch(url,options);
 await context.startCamera('pass');nodes.video.readyState=2;
 await context.readPass();
 assert.equal(state('passRequest'),null,'OCR must release its completed request before the next scan');
 assert.equal(state('scanning'),false);assert.equal(state('stream')!==null,true);
 assert(nodes.resultCard.textContent.includes('123456'));
 nodes.video.readyState=0;
 await runTimer(activeTimers(2000).at(-1));
 assert.equal(state('scanMode'),'pass');assert.equal(state('scanning'),true);
 assert(nodes.resultCard.textContent.includes('123456'));
 const beforeRepeatedPass=posts;
 nodes.video.readyState=2;await context.readPass();
 assert.equal(posts,beforeRepeatedPass,'An unchanged pass must not submit another boarding');
 assert.equal(state('scanning'),true);nodes.video.readyState=0;
 nodes.stopBtn.events.click();context.fetch=cameraFetch;
 // A rejected scan and manual entry with the camera off must never turn the camera on.
 answer={allowed:false,reason:'outside_window',card:'123456',legs:[]};
 await context.startCamera('qr');await context.verifyCode('camera-denied');
 assert.equal(activeTimers(2000).length,0);assert.equal(state('scanning'),false);
 nodes.stopBtn.events.click();answer=admitted;
 nodes.manualInput.value='123456';await context.verifyCard();
 assert.equal(activeTimers(2000).length,0);assert.equal(state('stream'),null);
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
 console.log('PASS: scanner RU/TR results, two-second QR/OCR restart, preserved result, duplicate suppression, Stop/mode/visibility races, offline and login/logout ordering');
})().catch(e=>{console.error(e);process.exit(1)});
