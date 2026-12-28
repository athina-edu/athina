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
from django.db.models import Count
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from athina_web.accounts.models import UserProfile
from athina_web.assignments.models import Course, Student
from athina_web.assignments.views import (
    _user_can_access_course, _user_can_change_roster, _user_can_manage_students)
from athina_web.recorder.forms import GitLabAppForm
from athina_web.recorder.models import GitLabApp
from athina_web.recorder.signin import gitlab_for, gitlab_host, save_gitlab_app

from . import faces, services, vault
from .forms import (BankForm, DrawForm, ExamForm, ImportForm, OverrideForm, QuestionForm)
from .models import (AccessLog, Answer, Bank, Consent, Event, Exam, Hold, Media, Override, Pool,
                     Question, ReferencePhoto, release_picture)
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
    if not _user_can_change_roster(request.user, course):
        raise Http404
    start = (timezone.now() + timedelta(days=7)).replace(minute=0, second=0, microsecond=0)
    sibling = course.exams.order_by('-pk').first()
    exam = Exam(course=course, opens_at=start, closes_at=start + timedelta(hours=2))
    if sibling:
        exam.final_grades_on = sibling.final_grades_on
        exam.retention_months, exam.media_days = sibling.retention_months, sibling.media_days
    if course.ends_on:
        exam.final_grades_on = course.ends_on
    return _edit(request, exam)


@exam_view(manage=True)
def edit(request, exam):
    return _edit(request, exam)


def _edit(request, exam):
    new = exam.pk is None
    form = ExamForm(request.POST or None, instance=exam)
    if request.method == 'POST' and form.is_valid():
        exam = form.save()
        messages.success(request, 'Saved.')
        return redirect('exams:questions' if new else 'exams:detail', exam_id=exam.pk)
    return render(request, 'exams/edit.html', {'form': form, 'exam': exam, 'course': exam.course,
                                               'new': new})


@exam_view(manage=True, post=True)
def duplicate(request, exam):
    copy = services.copy_exam(exam, name=('Copy of ' + exam.name)[:200])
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

STARTED = 'Students have started, so the questions of this %s are fixed.'


def _add_pasted(pasted, existing, **owner):
    """Create the questions ImportForm read, after the existing ones."""
    last = existing.last()
    for position, (text, options) in enumerate(pasted, last.position + 1 if last else 1):
        several = sum(o['correct'] for o in options) > 1
        names = [o['text'].lower() for o in options]
        kind = 'multiple' if several else 'truefalse' if names == ['true', 'false'] else 'single'
        Question.objects.create(text=text, options=options, kind=kind, position=position, **owner)


@exam_view(manage=True)
def questions(request, exam):
    started, import_form = exam.has_started, ImportForm(request.POST or None)
    if request.method == 'POST':
        if started:
            messages.error(request, STARTED % exam.kind)
            return redirect('exams:questions', exam_id=exam.pk)
        if import_form.is_valid():
            pasted = import_form.cleaned_data['pasted']
            _add_pasted(pasted, exam.own_questions, exam=exam)
            messages.success(request, '%d questions added.' % len(pasted))
            return redirect('exams:questions', exam_id=exam.pk)
    shown = (exam.questions if started else exam.own_questions).select_related('pool')
    pools = list(exam.pools.select_related('bank'))
    for pool in pools:
        pool.size = pool.members.count()
        pool.given = min(pool.draw, pool.size)
    unused = exam.course.question_banks.exclude(pools__exam=exam)
    fixed = exam.own_questions.filter(pool=None).count()
    return _page(request, 'questions.html', exam, import_form=import_form, questions=shown,
                 pools=pools, started=started, problems=services.policy_problems(exam),
                 fixed=fixed, each=fixed + sum(p.given for p in pools),
                 draw_form=DrawForm(banks=unused) if unused.exists() else None)


@exam_view(manage=True)
def question(request, exam, question_id=None):
    used = exam.has_started
    if question_id is None:
        if used:
            raise Http404
        last = exam.own_questions.last()
        item = Question(exam=exam, position=last.position + 1 if last else 1)
    else:
        # Until students start, bank questions are edited in their bank.
        item = get_object_or_404(exam.questions if used else exam.own_questions, pk=question_id)
    return _edit_question(
        request, item, used, back=reverse('exams:questions', args=[exam.pk]),
        another=reverse('exams:question_new', args=[exam.pk]),
        image=item.pk and reverse('exams:question_picture', args=[exam.pk, item.pk]),
        exam=exam, course=exam.course)


def _edit_question(request, item, used, back, another, **context):
    form = QuestionForm(request.POST or None, request.FILES or None, instance=item, used=used)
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
            if old != item.image:
                release_picture(old)
            return redirect(another if 'another' in request.POST and not used else back)
    return render(request, 'exams/question.html', {
        'form': form, 'item': item, 'used': used, 'back': back, **context})


@exam_view(manage=True, post=True)
def question_delete(request, exam, question_id):
    if exam.has_started:
        messages.error(request, 'Students have started. Leave the question out of the score '
                                'instead of deleting it.')
    else:
        get_object_or_404(exam.own_questions, pk=question_id).delete()
    return redirect('exams:questions', exam_id=exam.pk)


@exam_view()
@require_GET
def question_picture(request, exam, question_id):
    return picture(get_object_or_404(exam.questions.exclude(image=''), pk=question_id).image)


# --- question banks --------------------------------------------------------

@exam_view(manage=True, post=True)
def bank_draw(request, exam):
    """Attach a bank, or change how many questions each student gets from it."""
    form = DrawForm(request.POST, banks=exam.course.question_banks.all())
    if exam.has_started:
        messages.error(request, STARTED % exam.kind)
    elif form.is_valid():
        bank, draw = form.cleaned_data['bank'], form.cleaned_data['draw']
        Pool.objects.update_or_create(exam=exam, bank=bank,
                                      defaults={'draw': draw, 'name': bank.name})
        messages.success(request, 'Each student gets %d from “%s”.' % (draw, bank.name))
    else:
        messages.error(request, 'Choose a bank and a number from 1 to 1000.')
    return redirect('exams:questions', exam_id=exam.pk)


@exam_view(manage=True, post=True)
def pool_delete(request, exam, pool_id):
    pool = get_object_or_404(exam.pools, pk=pool_id)
    if exam.has_started:
        messages.error(request, STARTED % exam.kind)
    elif pool.bank:
        pool.questions.all().delete()  # copies made for a preview
        pool.delete()
        messages.success(request, 'This %s no longer draws from “%s”. The bank itself is unchanged.'
                         % (exam.kind, pool.name))
    else:
        pool.delete()
        messages.success(request, 'Pool removed. Its questions now go to every student.')
    return redirect('exams:questions', exam_id=exam.pk)


@exam_view(manage=True, post=True)
def to_bank(request, exam):
    """Put the exam's fixed questions into a bank, new or existing. They move, and the
    exam draws them from there; once students have started they are copied instead."""
    name = request.POST.get('name', '').strip()[:100]
    fixed = list(exam.own_questions.filter(pool=None))
    if not name or not fixed:
        messages.error(request, 'Give the bank a name.' if fixed else 'There are no questions to use.')
        return redirect('exams:questions', exam_id=exam.pk)
    move = not exam.has_started
    with transaction.atomic():
        bank, _ = Bank.objects.get_or_create(course=exam.course, name=name)
        services.add_to_bank(bank, fixed, move=move)
        if move:
            pool, new = Pool.objects.get_or_create(exam=exam, bank=bank, defaults={
                'name': bank.name, 'draw': len(fixed)})
            if not new:
                pool.draw += len(fixed)
                pool.save()
    messages.success(request, '%d questions %s to “%s”.%s' % (
        len(fixed), 'moved' if move else 'copied', bank.name,
        ' Now choose how many each student gets.' if move else ''))
    return redirect('exams:questions', exam_id=exam.pk)


def _can_edit_banks(user, course):
    if not _user_can_manage_students(user, course):
        raise Http404


def bank_view(view):
    """Banks show the right answers, so they are for whoever manages the course."""
    @wraps(view)
    def wrapped(request, bank_id, *args, **kwargs):
        bank = get_object_or_404(Bank.objects.select_related('course'), pk=bank_id)
        _can_edit_banks(request.user, bank.course)
        return view(request, bank, *args, **kwargs)
    return login_required(staff_page(wrapped))


@login_required
@staff_page
def banks(request, course_id):
    course = get_object_or_404(Course, pk=course_id)
    _can_edit_banks(request.user, course)
    form = BankForm(request.POST or None, instance=Bank(course=course))
    if request.method == 'POST' and form.is_valid():
        return redirect('exams:bank', bank_id=form.save().pk)
    return render(request, 'exams/banks.html', {
        'course': course, 'form': form, 'banks': course.question_banks.annotate(
            size=Count('questions')).prefetch_related('pools__exam')})


@bank_view
def bank(request, bank):
    renaming = 'name' in request.POST
    name_form = BankForm(request.POST if renaming else None, instance=bank)
    import_form = ImportForm(request.POST if request.method == 'POST' and not renaming else None)
    if name_form.is_valid():
        name_form.save()
        bank.pools.update(name=bank.name)
        return redirect('exams:bank', bank_id=bank.pk)
    if import_form.is_valid():
        pasted = import_form.cleaned_data['pasted']
        _add_pasted(pasted, bank.questions, bank=bank)
        messages.success(request, '%d questions added.' % len(pasted))
        return redirect('exams:bank', bank_id=bank.pk)
    return render(request, 'exams/bank.html', {
        'bank': bank, 'title': Bank.objects.get(pk=bank.pk).name, 'course': bank.course,
        'questions': bank.questions.all(), 'name_form': name_form, 'import_form': import_form,
        'pools': bank.pools.select_related('exam')})


@bank_view
@require_POST
def bank_delete(request, bank):
    waiting = [p.exam.name for p in bank.pools.select_related('exam') if not p.exam.has_started]
    if waiting:
        messages.error(request, 'Not deleted: %s still draws from this bank. Remove it there first.'
                       % ', '.join(waiting))
        return redirect('exams:bank', bank_id=bank.pk)
    bank.delete()
    messages.success(request, '“%s” deleted.' % bank.name)
    return redirect('exams:banks', course_id=bank.course_id)


@bank_view
def bank_question(request, bank, question_id=None):
    if question_id is None:
        last = bank.questions.last()
        item = Question(bank=bank, position=last.position + 1 if last else 1)
    else:
        item = get_object_or_404(bank.questions, pk=question_id)
    return _edit_question(
        request, item, False, back=reverse('exams:bank', args=[bank.pk]),
        another=reverse('exams:bank_question_new', args=[bank.pk]),
        image=item.pk and reverse('exams:bank_question_picture', args=[bank.pk, item.pk]),
        bank=bank, course=bank.course)


@bank_view
@require_POST
def bank_question_delete(request, bank, question_id):
    get_object_or_404(bank.questions, pk=question_id).delete()
    return redirect('exams:bank', bank_id=bank.pk)


@bank_view
@require_GET
def bank_question_picture(request, bank, question_id):
    return picture(get_object_or_404(bank.questions.exclude(image=''), pk=question_id).image)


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
    overrides = {o.student_id: o for o in exam.overrides.all()}
    held = set(Hold.objects.filter(attempt__exam=exam).values_list('attempt__student_id', flat=True))
    rows = []
    for student in exam.course.students.select_related('exam_reference'):
        mine = attempts.get(student.pk, [])
        best, graded = services.best_attempt(mine, questions)
        rows.append({'student': student, 'attempts': mine, 'best': best, 'grade': graded,
                     'counts': counts.get(student.pk, Counter()),
                     'override': overrides.get(student.pk), 'hold': student.pk in held,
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
        if services.relax_running(exam, student):
            messages.info(request, 'Monitoring you turned off no longer applies to the attempt under '
                                   'way. If the student is stuck, ask them to reload the page.')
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
            archive.writestr('consent.txt', 'Agreed at: %s\nVersion: %s\n\n%s' % (
                consent.at.isoformat(), consent.version, consent.text))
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


# --- sign-in settings ------------------------------------------------------

@exam_view(manage=True)
def sign_in_settings(request, exam):
    """The same GitLab application the coding recorder uses."""
    owner_id = exam.course.owner
    app = GitLabApp.objects.filter(owner_id=owner_id).first()
    form = GitLabAppForm(request.POST or None,
                         initial={'client_id': app.client_id if app else '',
                                  'git_access': bool(app and app.git_access)})
    if request.method == 'POST' and form.is_valid():
        data = form.cleaned_data
        problem = (save_gitlab_app(owner_id, data['client_id'], data['client_secret'],
                                   data['git_access'], request.build_absolute_uri('/').rstrip('/'))
                   if data['client_id'] else 'Fill in both values.')
        if not problem:
            messages.success(request, 'Saved.')
            return redirect('exams:detail', exam_id=exam.pk)
        form.add_error(None, problem)
    return _page(request, 'sign_in_settings.html', exam, form=form, host=gitlab_host(owner_id),
                 sign_in_ready=gitlab_for(exam.course)[1] is not None,
                 callback=request.build_absolute_uri(reverse('recorder:connect_callback')))
