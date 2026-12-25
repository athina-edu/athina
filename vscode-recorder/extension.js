'use strict';
const vscode = require('vscode');
const crypto = require('crypto');
const fs = require('fs');
const path = require('path');
const core = require('./lib/core');
const { Recorder } = require('./lib/recorder');
const { SessionLog, upload, ServerError } = require('./lib/log');
const { Account } = require('./lib/account');
const { Sidebar } = require('./lib/sidebar');

const UPLOAD_EVERY = 20000;
const CONFIG = ['.athina', 'recorder.json'];
let app = null;

class App {
  constructor(context) {
    this.context = context;
    this.recorder = null;
    this.target = null;      // {folder, origin, assignment, token, name}
    this.waiting = null;     // resolves with the sign-in code
    this.uploading = null;
    // Replaced by the integration test, which has no browser and no user.
    this.browse = (uri) => vscode.env.openExternal(uri);
    this.confirm = (...args) => vscode.window.showInformationMessage(...args);
    this.status = vscode.window.createStatusBarItem('athina', vscode.StatusBarAlignment.Left, 100);
    this.status.name = 'Athina recorder';
    this.status.command = 'athina.menu';
    context.subscriptions.push(this.status);
  }

  show(text, tooltip, warn) {
    this.status.text = text;
    this.status.tooltip = tooltip;
    this.status.backgroundColor = warn ? new vscode.ThemeColor('statusBarItem.warningBackground') : undefined;
    this.status.show();
  }

  // --- which assignment is this? ---------------------------------------

  configured() {
    for (const { uri } of vscode.workspace.workspaceFolders || []) {
      if (uri.scheme !== 'file') continue;
      try {
        const setup = core.parseSetup(JSON.parse(fs.readFileSync(path.join(uri.fsPath, ...CONFIG), 'utf8')).setup);
        if (setup) return { folder: uri, ...setup };
      } catch { /* not an assignment folder */ }
      // Repositories made before the recorder was switched on do not have that file.
      const linked = core.parseSetup((this.context.globalState.get('setupLinks') || {})[uri.fsPath]);
      if (linked) return { folder: uri, ...linked };
    }
    return null;
  }

  /** The side bar knows which recorder belongs to a folder it opens. */
  async link(folder, setup) {
    if (!core.parseSetup(setup)) return;
    await this.context.globalState.update('setupLinks', { ...this.context.globalState.get('setupLinks'), [folder]: setup });
  }

  dir(target) {
    return path.join(this.context.globalStorageUri.fsPath,
      core.sha256(target.origin + target.assignment + target.folder.fsPath).slice(0, 32));
  }

  agreedKey(target) { return 'agreed:' + target.origin + ':' + target.assignment; }

  async tokens(origin) {
    try { return JSON.parse(await this.context.secrets.get('tokens:' + origin)) || []; } catch { return []; }
  }

  async post(origin, name, body, token) {
    const reply = await fetch(`${origin}/recorder/api/${name}/`, {
      method: 'POST', redirect: 'error', signal: AbortSignal.timeout(30000),
      headers: { 'Content-Type': 'application/json', ...(token && { Authorization: 'Bearer ' + token }) },
      body: JSON.stringify(body),
    });
    return { status: reply.status, body: await reply.json().catch(() => ({})) };
  }

  /** On startup: resume silently if this folder was already agreed to. */
  async resume() {
    const target = this.configured();
    if (!target || !vscode.workspace.isTrusted) return;
    this.target = target;
    if (this.context.workspaceState.get('paused')) return this.showPaused();
    if (!this.context.globalState.get(this.agreedKey(target))) {
      this.show('$(circle-slash) Athina: not recording', 'Click to connect this assignment to Athina', true);
      const choice = await vscode.window.showInformationMessage(
        'This assignment asks you to record how your code is written.', 'Connect to Athina', 'Later');
      if (choice === 'Connect to Athina') await this.connect();
      return;
    }
    await this.begin(target);
  }

  // --- signing in -------------------------------------------------------

  async connect() {
    let target = this.configured();
    const folder = target?.folder || vscode.workspace.workspaceFolders?.[0]?.uri;
    if (!folder || folder.scheme !== 'file') {
      return void vscode.window.showErrorMessage('Open your assignment folder first.');
    }
    if (!vscode.workspace.isTrusted) return void vscode.window.showErrorMessage('Trust this folder first.');
    if (!target) {
      const link = await vscode.window.showInputBox({
        title: 'Athina setup link', prompt: 'Paste the setup link from your instructor', ignoreFocusOut: true,
        validateInput: (v) => (!v || core.parseSetup(v) ? null : 'That is not an Athina setup link'),
      });
      const setup = core.parseSetup(link);
      if (!setup) return;
      target = { folder, ...setup };
    }
    const agree = await this.confirm(
      `Record your work in "${path.basename(folder.fsPath)}"?`,
      { modal: true, detail: `Edits, pastes, terminal commands and focus changes in this folder will be sent to ${target.origin}. `
        + 'The page that opens next lists everything that is recorded.' }, 'Continue');
    if (agree !== 'Continue') return;

    // A key from another assignment in the same course also works here, but the
    // notice is per assignment, so it is still shown.
    let token = await this.findToken(target);
    if (token) await this.browse(vscode.Uri.parse(`${target.origin}/recorder/setup/${target.assignment}/`));
    else token = await this.signIn(target);
    if (!token) return;

    const file = path.join(folder.fsPath, ...CONFIG);
    if (!fs.existsSync(file)) {
      fs.mkdirSync(path.dirname(file), { recursive: true });
      fs.writeFileSync(file, JSON.stringify({ setup: `${target.origin}/recorder/setup/${target.assignment}/` }, null, 2) + '\n');
    }
    await this.context.globalState.update(this.agreedKey(target), true);
    await this.context.workspaceState.update('paused', undefined);
    this.end('restarted');
    await this.begin(target);
  }

  async findToken(target) {
    for (const token of await this.tokens(target.origin)) {
      try {
        const reply = await this.post(target.origin, 'status', { assignment: target.assignment }, token);
        if (reply.status === 200) { this.info = reply.body; return token; }
      } catch { return null; }
    }
    return null;
  }

  async signIn(target) {
    const verifier = crypto.randomBytes(32).toString('hex');
    const code = await this.browserCode(vscode.Uri.parse(
      `${target.origin}/recorder/connect/?a=${target.assignment}&c=${core.sha256(verifier)}`));
    if (!code) return null;
    try {
      const reply = await this.post(target.origin, 'token', { code: code.trim(), verifier });
      if (reply.status !== 200) throw new Error(reply.body.error || 'HTTP ' + reply.status);
      const kept = (await this.tokens(target.origin)).slice(-9);
      await this.context.secrets.store('tokens:' + target.origin, JSON.stringify([...kept, reply.body.token]));
      return reply.body.token;
    } catch (error) {
      vscode.window.showErrorMessage(`Could not connect to Athina: ${error.message}`);
      return null;
    }
  }

  async browserCode(uri) {
    this.waiting?.(null); // an earlier sign-in that was never finished
    await this.browse(uri);
    return this.waitForCode();
  }

  /** The code arrives through the browser link, or is pasted by hand. */
  waitForCode() {
    const box = vscode.window.createInputBox();
    Object.assign(box, { title: 'Finish signing in in your browser', ignoreFocusOut: true,
      prompt: 'This closes by itself. If it does not, paste the code from the browser here.' });
    return new Promise((resolve) => {
      const done = (code) => { this.waiting = null; resolve(code); box.dispose(); };
      this.waiting = done;
      box.onDidAccept(() => done(box.value));
      box.onDidHide(() => done(null));
      box.show();
    });
  }

  // --- recording --------------------------------------------------------

  async begin(target) {
    this.target = target;
    this.info = null;
    target.token = await this.findToken(target);
    if (this.info && !this.info.recording) {
      return this.show('$(circle-slash) Athina: off', 'Recording is switched off for this assignment');
    }
    const recorder = new Recorder(target.folder, this.dir(target), this.context.extension.packageJSON.version);
    this.recorder = recorder;
    await recorder.start();
    this.timer = setInterval(() => this.sync(), UPLOAD_EVERY);
    this.showRecording();
    await this.sync();
  }

  showRecording(problem) {
    if (problem) this.show('$(record) Athina: recording, not uploaded', `${problem}. Your work is being recorded on this computer and will be sent later.`, true);
    else this.show('$(record) Athina: recording', 'Edits in this folder are recorded and sent to Athina. Click for options.');
  }

  showPaused() { this.show('$(debug-pause) Athina: paused', 'Nothing is being recorded. Click to resume.', true); }

  /** Upload whatever is pending. Calls never overlap. */
  sync() {
    this.uploading ??= this.syncNow().finally(() => { this.uploading = null; });
    return this.uploading;
  }

  async syncNow() {
    const { target, recorder } = this;
    if (!target || !recorder) return;
    try {
      target.token ||= await this.findToken(target);
      if (!target.token) return this.showRecording('Not signed in to Athina, or no connection');
      const post = (name, body) => this.post(target.origin, name, body, target.token);
      for (const old of SessionLog.leftovers(this.dir(target), recorder.log.id)) {
        await this.send(old, target, post);
        old.remove();
      }
      recorder.log.flush();
      await this.send(recorder.log, target, post);
      if (this.recorder === recorder) this.showRecording();
    } catch (error) {
      if (this.recorder !== recorder) return;
      if (error.status === 401) { target.token = null; this.showRecording('Sign in to Athina again'); }
      else if (error.status === 403 || error.status === 507) {
        this.end(error.status === 403 ? 'switched off' : 'storage full');
        this.show('$(circle-slash) Athina: off', `Recording stopped: ${error.message}`, error.status === 507);
      } else this.showRecording(error instanceof ServerError ? error.message : 'No connection to Athina');
    }
  }

  async send(log, target, post) {
    try { await upload(log, target.assignment, post); }
    catch (error) {
      if (error.status !== 422 && error.status !== 413) throw error;
      // The server will never accept this log. Set it aside and start afresh
      // instead of retrying forever.
      console.error('Athina recorder: log rejected:', error.message);
      if (log === this.recorder?.log) {
        this.recorder.stop('log rejected');
        clearInterval(this.timer);
        setTimeout(() => this.begin(target), 5000);
      }
      if (fs.existsSync(log.file)) fs.renameSync(log.file, log.file + '.rejected');
      log.pending = [];
    }
  }

  end(why) {
    clearInterval(this.timer);
    this.recorder?.stop(why);
    this.recorder = null;
  }

  // --- commands ---------------------------------------------------------

  async menu() {
    const paused = this.context.workspaceState.get('paused');
    const items = [];
    if (this.recorder) items.push({ label: '$(debug-pause) Pause recording', description: 'shows up as a gap', run: () => this.pause() });
    else if (paused) items.push({ label: '$(record) Resume recording', run: () => this.unpause() });
    if (!this.recorder || !this.target?.token) items.push({ label: '$(plug) Connect to Athina', run: () => this.connect() });
    if (this.target) {
      items.push({ label: '$(comment) State how I used AI', run: () => this.aiStatement() });
      items.push({ label: '$(info) What is recorded?', run: () => this.browse(
        vscode.Uri.parse(`${this.target.origin}/recorder/setup/${this.target.assignment}/`)) });
    }
    (await vscode.window.showQuickPick(items, { title: 'Athina recorder' }))?.run();
  }

  async pause() {
    await this.context.workspaceState.update('paused', true);
    const { target, recorder } = this;
    this.end('paused');
    this.showPaused();
    if (target?.token && recorder) {
      upload(recorder.log, target.assignment, (n, b) => this.post(target.origin, n, b, target.token))
        .then(() => recorder.log.remove(), () => { /* sent with the next session */ });
    }
  }

  async unpause() {
    await this.context.workspaceState.update('paused', undefined);
    if (this.target) await this.begin(this.target);
  }

  async aiStatement() {
    if (!this.target) return void vscode.window.showErrorMessage('This folder is not connected to Athina.');
    const token = this.target.token || await this.findToken(this.target);
    if (!token) return void vscode.window.showErrorMessage('Connect to Athina first.');
    const choice = await vscode.window.showQuickPick([
      { label: 'Not at all', value: 'none' }, { label: 'I asked questions', value: 'asked' },
      { label: 'I pasted code from it', value: 'pasted' }, { label: 'An agent wrote code', value: 'agent' },
    ], { title: 'How did you use AI on this assignment?', placeHolder: 'This does not affect your grade' });
    if (!choice) return;
    try {
      const reply = await this.post(this.target.origin, 'ai-statement',
        { assignment: this.target.assignment, choice: choice.value }, token);
      if (reply.status !== 200) throw new Error(reply.body.error || 'HTTP ' + reply.status);
      vscode.window.showInformationMessage('Saved. You can change it at any time.');
    } catch (error) { vscode.window.showErrorMessage(`Could not save: ${error.message}`); }
  }
}

function activate(context) {
  app = new App(context);
  const command = (name, method) => context.subscriptions.push(
    vscode.commands.registerCommand('athina.' + name, () => app[method]()));
  command('connect', 'connect');
  command('menu', 'menu');
  command('aiStatement', 'aiStatement');
  const account = new Account(context, (uri) => app.browserCode(uri));
  const sidebar = new Sidebar(context, account, app);
  app.sidebarAccount = account;
  context.subscriptions.push(vscode.workspace.onDidGrantWorkspaceTrust(() => { app.resume(); sidebar.soon(); }));
  context.subscriptions.push(vscode.window.registerUriHandler({
    handleUri: (uri) => {
      const query = new URLSearchParams(uri.query), code = query.get('code');
      if (uri.path === '/open') sidebar.openedFromPage(query.get('athina'));
      if (uri.path === '/connect' && code && app.waiting) app.waiting(code);
    },
  }));
  app.resume().catch((error) => console.error('Athina recorder', error));
  sidebar.start().catch((error) => console.error('Athina', error));
  return { app, sidebar }; // for the integration test
}

async function deactivate() {
  if (!app?.recorder) return;
  const { recorder, target } = app;
  app.end('closed');
  // VS Code allows a few seconds here; anything left is sent next time.
  if (target?.token) {
    await Promise.race([
      upload(recorder.log, target.assignment, (n, b) => app.post(target.origin, n, b, target.token))
        .then(() => recorder.log.remove()),
      new Promise((resolve) => setTimeout(resolve, 3000)),
    ]).catch(() => {});
  }
}

module.exports = { activate, deactivate };
