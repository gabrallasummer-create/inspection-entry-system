import {test} from 'node:test';
import assert from 'node:assert/strict';
import {canConfirmCandidate, candidateInput, candidateIssue, confirmationReceipt} from '../src/manualCandidateUi.ts';
const list={revision:3,fields:[{field_id:'a',name:'粒度',value:'0',unit:null,bbox:{x:0,y:0,width:1,height:1},source:'manual'}]};
const blank=()=>({model:'',sheet:'',detection:'',production:'',batch:'',package:'',singlePackage:false,columns:{}});
test('missing input remains null and production date is independently selected',()=>{
 const form=blank(); form.detection='2026-01-02'; form.package='000123';
 const result=candidateInput(list,form);
 assert.equal(result.production_date,null); assert.equal(result.detection_date,'2026-01-02');
 assert.equal(result.package_no,'000123'); assert.deepEqual(result.field_columns,{});
});
test('rejects whitespace and duplicated or foreign mappings',()=>{
 const form=blank(); form.batch=' '; assert.equal(candidateInput(list,form),null);
 form.batch=''; form.columns={foreign:'M'}; assert.equal(candidateInput(list,form),null);
 const two={...list,fields:[...list.fields,{...list.fields[0],field_id:'b'}]};
 form.columns={a:'M',b:'M'}; assert.equal(candidateInput(two,form),null);
});
test('unknown server issue is never silently hidden',()=>{
 assert.match(candidateIssue('UNKNOWN_ISSUE'),/UNKNOWN_ISSUE/);
 assert.match(candidateIssue('STANDARD_SELECTION_UNVERIFIED'),/标准/);
});

test('only known nonblocking issues allow human confirmation', () => {
  const issues = ['STANDARD_SELECTION_UNVERIFIED', 'MISSING_RESULT_REQUIRES_REVIEW'].map(code => ({code}));
  assert.equal(canConfirmCandidate(issues), true);
  for (const code of ['UNIT_CONFIRMATION_REQUIRED', 'FIELD_MAPPING_REQUIRED', 'UNKNOWN_ISSUE']) {
    assert.equal(canConfirmCandidate([...issues, {code}]), false);
  }
});

test('confirmation receipt must match this draft and candidate without granting execution', () => {
  const digest = 'd'.repeat(64);
  const receipt = {confirmation_id: 'a'.repeat(32), draft_id: 'draft', candidate_digest: digest,
    status: 'matches_current_context', replayed: true, review_confirmed: true,
    execution_eligible: false, quality_release: false};
  assert.deepEqual(confirmationReceipt(receipt, 'draft', digest),
    {confirmation_id: receipt.confirmation_id, status: 'matches_current_context'});
  for (const change of [{draft_id: 'another'}, {candidate_digest: 'old'},
    {execution_eligible: true}, {quality_release: true}, {status: 'context_changed'}]) {
    assert.equal(confirmationReceipt({...receipt, ...change}, 'draft', digest), null);
  }
  assert.equal(confirmationReceipt({...receipt, status: 'context_changed', review_confirmed: false},
    'draft', digest)?.status, 'context_changed');
});
