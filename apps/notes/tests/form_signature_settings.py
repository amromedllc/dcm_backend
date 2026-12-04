"""Disposable SQLite; never imports production settings or environment files."""
from apps.notifications.tests.reminder_settings import *  # noqa: F403
ROOT_URLCONF = 'apps.notes.tests.form_signature_urls'
DOCUSEAL_BASE_URL = 'https://forms.example.test'
