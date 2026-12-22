"""What students reach. Everything here is under /exams/take/."""
import hashlib
import hmac
import json
import uuid
from datetime import timedelta

from django.http import Http404, HttpResponse, JsonResponse
from django.middleware.csrf import get_token
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from athina_web.assignments.views import _user_can_access_course

from . import services, signin, vault
from .models import Consent, Event, Exam, Media, Trace
from .security import exam_page, standalone_page
from .services import Refused
from .switches import CLIENT_KINDS, DIRECTIONS, severity_of

PING_SECONDS = 15
GAP = timedelta(seconds=90)  # hidden tabs may only wake up once a minute
AFTER_SUBMIT = timedelta(seconds=90)  # the last clips are still uploading then
MAX_EVENTS = 5000
MAX_TRACES = 2500
SEB_OK = 'exam_seb'


class Visitor:
    """Who is taking the exam: a roster student, or staff trying it out."""

    def __init__(self, request, exam):
        self.preview = (request.GET.get('preview') == '1' and request.user.is_authenticated
                        and _user_can_access_course(request.user, exam.course))
        self.student = None if self.preview else signin.current_student(request, exam)
        self.user = request.user if self.preview else None

    def __bool__(self):
        return self.preview or self.student is not None

    def attempts(self, exam):
        return (exam.attempts.filter(student=None, preview_by=self.user) if self.preview
                else exam.attempts.filter(student=self.student))


def _exam(public_id):
    return get_object_or_404(Exam.objects.select_related('course'), public_id=public_id)


def _seb_match(exam, url, sent):
    expected = hashlib.sha256((url + exam.seb_config_key.lower()).encode()).hexdigest()
    return bool(exam.seb_config_key) and hmac.compare_digest(expected.encode(),
                                                             sent.lower().encode())


def _seb_ok(request, exam):
    """Safe Exam Browser proves itself with a hash of the address and its key."""
    if request.session.get(SEB_OK, {}).get(str(exam.pk)) == exam.seb_config_key != '':
        return True
    sent = request.headers.get('X-SafeExamBrowser-ConfigKeyHash', '')
    return bool(sent) and _seb_match(exam, request.build_absolute_uri(), sent)


@standalone_page
def sign_in(request, public_id):
    exam = _exam(public_id)
    if not exam.published:
        raise Http404
    return signin.start(request, exam)


@exam_page
@require_GET
def take(request, public_id):
    exam = _exam(public_id)
    visitor = Visitor(request, exam)
    if not visitor:
        if not exam.published:
            raise Http404
        return redirect('exams:sign_in', public_id=exam.public_id)
    policy_switches = exam.switches_for(visitor.student)
    attempt = services.open_attempt(exam, visitor.student, visitor.user)
    # An attempt under way keeps the conditions the student agreed to.
    switches = attempt.switches if attempt and attempt.started_at else policy_switches
    version, text = services.notice(exam, switches)
    blocked = ''
    if attempt is None:
        try:
            services.check_may_start(exam, visitor.student)
        except Refused as refusal:
            blocked = str(refusal)
    opens, closes = services.window(exam, visitor.student)
    override = exam.override_for(visitor.student)
    done = [a for a in visitor.attempts(exam) if a.submitted_at]
    suffix = '?preview=1' if visitor.preview else ''
    base = reverse('exams:take', args=[exam.public_id])
    return render(request, 'exams/take.html', {
        'exam': exam, 'visitor': visitor, 'notice': text, 'blocked': blocked, 'done': done,
        'opens': opens, 'closes': closes, 'suffix': suffix,
        'minutes': exam.duration_minutes + (override.extra_minutes if override else 0),
        'declined': (not visitor.preview and Consent.objects.filter(
            exam=exam, student=visitor.student).values_list('accepted', flat=True).first() is False),
        'config': {
            'csrf': get_token(request), 'api': base + 'api/', 'suffix': suffix, 'base': base,
            'version': version, 'switches': switches, 'checks': exam.random_checks,
            'consented': visitor.preview or services.has_consent(exam, visitor.student, version),
            'running': bool(attempt and attempt.started_at), 'ping': PING_SECONDS,
            'seb': switches['seb'] and not _seb_ok(request, exam)}})


@exam_page
@require_GET
def results(request, public_id):
    exam = _exam(public_id)
    visitor = Visitor(request, exam)
    if not visitor or not (exam.results_released or visitor.preview):
        raise Http404
    questions = {q.pk: q for q in exam.questions.all()}
    attempts = [(a, services.grade(a, questions)) for a in visitor.attempts(exam)
                if a.submitted_at]
    return render(request, 'exams/results.html', {
        'exam': exam, 'attempts': attempts, 'suffix': '?preview=1' if visitor.preview else ''})


@require_GET
def question_image(request, public_id, number):
    exam = _exam(public_id)
    visitor = Visitor(request, exam)
    attempt = visitor and visitor.attempts(exam).filter(
        started_at__isnull=False, submitted_at__isnull=True).first()
    if not attempt or number >= len(attempt.layout):
        raise Http404
    question = get_object_or_404(exam.questions.exclude(image=''), pk=attempt.layout[number]['q'])
    return picture(question.image)


def picture(name, mime='image/jpeg'):
    try:
        data = vault.load(name)
    except FileNotFoundError:
        raise Http404 from None
    response = HttpResponse(data, content_type=mime)
    response['Cache-Control'] = 'private, no-store'
    response['X-Content-Type-Options'] = 'nosniff'
    response['Content-Security-Policy'] = "default-src 'none'; sandbox"
    return response


# --- calls made by the exam page -------------------------------------------

def _call(view):
    """Common checks for page calls; turns a refusal into a JSON message."""
    def wrapped(request, public_id):
        exam = _exam(public_id)
        visitor = Visitor(request, exam)
        if not visitor:
            return JsonResponse({'error': 'Your sign-in has expired. Open the exam link again; '
                                          'your saved answers are kept.', 'signin': True}, status=401)
        try:
            return JsonResponse(view(request, exam, visitor))
        except Refused as refusal:
            return JsonResponse({'error': str(refusal)}, status=refusal.status)
    return require_POST(wrapped)


def _body(request):
    try:
        body = json.loads(request.body)
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise Refused('Bad request.', 400)
    return body


def _attempt(request, exam, visitor, late=False):
    """The attempt this page belongs to. ``late``: also just after submitting."""
    token = request.headers.get('X-Exam-Page', '')
    attempt = visitor.attempts(exam).filter(page_token=token).first() if token else None
    if attempt is None:
        raise Refused('This exam is now open in another window. Continue there, or reload this '
                      'page to continue here.', 409)
    services.finish_if_due(attempt)
    if attempt.submitted_at and not (late and timezone.now() - attempt.submitted_at < AFTER_SUBMIT):
        raise Refused('This attempt is finished.', 410)
    return attempt


def _touch(attempt):
    now = timezone.now()
    if attempt.running and attempt.last_seen and now - attempt.last_seen > GAP:
        services.record(attempt, 'connection_gap', at=attempt.last_seen,
                        duration_ms=int((now - attempt.last_seen).total_seconds() * 1000))
    attempt.last_seen = now
    attempt.save(update_fields=['last_seen'])


def _state(attempt):
    left = (attempt.deadline - timezone.now()).total_seconds() if attempt.started_at else None
    return {'remaining_ms': None if left is None else max(0, int(left * 1000)),
            'finished': attempt.submitted_at is not None}


@_call
def seb(request, exam, visitor):
    """For Safe Exam Browser versions that offer the hash to scripts only."""
    body = _body(request)
    url, sent = str(body.get('url', '')), str(body.get('hash', ''))
    page = request.build_absolute_uri(reverse('exams:take', args=[exam.public_id]))
    if url.split('?')[0] != page or not _seb_match(exam, url, sent):
        raise Refused('This is not Safe Exam Browser with the settings for this exam.')
    request.session[SEB_OK] = {**request.session.get(SEB_OK, {}), str(exam.pk): exam.seb_config_key}
    return {'ok': True}


@_call
def consent(request, exam, visitor):
    body = _body(request)
    switches = exam.switches_for(visitor.student)
    version, text = services.notice(exam, switches)
    if body.get('version') != version:
        raise Refused('The conditions have changed. Reload the page to read them.', 409)
    if type(body.get('accepted')) is not bool:
        raise Refused('Bad request.', 400)
    if visitor.student:
        Consent.objects.create(exam=exam, student=visitor.student, version=version, text=text,
                               accepted=body['accepted'])
    return {'ok': True}


@_call
def prepare(request, exam, visitor):
    """Before the clock starts: claims the attempt so checks can be uploaded."""
    current = services.open_attempt(exam, visitor.student, visitor.user)
    switches = (current.switches if current and current.started_at
                else exam.switches_for(visitor.student))
    version, _ = services.notice(exam, switches)
    if visitor.student and not services.has_consent(exam, visitor.student, version):
        raise Refused('Read and accept the conditions first.')
    seb_ok = _seb_ok(request, exam)
    if switches['seb'] and not seb_ok:
        raise Refused('Open this exam in Safe Exam Browser.')
    if seb_ok:
        request.session[SEB_OK] = {**request.session.get(SEB_OK, {}),
                                   str(exam.pk): exam.seb_config_key}
    attempt = services.prepare(exam, visitor.student, visitor.user, seb_ok)
    return {'page': attempt.page_token, 'number': attempt.number, 'switches': attempt.switches, **_state(attempt)}


@_call
def begin(request, exam, visitor):
    attempt = _attempt(request, exam, visitor)
    services.begin(attempt)
    return {'questions': services.paper(attempt), **_state(attempt)}


@_call
def save(request, exam, visitor):
    answers = _body(request).get('answers')
    if not isinstance(answers, dict) or len(answers) > 1000:
        raise Refused('Bad request.', 400)
    try:
        attempt = _attempt(request, exam, visitor)
    except Refused as refusal:
        if refusal.status == 410:
            _keep_late(request, exam, visitor, answers)
        raise
    if attempt.started_at is None:
        raise Refused('Not started.', 400)
    services.save_answers(attempt, answers)
    _touch(attempt)
    return _state(attempt)


def _keep_late(request, exam, visitor, answers):
    """Answers that arrive too late do not count, but the instructor sees that
    they came: the connection may have been down when time ran out."""
    attempt = visitor.attempts(exam).filter(page_token=request.headers.get('X-Exam-Page')).first()
    if attempt.events.filter(kind='late_answers').count() >= 3:
        return
    listed = {}
    for number, positions in list(answers.items())[:200]:
        if (str(number).isdigit() and int(number) < len(attempt.layout)
                and isinstance(positions, list)):
            letters = [chr(65 + p) for p in positions[:26] if type(p) is int and 0 <= p < 26]
            listed[str(int(number) + 1)] = ', '.join(letters)
    if listed:
        services.record(attempt, 'late_answers', {'answers': listed})


def _uuid(value):
    try:
        return uuid.UUID(str(value))
    except ValueError:
        raise Refused('Bad request.', 400) from None


def _detail(raw):
    """Keep only known, short fields: this text is shown to the instructor."""
    raw = raw if isinstance(raw, dict) else {}
    detail = {}
    if raw.get('direction') in DIRECTIONS:
        detail['direction'] = raw['direction']
    for name in ('count', 'question'):
        if type(raw.get(name)) is int and 0 <= raw[name] < 100000:
            detail[name] = raw[name]
    for name in ('reason', 'key', 'prompt'):
        if isinstance(raw.get(name), str):
            detail[name] = ''.join(c for c in raw[name] if c.isprintable())[:80]
    return detail


def _number(value, top):
    return int(min(max(value, 0), top)) if type(value) in (int, float) and value == value else None


@_call
def events(request, exam, visitor):
    """Heartbeat plus whatever happened since the last one."""
    body = _body(request)
    attempt = _attempt(request, exam, visitor, late=True)
    sent, trace = body.get('events', []), body.get('trace', [])
    if not isinstance(sent, list) or len(sent) > 200 or not isinstance(trace, list):
        raise Refused('Bad request.', 400)
    now, room = timezone.now(), MAX_EVENTS - attempt.events.count()
    for item in sent:
        if not isinstance(item, dict) or item.get('kind') not in CLIENT_KINDS:
            raise Refused('Bad request.', 400)
        needs = CLIENT_KINDS[item['kind']].switch
        if needs and not attempt.switches.get(needs):
            continue
        uid = _uuid(item.get('uid'))
        duration = _number(item.get('duration_ms'), 24 * 3600 * 1000)
        severity = severity_of(item['kind'], duration)
        existing = attempt.events.filter(uid=uid).first()
        if existing:  # the same event again, now with how long it lasted
            if existing.kind == item['kind'] and (duration or 0) > (existing.duration_ms or 0):
                existing.duration_ms, existing.severity = duration, severity
                existing.save(update_fields=['duration_ms', 'severity'])
            continue
        if room <= 0:
            continue
        room -= 1
        age = _number(item.get('age'), 24 * 3600 * 1000) or 0
        Event.objects.create(
            attempt=attempt, uid=uid, kind=item['kind'], severity=severity, duration_ms=duration,
            detail=_detail(item.get('detail')),
            at=max(attempt.created_at, now - timedelta(milliseconds=age)))
    points = [[_number(v, 1e6) for v in p] for p in trace[:400]
              if isinstance(p, list) and len(p) == 4]
    if points and attempt.switches.get('log_mouse') and attempt.traces.count() < MAX_TRACES:
        Trace.objects.create(attempt=attempt, points=[p for p in points if None not in p])
    _touch(attempt)
    return _state(attempt)


@_call
def media(request, exam, visitor):
    attempt = _attempt(request, exam, visitor, late=True)
    kind, upload = request.POST.get('kind'), request.FILES.get('file')
    if kind not in dict(Media.KINDS) or upload is None or upload.size > services.MAX_CLIP:
        raise Refused('Bad request.', 400)
    if kind == 'id_start' and attempt.started_at and attempt.media.filter(kind='id_start').exists():
        kind = 'id_random'  # taken when the page was opened again
    event = request.POST.get('event')
    services.store_media(attempt, _uuid(request.POST.get('uid')), kind, upload.read(),
                         _uuid(event) if event else None)
    return {'ok': True, **_state(attempt)}


@_call
def submit(request, exam, visitor):
    answers = _body(request).get('answers')
    attempt = _attempt(request, exam, visitor)
    if attempt.started_at is None or not isinstance(answers, dict):
        raise Refused('Not started.', 400)
    services.save_answers(attempt, answers)
    late = timezone.now() >= attempt.deadline
    services.finish(attempt, 'auto_submitted' if late else 'submitted')
    return _state(attempt)
