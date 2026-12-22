"""Student sign-in: the GitLab sign-in the coding recorder already uses, with the
same redirect address, so the GitLab application needs no change."""
import base64
import hashlib
import secrets
from urllib.parse import urlencode

from django.http import HttpResponseRedirect
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone

from athina_web.assignments.models import Student
from athina_web.recorder.signin import SESSION_KEY, SignInError, gitlab_for

from .models import Exam

SIGNED_IN = 'exam_students'  # {course id: [student id, time]}
LIFETIME = 12 * 3600


def current_student(request, exam):
    entry = request.session.get(SIGNED_IN, {}).get(str(exam.course_id))
    if not entry or timezone.now().timestamp() - entry[1] > LIFETIME:
        return None
    return Student.objects.filter(pk=entry[0], course=exam.course).first()


def problem(request, message, status=400):
    return render(request, 'exams/problem.html',
                  {'message': message, 'nonce': request.csp_nonce}, status=status)


def start(request, exam):
    host, app = gitlab_for(exam.course)
    if app is None:
        return problem(request, 'Sign-in has not been set up for this course. '
                                'Please tell your instructor.', 503)
    if request.method != 'POST':
        return render(request, 'exams/signin.html', {'exam': exam, 'host': host,
                                                     'nonce': request.csp_nonce})
    verifier = secrets.token_urlsafe(48)
    pending = {'state': secrets.token_urlsafe(32), 'verifier': verifier,
               'exam': str(exam.public_id), 'at': int(timezone.now().timestamp())}
    request.session[SESSION_KEY] = pending
    pkce = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=')
    return HttpResponseRedirect('https://%s/oauth/authorize?%s' % (host, urlencode({
        'client_id': app.client_id, 'response_type': 'code', 'scope': 'read_user',
        'redirect_uri': request.build_absolute_uri(reverse('recorder:connect_callback')),
        'state': pending['state'], 'code_challenge': pkce.decode(),
        'code_challenge_method': 'S256'})))


def complete(request, pending):
    """Called by the shared callback once the state has been checked."""
    from athina_web.recorder.signin import fetch_account, match_student
    exam = get_object_or_404(Exam.objects.select_related('course'), public_id=pending['exam'])
    try:
        host, app = gitlab_for(exam.course)
        if app is None:
            raise SignInError('Sign-in has not been set up for this course.')
        account = fetch_account(host, app, request.GET['code'], pending['verifier'],
                                request.build_absolute_uri(reverse('recorder:connect_callback')))
        student = match_student(exam.course, host, account, notice=False)
    except SignInError as error:
        return problem(request, str(error), 403)
    signed_in = dict(request.session.get(SIGNED_IN, {}))
    signed_in[str(exam.course_id)] = [student.pk, int(timezone.now().timestamp())]
    request.session.cycle_key()
    request.session[SIGNED_IN] = signed_in
    return redirect('exams:take', public_id=exam.public_id)
