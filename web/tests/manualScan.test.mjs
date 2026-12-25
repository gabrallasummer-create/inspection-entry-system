import test from 'node:test';
import assert from 'node:assert/strict';
import { parseManualDraft } from '../src/manualScan.ts';

const id = 'a'.repeat(32);
const sha = 'b'.repeat(64);
const draft = { draft_id: id, source_sha256: sha, width: 3, height: 2, revision: 0,
  status: 'manual_draft', execution_eligible: false, quality_release: false,
  image_url: `/api/v1/manual-scans/${id}/image` };

test('accepts only matching owned draft and image path', () => {
  assert.deepEqual(parseManualDraft(draft, id, sha), draft);
  assert.equal(parseManualDraft(draft, 'c'.repeat(32)), null);
  assert.equal(parseManualDraft(draft, id, 'c'.repeat(64)), null);
  assert.equal(parseManualDraft({ ...draft, image_url: 'https://example.com/image' }), null);
});

test('rejects invalid geometry, identity or claimed approval', () => {
  for (const change of [{ width: 0 }, { height: Infinity }, { revision: -1 }, { draft_id: '../x' },
    { execution_eligible: true }, { quality_release: true }, { status: 'done' }]) {
    assert.equal(parseManualDraft({ ...draft, ...change }), null);
  }
});

test('delayed read and digest stop on account or view changes', async () => {
  const { manualImageDigest, sameManualUploadSession } = await import('../src/manualScan.ts');
  const expected = { phase: 'authenticated', generation: 1, id: 'one', companyId: 'co' };
  let current = { ...expected };
  let alive = true;
  let release;
  let digests = 0;
  const waiting = new Promise(resolve => { release = resolve; });
  const valid = () => alive && sameManualUploadSession(expected, current);
  const afterRead = manualImageDigest(() => waiting, async x => { digests++; return x; }, valid);
  current = { ...current, generation: 2, id: 'two' };
  release(new ArrayBuffer(1));
  assert.equal(await afterRead, null);
  assert.equal(digests, 0);
  current = { ...expected };
  let releaseHash;
  const hashWait = new Promise(resolve => { releaseHash = resolve; });
  const afterHash = manualImageDigest(async () => new ArrayBuffer(1), () => hashWait, valid);
  await Promise.resolve();
  alive = false;
  releaseHash(new ArrayBuffer(32));
  assert.equal(await afterHash, null);
  assert.equal(sameManualUploadSession(expected, { ...expected, id: 'two' }), false);
  assert.equal(sameManualUploadSession(expected, { ...expected, companyId: 'other' }), false);
});
