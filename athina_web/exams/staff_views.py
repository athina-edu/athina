"""Instructor and TA pages. TAs review and grade; settings, questions, holds and
deletion belong to whoever manages the course. Photos and clips are only for the
course's instructor and their TAs, not for other administrators."""
import csv
import io
import json
import logging
import math
import re
import zipfile
from collections import Counter
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from functools import wraps

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from athina_web.accounts.models import UserProfile
from athina_web.assignments.models import Course, Student
from athina_web.assignments.views import _user_can_access_course, _user_can_manage_students
from athina_web.recorder.forms import GitLabAppForm
from athina_web.recorder.models import GitLabApp
from athina_web.recorder.signin import gitlab_for

from . import faces, services, vault
from .forms import (ExamForm, ImportForm, OverrideForm, PoolForm, QuestionForm, SitePolicyForm)
from .models import (AccessLog, Answer, Consent, Event, Exam, Hold, Media, Override, Pool,
                     Question, ReferencePhoto, SitePolicy)
from .security import staff_page
from .services import Refused
from .student_views import picture
from .switches import INFO, SEVERITIES, SWITCHES

log = logging.getLogger('athina_web.exams')


# --- who may do what -------------------------------------------------------

def _can_see_media(user, course):
    profile = getattr(user, 'profile', None)
    return course.owner == user.id or bool(
        profile and profile.role == UserProfile.ROLE_TA
        and profile.managed_by.filter(id=course.owner).exists())


def _is_admin(user):
    profile = getattr(user, 'profile', None)
    return user.is_superuser or bool(profile and profile.role == UserProfile.ROLE_ADMIN)


def exam_view(manage=False, post=False):
    """Resolve the exam and check access. Everything else is a 404."""
    def decorate(view):
        @wraps(view)
        def wrapped(request, exam_id, *args, **kwargs):
            exam = get_object_or_404(Exam.objects.select_related('course'), pk=exam_id)
            allowed = _user_can_manage_students if manage else _user_can_access_course
            if not allowed(request.user, exam.course):
                raise Http404
            return view(request, exam, *args, **kwargs)
        return login_required(staff_page(require_POST(wrapped) if post else wrapped))
    return decorate


def _page(request, template, exam, **context):
    return render(request, 'exams/' + template, {
        'exam': exam, 'course': exam.course,
        'can_manage': _user_can_manage_students(request.user, exam.course),
        'can_see_media': _can_see_media(request.user, exam.course), **context})


def _attempt(exam, attempt_id):
    attempt = get_object_or_404(exam.attempts.select_related('student', 'preview_by'), pk=attempt_id)
    services.finish_if_due(attempt)
    return attempt


# --- creating and editing --------------------------------------------------

@login_required
@staff_page
def create(request, course_id):
    course = get_object_or_404(Course, pk=course_id)
    if not _user_can_manage_students(request.user, course):
        raise Http404
    start = (timezone.now() + timedelta(days=7)).replace(minute=0, second=0, microsecond=0)
    sibling = course.exams.order_by('-pk').first()
    exam = Exam(course=course, opens_at=start, closes_at=start + timedelta(hours=2))
    if sibling:
        exam.final_grades_on = sibling.final_grades_on
        exam.retention_months, exam.media_days = sibling.retention_months, sibling.media_days
    return _edit(request, exam)


@exam_view(manage=True)
def edit(request, exam):
    return _edit(request, exam)


def _edit(request, exam):
    new = exam.pk is None
    form = ExamForm(request.POST or None, instance=exam, policy=SitePolicy.current())
    if request.method == 'POST' and form.is_valid():
        exam = form.save()
        messages.success(request, 'Saved.')
        return redirect('exams:questions' if new else 'exams:detail', exam_id=exam.pk)
    return render(request, 'exams/edit.html', {'form': form, 'exam': exam, 'course': exam.course,
                                               'new': new, 'admin': _is_admin(request.user)})


@exam_view(manage=True, post=True)
def duplicate(request, exam):
    with transaction.atomic():
        pools = {p.pk: p for p in exam.pools.all()}
        questions = list(exam.questions.all())
        copy = Exam.objects.get(pk=exam.pk)
        copy.pk, copy.public_id = None, Exam._meta.get_field('public_id').default()
        copy.name, copy.published = ('Copy of ' + exam.name)[:200], False
        copy.results_released, copy.created_at = False, timezone.now()
        copy.save()
        for pool in pools.values():
            pool.pk, pool.exam = None, copy
            pool.save()
        for question in questions:
            question.pool = pools.get(question.pool_id)
            question.pk, question.exam = None, copy
            if question.image:
                question.image = vault.store(vault.load(question.image))
            question.save()
    messages.success(request, 'Copied with its questions, without students or attempts. '
                              'Check the dates.')
    return redirect('exams:edit', exam_id=copy.pk)


@exam_view(manage=True)
def delete(request, exam):
    holds, early = services.deletion_blockers(exam=exam)
    if request.method == 'POST' and not holds and request.POST.get('confirm') == 'yes':
        log.info('Exam %s deleted by user %s', exam.pk, request.user.pk)
        course_id = exam.course_id
        exam.delete()
        return redirect('assignments:course_detail', course_id=course_id)
    return render(request, 'recorder/confirm_delete.html', {
        'what': exam.name, 'holds': holds, 'early': early,
        'cancel_url': reverse('exams:detail', args=[exam.pk])})


# --- questions -------------------------------------------------------------

def _started(exam):
    return exam.attempts.filter(student__isnull=False, started_at__isnull=False).exists()


@exam_view(manage=True)
def questions(request, exam):
    pool_form, import_form = PoolForm(), ImportForm()
    if request.method == 'POST':
        if _started(exam):
            messages.error(request, 'Students have started, so questions cannot be added.')
            return redirect('exams:questions', exam_id=exam.pk)
        if 'draw' in request.POST:
            pool_form = PoolForm(request.POST, instance=Pool(exam=exam))
            if pool_form.is_valid():
                if exam.pools.filter(name=pool_form.cleaned_data['name']).exists():
                    pool_form.add_error('name', 'There is already a pool with this name.')
                else:
                    pool_form.save()
                    return redirect('exams:questions', exam_id=exam.pk)
        else:
            import_form = ImportForm(request.POST)
            if import_form.is_valid():
                last = exam.questions.last()
                position = last.position if last else 0
                for text, options in import_form.cleaned_data['pasted']:
                    position += 1
                    several = sum(o['correct'] for o in options) > 1
                    names = [o['text'].lower() for o in options]
                    kind = ('multiple' if several else
                            'truefalse' if names == ['true', 'false'] else 'single')
                    Question.objects.create(exam=exam, text=text, options=options, kind=kind,
                                            position=position)
                messages.success(request, '%d questions added.'
                                 % len(import_form.cleaned_data['pasted']))
                return redirect('exams:questions', exam_id=exam.pk)
    return _page(request, 'questions.html', exam, pool_form=pool_form, import_form=import_form,
                 questions=exam.questions.select_related('pool'), pools=exam.pools.all(),
                 started=_started(exam), problems=services.policy_problems(exam))


@exam_view(manage=True)
def question(request, exam, question_id=None):
    used = _started(exam)
    if question_id is None:
        if used:
            raise Http404
        last = exam.questions.last()
        item = Question(exam=exam, position=last.position + 1 if last else 1)
    else:
        item = get_object_or_404(exam.questions, pk=question_id)
    form = QuestionForm(request.POST or None, request.FILES or None, instance=item, exam=exam,
                        used=used)
    if request.method == 'POST' and form.is_valid():
        try:
            upload = form.cleaned_data.get('picture')
            fresh = services.clean_picture(upload.read()) if upload else None
        except Refused as refusal:
            form.add_error('picture', str(refusal))
        else:
            item = form.save(commit=False)
            item.options = form.cleaned_data['options']
            old = item.image
            if fresh:
                item.image = vault.store(fresh)
            elif form.cleaned_data.get('remove_picture'):
                item.image = ''
            item.save()
            if old and old != item.image:
                vault.remove(old)
            if 'another' in request.POST and not used:
                return redirect('exams:question_new', exam_id=exam.pk)
            return redirect('exams:questions', exam_id=exam.pk)
    return _page(request, 'question.html', exam, form=form, item=item, used=used)


@exam_view(manage=True, post=True)
def question_delete(request, exam, question_id):
    item = get_object_or_404(exam.questions, pk=question_id)
    if _started(exam):
        messages.error(request, 'Students have started. Leave the question out of the score '
                                'instead of deleting it.')
    else:
        item.delete()
    return redirect('exams:questions', exam_id=exam.pk)


@exam_view(manage=True, post=True)
def pool_delete(request, exam, pool_id):
    if _started(exam):
        messages.error(request, 'Students have started, so pools cannot change.')
    else:
        get_object_or_404(exam.pools, pk=pool_id).delete()
        messages.success(request, 'Pool removed. Its questions now go to every student.')
    return redirect('exams:questions', exam_id=exam.pk)


@exam_view()
@require_GET
def question_picture(request, exam, question_id):
    return picture(get_object_or_404(exam.questions.exclude(image=''), pk=question_id).image)


# --- people ----------------------------------------------------------------

def _overview(exam):
    """One row per roster student: attempts, score, and what needs a look."""
    questions = {q.pk: q for q in exam.questions.all()}
    attempts = {}
    for attempt in exam.attempts.select_related('student').prefetch_related('answers'):
        services.finish_if_due(attempt)
        attempts.setdefault(attempt.student_id, []).append(attempt)
    counts = {}
    for owner, severity, decision in Event.objects.filter(
            attempt__exam=exam).exclude(severity=INFO).values_list(
            'attempt__student_id', 'severity', 'decision'):
        row = counts.setdefault(owner, Counter())
        row[severity] += 1
        row['open'] += decision == ''
        row['follow_up'] += decision == 'follow_up'
    latest = {}
    for consent in Consent.objects.filter(exam=exam).order_by('at', 'pk'):
        latest[consent.student_id] = consent
    overrides = {o.student_id: o for o in exam.overrides.all()}
    held = set(Hold.objects.filter(attempt__exam=exam).values_list('attempt__student_id', flat=True))
    rows = []
    for student in exam.course.students.select_related('exam_reference'):
        mine = attempts.get(student.pk, [])
        best, graded = services.best_attempt(mine, questions)
        consent = latest.get(student.pk)
        rows.append({'student': student, 'attempts': mine, 'best': best, 'grade': graded,
                     'counts': counts.get(student.pk, Counter()),
                     'override': overrides.get(student.pk), 'hold': student.pk in held,
                     'declined': consent is not None and not consent.accepted,
                     'reference': getattr(student, 'exam_reference', None)})
    rows.sort(key=lambda r: ([-r['counts'][s] for s in ('high', 'medium', 'low')],
                             r['student'].email))
    return rows


@exam_view()
@require_GET
def detail(request, exam):
    on = exam.switches_for()
    return _page(request, 'detail.html', exam, rows=_overview(exam),
                 active=[SWITCHES[n].label for n, value in on.items() if value],
                 problems=services.policy_problems(exam),
                 sign_in_ready=gitlab_for(exam.course)[1] is not None,
                 previews=exam.attempts.filter(student=None, preview_by=request.user),
                 student_url=request.build_absolute_uri(reverse('exams:take',
                                                                args=[exam.public_id])))


@exam_view()
@require_GET
def grades(request, exam):
    response = HttpResponse(content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = 'attachment; filename="grades-exam-%d.csv"' % exam.pk
    writer = csv.writer(response)
    writer.writerow(['Email', 'Username', 'Points', 'Possible', 'Percent', 'Attempts', 'Submitted'])
    for row in sorted(_overview(exam), key=lambda r: r['student'].email):
        student, graded = row['student'], row['grade']
        writer.writerow([_cell(student.email), _cell(student.username)] + (
            [graded['total'], graded['possible'], graded['percent']] if graded else ['', '', ''])
            + [len(row['attempts']), row['best'].submitted_at.isoformat() if row['best'] else ''])
    return response


def _cell(text):
    """Stop a spreadsheet from running a name as a formula."""
    return "'" + text if text[:1] in ('=', '+', '-', '@', '\t', '\r') else text


@exam_view(manage=True)
def override(request, exam, student_id):
    student = get_object_or_404(Student, pk=student_id, course=exam.course)
    current = Override.objects.filter(exam=exam, student=student).first()
    form = OverrideForm(request.POST or None,
                        instance=current or Override(exam=exam, student=student))
    if request.method == 'POST' and form.is_valid():
        saved = form.save()
        AccessLog.objects.create(exam=exam, student=student, user=request.user,
                                 action='Changed individual arrangements')
        if not any((saved.extra_minutes, saved.extra_attempts, saved.opens_at, saved.closes_at,
                    saved.switches)):
            saved.delete()
        messages.success(request, 'Saved. Extra time counts at once, also for an attempt under way.')
        return redirect('exams:detail', exam_id=exam.pk)
    return _page(request, 'override.html', exam, form=form, student=student)


@exam_view()
def references(request, exam):
    """Reference photos, matched to students by file name."""
    if not _can_see_media(request.user, exam.course):
        raise Http404
    students = list(exam.course.students.select_related('exam_reference'))
    if request.method == 'POST':
        if not _user_can_manage_students(request.user, exam.course):
            raise Http404
        if request.POST.get('remove', '').isdigit():
            photo = ReferencePhoto.objects.filter(student__course=exam.course,
                                                  student_id=request.POST['remove']).first()
            if photo:
                photo.delete()
            return redirect('exams:references', exam_id=exam.pk)
        names = {}
        for student in students:
            for name in (student.email, student.email.split('@')[0], student.username,
                         student.gitlab_username):
                if name:
                    names.setdefault(name.lower(), student)
        chosen = request.POST.get('student', '')
        single = next((s for s in students if str(s.pk) == chosen), None)
        stored, failed = 0, []
        for upload in request.FILES.getlist('photos')[:500]:
            student = single or names.get(re.sub(r'\.[A-Za-z]{3,4}$', '', upload.name).lower())
            try:
                if student is None:
                    raise Refused('no student with this name')
                if upload.size > services.MAX_CLIP:
                    raise Refused('file too large')
                data = services.clean_picture(upload.read(), 1000)
            except Refused as refusal:
                failed.append('%s: %s' % (upload.name, refusal))
                continue
            old = ReferencePhoto.objects.filter(student=student).first()
            if old:
                old.delete()
            ReferencePhoto.objects.create(student=student, file=vault.store(data),
                                          uploaded_by=request.user)
            stored += 1
        if stored:
            messages.success(request, '%d reference photos stored.' % stored)
        for text in failed[:20]:
            messages.error(request, text)
        return redirect('exams:references', exam_id=exam.pk)
    return _page(request, 'references.html', exam, students=students)


@exam_view()
@require_GET
def reference_picture(request, exam, student_id):
    if not _can_see_media(request.user, exam.course):
        raise Http404
    photo = get_object_or_404(ReferencePhoto, student_id=student_id, student__course=exam.course)
    return picture(photo.file)


# --- reviewing one attempt -------------------------------------------------

@exam_view()
@require_GET
def attempt(request, exam, attempt_id):
    item = _attempt(exam, attempt_id)
    services.log_access(request.user, item, 'Opened attempt %d' % item.number)
    media = list(item.media.all())
    by_event = {}
    for piece in media:
        by_event.setdefault(piece.event_uid, []).append(piece)
    start = item.started_at or item.created_at
    events = list(item.events.select_related('decided_by'))
    for event in events:
        event.media = by_event.get(event.uid, [])
        event.offset = max(0, int((event.at - start).total_seconds()))
    everyone = {'student': item.student} if item.student else {'student': None,
                                                              'preview_by': item.preview_by}
    traces = [p for t in item.traces.all() for p in t.points] if item.switches.get('log_mouse') else []
    length = max(1, int(((item.submitted_at or timezone.now()) - start).total_seconds()))
    flags = [e for e in events if e.severity != INFO]
    for event in flags:
        event.left = round(min(99.5, 100 * event.offset / length), 2)
        # One clip covers everything that happened around it; point there.
        near = [f for f in flags if f is not event and by_event.get(f.uid)
                and abs((f.at - event.at).total_seconds()) <= 12]
        event.near = near[0] if near and not event.media else None
    return _page(
        request, 'attempt.html', exam, attempt=item, grade=services.grade(item),
        flags=flags, others=[e for e in events if e.severity == INFO],
        counts=[(s, sum(e.severity == s for e in flags)) for s in SEVERITIES if s != INFO],
        snapshots=[m for m in media if m.kind.startswith('id_')],
        screens=[m for m in media if m.kind == 'screen_snap'],
        siblings=exam.attempts.filter(**everyone), traces=traces, length=length,
        reference=ReferencePhoto.objects.filter(student=item.student).first() if item.student else None,
        same_person=faces.SAME_PERSON, hold=Hold.objects.filter(attempt=item).first(),
        consent=Consent.objects.filter(exam=exam, student=item.student).first() if item.student else None,
        active=[SWITCHES[n].label for n, on in item.switches.items() if on and n in SWITCHES],
        access=AccessLog.objects.filter(exam=exam, student=item.student).select_related('user')[:100])


@exam_view()
@require_GET
def media(request, exam, attempt_id, media_id):
    if not _can_see_media(request.user, exam.course):
        raise Http404
    piece = get_object_or_404(Media, pk=media_id, attempt_id=attempt_id, attempt__exam=exam)
    services.log_access(request.user, piece.attempt, 'Viewed photos or clips')
    response = picture(piece.file, piece.mime)
    return _ranged(request, response) if piece.kind.endswith('_clip') else response


def _ranged(request, response):
    """Safari only plays video from servers that answer partial requests."""
    response['Accept-Ranges'] = 'bytes'
    match = re.fullmatch(r'bytes=(\d+)-(\d*)', request.headers.get('Range', ''))
    if match:
        size = len(response.content)
        first, last = int(match[1]), min(int(match[2] or size - 1), size - 1)
        if first <= last:
            response.content = response.content[first:last + 1]
            response.status_code = 206
            response['Content-Range'] = 'bytes %d-%d/%d' % (first, last, size)
    return response


@exam_view(post=True)
def decide(request, exam, attempt_id):
    """Record what a person concluded about flags. Never touches the grade."""
    item = _attempt(exam, attempt_id)
    decision = request.POST.get('decision', '')
    if decision not in dict(Event.DECISIONS):
        raise Http404
    chosen = item.events.exclude(severity=INFO)
    if request.POST.get('event') == 'rest':
        chosen = chosen.filter(decision='')
    else:
        chosen = chosen.filter(pk=request.POST.get('event') if
                               request.POST.get('event', '').isdigit() else 0)
    chosen.update(decision=decision, decision_note=request.POST.get('note', '').strip()[:500],
                  decided_by=request.user, decided_at=timezone.now())
    return redirect(reverse('exams:attempt', args=[exam.pk, item.pk]) + (
        '#flag-%s' % request.POST['event'] if request.POST.get('event', '').isdigit() else '#flags'))


@exam_view(post=True)
def grade_answer(request, exam, attempt_id):
    """Replace one automatic score, or go back to it when left empty."""
    item = _attempt(exam, attempt_id)
    target = get_object_or_404(exam.questions, pk=request.POST.get('question') if
                               request.POST.get('question', '').isdigit() else 0)
    if not item.submitted_at or target.pk not in {e['q'] for e in item.layout}:
        raise Http404
    raw = request.POST.get('points', '').strip()
    try:
        points = Decimal(raw).quantize(Decimal('0.01')) if raw else None
        if points is not None and not -10000 < points < 10000:
            raise InvalidOperation
    except InvalidOperation:
        messages.error(request, 'Points must be a number.')
    else:
        Answer.objects.update_or_create(attempt=item, question=target, defaults={
            'manual_points': points, 'note': request.POST.get('note', '').strip()[:500],
            'graded_by': request.user})
        AccessLog.objects.create(exam=exam, student=item.student, user=request.user,
                                 action='Question score %s (attempt %d)' % (
                                     'reset' if points is None else 'set to %s' % points,
                                     item.number))
    return redirect(reverse('exams:attempt', args=[exam.pk, item.pk]) + '#answers')


@exam_view(manage=True, post=True)
def attempt_action(request, exam, attempt_id):
    item = _attempt(exam, attempt_id)
    action, back = request.POST.get('action'), redirect('exams:attempt', exam_id=exam.pk,
                                                        attempt_id=item.pk)
    minutes = request.POST.get('minutes', '')
    minutes = min(int(minutes), 1440) if minutes.isdigit() else 0
    if action == 'add_time' and item.running and minutes:
        item.bonus_minutes += minutes
        item.save(update_fields=['bonus_minutes'])
        said = 'Added %d minutes' % minutes
    elif action == 'submit' and item.running:
        services.finish(item, 'auto_submitted')
        said = 'Ended the attempt'
    elif action == 'reopen' and item.submitted_at and minutes:
        short = timezone.now() + timedelta(minutes=minutes) - item.deadline
        item.bonus_minutes += max(0, math.ceil(short.total_seconds() / 60))
        item.submitted_at, item.last_seen = None, None
        item.save(update_fields=['bonus_minutes', 'submitted_at', 'last_seen'])
        services.record(item, 'reopened')
        said = 'Reopened for %d minutes' % minutes
    elif action == 'hold' and request.POST.get('reason', '').strip():
        Hold.objects.update_or_create(attempt=item, defaults={
            'reason': request.POST['reason'].strip()[:300], 'created_by': request.user})
        said = 'Placed on hold'
    elif action == 'release':
        Hold.objects.filter(attempt=item).delete()
        said = 'Released the hold'
    elif action == 'delete' and request.POST.get('confirm') == 'yes':
        number = item.number
        if not services.delete_attempt(item):
            messages.error(request, 'This attempt is on hold and was not deleted.')
            return back
        said, back = 'Deleted attempt %d' % number, redirect('exams:detail', exam_id=exam.pk)
    else:
        messages.error(request, 'Nothing was changed. Fill in the field next to the button.')
        return back
    AccessLog.objects.create(exam=exam, student=item.student, user=request.user, action=said)
    messages.success(request, said + '.')
    return back


@exam_view()
@require_GET
def export(request, exam, attempt_id):
    """Everything about one attempt, to file with a formal case."""
    if not _can_see_media(request.user, exam.course):
        raise Http404
    item = _attempt(exam, attempt_id)
    graded = services.grade(item)
    lines = ['Exam record', 'Exam: %s (%s)' % (exam.name, exam.course.name),
             'Student: %s, attempt %d' % (item.who, item.number),
             'Started: %s' % item.started_at, 'Submitted: %s' % item.submitted_at,
             'Score: %s of %s' % (graded['total'], graded['possible']),
             'Exported: %s by %s' % (timezone.now().isoformat(), request.user.username), '',
             'Flags say what the software noticed. They do not prove cheating.', '']
    for event in item.events.all():
        lines.append('%s [%s] %s%s %s %s' % (
            event.at.isoformat(), event.severity, event.label,
            ' (%.1f s)' % (event.duration_ms / 1000) if event.duration_ms else '',
            json.dumps(event.detail) if event.detail else '',
            '- %s: %s' % (event.get_decision_display(), event.decision_note)
            if event.decision else ''))
    lines += ['', 'Answers', '']
    for row in graded['rows']:
        lines.append('%d. %s' % (row['number'], row['question'].text))
        lines += ['   [%s] %s%s' % ('x' if o['chosen'] else ' ', o['text'],
                                    '  (correct)' if o['correct'] else '') for o in row['options']]
        lines.append('   %s of %s points%s' % (row['points'], row['question'].points,
                                               ' (set by a person)' if row['manual'] else ''))
    consent = Consent.objects.filter(exam=exam, student=item.student).first() if item.student else None
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('report.txt', '\n'.join(lines))
        if consent:
            archive.writestr('consent.txt', 'Accepted: %s\nAt: %s\nVersion: %s\n\n%s' % (
                consent.accepted, consent.at.isoformat(), consent.version, consent.text))
        for piece in item.media.all():
            ending = {'image/jpeg': 'jpg', 'video/webm': 'webm', 'video/mp4': 'mp4'}[piece.mime]
            try:
                archive.writestr('media/%s-%s-%d.%s' % (piece.at.strftime('%H%M%S'), piece.kind,
                                                        piece.pk, ending), vault.load(piece.file))
            except FileNotFoundError:
                archive.writestr('media/missing-%d.txt' % piece.pk, 'File not found')
    AccessLog.objects.create(exam=exam, student=item.student, user=request.user,
                             action='Exported attempt %d' % item.number)
    response = HttpResponse(buffer.getvalue(), content_type='application/zip')
    response['Content-Disposition'] = 'attachment; filename="exam-%d-attempt-%d.zip"' % (exam.pk,
                                                                                         item.pk)
    return response


# --- site and sign-in settings ---------------------------------------------

@login_required
@staff_page
def site(request):
    if not _is_admin(request.user):
        raise Http404
    policy = SitePolicy.current()
    form = SitePolicyForm(request.POST or None, instance=policy)
    if request.method == 'POST' and form.is_valid():
        policy = form.save(commit=False)
        policy.pk, policy.updated_by = 1, request.user
        policy.save()
        log.info('Exam site policy changed by user %s: %s', request.user.pk, {
            n: getattr(policy, n) for n in SitePolicyForm.Meta.fields if n.startswith('allow_')})
        messages.success(request, 'Saved. Instructors can now use the activated features.')
        return redirect('exams:site')
    return render(request, 'exams/site.html', {
        'form': form, 'policy': policy, 'browser_ready': faces.browser_available(),
        'server_ready': faces.available(matching=True)})


@exam_view(manage=True)
def sign_in_settings(request, exam):
    """The same GitLab application the coding recorder uses."""
    owner_id = exam.course.owner
    app = GitLabApp.objects.filter(owner_id=owner_id).first()
    form = GitLabAppForm(request.POST or None,
                         initial={'client_id': app.client_id if app else ''})
    if request.method == 'POST' and form.is_valid():
        client_id = form.cleaned_data['client_id'].strip()
        secret = form.cleaned_data['client_secret'].strip()
        if client_id and (secret or app):
            GitLabApp.objects.update_or_create(owner_id=owner_id, defaults={
                'client_id': client_id, 'client_secret': secret or app.client_secret})
            messages.success(request, 'Saved.')
            return redirect('exams:detail', exam_id=exam.pk)
        form.add_error(None, 'Fill in both values.')
    return _page(request, 'sign_in_settings.html', exam, form=form, host=gitlab_for(exam.course)[0],
                 callback=request.build_absolute_uri(reverse('recorder:connect_callback')))
