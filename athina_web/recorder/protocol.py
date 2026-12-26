"""Strict validation of uploaded recorder events.

Every upload is treated as hostile, including one from a real student: anything
with an unknown kind, an unknown field, a wrong type or an excessive size is
rejected whole. Keep in step with vscode-recorder/lib/core.js.
"""
import hashlib
import json
import re

MAX_BODY = 1024 * 1024
MAX_EVENTS = 2000
MAX_TEXT = 256 * 1024
MAX_STUDENT_BYTES = 60 * 1024 * 1024
MAX_SESSIONS = 2000

EDIT_ORIGINS = ('type', 'auto', 'undo', 'redo', 'paste_in', 'paste_out')


class Invalid(ValueError):
    pass


def _int(low, high):
    return lambda v: type(v) is int and low <= v <= high


def _text(limit):
    return lambda v: isinstance(v, str) and len(v) <= limit


def _optional(check):
    return lambda v: v is None or check(v)


def _bool(v):
    return type(v) is bool


def _path(v):
    return (isinstance(v, str) and 0 < len(v) <= 300 and not v.startswith('/')
            and '\\' not in v and all(ord(c) >= 32 for c in v)
            and '..' not in v.split('/'))


def _changes(v):
    return (isinstance(v, list) and 0 < len(v) <= 5000 and all(
        isinstance(c, list) and len(c) == 3 and _int(0, 10 ** 8)(c[0])
        and _int(0, 10 ** 8)(c[1]) and _text(MAX_TEXT)(c[2]) for c in v))


def _extensions(v):
    return (isinstance(v, list) and len(v) <= 1000 and all(
        isinstance(e, list) and len(e) == 3 and _text(200)(e[0])
        and _text(60)(e[1]) and _bool(e[2]) for e in v))


def _sha(v):
    return isinstance(v, str) and re.fullmatch(r'[0-9a-f]{64}', v) is not None


_OFFSET = _int(0, 10 ** 8)
_ID = _int(0, 10 ** 9)

#: kind -> {field: check}. All fields are required, none may be added.
KINDS = {
    'start': {'v': _text(40), 'vs': _text(60), 'os': _text(40), 'paste': _bool},
    'exts': {'list': _extensions},  # versions before 0.3.2; see without_extensions
    'snap': {'f': _path, 'x': _text(MAX_TEXT),
             'why': lambda v: v in ('first', 'same', 'offline', 'resync')},
    'edit': {'f': _path, 'c': _changes, 'o': lambda v: v in EDIT_ORIGINS,
             'a': _bool, 'w': _bool},
    'save': {'f': _path, 'sha': _sha},
    'disk': {'f': _path, 'x': _optional(_text(MAX_TEXT)), 'git': _bool},
    'focus': {'on': _bool},
    'cmd': {'id': _ID, 'line': _text(8192)},
    'out': {'id': _ID, 'x': _text(16384)},
    'cmdend': {'id': _ID, 'code': _optional(_int(-2 ** 33, 2 ** 33))},
    'run': {'what': lambda v: v in ('debug', 'task'), 'name': _text(200), 'on': _bool},
    'skip': {'f': _path, 'n': _OFFSET, 'why': _text(60)},
    'hb': {},
    'stop': {'why': _text(60)},
}


def genesis(session_uuid):
    return hashlib.sha256(('athina-recorder:%s' % session_uuid).encode()).hexdigest()


def advance(previous, line):
    return hashlib.sha256((previous + '\n' + line).encode('utf-8', 'surrogatepass')).hexdigest()


def without_extensions(line):
    """Which extensions a student has is not ours to know. Old versions of the recorder
    still send the list; keep the event, so that the numbering holds, but not the list."""
    event = json.loads(line)
    return json.dumps({**event, 'list': []}, separators=(',', ':')) if event['k'] == 'exts' else line


def _no_constants(name):
    raise Invalid('number not allowed')


def _no_duplicates(pairs):
    out = dict(pairs)
    if len(out) != len(pairs):
        raise Invalid('duplicate field')
    return out


def loads(text):
    try:
        return json.loads(text, parse_constant=_no_constants, object_pairs_hook=_no_duplicates)
    except (ValueError, RecursionError) as error:
        raise Invalid('not valid JSON') from error


def check_event(line, seq):
    """Validate one event line and return it parsed."""
    if not isinstance(line, str) or len(line) > 4 * MAX_TEXT or '\n' in line or '\r' in line:
        raise Invalid('event %d is not a single line of text' % seq)
    event = loads(line)
    if not isinstance(event, dict):
        raise Invalid('event %d is not an object' % seq)
    fields = KINDS.get(event.get('k')) if isinstance(event.get('k'), str) else None
    if fields is None:
        raise Invalid('event %d has an unknown kind' % seq)
    if set(event) != {'q', 't', 'k'} | set(fields):
        raise Invalid('event %d has unexpected or missing fields' % seq)
    if type(event['q']) is not int or event['q'] != seq:
        raise Invalid('event %d is out of order' % seq)
    if not _int(0, 2 ** 53)(event['t']):
        raise Invalid('event %d has a bad time' % seq)
    for name, check in fields.items():
        if not check(event[name]):
            raise Invalid('event %d has a bad value for %s' % (seq, name))
    return event
