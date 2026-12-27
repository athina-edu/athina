"""Database-facing helpers shared by the recorder's API, pages and purge."""
import glob
import hashlib
import json
import logging
import os
import re
import zlib

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Max
from django.utils import timezone

from athina_web.assignments.models import AssignmentRepo

from . import analysis
from .models import (AIStatement, AnalysisCache, AppCode, AppKey, ConnectCode, Hold, PurgeRun,
                     PushReceipt, RecorderSettings, Session, UploadToken)

log = logging.getLogger('athina_web.recorder')

_MAX_COMPARE = 256 * 1024


def digest(secret):
    return hashlib.sha256(secret.encode('utf-8', 'surrogatepass')).hexdigest()


# --- reading recordings ----------------------------------------------------

def load_session(session):
    """(events, [(index of first event, received in ms)]) for one session."""
    events, chunks = [], []
    for chunk in session.chunks.all():
        chunks.append((len(events), int(chunk.received_at.timestamp() * 1000)))
        text = zlib.decompress(bytes(chunk.events)).decode('utf-8', 'surrogatepass')
        events.extend(json.loads(line) for line in text.split('\n'))
    return events, chunks


def sessions_for(assignment, student):
    return Session.objects.filter(assignment=assignment, student=student)


def starter_texts(assignment):
    """Files handed out with the assignment, so they are not reported as new."""
    root = os.path.join(settings.BASE_DIR, assignment.absolute_path)
    texts = []
    for folder in ('assignment', 'assignments', 'assignment-specs', 'starter'):
        for path in sorted(glob.glob(os.path.join(glob.escape(root), folder, '**', '*'),
                                     recursive=True))[:200]:
            try:
                if os.path.isfile(path) and os.path.getsize(path) <= _MAX_COMPARE:
                    with open(path, encoding='utf-8') as handle:
                        texts.append(handle.read())
            except (OSError, UnicodeDecodeError):
                continue
    return texts


def grading_user_ids(assignment):
    """{lower-case email: grading user id}; empty when that database is down."""
    from athina_web.assignments import views as core
    try:
        course_id, assignment_id = core._read_yaml_ids(assignment)
        conn = core.connect_to_db()
        try:
            cursor = conn.cursor()
            cursor.execute('SELECT secondary_id, user_id FROM users '
                           'WHERE course_id = %s AND assignment_id = %s',
                           (course_id, assignment_id))
            return {(row[0] or '').lower(): int(row[1]) for row in cursor.fetchall()}
        finally:
            conn.close()
    except Exception:
        return {}


def submitted_files(assignment, user_id, names):
    """The student's files as Athina last pulled them, limited to ``names``.

    ``names`` come from an uploaded log, so they only ever *select* from the
    files found on disk; no path is built from them.
    """
    if user_id is None or not names:
        return None
    from athina_web.assignments import views as core
    _, assignment_id = core._read_yaml_ids(assignment)
    root = os.path.join(settings.BASE_DIR, assignment.absolute_path,
                        'repodata%s' % assignment_id, 'u%d' % user_id)
    if not os.path.isdir(root):
        return None
    wanted, found = set(names), {}
    for folder, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if not d.startswith('.')
                   and not os.path.islink(os.path.join(folder, d))]
        for filename in files:
            path = os.path.join(folder, filename)
            name = os.path.relpath(path, root).replace(os.sep, '/')
            if name not in wanted or os.path.islink(path):
                continue
            try:
                if os.path.getsize(path) <= _MAX_COMPARE:
                    with open(path, encoding='utf-8') as handle:
                        found[name] = handle.read()
            except (OSError, UnicodeDecodeError):
                continue
    return found


def analyse_student(assignment, student, starter=None, user_id=None):
    """Analysis for one student, reusing the cached result while nothing changed."""
    sessions = sessions_for(assignment, student)
    newest = sessions.aggregate(chunk=Max('chunks__pk'))['chunk'] or 0
    if not newest:
        return analysis.analyse([])
    starter = starter_texts(assignment) if starter is None else starter

    def key_for(files):
        content = json.dumps([sorted((files or {}).items()), starter])
        return '%s:%s:%s' % (analysis.VERSION, newest, digest(content))

    cached = AnalysisCache.objects.filter(assignment=assignment, student=student).first()
    if cached is not None and cached.key == key_for(
            submitted_files(assignment, user_id, cached.data.get('names'))):
        return cached.data
    loaded = []
    for session in sessions:
        events, chunks = load_session(session)
        loaded.append({'uuid': str(session.uuid), 'events': events, 'chunks': chunks})
    # An offline session can arrive after a later one, so upload order is not
    # the order the work was done in.
    loaded.sort(key=lambda item: item['events'][0]['t'])
    names = sorted({e['f'] for s in loaded for e in s['events'] if 'f' in e})
    submitted = submitted_files(assignment, user_id, names)
    data = _printable(analysis.analyse(loaded, starter=starter, submitted=submitted))
    data['names'] = names
    AnalysisCache.objects.update_or_create(assignment=assignment, student=student,
                                           defaults={'key': key_for(submitted), 'data': data})
    return data


def _printable(value):
    if isinstance(value, str):
        return value.encode('utf-8', 'replace').decode('utf-8').replace('\x00', '\ufffd')
    if isinstance(value, list):
        return [_printable(item) for item in value]
    if isinstance(value, dict):
        return {_printable(k): _printable(v) for k, v in value.items()}
    return value


# --- pushes ----------------------------------------------------------------

def record_push(repository_url, commit=''):
    """Note when a push reached Athina. Never lets a failure affect grading."""
    try:
        commit = commit if re.fullmatch(r'[0-9a-f]{7,64}', str(commit or '')) else ''
        for repo in AssignmentRepo.objects.filter(repository_url=repository_url,
                                                  assignment__recorder__enabled=True):
            PushReceipt.objects.create(assignment=repo.assignment, student=repo.student,
                                       commit=commit)
    except Exception:
        log.exception('Could not record a push time')


# --- retention -------------------------------------------------------------

def delete_logs(assignment, student):
    """Delete one student's recording. Refuses while there is a hold."""
    with transaction.atomic():
        if Hold.objects.select_for_update().filter(assignment=assignment,
                                                   student=student).exists():
            return False
        for model in (Session, AIStatement, PushReceipt, AnalysisCache, ConnectCode):
            model.objects.filter(assignment=assignment, student=student).delete()
    return True


def purge(today=None):
    """Delete every recording whose retention period is over and has no hold."""
    from athina_web.assignments.models import Student
    today = today or timezone.localdate()
    deleted = 0
    for config in RecorderSettings.objects.select_related('assignment'):
        if config.delete_on > today:
            continue
        students = set()
        for model in (Session, AIStatement, PushReceipt):
            students.update(model.objects.filter(assignment=config.assignment)
                            .values_list('student_id', flat=True))
        for student in Student.objects.filter(pk__in=students):
            deleted += delete_logs(config.assignment, student)
    ConnectCode.objects.filter(expires_at__lt=timezone.now()).delete()
    for model in (UploadToken, AppCode, AppKey):
        model.objects.filter(expires_at__lt=timezone.now()).delete()
    if deleted:
        log.info('Retention purge removed %d recordings', deleted)
    return deleted


def purge_if_due():
    """Run the purge at most once a day; called from the daemon's regular poll."""
    try:
        today = timezone.localdate()
        if PurgeRun.objects.filter(pk=1, last_run__gte=today).exists():
            return
        try:
            with transaction.atomic():
                row, created = PurgeRun.objects.get_or_create(pk=1, defaults={'last_run': today})
        except IntegrityError:
            return
        if not created and not PurgeRun.objects.filter(
                pk=1, last_run__lt=today).update(last_run=today):
            return  # another worker got there first
        purge(today)
        from athina_web.exams.services import purge as purge_exams
        purge_exams(today)
        from athina_web.assignments.archive import purge as purge_courses
        purge_courses(today)  # last: it waits for what the other two still keep
    except Exception:
        log.exception('Retention purge failed')


def deletion_blockers(assignments=None, student=None):
    """What deleting these assignments, or this student, would destroy.

    Returns (holds, early): recordings on hold, and recordings that have not
    reached their deletion date yet.
    """
    holds = Hold.objects.all()
    sessions = Session.objects.all()
    if assignments is not None:
        holds = holds.filter(assignment__in=assignments)
        sessions = sessions.filter(assignment__in=assignments)
    if student is not None:
        holds = holds.filter(student=student)
        sessions = sessions.filter(student=student)
    today = timezone.localdate()
    early = 0
    pairs = sessions.order_by().values_list('assignment_id', 'student_id').distinct()
    dates = {c.assignment_id: c.delete_on for c in RecorderSettings.objects.all()}
    for assignment_id, _ in pairs:
        if assignment_id not in dates or dates[assignment_id] > today:
            early += 1
    return holds.count(), early


