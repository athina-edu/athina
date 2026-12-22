'use strict';
// Watches one assignment folder and writes events to a SessionLog.
const vscode = require('vscode');
const fs = require('fs');
const path = require('path');
const os = require('os');
const core = require('./core');
const { SessionLog } = require('./log');

const MAX_FILES = 300;

class Recorder {
  constructor(folder, dir, version) {
    this.folder = folder;       // vscode.Uri
    this.log = new SessionLog(dir);
    this.stateFile = path.join(dir, 'known.json');
    this.shadow = new Map();    // relative path -> text as last recorded
    this.skipped = new Set();
    this.paste = null;
    this.removed = [];          // recently deleted text, so cut and paste counts as inside
    this.commands = new Map();  // execution -> {id, done}
    this.nextId = 1;
    this.timers = new Map();
    this.disposables = [];
    this.version = version;
  }

  relative(uri) {
    if (uri.scheme !== 'file') return null;
    const rel = path.relative(this.folder.fsPath, uri.fsPath).split(path.sep).join('/');
    return !path.isAbsolute(rel) && core.isTracked(rel) ? rel : null;
  }

  async start() {
    const paste = vscode.workspace.getConfiguration('editor').get('pasteAs.enabled', true) !== false;
    this.log.add('start', { v: this.version, vs: vscode.version, os: `${os.platform()} ${os.arch()}`, paste });
    this.recordExtensions();
    if (!vscode.window.state.focused) this.log.add('focus', { on: false });
    this.listen();              // before the scan, so nothing falls in between
    await this.scan();
    this.ready = true;
    this.log.flush();
  }

  async scan() {
    let known = {};
    try { known = JSON.parse(fs.readFileSync(this.stateFile, 'utf8')); } catch { /* first time */ }
    const open = new Map(vscode.workspace.textDocuments.map((d) => [this.relative(d.uri), d]));
    const uris = await vscode.workspace.findFiles(
      new vscode.RelativePattern(this.folder, '**/*'),
      '{**/node_modules/**,**/.git/**,**/venv/**,**/.venv/**}', MAX_FILES * 4);
    let count = 0;
    for (const uri of uris.sort((a, b) => (a.fsPath < b.fsPath ? -1 : 1))) {
      const rel = this.relative(uri);
      if (!rel || this.shadow.has(rel)) continue;
      if (++count > MAX_FILES) { this.skip(rel, 0, 'too many files'); break; }
      const text = open.has(rel) ? open.get(rel).getText() : this.read(rel);
      if (text === null) continue;
      const before = known[rel];
      this.snap(rel, text, before === undefined ? 'first' : before === core.sha256(text) ? 'same' : 'offline');
    }
  }

  /** File text from disk; null when missing, binary or too large. */
  read(rel) {
    try {
      const file = path.join(this.folder.fsPath, rel);
      const stat = fs.lstatSync(file);
      if (!stat.isFile()) return null; // never follow links out of the folder
      if (stat.size > core.FILE_LIMIT) { this.skip(rel, stat.size, 'too large'); return null; }
      const data = fs.readFileSync(file);
      return data.includes(0) ? null : data.toString('utf8').replace(/^\ufeff/, '');
    } catch { return null; }
  }

  skip(rel, size, why) {
    this.shadow.delete(rel);
    if (this.skipped.has(rel)) return;
    this.skipped.add(rel);
    this.log.add('skip', { f: rel, n: Math.min(size, 1e8), why });
  }

  snap(rel, text, why) {
    if (text.length > core.FILE_LIMIT) return this.skip(rel, text.length, 'too large');
    this.shadow.set(rel, text);
    this.log.add('snap', { f: rel, x: text, why });
  }

  disk(rel, text) {
    if (text === null) {
      if (this.shadow.delete(rel)) this.log.add('disk', { f: rel, x: null, git: this.gitBusy() });
    } else if (text.length > core.FILE_LIMIT) this.skip(rel, text.length, 'too large');
    else if (this.shadow.get(rel) !== text) {
      this.shadow.set(rel, text);
      this.log.add('disk', { f: rel, x: text, git: this.gitBusy() });
    }
  }

  /** Is git changing the folder now, or did it a moment ago? */
  gitBusy() {
    const git = path.join(this.folder.fsPath, '.git');
    if (fs.existsSync(path.join(git, 'index.lock'))) return true;
    return ['FETCH_HEAD', 'ORIG_HEAD', path.join('logs', 'HEAD')].some((name) => {
      try { return Date.now() - fs.statSync(path.join(git, name)).mtimeMs < 10000; } catch { return false; }
    });
  }

  listen() {
    const on = (event, handler) => this.disposables.push(event((e) => {
      // A recorder bug must never get in the way of a student's work.
      try { handler.call(this, e); } catch (error) { console.error('Athina recorder', error); }
    }));
    on(vscode.workspace.onDidChangeTextDocument, this.onEdit);
    on(vscode.workspace.onDidSaveTextDocument, this.onSave);
    on(vscode.workspace.onDidOpenTextDocument, (doc) => {
      const rel = this.relative(doc.uri);
      if (this.ready && rel && !doc.isDirty && this.shadow.get(rel) !== doc.getText()) this.disk(rel, doc.getText());
    });
    on(vscode.workspace.onDidCloseTextDocument, (doc) => {
      const rel = this.relative(doc.uri);
      if (rel) this.check(rel, 'resync'); // unsaved edits may have been thrown away
    });
    on(vscode.window.onDidChangeWindowState, (state) => {
      if (state.focused !== this.focused) this.log.add('focus', { on: state.focused });
      this.focused = state.focused;
    });
    this.focused = vscode.window.state.focused;

    const watcher = vscode.workspace.createFileSystemWatcher(new vscode.RelativePattern(this.folder, '**/*'));
    this.disposables.push(watcher);
    for (const event of [watcher.onDidChange, watcher.onDidCreate, watcher.onDidDelete]) {
      on(event, (uri) => { const rel = this.relative(uri); if (rel) this.check(rel); });
    }

    on(vscode.window.onDidStartTerminalShellExecution, this.onCommand);
    on(vscode.window.onDidEndTerminalShellExecution, this.onCommandEnd);
    const run = (what, on_) => (e) => {
      const name = what === 'debug' ? e.name : e.execution.task.name;
      this.log.add('run', { what, name: core.redact(String(name)).slice(0, 200), on: on_ });
    };
    on(vscode.debug.onDidStartDebugSession, run('debug', true));
    on(vscode.debug.onDidTerminateDebugSession, run('debug', false));
    on(vscode.tasks.onDidStartTask, run('task', true));
    on(vscode.tasks.onDidEndTask, run('task', false));
    on(vscode.extensions.onDidChange, this.recordExtensions);

    this.disposables.push(vscode.languages.registerDocumentPasteEditProvider({ scheme: 'file' }, {
      provideDocumentPasteEdits: async (doc, _ranges, data) => {
        if (this.relative(doc.uri)) {
          const text = await data.get('text/plain')?.asString();
          if (text) this.paste = { text, inside: this.isOwn(text), at: Date.now() };
        }
        return undefined; // observe only; VS Code pastes as usual
      },
    }, { providedPasteEditKinds: [], pasteMimeTypes: ['text/plain'] }));

    let beats = 0;
    const timer = setInterval(() => {
      this.log.add('hb');
      if (++beats % 5 === 0) this.recordExtensions(); // some activate late
      this.saveState();
      this.log.flush();
    }, 60000);
    const flush = setInterval(() => this.log.flush(), 2000);
    this.disposables.push({ dispose: () => { clearInterval(timer); clearInterval(flush); } });
  }

  /** Is this text already in the assignment, or was it just cut from it? */
  isOwn(text) {
    const needle = core.squash(text);
    return [...this.shadow.values(), ...this.removed].some((t) => core.squash(t).includes(needle));
  }

  /** Compare a file with what was recorded, once it has settled. */
  check(rel, closed) {
    if (!this.ready) return;
    clearTimeout(this.timers.get(rel));
    this.timers.set(rel, setTimeout(() => {
      this.timers.delete(rel);
      if (this.log.closed) return;
      const doc = vscode.workspace.textDocuments.find((d) => this.relative(d.uri) === rel);
      if (doc && (doc.isDirty || doc.getText() === this.shadow.get(rel))) return;
      const text = this.read(rel);
      if (doc && text !== null) return; // VS Code reloads it and reports the change itself
      if (closed && text !== null) { if (text !== this.shadow.get(rel) && !this.skipped.has(rel)) this.snap(rel, text, 'resync'); }
      else if (!this.skipped.has(rel)) this.disk(rel, text);
    }, 400));
  }

  onEdit(e) {
    const rel = this.relative(e.document.uri);
    if (!rel || !e.contentChanges.length || this.skipped.has(rel)) return;
    const after = e.document.getText();
    if (after.length > core.FILE_LIMIT) return this.skip(rel, after.length, 'too large');
    // VS Code also reports reloading a file that another program changed. The
    // first keystroke in a saved file looks just as "clean", so ask the disk.
    if (!e.document.isDirty && e.reason === undefined && this.read(rel) === after) return this.disk(rel, after);
    const before = this.shadow.get(rel) ?? '';
    if (e.contentChanges.length > core.MAX_CHANGES || core.applyChanges(before, e.contentChanges) !== after) {
      return this.snap(rel, after, 'resync');
    }
    const editor = vscode.window.activeTextEditor;
    const origin = core.originOf(e.contentChanges, e.reason, this.paste, Date.now());
    if (origin.startsWith('paste')) this.paste = null;
    for (const c of e.contentChanges) {
      if (c.rangeLength > 10) this.removed.push(before.slice(c.rangeOffset, c.rangeOffset + c.rangeLength));
    }
    this.removed = this.removed.slice(-20);
    this.shadow.set(rel, after);
    this.log.add('edit', { f: rel, c: e.contentChanges.map((c) => [c.rangeOffset, c.rangeLength, c.text]),
      o: origin, a: !!editor && editor.document === e.document, w: vscode.window.state.focused });
  }

  onSave(doc) {
    const rel = this.relative(doc.uri);
    if (!rel || this.skipped.has(rel)) return;
    if (this.ready && this.shadow.get(rel) !== doc.getText()) this.disk(rel, doc.getText());
    this.log.add('save', { f: rel, sha: core.sha256(doc.getText()) });
  }

  onCommand(e) {
    const cwd = e.execution.cwd;
    if (cwd) { // a terminal that has left the assignment folder is none of our business
      const rel = path.relative(this.folder.fsPath, cwd.fsPath);
      if (rel.startsWith('..') || path.isAbsolute(rel)) return;
    }
    const id = this.nextId++;
    this.log.add('cmd', { id, line: core.redact(e.execution.commandLine.value).slice(0, 4000) });
    const filter = new core.TerminalFilter((x) => this.log.add('out', { id, x: x.slice(0, 8000) }));
    const done = (async () => {
      try { for await (const data of e.execution.read()) filter.push(data, Date.now()); } catch { /* terminal closed */ }
      filter.end();
    })();
    this.commands.set(e.execution, { id, done });
  }

  onCommandEnd(e) {
    const command = this.commands.get(e.execution);
    if (!command) return;
    this.commands.delete(e.execution);
    const code = Number.isInteger(e.exitCode) ? e.exitCode : null;
    command.done.then(() => this.log.add('cmdend', { id: command.id, code }));
  }

  recordExtensions() {
    const list = vscode.extensions.all
      .filter((x) => !x.packageJSON.isBuiltin || /copilot/i.test(x.id))
      .map((x) => [x.id.slice(0, 200), String(x.packageJSON.version || '').slice(0, 60), x.isActive])
      .sort((a, b) => (a[0] < b[0] ? -1 : 1)).slice(0, 1000);
    const key = JSON.stringify(list);
    if (key !== this.extensionsKey) { this.extensionsKey = key; this.log.add('exts', { list }); }
  }

  /** Remember what each file looked like, to notice changes made while closed. */
  saveState() {
    const known = {};
    for (const [rel, text] of this.shadow) known[rel] = core.sha256(text);
    try { fs.writeFileSync(this.stateFile, JSON.stringify(known), { mode: 0o600 }); } catch { /* disk full */ }
  }

  stop(why) {
    for (const d of this.disposables) d.dispose();
    for (const t of this.timers.values()) clearTimeout(t);
    this.saveState();
    this.log.close(why);
  }
}

module.exports = { Recorder };
