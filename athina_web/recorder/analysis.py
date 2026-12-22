"""Turn a recorded event stream into observations for the instructor.

Confidence says how sure we are that the *described event happened*. It never
says how likely it is that a student cheated:

* high   -- directly observed by the recorder
* medium -- inferred from what was observed
* low    -- a behaviour pattern, easily produced by honest work

The thresholds are first guesses for the beta. They live here, in one place, so
they can be tuned after acting out each attack.
"""
import hashlib
import re
import statistics
import time

#: Bump whenever the output changes, so cached results are recomputed.
VERSION = 1

BLOCK_CHARS = 80      # non-space characters that make an insertion a "block"
BLOCK_LINES = 3       # ... or this many non-blank lines
BLOCK_MIN_CHARS = 25  # ... as long as there is at least this much text
SUGGESTION_REPEATS = 3
RETYPE_MIN_CHARS = 250
RETYPE_MAX_DELETE_RATIO = 0.02
RETYPE_MIN_FORWARD = 0.95
RHYTHM_MIN_KEYS = 150
RHYTHM_MAX_CV = 0.25
IDLE_MS = 5 * 60 * 1000
CLOCK_SLACK_MS = 5 * 60 * 1000
#: A normal log takes well under a second; this stops one built to stall the page.
MAX_SECONDS = 8

AI_EXTENSIONS = re.compile(
    r'copilot|codeium|windsurf|tabnine|claude|chatgpt|openai|codewhisperer|amazon-q|'
    r'\bcody\b|sourcegraph\.|supermaven|continue\.continue|cline|roo-?code|kilo-?code|'
    r'gemini|geminicodeassist|blackbox|aider|intellicode|codegpt|augment|jetbrains\.junie',
    re.I)

_ANSI = re.compile(r'\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-?]*[ -/]*[@-~]|\x1b[@-_]')


def to_units(text):
    """Split astral characters into surrogates.

    VS Code offsets count UTF-16 units while Python counts code points; without
    this one emoji would shift every later edit in the file.
    """
    if not text or max(text) < '\U00010000':
        return text
    return ''.join(c if c < '\U00010000' else
                   chr(0xD800 + ((ord(c) - 0x10000) >> 10)) +
                   chr(0xDC00 + ((ord(c) - 0x10000) & 0x3FF)) for c in text)


def from_units(text):
    return text.encode('utf-16-le', 'surrogatepass').decode('utf-16-le', 'replace')


def clean_terminal(text):
    """Plain text from raw terminal output, applying backspaces."""
    out = []
    for char in _ANSI.sub('', text):
        if char == '\b':
            if out and out[-1] != '\n':
                out.pop()
        elif char in '\n\t' or ord(char) >= 32:
            out.append(char)
    return ''.join(out)


def squash(text):
    """Text without whitespace, case or the mysql '->' continuation prompt."""
    return re.sub(r'\s+', '', re.sub(r'^\s*->', '', text, flags=re.M)).lower()


def text_sha(text):
    return hashlib.sha256(text.encode('utf-8', 'surrogatepass')).hexdigest()


def normalised_sha(text):
    return text_sha('\n'.join(line.rstrip() for line in
                              text.replace('\r\n', '\n').strip().split('\n')))


def line_count(text):
    return sum(1 for line in text.splitlines() if line.strip())


def is_block(text):
    size = len(re.sub(r'\s', '', text))
    return size >= BLOCK_CHARS or (size >= BLOCK_MIN_CHARS and line_count(text) >= BLOCK_LINES)


def _plural(count, noun):
    return '%d %s%s' % (count, noun, '' if count == 1 else 's')


class _Run:
    """State while walking every session of one student, oldest first."""

    def __init__(self, starter):
        self.files = {}
        self.starter = squash('\n'.join(starter))
        self.starter_lines = {squash(line) for text in starter for line in text.splitlines()}
        self.seen = []            # squashed text already present in the recording
        self.typed = {}           # file -> typing statistics
        self.flags = []
        self.states = {}          # file -> normalised hashes of every known version
        self.suggestions = []
        self.ai_extensions = set()
        self.extensions = {}
        self.terminal = {}
        self.gaps = []

    def flag(self, code, confidence, t, session, text, file=None, seq=None):
        self.flags.append({'code': code, 'confidence': confidence, 't': t, 'text': text,
                           'file': file, 'session': session, 'seq': seq})

    def known(self, text):
        """Was this text already in the starter or in a recorded file?"""
        needle = squash(text)
        if not needle or needle in self.starter:
            return True
        return (any(needle in squash(doc) for doc in self.files.values())
                or any(needle in old for old in self.seen))

    def in_terminal(self, text):
        needle = squash(text)
        return any(needle in squash(clean_terminal(out)) for out in self.terminal.values())

    def known_before(self, text, name, before):
        """known(), but against the file as it was before this edit."""
        after = self.files[name]
        self.files[name] = before
        try:
            return self.known(text)
        finally:
            self.files[name] = after

    def remember(self, text):
        squashed = squash(text)
        if len(squashed) >= BLOCK_MIN_CHARS:
            self.seen.append(squashed)
            if len(self.seen) > 400:
                del self.seen[0]

    def set_file(self, name, text):
        self.files[name] = text
        self.states.setdefault(name, set()).add(normalised_sha(from_units(text)))


def _new_lines(run, text):
    """Lines of ``text`` that did not come from the starter files."""
    return [line for line in text.splitlines()
            if len(squash(line)) > 3 and squash(line) not in run.starter_lines]


def _snapshot(run, event, session):
    name, text = event['f'], to_units(event['x'])
    before = run.files.get(name)
    if normalised_sha(from_units(text)) in run.states.get(name, ()):
        pass  # back to a version that was already recorded
    elif event['why'] == 'resync':
        run.gaps.append('%s had to be re-read while recording' % name)
    elif before != text:
        if before is None:
            fresh = _new_lines(run, text)
            if fresh and is_block('\n'.join(fresh)) and not run.known(text):
                run.flag('no_history', 'high', event['t'], session,
                         '%s already in the file when it was first recorded'
                         % _plural(len(fresh), 'line'), name, event['q'])
        else:
            run.gaps.append('%s changed while the recorder was off' % name)
            fresh = [line for line in _new_lines(run, text)
                     if squash(line) not in squash(before)]
            if is_block('\n'.join(fresh)):
                run.flag('offline_change', 'high', event['t'], session,
                         '%s changed while the recorder was off'
                         % _plural(len(fresh), 'line'), name, event['q'])
    run.set_file(name, text)


def _disk(run, event, session):
    name = event['f']
    if event['x'] is None:
        run.remember(run.files.pop(name, ''))
        return
    text = to_units(event['x'])
    before = squash(run.files.get(name, ''))
    fresh = '\n'.join(line for line in _new_lines(run, text) if squash(line) not in before)
    seen = normalised_sha(from_units(text)) in run.states.get(name, ())
    if is_block(fresh) and not seen and not run.known(fresh):
        if event['git']:
            run.flag('git_change', 'medium', event['t'], session,
                     '%s arrived with a git operation (pull, checkout or merge)'
                     % _plural(line_count(fresh), 'line'), name, event['q'])
        else:
            run.flag('outside_edit', 'high', event['t'], session,
                     '%s arrived in the file without being typed there (another program, an '
                     'agent, or a copied file)'
                     % _plural(line_count(fresh), 'line'), name, event['q'])
    run.set_file(name, text)


def _edit(run, event, session):
    name = event['f']
    doc = run.files.get(name, '')
    before = doc
    inserted = []
    deleted = 0
    # VS Code reports the changes of one edit against the text before it, so
    # they are applied from the end of the file backwards.
    for offset, length, text in sorted(event['c'], key=lambda c: c[0], reverse=True):
        text = to_units(text)
        deleted += length
        inserted.append(text)
        if length >= BLOCK_MIN_CHARS:
            run.remember(doc[offset:offset + length])
        doc = doc[:offset] + text + doc[offset + length:]
    run.files[name] = doc
    text = '\n'.join(reversed(inserted))
    origin = event['o']
    stats = run.typed.setdefault(name, {'typed': 0, 'deleted': 0, 'forward': 0, 'edits': 0,
                                        'end': None, 'times': [], 'first': event['t'],
                                        'last': event['t'], 'session': session})

    if origin in ('undo', 'redo'):
        return
    if origin in ('paste_in', 'paste_out'):
        # 'paste_in' is only the client's claim, so it gets the same check: text
        # copied inside the assignment is always known from the replay.
        if is_block(text) and not run.known_before(text, name, before):
            lines = _plural(line_count(text), 'line')
            if run.in_terminal(text):
                run.flag('terminal_paste', 'low', event['t'], session,
                         '%s pasted after appearing in the VS Code terminal' % lines,
                         name, event['q'])
            else:
                run.flag('outside_paste', 'high', event['t'], session,
                         '%s pasted from outside the assignment' % lines, name, event['q'])
        return
    if origin == 'type' and len(text) == 1:
        stats['times'].append(event['t'])
    # Comparing whole files is slow, and a keystroke is never reformatting.
    if origin != 'type' and squash(doc) == squash(before):
        return  # only formatting

    if origin == 'auto' and is_block(text) and not run.known_before(text, name, before):
        if event['a'] and event['w']:
            run.suggestions.append((event['t'], name, line_count(text), session, event['q']))
        else:
            run.flag('background_edit', 'medium', event['t'], session,
                     '%s added while the student was not in that file, probably by an '
                     'extension or agent' % _plural(line_count(text), 'line'),
                     name, event['q'])
        return

    # Ordinary typing.
    stats['typed'] += len(re.sub(r'\s', '', text))
    stats['deleted'] += deleted
    stats['edits'] += 1
    stats['last'] = event['t']
    if len(event['c']) == 1:
        offset, length, _ = event['c'][0]
        if stats['end'] is None or (stats['end'] <= offset <= stats['end'] + 4 and not length):
            stats['forward'] += 1
        stats['end'] = offset + len(text)


def _patterns(run):
    for name, stats in run.typed.items():
        if stats['typed'] >= RETYPE_MIN_CHARS:
            ratio = stats['deleted'] / stats['typed']
            forward = stats['forward'] / max(1, stats['edits'])
            if ratio <= RETYPE_MAX_DELETE_RATIO and forward >= RETYPE_MIN_FORWARD:
                run.flag('linear_typing', 'low', stats['first'], stats['session'],
                         'Typed start to finish with almost no corrections (%d characters, '
                         '%.1f%% deleted)' % (stats['typed'], 100 * ratio), name)
        intervals = [b - a for a, b in zip(stats['times'], stats['times'][1:]) if 0 < b - a < 2000]
        if len(intervals) >= RHYTHM_MIN_KEYS:
            cv = statistics.pstdev(intervals) / statistics.mean(intervals)
            if cv < RHYTHM_MAX_CV:
                run.flag('regular_rhythm', 'low', stats['first'], stats['session'],
                         'Unusually even typing rhythm over %d keys' % len(intervals), name)
    if len(run.suggestions) >= SUGGESTION_REPEATS and run.ai_extensions:
        first = run.suggestions[0]
        run.flag('suggestions', 'medium', first[0], first[3],
                 '%d blocks appeared in one step with no paste, while an AI extension was '
                 'active; consistent with accepting suggestions' % len(run.suggestions),
                 first[1], first[4])
    else:
        for t, name, lines, session, seq in run.suggestions:
            run.flag('sudden_block', 'medium', t, session,
                     '%s appeared in one step with no paste event (suggestion, snippet or '
                     'drag and drop)' % _plural(lines, 'line'), name, seq)


def analyse(sessions, starter=(), submitted=None):
    """Analyse one student's work.

    ``sessions``  -- [{'uuid', 'events': [...], 'chunks': [(first_seq, received_ms)]}]
    ``starter``   -- texts of the files handed out with the assignment
    ``submitted`` -- {path: text} currently in the student's repository, or None
    """
    run = _Run(list(starter))
    deadline = time.monotonic() + MAX_SECONDS
    complete = True
    active = away = 0
    summary_sessions = []

    for session in sessions:
        events, sid = session['events'], session['uuid']
        if not events:
            continue
        last_t = None
        unfocused_at = None
        stopped = False
        session_active = 0
        for event in events:
            if time.monotonic() > deadline:
                complete = False
                break
            t, kind = event['t'], event['k']
            if last_t is not None:
                if t < last_t - CLOCK_SLACK_MS:
                    run.gaps.append('the computer clock moved backwards')
                # Heartbeats prove the recorder ran, not that anyone worked.
                if kind != 'hb' and unfocused_at is None:
                    session_active += min(max(0, t - last_t), IDLE_MS)
            if kind != 'hb':
                last_t = t

            if kind == 'start':
                if not event['paste']:
                    run.gaps.append('paste detection was switched off in VS Code')
            elif kind == 'exts':
                for ext_id, version, is_active in event['list']:
                    run.extensions[ext_id] = version
                    if is_active and AI_EXTENSIONS.search(ext_id):
                        run.ai_extensions.add(ext_id)
            elif kind == 'snap':
                _snapshot(run, event, sid)
            elif kind == 'disk':
                _disk(run, event, sid)
            elif kind == 'edit':
                _edit(run, event, sid)
            elif kind == 'save':
                name = event['f']
                if name in run.files:
                    run.states.setdefault(name, set()).add(
                        normalised_sha(from_units(run.files[name])))
            elif kind == 'focus':
                if not event['on']:
                    unfocused_at = t
                elif unfocused_at is not None:
                    away += max(0, t - unfocused_at)
                    unfocused_at = None
            elif kind == 'cmd':
                run.terminal[(sid, event['id'])] = event['line'] + '\n'
            elif kind == 'out':
                key = (sid, event['id'])
                run.terminal[key] = (run.terminal.get(key, '') + event['x'])[-200000:]
            elif kind == 'skip':
                run.gaps.append('%s was not recorded (%s)' % (event['f'], event['why']))
            elif kind == 'stop':
                stopped = True
                if event['why'] == 'paused':
                    run.gaps.append('the student paused the recorder')
        active += session_active

        for (first, received), following in zip(
                session.get('chunks', []), session.get('chunks', [])[1:] + [(len(events), None)]):
            newest = events[min(following[0], len(events)) - 1]['t']
            if newest > received + CLOCK_SLACK_MS:
                run.gaps.append('the computer clock was ahead of the server')
            elif received - newest > 24 * 3600 * 1000:
                run.gaps.append('part of the log arrived more than a day late')
        summary_sessions.append({'uuid': sid, 'start': events[0]['t'], 'end': events[-1]['t'],
                                 'active_ms': session_active, 'events': len(events),
                                 'stopped': stopped})

    _patterns(run)
    if not complete:
        run.gaps.insert(0, 'the log takes too long to analyse; only part of it was checked')

    if complete and submitted and summary_sessions:
        for name, text in sorted(submitted.items()):
            fresh = _new_lines(run, text)
            if fresh and normalised_sha(text) not in run.states.get(name, ()):
                run.gaps.append('the submitted %s was never seen by the recorder' % name)
                if is_block('\n'.join(fresh)):
                    run.flag('unrecorded_version', 'medium', summary_sessions[-1]['end'], None,
                             'The submitted version does not match any recorded version', name)

    order = {'high': 0, 'medium': 1, 'low': 2}
    run.flags.sort(key=lambda f: (order[f['confidence']], f['t']))
    typed = sum(s['typed'] for s in run.typed.values())
    deleted = sum(s['deleted'] for s in run.typed.values())
    intervals = [b - a for s in run.typed.values()
                 for a, b in zip(s['times'], s['times'][1:]) if 0 < b - a < 2000]
    gaps = list(dict.fromkeys(run.gaps))
    return {
        'flags': run.flags,
        'counts': {level: sum(f['confidence'] == level for f in run.flags) for level in order},
        'coverage': 'none' if not summary_sessions else 'gaps' if gaps else 'good',
        'gaps': gaps[:50],
        'sessions': summary_sessions,
        'active_ms': active,
        'away_ms': away,
        'typed': typed,
        'delete_ratio': round(deleted / typed, 3) if typed else None,
        'key_interval_ms': round(statistics.median(intervals)) if intervals else None,
        'ai_extensions': sorted(run.ai_extensions),
        'extensions': sorted('%s %s' % item for item in run.extensions.items()),
        'files': {name: from_units(text) for name, text in sorted(run.files.items())},
    }
