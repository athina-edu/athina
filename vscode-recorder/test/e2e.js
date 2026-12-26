'use strict';
// Runs inside a real VS Code. See docs/recorder.md for how to start it.
const vscode = require('vscode');
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const ANSWER = ['SELECT d.dept_name, COUNT(*) AS n', 'FROM departments d', 'JOIN dept_emp e ON e.dept_no = d.dept_no',
  "WHERE e.to_date = '9999-01-01'", 'GROUP BY d.dept_name;', ''].join('\n');

/** What a browser would do between openExternal and the final page. */
async function browser(uri, app) {
  const jar = {};
  const go = async (url, options = {}) => {
    const reply = await fetch(url, { redirect: 'manual', ...options,
      headers: { Cookie: Object.entries(jar).map(([k, v]) => `${k}=${v}`).join('; '), Referer: url, ...options.headers } });
    for (const c of reply.headers.getSetCookie()) { const [k, v] = c.split(';')[0].split('='); jar[k] = v; }
    return reply;
  };
  const url = uri.toString(true);
  const page = await (await go(url)).text();
  const field = (n) => new RegExp(`name="${n}" value="([^"]+)"`).exec(page)[1];
  const sent = await go(url.split('?')[0], { method: 'POST',
    body: new URLSearchParams({ csrfmiddlewaretoken: field('csrfmiddlewaretoken'), a: field('a'), c: field('c'), agree: 'yes' }) });
  const state = new URL(sent.headers.get('location')).searchParams.get('state');
  const done = await (await go(`${new URL(url).origin}/recorder/connect/callback/?code=x&state=${state}`)).text();
  const code = /connect\?code=([\w-]+)/.exec(done)[1];
  while (!app.waiting) await sleep(50);
  app.waiting(code);
}

exports.run = async () => {
  const root = vscode.workspace.workspaceFolders[0].uri.fsPath;
  const { app } = await vscode.extensions.getExtension('athina-edu.athina-recorder').activate();
  app.confirm = async () => 'Continue';
  app.browse = (uri) => { browser(uri, app).catch((e) => console.error(e)); return Promise.resolve(true); };
  await app.connect();
  assert.ok(app.recorder, 'recording started');
  // Keep our own copy: the regular upload empties the queue as we go.
  const seen = app.recorder.log.pending.map((l) => JSON.parse(l));
  const listen = (log) => { const add = log.add; log.add = function (k, f) { add.call(this, k, f); seen.push({ k, ...f }); }; };
  listen(app.recorder.log);
  const events = () => seen;
  await app.sync();
  assert.strictEqual(app.recorder.log.pending.length, 0, 'first upload accepted: ' + app.status.tooltip);

  const open = async (name) => vscode.window.showTextDocument(await vscode.workspace.openTextDocument(path.join(root, name)));
  const last = (kind) => events().filter((e) => e.k === kind).pop();
  const results = {};

  await open('q1.sql');
  for (const c of 'select 1;') await vscode.commands.executeCommand('type', { text: c });
  results.type = last('edit').o;

  await vscode.env.clipboard.writeText(ANSWER);
  await vscode.commands.executeCommand('editor.action.clipboardPasteAction');
  await sleep(700);
  results.paste_out = last('edit').o;
  await vscode.commands.executeCommand('undo');
  results.undo = last('edit').o;
  await vscode.commands.executeCommand('redo');
  await vscode.workspace.saveAll();

  await vscode.commands.executeCommand('editor.action.selectAll');
  await vscode.commands.executeCommand('editor.action.clipboardCopyAction');
  await sleep(300);
  await open('q2.sql');
  await vscode.commands.executeCommand('editor.action.clipboardPasteAction');
  await sleep(700);
  results.paste_in = last('edit').o;
  await vscode.workspace.saveAll();

  // An agent edits a file the student is not looking at.
  const edit = new vscode.WorkspaceEdit();
  edit.insert(vscode.Uri.file(path.join(root, 'q3.sql')), new vscode.Position(0, 0), ANSWER.replace(/dept/g, 'team'));
  await vscode.workspace.applyEdit(edit);
  results.background = [last('edit').o, last('edit').a];
  await vscode.workspace.saveAll();

  // Another program writes to a closed file, an open file, and a new one.
  fs.writeFileSync(path.join(root, 'q4.sql'), ANSWER.replace(/dept/g, 'closed'));
  await sleep(2500);
  results.disk_closed = last('disk')?.f;
  await open('q5.sql');
  fs.writeFileSync(path.join(root, 'q5.sql'), ANSWER.replace(/dept/g, 'opened'));
  await sleep(3000);
  results.disk_open = last('disk')?.f;
  fs.writeFileSync(path.join(root, '.env'), 'PASSWORD=topsecret');
  fs.writeFileSync(path.join(path.dirname(root), 'outside.txt'), 'not yours');

  // Terminal, including an interactive program.
  const terminal = vscode.window.createTerminal({ name: 't', cwd: root, shellPath: '/bin/bash' });
  terminal.show();
  for (let i = 0; i < 40 && !terminal.shellIntegration; i++) await sleep(250);
  results.shellIntegration = !!terminal.shellIntegration;
  terminal.sendText('echo hello-$((40+2)) --password=topsecret');
  await sleep(1500);
  terminal.sendText('python3 -i -q');
  await sleep(1500);
  terminal.sendText('print("inter" + "active", 6*7)');
  await sleep(1000);
  terminal.sendText('exit()');
  await sleep(1000);
  // GNU readline, which is also what the mysql client uses.
  terminal.sendText('PYTHON_BASIC_REPL=1 python3 -i -q');
  await sleep(1200);
  terminal.sendText('print("read" + "line", 6*8)');
  await sleep(700);
  terminal.sendText('exit()');
  await sleep(1200);
  results.cmd = events().filter((e) => e.k === 'cmd').map((e) => e.line);
  results.out = events().filter((e) => e.k === 'out').map((e) => e.x).join('');
  terminal.dispose();

  const everything = JSON.stringify(events());
  results.leaks = ['topsecret', 'not yours'].filter((s) => everything.includes(s));
  results.kinds = [...new Set(events().map((e) => e.k))].sort();
  assert.ok(!results.kinds.includes('exts'), 'the list of extensions is nobody\'s business');
  await app.sync();
  results.pendingAfterSync = app.recorder.log.pending.length;
  results.status = app.status.text;

  await app.pause();
  fs.writeFileSync(path.join(root, 'q6.sql'), ANSWER.replace(/dept/g, 'paused'));
  await sleep(1500);
  await app.unpause();
  await app.sync();
  results.final = [app.status.text, app.recorder.log.pending.length];
  fs.writeFileSync(process.env.ATHINA_E2E_OUT, JSON.stringify(results, null, 1));
};
