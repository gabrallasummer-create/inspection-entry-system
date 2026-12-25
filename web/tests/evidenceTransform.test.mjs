import test from 'node:test';
import assert from 'node:assert/strict';
import {
  confidenceTone, cropPreviewStyle, rotateBbox, rotatedDimensions, rotateLeft, rotateRight,
} from '../src/evidenceTransform.ts';

const box = { x: 13, y: 17, width: 21, height: 9 };
const preview = { width: 200, height: 100, padding: 5 };

test('rotates asymmetric page dimensions and boxes clockwise at every quarter turn', () => {
  const expected = [
    [0, { width: 100, height: 80 }, box],
    [90, { width: 80, height: 100 }, { x: 54, y: 13, width: 9, height: 21 }],
    [180, { width: 100, height: 80 }, { x: 66, y: 54, width: 21, height: 9 }],
    [270, { width: 80, height: 100 }, { x: 17, y: 66, width: 9, height: 21 }],
  ];
  for (const [angle, dimensions, rotated] of expected) {
    assert.deepEqual(rotatedDimensions(100, 80, angle), dimensions);
    assert.deepEqual(rotateBbox(box, 100, 80, angle), rotated);
    assert.equal(rotateLeft(rotateRight(angle)), angle);
  }
  assert.equal(rotateLeft(0), 270);
});

test('four consecutive right turns restore both orientation and box', () => {
  let angle = 0;
  let rotated = box;
  let dimensions = { width: 100, height: 80 };
  for (let turn = 0; turn < 4; turn++) {
    angle = rotateRight(angle);
    rotated = rotateBbox(rotated, dimensions.width, dimensions.height, 90);
    dimensions = rotatedDimensions(dimensions.width, dimensions.height, 90);
    assert.deepEqual(rotated, rotateBbox(box, 100, 80, angle));
  }
  assert.equal(angle, 0);
  assert.deepEqual(rotated, box);
  assert.deepEqual(dimensions, { width: 100, height: 80 });
});

test('rejects invalid dimensions and boxes and clips partial overlap before rotation', () => {
  for (const value of [0, -1, Infinity, NaN]) {
    assert.deepEqual(rotatedDimensions(100, value, 90), { width: 0, height: 0 });
    assert.equal(rotateBbox(box, value, 80, 270), null);
    assert.equal(rotateBbox({ ...box, width: value }, 100, 80, 0), null);
  }
  for (const invalid of [
    null, { ...box, x: Infinity }, { ...box, y: NaN }, { ...box, x: 100 }, { ...box, y: -9 },
  ]) {
    assert.equal(rotateBbox(invalid, 100, 80, 0), null);
  }
  assert.deepEqual(rotateBbox({ x: -3, y: 76, width: 13, height: 10 }, 100, 80, 90),
    { x: 0, y: 0, width: 4, height: 10 });
});

test('fits the padded rotated crop at a uniform scale and clamps padding on page edges', () => {
  assert.deepEqual(cropPreviewStyle({ x: 15, y: 20, width: 30, height: 10 }, 100, 80, 0, preview), {
    crop: { x: 10, y: 15, width: 40, height: 20 }, scale: 5, width: 200, height: 100,
  });
  assert.deepEqual(cropPreviewStyle({ x: -3, y: 76, width: 13, height: 10 }, 100, 80, 90, preview), {
    crop: { x: 0, y: 0, width: 9, height: 15 }, scale: 100 / 15, width: 60, height: 100,
  });
  assert.deepEqual(cropPreviewStyle({ x: 90, y: 70, width: 10, height: 10 }, 100, 80, 0, preview)?.crop,
    { x: 85, y: 65, width: 15, height: 15 });
});

test('returns no preview for missing source geometry or invalid preview sizes and padding', () => {
  assert.equal(cropPreviewStyle(null, 100, 80, 0, preview), null);
  assert.equal(cropPreviewStyle(box, 100, 0, 0, preview), null);
  for (const change of [{ width: 0 }, { height: Infinity }, { padding: -1 }, { padding: NaN }]) {
    assert.equal(cropPreviewStyle(box, 100, 80, 0, { ...preview, ...change }), null);
  }
});

test('confidence thresholds include their lower bounds and invalid confidence stays unknown', () => {
  for (const [value, tone] of [
    [0, 'low'], [0.5999, 'low'], [0.60, 'medium'], [0.8499, 'medium'], [0.85, 'high'], [1, 'high'],
    [null, 'unknown'], [NaN, 'unknown'], [Infinity, 'unknown'], [-0.01, 'unknown'], [1.01, 'unknown'],
  ]) {
    assert.equal(confidenceTone(value), tone);
  }
});
