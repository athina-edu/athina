"""Response headers for pages that show, or lead to, student-written text."""
import functools
import secrets


def _harden(response, policy):
    response['Content-Security-Policy'] = policy
    # Not "no-referrer": browsers then send "Origin: null" with forms, which
    # Django's CSRF check refuses. Other sites still get no referrer.
    response['Referrer-Policy'] = 'same-origin'
    response['Cache-Control'] = 'no-store'
    response['X-Content-Type-Options'] = 'nosniff'
    return response


def instructor_page(view):
    """No inline scripts: even an escaping bug could not run student text."""
    @functools.wraps(view)
    def wrapped(request, *args, **kwargs):
        return _harden(view(request, *args, **kwargs), (
            "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "font-src 'self'; img-src 'self' data:; connect-src 'self'; "
            "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"))
    return wrapped


def standalone_page(view):
    """Student sign-in pages: nothing from other sites, no scripts at all.

    form-action is left out because browsers apply it to the redirect that
    follows the form, which goes to the course's GitLab.
    """
    @functools.wraps(view)
    def wrapped(request, *args, **kwargs):
        request.csp_nonce = secrets.token_urlsafe(16)
        return _harden(view(request, *args, **kwargs), (
            "default-src 'none'; style-src 'nonce-%s'; img-src 'self'; font-src 'self'; base-uri 'none'; frame-ancestors 'none'"
            % request.csp_nonce))
    return wrapped
