import os
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured

BASE_DIR = Path(__file__).resolve().parent.parent


def _env_bool(name: str, default: bool) -> bool:
    value = os.environ.get(name, '').strip().lower()
    if not value:
        return default
    if value in ('1', 'true', 'yes', 'on'):
        return True
    if value in ('0', 'false', 'no', 'off'):
        return False
    raise ImproperlyConfigured(f'{name} must be true or false, got {value!r}.')


def _env_list(name: str, default: str = '') -> list[str]:
    return [item.strip() for item in os.environ.get(name, default).split(',') if item.strip()]


# Every setting below has a development default, so `docker-compose up` needs no
# environment. A real deployment sets GLIDEPATH_DEBUG=false, which makes the
# secret key and allowed hosts mandatory. See .env.example.
DEBUG = _env_bool('GLIDEPATH_DEBUG', True)

SECRET_KEY = os.environ.get('GLIDEPATH_SECRET_KEY', '')
if not SECRET_KEY:
    if not DEBUG:
        raise ImproperlyConfigured('GLIDEPATH_SECRET_KEY must be set when GLIDEPATH_DEBUG is false.')
    SECRET_KEY = 'django-insecure-replace-this'

ALLOWED_HOSTS = _env_list('GLIDEPATH_ALLOWED_HOSTS', 'localhost,127.0.0.1' if DEBUG else '')
if not ALLOWED_HOSTS and not DEBUG:
    raise ImproperlyConfigured('GLIDEPATH_ALLOWED_HOSTS must be set when GLIDEPATH_DEBUG is false.')

# Full origins (scheme included) allowed to POST through the proxy, for example
# https://glidepath.example.com. Needed when the proxy's public host differs from
# the Host header Django sees.
CSRF_TRUSTED_ORIGINS = _env_list('GLIDEPATH_CSRF_TRUSTED_ORIGINS')

# Behind an HTTPS-terminating reverse proxy that forwards the original scheme in
# X-Forwarded-Proto (the deployment already relies on this for OAuth redirects).
# Without this, request.scheme is http, so request.build_absolute_uri() bakes an
# http:// URL into the bookmarklet and the cross-origin POST is blocked as mixed
# content. Only takes effect when the header is present (no-op for local http).
# Django trusts this header from any client, so the app port must be reachable
# only through the proxy (docker-compose.yml binds it to 127.0.0.1).
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')

INSTALLED_APPS = [
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.staticfiles',
    'django.contrib.humanize',
    'glidepath_app',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    # Validates the {% csrf_token %} every POST form already renders. The
    # token-authenticated bookmarklet endpoint stays @csrf_exempt. Same-origin
    # POSTs behind the HTTPS proxy pass Django's Origin check because
    # SECURE_PROXY_SSL_HEADER (above) makes request.scheme match the Origin.
    'django.middleware.csrf.CsrfViewMiddleware',
    'glidepath_app.middleware.AuthenticationMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'glidepath_project.urls'

TEMPLATES: list[dict] = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'glidepath_app.context_processors.users_context',
            ],
        },
    }
]

WSGI_APPLICATION = 'glidepath_project.wsgi.application'

DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.sqlite3',
        # Production points this at a volume outside the source tree.
        'NAME': os.environ.get('GLIDEPATH_DB_PATH') or BASE_DIR / 'db.sqlite3',
        # Seconds a writer waits for a lock before raising "database is locked".
        # glidepath_app.apps also switches the database to WAL journaling.
        'OPTIONS': {'timeout': 20},
    }
}

STATIC_URL = 'static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'

# Set on every response; harmless over plain http in development.
SESSION_COOKIE_HTTPONLY = True
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = 'DENY'

if not DEBUG:
    # Production is served over HTTPS (via the proxy), so cookies never travel
    # over plain http.
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    # HSTS is opt-in: once a browser sees it, the host is unreachable over http
    # until max-age expires, even if TLS later breaks. The proxy usually owns
    # HSTS; set GLIDEPATH_HSTS_SECONDS only if it does not.
    SECURE_HSTS_SECONDS = int(os.environ.get('GLIDEPATH_HSTS_SECONDS') or 0)

# Django 5.0 changed the USE_TZ default from False to True. This app stores and
# compares naive local datetimes (auto_now fields, datetime.now()), so keep the
# pre-5.0 behavior explicitly. Moving to timezone-aware datetimes is a deliberate
# later migration: it needs a data conversion for existing rows, not a flag flip.
USE_TZ = False

# Logging configuration for debugging
LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {
        'verbose': {
            'format': '[{levelname}] {asctime} {name}: {message}',
            'style': '{',
        },
        'simple': {
            'format': '[{levelname}] {name}: {message}',
            'style': '{',
        },
    },
    'handlers': {
        'console': {
            'class': 'logging.StreamHandler',
            'formatter': 'verbose',
        },
    },
    'loggers': {
        'glidepath_app': {
            'handlers': ['console'],
            'level': 'INFO',
            'propagate': True,
        },
        'django': {
            'handlers': ['console'],
            'level': 'INFO',
            'propagate': False,
        },
    },
}
