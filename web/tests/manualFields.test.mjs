import test from 'node:test';
import assert from 'node:assert/strict';
import { boxFromPoints, parseManualFields, parseManualFieldReceipt } from '../src/manualFields.ts';

const id = 'a'.repeat(32);
const field = { field_id:id, name:'测试', value:null, unit:null, bbox:{x:1,y:2,width:3,height:4}, source:'manual' };
test('recognizes only bounded manual fields and unique IDs', () => {
  assert.deepEqual(parseManualFields({revision:1, fields:[field]},10,10)?.fields,[field]);
  assert.equal(parseManualFields({revision:1,fields:[field,field]},10,10),null);
  for (const change of [{ source:'ocr' },{ name:'' },{ unit:'' },{ bbox:{x:9,y:2,width:3,height:4} },
    { bbox:{x:NaN,y:2,width:3,height:4} }, { field_id:'invalid' }]) {
    assert.equal(parseManualFields({revision:1,fields:[{...field,...change}]},10,10),null);
  }
});
test('preserves zero values, empty unit and correct receipts', () => {
  assert.equal(parseManualFields({revision:1,fields:[{...field,value:'0'}]},10,10)?.fields[0].value,'0');
  const receipt = {field_id:id,revision:2,current_revision:3,replayed:true,execution_eligible:false};
  assert.deepEqual(parseManualFieldReceipt(receipt,1,id),receipt);
  for (const change of [{revision:3},{current_revision:1},{execution_eligible:true},{field_id:'b'.repeat(32)}]) {
    assert.equal(parseManualFieldReceipt({...receipt,...change},1,id),null);
  }
});
test('normalizes reverse dragging and clips to image dimensions', () => {
  assert.deepEqual(boxFromPoints(7,8,2,3,10,10),{x:2,y:3,width:5,height:5});
  assert.deepEqual(boxFromPoints(-5,-5,12,12,10,10),{x:0,y:0,width:10,height:10});
  assert.equal(boxFromPoints(1,1,1,2,10,10),null);
  assert.equal(boxFromPoints(1,1,2,2,0,10),null);
});

test('a refresh after an unknown save warns that prior request may still commit', async () => {
  const { manualReloadNotice } = await import('../src/manualFields.ts');
  const uncertain = manualReloadNotice(true);
  assert.match(uncertain, /仍未知/);
  assert.match(uncertain, /可能稍后完成/);
  assert.match(uncertain, /版本冲突/);
  assert.doesNotMatch(manualReloadNotice(false), /仍未知/);
});

test('unresolved operations survive unrelated refresh and resolve only by matching key', async () => {
  const { addUnresolved, resolveUnresolved } = await import('../src/manualFields.ts');
  let unknown = addUnresolved([], 'key-1');
  unknown = addUnresolved(unknown, 'key-1');
  unknown = addUnresolved(unknown, 'key-2');
  assert.deepEqual(unknown, ['key-1', 'key-2']);
  assert.deepEqual(resolveUnresolved(unknown, 'other'), unknown);
  assert.deepEqual(resolveUnresolved(unknown, 'key-2'), ['key-1']);
  assert.deepEqual(resolveUnresolved(['key-1'], 'key-1'), []);
});
