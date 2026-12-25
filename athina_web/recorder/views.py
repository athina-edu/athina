"""Instructor and TA pages. TAs see everything; settings, holds and deletion
belong to whoever manages the course."""
import io
import json
import logging
import zipfile

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from athina_web.assignments.models import Assignment, Student
from athina_web.assignments.views import _user_can_access_course, _user_can_manage_students

from .forms import GitLabAppForm, RecorderSettingsForm
from . import gate
from .models import (AIStatement, Exemption, GitLabApp, Hold, Identity, PushReceipt, RecorderSettings,
                     UploadToken)
from .security import instructor_page, standalone_page
from .services import (analyse_student, delete_logs, grading_user_ids, load_session,
                       sessions_for, starter_texts)
from .signin import gitlab_for, gitlab_host
from .templatetags.recorder_tags import ms_datetime
from .work import EXTENSION_FILE

log = logging.getLogger('athina_web.recorder')


def _can_view(user, assignment):
    return (user.is_superuser or assignment.owner == user.id
            or (assignment.course is not None and _user_can_access_course(user, assignment.course)))


def _can_manage(user, assignment):
    return (user.is_superuser or (assignment.course is not None
                                  and _user_can_manage_students(user, assignment.course)))


def _assignment(request, assignment_id, manage=False):
    assignment = get_object_or_404(Assignment.objects.select_related('course'), pk=assignment_id)
    allowed = _can_manage if manage else _can_view
    if assignment.course is None or not allowed(request.user, assignment):
        raise Http404
    return assignment


def _student(assignment, student_id):
    return get_object_or_404(Student, pk=student_id, course=assignment.course)


@login_required
@instructor_page
@require_GET
def panel(request, assignment_id):
    assignment = _assignment(request, assignment_id)
    config = RecorderSettings.objects.filter(assignment=assignment).first()
    rows = []
    if config is not None:
        starter, user_ids = starter_texts(assignment), grading_user_ids(assignment)
        statements = {s.student_id: s.get_choice_display()
                      for s in AIStatement.objects.filter(assignment=assignment)}
        exempt = set(Exemption.objects.filter(assignment=assignment).values_list('student_id', flat=True))
        holds = set(Hold.objects.filter(assignment=assignment).values_list('student_id', flat=True))
        pushes = {}
        for student_id in PushReceipt.objects.filter(assignment=assignment).values_list(
                'student_id', flat=True):
            pushes[student_id] = pushes.get(student_id, 0) + 1
        students = Student.objects.filter(course=assignment.course).select_related(
            'recorder_identity')
        for student in students:
            try:
                data = analyse_student(assignment, student, starter,
                                       user_ids.get(student.email.lower()))
            except Exception:
                # One unreadable log must not take the whole class page down.
                log.exception('Analysis failed for student %s', student.pk)
                data = None
            rows.append({'student': student, 'data': data,
                         'identity': getattr(student, 'recorder_identity', None),
                         'statement': statements.get(student.pk),
                         'pushes': pushes.get(student.pk, 0), 'hold': student.pk in holds,
                         'exempt': student.pk in exempt})
        rows.sort(key=lambda r: ([-r['data']['counts'][c] for c in ('high', 'medium', 'low')]
                                 if r['data'] else [0, 0, 0], r['student'].email))
    return render(request, 'recorder/panel.html', {
        'assignment': assignment, 'config': config, 'rows': rows,
        'can_manage': _can_manage(request.user, assignment)})


@login_required
@instructor_page
def settings_page(request, assignment_id):
    assignment = _assignment(request, assignment_id, manage=True)
    config = RecorderSettings.objects.filter(assignment=assignment).first()
    owner_id = assignment.course.owner
    app = GitLabApp.objects.filter(owner_id=owner_id).first()
    initial = {}
    if config is None:
        sibling = RecorderSettings.objects.filter(
            assignment__course=assignment.course).order_by('-pk').first()
        if sibling is not None:
            initial = {'final_grades_on': sibling.final_grades_on,
                       'retention_months': sibling.retention_months}
        if assignment.course.ends_on:
            initial['final_grades_on'] = assignment.course.ends_on
    if request.method == 'POST':
        form = RecorderSettingsForm(request.POST, instance=config)
        app_form = GitLabAppForm(request.POST)
        valid = form.is_valid() and app_form.is_valid()
        if valid and form.cleaned_data['required'] and gitlab_for(assignment.course)[1] is None \
                and not (app_form.cleaned_data['client_id'] and app_form.cleaned_data['client_secret']
                         and gitlab_host(owner_id)):
            form.add_error('required', 'Set up student sign-in with GitLab first (below). Without it '
                                       'nobody could record, so nobody would get a grade.')
            valid = False
        if valid:
            newly_required = form.cleaned_data['required'] and not RecorderSettings.objects.filter(
                assignment=assignment, required=True).exists()
            saved = form.save(commit=False)
            saved.assignment = assignment
            saved.origin = request.build_absolute_uri('/').rstrip('/')
            saved.save()
            client_id = app_form.cleaned_data['client_id'].strip()
            secret = app_form.cleaned_data['client_secret'].strip()
            if client_id and (secret or app is not None):
                GitLabApp.objects.update_or_create(owner_id=owner_id, defaults={
                    'client_id': client_id,
                    'client_secret': secret or app.client_secret,
                    'git_access': app_form.cleaned_data['git_access'],
                    'origin': saved.origin})
            if not gate.sync(saved):
                messages.warning(request, 'The grading database did not answer. The grading rule takes '
                                          'effect once it does.')
            if newly_required and assignment.repos.exclude(repository_url='').exists():
                messages.warning(request, 'Students who already have a repository have not been told '
                                          'about the recorder. You can email them again from Repositories.')
            if saved.enabled and gitlab_for(assignment.course)[1] is None:
                messages.warning(request, 'Saved, but students cannot connect until the GitLab '
                                          'application below is filled in.')
            else:
                messages.success(request, 'Recorder settings saved.')
            return redirect('recorder:settings', assignment_id=assignment.pk)
    else:
        form = RecorderSettingsForm(instance=config, initial=initial)
        app_form = GitLabAppForm(initial={'client_id': app.client_id if app else '',
                                          'git_access': bool(app and app.git_access)})
    return render(request, 'recorder/settings.html', {
        'assignment': assignment, 'config': config, 'form': form, 'app_form': app_form,
        'sign_in_ready': gitlab_for(assignment.course)[1] is not None,
        'callback': request.build_absolute_uri(reverse('recorder:connect_callback')),})


@standalone_page
@require_GET
def setup(request, public_id):
    """Student-facing: how to install the extension and connect."""
    config = get_object_or_404(RecorderSettings.objects.select_related('assignment'),
                               public_id=public_id)
    if not config.accepting:
        return render(request, 'recorder/closed.html',
                      {'config': config, 'nonce': request.csp_nonce}, status=404)
    return render(request, 'recorder/setup.html', {
        'config': config, 'extension': EXTENSION_FILE,
        'nonce': request.csp_nonce})


@login_required
@instructor_page
@require_GET
def student_page(request, assignment_id, student_id):
    assignment = _assignment(request, assignment_id)
    student = _student(assignment, student_id)
    config = get_object_or_404(RecorderSettings, assignment=assignment)
    data = analyse_student(assignment, student,
                           user_id=grading_user_ids(assignment).get(student.email.lower()))
    return render(request, 'recorder/student.html', {
        'assignment': assignment, 'student': student, 'config': config, 'data': data,
        'history': _history(assignment, student, data),
        'identity': Identity.objects.filter(student=student).first(),
        'statement': AIStatement.objects.filter(assignment=assignment, student=student).first(),
        'pushes': PushReceipt.objects.filter(assignment=assignment, student=student),
        'hold': Hold.objects.filter(assignment=assignment, student=student).first(),
        'exempt': Exemption.objects.filter(assignment=assignment, student=student).exists(),
        'can_manage': _can_manage(request.user, assignment)})


def _history(assignment, student, data):
    """The same student's other recorded assignments, matched by email."""
    rows = [{'name': assignment.name, 'data': data, 'current': True}]
    others = (Student.objects.filter(email__iexact=student.email, course__owner=assignment.course.owner)
              .filter(recorder_sessions__isnull=False).distinct())
    for same in others:
        for other in Assignment.objects.filter(recorder_sessions__student=same).exclude(
                pk=assignment.pk).distinct()[:20]:
            rows.append({'name': other.name, 'data': analyse_student(other, same)})
    return rows


@login_required
@instructor_page
@require_GET
def student_events(request, assignment_id, student_id, session_uuid):
    """One session's events for the replay, fetched by recorder.js."""
    assignment = _assignment(request, assignment_id)
    session = get_object_or_404(
        sessions_for(assignment, _student(assignment, student_id)), uuid=session_uuid)
    events, _ = load_session(session)
    return JsonResponse({'events': events})


@login_required
@instructor_page
@require_GET
def export(request, assignment_id, student_id):
    """Everything about one student, to file with a formal case."""
    assignment = _assignment(request, assignment_id)
    student = _student(assignment, student_id)
    data = analyse_student(assignment, student)
    lines = ['Coding-process record', 'Assignment: %s' % assignment.name,
             'Student: %s' % student.email,
             'Exported: %s by %s' % (timezone.now().isoformat(), request.user.username), '',
             'Confidence says how sure Athina is that an event happened.',
             'It is not a probability of cheating.', '']
    for flag in data['flags']:
        when = ms_datetime(flag['t'])
        lines.append('[%s] %s  %s  %s' % (flag['confidence'].upper(),
                                          when.isoformat() if when else 'unknown time',
                                          flag['file'] or '', flag['text']))
    lines += ['', 'Recording coverage: %s' % data['coverage']] + ['- ' + g for g in data['gaps']]
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('report.txt', '\n'.join(lines))
        manifest = {}
        # Student-chosen names stay inside the manifest and never become paths.
        for index, (name, text) in enumerate(data['files'].items(), 1):
            manifest['files/%03d.txt' % index] = name
            archive.writestr('files/%03d.txt' % index, text)
        archive.writestr('files.json', json.dumps(manifest, indent=2))
        for session in sessions_for(assignment, student):
            events, _ = load_session(session)
            archive.writestr('sessions/%s.jsonl' % session.uuid,
                             '\n'.join(json.dumps(event) for event in events))
            archive.writestr('sessions/%s.receipt.json' % session.uuid, json.dumps({
                'final_hash': session.last_hash, 'events': session.next_seq,
                'received': [[c.first_seq, c.count, c.received_at.isoformat()]
                             for c in session.chunks.all()]}, indent=2))
    log.info('Recording of student %s on assignment %s exported by user %s',
             student.pk, assignment.pk, request.user.pk)
    response = HttpResponse(buffer.getvalue(), content_type='application/zip')
    response['Content-Disposition'] = ('attachment; filename="recording-a%d-s%d.zip"'
                                       % (assignment.pk, student.pk))
    return response


@login_required
@require_POST
def hold(request, assignment_id, student_id):
    assignment = _assignment(request, assignment_id, manage=True)
    student = _student(assignment, student_id)
    if request.POST.get('action') == 'release':
        Hold.objects.filter(assignment=assignment, student=student).delete()
        messages.success(request, 'Hold released. Normal retention applies again.')
    else:
        reason = request.POST.get('reason', '').strip()[:300]
        if reason:
            Hold.objects.update_or_create(assignment=assignment, student=student, defaults={
                'reason': reason, 'created_by': request.user})
            messages.success(request, 'On hold. This recording will not be deleted.')
        else:
            messages.error(request, 'Give a reason for the hold.')
    log.info('Hold %s for student %s on assignment %s by user %s',
             request.POST.get('action'), student.pk, assignment.pk, request.user.pk)
    return redirect('recorder:student', assignment_id=assignment.pk, student_id=student.pk)


@login_required
@require_POST
def exempt(request, assignment_id, student_id):
    """Grade one student with or without a recording."""
    assignment = _assignment(request, assignment_id, manage=True)
    student = _student(assignment, student_id)
    config = get_object_or_404(RecorderSettings, assignment=assignment)
    if request.POST.get('action') == 'end':
        Exemption.objects.filter(assignment=assignment, student=student).delete()
        messages.success(request, 'This student needs a recording for a grade again.')
    else:
        Exemption.objects.get_or_create(assignment=assignment, student=student,
                                        defaults={'created_by': request.user})
        messages.success(request, 'This student is graded without a recording. Work that was waiting '
                                  'is graded now.')
    log.info('Exemption %s for student %s on assignment %s by user %s',
             request.POST.get('action'), student.pk, assignment.pk, request.user.pk)
    gate.sync(config)
    return redirect('recorder:student', assignment_id=assignment.pk, student_id=student.pk)


@login_required
@require_POST
def disconnect(request, assignment_id, student_id):
    """Revoke the student's keys and forget which GitLab account they used."""
    assignment = _assignment(request, assignment_id, manage=True)
    student = _student(assignment, student_id)
    UploadToken.objects.filter(student=student).update(revoked=True)
    Identity.objects.filter(student=student).delete()
    messages.success(request, 'Disconnected. The student has to sign in again to keep recording.')
    return redirect('recorder:student', assignment_id=assignment.pk, student_id=student.pk)


@login_required
@require_POST
def delete(request, assignment_id, student_id):
    assignment = _assignment(request, assignment_id, manage=True)
    student = _student(assignment, student_id)
    if request.POST.get('confirm') != 'yes':
        messages.error(request, 'Tick the box to confirm the deletion.')
    elif delete_logs(assignment, student):
        log.info('Recording of student %s on assignment %s deleted by user %s',
                 student.pk, assignment.pk, request.user.pk)
        messages.success(request, 'Recording deleted.')
    else:
        messages.error(request, 'This recording is on hold and was not deleted.')
    return redirect('recorder:student', assignment_id=assignment.pk, student_id=student.pk)


def deletion_guard(request, what, cancel_url, assignments=None, student=None, course=None):
    """Page to show instead of deleting ``what``, or None when it may go ahead.

    Called by the existing delete views before they touch anything.
    """
    from athina_web.exams.services import deletion_blockers as exam_blockers

    from .services import deletion_blockers
    holds, early = map(sum, zip(deletion_blockers(assignments, student),
                                exam_blockers(course=course, student=student)))
    if not holds and (not early or (request.method == 'POST'
                                    and request.POST.get('confirm') == 'yes')):
        return None
    return render(request, 'recorder/confirm_delete.html', {
        'what': what, 'holds': holds, 'early': early, 'cancel_url': cancel_url})
