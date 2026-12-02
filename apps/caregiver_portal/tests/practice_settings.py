"""Synthetic in-memory tests; no environment files, live services or shared DB."""
from apps.notifications.tests.reminder_settings import *  # noqa: F403

ROOT_URLCONF = 'apps.caregiver_portal.tests.practice_urls'
