"""Disposable synthetic SQLite suite; never reads .env or uses external services."""
from apps.notifications.tests.reminder_settings import *  # noqa: F403

INSTALLED_APPS = [*INSTALLED_APPS, 'apps.training']  # noqa: F405
MIGRATION_MODULES = {**MIGRATION_MODULES, 'training': None}  # noqa: F405
ROOT_URLCONF = 'apps.training.tests.urls'
