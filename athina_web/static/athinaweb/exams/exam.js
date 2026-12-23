// Load the other modules with this file's ?v=, so all come from the same release.
const load = (name) => import(`./${name}.js${new URL(import.meta.url).search}`);
const [{ Camera, Clips, Screen }, { Attention, DOTS, Liveness, PROMPTS, PhoneRule, calibrate, followed, usualRange }, { PageWatch }] =
  await Promise.all(['capture', 'face-logic', 'watch'].map(load));

const config = JSON.parse(document.getElementById('config').textContent);
const $ = (id) => document.getElementById(id);
const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
let on = config.switches;
let page = '', number = 0, questions = [], deadline = null, over = false, running = false;
let watch, camera, screenShare, face, phone, attention, range, clips = [];

document.querySelectorAll('time').forEach((el) => {
  el.textContent = new Date(el.dateTime).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' });
});

// --- talking to the server --------------------------------------------------

class Failure extends Error { constructor(message, status) { super(message); this.status = status; } }

async function call(name, body, form = false, keepalive = false) {
  const headers = { 'X-CSRFToken': config.csrf, 'X-Exam-Page': page };
  if (!form) { headers['Content-Type'] = 'application/json'; body = JSON.stringify(body); }
  let reply;
  try {
    reply = await fetch(config.api + name + '/' + config.suffix, { method: 'POST', headers, body, keepalive });
  } catch { throw new Failure('No connection to the server.', 0); }
  const data = await reply.json().catch(() => ({}));
  if (!reply.ok) throw new Failure(data.error || 'The server could not answer (' + reply.status + ').', reply.status);
  if (data.remaining_ms != null) deadline = performance.now() + data.remaining_ms;
  return data;
}

function problem(text) { $('problem').textContent = text; $('problem').hidden = !text; }
function show(id) { for (const s of ['lobby', 'setup', 'paper', 'done']) $(s).hidden = s !== id; scrollTo(0, 0); }
function say(text) { $('live').textContent = text; }

// Answers that end this page: finished, taken over elsewhere, or signed out.
function fatal(error) {
  if (![401, 409, 410].includes(error.status)) return false;
  if (error.status === 410) finished('This attempt is finished. Your saved answers were submitted.');
  else { shutdown(); $('paper').inert = true; $('setup').inert = true; problem(error.message); }
  return true;
}

// --- events -----------------------------------------------------------------

const pending = new Map(), ongoing = new Map();
let clipCount = 0;
const CLIP = new Set(['focus_lost', 'side_panel', 'screen_elsewhere', 'scripted_input', 'answer_not_by_hand', 'paste_blocked', 'camera_frozen', 'face_missing',
  'multiple_faces', 'phone_visible', 'looking_away', 'repeated_glances', 'liveness_failed', 'mouse_left', 'fullscreen_exit']);
const lastClip = {};

function flag(kind, detail = {}, began = performance.now(), ended = null) {
  const event = { uid: uuid(), kind, detail, began, duration: ended === null ? null : ended - began };
  pending.set(event.uid, event);
  const now = performance.now();
  if (CLIP.has(kind) && clipCount < 40 && now - (lastClip[kind] ?? -1e9) > 45000) {
    lastClip[kind] = now; clipCount++;
    clips.forEach((c) => c.keep(event.uid));
  }
  if (ended === null) ongoing.set(event.uid, event);
  flushSoon();
  return () => {
    if (!ongoing.delete(event.uid)) return;
    event.duration = performance.now() - began;
    pending.set(event.uid, event);
    flushSoon();
  };
}

function uuid() {
  return crypto.randomUUID ? crypto.randomUUID() : '10000000-1000-4000-8000-100000000000'.replace(/[018]/g,
    (c) => (c ^ crypto.getRandomValues(new Uint8Array(1))[0] & 15 >> c / 4).toString(16));
}

let flushTimer, flushing = false;
function flushSoon() { clearTimeout(flushTimer); flushTimer = setTimeout(flush, 300); }

async function flush() {
  if (flushing || !page || over === 'stopped') return;
  flushing = true;
  const now = performance.now(), sent = [...pending.values()].slice(0, 100);
  // Events still going on are sent with their length so far.
  const items = [...new Set([...sent, ...ongoing.values()])].slice(0, 200).map((e) => ({ uid: e.uid, kind: e.kind,
    detail: e.detail, age: now - e.began, duration_ms: Math.round(e.duration ?? now - e.began) }));
  const versions = sent.map((e) => [e, e.duration]);
  const trace = watch?.takePoints() ?? [];
  try {
    await call('events', { events: items, trace }, false, true);
    for (const [e, duration] of versions) if (e.duration === duration) pending.delete(e.uid);
    if (pending.size) flushSoon();
  } catch (error) { if (watch) watch.points.unshift(...trace); if (!over) fatal(error); } finally { flushing = false; }
}

// --- photos and clips, sent one after another ---------------------------------

const uploads = [];
let uploading = null;
function upload(kind, blob, event = null) {
  uploads.push({ uid: uuid(), kind, blob, event, tries: 0 });
  uploading ??= sendUploads().finally(() => { uploading = null; });
}
async function sendUploads() {
  while (uploads.length) {
    const item = uploads[0];
    const form = new FormData();
    form.append('uid', item.uid); form.append('kind', item.kind);
    if (item.event) form.append('event', item.event);
    form.append('file', item.blob, 'capture');
    try { await call('media', form, true); uploads.shift(); } catch (error) {
      if (error.status || ++item.tries > 20) { uploads.shift(); if (error.status === 409 && !over) fatal(error); }
      else await wait(3000);
    }
  }
}

// --- lobby --------------------------------------------------------------------

if ($('continue')) {
  $('continue').addEventListener('click', async () => {
    problem(''); $('continue').disabled = true;
    try {
      if (config.seb) await safeExamBrowser();
      if (!config.consented) await call('consent', { version: config.version });
      config.consented = true;
      const state = await call('prepare', {});
      page = state.page; on = state.switches; number = state.number;
      tabs?.postMessage(config.api + config.suffix);
      await setup();
    } catch (error) { problem(error.message); $('continue').disabled = false; }
  });
  // Only now does a click do something.
  $('continue').disabled = false; $('loading').hidden = true;
}

// Only one tab can use the camera on some systems. When an exam is opened in
// another tab, this one lets go, unless it is a different exam in progress.
const tabs = window.BroadcastChannel && new BroadcastChannel('athina-exam');
tabs?.addEventListener('message', ({ data }) => {
  if (!page || over || (running && data !== config.api + config.suffix)) return;
  fatal(new Failure('An exam was opened in another tab, so this one has stopped. Continue there, or reload this page.', 409));
});

async function safeExamBrowser() {
  const security = window.SafeExamBrowser?.security;
  if (!security) throw new Error('Open this exam in Safe Exam Browser.');
  if (!security.configKey) await new Promise((resolve) => security.updateKeys(resolve));
  await call('seb', { url: location.href.split('#')[0], hash: security.configKey });
}

// --- getting ready --------------------------------------------------------------

function step(label, button, action) {
  const item = document.createElement('li'), press = document.createElement('button');
  const status = document.createElement('span');
  press.type = 'button'; press.textContent = button; status.setAttribute('role', 'status');
  item.append(label + ' ', press, ' ', status);
  $('steps').append(item);
  return { press, done: new Promise((resolve) => {
    press.addEventListener('click', async () => {
      press.disabled = true; status.className = ''; status.textContent = 'Working…';
      try { status.textContent = (await action()) || 'Done'; status.className = 'good'; press.hidden = true; resolve(); }
      catch (error) { status.className = 'error'; status.textContent = readable(error); press.disabled = false; }
    });
  }) };
}

function readable(error) {
  if (error.name === 'NotAllowedError') return 'Permission was not given. Allow it in the browser and try again.';
  if (error.name === 'NotFoundError') return 'No camera was found.';
  if (['NotReadableError', 'AbortError'].includes(error.name)) {
    return 'Something else is using it, or the computer does not allow it. Close other tabs and programs that use the camera '
      + `(Zoom, Teams, another browser), then press the button again. If that does not help, restart the browser. (${error.message})`;
  }
  return error.message;
}

async function setup() {
  show('setup');
  if (deadline !== null) $('setup-note').textContent = 'Your time is already running. Finish these steps to continue.';
  if (on.camera) {
    camera = new Camera($('self'));
    await step('Camera, without sound.', 'Turn on the camera', async () => {
      try { await startCamera(); } catch (error) {
        throw new Error(readable(error) + ' If it still does not work, tell your instructor now. They can let you continue without it; then reload this page.');
      }
      captureList();
    }).done;
  }
  if (on.id_snapshots) {
    await step('Photo. Face the camera in good light. If your instructor asked for an ID, hold it next to your face.',
      'Take the photo', async () => {
        const form = new FormData();
        form.append('uid', uuid()); form.append('kind', 'id_start'); form.append('file', await camera.snapshot(), 'photo');
        await call('media', form, true);
      }).done;
  }
  if (on.screen_share) {
    screenShare = new Screen();
    let tries = 0;
    await step('Screen. Choose “Entire screen”, the one this page is on. The page then takes a few seconds to find itself there.', 'Share the screen', async () => {
      if (!Screen.supported) throw new Error('This browser cannot share the screen. Use Chrome, Edge or Firefox on a computer.');
      const seen = await startScreen(++tries >= 3); captureList();
      if (!seen) return 'This page was not found on the shared screen. You can continue; your instructor will see this.';
    }).done;
  }
  if (on.gaze || on.liveness || on.phone) {
    await step('Camera checks. Sit as you will during the exam.', 'Load', async () => {
      let missing = false;
      if (on.gaze || on.liveness) try { await loadFace(); } catch (error) {
        console.error(error); face = null; missing = true; flag('analysis_unavailable', { reason: 'face and eyes' })();
      }
      if (on.phone) try { await loadPhone(); } catch (error) {
        console.error(error); phone = null; missing = true; flag('analysis_unavailable', { reason: 'phone' })();
      }
      return missing ? 'Not everything works in this browser. You can continue; your instructor will see this.' : 'Ready';
    }).done;
  }
  if (on.gaze && face) {
    let tries = 0;
    await step('Eye tracking. Look at the dot each time it moves: middle, then the four corners.', 'Start', async () => {
      if (on.fullscreen) await enterFullscreen();
      if (!(await runCalibration(++tries >= 3))) return 'Your eyes could not be followed. You can continue; your instructor will see this.';
    }).done;
  }
  if (on.liveness && face && deadline === null) {
    await step('Liveness check. Do what the page asks.', 'Start', async () => { await askLiveness(); }).done;
  }
  $('begin').disabled = false; $('begin').textContent = deadline === null ? 'Start the clock' : 'Continue';
  $('begin').focus();
}

async function enterFullscreen() {
  if (document.fullscreenEnabled && !document.fullscreenElement) {
    // Some systems never answer; the exam must not wait for them.
    try { await Promise.race([document.documentElement.requestFullscreen({ navigationUI: 'hide' }), wait(3000)]); } catch { /* logged by PageWatch */ }
  }
}

const issues = {};
async function startCamera() {
  await camera.start({
    onStop: () => { if (!over) { flag('camera_stopped')(); captureList(); mediaNote('Your camera stopped.', startCameraAgain); } },
    onIssue: (kind, bad, detail, since = 0) => {
      if (bad) issues[kind] ??= flag(kind, detail, performance.now() - since); else { issues[kind]?.(); delete issues[kind]; }
      if (kind === 'virtual_camera') { issues[kind]?.(); delete issues[kind]; }
    } });
  if (over) { camera.stop(); return; } // stopped while the browser was asking
  clips = clips.filter((c) => c.kind !== 'camera_clip');
  clips.push(new Clips(camera.stream, 'camera_clip', 400000, upload));
}
async function startCameraAgain() { await startCamera(); }
async function startScreen(giveUp = false) {
  const surface = await screenShare.start({ onStop: () => {
    if (!over) { flag('screen_stopped')(); captureList(); mediaNote('Screen sharing stopped.', startScreen); } } });
  $('mark').hidden = false;
  const seen = await screenShare.shows($('mark')) !== false;
  if (over) { screenShare.stop(); return seen; }
  if (!seen && !giveUp) {
    screenShare.stop();
    throw new Error('The screen you shared does not show this page. Share the entire screen that this page is on, and keep this page in front.');
  }
  if (!seen) flag('screen_elsewhere')();
  if (surface === 'unknown') flag(screenShare.partial ? 'screen_partial' : 'screen_unverified')();
  clips = clips.filter((c) => c.kind !== 'screen_clip');
  clips.push(new Clips(screenShare.stream, 'screen_clip', 700000, upload));
  return seen;
}

// Now and then, is the exam still on the shared screen? Not while the student is
// elsewhere (logged as leaving the page) or something of ours covers the mark.
async function watchScreen() {
  const clear = () => !over && !document.hidden && document.hasFocus() && !$('prompt').open && $('dot').hidden;
  let end = null, pause = 4000;
  for (;;) {
    await wait(pause);
    if (over) return;
    if (!screenShare.live) { end?.(); end = null; continue; }
    if (!clear()) { pause = 4000; continue; }
    const began = performance.now(), seen = await screenShare.shows($('mark'), clear);
    if (seen === false && !over) end ??= flag('screen_elsewhere', {}, began);
    if (seen) { end?.(); end = null; }
    pause = seen === null ? 4000 : seen ? 30000 + 30000 * Math.random() : 10000;
  }
}

let repair;
function mediaNote(text, action) {
  repair = action; $('media-note').hidden = false; $('media-note').firstElementChild.textContent = text + ' This was logged.';
}
$('refix').addEventListener('click', async () => {
  const action = async () => { await repair(); $('media-note').hidden = true; captureList(); };
  try { await (watch ? watch.expected(action) : action()); } catch (error) { $('media-note').firstElementChild.textContent = readable(error); }
});

function captureList() {
  const items = [];
  if (camera?.live) items.push('Camera: on, no sound');
  if (screenShare?.live) items.push('Screen: on');
  if (on.gaze && face) items.push('Eye and head movement: checked on this computer');
  if (phone) items.push('Phone in view: checked on this computer');
  if (on.log_mouse && running) items.push('Mouse movement');
  $('capture').hidden = !items.length || Boolean(over);
  $('self').hidden = !camera?.live;
  $('recalibrate').hidden = !(on.gaze && face && running);
  $('capture-list').replaceChildren(...items.map((text) => Object.assign(document.createElement('li'), { textContent: text })));
}

// --- face analysis ----------------------------------------------------------------

async function loadFace() {
  const { Face } = await load('face');
  face = new Face(camera.video);
  await face.load();
  face.onError = () => { face = null; flag('analysis_unavailable')(); captureList(); };
  if (!(await face.collect(1500)).length) throw new Error('No measurements.');
}

async function loadPhone() {
  const { PhoneFinder } = await load('phone'), rule = new PhoneRule();
  phone = new PhoneFinder(camera.video, (t, score) => {
    seen.phone = score; if (running) handle(rule.update(t, score));
  });
  phone.onError = () => { phone = null; flag('analysis_unavailable', { reason: 'phone' })(); captureList(); };
  await phone.load();
}

// Only in the instructor's preview: what the checks notice at this moment.
const seen = {};
if (config.suffix) setInterval(() => {
  $('seen').hidden = !running || Boolean(over) || !(attention || phone);
  const looks = attention?.now, parts = [];
  if (attention) parts.push(!looks ? 'looking at the screen' : looks.kind === 'looking_away' ? 'looking ' + looks.direction
    : looks.kind === 'face_missing' ? 'no face' : 'several faces');
  if (phone) parts.push(seen.phone >= 0.4 ? 'phone' : 'no phone');
  $('seen').textContent = 'Preview only. Noticed now: ' + parts.join(', ');
}, 300);

// Returns false when the eyes could not be followed and a usual screen is assumed.
async function runCalibration(giveUp = false) {
  const dot = $('dot'), perDot = [];
  dot.hidden = false;
  try {
    for (const [x, y] of DOTS) {
      dot.style.left = x + '%'; dot.style.top = y + '%';
      await wait(900); // time for the eyes to arrive
      perDot.push(await face.collect(1100));
    }
  } finally { dot.hidden = true; }
  const good = followed(perDot), measured = good ? calibrate(perDot) : giveUp ? usualRange(perDot) : null;
  if (!measured && perDot.flat().filter((s) => s.faces === 1).length >= 15) {
    throw new Error('Your eyes did not follow the dot. Look straight at it each time it moves, until it is gone. Then try again.');
  }
  if (!measured) throw new Error('Your face was not clearly visible. Improve the light, face the camera, and try again.');
  range = measured;
  if (attention) attention.range = range;
  flag(good ? 'recalibrated' : 'calibration_failed')();
  return good;
}

$('recalibrate').addEventListener('click', async () => {
  pauseAttention = true;
  try { await runCalibration(); say('Eye tracking recalibrated.'); } catch (error) { say(error.message); $('capture-list').lastElementChild.textContent = error.message; }
  resumeAttention();
});

let pauseAttention = false;
const openLooks = {};
function resumeAttention() { handle(attention?.reset() ?? []); pauseAttention = false; }
function handle(changes) {
  for (const c of changes) {
    if (c.kind === 'repeated_glances') flag(c.kind, c.detail, c.began, c.ended);
    else if (c.phase === 'start') openLooks[c.kind] ??= flag(c.kind, c.detail, c.began);
    else { openLooks[c.kind]?.(); delete openLooks[c.kind]; }
  }
}
function startAttention() {
  if (!on.gaze || !face || !range) return;
  attention = new Attention(range);
  face.listen((t, sample) => { if (!pauseAttention && !document.hidden) handle(attention.update(t, sample)); });
}

// Two tries, then the exam goes on and a person looks at the clip.
async function askLiveness() {
  const kinds = Object.keys(PROMPTS);
  pauseAttention = true; face.pace = 50; if (phone) phone.paused = true; // blinks are short
  try {
    for (let attempt = 0; attempt < 2; attempt++) {
      // The second try asks for something else.
      const [kind] = kinds.splice(crypto.getRandomValues(new Uint32Array(1))[0] % kinds.length, 1);
      const check = new Liveness(kind, range?.yaw ?? 0);
      const dialog = $('prompt');
      $('prompt-title').textContent = 'Quick check'; $('prompt-text').textContent = PROMPTS[kind];
      $('prompt-buttons').replaceChildren();
      if (!dialog.open) dialog.showModal();
      const began = performance.now();
      const passed = await new Promise((resolve) => {
        const timer = setTimeout(() => { off(); resolve(false); }, 12000);
        const off = face.listen((t, s) => { 
          const done = check.update(s);
          if (kind === 'blink') $('prompt-text').textContent = `${PROMPTS[kind]} Seen: ${Math.min(check.blinks, 2)} of 2.`;
          if (done) { clearTimeout(timer); off(); resolve(true); }
        });
      });
      if (passed) { flag('liveness_passed', { prompt: kind }, began)(); return; }
      if (attempt === 1) flag('liveness_failed', { prompt: kind }, began)();
    }
  } finally { $('prompt').close(); if (face) face.pace = 200; if (phone) phone.paused = false; resumeAttention(); }
}
$('prompt').addEventListener('cancel', (e) => { if (!$('prompt-buttons').children.length) e.preventDefault(); });

// --- the exam ----------------------------------------------------------------------

$('begin').addEventListener('click', async () => {
  $('begin').disabled = true; problem('');
  if (on.fullscreen) await enterFullscreen();
  try {
    const data = await call('begin', {});
    questions = data.questions;
    if (data.finished) { finished('Time is up. Your saved answers were submitted.'); return; }
  } catch (error) { if (!fatal(error)) { problem(error.message); $('begin').disabled = false; } return; }
  running = true;
  render(); show('paper'); $('bar').hidden = false;
  watch = new PageWatch(on, flag, (left) => { $('fullscreen-note').hidden = !left; });
  startAttention(); captureList(); tick(); setInterval(tick, 500);
  setInterval(flush, config.ping * 1000);
  setInterval(() => { if (dirty.size) save(); }, 3000);
  plan();
  if (on.screen_share) watchScreen();
  if (dirty.size) save();
});
$('refull').addEventListener('click', enterFullscreen);

// Random moments, spread over the remaining time.
function plan() {
  const left = deadline - performance.now(), moments = () => {
    const slot = left * 0.9 / config.checks;
    return Array.from({ length: config.checks }, (_, i) => (i + 0.1 + 0.8 * Math.random()) * slot);
  };
  if (on.id_snapshots) moments().forEach((ms) => setTimeout(async () => { if (!over && camera.live) upload('id_random', await camera.snapshot()); }, ms));
  if (on.screen_share) moments().forEach((ms) => setTimeout(async () => { if (!over && screenShare.live) upload('screen_snap', await screenShare.snapshot()); }, ms));
  if (on.liveness) moments().forEach((ms) => setTimeout(() => { if (!over && face && !$('prompt').open && !document.hidden) askLiveness(); }, ms));
}

const storeKey = () => 'athina-exam:' + config.base + ':' + config.suffix + number;
const dirty = new Set();
let answers = {};

function render() {
  let kept = {};
  try { kept = JSON.parse(localStorage.getItem(storeKey())) || {}; } catch { /* storage is off */ }
  const list = $('questions');
  list.replaceChildren();
  questions.forEach((q, index) => {
    // Answers that never reached the server before a crash or reload.
    if (kept[q.n] && kept[q.n].every((p) => p < q.options.length)) { q.chosen = kept[q.n]; dirty.add(q.n); }
    answers[q.n] = q.chosen;
    const box = document.createElement('fieldset'), legend = document.createElement('legend');
    box.className = 'question';
    legend.className = 'pre';
    legend.textContent = (index + 1) + '. ' + q.text;
    const points = document.createElement('p');
    points.className = 'points';
    points.textContent = q.points + (q.points === 1 ? ' point' : ' points') + (q.kind === 'multiple' ? ' · choose all that apply' : '');
    box.append(legend, points);
    if (q.image) box.append(Object.assign(document.createElement('img'), { src: config.base + 'image/' + q.n + '/' + config.suffix, alt: q.alt }));
    q.options.forEach((text, position) => {
      const label = document.createElement('label'), input = document.createElement('input');
      label.className = 'check';
      input.type = q.kind === 'multiple' ? 'checkbox' : 'radio';
      input.name = 'q' + q.n; input.checked = q.chosen.includes(position);
      input.addEventListener('change', () => {
        answers[q.n] = [...box.querySelectorAll('input')].flatMap((el, i) => el.checked ? [i] : []);
        dirty.add(q.n); keepLocal(); clearTimeout(saveTimer); saveTimer = setTimeout(save, 500);
      });
      label.append(input, ' ' + text);
      box.append(label);
    });
    if (q.kind !== 'multiple') {
      const clear = Object.assign(document.createElement('button'), { type: 'button', textContent: 'Clear answer', className: 'quiet' });
      clear.setAttribute('aria-label', 'Clear answer to question ' + (index + 1));
      clear.addEventListener('click', () => {
        box.querySelectorAll('input').forEach((el) => { el.checked = false; });
        answers[q.n] = []; dirty.add(q.n); keepLocal(); save();
      });
      box.append(clear);
    }
    list.append(box);
  });
}

function keepLocal() {
  try { localStorage.setItem(storeKey(), JSON.stringify(Object.fromEntries([...dirty].map((n) => [n, answers[n]])))); } catch { /* storage is off */ }
}

let saveTimer, saving = false;
async function save() {
  if (saving || over || !dirty.size) return;
  saving = true;
  const sent = Object.fromEntries([...dirty].map((n) => [n, answers[n]]));
  $('saved').textContent = 'Saving…';
  try {
    await call('save', { answers: sent });
    for (const n of Object.keys(sent)) if (answers[n] === sent[n]) dirty.delete(Number(n));
    keepLocal(); problem('');
    $('saved').textContent = dirty.size ? 'Saving…' : 'All answers saved';
  } catch (error) {
    if (!fatal(error)) { $('saved').textContent = 'Not saved yet'; problem(error.message + ' Your answers are kept on this computer and sent when it works again. Keep this page open.'); }
  } finally { saving = false; }
}

const warned = new Set();
function tick() {
  if (over) return;
  const left = Math.max(0, deadline - performance.now()), seconds = Math.ceil(left / 1000);
  const h = Math.floor(seconds / 3600), m = Math.floor(seconds / 60) % 60, s = String(seconds % 60).padStart(2, '0');
  $('timer').textContent = h ? h + ':' + String(m).padStart(2, '0') + ':' + s : m + ':' + s;
  $('timer').classList.toggle('low', seconds <= 60);
  for (const mark of [300, 60]) if (seconds <= mark && seconds > mark - 5 && !warned.has(mark)) { warned.add(mark); say(mark / 60 + (mark === 60 ? ' minute left' : ' minutes left')); }
  if (left <= 0) submit('Time is up. Your answers were submitted.');
}

$('submit').addEventListener('click', () => {
  const empty = questions.filter((q) => !answers[q.n].length).length, dialog = $('prompt');
  $('prompt-title').textContent = 'Submit now?';
  $('prompt-text').textContent = empty ? empty + (empty === 1 ? ' question has' : ' questions have') + ' no answer. You cannot change anything after submitting.' : 'You cannot change anything after submitting.';
  const yes = Object.assign(document.createElement('button'), { type: 'button', textContent: 'Submit' });
  const no = Object.assign(document.createElement('button'), { type: 'button', textContent: 'Keep working', className: 'quiet' });
  yes.addEventListener('click', () => { dialog.close(); submit('Your answers are in. You can close this page.'); });
  no.addEventListener('click', () => dialog.close());
  $('prompt-buttons').replaceChildren(yes, ' ', no);
  dialog.showModal();
});

let submitting = false;
async function submit(text) {
  if (submitting || over) return;
  submitting = true; $('questions').inert = true; $('submit').disabled = true;
  await flush();
  for (;;) {
    try { await call('submit', { answers }); finished(text); break; } catch (error) {
      if (fatal(error)) break;
      problem(error.message + ' Trying again to submit. Keep this page open.');
      await wait(2000);
    }
  }
}

function finished(text) {
  try { localStorage.removeItem(storeKey()); } catch { /* storage is off */ }
  problem(''); $('done-text').textContent = text; $('bar').hidden = true;
  shutdown(true).then(() => { if (document.fullscreenElement) document.exitFullscreen(); });
  show('done'); say(text);
}

// Stop capturing at once; what was already recorded for a flag still goes out.
async function shutdown(send = false) {
  if (over) return;
  over = true;
  watch?.stop(); face?.stop(); phone?.stop();
  ongoing.forEach((e) => { e.duration = performance.now() - e.began; pending.set(e.uid, e); });
  ongoing.clear();
  const last = Promise.all(clips.map((c) => c.stop()));
  await last;
  camera?.stop(); screenShare?.stop(); captureList();
  if ($('prompt').open) $('prompt').close();
  if (send) { flushing = false; await flush(); await uploading; }
  over = 'stopped';
}

addEventListener('beforeunload', (e) => { if (running && !over) e.preventDefault(); });
addEventListener('pagehide', () => { if (running && !over) flush(); });
