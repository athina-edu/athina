'use strict';
const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
const core = require('../lib/core');
const { SessionLog, upload } = require('../lib/log');

const ID = '0f8fad5b-d9cb-469f-a165-70867728950e';

test('setup links: https only, exact shape', () => {
  assert.deepStrictEqual(core.parseSetup(` https://a.example.edu/recorder/setup/${ID}/ `), { origin: 'https://a.example.edu', assignment: ID });
  assert.ok(core.parseSetup(`http://127.0.0.1:8000/recorder/setup/${ID}/`));
  for (const bad of [`http://a.example.edu/recorder/setup/${ID}/`, `https://user@evil/recorder/setup/${ID}/`,
    `https://a/recorder/setup/${ID}/../x`, `https://a/x?/recorder/setup/${ID}/`, 'javascript:alert(1)', '', null, 5]) {
    assert.strictEqual(core.parseSetup(bad), null, String(bad));
  }
});

test('only ordinary files inside the folder are recorded', () => {
  for (const ok of ['q1.sql', 'src/Main.java', 'a b/ü.R', 'environment.py']) assert.ok(core.isTracked(ok), ok);
  for (const no of ['../q1.sql', '/etc/passwd', '.git/config', '.env', '.env.local', 'credentials.txt', 'id_rsa', 'a/key.pem',
    'x.png', 'node_modules/a.js', '.athina/recorder.json', 'a\\b', '', 'driver.jar']) assert.ok(!core.isTracked(no), no);
});

test('passwords are removed from terminal text', () => {
  const cases = {
    'mysql -u root -psecret employees': 'mysql -u root -p[removed] employees',
    "mysql -uroot -p'a b' x": 'mysql -uroot -p[removed] x',
    'mysql -u root -p employees': 'mysql -u root -p employees',
    'mysql --password=secret': 'mysql --password=[removed]',
    'MYSQL_PWD=secret mysql': 'MYSQL_PWD=[removed] mysql',
    "CREATE USER a IDENTIFIED BY 'secret';": 'CREATE USER a IDENTIFIED BY [removed];',
    'git clone https://oauth2:secret@host/x.git': 'git clone https://oauth2:[removed]@host/x.git',
    'curl -H "Authorization: Bearer secret"': 'curl -H "Authorization: Bearer [removed]',
    'echo glpat-secretsecret': 'echo glpat-[removed]',
    'ls -p src': 'ls -p src', 'SELECT * FROM t;': 'SELECT * FROM t;',
  };
  for (const [input, output] of Object.entries(cases)) assert.strictEqual(core.redact(input), output);
});

test('terminal: a slowly typed password is still removed; big results do not hide later queries', () => {
  const out = [];
  const filter = new core.TerminalFilter((x) => out.push(x), { burst: 200 });
  let now = 10000;
  for (const c of "mysql> SET PASSWORD = 'hunter2';") filter.push(c, now += 1500);
  filter.push('\r\n', now += 100);
  filter.push('row row row\r\n'.repeat(1000), now += 3000);
  filter.push('mysql> select 2;\r\n', now += 5000);
  const text = out.join('');
  assert.ok(!text.includes('hunter2'));
  assert.ok(text.includes('[output shortened]') && text.includes('select 2;') && text.length < 600);
});

test('terminal: backspaces applied, full-screen programs ignored', () => {
  const out = [];
  const filter = new core.TerminalFilter((x) => out.push(x));
  filter.push('selcet\b \b\b \b\b \bect 1;\r\n\x1b[?1049hVIM SCREEN\r\n\x1b[?1049l$ done\r\n', 1);
  assert.strictEqual(out.join(''), 'select 1;\n$ done\n');
});

test('terminal: redrawn prompts show only the final line', () => {
  assert.strictEqual(core.cleanTerminal('\r\x1b[K>>> p\r\x1b[K>>> pr\x1b[1Dx\r\n\x1b=ok\x1b(B\r\n'), '>>> px\nok\n');
  assert.strictEqual(core.cleanTerminal('mysql> selet 1;\x1b[4D\x1b[1@c\r\n'), 'mysql> select 1;\n');
});

test('where an edit came from', () => {
  const ch = (...texts) => texts.map((text) => ({ text, rangeOffset: 0, rangeLength: 0 }));
  const paste = { text: 'a b\nc d', inside: false, at: 1000 };
  assert.strictEqual(core.originOf(ch('x'), undefined, null, 0), 'type');
  assert.strictEqual(core.originOf(ch('\n    '), undefined, null, 0), 'type');
  assert.strictEqual(core.originOf(ch('()'), undefined, null, 0), 'type');
  assert.strictEqual(core.originOf(ch('select'), undefined, null, 0), 'auto');
  assert.strictEqual(core.originOf(ch('x'), 1, paste, 1001), 'undo');
  assert.strictEqual(core.originOf(ch('  a b\r\n  c d'), undefined, paste, 1200), 'paste_out');
  assert.strictEqual(core.originOf(ch('a b\nc d'), undefined, { ...paste, inside: true }, 1200), 'paste_in');
  assert.strictEqual(core.originOf(ch('a b\nc d', 'a b\nc d'), undefined, paste, 1200), 'paste_out');
  assert.strictEqual(core.originOf(ch('something else'), undefined, paste, 1200), 'auto');
  assert.strictEqual(core.originOf(ch('a b\nc d'), undefined, paste, 9000), 'auto');
});

const temp = () => fs.mkdtempSync(path.join(os.tmpdir(), 'athrec-'));

/** A stand-in for the server's chain check. */
function server(options = {}) {
  const s = { next: 0, hash: null, calls: 0, lines: [] };
  s.post = async (_name, body) => {
    s.calls++;
    s.hash ??= core.genesis(body.session);
    if (options.fail?.(s.calls)) throw new Error('offline');
    if (body.first !== s.next) return { status: 409, body: { next: s.next, hash: s.hash } };
    for (const line of body.events) { s.hash = core.advance(s.hash, line); s.lines.push(line); }
    assert.strictEqual(s.hash, body.last);
    s.next += body.events.length;
    if (options.lose?.(s.calls)) throw new Error('answer lost');
    return { status: 200, body: {} };
  };
  return s;
}

test('uploads in batches, survives lost answers and crashes', async () => {
  const dir = temp(), log = new SessionLog(dir);
  log.add('start');
  for (let i = 0; i < 4000; i++) log.add('hb');
  log.flush();
  const s = server({ lose: (n) => n === 2 });
  await assert.rejects(upload(log, ID, s.post));
  await upload(log, ID, s.post);
  assert.strictEqual(s.next, 4001);
  assert.strictEqual(log.pending.length, 0);

  // After a crash the file is all that is left, possibly with half a line.
  fs.appendFileSync(log.file, '{"q":4001,"t"');
  assert.strictEqual(SessionLog.leftovers(dir, 'x').length, 0); // may still be open elsewhere
  const [left] = SessionLog.leftovers(dir, 'x', -1);
  assert.strictEqual(left.pending.length, 4001);
  await upload(left, ID, s.post); // recognises that the server has it all
  assert.strictEqual(s.lines.length, 4001);
  assert.deepStrictEqual(SessionLog.leftovers(dir, log.id, -1), []);
});

test('a finished session is picked up at once', () => {
  const dir = temp(), log = new SessionLog(dir);
  log.add('start'); log.close('closed');
  assert.strictEqual(SessionLog.leftovers(dir, 'x').length, 1);
});

test('a server with a different log is not followed', async () => {
  const log = new SessionLog(temp());
  log.add('start'); log.add('hb');
  await assert.rejects(upload(log, ID, async () => ({ status: 409, body: { next: 1, hash: 'f'.repeat(64) } })), { status: 422 });
});
