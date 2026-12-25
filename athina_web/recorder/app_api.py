"""What the Athina side bar in VS Code asks for. Reachable from the whole internet.

An app key shows one person their own repositories and the feedback they can already
read in them on GitLab. It cannot change anything in Athina. Cloning and pushing go
straight from VS Code to GitLab.
"""
import hashlib
import hmac
from datetime import timedelta

import requests
from django.db import transaction
from django.http import JsonResponse
from django.utils import timezone

from . import appsignin, signin
from . import work as listing
from .api import SMALL_BODY, _endpoint, _error, _json, _keyed
from .models import AppCode, AppKey
from .protocol import Invalid
from .services import digest

KEY_LIFETIME = timedelta(days=180)


def _signed_in(view):
    return _endpoint(SMALL_BODY)(_keyed(AppKey, 'app', view))


@_endpoint(SMALL_BODY)
def token(request):
    """Trade a single-use sign-in code plus the verifier for an app key."""
    try:
        body = _json(request)
    except Invalid as error:
        return _error(422, str(error))
    code, verifier = body.get('code'), body.get('verifier')
    if not isinstance(code, str) or not isinstance(verifier, str) or len(verifier) < 32:
        return _error(422, 'code and verifier are required')
    with transaction.atomic():
        found = (AppCode.objects.select_for_update()
                 .filter(code_hash=digest(code), expires_at__gt=timezone.now()).first())
        if found is None:
            return _error(403, 'this code is wrong or has expired')
        found.delete()  # single use, even when the verifier turns out to be wrong
        if hmac.compare_digest(hashlib.sha256(verifier.encode('utf-8', 'surrogatepass')).hexdigest(),
                               found.challenge):
            secret = AppKey.new_secret()
            AppKey.objects.create(
                gitlab_host=found.gitlab_host, gitlab_user_id=found.gitlab_user_id,
                gitlab_username=found.gitlab_username, app=found.app, token_hash=digest(secret),
                expires_at=timezone.now() + KEY_LIFETIME)
            return JsonResponse({
                'token': secret, 'user': found.gitlab_username, 'host': found.gitlab_host,
                'git': appsignin.unseal(code, found.sealed) if found.sealed else None})
    return _error(403, 'this code is wrong or has expired')


@_signed_in
def work(request, key, body):
    """Every repository this person has, by course, with how far grading is."""
    first = key.students().first()
    return JsonResponse({'user': key.gitlab_username, 'email': first.email if first else None, 'host': key.gitlab_host,
                         'version': listing.extension_version(), 'courses': listing.courses(key)})


@_signed_in
def feedback(request, key, body):
    """The issues and comments in one of this person's repositories."""
    if type(body.get('repo')) is not int:
        raise Invalid('bad repo')
    repo = listing.repo_for(key, body['repo'])
    if repo is None:
        return _error(404, 'not one of your repositories')
    return JsonResponse(listing.feedback(key, repo))


@_signed_in
def git(request, key, body):
    """Renew GitLab's short-lived key. Needs the application's secret, hence not done by
    VS Code itself. Also notices courses that were added since the last sign-in."""
    refresh = body.get('refresh')
    if not isinstance(refresh, str) or not 0 < len(refresh) < 500:
        raise Invalid('bad refresh key')
    app = key.app
    try:
        reply = requests.post('https://%s/oauth/token' % key.gitlab_host, timeout=10, allow_redirects=False, data={
            'grant_type': 'refresh_token', 'refresh_token': refresh, 'client_id': app.client_id,
            'client_secret': app.client_secret, 'redirect_uri': signin._redirect_uri(request)})
        granted = reply.json() if reply.status_code == 200 else {}
    except (requests.RequestException, ValueError):
        return _error(502, 'Athina could not reach GitLab')
    if not granted.get('access_token'):
        # 4xx: GitLab no longer accepts it. Anything else may be over in a minute.
        return (_error(403, 'sign in again') if 400 <= reply.status_code < 500
                else _error(502, 'GitLab did not answer properly'))
    try:
        account = signin.who_is(key.gitlab_host, granted['access_token'])
        if account['id'] == key.gitlab_user_id:
            appsignin.enrol(key.gitlab_host, account)
    except (requests.RequestException, ValueError, signin.SignInError):
        pass  # the new key still has to reach VS Code: the old one no longer works
    return JsonResponse(appsignin.git_keys(granted))


@_signed_in
def sign_out(request, key, body):
    key.revoked = True
    key.save(update_fields=['revoked'])
    return JsonResponse({'ok': True})
