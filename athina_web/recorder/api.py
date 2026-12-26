"""The endpoints VS Code talks to. Reachable from the whole internet.

Every one needs either a single-use sign-in code or an upload key. A key can
only add to its own student's log; nothing here ever returns recorded data.
"""
import functools
import hashlib
import hmac
import re
import uuid
import zlib
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from . import gate, protocol
from .models import (AIStatement, Chunk, ConnectCode, RecorderSettings, Session, UploadToken)
from .services import digest

RATE_LIMIT = 120  # requests per minute and key
SMALL_BODY = 4096


def _error(status, message, **extra):
    return JsonResponse({'error': message, **extra}, status=status)


def _endpoint(max_body):
    """POST only, bounded body, strict JSON object."""
    def decorate(view):
        @csrf_exempt  # no cookies are used here, so there is nothing to forge
        @functools.wraps(view)
        def wrapped(request):
            if request.method != 'POST':
                return _error(405, 'POST only')
            try:
                length = int(request.headers.get('Content-Length') or 0)
            except ValueError:
                return _error(400, 'bad length')
            if length <= 0 or length > max_body:
                return _error(413, 'body missing or too large')
            if request.headers.get('Content-Encoding', 'identity') != 'identity':
                return _error(415, 'compressed uploads are not accepted')
            return view(request)
        return wrapped
    return decorate


def _json(request):
    try:
        body = protocol.loads(request.body.decode('utf-8'))
    except UnicodeDecodeError as error:
        raise protocol.Invalid('not UTF-8') from error
    if not isinstance(body, dict):
        raise protocol.Invalid('not an object')
    return body


def _keyed(model, related, view):
    """Call ``view(request, key, body)`` for a request that carries a valid key."""
    @functools.wraps(view)
    def wrapped(request):
        header = request.headers.get('Authorization', '')
        if not header.startswith('Bearer ' + model.PREFIX) or len(header) > 200:
            return _error(401, 'not connected')
        now = timezone.now()
        with transaction.atomic():
            token = (model.objects.select_for_update(of=('self',))
                     .select_related(related)
                     .filter(token_hash=digest(header[7:]), revoked=False,
                             expires_at__gt=now).first())
            if token is None:
                return _error(401, 'not connected')
            if now - token.window_start >= timedelta(minutes=1):
                token.window_start, token.window_count = now, 0
            token.window_count += 1
            token.save(update_fields=['window_start', 'window_count'])
        if token.window_count > RATE_LIMIT:
            response = _error(429, 'too many requests')
            response['Retry-After'] = '60'
            return response
        try:
            return view(request, token, _json(request))
        except protocol.Invalid as error:
            return _error(422, str(error))
    return wrapped


def _authenticated(view):
    return _keyed(UploadToken, 'student',
                  functools.wraps(view)(lambda request, key, body: view(request, key.student, body)))


def _uuid(value):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}',
                                                      value):
        raise protocol.Invalid('bad identifier')
    return uuid.UUID(value)


def _recorder(student, value):
    """The recorder for an assignment in *this student's* course, or None."""
    return RecorderSettings.objects.select_related('assignment').filter(
        public_id=_uuid(value), assignment__course_id=student.course_id).first()


@_endpoint(SMALL_BODY)
def token(request):
    """Trade a single-use sign-in code plus the verifier for an upload key."""
    try:
        body = _json(request)
    except protocol.Invalid as error:
        return _error(422, str(error))
    code, verifier = body.get('code'), body.get('verifier')
    if not isinstance(code, str) or not isinstance(verifier, str) or len(verifier) < 32:
        return _error(422, 'code and verifier are required')
    with transaction.atomic():
        found = (ConnectCode.objects.select_for_update()
                 .filter(code_hash=digest(code), expires_at__gt=timezone.now()).first())
        if found is None:
            return _error(403, 'this code is wrong or has expired')
        student, assignment, challenge = found.student, found.assignment, found.challenge
        found.delete()  # single use, even when the verifier turns out to be wrong
        config = RecorderSettings.objects.filter(assignment=assignment).first()
        matches = hmac.compare_digest(
            hashlib.sha256(verifier.encode('utf-8', 'surrogatepass')).hexdigest(), challenge)
        if matches and config is not None and config.accepting:
            secret = UploadToken.new_secret()
            UploadToken.objects.create(student=student, token_hash=digest(secret),
                                       expires_at=config.uploads_end)
            return JsonResponse({'token': secret, 'course': student.course.name,
                                 'student': student.gitlab_username or student.username})
    return _error(403, 'this code is wrong or has expired')


@_endpoint(SMALL_BODY)
@_authenticated
def status(request, student, body):
    config = _recorder(student, body.get('assignment'))
    if config is None:
        return _error(403, 'not one of your assignments')
    statement = AIStatement.objects.filter(assignment=config.assignment, student=student).first()
    return JsonResponse({'recording': config.accepting, 'name': config.assignment.name,
                         'ai_policy': config.ai_policy,
                         'ai_statement': statement.choice if statement else None})


@_endpoint(SMALL_BODY)
@_authenticated
def ai_statement(request, student, body):
    config = _recorder(student, body.get('assignment'))
    if config is None or not config.accepting:
        return _error(403, 'not recording')
    if body.get('choice') not in dict(AIStatement.CHOICES):
        return _error(422, 'unknown choice')
    AIStatement.objects.update_or_create(assignment=config.assignment, student=student,
                                         defaults={'choice': body['choice']})
    return JsonResponse({'ok': True})


@_endpoint(protocol.MAX_BODY)
@_authenticated
def events(request, student, body):
    """Append events to a session's hash chain."""
    if set(body) != {'assignment', 'session', 'first', 'last', 'events'}:
        raise protocol.Invalid('unexpected or missing fields')
    config = _recorder(student, body['assignment'])
    if config is None or not config.accepting:
        return _error(403, 'not recording')
    session_id = _uuid(body['session'])
    first, lines = body['first'], body['events']
    if type(first) is not int or first < 0 or first > 2 ** 31 - 10000:
        raise protocol.Invalid('bad first')
    if not isinstance(lines, list) or not 0 < len(lines) <= protocol.MAX_EVENTS:
        raise protocol.Invalid('bad number of events')
    edited = False
    for index, line in enumerate(lines):
        event = protocol.check_event(line, first + index)
        if (first + index == 0) != (event['k'] == 'start'):
            raise protocol.Invalid('a session begins with exactly one start event')
        edited = edited or event['k'] == 'edit'

    packed = zlib.compress('\n'.join(map(protocol.without_extensions, lines)).encode('utf-8', 'surrogatepass'), 6)
    try:
        with transaction.atomic():
            # Lock the student so parallel uploads cannot slip past the quota.
            type(student).objects.select_for_update().get(pk=student.pk)
            mine = Session.objects.filter(student=student, assignment=config.assignment)
            first_work = edited and not mine.filter(edited=True).exists()
            session = mine.filter(uuid=session_id).first()
            if session is None:
                if Session.objects.filter(uuid=session_id).exists():
                    return _error(403, 'not your session')
                if mine.count() >= protocol.MAX_SESSIONS:
                    return _error(507, 'storage limit reached')
                session = Session(uuid=session_id, student=student, assignment=config.assignment,
                                  last_hash=protocol.genesis(session_id))
            if first != session.next_seq:
                return _error(409, 'out of step', next=session.next_seq, hash=session.last_hash)
            digest_now = session.last_hash
            for line in lines:
                digest_now = protocol.advance(digest_now, line)
            if digest_now != body['last']:
                return _error(409, 'the log does not continue the recorded one',
                              next=session.next_seq, hash=session.last_hash)
            size = sum(len(line.encode('utf-8', 'surrogatepass')) for line in lines)
            used = sum(mine.values_list('bytes_stored', flat=True))
            if used + size > protocol.MAX_STUDENT_BYTES:
                return _error(507, 'storage limit reached')
            session.next_seq += len(lines)
            session.last_hash = digest_now
            session.bytes_stored += size
            session.edited = session.edited or edited
            session.save()
            Chunk.objects.create(session=session, first_seq=first, count=len(lines),
                                 events=packed)
    except IntegrityError:
        return _error(409, 'out of step')
    if first_work and config.required:
        gate.sync(config)  # a grade may be waiting for this
    return JsonResponse({'next': session.next_seq, 'hash': session.last_hash})
