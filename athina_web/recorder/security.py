"""Response headers for pages that show, or lead to, student-written text."""
import functools
import secrets

_CDN_STYLE = 'https://stackpath.bootstrapcdn.com https://maxcdn.bootstrapcdn.com'
_CDN_SCRIPT = ('https://code.jquery.com https://cdnjs.cloudflare.com '
               'https://stackpath.bootstrapcdn.com')


def _harden(response, policy):
    response['Content-Security-Policy'] = policy
    response['Referrer-Policy'] = 'no-referrer'
    response['Cache-Control'] = 'no-store'
    response['X-Content-Type-Options'] = 'nosniff'
    return response


def instructor_page(view):
    """No inline scripts: even an escaping bug could not run student text."""
    @functools.wraps(view)
    def wrapped(request, *args, **kwargs):
        return _harden(view(request, *args, **kwargs), (
            "default-src 'none'; script-src 'self' %s; style-src 'self' 'unsafe-inline' %s; "
            "font-src https://maxcdn.bootstrapcdn.com; img-src 'self' data:; connect-src 'self'; "
            "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
            % (_CDN_SCRIPT, _CDN_STYLE)))
    return wrapped


def standalone_page(view):
    """Student sign-in pages: nothing external, no scripts at all.

    form-action is left out because browsers apply it to the redirect that
    follows the form, which goes to the course's GitLab.
    """
    @functools.wraps(view)
    def wrapped(request, *args, **kwargs):
        request.csp_nonce = secrets.token_urlsafe(16)
        return _harden(view(request, *args, **kwargs), (
            "default-src 'none'; style-src 'nonce-%s'; base-uri 'none'; frame-ancestors 'none'"
            % request.csp_nonce))
    return wrapped
