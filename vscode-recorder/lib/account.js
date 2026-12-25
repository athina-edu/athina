'use strict';
// Who is signed in to Athina, and the keys that go with it. Keys live in VS Code's
// secret storage, which uses the operating system's keychain.
const vscode = require('vscode');
const crypto = require('crypto');
const { sha256 } = require('./core');

class ApiError extends Error {
  constructor(status, message) { super(message); this.status = status; }
}

class Account {
  /** `browser(url)` opens a page and resolves with the code it hands back. */
  constructor(context, browser) { Object.assign(this, { context, browser }); }

  get origin() { return this.context.globalState.get('athina.origin'); }
  setOrigin(origin) { return this.context.globalState.update('athina.origin', origin); }

  /** Read every time: another window may have signed in or renewed the git key. */
  async load() {
    if (!this.origin) return null;
    try { return JSON.parse(await this.context.secrets.get('app:' + this.origin)) || null; } catch { return null; }
  }
  save(data) { return this.context.secrets.store('app:' + this.origin, JSON.stringify(data)); }
  forget() { return this.context.secrets.delete('app:' + this.origin); }

  async post(name, body, token) {
    let reply;
    try {
      reply = await fetch(`${this.origin}/recorder/api/app/${name}/`, {
        method: 'POST', redirect: 'error', signal: AbortSignal.timeout(30000),
        headers: { 'Content-Type': 'application/json', ...(token && { Authorization: 'Bearer ' + token }) },
        body: JSON.stringify(body),
      });
    } catch { throw new ApiError(0, 'No connection to Athina.'); }
    const data = await reply.json().catch(() => ({}));
    if (reply.status !== 200) throw new ApiError(reply.status, data.error || 'HTTP ' + reply.status);
    return data;
  }

  async call(name, body = {}) {
    const data = await this.load();
    if (!data) throw new ApiError(401, 'Not signed in.');
    return this.post(name, body, data.token);
  }

  async signIn() {
    const verifier = crypto.randomBytes(32).toString('hex');
    const code = await this.browser(vscode.Uri.parse(`${this.origin}/recorder/connect/?c=${sha256(verifier)}`));
    if (!code) return false;
    const reply = await this.post('token', { code: code.trim(), verifier });
    await this.save({ token: reply.token, user: reply.user, host: reply.host, git: Account.dated(reply.git) });
    return true;
  }

  async signOut() {
    await this.call('signout').catch(() => { /* the key is forgotten here in any case */ });
    await this.forget();
  }

  static dated(git) {
    return git?.access ? { access: git.access, refresh: git.refresh, until: Date.now() + (git.seconds - 300) * 1000 } : null;
  }

  /** GitLab's key for cloning and pushing, renewed when needed. Null when there is none. */
  gitKey() {
    this.renewing ??= this.renew().finally(() => { this.renewing = null; });
    return this.renewing;
  }

  async renew() {
    const data = await this.load();
    if (!data?.git) return null;
    // Right after a renewal the secret storage can still answer with the old, used key.
    if (this.last?.used === data.git.refresh) data.git = this.last.git;
    if (data.git.until > Date.now()) return data.git.access;
    try {
      const git = Account.dated(await this.call('git', { refresh: data.git.refresh }));
      this.last = { used: data.git.refresh, git };
      await this.save({ ...data, git });
      return git.access;
    } catch (error) {
      // Each renewal key works once. Another window may have been quicker.
      await new Promise((resolve) => setTimeout(resolve, 1000));
      const now = await this.load();
      if (now?.git && now.git.refresh !== data.git.refresh) return now.git.access;
      throw error.status === 403 ? new ApiError(403, 'Your GitLab sign-in has expired. Sign in again.') : error;
    }
  }
}

module.exports = { Account, ApiError };
