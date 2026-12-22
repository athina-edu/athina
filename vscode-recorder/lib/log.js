'use strict';
// The local queue: one append-only file per session, deleted once uploaded.
const fs = require('fs');
const path = require('path');
const crypto = require('crypto');
const core = require('./core');

class SessionLog {
  constructor(dir, now = Date.now) {
    this.id = crypto.randomUUID();
    this.file = path.join(dir, this.id + '.jsonl');
    this.now = now;
    this.seq = 0;            // next sequence number to write
    this.acked = 0;          // next sequence number the server expects
    this.hash = core.genesis(this.id); // chain value at `acked`
    this.pending = [];       // lines from `acked` on
    this.unwritten = [];
    this.closed = false;
    fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
  }

  add(kind, fields = {}) {
    if (this.closed) return;
    const line = JSON.stringify({ q: this.seq++, t: this.now(), k: kind, ...fields });
    this.pending.push(line);
    this.unwritten.push(line);
  }

  /** Synchronous on purpose: it must also finish while VS Code is closing. */
  flush() {
    if (!this.unwritten.length) return;
    fs.appendFileSync(this.file, this.unwritten.join('\n') + '\n', { mode: 0o600 });
    this.unwritten = [];
  }

  close(why) { this.add('stop', { why }); this.closed = true; this.flush(); }
  remove() { fs.rmSync(this.file, { force: true }); }

  /** Sessions left behind by a crash, a shutdown or time spent offline. */
  static leftovers(dir, exceptId, quietMs = 180000) {
    let names = [];
    try { names = fs.readdirSync(dir); } catch { return []; }
    return names.filter((n) => /^[0-9a-f-]{36}\.jsonl$/.test(n) && !n.startsWith(exceptId))
      .map((n) => ({ file: path.join(dir, n), stat: fs.statSync(path.join(dir, n)) }))
      .sort((a, b) => a.stat.mtimeMs - b.stat.mtimeMs)
      .map(({ file, stat }) => {
        const log = Object.create(SessionLog.prototype);
        const lines = [];
        for (const line of fs.readFileSync(file, 'utf8').split('\n')) {
          // A crash can leave half a line at the end; nothing after it counts.
          try { if (JSON.parse(line).q !== lines.length) break; } catch { break; }
          lines.push(line);
        }
        const id = path.basename(file, '.jsonl');
        return Object.assign(log, { id, file, pending: lines, acked: 0, seq: lines.length,
          hash: core.genesis(id), unwritten: [], closed: true,
          // Without a final event it may belong to a window that is still open.
          done: Date.now() - stat.mtimeMs > quietMs || /"k":"stop"/.test(lines[lines.length - 1] || '') });
      }).filter((log) => log.done);
  }
}

/** Raised when the server gives an answer that changes what we should do. */
class ServerError extends Error {
  constructor(status, message) { super(message); this.status = status; }
}

/** Upload everything pending in `log`. `post(path, body)` -> {status, body}. */
async function upload(log, assignment, post) {
  let skips = 0;
  while (log.pending.length) {
    const batch = core.nextBatch(log.pending, log.acked, log.hash);
    const reply = await post('events', { assignment, session: log.id, ...batch });
    if (reply.status === 200) {
      log.pending.splice(0, batch.events.length);
      log.acked += batch.events.length;
      log.hash = batch.last;
    } else if (reply.status === 409 && Number.isInteger(reply.body.next)
        && reply.body.next > log.acked && reply.body.next <= log.seq && skips++ < 3) {
      // An earlier upload arrived but its answer was lost: move forward,
      // provided the server's chain is the one we have.
      let hash = log.hash;
      const count = reply.body.next - log.acked;
      for (const line of log.pending.slice(0, count)) hash = core.advance(hash, line);
      if (hash !== reply.body.hash) throw new ServerError(422, 'the server has a different log');
      log.pending.splice(0, count);
      log.acked += count;
      log.hash = hash;
    } else {
      throw new ServerError(reply.status, reply.body.error || 'HTTP ' + reply.status);
    }
  }
}

module.exports = { SessionLog, upload, ServerError };
