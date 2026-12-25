'use strict';
// Runs git with the student's GitLab key. The key is passed in the environment and only
// offered to the course's own server: it is never in a command line, a remote or a file.
const { spawn } = require('child_process');
const { explain, parseStatus } = require('./feedback');

const HELPER = '!f() { test "$1" = get && echo username=oauth2 && echo "password=$ATHINA_GIT_KEY"; }; f';

class GitError extends Error {
  constructor(output, host) { const why = explain(output, host); super(why.text); this.kind = why.kind; }
}

class Git {
  /** `login` is {base, key}, or null to leave signing in to git's own settings. */
  constructor(program, login) { this.program = program; this.login = login; }

  run(args, { cwd, ok = [0], timeout = 120000, signal } = {}) {
    const { login } = this;
    const auth = login ? ['-c', 'credential.helper=', '-c', `credential.${login.base}.helper=${HELPER}`] : [];
    return new Promise((resolve, reject) => {
      const env = { ...process.env, GIT_TERMINAL_PROMPT: '0', LC_ALL: 'C', LANGUAGE: 'C', ...(login && { ATHINA_GIT_KEY: login.key }) };
      if (login) { delete env.GIT_ASKPASS; delete env.SSH_ASKPASS; }
      const child = spawn(this.program, ['--no-optional-locks', ...auth, ...args], { cwd, env, signal, windowsHide: true, timeout });
      let out = '', err = '';
      child.stdout.setEncoding('utf8').on('data', (t) => { out += t; });
      child.stderr.setEncoding('utf8').on('data', (t) => { err = (err + t).slice(-20000); });
      child.stdin.end();
      child.on('error', reject);
      child.on('close', (code, killed) => (ok.includes(code) ? resolve(out)
        : reject(new GitError(killed ? 'timed out' : err + out, login ? new URL(login.base).host : 'GitLab'))));
    });
  }

  clone(url, folder, signal) { return this.run(['clone', '--', url, folder], { timeout: 600000, signal }); }
  async status(cwd) { return parseStatus(await this.run(['status', '--porcelain=v1', '-z', '--branch', '--untracked-files=all'], { cwd })); }
  async origin(cwd) { return (await this.run(['config', '--get', 'remote.origin.url'], { cwd, ok: [0, 1] })).trim(); }

  /** Commit everything. Returns false when there was nothing to commit. */
  async commit(cwd, message, person) {
    await this.run(['add', '--all'], { cwd });
    const { files } = await this.status(cwd);
    if (!files.length) return false;
    const known = (await this.run(['config', '--get', 'user.email'], { cwd, ok: [0, 1] })).trim();
    const who = known ? [] : ['-c', `user.name=${person.name}`, '-c', `user.email=${person.email}`];
    await this.run([...who, 'commit', '--quiet', '-m', message], { cwd });
    return true;
  }

  async pull(cwd, person) {
    const known = (await this.run(['config', '--get', 'user.email'], { cwd, ok: [0, 1] })).trim();
    const who = known ? [] : ['-c', `user.name=${person.name}`, '-c', `user.email=${person.email}`];
    try { await this.run([...who, 'pull', '--no-rebase', '--no-edit', '--quiet'], { cwd }); }
    catch (error) {
      // Leave the folder as it was rather than with conflict markers in it.
      if (error.kind === 'conflict') await this.run(['merge', '--abort'], { cwd }).catch(() => {});
      throw error;
    }
  }

  /** Send commits, first taking in what a group member sent in the meantime. */
  async push(cwd, branch, person) {
    const send = () => this.run(['push', '--quiet', '--set-upstream', 'origin', `HEAD:refs/heads/${branch}`], { cwd });
    try { await send(); }
    catch (error) {
      if (error.kind !== 'behind') throw error;
      await this.run(['fetch', '--quiet', 'origin'], { cwd });
      await this.run(['branch', '--quiet', `--set-upstream-to=origin/${branch}`], { cwd });
      await this.pull(cwd, person);
      await send();
    }
  }
}

module.exports = { Git, GitError };
