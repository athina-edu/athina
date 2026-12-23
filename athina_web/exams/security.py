"""Response headers. Exam pages load nothing from other sites."""
import functools

from athina_web.recorder.security import _harden, standalone_page  # noqa: F401


def exam_page(view):
    """The page students work in. WebAssembly is for the face analysis, which
    runs in the browser; connect-src keeps everything it sees on this server."""
    @functools.wraps(view)
    def wrapped(request, *args, **kwargs):
        response = _harden(view(request, *args, **kwargs), (
            "default-src 'none'; script-src 'self' 'wasm-unsafe-eval'; style-src 'self'; font-src 'self'; "
            "img-src 'self' blob:; media-src 'self' blob:; connect-src 'self'; "
            "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"))
        response['Permissions-Policy'] = ('camera=(self), display-capture=(self), '
                                          'fullscreen=(self), microphone=(), geolocation=()')
        return response
    return wrapped


def staff_page(view):
    @functools.wraps(view)
    def wrapped(request, *args, **kwargs):
        return _harden(view(request, *args, **kwargs), (
            "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "font-src 'self'; img-src 'self' data:; media-src 'self'; connect-src 'self'; "
            "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"))
    return wrapped
