const fs=require('fs'),vm=require('vm'),assert=require('assert/strict'),jsQR=require('../static/vendor/jsQR.js');
const [single,size,outbound,pair,width,height,returning]=process.argv.slice(2);
const source=fs.readFileSync(require('path').join(__dirname,'../static/scanner.html'),'utf8');
const decoder=source.slice(source.indexOf('function readLocalCodes('),source.indexOf('async function startCamera('));
const context=vm.createContext({jsQR});
vm.runInContext(decoder,context);
const frame=(file,w,h)=>context.singleFrameResult(context.readLocalCodes(new Uint8ClampedArray(fs.readFileSync(file)),+w,+h));
assert.equal(frame(single,size,size).value,outbound);
assert.equal(frame(pair,width,height).multiple,true,'jsQR must inspect a second symbol');
assert.equal(context.singleFrameResult([outbound,returning]).value,null);
let warning,recordings=0;
Object.assign(context,{checkSerial:1,stream:{},scanning:true,video:{readyState:2},
 detector:{detect:async()=>[{rawValue:outbound},{rawValue:returning}]},
 performance:{now:()=>0},clearResult(){},showVerification:x=>{warning=x},verifyCode:()=>{recordings++}});
(async()=>{
 await context.readFrame();
 assert.equal(warning.reason,'one_qr','Detector must prompt for one ticket');
 assert.equal(recordings,0);
 console.log('PASS: camera decoder accepts one real QR and rejects multiple tickets via jsQR and native detection');
})().catch(e=>{console.error(e);process.exitCode=1});
