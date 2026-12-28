"""Exam rules: who may start, what they get, scoring, finishing, retention."""
import hashlib
import io
import logging
import random
import re
import uuid
from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import Q
from django.template.loader import render_to_string
from django.utils import timezone

from . import faces, vault
from .models import (GRACE, AccessLog, Attempt, Bank, Consent, Event, Exam, Hold, Media, Question,
                     ReferencePhoto, release_picture)
from .switches import SWITCHES, resolve, severity_of

log = logging.getLogger('athina_web.exams')


class Refused(Exception):
    """A message that is safe and useful to show to the student."""

    def __init__(self, message, status=403):
        super().__init__(message)
        self.status = status


def record(attempt, kind, detail=None, duration_ms=None, at=None):
    return Event.objects.create(attempt=attempt, kind=kind, detail=detail or {},
                                duration_ms=duration_ms, at=at or timezone.now(),
                                severity=severity_of(kind, duration_ms))


# --- notice and consent ----------------------------------------------------

def notice(exam, switches):
    """(version, text) of what this student is told. The version covers the
    exact wording, so any change asks for consent again."""
    text = render_to_string('exams/notice.txt', {
        'exam': exam, 'lines': [SWITCHES[n].student_text for n, on in switches.items() if on],
        'captures': switches['camera'] or switches['screen_share'],
    }).strip()
    return hashlib.sha256(text.encode()).hexdigest(), text


def has_consent(exam, student, version):
    latest = Consent.objects.filter(exam=exam, student=student).first()
    return latest is not None and latest.version == version


# --- starting --------------------------------------------------------------

def window(exam, student):
    """(opens, closes) for this student."""
    override = exam.override_for(student)
    opens = (override and override.opens_at) or exam.opens_at
    closes = (override and override.closes_at) or exam.closes_at
    return opens, closes


def attempts_left(exam, student):
    override = exam.override_for(student)
    allowed = exam.attempts_allowed + (override.extra_attempts if override else 0)
    return allowed - exam.attempts.filter(student=student, submitted_at__isnull=False).count()


def open_attempt(exam, student, preview_by=None):
    """The unfinished attempt, if any, after closing one whose time is up."""
    who = {'student': student} if student else {'student': None, 'preview_by': preview_by}
    attempt = exam.attempts.filter(submitted_at__isnull=True, **who).first()
    if attempt and finish_if_due(attempt):
        return None
    return attempt


def switches_in_force(exam, student, attempt):
    """An attempt under way keeps the conditions the student agreed to."""
    return attempt.switches if attempt and attempt.started_at else exam.switches_for(student)


def relax_running(exam, student):
    """Apply a student's arrangements to their attempt under way, for example when
    the camera broke. Only turns things off: nothing new starts mid-exam."""
    attempt = open_attempt(exam, student)
    if attempt is None or not attempt.started_at:
        return []
    now = exam.switches_for(student)
    kept = resolve({name: on and now.get(name) for name, on in attempt.switches.items()})
    dropped = [name for name, on in attempt.switches.items() if on and not kept.get(name)]
    if dropped:
        attempt.switches = kept
        attempt.save(update_fields=['switches'])
        record(attempt, 'monitoring_reduced',
               {'reason': ', '.join(SWITCHES[n].label for n in dropped if n in SWITCHES)})
    return dropped


def check_may_start(exam, student):
    if student is None:
        return
    opens, closes = window(exam, student)
    now = timezone.now()
    if not exam.published or now < opens:
        raise Refused('This %s is not open yet.' % exam.kind)
    if now >= closes:
        raise Refused('This %s has closed.' % exam.kind)
    if attempts_left(exam, student) < 1:
        raise Refused('You have no attempts left.')


COPIED = ('kind', 'text', 'options', 'points', 'partial', 'image', 'image_alt')


def has_questions(exam):
    return (exam.questions.exists()
            or Question.objects.filter(bank__pools__exam=exam).exists())


def take_from_banks(exam):
    """Bring the exam's copies of its bank questions up to date. Once a student has
    started they stay as they are: later changes to a bank must not alter results.
    Call with the exam row locked."""
    if exam.has_started:
        return
    old = list(exam.questions.filter(pool__bank__isnull=False))
    copies = {(q.pool_id, q.source_id): q for q in old if q.source_id}
    pictures = {q.image for q in old}
    last = exam.own_questions.last()
    position, new, kept = last.position if last else 0, [], []
    for pool in exam.pools.filter(bank__isnull=False).select_related('bank'):
        for original in pool.bank.questions.all():
            position += 1
            copy = copies.get((pool.pk, original.pk))
            (kept if copy else new).append(copy := copy or Question(
                exam=exam, pool=pool, source=original))
            copy.position = position
            for name in COPIED:
                setattr(copy, name, getattr(original, name))
    exam.questions.filter(pool__bank__isnull=False).exclude(pk__in=[q.pk for q in kept]).delete()
    Question.objects.bulk_update(kept, ('position',) + COPIED, batch_size=200)
    Question.objects.bulk_create(new, batch_size=200)
    for name in pictures:
        release_picture(name)


def build_layout(exam):
    """Pick and order questions. Order comes from the system's random source."""
    rng = random.SystemRandom()
    questions = list(exam.questions.all())
    chosen = {q.pk for q in questions if q.pool_id is None}
    for pool in exam.pools.all():
        members = [q.pk for q in questions if q.pool_id == pool.pk]
        chosen.update(rng.sample(members, min(pool.draw, len(members))))
    picked = [q for q in questions if q.pk in chosen]
    if exam.shuffle_questions:
        rng.shuffle(picked)
    layout = []
    for question in picked:
        options = [o['id'] for o in question.options]
        if exam.shuffle_options and question.kind != 'truefalse':
            rng.shuffle(options)
        layout.append({'q': question.pk, 'o': options})
    return layout


def prepare(exam, student, preview_by, seb_ok):
    """Create or reopen the attempt and make this page the only one that counts."""
    with transaction.atomic():
        # Locking the exam row serialises two simultaneous starts.
        Exam.objects.select_for_update().get(pk=exam.pk)
        attempt = open_attempt(exam, student, preview_by)
        if attempt is None:
            check_may_start(exam, student)
            if not has_questions(exam):
                raise Refused('This %s has no questions yet.' % exam.kind)
            who = {'student': student} if student else {'student': None, 'preview_by': preview_by}
            last = exam.attempts.filter(**who).order_by('-number').first()
            attempt = Attempt(exam=exam, student=student, preview_by=preview_by,
                              number=last.number + 1 if last else 1)
        fresh = attempt.started_at is None
        if fresh:
            attempt.switches = exam.switches_for(student)
        elif attempt.last_seen and timezone.now() - attempt.last_seen < timedelta(seconds=25):
            # The previous page was alive moments ago. A quick reload also lands
            # here, so this is something to look at and no more than that.
            record(attempt, 'other_page')
        attempt.page_token = uuid.uuid4().hex
        attempt.seb_ok = seb_ok
        attempt.save()
        if not fresh:
            record(attempt, 'resumed')
    return attempt


def begin(attempt):
    """Start the clock, once. Raises when a required step was skipped."""
    if attempt.started_at is not None:
        return
    with transaction.atomic():
        # One at a time: the first student's start fixes the questions for everybody.
        exam = Exam.objects.select_for_update().get(pk=attempt.exam_id)
        attempt.refresh_from_db()
        if attempt.started_at is not None:
            return
        check_may_start(exam, attempt.student)
        if attempt.switches.get('id_snapshots') and not attempt.media.filter(
                kind='id_start').exists():
            raise Refused('A starting photo is needed first.')
        take_from_banks(exam)
        attempt.layout = build_layout(exam)
        attempt.started_at = attempt.last_seen = timezone.now()
        attempt.save(update_fields=['layout', 'started_at', 'last_seen'])
        record(attempt, 'started')


def paper(attempt):
    """What the browser gets. Questions and options are numbered by position:
    database ids could give away which option was typed in first."""
    questions = {q.pk: q for q in attempt.exam.questions.all()}
    answers = {a.question_id: a.chosen for a in attempt.answers.all()}
    result = []
    for entry in attempt.layout:
        question = questions.get(entry['q'])
        if question is None:
            continue
        texts = {o['id']: o['text'] for o in question.options}
        chosen = answers.get(question.pk, [])
        result.append({
            'n': attempt.layout.index(entry), 'kind': question.kind, 'text': question.text,
            'points': float(question.points), 'image': bool(question.image),
            'alt': question.image_alt, 'options': [texts.get(o, '') for o in entry['o']],
            'chosen': [i for i, o in enumerate(entry['o']) if o in chosen]})
    return result


# --- answering and finishing -----------------------------------------------

def save_answers(attempt, sent):
    """Store {question position: [option positions]}. Returns how many changed."""
    changed = 0
    existing = {a.question_id: a for a in attempt.answers.all()}
    kinds = dict(attempt.exam.questions.values_list('pk', 'kind'))
    parsed = []
    for number, positions in sent.items():
        if not re.fullmatch(r'\d{1,4}', str(number)) or int(number) >= len(attempt.layout):
            raise Refused('Unknown question.', 400)
        entry = attempt.layout[int(number)]
        if (not isinstance(positions, list) or len(positions) > len(entry['o'])
                or not all(type(p) is int and 0 <= p < len(entry['o']) for p in positions)
                or (len(positions) > 1 and kinds.get(entry['q']) != 'multiple')):
            raise Refused('Unknown answer.', 400)
        if entry['q'] in kinds:
            parsed.append((int(number), entry['q'], sorted({entry['o'][p] for p in positions})))
    now = timezone.now()
    for number, question_id, chosen in parsed:
        answer = existing.get(question_id)
        if (answer.chosen if answer else []) == chosen:
            continue
        attempt.answers.update_or_create(question_id=question_id,
                                         defaults={'chosen': chosen, 'saved_at': now})
        record(attempt, 'answer', {'question': number + 1})
        changed += 1
        _note_absence(attempt, number + 1, now)
    return changed


def _note_absence(attempt, number, now):
    """Flag an answer given within 15 s of a real absence from the page."""
    away = attempt.events.filter(kind='focus_lost', duration_ms__gte=4000).last()
    if away is None:
        return
    back = away.at + timedelta(milliseconds=away.duration_ms)
    if timedelta(0) <= now - back <= timedelta(seconds=15) and not attempt.events.filter(
            kind='answer_after_absence', at__gte=back).exists():
        record(attempt, 'answer_after_absence',
               {'question': number, 'away_seconds': round(away.duration_ms / 1000)})


def finish(attempt, kind='submitted', at=None):
    # The filter makes a double submit harmless.
    if Attempt.objects.filter(pk=attempt.pk, submitted_at__isnull=True).update(
            submitted_at=at or timezone.now()):
        record(attempt, kind, at=at)
    attempt.refresh_from_db()


def finish_if_due(attempt):
    """There is no background job: a due attempt closes when anyone looks at it."""
    if attempt.running and timezone.now() > attempt.deadline + GRACE:
        finish(attempt, 'auto_submitted', at=attempt.deadline)
    return attempt.submitted_at is not None


# --- scoring ---------------------------------------------------------------

def auto_points(question, chosen):
    right, chosen = question.correct_ids, set(chosen)
    if question.kind == 'multiple' and question.partial and right:
        share = max(0, len(chosen & right) - len(chosen - right)) / Decimal(len(right))
        return (question.points * share).quantize(Decimal('0.01'))
    return question.points if chosen and chosen == right else Decimal(0)


def grade(attempt, questions=None):
    """Scored on demand, so a corrected answer key applies everywhere at once."""
    questions = questions or {q.pk: q for q in attempt.exam.questions.all()}
    answers = {a.question_id: a for a in attempt.answers.all()}
    rows, total, possible = [], Decimal(0), Decimal(0)
    for number, entry in enumerate(attempt.layout, 1):
        question = questions.get(entry['q'])
        if question is None:
            continue
        answer = answers.get(question.pk)
        chosen = answer.chosen if answer else []
        automatic = auto_points(question, chosen)
        manual = answer.manual_points if answer else None
        points = automatic if manual is None else manual
        if not question.voided:
            total += points
            possible += question.points
        texts = {o['id']: o for o in question.options}
        rows.append({'number': number, 'question': question, 'answer': answer, 'auto': automatic,
                     'points': points, 'manual': manual is not None,
                     'options': [{'text': texts[o]['text'], 'correct': texts[o]['correct'],
                                  'chosen': o in chosen} for o in entry['o'] if o in texts]})
    return {'rows': rows, 'total': total, 'possible': possible,
            'percent': round(100 * total / possible, 1) if possible else None}


def best_attempt(attempts, questions):
    """(attempt, grade) that counts: the highest finished one."""
    graded = [(a, grade(a, questions)) for a in attempts if a.submitted_at]
    return max(graded, key=lambda pair: pair[1]['percent'] or 0) if graded else (None, None)


# --- photos and clips ------------------------------------------------------

MAX_CLIP = 12 * 1024 * 1024
MAX_PICTURE = 4 * 1024 * 1024
MAX_ATTEMPT_BYTES = 500 * 1024 * 1024
MAX_ATTEMPT_FILES = 300


def clean_picture(data, limit=1600):
    """Decode and re-encode as JPEG: drops location data and anything that only
    pretends to be a picture."""
    from PIL import Image, ImageOps
    try:
        with Image.open(io.BytesIO(data), formats=('JPEG', 'PNG', 'WEBP')) as image:
            if image.width * image.height > 40_000_000:
                raise Refused('This picture is too large.', 400)
            image = ImageOps.exif_transpose(image).convert('RGB')
            image.thumbnail((limit, limit))
            buffer = io.BytesIO()
            image.save(buffer, 'JPEG', quality=85)
            return buffer.getvalue()
    except Refused:
        raise
    except Exception as error:  # Pillow raises many types for damaged files
        raise Refused('This file is not a usable picture (JPEG, PNG or WebP).', 400) from error


def _clip_type(data):
    if data[:4] == b'\x1a\x45\xdf\xa3':
        return 'video/webm'
    if data[4:8] == b'ftyp':
        return 'video/mp4'
    raise Refused('Not a video.', 400)


def store_media(attempt, uid, kind, data, event_uid=None):
    existing = attempt.media.filter(uid=uid).first()
    if existing:
        return existing  # a retry after a lost reply
    needs = {'camera_clip': 'camera', 'screen_clip': 'screen_share',
             'screen_snap': 'screen_share'}.get(kind, 'id_snapshots')
    if not attempt.switches.get(needs):
        raise Refused('This exam does not collect that.', 400)
    clip = kind.endswith('_clip')
    if len(data) > (MAX_CLIP if clip else MAX_PICTURE):
        raise Refused('File too large.', 413)
    if (attempt.media_bytes + len(data) > MAX_ATTEMPT_BYTES
            or attempt.media.count() >= MAX_ATTEMPT_FILES):
        raise Refused('Storage limit for this attempt reached.', 413)
    mime = _clip_type(data) if clip else 'image/jpeg'
    data = data if clip else clean_picture(data)
    media = Media.objects.create(attempt=attempt, uid=uid, kind=kind, event_uid=event_uid,
                                 file=vault.store(data), mime=mime, size=len(data))
    attempt.media_bytes += len(data)
    attempt.save(update_fields=['media_bytes'])
    if kind.startswith('id_'):
        _check_snapshot(attempt, media, data)
    return media


def _check_snapshot(attempt, media, data):
    """Optional software checks. A failure here must never stop an exam."""
    result = {}
    try:
        if attempt.switches.get('check_snapshots') and faces.available():
            result = faces.inspect(data)
            if result['problem']:
                record(attempt, 'snapshot_problem', {'reason': result['problem'],
                                                     'media': str(media.uid)})
        reference = (ReferencePhoto.objects.filter(student=attempt.student).first()
                     if attempt.student else None)
        if attempt.switches.get('face_match') and reference and faces.available(matching=True):
            result['match'] = faces.compare(vault.load(reference.file), data)
            if result['match'] is not None and result['match'] < faces.SAME_PERSON:
                record(attempt, 'face_mismatch', {'score': result['match'],
                                                  'media': str(media.uid)})
    except Exception:
        log.exception('Snapshot check failed for attempt %s', attempt.pk)
        result['error'] = True
    if result:
        media.analysis = result
        media.save(update_fields=['analysis'])


# --- copying ---------------------------------------------------------------

def add_to_bank(bank, questions, move=False):
    """Append questions to a bank, as copies unless they are to move there."""
    last = bank.questions.last()
    position = last.position if last else 0
    for question in questions:
        position += 1
        item = question if move else Question(**{n: getattr(question, n) for n in COPIED})
        item.exam = item.pool = item.source = None
        item.bank, item.position, item.voided = bank, position, False
        item.save()


def copy_banks(course, new):
    """Copy a course's question banks. Returns {old bank id: new bank}."""
    copies = {}
    for bank in course.question_banks.all():
        copies[bank.pk] = Bank.objects.create(course=new, name=bank.name)
        add_to_bank(copies[bank.pk], bank.questions.all())
    return copies


def copy_exam(exam, banks=None, **changes):
    """A draft with the same questions, without students or attempts. ``banks``: what
    copy_banks returned, when the copy goes to another course."""
    with transaction.atomic():
        pools = {p.pk: p for p in exam.pools.all()}
        questions = list(exam.own_questions)  # the rest is taken from the banks again
        copy = Exam.objects.get(pk=exam.pk)
        copy.pk, copy.public_id = None, Exam._meta.get_field('public_id').default()
        copy.published = copy.results_released = False
        copy.created_at = timezone.now()
        for name, value in changes.items():
            setattr(copy, name, value)
        copy.save()
        for pool in pools.values():
            pool.pk, pool.exam = None, copy
            if banks is not None and pool.bank_id:
                pool.bank = banks[pool.bank_id]
            pool.save()
        for question in questions:
            question.pool = pools.get(question.pool_id)
            question.pk, question.exam, question.source = None, copy, None
            if question.image:
                question.image = vault.store(vault.load(question.image))
            question.save()
    return copy


# --- access, retention -----------------------------------------------------

def log_access(user, attempt, action):
    """One line per person, action and hour is enough to know who looked."""
    recent = timezone.now() - timedelta(hours=1)
    if not AccessLog.objects.filter(exam=attempt.exam, student=attempt.student, user=user,
                                    action=action, at__gte=recent).exists():
        AccessLog.objects.create(exam=attempt.exam, student=attempt.student, user=user,
                                 action=action)


def delete_attempt(attempt):
    """Delete one attempt with its files. Refuses while there is a hold."""
    with transaction.atomic():
        if Hold.objects.select_for_update().filter(attempt=attempt).exists():
            return False
        attempt.delete()
    return True


def purge(today=None):
    """Delete everything whose retention period is over and that has no hold."""
    today = today or timezone.localdate()
    removed = 0
    for exam in Exam.objects.all():
        free = exam.attempts.filter(hold__isnull=True)
        if exam.delete_on <= today:
            for attempt in free:
                removed += delete_attempt(attempt)
            held = exam.attempts.values_list('student_id', flat=True)
            Consent.objects.filter(exam=exam).exclude(student__in=held).delete()
            AccessLog.objects.filter(exam=exam).exclude(student__in=held).delete()
        elif exam.media_delete_on <= today:
            for media in Media.objects.filter(attempt__in=free):
                media.delete()
    # A reference photo goes when every exam in its course is past its date.
    for photo in ReferencePhoto.objects.select_related('student__course'):
        exams = list(photo.student.course.exams.all())
        if (exams and all(e.media_delete_on <= today for e in exams)
                and not Hold.objects.filter(attempt__student=photo.student).exists()):
            photo.delete()
    if removed:
        log.info('Retention purge removed %d exam attempts', removed)
    return removed


def deletion_blockers(course=None, student=None, exam=None):
    """(on hold, not yet due): student attempts a deletion would destroy."""
    attempts = Attempt.objects.filter(student__isnull=False)
    if exam is not None:
        attempts = attempts.filter(exam=exam)
    elif student is not None:
        attempts = attempts.filter(student=student)
    elif course is not None:
        attempts = attempts.filter(Q(exam__course=course) | Q(student__course=course))
    else:
        return 0, 0
    today = timezone.localdate()
    early = sum(1 for a in attempts.select_related('exam') if a.exam.delete_on > today)
    return attempts.filter(hold__isnull=False).count(), early


def policy_problems(exam):
    """Things the instructor should know before opening the exam."""
    on = exam.switches_for()
    problems = []
    if not has_questions(exam):
        problems.append('There are no questions yet.')
    for pool in exam.pools.select_related('bank'):
        points = list(pool.members.values_list('points', flat=True))
        if len(points) < pool.draw:
            problems.append('“%s” has %d questions, fewer than the %d each student should get.'
                            % (pool.name, len(points), pool.draw))
        elif len(points) > pool.draw and len(set(points)) > 1:
            problems.append('The questions in “%s” are not all worth the same, so students can get '
                            'papers with different totals.' % pool.name)
    if (on['gaze'] or on['liveness']) and not faces.browser_available():
        problems.append('Eye movement and liveness need files that are not installed. '
                        'Run: python manage.py exams_fetch_models')
    if on['phone'] and not faces.phone_available():
        problems.append('Finding phones needs a file that is not installed. '
                        'Run: python manage.py exams_fetch_models')
    if (on['check_snapshots'] or on['face_match']) and not faces.available(on['face_match']):
        problems.append('Snapshot checks need OpenCV and its models. '
                        'Run: pip install "athina[faces]" and python manage.py exams_fetch_models')
    if on['face_match']:
        missing = exam.course.students.filter(exam_reference__isnull=True).count()
        if missing:
            problems.append('%d students have no reference photo, so nothing is compared for them.'
                            % missing)
    if on['seb'] and not exam.seb_config_key:
        problems.append('Safe Exam Browser is required but no Config Key is set, so nobody can start.')
    return problems
