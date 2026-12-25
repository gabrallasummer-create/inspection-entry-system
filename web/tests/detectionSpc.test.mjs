import assert from 'node:assert/strict';
import { registerHooks } from 'node:module';
import { test } from 'node:test';
import { URL, URLSearchParams } from 'node:url';

const { Response } = globalThis;
const source = new URL('../src/', import.meta.url).href;
const hooks = registerHooks({
  resolve(specifier, context, nextResolve) {
    if (context.parentURL?.startsWith(source) && /^\.\/\w+$/.test(specifier)) {
      return nextResolve(`${specifier}.ts`, context);
    }
    return nextResolve(specifier, context);
  },
});
const { getDetectionSpc } = await import('../src/api.ts');
hooks.deregister();

const input = {
  modelCode: ' SYN & A ', startDate: '2026-09-01', endDate: '2026-09-10',
  centerLine: ' -0.25 ', sigma: ' +1.5e-2 ', rules: [1, 2, 3, 4, 5, 6, 7, 8],
};
const series = {
  key: {
    spec_version: 'v1', spec_digest: 'a'.repeat(64), policy_version: 'policy',
    standard_kind: 'internal', spec_item_id: 'cu-id', item_code: 'cu',
    item_name: '铜', unit: 'ppm',
  },
  observation_count: 3,
  missing_count: 1,
  signals: [{ rule: 5, point_index: 3, start_index: 1, end_index: 3 }],
};
const result = {
  baseline_source: 'caller_explicit', sequence_order: 'batch_id_record_key',
  disclaimer: '试算基线由人工输入，生产接入前仍须核实采样顺序与控制基线。',
  rules: input.rules, excluded_items: 0, series: [series],
};

test('SPC submits all eight rules and preserves explicit decimal strings', async t => {
  const fetch = t.mock.method(globalThis, 'fetch', async (url, init) => {
    const [path, params] = url.split('?');
    assert.equal(path, '/api/v1/detection-results/spc');
    assert.equal(init.method ?? 'GET', 'GET');
    assert.equal(init.credentials, 'same-origin');
    assert.equal(init.cache, 'no-store');
    assert.deepEqual(Object.fromEntries(new URLSearchParams(params)), {
      question: '2026-09-01 至 2026-09-10 的全部检测记录', model_code: 'SYN & A',
      center_line: '-0.25', sigma: '+1.5e-2', rules: '1,2,3,4,5,6,7,8',
    });
    return Response.json(result);
  });
  assert.deepEqual(await getDetectionSpc(input), result);
  assert.equal(fetch.mock.callCount(), 1);
});

test('SPC sends only the rules left enabled and verifies the enabled set in the response', async t => {
  t.mock.method(globalThis, 'fetch', async url => {
    assert.equal(new URLSearchParams(url.split('?')[1]).get('rules'), '5,2,8');
    return Response.json({ ...result, rules: [2, 5, 8] });
  });
  assert.deepEqual((await getDetectionSpc({ ...input, rules: [5, 2, 8] })).rules, [2, 5, 8]);
});

test('SPC rejects invalid dates, baseline decimals, model and rule selection before fetching', async t => {
  const fetch = t.mock.method(globalThis, 'fetch', () => { throw new Error('unexpected fetch'); });
  for (const change of [
    { modelCode: ' ' }, { startDate: '2026-02-30' }, { startDate: '2026-09-11' },
    { endDate: '2027-09-02' }, { centerLine: '' }, { centerLine: 'NaN' },
    { centerLine: '1_000' }, { centerLine: '1e101' }, { sigma: 'Infinity' },
    { sigma: '0' }, { sigma: '-0' }, { sigma: '-1' }, { sigma: '0x1' }, { sigma: '1e-129' },
    { rules: [] }, { rules: [1, 1] }, { rules: [0] }, { rules: [9] }, { rules: [1.5] },
  ]) {
    await assert.rejects(getDetectionSpc({ ...input, ...change }), { code: 'DETECTION_SPC_INVALID' });
  }
  assert.equal(fetch.mock.callCount(), 0);
});

test('SPC rejects malformed response metadata, counts, series keys and signal indices', async t => {
  let response;
  t.mock.method(globalThis, 'fetch', async () => Response.json(response));
  for (response of [
    null, { ...result, baseline_source: 'spec_limits' }, { ...result, sequence_order: 'detection_date' },
    { ...result, disclaimer: '' }, { ...result, rules: [1, 5] }, { ...result, excluded_items: -1 },
    { ...result, series: [{ ...series, key: { ...series.key, unit: null } }] },
    { ...result, series: [{ ...series, missing_count: 0 }] },
    { ...result, series: [{ ...series, observation_count: '3' }] },
    ...[
      { rule: 9 }, { point_index: 2 }, { start_index: 2 }, { end_index: 4 },
    ].map(change => ({ ...result, series: [{ ...series, signals: [{ ...series.signals[0], ...change }] }] })),
  ]) {
    await assert.rejects(getDetectionSpc(input), { code: 'BAD_SPC_RESPONSE' });
  }
});
