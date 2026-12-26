"""Signing in to the Athina extension itself, rather than to one recorder.

Works like signin.py (same callback, same code and verifier), but the answer covers
every course on that GitLab server the person is in. When the instructor's GitLab
application allows it, VS Code also gets GitLab's keys for cloning and pushing. Athina
passes those on and does not keep them.
"""
import hashlib
import io
import json
import os
import secrets
import zipfile

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.db.models import Q
from django.http import HttpResponse
from django.shortcuts import render
from django.utils import timezone

from athina_web.assignments.models import Course, Student

from . import signin
from .models import AppCode, GitLabApp
from .services import digest
from .work import extension_path

SCOPES = 'read_user write_repository'


def servers():
    """{GitLab host: the application to sign in with}. One that can clone comes first."""
    found = {}
    for app in GitLabApp.objects.order_by('-git_access', 'pk'):
        host = signin.gitlab_host(app.owner_id)
        if host:
            found.setdefault(host, app)
    return found


def download(request):
    """The extension, told which Athina it came from so that nobody has to type the address."""
    with open(extension_path(), 'rb') as file:
        package = io.BytesIO(file.read())
    with zipfile.ZipFile(package, 'a', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('extension/athina.json',
                         json.dumps({'origin': request.build_absolute_uri('/').rstrip('/')}))
    return HttpResponse(package.getvalue(), content_type='application/octet-stream', headers={
        'Content-Disposition': 'attachment; filename="athina.vsix"', 'Cache-Control': 'no-store'})


def start(request, params):
    """Without a challenge: the page that explains the extension. With one: sign in."""
    challenge, choices = params.get('c', ''), servers()
    if not signin._CHALLENGE.fullmatch(challenge):
        return render(request, 'recorder/app_setup.html', {
            'nonce': request.csp_nonce})
    if not choices:
        return signin._problem(request, 'GitLab sign-in has not been set up in Athina yet. '
                                        'Please tell your instructor.', 503)
    host = params.get('h') or next(iter(choices))
    if request.method == 'GET' or host not in choices:
        return render(request, 'recorder/app_connect.html', {
            'challenge': challenge, 'nonce': request.csp_nonce,
            'servers': list(choices),
            'git_access': any(app.git_access for app in choices.values())})
    app = choices[host]
    return signin.go_to_gitlab(request, host, app, {'challenge': challenge, 'app': app.pk, 'host': host},
                               SCOPES if app.git_access else 'read_user')


def finish(request, pending):
    app = GitLabApp.objects.filter(pk=pending['app']).first()
    if app is None:
        return signin._problem(request, 'GitLab sign-in was changed in the meantime. Please start again.')
    host, granted = pending['host'], {}
    try:
        account = signin.fetch_account(host, app, request.GET['code'], pending['verifier'],
                                       signin._redirect_uri(request), granted if app.git_access else None)
        if not enrol(host, account):
            raise signin.SignInError(
                'The GitLab account "%s" is not on the roster of any course in Athina. If this is the '
                'wrong account, sign out of GitLab and try again; otherwise contact your instructor.'
                % account['username'])
    except signin.SignInError as error:
        return signin._problem(request, str(error), 403)
    code = secrets.token_urlsafe(24)
    AppCode.objects.create(
        gitlab_host=host, gitlab_user_id=account['id'], gitlab_username=account['username'][:255], app=app,
        code_hash=digest(code), challenge=pending['challenge'],
        sealed=seal(code, git_keys(granted)) if granted else None,
        expires_at=timezone.now() + signin.CODE_LIFETIME)
    return render(request, 'recorder/connect_done.html', {
        'code': code, 'username': account['username'], 'nonce': request.csp_nonce})


def enrol(host, account):
    """Link the account to its roster entry in every course on this GitLab server.
    Returns how many there are."""
    username = account['username']
    email = (account.get('email') or '') if account.get('confirmed_at') else ''
    match = (Q(gitlab_username__iexact=username)
             | Q(recorder_identity__gitlab_host=host, recorder_identity__gitlab_user_id=account['id']))
    if email:
        match |= Q(email__iexact=email)
    count = 0
    for course in Course.objects.filter(pk__in=Student.objects.filter(match).values('course')):
        if signin.gitlab_host(course.owner) != host:
            continue
        try:
            signin.match_student(course, host, account, notice=False)
            count += 1
        except signin.SignInError:
            continue  # ambiguous, or someone else is connected: not this person's to see
    return count


def git_keys(granted):
    """What VS Code needs from GitLab's answer."""
    seconds = granted.get('expires_in')
    return {'access': granted.get('access_token'), 'refresh': granted.get('refresh_token'),
            'seconds': seconds if type(seconds) is int else 7200}


def _cipher(code):
    return AESGCM(hashlib.sha256(b'athina-app-code:' + code.encode()).digest())


def seal(code, keys):
    nonce = os.urandom(12)
    return nonce + _cipher(code).encrypt(nonce, json.dumps(keys).encode(), None)


def unseal(code, sealed):
    sealed = bytes(sealed)
    return json.loads(_cipher(code).decrypt(sealed[:12], sealed[12:], None))
