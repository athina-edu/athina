from datetime import datetime, timezone

from django import template
from django.utils.timezone import localtime

register = template.Library()


@register.filter
def duration(ms):
    minutes = round((ms or 0) / 60000)
    return '%d h %02d min' % divmod(minutes, 60) if minutes >= 60 else '%d min' % minutes


@register.filter
def ms_datetime(ms):
    try:
        return localtime(datetime.fromtimestamp(ms / 1000, tz=timezone.utc))
    except (OverflowError, ValueError, OSError, TypeError):
        return None  # a made-up clock in an uploaded log
