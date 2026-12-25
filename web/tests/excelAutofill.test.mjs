import test from 'node:test';
import assert from 'node:assert/strict';
import { buildSelectedAutofillRows, pickBestSheet } from '../src/excelAutofill.ts';

test('pickBestSheet selects the worksheet with highest active key overlap', () => {
  const sheets = [
    {
      name: 'Summary',
      header_rows: [1],
      first_data_row: 2,
      last_populated_row: 5,
      next_data_row: 6,
      reported_ssa_formula_offset: null,
      mapped_columns: [{ key: 'batch_no', label: '批号', column: 'A', header_text: '批号', header_row: 1 }],
    },
    {
      name: 'Detail',
      header_rows: [4, 19],
      first_data_row: 20,
      last_populated_row: 259,
      next_data_row: 260,
      reported_ssa_formula_offset: -0.5,
      mapped_columns: [
        { key: 'batch_no', label: '批号', column: 'D', header_text: '批次', header_row: 19 },
        { key: 'd10', label: 'D10', column: 'H', header_text: 'D10', header_row: 4 },
        { key: 'ssa', label: '比表面积', column: 'M', header_text: '比表面积', header_row: 4 },
      ],
    },
  ];
  assert.equal(pickBestSheet(sheets, new Set(['d10', 'ssa'])), 'Detail');
  assert.equal(pickBestSheet([], new Set(['d10'])), '');
});

test('buildSelectedAutofillRows keeps only selected non-empty rows', () => {
  const rows = [
    { selected: true, values: { d10: '8.12', ssa: '2.55' } },
    { selected: false, values: { d10: '9.00' } },
    { selected: true, values: { d10: '   ' } },
  ];
  assert.deepEqual(buildSelectedAutofillRows(rows), [{ d10: '8.12', ssa: '2.55' }]);
});
