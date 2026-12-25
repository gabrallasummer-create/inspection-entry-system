import test from 'node:test';
import assert from 'node:assert/strict';
import { parseBatchList } from '../src/batchList.ts';
import { parseJudgmentDiff } from '../src/judgmentDiff.ts';

test('validates recent batch list and rejects malformed rows', () => {
  const item = { batch_id: 'b1', status: 'done', status_label: 'done', detection_date: null,
    page_count: 2, created_at: '2026-01-01T00:00:00Z', created_by: 'operator' };
  assert.deepEqual(parseBatchList({ items: [item] }), { items: [item] });
  assert.equal(parseBatchList({ items: [{ ...item, page_count: -1 }] }), null);
  assert.equal(parseBatchList({}), null);
});

test('accepts only diffs for the requested batch and run pair', () => {
  const diff = { batch_id: 'b1', from_run_id: 'r1', to_run_id: 'r2', input: { input_change_scope: [] },
    spec_version_equal: true, spec_digest_equal: true, policy_version_equal: true,
    records: [], ambiguous_items: [], counts: [0, 0, 0, 0, 0] };
  assert.equal(parseJudgmentDiff(diff, 'b1', 'r1', 'r2')?.to_run_id, 'r2');
  assert.equal(parseJudgmentDiff(diff, 'b1', 'r2', 'r1'), null);
  assert.equal(parseJudgmentDiff({ ...diff, counts: [0, -1, 0, 0, 0] }, 'b1', 'r1', 'r2'), null);
});
