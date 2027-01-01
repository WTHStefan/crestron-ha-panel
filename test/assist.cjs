const t=require('fs').readFileSync(process.argv[2],'utf8');
const a=t.indexOf("  const lastPress = {}"), b=t.indexOf("  function callActive"), e=t.indexOf("\n  }\n",b)+5;
let now=1e6,timers=[],sent=[],calls=[],store={};
const D={now:()=>now}, st=(f,ms)=>timers.push([now+ms,f]);
const tick=(ms)=>{const end=now+ms; for(;;){timers.sort((x,y)=>x[0]-y[0]); if(!timers[0]||timers[0][0]>end)break; const [w,f]=timers.shift(); now=w; f();} now=end;};
const el={style:{}}, doc={createElement:()=>el,body:{append(){}}}, ss={setItem:(k,v)=>store[k]=v,getItem:k=>store[k]??null,removeItem:k=>delete store[k]};
const api=new Function('Date','setTimeout','document','window','BUTTONS','ENTITY','call','sessionStorage','CONFIG','updatePlayer',t.slice(a,e)+';return {pressed,incoming,callActive,isOff}')(
 D,st,doc,{CrComLib:{publishEvent:(_,n,v)=>v&&sent.push(n.replace('Csig.',''))}},['power','home','lights','up','down','microphone'],{button:x=>x},(x)=>{calls.push(x);sent.push('HA')},ss,{assist:true},()=>{});
const eq=(n,x,y)=>{if(x!==y)process.exitCode=1;console.log(x===y?'ok  ':'FAIL',n,x===y?'':`got ${x}`)}; const g=()=>{const r=sent.join();sent=[];return r};
const ON='All_Audio_On,System_Media_Unmute', OFF='All_Audio_Off,System_Media_Mute';
api.incoming(true); eq('unexpected call: nothing',g(),'');
api.pressed(5,'a'); eq('mute first, then HA',g(),OFF+',HA'); eq('safety net stored',!!store['tsw-assist-muted'],true);
tick(300); api.incoming(true); eq('answer',g(),'Answer'); api.callActive(true); eq('audio back when connected',g(),ON); eq('safety net empty',!!store['tsw-assist-muted'],false);
tick(3000); api.pressed(5,'a'); eq('stop: hang up, no HA',g(),'Hangup'); api.callActive(false); eq('no extra audio pulse',g(),''); tick(1000);
api.pressed(5,'a'); g(); tick(10200); eq('no call: audio back',g(),ON);
api.isOff['Csig.System_Media_Mute_fb']=true; api.pressed(5,'a'); eq('already muted stays untouched',g(),'All_Audio_Off,HA'); tick(300); api.incoming(true); g(); api.callActive(true); eq('only own mute restored',g(),'All_Audio_On');
