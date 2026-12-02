from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from django.conf import settings
from django.utils import timezone


def learner_today(user):
    """Calendar deadlines and validity use the learner's configured timezone."""
    try:
        zone = ZoneInfo(user.timezone or settings.TIME_ZONE)
    except (ZoneInfoNotFoundError, ValueError):
        zone = ZoneInfo('UTC')
    return timezone.localdate(timezone=zone)
