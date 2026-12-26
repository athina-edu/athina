'use strict';
// The side bar inside a real VS Code, against a running Athina and a stand-in GitLab that
// serves /alice/hw.git, tests each push, and posts a corrected score when the file $ATHINA_CORRECT appears.
// The window must have a .code-workspace open, so that adding a folder does not restart it.
const vscode = require('vscode');
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const { ATHINA_ORIGIN: ORIGIN, ATHINA_GITLAB: GITLAB, ATHINA_E2E_OUT: OUT } = process.env;
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
async function until(what, check, seconds = 25) {
  for (const end = Date.now() + seconds * 1000; Date.now() < end; await sleep(150)) { const found = await check(); if (found) return found; }
  throw new Error('waited in vain for ' + what);
}
/** An outside script turns these requests into pictures. */
async function picture(name) {
  if (!process.env.ATHINA_SHOTS) return;
  await sleep(700);
  const file = path.join(process.env.ATHINA_SHOTS, name);
  fs.writeFileSync(file + '.want', '');
  await until('picture ' + name, () => !fs.existsSync(file + '.want'), 10).catch(() => {});
}

async function browser(uri, app) {
  const jar = {};
  const go = async (url, options = {}) => {
    const reply = await fetch(url.replace('https://localhost', 'http://localhost'), { redirect: 'manual', ...options,
      headers: { Cookie: Object.entries(jar).map(([k, v]) => `${k}=${v}`).join('; '), Referer: url, ...options.headers } });
    for (const c of reply.headers.getSetCookie()) { const [k, v] = c.split(';')[0].split('='); jar[k] = v; }
    return reply;
  };
  const url = uri.toString(true), page = await (await go(url)).text();
  const field = (n) => new RegExp(`name="${n}" value="([^"]+)"`).exec(page)[1];
  const sent = await go(url.split('?')[0], { method: 'POST', body: new URLSearchParams({ csrfmiddlewaretoken: field('csrfmiddlewaretoken'), c: field('c'), h: field('h') }) });
  const back = await go(sent.headers.get('location'));
  const done = await (await go(back.headers.get('location'))).text();
  const code = /connect\?code=([\w-]+)/.exec(done)[1];
  await until('the box', () => app.waiting);
  app.waiting(code);
}

exports.run = async () => {
  const root = path.dirname(vscode.workspace.workspaceFile.fsPath), results = {}, messages = [];
  const { app, sidebar } = await vscode.extensions.getExtension('athina-edu.athina-recorder').activate();
  const ctl = async (body) => (await fetch(GITLAB + '/ctl', body && { method: 'POST', body: JSON.stringify(body) })).json();
  app.browse = (uri) => { browser(uri, app).catch((e) => console.error('BROWSER', e)); return Promise.resolve(true); };
  sidebar.ask.message = async (text) => { messages.push(text); };
  sidebar.ask.folder = async () => [vscode.Uri.file(path.join(root, 'work'))];
  sidebar.ask.open = async (uri) => { vscode.workspace.updateWorkspaceFolders(vscode.workspace.workspaceFolders.length, 0, { uri }); };
  fs.mkdirSync(path.join(root, 'work'), { recursive: true });
  try {
    await vscode.commands.executeCommand('workbench.view.extension.athina');
    await picture('1-signed-out');
    results.bundled = sidebar.bundled(); // set when this runs from a downloaded copy
    await sidebar.signIn(results.bundled ? undefined : ORIGIN);
    assert.ok(sidebar.signedIn, 'signed in');
    results.list = sidebar.all().map((w) => [w.course, w.name, w.status]);
    await picture('2-list');

    const item = sidebar.all().find((w) => w.clone.endsWith('/hw.git'));
    await sidebar.getWork(item);
    const { cwd } = await until('the folder', () => sidebar.local);
    results.folder = path.relative(root, cwd);
    results.config = fs.readFileSync(path.join(cwd, '.git', 'config'), 'utf8').match(/url = .*/)[0];
    await vscode.commands.executeCommand('athina.current.focus');

    const doc = await vscode.workspace.openTextDocument(path.join(cwd, 'stats.py'));
    const editor = await vscode.window.showTextDocument(doc);
    await editor.edit((e) => e.replace(new vscode.Range(1, 0, 2, 0), '    return sum(x) / len(x)\n'));
    await doc.save();
    await until('the changed file', () => sidebar.local.status.files.length === 1);
    await picture('3-changes');
    await sidebar.send('Compute the average');
    const sentAt = Date.now();
    results.pushes = (await ctl()).pushes;
    results.clean = sidebar.local.status.files.length === 0;
    await until('testing', () => sidebar.all().some((w) => w.status === 'testing'));
    await picture('4-testing');
    await until('the grade', () => messages.some((m) => m.includes('62 / 100')));
    results.gradeAfter = Math.round((Date.now() - sentAt) / 1000);
    await sidebar.showPage(sidebar.local.item);
    await sleep(1500);
    await picture('5-feedback');
    sidebar.pages.get(item.repo).dispose();
    results.noPage = sidebar.pages.size;

    results.fresh = messages.length; // one notification, although the result was stored in steps
    fs.writeFileSync(process.env.ATHINA_CORRECT, '');
    await until('the correction', () => messages.some((m) => m.includes('your instructor updated')));
    await sidebar.showPage(sidebar.local.item);
    await sleep(1500);
    await picture('6-corrected');

    // The git key runs out: it is renewed without a word.
    const data = await app.sidebarAccount.load();
    await app.sidebarAccount.save({ ...data, git: { ...data.git, until: 0 } });
    await sidebar.send('');
    fs.writeFileSync(path.join(cwd, 'new.py'), 'x = 1\n');
    await sidebar.send('');
    results.pushesAfterRenewal = (await ctl()).pushes;
    await ctl({ refresh: 'gone', access: 'gone' });
    const stale = await app.sidebarAccount.load();
    await app.sidebarAccount.save({ ...stale, git: { ...stale.git, until: 0 } });
    fs.writeFileSync(path.join(cwd, 'new.py'), 'x = 2\n');
    await assert.rejects(sidebar.send(''), /sign-in has expired/);
    results.keptLocally = fs.readFileSync(path.join(cwd, 'new.py'), 'utf8');

    await sidebar.signOut();
    results.signedOut = [sidebar.signedIn, await app.sidebarAccount.load()];
  } catch (error) { results.failed = error.stack; }
  results.messages = messages;
  fs.writeFileSync(OUT, JSON.stringify(results, null, 1));
};
