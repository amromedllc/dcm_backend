import environ
from pathlib import Path
from celery.schedules import crontab

BASE_DIR = Path(__file__).resolve().parent.parent.parent

env = environ.Env()
environ.Env.read_env(BASE_DIR / '.env')

SECRET_KEY = env('SECRET_KEY')
DEBUG = env.bool('DEBUG', default=False)
APPEND_SLASH = False

if DEBUG:
    ALLOWED_HOSTS = env.list('ALLOWED_HOSTS', default=['localhost', '127.0.0.1'])
else:
    # No default in production — fail loudly at startup rather than silently
    # accepting requests for an unconfigured Host header.
    ALLOWED_HOSTS = env.list('ALLOWED_HOSTS')



CSRF_TRUSTED_ORIGINS = env.list('CSRF_TRUSTED_ORIGINS', default=['https://api.progressly.io'])

# Multi-tenant setup (django-tenants, schema-based isolation)
SHARED_APPS = [
    'django_tenants',
    'corsheaders',
    'unfold',
    'unfold.contrib.filters',
    'unfold.contrib.forms',
    'django.contrib.contenttypes',
    'django.contrib.auth',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'django.contrib.admin',
    # Platform shared apps
    'apps.tenants',
    'apps.accounts',
    # Platform-owned reference content, shared across every organization
    'apps.central_library',
    # Read-only mirror of the TherapyPMS source database
    'apps.legacy',
]

TENANT_APPS = [
    'django.contrib.contenttypes',
    # Clinical domain apps — each facility gets its own schema
    'apps.clients',
    'apps.programs',
    'apps.sessions',
    'apps.notes',
    'apps.behavior_plans',
    'apps.caregiver_portal',
    'apps.analytics',
    'apps.exports',
    'apps.integrations',
    'apps.notifications',
    'apps.training',
    'apps.audit',
]

INSTALLED_APPS = list(SHARED_APPS) + [
    app for app in TENANT_APPS if app not in SHARED_APPS
]

if DEBUG:
    INSTALLED_APPS += ['debug_toolbar']

TENANT_MODEL = 'tenants.Organization'
TENANT_DOMAIN_MODEL = 'tenants.Domain'
SHOW_PUBLIC_IF_NO_TENANT_FOUND = False

MIDDLEWARE = [
    'shared.request_logging.APIRequestLoggingMiddleware',
    'shared.middleware.TenantResolverMiddleware',
    'corsheaders.middleware.CorsMiddleware',
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

if DEBUG:
    MIDDLEWARE = ['debug_toolbar.middleware.DebugToolbarMiddleware'] + MIDDLEWARE
    INTERNAL_IPS = ['127.0.0.1']

ROOT_URLCONF = 'config.urls'
WSGI_APPLICATION = 'config.wsgi.application'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

# Database — schema-based multi-tenancy via django-tenants
if env("DB_NAME"):
    DATABASES = {
        "default": {
            "ENGINE": "django_tenants.postgresql_backend",
            "NAME": env("DB_NAME"),
            "USER": env("DB_USER"),
            "PASSWORD": env("DB_PASSWORD"),
            "HOST": env("DB_HOST"),
            "PORT": env("DB_PORT"),
            "CONN_MAX_AGE": 60,
        }
    }
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / "db.sqlite3",
        }
    }

DATABASE_ROUTERS = [
    'django_tenants.routers.TenantSyncRouter',
]

AUTH_USER_MODEL = 'accounts.User'

AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator'},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

JWT_SECRET_KEY = env('JWT_SECRET_KEY', default=SECRET_KEY)
JWT_ALGORITHM = 'HS256'
JWT_ACCESS_TOKEN_EXPIRE_MINUTES = env.int('JWT_ACCESS_TOKEN_EXPIRE_MINUTES', default=15)
JWT_REFRESH_TOKEN_EXPIRE_DAYS = env.int('JWT_REFRESH_TOKEN_EXPIRE_DAYS', default=7)
AUTH_SESSION_MAX_HOURS = env.int('AUTH_SESSION_MAX_HOURS', default=8)
if AUTH_SESSION_MAX_HOURS <= 0:
    from django.core.exceptions import ImproperlyConfigured
    raise ImproperlyConfigured('AUTH_SESSION_MAX_HOURS must be positive')

# TherapyPMS HTTP API (auth — encrypt → login; no direct DB password checks)
TPMS_API_BASE_URL = env('TPMS_API_BASE_URL', default='https://app.therapypms.com')
TPMS_API_TIMEOUT_SECONDS = env.int('TPMS_API_TIMEOUT_SECONDS', default=20)
# Shared with TPMS's Progressly assigned-session-note endpoint. Server-only.
TPMS_PROGRESSLY_SHARED_SECRET = env('TPMS_PROGRESSLY_SHARED_SECRET', default='')

# Shared secret for verifying inbound SSO hand-off JWTs from TherapyPMS (see
# apps.accounts.api.sso_login). Deliberately distinct from JWT_SECRET_KEY,
# which signs DCM's own session tokens — TPMS only ever needs to know this one.
TPMS_SSO_SECRET_KEY = env('TPMS_SSO_SECRET_KEY', default='')

# AI drafting (assessment builder). Any OpenAI-compatible chat-completions service works;
# the defaults point at NVIDIA's free developer API (key from build.nvidia.com).
# AI is used only when AI_ENABLED is true AND AI_API_KEY is set.
AI_API_BASE_URL = env('AI_API_BASE_URL', default='https://integrate.api.nvidia.com/v1')
# Master switch. When False, AI is refused by the server and its buttons are hidden in the web app.
AI_ENABLED = env.bool('AI_ENABLED', default=True)
AI_API_KEY = env('AI_API_KEY', default='')
AI_MODEL = env('AI_MODEL', default='nvidia/nemotron-3-super-120b-a12b')
AI_TIMEOUT_SECONDS = env.int('AI_TIMEOUT_SECONDS', default=60)

SUPPORT_EMAIL = env('SUPPORT_EMAIL', default='')

DOCUSEAL_BASE_URL = env('DOCUSEAL_BASE_URL')
DOCUSEAL_SSO_SECRET = env('DOCUSEAL_SSO_SECRET')
DOCUSEAL_WEBHOOK_SECRET = env('DOCUSEAL_WEBHOOK_SECRET', default='')

ZOOM_BACKEND_URL = env('ZOOM_BACKEND_URL', default='https://zoom-api.therapypms.com')
TELEHEALTH_SSO_SECRET_KEY = env('SSO_SECRET_KEY', default='')

LOGS_ACCESS_TOKEN = env('LOGS_ACCESS_TOKEN', default='61de7bdc0f7043c730765bd376358d243cf8ac83279d67ffa5989ad43f0760dc')

REDIS_URL = env('REDIS_URL', default='')

CELERY_BROKER_URL = REDIS_URL
CELERY_RESULT_BACKEND = REDIS_URL
CELERY_ACCEPT_CONTENT = ['json']
CELERY_TASK_SERIALIZER = 'json'
CELERY_RESULT_SERIALIZER = 'json'
CELERY_TIMEZONE = 'UTC'
CELERY_TASK_TRACK_STARTED = True
CELERY_TASK_TIME_LIMIT = 30 * 60  # 30 minutes max per task
CELERY_BEAT_SCHEDULE = {
    'staff-training-reminders': {
        'task': 'apps.training.tasks.send_training_reminders',
        'schedule': crontab(hour=8, minute=0),
    },
    'upcoming-appointment-reminders': {
        'task': 'apps.notifications.tasks.send_upcoming_appointment_reminders',
        'schedule': crontab(minute='*/5'),
    },
    'deactivate-expired-free-trials': {
        'task': 'apps.tenants.tasks.deactivate_expired_free_trials',
        'schedule': crontab(minute=0),
    },
}

STATIC_URL = '/static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'

MEDIA_URL = '/media/'
MEDIA_ROOT = BASE_DIR / 'media'

STORAGES = {
    'default': {
        'BACKEND': 'django.core.files.storage.FileSystemStorage',
    },
    'staticfiles': {
        'BACKEND': 'whitenoise.storage.CompressedManifestStaticFilesStorage',
    },
}

USE_S3 = env.bool('USE_S3', default=False)
AWS_ACCESS_KEY_ID = env('AWS_ACCESS_KEY_ID', default='')
if USE_S3:
    STORAGES['default'] = {'BACKEND': 'storages.backends.s3boto3.S3Boto3Storage'}
    AWS_SECRET_ACCESS_KEY = env('AWS_SECRET_ACCESS_KEY')
    AWS_STORAGE_BUCKET_NAME = env('AWS_STORAGE_BUCKET_NAME')
    AWS_S3_REGION_NAME = env('AWS_S3_REGION_NAME', default='us-east-1')
    AWS_S3_FILE_OVERWRITE = False
    AWS_DEFAULT_ACL = 'private'

# Client documents never use the publicly served MEDIA_ROOT or media URLs.
CLIENT_DOCUMENT_ROOT = BASE_DIR / 'private_documents'
STORAGES['client_documents'] = {
    'BACKEND': ('apps.clients.document_s3_storage.PrivateDocumentS3Storage' if USE_S3
                else 'apps.clients.document_storage.PrivateDocumentStorage'),
}

LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'UTC'
USE_I18N = True
USE_TZ = True

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

TENANT_BASE_DOMAIN = env('TENANT_BASE_DOMAIN')

# Public self-service demo signup (apps.tenants.public_signup) — see
# apps.tenants.captcha. REQUIRE_SIGNUP_CAPTCHA=false (the default) lets that
# endpoint accept signups on X-Signup-Key + rate limiting alone, with no
# Turnstile account configured yet. Flip to true once a real site exists.
TURNSTILE_SECRET_KEY = env('TURNSTILE_SECRET_KEY', default='')
REQUIRE_SIGNUP_CAPTCHA = env.bool('REQUIRE_SIGNUP_CAPTCHA', default=False)
SIGNUP_SALES_NOTIFICATION_EMAIL = env('SIGNUP_SALES_NOTIFICATION_EMAIL', default='sales@therapypms.com')

CORS_ALLOWED_ORIGINS = env.list(
    'CORS_ALLOWED_ORIGINS',
    default=[
        'http://localhost:3000',
        'http://127.0.0.1:3000',
        'http://localhost:5173',
        'http://127.0.0.1:5173',
        'https://app.progressly.io',
    ],
)

EMAIL_HOST = env('EMAIL_HOST', default='')
EMAIL_PORT = env.int('EMAIL_PORT', default=587)
EMAIL_HOST_USER = env('EMAIL_HOST_USER', default='')
EMAIL_HOST_PASSWORD = env('EMAIL_HOST_PASSWORD', default='')
EMAIL_USE_TLS = env.bool('EMAIL_USE_TLS', default=True)
EMAIL_USE_SSL = env.bool('EMAIL_USE_SSL', default=False)
EMAIL_TIMEOUT = env.int('EMAIL_TIMEOUT', default=15)
DEFAULT_FROM_EMAIL = env('DEFAULT_FROM_EMAIL', default='notifications@progressly.io')
SERVER_EMAIL = env('SERVER_EMAIL', default=DEFAULT_FROM_EMAIL)
EMAIL_DELIVERY_BACKEND = env(
    'EMAIL_BACKEND',
    default=(
        'django.core.mail.backends.smtp.EmailBackend'
        if EMAIL_HOST
        else 'django.core.mail.backends.console.EmailBackend'
    ),
)

EMAIL_BACKEND = 'shared.email_logging.LoggingEmailBackend'

# Base URL of the web app, used to build absolute links in outbound emails
# (e.g. the "View in Progressly" button on notification emails).
FRONTEND_BASE_URL = env('FRONTEND_BASE_URL', default='https://app.progressly.io')

FIREBASE_PROJECT_ID = env('FIREBASE_PROJECT_ID', default='')
FIREBASE_CLIENT_EMAIL = env('FIREBASE_CLIENT_EMAIL', default='')
FIREBASE_PRIVATE_KEY = env('FIREBASE_PRIVATE_KEY', default='')
FIREBASE_CREDENTIALS_JSON = env('FIREBASE_CREDENTIALS_JSON', default='')

# Sentry is a production-only dependency (requirements/production.txt);
# the import is deferred inside this block so local dev, which doesn't
# install it, never tries to import it.
if not DEBUG:
    SENTRY_DSN = env('SENTRY_DSN', default='')
    if SENTRY_DSN:
        import sentry_sdk
        from sentry_sdk.integrations.django import DjangoIntegration
        from sentry_sdk.integrations.celery import CeleryIntegration

        sentry_sdk.init(
            dsn=SENTRY_DSN,
            integrations=[DjangoIntegration(), CeleryIntegration()],
            traces_sample_rate=0.1,
            send_default_pii=False,
        )

if DEBUG:
    LOGGING = {
        'version': 1,
        'disable_existing_loggers': False,
        'handlers': {
            'console': {'class': 'logging.StreamHandler'},
            'ringbuffer': {'class': 'shared.log_buffer.RingBufferHandler'},
        },
        'loggers': {
            'django.db.backends': {
                'handlers': ['console'],
                'level': 'DEBUG',
            },
        },
        'root': {
            'handlers': ['console', 'ringbuffer'],
            'level': 'INFO',
        },
    }
else:
    LOGGING = {
        'version': 1,
        'disable_existing_loggers': False,
        'formatters': {
            'json': {
                'format': '{"time": "%(asctime)s", "level": "%(levelname)s", "name": "%(name)s", "message": "%(message)s"}',
            },
        },
        'handlers': {
            'console': {
                'class': 'logging.StreamHandler',
                'formatter': 'json',
            },
            # Backs GET /auth/admin/logs — see shared/log_buffer.py.
            'ringbuffer': {
                'class': 'shared.log_buffer.RingBufferHandler',
                'formatter': 'json',
            },
        },
        'root': {
            'handlers': ['console', 'ringbuffer'],
            'level': 'INFO',
        },
    }

# Audit extras must survive formatting in both development and production.
LOGGING.setdefault('formatters', {})['audit_json'] = {'()': 'shared.audit.AuditJSONFormatter'}
LOGGING['handlers']['audit_console'] = {
    'class': 'logging.StreamHandler', 'formatter': 'audit_json',
}
LOGGING.setdefault('loggers', {})['dcm.audit'] = {
    'handlers': ['audit_console', 'ringbuffer'], 'level': 'INFO', 'propagate': False,
}

UNFOLD = {
    'SITE_TITLE': 'DCM Admin',
    'SITE_HEADER': 'DCM Platform',
    'SITE_SUBHEADER': 'Data Collection & Management',
    'SITE_URL': '/',
    'SITE_ICON': None,
    'SITE_SYMBOL': 'monitoring',
    'SHOW_HISTORY': True,
    'SHOW_VIEW_ON_SITE': True,
    'THEME': 'dark',
    'COLORS': {
        'primary': {
            '50':  '240 253 250',
            '100': '204 251 241',
            '200': '153 246 228',
            '300': '94 234 212',
            '400': '45 212 191',
            '500': '20 184 166',
            '600': '13 148 136',
            '700': '15 118 110',
            '800': '17 94 89',
            '900': '19 78 74',
            '950': '4 47 46',
        },
    },
    'SIDEBAR': {
        'show_search': True,
        'show_all_applications': True,
        'navigation': [
            {
                'title': 'Platform',
                'items': [
                    {
                        'title': 'Organizations',
                        'icon': 'business',
                        'link': '/admin/tenants/organization/',
                    },
                    {
                        'title': 'Users',
                        'icon': 'people',
                        'link': '/admin/accounts/user/',
                    },
                ],
            },
            {
                'title': 'Clinical',
                'items': [
                    {
                        'title': 'Programs',
                        'icon': 'menu_book',
                        'link': '/admin/programs/program/',
                    },
                    {
                        'title': 'Targets',
                        'icon': 'track_changes',
                        'link': '/admin/programs/target/',
                    },
                    {
                        'title': 'Sessions',
                        'icon': 'assignment',
                        'link': '/admin/dcm_sessions/sessionrun/',
                    },
                    {
                        'title': 'Appointments',
                        'icon': 'calendar_month',
                        'link': '/admin/dcm_sessions/appointment/',
                    },
                    {
                        'title': 'Notes',
                        'icon': 'note_alt',
                        'link': '/admin/notes/lessonnote/',
                    },
                    {
                        'title': 'Note Templates',
                        'icon': 'description',
                        'link': '/admin/notes/notetemplate/',
                    },
                    {
                        'title': 'Behavior Plans',
                        'icon': 'psychology',
                        'link': '/admin/behavior_plans/behaviorinterventionplan/',
                    },
                    {
                        'title': 'Clients',
                        'icon': 'person',
                        'link': '/admin/clients/client/',
                    },
                    {
                        'title': 'Analytics',
                        'icon': 'bar_chart',
                        'link': '/admin/analytics/graphannotation/',
                    },
                ],
            },
        ],
    },
}
