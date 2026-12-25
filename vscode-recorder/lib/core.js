'use strict';
// Pure logic, no VS Code API, so it can be tested with plain Node.
// Keep limits and event shapes in step with athina_web/recorder/protocol.py.
const crypto = require('crypto');

const FILE_LIMIT = 120000;      // characters; larger files are noted, not recorded
const MAX_CHANGES = 5000;
const BATCH_BYTES = 600000;
const BATCH_EVENTS = 1500;

const sha256 = (text) => crypto.createHash('sha256').update(text, 'utf8').digest('hex');
const genesis = (session) => sha256('athina-recorder:' + session);
const advance = (hash, line) => sha256(hash + '\n' + line);
const squash = (text) => text.replace(/\s+/g, '');

/** Parse a setup link. Only https, except for a server on this machine. */
function parseSetup(link) {
  const m = /^(https?:\/\/[^/\s?#@]+)\/recorder\/setup\/([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\/?$/
    .exec(String(link || '').trim());
  if (!m) return null;
  if (m[1].startsWith('http:') && !/^http:\/\/(localhost|127\.0\.0\.1)(:\d+)?$/.test(m[1])) return null;
  return { origin: m[1], assignment: m[2] };
}

const SKIP_DIRS = new Set(['.git', '.athina', '.vscode', '.idea', 'node_modules', '.venv', 'venv',
  'env', '__pycache__', '.tox', 'dist', 'build', 'target', '.gradle', '.Rproj.user']);
const SECRET_FILES = /^(\.env.*|\.netrc|\.pgpass|\.my\.cnf|id_(rsa|dsa|ecdsa|ed25519).*|credentials.*|secrets?\..*|.*\.(pem|key|p12|pfx|jks))$/i;
const BINARY = /\.(png|jpe?g|gif|bmp|ico|webp|pdf|zip|gz|tgz|bz2|xz|7z|rar|jar|war|class|o|obj|so|dll|dylib|exe|bin|pyc|sqlite3?|db|mp[34]|mov|avi|wav|woff2?|ttf|docx?|xlsx?|pptx?|vsix)$/i;

/** Is this path, relative to the assignment folder, one we record? */
function isTracked(relative) {
  if (!relative || relative.length > 300 || relative.startsWith('/') || /[\\\x00-\x1f]/.test(relative)) return false;
  const parts = relative.split('/');
  if (parts.includes('..') || parts.slice(0, -1).some((p) => SKIP_DIRS.has(p))) return false;
  const name = parts[parts.length - 1];
  return !SECRET_FILES.test(name) && !BINARY.test(name);
}

const HIDDEN = '[removed]';
/** Remove common password and token formats from terminal text. */
function redact(text) {
  return text
    .replace(/\b((?:mysql|mariadb|mysqldump|mysqladmin|mysqlimport|mycli)\b[^\n|;&]*?\s-p)([^\s'"]+|'[^']*'|"[^"]*")/g, '$1' + HIDDEN)
    .replace(/(--?(?:password|passwd|pwd|token|secret|api[-_]?key)[= ])('[^']*'|"[^"]*"|\S+)/gi, '$1' + HIDDEN)
    .replace(/(\b\w*(?:PASSWORD|PASSWD|PWD|TOKEN|SECRET|API_?KEY)\w*\s*[=:]\s*)('[^']*'|"[^"]*"|[^\s;,)]+)/gi, '$1' + HIDDEN)
    .replace(/(\bIDENTIFIED\s+(?:WITH\s+\S+\s+)?(?:BY|AS)\s+)('[^']*'|"[^"]*")/gi, '$1' + HIDDEN)
    .replace(/(\b[a-z][a-z0-9+.-]*:\/\/[^\s:/@]*:)[^\s@/]+@/gi, '$1' + HIDDEN + '@')
    .replace(/(\bBearer\s+)\S+/gi, '$1' + HIDDEN)
    .replace(/\b(glpat-|gh[pousr]_|github_pat_|sk-|athrec_|athapp_)[\w-]{8,}/g, '$1' + HIDDEN);
}

/**
 * Plain text from raw terminal output. Prompts redraw the line being typed, so
 * this keeps a cursor within the current line and shows only the end result.
 */
function cleanTerminal(raw) {
  const tokens = /\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[([0-?]*)[ -/]*([@-~])|\x1b[()][\s\S]|\x1b[=>@-_]|[\s\S]/gu;
  const done = [];
  let line = [], col = 0;
  for (const m of raw.replace(/\r+\n/g, '\n').matchAll(tokens)) {
    const c = m[0], n = parseInt(m[1], 10) || 0;
    if (c === '\n') { done.push(line.join('').trimEnd()); line = []; col = 0; }
    else if (c === '\r') col = 0;
    else if (c === '\b') col = Math.max(0, col - 1);
    else if (m[2] === 'C') col += Math.min(n || 1, 500);
    else if (m[2] === 'D') col = Math.max(0, col - (n || 1));
    else if (m[2] === 'G') col = Math.min(Math.max(0, (n || 1) - 1), 5000);
    else if (m[2] === 'K') { if (n === 2) line = []; else if (n === 0) line.length = Math.min(line.length, col); }
    else if (m[2] === 'J') { if (n !== 1) line.length = Math.min(line.length, col); }
    else if (m[2] === 'P') line.splice(col, n || 1);
    else if (m[2] === '@') line.splice(col, 0, ...Array(Math.min(n || 1, 500)).fill(' '));
    else if (c[0] !== '\x1b' && (c === '\t' || c >= ' ') && c !== '\x7f') {
      while (line.length < col) line.push(' ');
      line[col++] = c;
    }
  }
  done.push(line.join(''));
  return done.join('\n');
}

/**
 * Turns a command's raw output stream into bounded, redacted text.
 *
 * Text is released a whole line at a time, so a password typed slowly at a
 * `mysql>` prompt is seen complete by redact(). Each burst is capped rather
 * than the whole command: a huge result set is cut short while the queries
 * typed after it are still recorded.
 */
class TerminalFilter {
  constructor(emit, { burst = 2000, total = 200000, quiet = 1000 } = {}) {
    Object.assign(this, { emit, burst, total, quiet, held: '', used: 0, sent: 0, last: 0, full: false });
  }

  push(raw, now) {
    if (now - this.last > this.quiet) { this.used = 0; this.cut = false; }
    this.last = now;
    // Full-screen programs (vim, less) redraw constantly and are not a log.
    for (const part of raw.split(/(\x1b\[\?(?:1049|47)[hl])/)) {
      if (/^\x1b\[\?(?:1049|47)[hl]$/.test(part)) this.full = part.endsWith('h');
      else if (!this.full) this.held += part;
    }
    const end = this.held.lastIndexOf('\n') + 1;
    if (end) { const text = this.held.slice(0, end); this.held = this.held.slice(end); this.release(text); }
    else if (this.held.length > 8000) this.held = this.held.slice(-4000);
  }

  release(raw) {
    let text = redact(cleanTerminal(raw));
    const room = Math.min(this.burst - this.used, this.total - this.sent);
    if (text.length > room) {
      text = this.cut ? '' : text.slice(0, Math.max(0, room)) + '\n[output shortened]\n';
      this.cut = true;
    }
    this.used += text.length; this.sent += text.length;
    if (text) this.emit(text);
  }

  end() { if (this.held) this.release(this.held); this.held = ''; }
}

const TYPED = /^(?:[\s\S]|\r?\n[ \t]*|[ \t]*|\(\)|\[\]|\{\}|""|''|``|<>)$/;

/** Where did an edit come from? `paste` is the latest paste seen, or null. */
function originOf(changes, reason, paste, now) {
  if (reason === 1) return 'undo';
  if (reason === 2) return 'redo';
  if (paste && now - paste.at < 5000) {
    const text = squash(changes.map((c) => c.text).join(''));
    const reversed = squash(changes.slice().reverse().map((c) => c.text).join(''));
    const pasted = squash(paste.text);
    if (text && (text === pasted || reversed === pasted ||
        // the same clipboard text pasted at several cursors
        (changes.length > 1 && changes.every((c) => squash(c.text) === pasted)))) {
      return paste.inside ? 'paste_in' : 'paste_out';
    }
  }
  return changes.every((c) => TYPED.test(c.text)) ? 'type' : 'auto';
}

/** Apply VS Code content changes (all relative to the text before them). */
function applyChanges(text, changes) {
  for (const c of changes.slice().sort((a, b) => b.rangeOffset - a.rangeOffset)) {
    text = text.slice(0, c.rangeOffset) + c.text + text.slice(c.rangeOffset + c.rangeLength);
  }
  return text;
}

/** The next upload from `lines`, starting at sequence number `first`. */
function nextBatch(lines, first, hash) {
  const events = [];
  let size = 0;
  for (const line of lines) {
    const bytes = Buffer.byteLength(JSON.stringify(line));
    if (events.length && (size + bytes > BATCH_BYTES || events.length >= BATCH_EVENTS)) break;
    events.push(line);
    size += bytes;
    hash = advance(hash, line);
  }
  return { first, events, last: hash };
}

module.exports = { FILE_LIMIT, MAX_CHANGES, sha256, genesis, advance, squash, parseSetup, isTracked,
  redact, cleanTerminal, TerminalFilter, originOf, applyChanges, nextBatch };
