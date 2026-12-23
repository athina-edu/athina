import test from 'node:test';
import assert from 'node:assert/strict';
import { HandRule } from '../../../static/athinaweb/exams/pointer-logic.js';

const view = { width: 1280, height: 800 };
let seed = 7;
const random = () => (seed = seed * 16807 % 2147483647) / 2147483647;

// A reach like a hand's: speeds up, slows down, bends and trembles.
function reach(rule, t, from, to, ms = 500, every = 8) {
  const bend = (random() - 0.5) * 60;
  for (let at = every; at <= ms; at += every) {
    const s = at / ms, p = s * s * s * (10 - 15 * s + 6 * s * s);
    rule.move(t + at, Math.round(from[0] + (to[0] - from[0]) * p + random() * 2),
      Math.round(from[1] + (to[1] - from[1]) * p + bend * Math.sin(Math.PI * p) + random() * 2));
  }
  return t + ms;
}
function click(rule, t, [x, y], item, mouse = true) { rule.down(t, x, y, item, mouse, view); return rule.answer(t + 80, item); }

test('a hand is never flagged, at any speed or mouse rate', () => {
  for (const [ms, every] of [[150, 16], [180, 8], [300, 16], [500, 8], [900, 16], [1500, 8]]) {
    const rule = new HandRule(); let t = 0, at = [600, 700];
    for (let i = 0; i < 300; i++) {
      const to = [50 + random() * 1100 | 0, 50 + random() * 700 | 0];
      t = reach(rule, t + 1000, at, to, ms, every); at = to;
      assert.equal(click(rule, t + 60, to, i), null, `${ms} ms, sample every ${every} ms, answer ${i}`);
      assert.equal(rule.count, 0, `${ms} ms, sample every ${every} ms, answer ${i}`);
    }
  }
});

test('clicks without a path are flagged from the second one', () => {
  for (const moves of [true, false]) {
    const rule = new HandRule(), go = (t, p, item) => { if (moves) rule.move(t, ...p); return click(rule, t + 5, p, item); };
    rule.move(0, 600, 700);
    assert.equal(go(1000, [100, 200], 1), null);
    assert.deepEqual(go(2000, [100, 330], 2), { reason: 'pointer jumped to the answer', count: 2 });
  }
});

test('software clicking while a hand moves the mouse elsewhere is flagged', () => {
  const rule = new HandRule(); let t = 0, found;
  for (let i = 0; i < 3; i++) {
    t = reach(rule, t, [800, 300], [900, 500]);
    rule.move(t + 5, 100, 200 + i * 100); found = click(rule, t + 10, [100, 200 + i * 100], i);
  }
  assert.equal(found.count, 3);
});

test('even straight lines are flagged', () => {
  const rule = new HandRule(); let t = 0, found, y = 700;
  for (const to of [500, 200]) {
    t += 1000;
    for (let i = 0; i <= 20; i++) rule.move(t += 16, 400, y + (to - y) * i / 20);
    y = to; found = click(rule, t + 50, [400, to], to);
  }
  assert.equal(found.reason, 'pointer moved in a perfectly even line');
});

test('software clicking while the mouse is off the page is flagged', () => {
  const rule = new HandRule(); let found;
  for (let i = 0; i < 2; i++) { rule.left(); found = click(rule, i * 1000, [300, 300 + i * 100], i); }
  assert.equal(found.count, 2);
});

test('touch, keyboard, scrolling under a still mouse, and coming back in are fine', () => {
  const rule = new HandRule(); let t = 0;
  for (let i = 0; i < 5; i++) assert.equal(click(rule, t += 1000, [100 + i * 150, 300], i, false), null);
  for (let i = 0; i < 5; i++) { rule.key(t += 1000); assert.equal(rule.answer(t + 90, 'k' + i), null); }
  reach(rule, t += 1000, [900, 300], [400, 400]); t += 600;
  for (let i = 0; i < 5; i++) assert.equal(click(rule, t += 1000, [401, 401], 's' + i), null);
  for (let i = 0; i < 5; i++) { rule.left(); t = reach(rule, t + 1000, [0, 300], [500, 400]); assert.equal(click(rule, t, [500, 400], 'b' + i), null); }
  assert.equal(rule.count, 0);
  assert.equal(rule.unjudged, 10); // five by touch, five by keyboard
});

test('an answer nobody clicked is flagged, one oddity is not', () => {
  const rule = new HandRule();
  assert.equal(rule.answer(5000, 'a'), null);
  assert.equal(rule.answer(9000, 'b').reason, 'no click or key press on the answer');
  const other = new HandRule();
  other.down(0, 10, 10, 'elsewhere', false, view); other.answer(50, 'a');
  assert.equal(other.count, 1);
});
