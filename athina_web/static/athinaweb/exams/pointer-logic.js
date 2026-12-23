// Was an answer clicked by a hand? A hand moves the pointer to the item in many
// uneven steps. Software usually puts it there in one, or never moves it at all.
// Touch, pen and keyboard answers are not judged by movement.

export const HAND = {
  jump: 60,       // px covered in one step ...
  settle: 12,     // ... that ends this close to the click ...
  samples: 2,     // ... with no more positions than this near it
  edge: 100,      // px from the border: a pointer coming back in passes here first
  line: 150, steps: 6, bend: 1, uneven: 0.1, // a ruler-straight path in equal steps
  pause: 200,     // ms without movement: a new path starts
  key: 1000,      // ms between a key press and the answer it changed
  odd: 2, of: 5,  // flagged from the second odd answer among the last five
};

const distance = (a, b) => Math.hypot(a.x - b.x, a.y - b.y);

function jumped(path, press, outside, view) {
  let near = path.length;
  while (near && distance(path[near - 1], press) <= HAND.settle) near--;
  if (path.length - near > HAND.samples) return false;
  if (near) return distance(path[near - 1], press) >= HAND.jump;
  // Nothing before it: only telling when the pointer was seen leaving the page.
  return outside && Math.min(press.x, press.y, view.width - press.x, view.height - press.y) > HAND.edge;
}

function ruled(path) {
  let first = path.length - 1;
  while (first > 0 && path[first].t - path[first - 1].t < HAND.pause) first--;
  const run = path.slice(Math.max(first, 0));
  if (run.length <= HAND.steps) return false;
  const a = run[0], b = run.at(-1), length = distance(a, b);
  if (length < HAND.line) return false;
  if (run.some((p) => Math.abs((b.x - a.x) * (a.y - p.y) - (a.x - p.x) * (b.y - a.y)) / length > HAND.bend)) return false;
  const steps = run.slice(1).map((p, i) => distance(p, run[i])), mean = steps.reduce((s, v) => s + v, 0) / steps.length;
  return Math.sqrt(steps.reduce((s, v) => s + (v - mean) ** 2, 0) / steps.length) / mean < HAND.uneven;
}

export class HandRule {
  constructor() { Object.assign(this, { path: [], outside: false, press: null, keyed: -1e9, recent: [], count: 0, unjudged: 0 }); }

  move(t, x, y) {
    const last = this.path.at(-1);
    if (last && last.x === x && last.y === y) return; // browsers repeat the last position
    this.path.push({ t, x, y });
    if (this.path.length > 200) this.path.shift();
  }

  left() { this.path = []; this.outside = true; }
  key(t) { this.keyed = t; }

  // item: what was pressed. view: { width, height } of the page.
  down(t, x, y, item, mouse, view) {
    const press = { t, x, y };
    this.press = { item, mouse, odd: !mouse ? null : jumped(this.path, press, this.outside, view) ? 'pointer jumped to the answer'
      : ruled(this.path) ? 'pointer moved in a perfectly even line' : null };
    this.path = [press]; this.outside = false;
  }

  // An answer changed. Returns null, or what to flag.
  answer(t, item) {
    let odd = null;
    if (this.press && this.press.item === item) { odd = this.press.odd; if (!this.press.mouse) this.unjudged++; }
    else if (t - this.keyed <= HAND.key) this.unjudged++;
    else odd = 'no click or key press on the answer';
    this.press = null;
    this.recent = [...this.recent, odd].slice(-HAND.of);
    if (!odd) return null;
    this.count++;
    return this.recent.filter(Boolean).length >= HAND.odd ? { reason: odd, count: this.count } : null;
  }
}
