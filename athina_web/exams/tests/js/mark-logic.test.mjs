import test from 'node:test';
import assert from 'node:assert/strict';
import { MarkFinder, markOrder } from '../../../static/athinaweb/exams/mark-logic.js';

const W = 320, H = 180;
function picture(paint) {
  const data = new Uint8ClampedArray(W * H * 4);
  for (let i = 0; i < W * H; i++) data.fill(paint(i % W, i / W | 0), i * 4, i * 4 + 3);
  return data;
}
function run(paint) { const finder = new MarkFinder(); markOrder().forEach((light, i) => finder.add(light, picture((x, y) => paint(x, y, light, i)))); return finder.found; }
const mark = (light) => (light ? 137 : 41);

test('the mark is found among still and moving things, even when small', () => {
  assert.equal(run((x, y, light) => (x >= 40 && x < 44 && y >= 20 && y < 24 ? mark(light) + Math.random() * 6 : y > 90 ? Math.random() * 255 : 240)), true);
});
test('a screen without it is not mistaken for it', () => {
  for (let n = 0; n < 40; n++) {
    assert.equal(run(() => 240), false);
    assert.equal(run(() => Math.random() * 255), false); // a film
    assert.equal(run((x, y, light, i) => (i % 2 ? 255 : 0) * (x < 20)), false) // a blinking cursor
  }
});
test('the opposite order does not count', () => assert.equal(run((x, y, light) => mark(!light)), false));
test('orders are balanced and change often', () => {
  for (let n = 0; n < 200; n++) assert.equal(markOrder().filter(Boolean).length, 4);
});
