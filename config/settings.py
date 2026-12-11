"""Settings for CB Elite — Brokerage Portal.

Development defaults are safe for local use. Production values come from the
environment (see .env.example). The brokerage dashboard uses a custom user
model, SQLite for the pilot, and server-rendered Django templates.
"""
from pathlib import Path

from dotenv import load_dotenv
import os

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / '.env')


def env_bool(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {'1', 'true', 'yes', 'on'}


DEBUG = env_bool('DEBUG', True)
TECH_ADMIN_ENABLED = env_bool('TECH_ADMIN_ENABLED')

# Temporary pilot visibility switches. These sections are built but held back
# until the brokerage is ready for them. Set the matching flag to true to show
# the section again; URLs are blocked while the flag is false.
PORTAL_SHOW_WORKSPACE_TABS = env_bool('PORTAL_SHOW_WORKSPACE_TABS', False)
PORTAL_SHOW_COMPANY_SETTINGS = env_bool('PORTAL_SHOW_COMPANY_SETTINGS', False)
PORTAL_SHOW_TASK_TEMPLATES = env_bool('PORTAL_SHOW_TASK_TEMPLATES', False)
PORTAL_SHOW_ESIGNATURES = env_bool('PORTAL_SHOW_ESIGNATURES', False)
SECRET_KEY = os.environ.get(
    'SECRET_KEY', 'dev-only-insecure-key-change-me-before-any-deployment'
)
ALLOWED_HOSTS = [h.strip() for h in os.environ.get(
    'ALLOWED_HOSTS', '127.0.0.1,localhost,testserver'
).split(',') if h.strip()]
CSRF_TRUSTED_ORIGINS = [o.strip() for o in os.environ.get(
    'CSRF_TRUSTED_ORIGINS', ''
).split(',') if o.strip()]

INSTALLED_APPS = [
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'django.contrib.admin' if TECH_ADMIN_ENABLED else 'django.contrib.admin.apps.SimpleAdminConfig',
    'core',
    'accounts',
    'agents',
    'company',
    'transactions',
    'contacts',
    'billing',
    'esignatures',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'accounts.middleware.AgentAccountAccessMiddleware',
    'core.middleware.HideUnfinishedSectionsMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
    'esignatures.middleware.RedactSigningTokenFromRequestLogs',
]

ROOT_URLCONF = 'config.urls'
WSGI_APPLICATION = 'config.wsgi.application'
ASGI_APPLICATION = 'config.asgi.application'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'debug': DEBUG,
            'context_processors': [
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'core.context_processors.portal',
            ],
        },
    },
]

DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.sqlite3',
        'NAME': BASE_DIR / os.environ.get('DB_PATH', 'db.sqlite3'),
        # IMMEDIATE transactions serialise writers on SQLite. select_for_update()
        # is not a row lock on SQLite, so financial services also use
        # constraints and conditional updates (see billing/services.py).
        'OPTIONS': {
            'timeout': 20,
            'transaction_mode': 'IMMEDIATE',
        },
    }
}

AUTH_USER_MODEL = 'accounts.User'
AUTHENTICATION_BACKENDS = ['accounts.backends.CaseInsensitiveEmailBackend']

AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator'},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

LANGUAGE_CODE = 'en-ca'
TIME_ZONE = 'America/Winnipeg'
USE_I18N = True
USE_TZ = True
DATE_FORMAT = 'M j, Y'
SHORT_DATE_FORMAT = 'M j, Y'

STATIC_URL = '/static/'
STATICFILES_DIRS = [BASE_DIR / 'static']
STATIC_ROOT = BASE_DIR / 'staticfiles'

# Uploaded and completed signing PDFs stay outside the web root. There is no
# media route; esignatures views authorise every download.
PRIVATE_MEDIA_ROOT = BASE_DIR / os.environ.get('PRIVATE_MEDIA_ROOT', 'private_media')

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'filters': {
        'redact_signing_tokens': {
            '()': 'esignatures.log_filters.RedactSigningTokenFilter',
        },
    },
    'handlers': {
        'redacted_django_server': {
            'class': 'logging.StreamHandler',
            'filters': ['redact_signing_tokens'],
        },
    },
    'loggers': {
        'django.server': {
            'handlers': ['redacted_django_server'],
            'level': 'INFO',
            'propagate': False,
        },
    },
}
LOGIN_URL = '/admin-login/'
LOGIN_REDIRECT_URL = '/'
LOGOUT_REDIRECT_URL = '/admin-login/'
SESSION_COOKIE_HTTPONLY = True
CSRF_COOKIE_HTTPONLY = False
SESSION_COOKIE_SAMESITE = 'Lax'
if env_bool('TRUST_X_FORWARDED_PROTO'):
    SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
# Trust forwarded client IPs only when the proxy is explicitly configured to
# sanitise X-Forwarded-For. Otherwise REMOTE_ADDR is recorded.
TRUST_X_FORWARDED_FOR = env_bool('TRUST_X_FORWARDED_FOR')

# Pilot-only agent password policy (letters or numbers). Flagged for security
# review in REQUIREMENTS.md. The older *_DIGITS env names are still read so an
# existing deployment .env keeps working until it is updated.
AGENT_PASSWORD_MIN_LENGTH = int(os.environ.get(
    'AGENT_PASSWORD_MIN_LENGTH', os.environ.get('AGENT_PASSWORD_MIN_DIGITS', '4')
))
AGENT_PASSWORD_MAX_LENGTH = int(os.environ.get(
    'AGENT_PASSWORD_MAX_LENGTH', os.environ.get('AGENT_PASSWORD_MAX_DIGITS', '12')
))
LOGIN_FAILURE_LIMIT = int(os.environ.get('LOGIN_FAILURE_LIMIT', '5'))
LOGIN_LOCKOUT_MINUTES = int(os.environ.get('LOGIN_LOCKOUT_MINUTES', '15'))

if not DEBUG:
    SECURE_SSL_REDIRECT = env_bool('SECURE_SSL_REDIRECT', False)
    SESSION_COOKIE_SECURE = env_bool('SESSION_COOKIE_SECURE', False)
    CSRF_COOKIE_SECURE = env_bool('CSRF_COOKIE_SECURE', False)
    SECURE_HSTS_SECONDS = int(os.environ.get('SECURE_HSTS_SECONDS', '0'))
    SECURE_CONTENT_TYPE_NOSNIFF = True
    SECURE_REFERRER_POLICY = 'same-origin'
    X_FRAME_OPTIONS = 'DENY'
