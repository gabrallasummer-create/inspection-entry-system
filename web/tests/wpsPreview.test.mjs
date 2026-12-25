import test from 'node:test';
import assert from 'node:assert/strict';
import { parseConfirmedWpsPlanReceipt, parseWpsPlanReceipt, validateWpsPreview } from '../src/wpsPreview.ts';

function fixture() {
  const view = {
    batch_id: 'synthetic', data_confirmed: true, revision: 2, digest: 'a'.repeat(64), detection_date: '2026-01-15',
    identity: { production_date: '2026-01-13', package_no: '000123', batch_no: 'B-1', target_sheet: '示例DEMO-A-350' },
    fields: [{ field_id: 'f1', normalized_value: '1.00e1', unit: 'm²/g', qualifier: 'none', uncertainty: null, needs_review: false }],
  };
  const plan = {
    batch_id: view.batch_id, review_revision: view.revision, review_digest: view.digest,
    plan_digest: 'b'.repeat(64), detection_date: view.detection_date,
    target: { file_id: 'DEMO_FILE_ID_001', sheet_id: '102', sheet_name: view.identity.target_sheet },
    field_columns: { f1: 'M' },
    cells: [
      { column: 'A', title: '生产日期', kind: 'date', value: '2026-01-13' },
      { column: 'C', title: '包号', kind: 'text', value: '000123' },
      { column: 'D', title: '批号', kind: 'text', value: 'B-1' },
      { column: 'M', title: '比表', kind: 'decimal', value: '10', unit: 'm²/g', source_field_id: 'f1' },
      { column: 'N', title: '报告比表', kind: 'derived', value: '9.5', unit: 'm²/g', source_field_id: 'f1', derivation: 'M - 0.5' },
    ],
    mapping_complete: true, execution_eligible: false, quality_release: false,
    omitted_field_ids: [], issues: [], execution_blockers: ['LIVE_LAYOUT_AND_FORMULAS_RECHECK_REQUIRED'],
    available_columns: [{ column: 'M', title: '比表', unit: 'm²/g' }],
  };
  return { view, plan, bindings: { f1: 'M' } };
}

test('accepts exact decimal preview, distinct dates and leading zeros', () => {
  const { view, plan, bindings } = fixture();
  assert.equal(validateWpsPreview(plan, view, bindings), true);
});

const invalid = {
  'wrong mapped column': p => { p.cells[3].column = 'R'; },
  'wrong source': p => { p.cells[3].source_field_id = 'other'; },
  'duplicate cells': p => { p.cells.push(p.cells[3]); },
  'duplicate available columns': p => { p.available_columns.push(p.available_columns[0]); },
  'wrong identity': p => { p.cells[1].value = '123'; },
  'detection date substituted': p => { p.cells[0].value = '2026-01-15'; },
  'wrong measurement': p => { p.cells[3].value = '11'; },
  'wrong measurement title': p => { p.cells[3].title = '其他项目'; },
  'wrong file': p => { p.target.file_id = 'other'; },
  'wrong sheet ID': p => { p.target.sheet_id = '47'; },
  'wrong unit': p => { p.cells[3].unit = '%'; },
  'wrong derived source': p => { p.cells[4].source_field_id = 'other'; },
  'wrong derived value': p => { p.cells[4].value = '9.6'; },
  'nonfinite value': p => { p.cells[4].value = 'NaN'; },
  'oversized exponent': p => { p.cells[4].value = '1e999999'; },
  'missing derived cell': p => { p.cells.pop(); },
  'missing identity': p => { p.cells.shift(); },
  'missing measurement pair': p => { p.cells.splice(3, 2); },
  'wrong review digest': p => { p.review_digest = 'c'.repeat(64); },
  'execution falsely enabled': p => { p.execution_eligible = true; },
  'false quality release': p => { p.quality_release = true; },
};
for (const [name, alter] of Object.entries(invalid)) {
  test(`rejects ${name}`, () => {
    const { view, plan, bindings } = fixture();
    alter(plan);
    assert.equal(validateWpsPreview(plan, view, bindings), false);
  });
}

test('blank only allowed with explicit missing provenance', () => {
  const { view, plan, bindings } = fixture();
  view.fields[0].normalized_value = null;
  plan.cells.splice(3, 2);
  plan.omitted_field_ids = ['f1'];
  assert.equal(validateWpsPreview(plan, view, bindings), false);
  view.fields[0].missing_result = true;
  assert.equal(validateWpsPreview(plan, view, bindings), true);
});

test('initial unmapped preview is accepted only as incomplete', () => {
  const { view, plan } = fixture();
  plan.field_columns = {};
  plan.cells.splice(3, 2);
  plan.mapping_complete = false;
  plan.issues = [{ code: 'FIELD_MAPPING_REQUIRED', field_id: 'f1' }];
  assert.equal(validateWpsPreview(plan, view, {}), true);
});

test('derivation does not round long decimals through binary floats', () => {
  const { view, plan, bindings } = fixture();
  view.fields[0].normalized_value = '10.123456789012345678901234567890';
  plan.cells[3].value = view.fields[0].normalized_value;
  plan.cells[4].value = '9.623456789012345678901234567890';
  assert.equal(validateWpsPreview(plan, view, bindings), true);
  plan.cells[4].value = '9.623456789012345678901234567891';
  assert.equal(validateWpsPreview(plan, view, bindings), false);
});


for (const reserved of ['A', 'B', 'C', 'D', 'E', 'F', 'N', 'AL', 'AZ']) {
  test(`rejects reserved or unverified measurement column ${reserved}`, () => {
    const { view, plan } = fixture();
    plan.field_columns = {};
    plan.cells.splice(3, 2);
    plan.available_columns.push({ column: reserved, title: 'untrusted', unit: '%' });
    plan.mapping_complete = false;
    plan.issues = [{ code: 'FIELD_MAPPING_REQUIRED', field_id: 'f1' }];
    assert.equal(validateWpsPreview(plan, view, {}), false);
  });
}

test('rejects invalid uncertainty even if a numeric value remains', () => {
  const { view, plan, bindings } = fixture();
  view.fields[0].uncertainty_invalid = true;
  assert.equal(validateWpsPreview(plan, view, bindings), false);
});


function receiptFixture() {
  const { view, plan } = fixture();
  return { view, receipt: {
    plan_id: 2, previous_plan_id: 1, review_digest: plan.review_digest,
    plan_digest: plan.plan_digest, status: 'current', plan,
    actor: 'operator', trace_id: 'trace', confirmed_at: '2026-11-13T12:00:00',
    execution_eligible: false, quality_release: false,
  } };
}

test('current receipt restores only the matching complete preview', () => {
  const { view, receipt } = receiptFixture();
  assert.deepEqual(parseWpsPlanReceipt(receipt, view), receipt);
});

test('stale receipt hides all historical preview values', () => {
  const { view, receipt } = receiptFixture();
  view.digest = 'c'.repeat(64);
  receipt.status = 'stale_review';
  const result = parseWpsPlanReceipt(receipt, view);
  assert.equal(result.status, 'stale_review');
  assert.equal(result.plan, null);
  assert.equal(result.plan_id, 2);
});

const invalidReceipts = {
  'stale response claiming current': r => { r.review_digest = r.plan.review_digest = 'c'.repeat(64); },
  'wrong batch history': r => { r.plan.batch_id = 'other'; },
  'wrong nested digest': r => { r.plan.plan_digest = 'c'.repeat(64); },
  'unconfirmed mapping': r => { r.plan.mapping_complete = false; },
  'wrong saved cell': r => { r.plan.cells[0].value = '2026-01-15'; },
  'invalid predecessor': r => { r.previous_plan_id = 3; },
  'unsafe integer ID': r => { r.plan_id = Number.MAX_SAFE_INTEGER + 1; },
  'false write permission': r => { r.execution_eligible = true; },
};
for (const [name, alter] of Object.entries(invalidReceipts)) {
  test(`rejects plan receipt with ${name}`, () => {
    const { view, receipt } = receiptFixture();
    alter(receipt);
    assert.equal(parseWpsPlanReceipt(receipt, view), null);
  });
}


test('confirmation receipt must match submitted columns, not just echo its digest', () => {
  const { view, receipt } = receiptFixture();
  view.fields[0].unit = '%';
  receipt.plan.cells.pop();
  receipt.plan.cells[3] = { column: 'Q', title: '灰分', kind: 'decimal', value: '10', unit: '%', source_field_id: 'f1' };
  receipt.plan.field_columns = { f1: 'Q' };
  receipt.plan.available_columns = [{ column: 'Q', title: '灰分', unit: '%' }, { column: 'R', title: '水分', unit: '%' }];
  const submitted = JSON.parse(JSON.stringify(receipt.plan));
  assert.notEqual(parseConfirmedWpsPlanReceipt(receipt, view, submitted, 1), null);
  receipt.plan.field_columns = { f1: 'R' };
  receipt.plan.cells[3].column = 'R';
  receipt.plan.cells[3].title = '水分';
  assert.notEqual(parseWpsPlanReceipt(receipt, view), null); // A coherent plan on its own.
  assert.equal(parseConfirmedWpsPlanReceipt(receipt, view, submitted, 1), null);
});

test('confirmation checks predecessor and accepts the exact current replay', () => {
  const { view, receipt } = receiptFixture();
  assert.notEqual(parseConfirmedWpsPlanReceipt(receipt, view, receipt.plan, 1), null);
  assert.notEqual(parseConfirmedWpsPlanReceipt(receipt, view, receipt.plan, 2), null);
  assert.equal(parseConfirmedWpsPlanReceipt(receipt, view, receipt.plan, null), null);
});
