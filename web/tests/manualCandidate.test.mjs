import { test } from 'node:test';
import assert from 'node:assert/strict';
import { parseManualCatalog, parseManualCandidate, expectedManualColumns } from '../src/manualCandidate.ts';

import { parseManualWpsPreview } from '../src/manualWpsPreview.ts';

const draft = {draft_id:'a'.repeat(32),source_sha256:'b'.repeat(64),width:100,height:80,revision:0,status:'manual_draft',execution_eligible:false,quality_release:false,image_url:'/api/v1/manual-scans/'+'a'.repeat(32)+'/image'};
const names=['示例DEMO-A-500','示例DEMO-A-350','示例DEMO-B-500','示例DEMO-B-450'];
const flags={review_confirmed:false,execution_eligible:false,quality_release:false};
const catalog=()=>({draft_id:draft.draft_id,draft_revision:1,models:[{model_id:'model',model_code:'DEMO-A-500',name:'test',effective_from:'2024-01-01',effective_to:null}],sheets:names.map(sheet_name=>({sheet_name,columns:expectedManualColumns(sheet_name)})),...flags});
const field={field_id:'c'.repeat(32),name:'比表面积',value:'0',unit:'m²/g',bbox:{x:1,y:2,width:10,height:12},source:'manual'};
const list={revision:1,fields:[field]};
const input={expected_revision:1,model_id:'model',target_sheet:names[0],detection_date:'2026-01-01',production_date:'2025-12-31',batch_no:'batch',package_no:'000123',single_package_confirmed:true,field_columns:{[field.field_id]:'M'}};
const candidate=()=>({candidate_version:'manual-review-candidate-v1',owner_user_id:'owner',draft_id:draft.draft_id,draft_revision:1,image_sha256:draft.source_sha256,image_size:{width:100,height:80},candidate_digest:'d'.repeat(64),identity:{model_id:input.model_id,target_sheet:input.target_sheet,detection_date:input.detection_date,production_date:input.production_date,batch_no:'batch',package_no:'000123',single_package_confirmed:true},fields:[JSON.parse(JSON.stringify(field))],model_context:{model_id:'model',code:'DEMO-A-500',status:'enabled',effective_from:'2024-01-01',effective_to:null,updated_at:'2026-01-01'},target_context:{file_id:'DEMO_FILE_ID_001',sheet_name:names[0],sheet_id:'46',identity_header_row:18,first_data_row:19,metals_start_column:21,preview_version:'legacy-four-sheet-preview-v1'},column_context:[{field_id:field.field_id,column:'M',title:'比表面积',unit:'m²/g'}],field_columns:{...input.field_columns},issues:[{code:'STANDARD_SELECTION_UNVERIFIED'}],...flags});

test('catalog is owner draft bound and contains exactly four distinct sheets',()=>{
  assert.ok(parseManualCatalog(catalog(),draft));
  const wrong=catalog(); wrong.draft_id='f'.repeat(32); assert.equal(parseManualCatalog(wrong,draft),null);
  const duplicate=catalog(); duplicate.sheets[1]=duplicate.sheets[0]; assert.equal(parseManualCatalog(duplicate,draft),null);
  const wrongCol=catalog(); wrongCol.sheets[0].columns[0]={column:'A',title:'生产日期',unit:'um'}; assert.equal(parseManualCatalog(wrongCol,draft),null);
  const claimed=catalog(); claimed.execution_eligible=true; assert.equal(parseManualCatalog(claimed,draft),null);
});
test('candidate binds date, field values, image, revision and mappings',()=>{
  assert.ok(parseManualCandidate(candidate(),draft,list,input,'owner',catalog()));
  for (const mutate of [v=>v.identity.production_date=v.identity.detection_date,v=>v.draft_revision=2,
    v=>v.model_context.status='disabled',v=>v.owner_user_id='other',v=>v.image_sha256='e'.repeat(64),v=>v.fields[0].value='1',v=>v.fields[0].bbox.x=2,
    v=>v.field_columns[field.field_id]='N',v=>v.column_context[0].title='错误',v=>v.target_context.sheet_id='102',v=>v.issues=[],v=>v.quality_release=true]) {
    const changed=candidate(); mutate(changed); assert.equal(parseManualCandidate(changed,draft,list,input,'owner',catalog()),null);
  }
});


test('requires numerical review for exponent and precision overflow',()=>{
  for (const value of ['1e99','1'.repeat(33)]) {
    const f={...field,value}; const l={revision:1,fields:[f]}; const c=candidate(); c.fields[0].value=value;
    assert.equal(parseManualCandidate(c,draft,l,input,'owner',catalog()),null);
    c.issues.push({code:'MEASUREMENT_REVIEW_REQUIRED',field_id:field.field_id});
    assert.ok(parseManualCandidate(c,draft,l,input,'owner',catalog()));
  }
});


test('rejects foreign field mapping and unvalidated catalog',()=>{
  const foreign={...input,field_columns:{['f'.repeat(32)]:'M'}};
  const c=candidate(); c.field_columns={...foreign.field_columns};
  c.column_context=[{field_id:'f'.repeat(32),column:'M',title:'比表面积',unit:'m²/g'}];
  c.issues.push({code:'FIELD_MAPPING_REQUIRED',field_id:field.field_id});
  assert.equal(parseManualCandidate(c,draft,list,foreign,'owner',catalog()),null);
  const invalid=catalog(); invalid.sheets[0].columns[0].title='wrong';
  assert.equal(parseManualCandidate(candidate(),draft,list,input,'owner',invalid),null);
});

test('requires identity and field blockers when inputs are missing',()=>{
  const missing={...input,model_id:null,target_sheet:null,detection_date:null,production_date:null,batch_no:null,package_no:null,single_package_confirmed:false,field_columns:{}};
  const raw=candidate(); raw.identity={model_id:null,target_sheet:null,detection_date:null,production_date:null,batch_no:null,package_no:null,single_package_confirmed:false}; raw.model_context=null; raw.target_context=null; raw.column_context=[]; raw.field_columns={};
  assert.equal(parseManualCandidate(raw,draft,list,missing,'owner',catalog()),null);
  raw.issues=['STANDARD_SELECTION_UNVERIFIED','TARGET_SHEET_REQUIRED','DETECTION_DATE_REQUIRED','PRODUCTION_DATE_REQUIRED','BATCH_NO_REQUIRED','PACKAGE_NO_REQUIRED','SINGLE_PACKAGE_CONFIRMATION_REQUIRED','MODEL_IDENTITY_UNAVAILABLE'].map(code=>({code}));
  raw.issues.push({code:'FIELD_MAPPING_REQUIRED',field_id:field.field_id});
  assert.ok(parseManualCandidate(raw,draft,list,missing,'owner',catalog()));
  raw.issues=raw.issues.filter(i=>i.code!=='FIELD_MAPPING_REQUIRED');
  assert.equal(parseManualCandidate(raw,draft,list,missing,'owner',catalog()),null);
});

test('changed unit and missing measurement require explicit issues',()=>{
  const modified={...field,value:null,unit:null}; const changedList={revision:1,fields:[modified]};
  const raw=candidate(); raw.fields=[modified];
  assert.equal(parseManualCandidate(raw,draft,changedList,input,'owner',catalog()),null);
  raw.issues.push({code:'MISSING_RESULT_REQUIRES_REVIEW',field_id:field.field_id}, {code:'UNIT_CONFIRMATION_REQUIRED',field_id:field.field_id});
  assert.ok(parseManualCandidate(raw,draft,changedList,input,'owner',catalog()));
});

const confirmation = {confirmation_id:'a'.repeat(32),status:'matches_current_context'};
const preview = () => {
  const c = candidate();
  const evidence = {unit:field.unit,bbox:{...field.bbox},source_field_id:field.field_id,source:'manual'};
  return {
    preview_version:'manual-four-sheet-preview-v1',draft_id:draft.draft_id,draft_revision:list.revision,
    confirmation_id:confirmation.confirmation_id,candidate_digest:c.candidate_digest,image_sha256:draft.source_sha256,
    image_size:c.image_size,plan_digest:'e'.repeat(64),judgment_status:'not_evaluated',
    execution_eligible:false,quality_release:false,target:c.target_context,field_columns:c.field_columns,
    detection_date:input.detection_date,omitted_field_ids:[],issues:c.issues,
    cells:[
      {column:'A',title:'生产日期',kind:'date',value:input.production_date},
      {column:'C',title:'序号（包号）',kind:'text',value:input.package_no},
      {column:'D',title:'批次',kind:'text',value:input.batch_no},
      {column:'M',title:'比表面积',kind:'decimal',value:'0',...evidence},
      {column:'N',title:'报告比表',kind:'derived',value:'-0.5',derivation:'M - 0.5',...evidence},
    ],
  };
};

test('confirmed preview verifies receipt, target, identity, source and execution status',()=>{
  const read = raw => parseManualWpsPreview(raw,draft,list,input,candidate(),confirmation);
  assert.ok(read(preview()));
  for (const mutate of [
    v=>v.confirmation_id='b'.repeat(32), v=>v.candidate_digest='b'.repeat(64), v=>v.draft_revision=2,
    v=>v.image_size.width++, v=>v.target.sheet_id='102', v=>v.cells[0].value=input.detection_date,
    v=>v.cells[1].value='123', v=>v.cells[3].bbox={...field.bbox,x:9}, v=>v.cells[3].source='ocr',
    v=>v.cells[3].value='1', v=>v.cells[4].value='0.5', v=>v.cells.pop(), v=>v.cells.push(v.cells[0]),
    v=>v.issues=[], v=>v.execution_eligible=true, v=>v.quality_release=true,
  ]) {
    const raw=preview(); mutate(raw); assert.equal(read(raw),null);
  }
  assert.equal(parseManualWpsPreview(preview(),draft,list,input,candidate(),
    {...confirmation,status:'context_changed'}),null);
});

test('confirmed preview preserves missing measurements and checks precise subtraction',()=>{
  const missing={...list,fields:[{...field,value:null}]};
  const raw=preview();
  raw.cells=raw.cells.slice(0,3); raw.omitted_field_ids=[field.field_id];
  const c=candidate();
  c.issues.push({code:'MISSING_RESULT_REQUIRES_REVIEW',field_id:field.field_id});
  raw.issues=c.issues;
  assert.equal(parseManualWpsPreview(raw,draft,missing,input,c,confirmation)?.cells.length,3);
  raw.cells.push(...preview().cells.slice(3));
  assert.equal(parseManualWpsPreview(raw,draft,missing,input,c,confirmation),null);

  const precise={...list,fields:[{...field,value:'0.5000000000000000000000000000001'}]};
  const exact=preview();
  exact.cells[3].value=precise.fields[0].value;
  exact.cells[4].value='0.0000000000000000000000000000001';
  assert.ok(parseManualWpsPreview(exact,draft,precise,input,candidate(),confirmation));
  exact.cells[4].value='0';
  assert.equal(parseManualWpsPreview(exact,draft,precise,input,candidate(),confirmation),null);
});
