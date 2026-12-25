import { test } from 'node:test';
import assert from 'node:assert/strict';
import { prefillStandardDraft, standardItems } from '../src/standardDraftCopy.ts';

const customer = {
  field_code: 'sieve_copper', item_name: '客户筛上物铜', standard_kind: 'customer',
  semantic: 'measurement', unit: 'ppb', lower: '0001.20', upper: null,
  lower_closed: false, upper_closed: true,
};
const internal = {
  ...customer, item_name: '内控筛上物铜', standard_kind: 'internal', unit: 'ppm',
  lower: null, upper: '0.00120000000000001', upper_closed: false,
};
const draft = (items = [customer, internal]) => ({
  draft_id: 'original', model_id: 'test-model', version_name: '待确认草稿',
  effective_from: null, effective_to: null, status: 'draft', items,
});

test('round trips both standard items with exact bounds, names, units and open ends', () => {
  const original = draft();
  const result = prefillStandardDraft(original);
  assert.ok(result);
  assert.deepEqual(standardItems(result), [customer, internal]);
  result[0].internal.upper = '0.002';
  assert.equal(original.items[1].upper, '0.00120000000000001');
  assert.equal(standardItems(result)[1].upper, '0.002');
});

test('uses the common editor unit when no internal override is needed', () => {
  const sameUnit = {...internal, unit: customer.unit};
  const result = prefillStandardDraft(draft([customer, sameUnit]));
  assert.ok(result);
  assert.equal(result[0].internalUnit, null);
  assert.deepEqual(standardItems(result), [customer, sameUnit]);
});

test('does not copy drafts whose items or dates cannot be represented', () => {
  for (const value of [
    draft([]), draft([customer]), draft([customer, customer, internal]),
    draft([customer, {...internal, semantic: 'moisture'}]),
    draft([customer, {...internal, upper: 5}]),
    {...draft(), status: 'effective'},
    {...draft(), effective_from: '2026-02-30'},
    {...draft(), effective_from: '0000-01-01'},
    {...draft(), effective_to: '2026-01-01'},
  ]) assert.equal(prefillStandardDraft(value), null);
});
