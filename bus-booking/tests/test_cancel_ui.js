// Test the passenger UI against a simulated DOM and synthetic server responses.
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const html=fs.readFileSync(process.argv[2],'utf8');
const js=html.split('<script>')[1].split('</script>')[0];
function setup(script,serverReply){
 const names=Array.from(html.matchAll(/\bid="([\w-]+)"/g),m=>m[1]);
 const nodes={};for(const name of names)nodes[name]={style:{},classList:{toggle(){}},textContent:'',innerHTML:'',disabled:false};
 let closed;
 const dialog=nodes.bookingCancelDialog;
 dialog.showModal=()=>{dialog.open=true};
 dialog.addEventListener=(event,fn)=>{assert.strictEqual(event,'close');closed=fn};
 const posts=[];
 const context={...nodes,window:{},URLSearchParams,document:{documentElement:{},getElementById:id=>nodes[id],addEventListener(){}},
  localStorage:{getItem:()=>null,setItem(){}},setInterval(){},clearInterval(){},navigator:{clipboard:{}},location:{href:'',search:''},
  fetch:async(url,options)=>{
   if(options?.method==='POST'){
    posts.push(JSON.parse(options.body));
    return {ok:true,json:async()=>({ok:true,cancelled:true})};
   }
   return {ok:true,json:async()=>serverReply};
  }};
 vm.createContext(context);vm.runInContext(script,context);
 function answer(value){assert(dialog.open);dialog.open=false;dialog.returnValue=value;closed()}
 return {context,nodes,posts,answer};
}
(async()=>{
 let a=setup(js,{cancelled:true,can_cancel:false,comments:[]});
 assert.strictEqual(a.nodes.cancelTicketButton.style.display,'block');
 assert.strictEqual(a.nodes.fortuneText.textContent,vm.runInContext('data.fortune',a.context));
 a.context.setTicketLang('tr');assert.strictEqual(a.nodes.fortuneText.textContent,vm.runInContext('data.fortune_tr',a.context));a.context.setTicketLang('ru');
 const refused=a.context.cancelTicket();a.answer('no');await refused;assert.strictEqual(a.posts.length,0);
 const confirmed=a.context.cancelTicket();a.answer('yes');await confirmed;assert.deepStrictEqual(a.posts,[{confirm:true,leg_id:null}]);
 assert.strictEqual(a.nodes.ok.textContent,'БРОНЬ ОТМЕНЕНА');
 assert.strictEqual(a.nodes.qrTools.style.display,'none');
 assert.strictEqual(a.nodes.cancelTicketButton.style.display,'none');
 let b=setup(js,{cancelled:true,can_cancel:false,comments:[]});
 await b.context.refreshComments();
 assert.strictEqual(b.nodes.ok.textContent,'БРОНЬ ОТМЕНЕНА');
 assert.strictEqual(b.nodes.qrTools.style.display,'none');
 const started=js.replace('"can_cancel": true','"can_cancel": false');
 assert.notStrictEqual(started,js);
 let c=setup(started,{});
 assert.strictEqual(c.nodes.cancelTicketButton.style.display,'none');
 assert(c.nodes.cancelNote.textContent.includes('Все рейсы уже отправились'));
 console.log('PASS: passenger cancellation UI, dispatcher cancellation refresh and departure lock');
})().catch(e=>{console.error(e);process.exit(1)});
