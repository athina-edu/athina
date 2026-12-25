'use strict';
// Pure logic of the side bar, no VS Code API, so plain Node can test it.
const { sha256 } = require('./core');

/** The address of an Athina server from whatever was pasted. Only https, except on this machine. */
function parseOrigin(text) {
  let url;
  text = String(text || '').trim();
  try { url = new URL(/^[a-z][a-z0-9+.-]*:\/\//i.test(text) ? text : 'https://' + text); } catch { return null; }
  if (url.username || url.password || !url.hostname) return null;
  if (url.protocol === 'https:' || (url.protocol === 'http:' && ['localhost', '127.0.0.1'].includes(url.hostname))) return url.origin;
  return null;
}

/** Repository addresses compared without credentials, case of the host, or ".git". */
function repoKey(address) {
  const text = String(address || '').trim();
  const ssh = /^(?:ssh:\/\/)?[^@/\s]+@([^:/\s]+)(?::\d+(?=\/))?[:/](.+)$/.exec(text);
  let host, path;
  if (ssh) [, host, path] = ssh;
  else { try { ({ host, pathname: path } = new URL(text)); } catch { return ''; } }
  path = path.replace(/^\/+|\/+$/g, '').replace(/\.git$/, '');
  return host && path ? `${host.toLowerCase()}/${path}` : '';
}

/** May we hand this address to git? Never "ext::" helpers, options, or plain http elsewhere. */
function safeClone(address) {
  let url;
  try { url = new URL(address); } catch { return null; }
  const local = ['localhost', '127.0.0.1'].includes(url.hostname);
  if (url.username || url.password || !(url.protocol === 'https:' || (local && url.protocol === 'http:'))) return null;
  return { url: url.href, base: url.origin, host: url.host, name: folderName(url.pathname.replace(/\/+$/, '').replace(/\.git$/, '').split('/').pop()) };
}

/** A folder name that is valid on Windows, macOS and Linux. */
function folderName(text) {
  const name = String(text || '').replace(/[<>:"/\\|?*\x00-\x1f]/g, '-').replace(/^[. ]+|[. ]+$/g, '').slice(0, 80);
  return !name || /^(con|prn|aux|nul|com\d|lpt\d)$/i.test(name) ? 'assignment' : name;
}

/**
 * What is new in a repository's issues. `before` is what this returned as `seen` last
 * time; without it everything counts as already read.
 */
function news(before, issues) {
  const seen = {}, items = [];
  for (const issue of issues) {
    const old = before?.[issue.iid];
    const last = Math.max(0, ...issue.comments.map((c) => c.id));
    const hash = sha256(issue.title + '\n' + issue.body);
    seen[issue.iid] = { h: hash, c: Math.max(last, old?.c || 0) };
    if (!before) continue;
    // "Test in progress" is a status, not feedback; the result replaces that text.
    if (!issue.running && old?.h !== hash) items.push({ kind: issue.grade ? 'grade' : 'issue', issue });
    for (const comment of issue.comments) {
      if (comment.id > (old?.c || 0) && !comment.mine) items.push({ kind: 'comment', issue, comment });
    }
  }
  // Older issues that are no longer listed must not count as new if they return.
  return { seen: { ...before, ...seen }, items };
}

/** One line of plain text for a notification. */
function headline(item, name) {
  if (item.kind === 'grade') return `${name}: ${item.issue.grade}. Your feedback is ready.`;
  if (item.kind === 'comment') return `${item.comment.author} on ${name}: ${plain(item.comment.body)}`;
  return `${name}: ${plain(item.issue.title.replace(/^.* — /, ''))}`;
}

const plain = (text) => {
  const line = text.replace(/[*_`#>|]+/g, '').replace(/\[([^\]]*)\]\([^)]*\)/g, '$1').replace(/\s+/g, ' ').trim();
  return line.length > 140 ? line.slice(0, 139) + '…' : line;
};

/** The result to show for an assignment: the newest report. */
const latestGrade = (issues) => issues.filter((i) => i.grade).sort((a, b) => b.iid - a.iid)[0]?.grade || null;

/** Read `git status --porcelain=v1 -z --branch`. */
function parseStatus(text) {
  const parts = text.split('\0');
  const head = /^## (?:No commits yet on )?(.*?)(?:\.\.\.\S+)?(?: \[(.*)\])?$/.exec(parts.shift() || '') || [];
  const count = (word) => +(new RegExp(word + ' (\\d+)').exec(head[2] || '')?.[1] || 0);
  const files = [];
  for (let i = 0; i < parts.length; i++) {
    if (!parts[i]) continue;
    const code = parts[i].slice(0, 2);
    files.push({ code, path: parts[i].slice(3) });
    if (/[RC]/.test(code)) i++; // the old name follows
  }
  return { branch: /^HEAD \(no branch\)/.test(head[1] || '') ? null : head[1] || null,
    ahead: count('ahead'), behind: count('behind'), files,
    conflict: files.some((f) => /^(DD|AU|UD|UA|DU|AA|UU)$/.test(f.code)) };
}

/** Why git failed, in words a student can act on. */
function explain(output, host) {
  if (/could not resolve|timed? ?out|failed to connect|couldn't connect|connection (refused|reset)|unreachable/i.test(output)) {
    return { kind: 'network', text: `Could not reach ${host}. Connect to your university's VPN and try again.` };
  }
  if (/\[rejected\]|non-fast-forward|fetch first/i.test(output)) return { kind: 'behind', text: 'GitLab has newer changes.' };
  if (/authentication failed|access denied|could not read username|returned error: 40[13]|HTTP Basic/i.test(output)) {
    return { kind: 'auth', text: `${host} refused the sign-in.` };
  }
  if (/conflict|automatic merge failed/i.test(output)) return { kind: 'conflict', text: 'The same lines were changed on GitLab and here.' };
  const line = output.split('\n').map((l) => l.replace(/^(remote|fatal|error|hint): */i, '').trim()).filter(Boolean).pop();
  return { kind: 'other', text: line || 'Git stopped without an explanation.' };
}

module.exports = { parseOrigin, repoKey, safeClone, folderName, news, headline, latestGrade, parseStatus, explain };
