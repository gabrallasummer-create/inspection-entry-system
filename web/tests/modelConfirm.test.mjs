import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  catalogOptionMatches,
  effectiveIdentitySelection,
  splitHighlightSegments,
} from '../src/modelConfirmLogic.ts';

test('uses a chosen candidate for both effective identity fields', () => {
  assert.deepEqual(
    effectiveIdentitySelection({ model_id: 'candidate', target_sheet: '示例DEMO-A-500' }, '', ''),
    { model: 'candidate', sheet: '示例DEMO-A-500' },
  );
  assert.deepEqual(effectiveIdentitySelection(null, 'manual-model', 'manual-sheet'), {
    model: 'manual-model', sheet: 'manual-sheet',
  });
});

test('splits matching evidence into highlight segments and preserves unmatched text', () => {
  assert.deepEqual(splitHighlightSegments('型号 DEMO-A-500 复核', 'DEMO-A-500'), [
    { text: '型号 ', highlighted: false },
    { text: 'DEMO-A-500', highlighted: true },
    { text: ' 复核', highlighted: false },
  ]);
  assert.deepEqual(splitHighlightSegments('原始证据', 'missing'), [
    { text: '原始证据', highlighted: false },
  ]);
});

test('filters catalog labels case-insensitively and trims the search input', () => {
  assert.equal(catalogOptionMatches(' demo-a-500 ', '型号 DEMO-A-500'), true);
  assert.equal(catalogOptionMatches('demo-b', '型号 DEMO-A-500'), false);
  assert.equal(catalogOptionMatches('anything', null), false);
});
