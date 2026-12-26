'use strict';
// The Athina side bar: assignments, sending in work, and live feedback.
const vscode = require('vscode');
const crypto = require('crypto');
const fs = require('fs');
const path = require('path');
const { ApiError } = require('./account');
const { Git, GitError } = require('./git');
const f = require('./feedback');

const FAST = 4000, NORMAL = 15000, SLOW = 60000, AWAY = 300000;
const WATCH = 180000;           // stay fast this long after a push
const STATUS = {
  testing: ['sync~spin', 'Testing your work now…'], queued: ['clock', 'Waiting to be tested'],
  held: ['warning', 'Not graded: needs a recording'], graded: ['pass', 'Tested'],
  none: ['circle-large-outline', 'Nothing tested yet'], unknown: ['question', 'Status not available right now'],
};
const esc = (text) => String(text ?? '').replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
const when = (iso) => new Date(iso).toLocaleString(undefined, { weekday: 'short', day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });
const tally = (fix, passed) => (fix.length + passed.length ? `${passed.length} of ${fix.length + passed.length} checks passed.` : 'Your work was tested.');
const age = (result) => `${result.corrected ? 'Updated by your instructor' : 'Tested'} ${when(result.at)}`;

class Sidebar {
  constructor(context, account, recorder) {
    Object.assign(this, { context, account, recorder });
    this.courses = null;         // null until the first answer
    this.results = new Map();    // repo -> latest result, or null
    this.problem = new Map();    // repo -> why there is no feedback
    this.local = null;           // {item, cwd, status} of the open folder
    this.pages = new Map();      // repo -> open feedback page
    this.fastUntil = 0;
    this.busy = null;            // what the send button is doing
    this.changed = new vscode.EventEmitter();
    this.onDidChangeTreeData = this.changed.event;
    this.ask = { message: (...a) => vscode.window.showInformationMessage(...a), folder: (o) => vscode.window.showOpenDialog(o),
      open: (uri, options) => vscode.commands.executeCommand('vscode.openFolder', uri, options) }; // replaced by the test

    const add = (...things) => context.subscriptions.push(...things);
    this.tree = vscode.window.createTreeView('athina.work', { treeDataProvider: this });
    add(this.tree, this.changed, vscode.window.registerWebviewViewProvider('athina.current', this),
      vscode.window.onDidChangeWindowState((s) => { if (s.focused) this.soon(); }),
      this.tree.onDidChangeVisibility((e) => { if (e.visible) this.soon(); }),
      vscode.workspace.onDidSaveTextDocument(() => this.lookLocally()),
      vscode.workspace.onDidChangeWorkspaceFolders(() => this.soon()),
      { dispose: () => { this.stopped = true; clearTimeout(this.timer); clearTimeout(this.localTimer); } });
    const command = (name, run) => add(vscode.commands.registerCommand('athina.' + name, (arg) => this.guard(() => run(arg))));
    command('signIn', () => this.signIn());
    command('signOut', () => this.signOut());
    command('refresh', () => this.refresh());
    command('getWork', (node) => this.getWork(node?.item || node));
    command('showFeedback', (node) => this.showPage(node?.item || node || this.local?.item));
    command('openGitLab', (node) => vscode.env.openExternal(vscode.Uri.parse((node?.item || this.local?.item).web)));
    command('send', () => this.send(''));
    command('pull', () => this.pull());
  }

  /** Every command ends in a sentence for the student, never in a stack trace. */
  async guard(run) {
    try { return await run(); } catch (error) {
      if (error.name === 'AbortError') return;
      if (error.status === 403 || error.status === 401 || error.kind === 'auth') {
        const choice = await vscode.window.showErrorMessage(error.message, 'Sign in again');
        if (choice) return this.guard(() => this.signIn());
      } else {
        if (!(error instanceof ApiError || error instanceof GitError || error.plain)) console.error('Athina', error);
        vscode.window.showErrorMessage(error.message);
      }
    }
  }

  // --- signing in -------------------------------------------------------

  async start() {
    this.setSignedIn(!!await this.account.load());
    this.soon();
  }

  setSignedIn(yes) {
    this.signedIn = yes;
    vscode.commands.executeCommand('setContext', 'athina.signedIn', yes);
    if (!yes) { this.courses = null; this.results.clear(); this.setLocal(null); }
    this.changed.fire();
  }

  /** `origin` comes from the button on Athina's own page. */
  async signIn(origin) {
    origin ||= this.account.origin || this.bundled() || this.recorder.configured()?.origin;
    const typed = !origin;
    if (typed) {
      const text = await vscode.window.showInputBox({
        title: 'Address of your Athina', prompt: 'Your instructor has this address', placeHolder: 'https://athina.example.edu', ignoreFocusOut: true,
        validateInput: (v) => (!v || f.parseOrigin(v) ? null : 'Enter an address that starts with https://'),
      });
      origin = text && f.parseOrigin(text);
      if (!origin) return;
    }
    await this.account.setOrigin(origin);
    let done = false;
    try { done = await this.account.signIn(); }
    finally { if (typed && !done) await this.account.setOrigin(undefined); } // it may have been a typing mistake
    if (done) {
      this.setSignedIn(true);
      await this.refresh();
      vscode.commands.executeCommand('athina.work.focus');
    }
  }

  /** Athina writes its own address into the extension when a student downloads it. */
  bundled() {
    try { return f.parseOrigin(JSON.parse(fs.readFileSync(vscode.Uri.joinPath(this.context.extensionUri, 'athina.json').fsPath, 'utf8')).origin); }
    catch { return null; }
  }

  async openedFromPage(text) {
    const origin = f.parseOrigin(text);
    if (!origin) return;
    vscode.commands.executeCommand('workbench.view.extension.athina');
    if (this.signedIn && origin === this.account.origin) return;
    // Any web page can open this link, so say where it leads.
    const go = await vscode.window.showInformationMessage(`Sign in to Athina at ${origin}?`,
      { modal: true, detail: 'Continue only if this is the address your course uses.' }, 'Sign in with GitLab');
    if (go) await this.guard(() => this.signIn(origin));
  }

  async signOut() {
    await this.account.signOut();
    this.setSignedIn(false);
  }

  // --- keeping up to date ----------------------------------------------

  soon(wait = 0) {
    if (this.stopped) return;
    clearTimeout(this.timer);
    this.timer = setTimeout(() => this.tick(), wait);
  }

  async tick() {
    let wait = SLOW;
    try { if (this.signedIn ||= !!await this.account.load()) await this.refresh(); wait = this.pace(); }
    catch (error) { wait = error.status === 429 ? SLOW : 30000; }
    this.soon(wait);
  }

  pace() {
    const watched = [this.local?.item.repo, ...this.pages.keys()];
    const states = this.all().filter((w) => watched.includes(w.repo)).map((w) => w.status);
    if (Date.now() < this.fastUntil || states.some((s) => s === 'testing' || s === 'queued')) return FAST;
    if (!vscode.window.state.focused) return AWAY;
    return this.pages.size || this.view?.visible ? NORMAL : SLOW;
  }

  all() { return (this.courses || []).flatMap((c) => c.work.map((w) => ({ ...w, course: c.name }))); }

  refresh() {
    this.refreshing ??= this.refreshNow().finally(() => { this.refreshing = null; });
    return this.refreshing;
  }

  async refreshNow() {
    let reply;
    try { reply = await this.account.call('work'); }
    catch (error) {
      if (error.status === 401) { await this.account.forget(); this.setSignedIn(false); }
      this.offline = error.message;
      this.changed.fire();
      throw error;
    }
    this.offline = null;
    this.person = { name: reply.user, email: reply.email || `${reply.user}@users.noreply.${reply.host}` };
    this.courses = reply.courses;
    this.offerUpdate(reply.version);
    await this.lookLocally();
    this.draw();
    // Ask for feedback where something happened, and where the student is looking.
    const watched = [this.local?.item.repo, ...this.pages.keys()];
    for (const item of this.all()) {
      const state = this.memory()[item.repo];
      if (!watched.includes(item.repo) && this.results.has(item.repo) && state?.stamp === item.stamp) continue;
      if (!item.results) continue;
      if (item.status === 'none' && !watched.includes(item.repo)) {
        // Remember that there was nothing, so that the first result is news.
        if (!state?.seen) this.remember(item.repo, { stamp: item.stamp, seen: f.NOTHING });
        continue;
      }
      await this.readFeedback(item);
    }
    this.draw();
  }

  offerUpdate(version) {
    const mine = this.context.extension.packageJSON.version;
    const newer = (a, b) => a.split('.').map(Number).reduce((r, n, i) => r || n - (b.split('.').map(Number)[i] || 0), 0) > 0;
    if (!version || this.told || !newer(version, mine)) return;
    this.told = true;
    vscode.window.showInformationMessage(`Version ${version} of the Athina extension is available.`, 'Get it')
      .then((go) => go && vscode.env.openExternal(vscode.Uri.parse(`${this.account.origin}/recorder/connect/`)));
  }

  /** What has been read, per repository. A file, so that windows do not repeat each other. */
  get memoryFile() { return path.join(this.context.globalStorageUri.fsPath, 'seen.json'); }
  memory() { try { return JSON.parse(fs.readFileSync(this.memoryFile, 'utf8')); } catch { return {}; } }
  remember(repo, value) {
    fs.mkdirSync(path.dirname(this.memoryFile), { recursive: true });
    const temporary = `${this.memoryFile}.${process.pid}`;
    fs.writeFileSync(temporary, JSON.stringify({ ...this.memory(), [repo]: value }));
    fs.renameSync(temporary, this.memoryFile);
  }

  async readFeedback(item) {
    const reply = await this.account.call('feedback', { repo: item.repo });
    if (reply.error) return void this.problem.set(item.repo, reply.error);
    this.problem.delete(item.repo);
    const before = this.memory()[item.repo]?.seen;
    // Half a result may be stored by now. Keep showing the last one; the next look gets all of it.
    if (reply.running) return void (before || this.remember(item.repo, { seen: f.NOTHING }));
    this.results.set(item.repo, reply.result);
    const { seen, fresh } = f.news(before, reply.result);
    this.remember(item.repo, { stamp: item.stamp, seen });
    if (fresh) this.tell(reply.result, item);
  }

  async tell(result, item) {
    const page = this.pages.get(item.repo);
    if (page?.visible && vscode.window.state.focused) return; // it is on the screen already
    if (await this.ask.message(f.headline(result, item.name), 'Show feedback')) await this.guard(() => this.showPage(item));
  }

  // --- the open folder --------------------------------------------------

  async git(item) {
    if (!this.gitPath) {
      const extension = vscode.extensions.getExtension('vscode.git');
      try { this.gitPath = (extension.isActive ? extension.exports : await extension.activate()).getAPI(1).git.path; }
      catch { throw Object.assign(new Error('Git is not installed on this computer, or is switched off in VS Code. Get it from git-scm.com, then restart VS Code.'), { plain: true }); }
    }
    const place = item && f.safeClone(item.clone);
    const key = place && place.host === (await this.account.load())?.host ? await this.account.gitKey() : null;
    return new Git(this.gitPath, key ? { base: place.base, key } : null);
  }

  /** Is the open folder one of the assignments, and what changed in it? */
  async lookLocally() {
    if (this.busy || !vscode.workspace.isTrusted) return;
    let found = null;
    for (const { uri } of vscode.workspace.workspaceFolders || []) {
      if (uri.scheme !== 'file' || !fs.existsSync(path.join(uri.fsPath, '.git'))) continue;
      try {
        const git = await this.git();
        const here = f.repoKey(await git.origin(uri.fsPath));
        const item = here && this.all().find((w) => f.repoKey(w.clone) === here);
        if (item) { found = { item, cwd: uri.fsPath, status: await git.status(uri.fsPath) }; break; }
      } catch { /* no git, or not a repository: the list still works */ }
    }
    this.setLocal(found);
  }

  setLocal(found) {
    if (!!found !== !!this.local) vscode.commands.executeCommand('setContext', 'athina.here', !!found);
    this.local = found;
    if (found) this.setPlace(found.item, found.cwd);
    this.draw();
  }

  // Where each assignment was cloned to on this computer.
  place(item) {
    const folder = (this.context.globalState.get('athina.places') || {})[f.repoKey(item.clone)];
    return folder && fs.existsSync(path.join(folder, '.git')) ? folder : null;
  }
  setPlace(item, folder) {
    const places = this.context.globalState.get('athina.places') || {};
    if (places[f.repoKey(item.clone)] !== folder) this.context.globalState.update('athina.places', { ...places, [f.repoKey(item.clone)]: folder });
  }

  /** Open an assignment, getting it from GitLab first if it is not on this computer. */
  async getWork(item) {
    if (!item) return;
    let folder = this.place(item);
    if (!folder) {
      const from = f.safeClone(item.clone);
      if (!from) throw Object.assign(new Error('Athina has an address for this repository that cannot be used.'), { plain: true });
      let parent = this.context.globalState.get('athina.parent');
      if (!parent || !fs.existsSync(parent)) {
        const [chosen] = await this.ask.folder({ canSelectFolders: true, canSelectFiles: false, openLabel: 'Keep my assignments here',
          title: 'Where should your assignments go? Athina asks this once.' }) || [];
        if (!chosen) return;
        parent = chosen.fsPath;
        await this.context.globalState.update('athina.parent', parent);
      }
      const base = path.join(parent, f.folderName(item.course), from.name);
      folder = base;
      for (let n = 2; fs.existsSync(folder); n++) folder = `${base}-${n}`;
      fs.mkdirSync(path.dirname(folder), { recursive: true });
      const git = await this.git(item);
      await vscode.window.withProgress({ location: vscode.ProgressLocation.Notification, title: `Getting ${item.name}…`, cancellable: true },
        (_, cancel) => {
          const stop = new AbortController();
          cancel.onCancellationRequested(() => stop.abort());
          return git.clone(from.url, folder, stop.signal);
        });
      this.setPlace(item, folder);
    }
    if (item.recorder) await this.recorder.link(folder, item.recorder.setup);
    this.changed.fire();
    if (this.local?.cwd === folder) return void vscode.window.showInformationMessage(`${item.name} is already open.`);
    await this.ask.open(vscode.Uri.file(folder), { forceNewWindow: !!vscode.workspace.workspaceFolders?.length });
  }

  async working(text, run) {
    if (this.busy) return;
    this.busy = text;
    this.draw();
    try { return await run(); }
    finally { this.busy = null; await this.lookLocally(); }
  }

  requireLocal() {
    if (!vscode.workspace.isTrusted) throw Object.assign(new Error('Trust this folder first.'), { plain: true });
    if (!this.local) throw Object.assign(new Error('Open one of your assignments first.'), { plain: true });
    return this.local;
  }

  /** Save, commit and push in one step. */
  async send(message) {
    const { item, cwd } = this.requireLocal();
    await this.working('Sending your work…', async () => {
      for (const doc of vscode.workspace.textDocuments) {
        if (doc.isDirty && !doc.isUntitled && doc.uri.scheme === 'file' && !path.relative(cwd, doc.uri.fsPath).startsWith('..')
            && !await doc.save()) throw Object.assign(new Error(`Could not save ${path.basename(doc.fileName)}. Nothing was sent.`), { plain: true });
      }
      const git = await this.git(item);
      const before = await git.status(cwd);
      if (before.conflict) throw Object.assign(new Error('Some files still have conflicts. Settle them in Source Control first.'), { plain: true });
      if (!before.branch) throw Object.assign(new Error('This folder is not on a branch. Pick one at the bottom left of VS Code first.'), { plain: true });
      const names = before.files.map((x) => path.posix.basename(x.path));
      const text = message.trim() || `Update ${names.slice(0, 3).join(', ')}${names.length > 3 ? ` and ${names.length - 3} more` : ''}`;
      const committed = await git.commit(cwd, text, this.person);
      if (!committed && !before.ahead) {
        // A branch that was never pushed has no upstream to be ahead of.
        const known = await git.run(['rev-parse', '--verify', '--quiet', `refs/remotes/origin/${before.branch}`], { cwd, ok: [0, 1] });
        const head = await git.run(['rev-parse', '--verify', '--quiet', 'HEAD'], { cwd, ok: [0, 1] });
        if (!head || known === head) return void this.ask.message('Nothing to send: GitLab already has all your changes.');
      }
      try {
        if (git.login) await git.push(cwd, before.branch, this.person);
        else await this.pushWithVsCode(cwd);
      } catch (error) {
        if (error.kind === 'conflict') error.message = 'Someone else changed the same lines, so your work is saved here but not sent. Use Sync Changes in Source Control to settle it.';
        else if (committed) error.message += ' Your work is committed on this computer but not sent yet.';
        throw error;
      }
      this.fastUntil = Date.now() + WATCH;
      this.view?.webview.postMessage({ sent: true });
      vscode.window.setStatusBarMessage(`$(check) Athina: ${item.name} sent`, 8000);
    });
    this.soon(1500);
  }

  /** Without a key from GitLab, let VS Code ask for a password the way it always does. */
  async pushWithVsCode(cwd) {
    const api = vscode.extensions.getExtension('vscode.git').exports.getAPI(1);
    const repository = await api.openRepository(vscode.Uri.file(cwd)) || api.getRepository(vscode.Uri.file(cwd));
    await repository.push('origin', undefined, true);
  }

  async pull() {
    const { item, cwd } = this.requireLocal();
    await this.working('Getting the latest version…', async () => (await this.git(item)).pull(cwd, this.person));
  }

  // --- the list ---------------------------------------------------------

  getChildren(node) {
    if (!this.signedIn) return [];
    if (node) return node.course.work.map((w) => ({ item: { ...w, course: node.course.name } }));
    if (!this.courses) return [{ note: this.offline || 'Loading…' }];
    if (!this.courses.length) return [{ note: 'No repositories yet. They appear once your instructor creates them.' }];
    return this.courses.map((course) => ({ course }));
  }

  getTreeItem({ note, course, item }) {
    if (note) return new vscode.TreeItem(note);
    if (course) return Object.assign(new vscode.TreeItem(course.name, vscode.TreeItemCollapsibleState.Expanded), { id: 'c' + course.id });
    const here = this.local?.item.repo === item.repo, cloned = !!this.place(item);
    const grade = this.results.get(item.repo)?.grade;
    const [icon, words] = STATUS[item.status] || STATUS.unknown;
    const due = item.due && `due ${when(item.due)}`;
    const line = new vscode.TreeItem(item.name);
    line.id = 'r' + item.repo;
    line.description = [here && 'open', ['testing', 'queued', 'held'].includes(item.status) ? words : grade, due].filter(Boolean).join(' · ');
    line.iconPath = new vscode.ThemeIcon(icon);
    line.tooltip = [item.name, words, grade && `Latest result: ${grade}`, due, cloned ? 'On this computer' : 'Not on this computer yet'].filter(Boolean).join('\n');
    line.contextValue = here ? 'here' : cloned ? 'cloned' : 'remote';
    line.command = { command: 'athina.showFeedback', title: 'Show feedback', arguments: [{ item }] };
    line.accessibilityInformation = { label: `${item.name}, ${words}${grade ? ', ' + grade : ''}${due ? ', ' + due : ''}` };
    return line;
  }

  draw() {
    this.changed.fire();
    this.drawCurrent();
    for (const repo of this.pages.keys()) this.drawPage(repo);
  }

  // --- "This assignment" ------------------------------------------------

  resolveWebviewView(view) {
    this.view = view;
    view.webview.options = { enableScripts: true, localResourceRoots: [] };
    view.webview.html = shell(`<div id="top"></div>
<div id="form" hidden><label for="m">What did you change? <span class="soft">(optional)</span></label>
<textarea id="m" rows="2" maxlength="500"></textarea>
<button data-do="send" id="send">Commit and push</button></div><div id="rest"></div>`);
    view.webview.onDidReceiveMessage((m) => this.onMessage(m, () => this.local?.item));
    view.onDidDispose(() => { this.view = null; });
    view.onDidChangeVisibility(() => { if (view.visible) this.soon(); });
    this.drawCurrent();
  }

  onMessage(message, item) {
    const run = { ready: () => { this.drawCurrent(); }, send: () => this.send(String(message.text || '').slice(0, 500)), pull: () => this.pull(),
      feedback: () => this.showPage(item()), get: () => this.getWork(item()), web: () => vscode.env.openExternal(vscode.Uri.parse(item().web)),
      connect: () => this.recorder.connect(), changes: () => vscode.commands.executeCommand('workbench.view.scm') }[message.do];
    if (run) this.guard(run);
  }

  drawCurrent() {
    const { view, local } = this;
    if (!view || !local) return;
    const item = this.all().find((w) => w.repo === local.item.repo) || local.item;
    const { files, ahead, behind } = local.status;
    const needs = item.recorder && !this.recorder.recorder;
    const list = files.slice(0, 8).map((x) => `<li>${esc(x.path)}</li>`).join('') + (files.length > 8 ? `<li class="soft">and ${files.length - 8} more</li>` : '');
    const top = `<h2>${esc(item.name)}</h2>${this.summary(item)}
${needs ? `<p class="warn">${item.recorder.required && !item.recorder.done ? 'You get no grade for this assignment until Athina has recorded you working on it.' : 'This assignment asks you to record how your code is written.'}</p><button class="second" data-do="connect">Start the recorder</button>` : ''}
<h3>Your changes</h3>${files.length ? `<ul class="files">${list}</ul>` : `<p class="soft">${ahead ? `${ahead} commit${ahead > 1 ? 's' : ''} not sent yet.` : 'Everything is sent.'}</p>`}`;
    const rest = `${behind ? '<button class="second" data-do="pull">Get the latest version</button>' : ''}
<h3>Feedback</h3>${this.problem.has(item.repo) ? `<p class="warn">${esc(this.problem.get(item.repo))}</p>` : ''}${this.brief(item)}`;
    view.webview.postMessage({ parts: { top, rest }, form: !!(files.length || ahead || this.busy), busy: this.busy, offline: this.offline });
    view.badge = files.length ? { value: files.length, tooltip: `${files.length} changed file${files.length > 1 ? 's' : ''}` } : undefined;
  }

  summary(item) {
    const grade = this.results.get(item.repo)?.grade;
    const late = item.due && new Date(item.due) < new Date();
    return `<p class="status ${esc(item.status)}" role="status">${esc((STATUS[item.status] || STATUS.unknown)[1])}</p>
${grade ? `<p class="grade">${esc(grade)}</p>` : ''}${item.due ? `<p class="soft">${late ? 'Was due' : 'Due'} ${esc(when(item.due))}</p>` : ''}`;
  }

  brief(item) {
    const result = this.results.get(item.repo);
    if (!result) return `<p class="soft">${this.nothing(item)}</p>`;
    const { fix, passed } = f.checks(result);
    return `<p>${tally(fix, passed)}<br><span class="soft">${esc(age(result))}</span></p>
${fix.length ? `<p>Needs work:</p><ul class="files">${fix.slice(0, 4).map((t) => `<li>${esc(t.name)}</li>`).join('')}${fix.length > 4 ? `<li class="soft">and ${fix.length - 4} more</li>` : ''}</ul>` : ''}<button class="second" data-do="feedback">Read all feedback</button>`;
  }

  /** Why there is no result to show. */
  nothing(item) {
    if (!item.results) return 'Your instructor gives out the results for this assignment in another way.';
    if (item.status === 'unknown' || (item.status === 'graded' && !this.results.has(item.repo))) return 'Loading…';
    return 'Nothing yet. Your results appear here by themselves after you send your work.';
  }

  // --- the feedback page ------------------------------------------------

  async showPage(item) {
    if (!item) return;
    let page = this.pages.get(item.repo);
    if (page) return page.reveal();
    page = vscode.window.createWebviewPanel('athina.feedback', item.name, vscode.ViewColumn.Active,
      { enableScripts: true, localResourceRoots: [], retainContextWhenHidden: true });
    page.iconPath = vscode.Uri.joinPath(this.context.extensionUri, 'media', 'logo.svg');
    this.pages.set(item.repo, page);
    page.onDidDispose(() => this.pages.delete(item.repo));
    page.webview.onDidReceiveMessage((m) => (m.do === 'ready' ? this.drawPage(item.repo) : this.onMessage(m, () => item)));
    page.webview.html = shell('<main id="page"><p>Loading…</p></main>');
    this.soon();
  }

  async drawPage(repo) {
    const page = this.pages.get(repo), item = this.all().find((w) => w.repo === repo);
    if (!page || !item) return;
    const result = this.results.get(repo), cloned = this.place(item), here = this.local?.item.repo === repo;
    const html = `<header><p class="soft">${esc(item.course)}</p><h1>${esc(item.name)}</h1>${this.summary(item)}
<p>${here ? '' : `<button data-do="get">${cloned ? 'Open this assignment' : 'Get this assignment'}</button> `}<button class="second" data-do="web">See it on GitLab</button></p></header>
${this.offline ? `<p class="warn">${esc(this.offline)}</p>` : ''}${this.problem.has(repo) ? `<p class="warn">${esc(this.problem.get(repo))}</p>` : ''}
${result ? await this.report(result) : `<p>${this.nothing(item)}</p>`}`;
    if (this.pages.get(repo) === page) page.webview.postMessage({ parts: { page: html } });
  }

  async report(result) {
    const { fix, passed } = f.checks(result);
    const several = new Set(result.tests.map((t) => t.script)).size > 1;
    const row = (t) => {
      const facts = [several && f.scriptName(t.script), t.score > 0 && t.score < 100 && `${t.score}%`,
        t.score !== t.reported && `changed by your instructor, was ${t.reported}%`].filter(Boolean).join(' · ');
      return `<li class="${t.passed ? 'ok' : 'bad'}"><strong>${esc(t.name)}</strong>${facts ? ` <span class="soft">${esc(facts)}</span>` : ''}
${t.detail.trim() ? (t.detail.trim().includes('\n') ? `<pre>${esc(t.detail.trim())}</pre>` : `<div class="detail">${esc(t.detail.trim())}</div>`) : ''}${t.note ? `<p class="quote">Your instructor: ${esc(t.note)}</p>` : ''}</li>`;
    };
    const list = (title, tests) => (tests.length ? `<h2>${title} (${tests.length})</h2><ul class="checks">${tests.map(row).join('')}</ul>` : '');
    const guidance = result.guidance.trim() && await vscode.commands.executeCommand('markdown.api.render', result.guidance);
    return `<section><p>${tally(fix, passed)} <span class="soft">${esc(age(result))}</span></p>
${list('Needs work', fix)}${list('Passed', passed)}
${guidance ? `<h2>AI feedback</h2><p class="soft">Written by an AI, which can be wrong. Check it against your own understanding.</p><div class="md">${guidance}</div>` : ''}
${result.output.trim() ? `<details><summary>Full test output</summary><pre>${esc(result.output.trim())}</pre></details>` : ''}</section>`;
  }
}

/** A page without any outside content. Feedback text can hold HTML; it cannot run
 * scripts, load anything, or press our buttons (see the .md check). */
function shell(body) {
  const nonce = crypto.randomBytes(16).toString('base64');
  return `<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'nonce-${nonce}'; script-src 'nonce-${nonce}'; form-action 'none'; base-uri 'none'">
<style nonce="${nonce}">
body{font:var(--vscode-font-size)/1.5 var(--vscode-font-family);color:var(--vscode-foreground);padding:0 1rem 1.5rem;overflow-wrap:anywhere}
#page{max-width:52rem;margin:0 auto}h1{font-size:1.7em;line-height:1.2;margin:0 0 .4em}h2{font-size:1.2em;margin:.6em 0 .3em}h3{font-size:1em;margin:1.4em 0 .3em}p{margin:.35em 0}
.soft{color:var(--vscode-descriptionForeground)}.grade{font-size:1.7em;font-weight:600}
.warn{border-left:3px solid var(--vscode-editorWarning-foreground);padding-left:.7em}.quote{border-left:3px solid var(--vscode-textBlockQuote-border);padding-left:.7em}
.files{padding-left:1.2em;margin:.3em 0}label{display:block;margin:.8em 0 .25em}
textarea{box-sizing:border-box;width:100%;font:inherit;color:var(--vscode-input-foreground);background:var(--vscode-input-background);border:1px solid var(--vscode-input-border,var(--vscode-descriptionForeground));padding:.4em;resize:vertical}
button{font:inherit;padding:.45em 1em;margin:.5em 0;border:1px solid var(--vscode-button-border,transparent);border-radius:2px;cursor:pointer;color:var(--vscode-button-foreground);background:var(--vscode-button-background)}
button:hover{background:var(--vscode-button-hoverBackground)}#send{width:100%}button:disabled{opacity:.6;cursor:default}
.second{color:var(--vscode-button-secondaryForeground);background:var(--vscode-button-secondaryBackground)}.second:hover{background:var(--vscode-button-secondaryHoverBackground)}
:focus-visible{outline:1px solid var(--vscode-focusBorder);outline-offset:2px}
.checks{list-style:none;padding:0;margin:.3em 0}.checks li{padding:.5em 0 .5em 1.7em;position:relative;border-top:1px solid var(--vscode-widget-border,transparent)}
.checks li::before{position:absolute;left:.2em;font-weight:700}.bad::before{content:'✗' / 'Needs work:';color:var(--vscode-testing-iconFailed,var(--vscode-errorForeground))}.ok::before{content:'✓' / 'Passed:';color:var(--vscode-testing-iconPassed,var(--vscode-foreground))}
.detail{font-family:var(--vscode-editor-font-family);margin-top:.15em}
pre{overflow-x:auto;padding:.8em;background:var(--vscode-textCodeBlock-background)}code{font-family:var(--vscode-editor-font-family)}
.md button,.md input,.md select,.md textarea,.md iframe{display:none}.md table{border-collapse:collapse}.md th,.md td{border:1px solid var(--vscode-widget-border,var(--vscode-descriptionForeground));padding:.3em .7em;text-align:left}summary{cursor:pointer;margin-top:1.4em}
</style></head><body>${body}
<script nonce="${nonce}">
const api = acquireVsCodeApi(), text = document.getElementById('m'), send = document.getElementById('send'), last = {};
if (text) { text.value = api.getState()?.text || ''; text.oninput = () => api.setState({ text: text.value }); }
document.addEventListener('click', (e) => {
  const button = e.target.closest('button[data-do]');
  if (button && !button.closest('.md')) api.postMessage({ do: button.dataset.do, text: text?.value });
});
addEventListener('message', ({ data }) => {
  for (const [id, html] of Object.entries(data.parts || {})) {
    if (last[id] === html) continue;
    const box = document.getElementById(id), open = box.querySelector('details')?.open;
    box.innerHTML = last[id] = html;
    if (open && box.querySelector('details')) box.querySelector('details').open = true;
  }
  if (send && 'form' in data) document.getElementById('form').hidden = !data.form;
  if (send && 'busy' in data) { send.disabled = !!data.busy; send.textContent = data.busy || 'Commit and push'; }
  if (data.sent && text) { text.value = ''; api.setState({}); }
});
api.postMessage({ do: 'ready' });
</script></body></html>`;
}

module.exports = { Sidebar };
