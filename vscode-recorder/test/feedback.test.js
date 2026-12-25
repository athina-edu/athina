'use strict';
const test = require('node:test');
const assert = require('node:assert');
const { execFileSync } = require('child_process');
const fs = require('fs');
const os = require('os');
const path = require('path');
const f = require('../lib/feedback');
const { Git } = require('../lib/git');

test('server addresses: https only, no credentials', () => {
  for (const ok of ['https://a.example.edu/recorder/connect/?x', 'a.example.edu', ' https://a.example.edu ']) assert.strictEqual(f.parseOrigin(ok), 'https://a.example.edu');
  assert.strictEqual(f.parseOrigin('http://localhost:8000/'), 'http://localhost:8000');
  for (const bad of ['http://a.example.edu', 'https://u:p@a.example.edu', 'javascript:alert(1)', 'file:///etc', '', null]) assert.strictEqual(f.parseOrigin(bad), null, String(bad));
});

test('repository addresses', () => {
  for (const same of ['https://Git.example.edu/c/a.git', 'https://git.example.edu/c/a/', 'https://oauth2:x@git.example.edu/c/a.git',
    'git@git.example.edu:c/a.git', 'ssh://git@git.example.edu/c/a.git', 'ssh://git@git.example.edu:2222/c/a.git']) {
    assert.strictEqual(f.repoKey(same), 'git.example.edu/c/a', same);
  }
  assert.strictEqual(f.repoKey(''), '');
  assert.deepStrictEqual(f.safeClone('https://g.example.edu/c/sql-1.git'), { url: 'https://g.example.edu/c/sql-1.git', base: 'https://g.example.edu', host: 'g.example.edu', name: 'sql-1' });
  for (const bad of ['ext::sh -c id', '--upload-pack=x', 'http://g.example.edu/a', 'file:///a', 'https://u:p@g/a', 'git@g:a']) assert.strictEqual(f.safeClone(bad), null, bad);
  assert.deepStrictEqual(['../..', 'CSCI 330: SQL?', 'con', 'a/b'].map(f.folderName), ['-', 'CSCI 330- SQL-', 'assignment', 'a-b']);
});

const issue = (iid, fields) => ({ iid, title: 'A — Grade Report', body: 'x', running: false, grade: null, comments: [], ...fields });
test('news: only what was not there before', () => {
  const comment = { id: 5, author: 'Robin', body: 'Look at **q2**', mine: false };
  let { seen, items } = f.news(undefined, [issue(1, { comments: [comment] })]);
  assert.deepStrictEqual(items, []); // the first look is not news
  const step = (...issues) => { const r = f.news(seen, issues); seen = r.seen; return r.items.map((i) => f.headline(i, 'SQL 1')); };
  assert.deepStrictEqual(step(issue(1, { comments: [comment] })), []);
  assert.deepStrictEqual(step(issue(2, { body: '## ⏳', running: true }), issue(1, { comments: [comment] })), []);
  assert.deepStrictEqual(step(issue(2, { grade: '61 / 100', body: 'done' })), ['SQL 1: 61 / 100. Your feedback is ready.']);
  assert.deepStrictEqual(step(issue(2, { grade: '61 / 100', body: 'done' }), issue(1, { comments: [comment] })), []); // 1 came back
  assert.deepStrictEqual(step(issue(1, { comments: [comment, { ...comment, id: 6 }, { ...comment, id: 7, mine: true }] })), ['Robin on SQL 1: Look at q2']);
  assert.deepStrictEqual(step(issue(3, { title: 'A — Not graded: the coding recorder is required' })), ['SQL 1: Not graded: the coding recorder is required']);
  assert.strictEqual(f.latestGrade([issue(4, { grade: '1 / 2' }), issue(9), issue(6, { grade: '2 / 2' })]), '2 / 2');
});

test('git failures in plain words', () => {
  const kind = (text) => f.explain(text, 'git.example.edu').kind;
  assert.strictEqual(kind("fatal: unable to access 'https://g/': Could not resolve host: g"), 'network');
  assert.strictEqual(kind("fatal: unable to access 'https://g/': Failed to connect to g port 443 after 9 ms"), 'network');
  assert.strictEqual(kind(' ! [rejected]  HEAD -> main (fetch first)\nerror: failed to push some refs'), 'behind');
  assert.strictEqual(kind("fatal: unable to access 'https://g/': The requested URL returned error: 403"), 'auth');
  assert.strictEqual(kind('CONFLICT (content): Merge conflict in a'), 'conflict');
  assert.strictEqual(f.explain('remote: GitLab: You are not allowed to push', 'g').text, 'GitLab: You are not allowed to push');
});

test('git: status, commit, a group member who was quicker, and a real conflict', async (t) => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'athina-git-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const at = (...p) => path.join(root, ...p), sh = (cwd, ...a) => execFileSync('git', a, { cwd, stdio: 'pipe' }).toString();
  const saved = { ...process.env };
  Object.assign(process.env, { GIT_CONFIG_GLOBAL: at('none'), GIT_CONFIG_NOSYSTEM: '1' });
  t.after(() => { process.env = saved; });
  const git = new Git('git', null), me = { name: 'alice', email: 'alice@example.edu' }, bob = { name: 'bob', email: 'b@example.edu' };
  sh(root, 'init', '-q', '--bare', '-b', 'main', 'hub.git');
  await git.clone(at('hub.git'), at('a'));
  fs.writeFileSync(at('a', 'über ä.sql'), 'one\n');
  let s = await git.status(at('a'));
  assert.deepStrictEqual([s.branch, s.files], ['main', [{ code: '??', path: 'über ä.sql' }]]);
  assert.strictEqual(await git.commit(at('a'), 'First', me), true);
  assert.strictEqual(await git.commit(at('a'), 'Again', me), false);
  await git.push(at('a'), 'main', me);
  assert.match(sh(at('hub.git'), 'log', '-1', '--format=%an %ae %s'), /^alice alice@example.edu First/);
  await git.clone(at('hub.git'), at('b'));
  fs.writeFileSync(at('b', 'b.sql'), 'b\n');
  await git.commit(at('b'), 'From Bob', bob); await git.push(at('b'), 'main', bob);
  fs.writeFileSync(at('a', 'a.sql'), 'a\n');
  await git.commit(at('a'), 'More', me); await git.push(at('a'), 'main', me); // takes in Bob's work by itself
  assert.ok(fs.existsSync(at('a', 'b.sql')));
  fs.writeFileSync(at('a', 'b.sql'), 'alice\n'); await git.commit(at('a'), 'x', me); await git.push(at('a'), 'main', me);
  fs.writeFileSync(at('b', 'b.sql'), 'bob\n'); await git.commit(at('b'), 'y', bob);
  await assert.rejects(git.push(at('b'), 'main', bob), { kind: 'conflict' });
  s = await git.status(at('b'));
  assert.deepStrictEqual([s.conflict, s.files, s.ahead > 0, s.behind > 0], [false, [], true, true]);
  assert.strictEqual(fs.readFileSync(at('b', 'b.sql'), 'utf8'), 'bob\n');
});
