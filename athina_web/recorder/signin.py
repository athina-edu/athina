"""Proves who is uploading: GitLab sign-in, matched against the course roster.

1. VS Code makes a random verifier and opens ``connect`` with its SHA-256.
2. The student reads the notice and signs in at GitLab.
3. GitLab tells Athina which account it was; it must match one roster student.
4. The browser hands a single-use code back to VS Code, which trades it plus the
   verifier for an upload-only key.

Binding the code to the verifier means a link sent to someone else cannot be
used to obtain a key in their name: the code only works in the VS Code that
started the sign-in, and it is only ever shown in the browser that finished it.
"""
import base64
import hashlib
import hmac
import logging
import re
import secrets
from datetime import timedelta
from urllib.parse import urlencode

import requests
from django.db import transaction
from django.http import HttpResponseRedirect
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods

from athina_web.accounts.models import UserProfile
from athina_web.assignments.models import Student

from .models import ConnectCode, GitLabApp, Identity, RecorderSettings
from .security import standalone_page
from .services import digest

log = logging.getLogger('athina_web.recorder')
CODE_LIFETIME = timedelta(minutes=5)
SIGN_IN_LIFETIME = 15 * 60
_CHALLENGE = re.compile(r'[0-9a-f]{64}')
SESSION_KEY = 'recorder_signin'


class SignInError(Exception):
    """A message that is safe and useful to show to the student."""


def gitlab_host(owner_id):
    profile = UserProfile.objects.filter(user_id=owner_id).first()
    host = re.sub(r'^https?://', '', (profile.gitlab_url if profile else '') or '').strip('/ ').lower()
    return host if re.fullmatch(r'[A-Za-z0-9.-]+(:\d+)?', host) else None


def gitlab_for(course):
    """(host, GitLabApp) for the course owner, or (None, None)."""
    app = GitLabApp.objects.filter(owner_id=course.owner).first()
    host = gitlab_host(course.owner)
    return (host, app) if app and host else (None, None)


def save_gitlab_app(owner_id, client_id, secret, git_access=False, origin=''):
    """Store the sign-in application. An empty secret keeps the saved one.
    Returns what is wrong, or ''."""
    client_id, secret = client_id.strip(), secret.strip()
    app = GitLabApp.objects.filter(owner_id=owner_id).first()
    if not client_id and not secret and app is None:
        return ''
    if not client_id:
        return 'The Application ID is missing.'
    if max(len(client_id), len(secret)) > 255:
        return 'The Application ID or secret is too long.'
    if not secret and (app is None or app.client_id != client_id):
        return 'A new Application ID needs its secret too.'
    GitLabApp.objects.update_or_create(owner_id=owner_id, defaults={
        'client_id': client_id, 'client_secret': secret or app.client_secret,
        'git_access': git_access, 'origin': origin})
    return ''


def _problem(request, message, status=400):
    return render(request, 'recorder/connect_error.html',
                  {'message': message, 'nonce': request.csp_nonce}, status=status)


@standalone_page
@require_http_methods(['GET', 'POST'])
def connect(request):
    params = request.POST if request.method == 'POST' else request.GET
    if 'a' not in params:
        from .appsignin import start
        return start(request, params)
    public_id, challenge = params.get('a', ''), params.get('c', '')
    if not re.fullmatch(r'[0-9a-fA-F-]{36}', public_id) or not _CHALLENGE.fullmatch(challenge):
        return _problem(request, 'Open this page with the "Connect to Athina" command in VS Code.')
    config = RecorderSettings.objects.select_related('assignment__course').filter(
        public_id=public_id).first()
    if config is None or not config.accepting or config.assignment.course is None:
        return _problem(request, 'The recorder is not in use for this assignment.', 404)
    host, app = gitlab_for(config.assignment.course)
    if app is None:
        return _problem(request, 'GitLab sign-in has not been set up for this course. '
                                 'Please tell your instructor.', 503)

    if request.method == 'GET' or params.get('agree') != 'yes':
        return render(request, 'recorder/connect.html', {
            'config': config, 'host': host, 'challenge': challenge,
            'nonce': request.csp_nonce, 'missing': request.method == 'POST'})

    return go_to_gitlab(request, host, app, {'challenge': challenge, 'config': config.pk})


def go_to_gitlab(request, host, app, pending, scope='read_user'):
    """Remember what this sign-in is for and send the browser to GitLab."""
    verifier = secrets.token_urlsafe(48)
    pending = {**pending, 'state': secrets.token_urlsafe(32), 'verifier': verifier,
               'at': int(timezone.now().timestamp())}
    request.session[SESSION_KEY] = pending
    pkce = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=')
    return HttpResponseRedirect('https://%s/oauth/authorize?%s' % (host, urlencode({
        'client_id': app.client_id, 'response_type': 'code', 'scope': scope,
        'redirect_uri': _redirect_uri(request), 'state': pending['state'],
        'code_challenge': pkce.decode(), 'code_challenge_method': 'S256'})))


def _redirect_uri(request):
    return request.build_absolute_uri(reverse('recorder:connect_callback'))


@standalone_page
@require_GET
def connect_callback(request):
    pending = request.session.pop(SESSION_KEY, None)
    if (not pending or not hmac.compare_digest(pending['state'].encode(),
                                               request.GET.get('state', '').encode())
            or timezone.now().timestamp() - pending['at'] > SIGN_IN_LIFETIME):
        return _problem(request, 'This sign-in has expired. Start again from VS Code, or from '
                                 'the exam link.')
    if not request.GET.get('code'):
        return _problem(request, 'GitLab did not complete the sign-in. Please start again.')
    if 'exam' in pending:
        from athina_web.exams.signin import complete
        return complete(request, pending)
    if 'app' in pending:
        from .appsignin import finish
        return finish(request, pending)
    config = get_object_or_404(RecorderSettings.objects.select_related('assignment__course'),
                               pk=pending['config'])
    course = config.assignment.course
    if course is None or not config.accepting:
        return _problem(request, 'The recorder is not in use for this assignment.', 404)
    try:
        host, app = gitlab_for(course)
        if app is None:
            raise SignInError('GitLab sign-in has not been set up for this course.')
        account = fetch_account(host, app, request.GET['code'], pending['verifier'],
                                _redirect_uri(request))
        student = match_student(course, host, account)
    except SignInError as error:
        return _problem(request, str(error), 403)

    code = secrets.token_urlsafe(24)
    ConnectCode.objects.create(code_hash=digest(code), challenge=pending['challenge'],
                               student=student, assignment=config.assignment,
                               expires_at=timezone.now() + CODE_LIFETIME)
    return render(request, 'recorder/connect_done.html', {
        'code': code, 'username': account['username'], 'config': config,
        'nonce': request.csp_nonce})


def fetch_account(host, app, code, verifier, redirect_uri, keep=None):
    """Ask GitLab who signed in. The GitLab token is dropped straight away, unless
    ``keep`` is a dict: then GitLab's answer goes in there and stays valid."""
    base = 'https://%s' % host
    try:
        # allow_redirects=False: the client secret goes to this host or nowhere.
        reply = requests.post(base + '/oauth/token', timeout=10, allow_redirects=False, data={
            'grant_type': 'authorization_code', 'client_id': app.client_id,
            'client_secret': app.client_secret, 'code': code,
            'redirect_uri': redirect_uri, 'code_verifier': verifier})
        granted = reply.json() if reply.status_code == 200 else {}
        token = granted.get('access_token')
        if not token:
            log.warning('GitLab refused a recorder sign-in (HTTP %s)', reply.status_code)
            raise SignInError('GitLab refused the sign-in. Please start again.')
        account = who_is(host, token)
        if keep is None:
            try:
                requests.post(base + '/oauth/revoke', timeout=5, allow_redirects=False, data={
                    'client_id': app.client_id, 'client_secret': app.client_secret, 'token': token})
            except requests.RequestException:
                pass  # it expires by itself within two hours
        else:
            keep.update(granted)
    except (requests.RequestException, ValueError) as error:
        raise SignInError('Could not reach GitLab. Try again in a moment.') from error
    return account


def who_is(host, token):
    """The GitLab account behind an access token."""
    reply = requests.get('https://%s/api/v4/user' % host, timeout=10, allow_redirects=False,
                         headers={'Authorization': 'Bearer %s' % token})
    account = reply.json() if reply.status_code == 200 else {}
    if (type(account.get('id')) is not int or not isinstance(account.get('username'), str)
            or account.get('state', 'active') != 'active'):
        raise SignInError('GitLab did not return a usable account.')
    return account


def match_student(course, host, account, notice=True):
    """The one roster student this GitLab account belongs to, or SignInError.

    ``notice`` says whether the student has just accepted the recorder's notice;
    signing in for an exam must not count as that.
    """
    username = account['username']
    # GitLab only fills `email` with an address the account has confirmed.
    email = (account.get('email') or '') if account.get('confirmed_at') else ''
    rejected = SignInError(
        'The GitLab account "%s" is not on the roster for %s. If this is the wrong account, '
        'sign out of GitLab and try again; otherwise contact your instructor.'
        % (username, course.name))
    with transaction.atomic():
        roster = Student.objects.select_for_update().filter(course=course)
        pinned = Identity.objects.select_related('student').filter(
            student__course=course, gitlab_host=host, gitlab_user_id=account['id']).first()
        if pinned is not None:
            student = pinned.student
        else:
            matches = list(roster.filter(gitlab_username__iexact=username)[:2])
            if not matches and email:
                matches = list(roster.filter(email__iexact=email)[:2])
            if len(matches) != 1:
                raise rejected
            student = matches[0]
            if Identity.objects.filter(student=student).exists():
                # Someone else already signed in as this student.
                log.warning('Recorder sign-in conflict for student %s', student.pk)
                raise SignInError('A different GitLab account is already connected for this '
                                  'student. Please contact your instructor.')
        accepted = {'notice_accepted_at': timezone.now()} if notice else {}
        Identity.objects.update_or_create(student=student, defaults={
            **accepted,
            'gitlab_host': host, 'gitlab_user_id': account['id'],
            'gitlab_username': username[:255],
            'email_matches': bool(email) and email.lower() == student.email.lower(),
            'connected_at': timezone.now()})
    return student
