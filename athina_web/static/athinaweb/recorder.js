/* Replays one recorded session. Everything shown here was written by a student,
 * so it only ever reaches the page through textContent or canvas drawing. */
(function () {
  'use strict';
  const root = document.getElementById('rec-replay');
  if (!root) return;
  const $ = (id) => document.getElementById(id);
  const canvas = $('rec-timeline'), pos = $('rec-pos'), code = $('rec-code'), log = $('rec-log');
  const COLOURS = { type: '#2b8a3e', paste: '#c92a2a', auto: '#e67700', disk: '#862e9c', cmd: '#1864ab' };
  const cache = new Map();
  let events = [], files = new Map(), at = 0, mark = null, shown = '', timer = null, follow = true;

  function kindOf(e) {
    if (e.k === 'edit') {
      if (e.o.startsWith('paste')) return 'paste';
      return e.o === 'auto' ? 'auto' : 'type';
    }
    if (e.k === 'disk') return 'disk';
    if (e.k === 'cmd' || e.k === 'run') return 'cmd';
    return null;
  }

  function apply(e) {
    if (e.k === 'snap') { files.set(e.f, e.x); mark = null; }
    else if (e.k === 'disk') {
      if (e.x === null) files.delete(e.f); else files.set(e.f, e.x);
      mark = null;
    } else if (e.k === 'edit') {
      let doc = files.get(e.f) || '';
      for (const [o, n, x] of [...e.c].sort((a, b) => b[0] - a[0])) doc = doc.slice(0, o) + x + doc.slice(o + n);
      files.set(e.f, doc);
      const first = e.c.reduce((a, b) => (a[0] <= b[0] ? a : b));
      mark = { f: e.f, from: first[0], to: first[0] + first[2].length };
    } else return;
    if (follow) shown = e.f;
  }

  function goTo(n) {
    n = Math.max(0, Math.min(n, events.length));
    if (n < at) { files = new Map(); at = 0; mark = null; }
    while (at < n) apply(events[at++]);
    draw();
  }

  const stripTerminal = (s) => s
    .replace(/\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-?]*[ -/]*[@-~]|\x1b[@-_]/g, '')
    .replace(/[^\n\t\b\x20-\uffff]/g, '').replace(/[^\b\n]\x08/g, '').replace(/\x08/g, '');

  function describe(e) {
    switch (e.k) {
      case 'cmd': return '$ ' + e.line;
      case 'out': return stripTerminal(e.x);
      case 'cmdend': return e.code === null ? null : '[exit ' + e.code + ']';
      case 'run': return (e.on ? 'started ' : 'finished ') + e.what + ' ' + e.name;
      case 'save': return 'saved ' + e.f;
      case 'focus': return e.on ? 'returned to VS Code' : 'left VS Code';
      case 'disk': return (e.x === null ? 'deleted outside the editor: ' : 'changed outside the editor: ') + e.f + (e.git ? ' (git)' : '');
      case 'skip': return 'not recorded: ' + e.f + ' (' + e.why + ')';
      case 'stop': return 'recorder stopped (' + e.why + ')';
      case 'start': return 'recorder started, VS Code ' + e.vs + ' on ' + e.os;
      case 'edit': {
        const size = e.c.reduce((n, c) => n + c[2].length, 0);
        if (e.o === 'paste_out') return 'pasted ' + size + ' characters from outside into ' + e.f;
        if (e.o === 'paste_in') return 'pasted ' + size + ' characters from this assignment into ' + e.f;
        return e.o === 'auto' && size > 20 ? size + ' characters inserted in one step in ' + e.f : null;
      }
      default: return null;
    }
  }

  // Same time zone as the rest of the page, which may not be the browser's.
  const zone = { timeZone: root.dataset.zone || undefined };
  const clock = (t) => new Date(t).toLocaleTimeString(undefined, zone);

  function draw() {
    const select = $('rec-file'), names = [...files.keys()].sort();
    if (names.join('\n') !== [...select.options].map((o) => o.value).join('\n')) {
      select.replaceChildren(...names.map((n) => new Option(n, n)));
    }
    if (!files.has(shown)) shown = names[0] || '';
    select.value = shown;
    const text = files.get(shown) || '';
    code.replaceChildren();
    if (mark && mark.f === shown && mark.to > mark.from) {
      const span = document.createElement('span');
      span.className = 'rec-mark';
      span.textContent = text.slice(mark.from, mark.to);
      code.append(text.slice(0, mark.from), span, text.slice(mark.to));
      code.scrollTop = Math.max(0, span.offsetTop - code.offsetTop - 120);
    } else code.textContent = text;
    const lines = [];
    for (let i = at - 1; i >= 0 && lines.length < 80; i--) {
      const line = describe(events[i]);
      if (line) lines.push(clock(events[i].t) + '  ' + line);
    }
    log.textContent = lines.reverse().join('\n');
    log.scrollTop = log.scrollHeight;
    pos.value = at;
    $('rec-time').textContent = at ? new Date(events[at - 1].t).toLocaleString(undefined, zone) : '';
    timeline();
  }

  let base = null;
  function timeline() {
    const width = canvas.clientWidth || 600, height = 56, g = canvas.getContext('2d', { willReadFrequently: true });
    if (!events.length) return;
    const t0 = events[0].t, span = Math.max(1, events[events.length - 1].t - t0);
    const x = (t) => (t - t0) / span * (width - 2);
    if (!base || canvas.width !== width) {
      canvas.width = width; canvas.height = height;
      let away = null;
      g.fillStyle = '#dee2e6';
      for (const e of events) {
        if (e.k !== 'focus') continue;
        if (!e.on) away = e.t; else if (away !== null) { g.fillRect(x(away), 0, x(e.t) - x(away), height); away = null; }
      }
      for (const e of events) {
        const kind = kindOf(e);
        if (!kind) continue;
        const size = e.k === 'edit' ? e.c.reduce((n, c) => n + c[2].length, 0) : 200;
        const bar = Math.min(height, 6 + 10 * Math.log2(1 + size));
        g.fillStyle = COLOURS[kind];
        g.fillRect(x(e.t), height - bar, 2, bar);
      }
      base = g.getImageData(0, 0, width, height);
    }
    g.putImageData(base, 0, 0);
    g.fillStyle = '#212529';
    g.fillRect(at ? x(events[at - 1].t) : 0, 0, 1, height);
  }

  async function load(session, seq) {
    stop();
    if (!cache.has(session)) {
      const url = root.dataset.events.replace('00000000-0000-0000-0000-000000000000', session);
      const reply = await fetch(url, { credentials: 'same-origin' });
      if (!reply.ok) { code.textContent = 'This session could not be loaded.'; return; }
      cache.set(session, (await reply.json()).events);
    }
    events = cache.get(session); files = new Map(); at = 0; mark = null; base = null; follow = true;
    $('rec-session').value = session;
    pos.max = events.length;
    goTo(seq === undefined ? events.length : seq + 1);
  }

  function stop() { clearTimeout(timer); timer = null; $('rec-play').textContent = 'Play'; }
  function step() {
    if (at >= events.length) { stop(); return; }
    const from = at ? events[at - 1].t : events[0].t;
    const speed = Number($('rec-speed').value);
    // Long pauses are cut to two seconds; bursts are drawn once per frame.
    let n = at + 1;
    while (n < events.length && events[n].t - from < 30 * speed) n++;
    const wait = Math.min(2000, Math.max(30, (events[n - 1].t - from) / speed));
    timer = setTimeout(() => { goTo(n); step(); }, wait);
  }

  $('rec-play').addEventListener('click', () => {
    if (timer) { stop(); return; }
    if (at >= events.length) goTo(0);
    follow = true;
    $('rec-play').textContent = 'Pause';
    step();
  });
  pos.addEventListener('input', () => { stop(); follow = true; goTo(Number(pos.value)); });
  $('rec-file').addEventListener('change', (e) => { follow = false; shown = e.target.value; draw(); });
  $('rec-session').addEventListener('change', (e) => load(e.target.value));
  canvas.addEventListener('click', (e) => {
    if (!events.length) return;
    const t = events[0].t + (e.offsetX / canvas.clientWidth) * (events[events.length - 1].t - events[0].t);
    let n = events.findIndex((v) => v.t > t);
    stop(); goTo(n < 0 ? events.length : n);
  });
  document.querySelectorAll('.rec-jump').forEach((b) => b.addEventListener('click', () => {
    load(b.dataset.session, Number(b.dataset.seq)).then(() => root.scrollIntoView({ block: 'start' }));
  }));
  window.addEventListener('resize', () => { base = null; timeline(); });
  load($('rec-session').value);
})();
