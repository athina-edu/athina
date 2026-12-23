// Decisions about face measurements. No browser features here, so node can test it.
// Angles are degrees from straight ahead: x > 0 is the student's own left, y > 0 is up.

export const LIMITS = {
  margin: 7,           // degrees beyond the calibrated screen edges
  head: 22,            // degrees the head alone may turn from its usual position
  away: 2000,          // ms looking away before it is flagged
  missing: 3000,       // ms without a face
  several: 1500,       // ms with more than one face
  settle: 600,         // ms back to normal before an episode ends
  glance: 500,         // a look away at least this long counts as a glance
  glances: 4,          // this many in the same direction ...
  glanceWindow: 120000, // ... within this time is a pattern
  lids: 0.5,           // eyelid score from which the eyes count as closed or lowered
  blinking: 500        // ms; closed for longer is no blink but looking down
};
const EYE_DEGREES = 35; // how far an eye turns at a blendshape score of 1

// One MediaPipe FaceLandmarker result -> { faces, x, y, yaw, blink }
export function measure(result) {
  const faces = result.faceLandmarks.length;
  if (!faces) return { faces };
  const m = result.facialTransformationMatrixes[0].data; // column-major 4x4
  const degrees = 180 / Math.PI;
  const yaw = Math.atan2(m[8], m[10]) * degrees;
  const pitch = Math.asin(Math.max(-1, Math.min(1, m[9]))) * degrees;
  const s = {};
  for (const c of result.faceBlendshapes[0].categories) s[c.categoryName] = c.score;
  const eyeX = (s.eyeLookOutLeft + s.eyeLookInRight - s.eyeLookInLeft - s.eyeLookOutRight) / 2;
  const eyeY = (s.eyeLookUpLeft + s.eyeLookUpRight - s.eyeLookDownLeft - s.eyeLookDownRight) / 2;
  return { faces, yaw, pitch, x: yaw + eyeX * EYE_DEGREES, y: pitch + eyeY * EYE_DEGREES,
    blink: Math.min(s.eyeBlinkLeft, s.eyeBlinkRight), lids: (s.eyeBlinkLeft + s.eyeBlinkRight) / 2 };
}

const middle = (values) => [...values].sort((a, b) => a - b)[Math.floor(values.length / 2)];

// Samples taken while looking at each dot -> the range that means "on screen".
export function calibrate(perDot) {
  const points = perDot.map((samples) => samples.filter((s) => s.faces === 1 && s.blink < 0.5))
    .filter((samples) => samples.length >= 3)
    .map((samples) => ({ x: middle(samples.map((s) => s.x)), y: middle(samples.map((s) => s.y)),
      yaw: middle(samples.map((s) => s.yaw)),
      pitch: middle(samples.map((s) => s.pitch)), blink: middle(samples.map((s) => s.blink)) }));
  if (points.length < 3) return null;
  const xs = points.map((p) => p.x), ys = points.map((p) => p.y);
  return { left: Math.max(...xs), right: Math.min(...xs), up: Math.max(...ys), down: Math.min(...ys),
    yaw: middle(points.map((p) => p.yaw)), pitch: middle(points.map((p) => p.pitch)),
    blink: Math.max(...points.map((p) => p.blink)) };
}

// The dots, in % of the page: middle, then the corners.
export const DOTS = [[50, 50], [4, 5], [96, 5], [96, 95], [4, 95]];

// Did the eyes (or head) go where the dots were? Someone who keeps looking at one
// place gives nearly the same numbers for every corner.
export function followed(perDot) {
  const [, topLeft, topRight, bottomRight, bottomLeft] = perDot.map((samples) => {
    const seen = samples.filter((s) => s.faces === 1);
    return seen.length < 3 ? null : { x: middle(seen.map((s) => s.x)), y: middle(seen.map((s) => s.y)) };
  });
  if (!topLeft || !topRight || !bottomRight || !bottomLeft) return false;
  const across = Math.min(topLeft.x, bottomLeft.x) - Math.max(topRight.x, bottomRight.x);
  const down = (topLeft.y + topRight.y - bottomLeft.y - bottomRight.y) / 2;
  return across >= 4 && down >= 3;
}

// For someone whose eyes cannot be followed: a usual screen around where they look.
export function usualRange(perDot) {
  const seen = perDot.flat().filter((s) => s.faces === 1);
  if (seen.length < 5) return null;
  const at = (key) => middle(seen.map((s) => s[key]));
  return { left: at('x') + 15, right: at('x') - 15, up: at('y') + 10, down: at('y') - 14,
    yaw: at('yaw'), pitch: at('pitch'), blink: at('blink') };
}

export function directionOf(sample, range, margin = LIMITS.margin) {
  const over = { left: sample.x - range.left, right: range.right - sample.x,
    up: sample.y - range.up, down: range.down - sample.y };
  // Eyes are hard to measure on a turned head, so a strong turn counts by itself.
  const turned = { left: sample.yaw - range.yaw, right: range.yaw - sample.yaw,
    up: sample.pitch - range.pitch, down: range.pitch - sample.pitch };
  const most = (o) => Object.entries(o).sort((a, b) => b[1] - a[1])[0];
  const [side, turn] = most(turned), [name, amount] = most(over);
  return turn > LIMITS.head ? side : amount > margin ? name : null;
}

// Turns a stream of samples into episodes. update() returns a list of
// { kind, phase: 'start' | 'end', began, ended, detail }.
export class Attention {
  constructor(range, limits = LIMITS) {
    this.range = range; this.limits = limits; this.episode = null; this.glances = [];
    this.patternAt = -Infinity;
  }

  classify(sample) {
    if (sample.faces === 0) return { kind: 'face_missing', wait: this.limits.missing };
    if (sample.faces > 1) return { kind: 'multiple_faces', wait: this.limits.several };
    const direction = directionOf(sample, this.range);
    return direction && { kind: 'looking_away', wait: this.limits.away, direction };
  }

  update(t, sample) {
    const out = [];
    let now, since = t;
    // Looking down at a phone or notes lowers the eyelids almost like a blink.
    if (sample.faces === 1 && sample.blink > Math.max(this.limits.lids, (this.range.blink ?? 0) + 0.15)) {
      this.shut ??= t;
      if (t - this.shut < this.limits.blinking) return out;
      now = { kind: 'looking_away', wait: this.limits.away, direction: 'down' }; since = this.shut;
    } else { this.shut = null; now = this.classify(sample); }
    this.now = now;
    const e = this.episode;
    if (e && now && now.kind === e.kind) { e.last = t; e.direction ??= now.direction; }
    // A different or normal state must hold for a moment before the episode ends.
    if (e && (!now || now.kind !== e.kind) && t - e.last >= this.limits.settle) {
      this.close(e, out); this.episode = null;
    }
    if (!this.episode && now) this.episode = { ...now, began: since, last: t, flagged: false };
    const open = this.episode;
    if (open && !open.flagged && open.last - open.began >= open.wait) {
      open.flagged = true;
      out.push({ kind: open.kind, phase: 'start', began: open.began, detail: this.detail(open) });
    }
    return out;
  }

  detail(e) { return e.direction ? { direction: e.direction } : {}; }

  close(e, out) {
    if (e.flagged) out.push({ kind: e.kind, phase: 'end', began: e.began, ended: e.last });
    if (e.kind !== 'looking_away' || e.last - e.began < this.limits.glance) return;
    this.glances = this.glances.filter((g) => e.last - g.t < this.limits.glanceWindow);
    this.glances.push({ t: e.last, direction: e.direction });
    const same = this.glances.filter((g) => g.direction === e.direction);
    if (same.length >= this.limits.glances && e.last - this.patternAt >= this.limits.glanceWindow) {
      this.patternAt = e.last;
      out.push({ kind: 'repeated_glances', phase: 'start', began: same[0].t, ended: e.last,
        detail: { direction: e.direction, count: same.length } });
    }
  }

  // Forget the current episode, e.g. while the page asks for a head turn.
  reset() { const out = []; if (this.episode?.flagged) this.close(this.episode, out);
    this.episode = null; return out; }
}

// Decides from single looks { t, score } whether a phone is really there: one very
// clear look, or two fair ones close together. Same output as Attention.
export class PhoneRule {
  constructor() { this.hits = []; this.episode = null; }

  update(t, score) {
    if (score >= 0.4) this.hits.push({ t, score });
    this.hits = this.hits.filter((h) => t - h.t <= 5000);
    const seen = this.hits.length >= 2 || this.hits.some((h) => h.score >= 0.6);
    if (seen && !this.episode) {
      this.episode = { began: this.hits[0].t };
      return [{ kind: 'phone_visible', phase: 'start', began: this.episode.began, detail: {} }];
    }
    if (!this.hits.length && this.episode) {
      const { began } = this.episode; this.episode = null;
      return [{ kind: 'phone_visible', phase: 'end', began, ended: t }];
    }
    return [];
  }
}

export const PROMPTS = {
  left: 'Turn your head to your left, then look back at the screen.',
  right: 'Turn your head to your right, then look back at the screen.',
  blink: 'Blink twice, slowly.'
};

// Passes when the requested movement and the return from it were both seen.
export class Liveness {
  constructor(prompt, yaw = 0) { this.prompt = prompt; this.yaw = yaw; this.moved = false; this.blinks = 0; this.open = 1; this.shut = 0; }

  update(sample) {
    if (sample.faces !== 1) return false;
    if (this.prompt === 'blink') {
      // Eyelids differ a lot between people, so compare with this person's open eyes.
      this.open = Math.min(this.open, sample.lids);
      if (sample.lids > this.open + 0.2) { this.moved = true; this.shut = Math.max(this.shut, sample.lids); }
      if (this.moved && sample.lids < (this.open + this.shut) / 2) { this.moved = false; this.shut = 0; this.blinks++; }
      return this.blinks >= 2;
    }
    const turn = (sample.yaw - this.yaw) * (this.prompt === 'left' ? 1 : -1);
    if (turn > 18) this.moved = true;
    return this.moved && turn < 9;
  }
}
