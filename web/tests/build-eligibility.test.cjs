const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict'),test=require('node:test'),path=require('node:path');
const root=path.join(__dirname,'..');
const common=fs.readFileSync(path.join(root,'common.js'),'utf8');
const helper=common.slice(common.indexOf('function isGraftioEquipment(p)'),common.indexOf('// Only the control queues'));
const app=fs.readFileSync(path.join(root,'app.js'),'utf8');
const handler=app.slice(app.indexOf('function positionBuildBlock('),app.indexOf('const DOCUMENT_OUTPUTS ='));

/** Create a priced-source exception with explicit immutable source identity. */
function row() {
  return {
    number:1, name:'Cabinet', type_mark:'G1', unit:'шт', qty:1, offers:[], _researchStatus:'partial',
    source_evidence:{reader:'native_pdf', cells:{maker:'Графтио',model:'G1',article:'',number:'1',name:'Cabinet'}},
  };
}

/** Run the actual local build click through minimal editor and network boundaries. */
async function run(position, ok=true) {
  const elements={}, requests=[], statuses=[], confirms=[];
  const ctx={
    positions:[position], sourceOutcomes:[{status:'done'}],
    buildState:'idle', buildEpoch:0, buildReportSnapshot:null, activeResearchJob:'',
    $:id=>elements[id]??={value:id==='objectName'?'Object':'',style:{},replaceChildren(){}},
    reviewPending:()=>false, reviewUncertain:()=>false, positionAlternatives:()=>({}),
    confirm:message=>{confirms.push(message);return true;},
    fetch:async(_url,options)=>{
      requests.push(JSON.parse(options.body));
      return {ok,json:async()=>ok?{job_id:'000000000001'}:{detail:'Three independent sources required'}};
    },
    requireOk:async(response)=>{
      if (!response.ok) throw new Error((await response.json()).detail);
      return response;
    },
    engineUrl:()=>'', remoteCommands:()=>false, showWorkflowStage:()=>{},
    setStatus:(...status)=>statuses.push(status), pollJob:()=>{},
  };
  vm.createContext(ctx);
  vm.runInContext(helper+'\n'+handler,ctx);
  await elements.buildBtn.onclick();
  return {requests,statuses,confirms};
}
test('source-bound own equipment can submit truthful missing price',async()=>{const r=await run(row());assert.equal(r.requests.length,1);assert.equal(r.requests[0].positions[0].offers.length,0);});
test('forged own source identity is never exempt',async()=>{for(const change of [p=>p.source_evidence.reader='manual',p=>p.source_evidence.cells.maker='Other',p=>p.source_evidence.cells.model='Other',p=>p.source_evidence.cells.number='2',p=>p.source_evidence.cells.name='Other',p=>p.source_evidence.cells.article=null]){const p=row();change(p);assert.equal((await run(p)).requests.length,0);}});
test('ordinary unpriced row stays blocked',async()=>{const p=row();delete p.source_evidence;assert.equal((await run(p)).requests.length,0);});
test('ordinary partial row delegates independent-source qualification to server',async()=>{const p=row();delete p.source_evidence;p.offers=[{price_with_vat:100},{price_with_vat:200},{price_with_vat:300}];const r=await run(p);assert.equal(r.requests.length,1);assert.equal(r.confirms.length,0);});
test('unique letter exception reaches server without invented minimum count',async()=>{const p=row();delete p.source_evidence;p.is_unique=true;p.offers=[{price_with_vat:100,from_letter:true}];assert.equal((await run(p)).requests.length,1);});
test('server remains authoritative for inadequate independent sources',async()=>{const p=row();delete p.source_evidence;p.offers=[{price_with_vat:100}];const r=await run(p,false);assert.equal(r.requests.length,1);assert.equal(r.confirms.length,0);assert.match(r.statuses.at(-1)[1],/Three independent/);});
