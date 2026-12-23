import functools
import hashlib
from pathlib import Path

from django import template
from django.conf import settings
from django.templatetags.static import static

register = template.Library()

ASSETS = Path(settings.BASE_DIR) / 'athina_web/static/athinaweb/exams'


@functools.lru_cache(maxsize=1)
def asset_version():
    digest = hashlib.sha256()
    for path in sorted([*ASSETS.glob('*.js'), *ASSETS.glob('*.css')]):
        digest.update(path.name.encode() + path.read_bytes())
    return digest.hexdigest()[:12]


@register.simple_tag
def exam_asset(name):
    """Address of a script or style that changes with the code. Without it a browser
    can combine a new page with an old cached script. exam.js passes it on."""
    return '%s?v=%s' % (static('athinaweb/exams/' + name), asset_version())


@register.filter
def clock(seconds):
    """75 -> 1:15"""
    hours, rest = divmod(int(seconds or 0), 3600)
    minutes, seconds = divmod(rest, 60)
    return '%d:%02d:%02d' % (hours, minutes, seconds) if hours else '%d:%02d' % (minutes, seconds)


@register.filter
def lasted(ms):
    if not ms:
        return ''
    return '%.1f s' % (ms / 1000) if ms < 60000 else clock(ms / 1000) + ' min'


@register.filter
def explain(detail):
    """Event details in words. Values were filtered when they arrived."""
    parts = []
    for key, text in (('question', 'question %s'), ('direction', 'to the %s'), ('count', '%s times'),
                      ('reason', '%s'), ('key', '%s'), ('prompt', 'asked to: %s'),
                      ('away_seconds', 'after %s s away'), ('score', 'similarity %s')):
        if key in detail:
            value = detail[key]
            text = '%s' if key == 'direction' and value in ('up', 'down') else text
            parts.append(text % value)
    for number, letters in (detail.get('answers') or {}).items():
        parts.append('question %s: %s' % (number, letters or 'none'))
    return ', '.join(parts)


@register.filter
def get(mapping, key):
    return mapping.get(key, 0)
