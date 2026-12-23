// node --test athina_web/exams/tests/js/*.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { Attention, Liveness, PhoneRule, calibrate, followed, usualRange, directionOf, measure } from '../../../static/athinaweb/exams/face-logic.js';

const range = { left: 15, right: -15, up: 10, down: -12, yaw: 0, pitch: 0 };
const ahead = { faces: 1, x: 0, y: 0, yaw: 0, pitch: 0, blink: 0 };
const look = (x, y = 0) => ({ ...ahead, x, y });

// Plays [duration ms, sample] pairs at 5 samples a second.
function play(attention, script, start = 0) {
  const out = []; let t = start;
  for (const [ms, sample] of script) for (const end = t + ms; t < end; t += 200) out.push(...attention.update(t, sample));
  return { out, t };
}

test('looking around the screen is fine', () => {
  const { out } = play(new Attention(range), [[5000, look(20)], [5000, look(-21, -18)], [5000, look(0, 16)]]);
  assert.deepEqual(out, []);
});

test('a long look away is one event with direction and true length', () => {
  const { out } = play(new Attention(range), [[1000, ahead], [5000, look(0, -40)], [2000, ahead]]);
  assert.deepEqual(out.map((e) => [e.kind, e.phase]), [['looking_away', 'start'], ['looking_away', 'end']]);
  assert.equal(out[0].detail.direction, 'down');
  assert.equal(out[0].began, 1000);
  assert.ok(Math.abs(out[1].ended - out[1].began - 4800) < 1);
});

test('a short look, blinks and one odd sample do not count', () => {
  const a = new Attention(range);
  assert.deepEqual(play(a, [[1600, look(40)], [3000, ahead], [400, { ...look(0, -40), blink: 0.9 }], [1000, ahead]]).out, []);
  const { out } = play(new Attention(range), [[1400, look(40)], [200, ahead], [1400, look(40)], [2000, ahead]]);
  assert.equal(out.filter((e) => e.phase === 'start').length, 1); // one dip does not split it
});

test('looking down with lowered eyelids is looking away, not a long blink', () => {
  const down = { ...look(0, -25), blink: 0.6 };
  const { out } = play(new Attention(range), [[1000, ahead], [4000, down], [2000, ahead]]);
  assert.deepEqual(out.map((e) => [e.kind, e.phase]), [['looking_away', 'start'], ['looking_away', 'end']]);
  assert.equal(out[0].detail.direction, 'down');
  assert.equal(out[0].began, 1000);
  // Someone whose eyelids look like that on the screen too is judged by direction only.
  assert.deepEqual(play(new Attention({ ...range, blink: 0.48 }), [[4000, { ...ahead, blink: 0.6 }]]).out, []);
});

test('a phone needs one clear look or two fair ones', () => {
  const run = (scores) => { const rule = new PhoneRule(); return scores.flatMap((s, i) => rule.update(i * 700, s)).map((e) => e.phase); };
  assert.deepEqual(run([0, 0.45, 0, 0, 0, 0, 0, 0, 0, 0, 0.45, 0]), []);
  assert.deepEqual(run([0, 0.7]), ['start']);
  assert.deepEqual(run([0, 0.45, 0, 0.42]), ['start']);
  assert.deepEqual(run([0.7, 0.7, 0, 0, 0.5, ...Array(10).fill(0)]), ['start', 'end']);
});

test('missing and extra faces', () => {
  const { out } = play(new Attention(range), [[4000, { faces: 0 }], [3000, { faces: 2 }], [2000, ahead]]);
  assert.deepEqual(out.map((e) => e.kind + ' ' + e.phase),
    ['face_missing start', 'face_missing end', 'multiple_faces start', 'multiple_faces end']);
});

test('repeated glances the same way are a pattern, reported once', () => {
  const glance = [[1000, look(40)], [3000, ahead]];
  const { out } = play(new Attention(range), Array(9).fill(glance).flat());
  assert.deepEqual(out.map((e) => e.kind), ['repeated_glances']);
  assert.deepEqual(out[0].detail, { direction: 'left', count: 4 });
  const mixed = Array(3).fill([[1000, look(40)], [3000, ahead], [1000, look(-40)], [3000, ahead]]).flat();
  assert.deepEqual(play(new Attention(range), mixed).out, []);
});

test('reset ends an open event', () => {
  const a = new Attention(range);
  play(a, [[4000, look(40)]]);
  assert.deepEqual(a.reset().map((e) => e.phase), ['end']);
  assert.deepEqual(a.reset(), []);
});

test('calibration uses the middle value and needs three good points', () => {
  const dot = (x, y) => [look(x, y), look(x, y), look(x, y), look(99, 99), look(x, y)];
  const r = calibrate([dot(0, 0), dot(12, 8), dot(-14, 8), dot(-12, -9), dot(13, -10)]);
  assert.deepEqual(r, { left: 13, right: -14, up: 8, down: -10, yaw: 0, pitch: 0, blink: 0 });
  assert.equal(calibrate([dot(0, 0), dot(1, 1), [{ faces: 0 }], [], []]), null);
  assert.equal(directionOf(look(30, 0), r), 'left');
  assert.equal(directionOf(look(20, 0), r), null);
});

test('calibration needs eyes that went to the corners', () => {
  const dots = (...points) => points.map(([x, y]) => Array(5).fill(look(x, y)));
  assert.ok(followed(dots([0, 0], [12, 7], [-11, 8], [-12, -8], [13, -9])));
  assert.ok(followed(dots([0, 0], [5, 3], [-2, 3], [-1, -2], [4, -2]))); // small screen, far away
  assert.ok(!followed(dots([0, 0], [0, 0], [0, 0], [0, 0], [0, 0]))); // stared at one place
  assert.ok(!followed(dots([0, 0], [3, 1], [1, -2], [4, 0], [0, 2]))); // restless, not following
  assert.ok(!followed(dots([0, 0], [-12, 7], [11, 8], [12, -8], [-13, -9]))); // wrong way round
  assert.ok(!followed(dots([0, 0], [12, 0], [-12, 0], [-12, 0], [12, 0]))); // sideways only
  assert.ok(!followed([...dots([0, 0], [12, 7], [-11, 8], [-12, -8]), [{ faces: 0 }]]));
  const r = usualRange(dots([2, 1], [2, 1], [2, 1], [2, 1], [2, 1]));
  assert.equal(r.left, 17); assert.equal(directionOf(look(40), r), 'left');
  assert.equal(usualRange([[], [], [], [], []]), null);
});

test('liveness needs the movement and the return', () => {
  const run = (prompt, samples, yaw) => { const c = new Liveness(prompt, yaw); return samples.map((s) => c.update(s)); };
  const yaw = (y) => ({ ...ahead, yaw: y }), eyes = (b) => ({ ...ahead, lids: b });
  assert.deepEqual(run('left', [yaw(0), yaw(25), yaw(12), yaw(3)]), [false, false, false, true]);
  assert.ok(!run('left', [yaw(0), yaw(-25), yaw(0)]).includes(true));
  assert.ok(run('right', [yaw(5), yaw(-20), yaw(5)], 5).at(-1));
  assert.ok(!run('left', Array(50).fill(yaw(0))).includes(true)); // a still photo
  assert.deepEqual(run('blink', [eyes(0), eyes(0.8), eyes(0.1), eyes(0.8), eyes(0.1)]), [false, false, false, false, true]);
  // Measured on real people: closed is often only 0.4. Half-shut lids are not a blink.
  assert.ok(run('blink', [0.1, 0.12, 0.42, 0.15, 0.1, 0.38, 0.14].map(eyes)).at(-1));
  assert.ok(run('blink', [0.3, 0.6, 0.32, 0.58, 0.31].map(eyes)).at(-1));
  assert.ok(run('blink', [0.01, 0.16, 0.5, 0.17, 0.15, 0.48, 0.16].map(eyes)).at(-1)); // one odd low value
  assert.ok(!run('blink', [0.1, 0.25, 0.1, 0.24, 0.12, 0.26, 0.1].map(eyes)).includes(true));
  assert.ok(!run('blink', Array(50).fill(eyes(0.4))).includes(true)); // a still photo
  assert.ok(!run('left', [yaw(0), { faces: 2 }, yaw(0)]).includes(true));
});

test('measure reads angles from a rotation matrix', () => {
  const a = 20 * Math.PI / 180;
  const matrix = [Math.cos(a), 0, -Math.sin(a), 0, 0, 1, 0, 0, Math.sin(a), 0, Math.cos(a), 0, 0, 0, 0, 1];
  const names = ['eyeLookOutLeft', 'eyeLookInRight', 'eyeLookInLeft', 'eyeLookOutRight', 'eyeLookUpLeft', 'eyeLookUpRight',
    'eyeLookDownLeft', 'eyeLookDownRight', 'eyeBlinkLeft', 'eyeBlinkRight'];
  const m = measure({ faceLandmarks: [[]], facialTransformationMatrixes: [{ data: matrix }],
    faceBlendshapes: [{ categories: names.map((categoryName) => ({ categoryName, score: 0 })) }] });
  assert.ok(Math.abs(m.yaw - 20) < 0.01 && Math.abs(m.y) < 0.01);
  assert.deepEqual(measure({ faceLandmarks: [] }), { faces: 0 });
});

test('a strongly turned head counts even when the eyes seem to stay on the screen', () => {
  assert.equal(directionOf({ ...ahead, yaw: -30, x: -5 }, range), 'right');
  assert.equal(directionOf({ ...ahead, yaw: 15, x: 5 }, range), null);
  assert.equal(directionOf({ ...ahead, pitch: -30, y: -5 }, range), 'down');
});
