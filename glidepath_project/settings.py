import os
import re
import warnings
from datetime import timedelta
from pathlib import Path

from cryptography.fernet import Fernet
from django.core.exceptions import ImproperlyConfigured

BASE_DIR = Path(__file__).resolve().parent.parent


# An empty or whitespace-only variable counts as unset, so compose files can pass
# every variable through with `${VAR:-}` and still get the defaults.
def _env(name: str) -> str:
    return os.environ.get(name, '').strip()


def _env_bool(name: str, default: bool) -> bool:
    value = _env(name).lower()
    if not value:
        return default
    if value in ('1', 'true', 'yes', 'on'):
        return True
    if value in ('0', 'false', 'no', 'off'):
        return False
    raise ImproperlyConfigured(f'{name} must be true or false, got {value!r}.')


def _env_int(name: str, default: int) -> int:
    value = _env(name)
    if not value:
        return default
    try:
        return int(value)
    except ValueError:
        raise ImproperlyConfigured(f'{name} must be a whole number, got {value!r}.') from None


def _env_list(name: str, default: str = '') -> list[str]:
    return [item.strip() for item in (_env(name) or default).split(',') if item.strip()]


# Every setting below has a development default, so `docker-compose up` needs no
# environment. A real deployment sets GLIDEPATH_DEBUG=false, which makes the
# secret key and allowed hosts mandatory. See .env.example.
DEBUG = _env_bool('GLIDEPATH_DEBUG', True)

SECRET_KEY = _env('GLIDEPATH_SECRET_KEY')
if not SECRET_KEY:
    if not DEBUG:
        raise ImproperlyConfigured('GLIDEPATH_SECRET_KEY must be set when GLIDEPATH_DEBUG is false.')
    SECRET_KEY = 'django-insecure-replace-this'

# Fernet keys that encrypt stored secrets (OIDC client secrets, market-data API
# keys) at rest; see glidepath_app/encryption.py. Comma-separated: the first key
# encrypts and every key decrypts, so you rotate by putting a new key first and
# running `manage.py reencrypt_secrets`. Kept separate from SECRET_KEY, which
# signs sessions and may rotate without making stored secrets unreadable.
#
# Production refuses to start without it. A missing key leaves two bad choices,
# storing plaintext or encrypting under a public key, and the app can't check
# whether secrets exist before the database is up, so the key is simply
# required, like SECRET_KEY. Development falls back to a public, fixed key and
# logs a warning on first use, so runserver and the tests need no setup.
ENCRYPTION_KEYS = _env_list('GLIDEPATH_ENCRYPTION_KEY')
if not ENCRYPTION_KEYS and not DEBUG:
    raise ImproperlyConfigured(
        'GLIDEPATH_ENCRYPTION_KEY must be set when GLIDEPATH_DEBUG is false. Generate one with: '
        'python3 -c "import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())"'
    )


def _check_encryption_keys(keys: list[str]) -> None:
    for position, key in enumerate(keys, start=1):
        try:
            Fernet(key)
        except ValueError:
            # `from None` keeps the key itself out of the traceback.
            raise ImproperlyConfigured(
                f'GLIDEPATH_ENCRYPTION_KEY entry {position} is not a valid key: it must be '
                '32 random bytes in URL-safe base64 (see .env.example).'
            ) from None


_check_encryption_keys(ENCRYPTION_KEYS)

# Development defaults to loopback only. Never default to '*': an open host list
# invites Host-header injection and DNS rebinding. LAN access is opt-in by
# listing the host names or IPs here.
ALLOWED_HOSTS = _env_list('GLIDEPATH_ALLOWED_HOSTS', 'localhost,127.0.0.1,[::1]' if DEBUG else '')
if not ALLOWED_HOSTS and not DEBUG:
    raise ImproperlyConfigured('GLIDEPATH_ALLOWED_HOSTS must be set when GLIDEPATH_DEBUG is false.')

# The public URL of this site, scheme included and no trailing slash, for
# example https://glidepath.example.com. The OIDC redirect_uri and the
# bookmarklet submit URL are built from it, never from the request's Host
# header (ADR-0008). Development falls back to the request's host when it is
# unset; with GLIDEPATH_DEBUG=false, OIDC sign-in and the bookmarklet page
# refuse to run until it is set.
BASE_URL = _env('GLIDEPATH_BASE_URL').rstrip('/')
if BASE_URL and not re.fullmatch(r'https?://[^/?#\s]+', BASE_URL):
    raise ImproperlyConfigured(
        'GLIDEPATH_BASE_URL must be a scheme and host with no path, for example '
        f'https://glidepath.example.com, got {BASE_URL!r}.'
    )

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
# only through the proxy (docker-compose.yml binds it to 127.0.0.1 by default).
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')

INSTALLED_APPS = [
    # ADR-0008: Django's auth framework with glidepath_app.User as the user
    # model. No PermissionsMixin and no Django admin.
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.staticfiles',
    'django.contrib.humanize',
    # Login throttling (ADR-0008); attempts live in the database.
    'axes',
    'glidepath_app',
]

AUTH_USER_MODEL = 'glidepath_app.User'

# Axes checks lockouts first; ModelBackend checks the password and refuses
# disabled users (User.is_active is `not disabled`).
AUTHENTICATION_BACKENDS = [
    'axes.backends.AxesStandaloneBackend',
    'django.contrib.auth.backends.ModelBackend',
]

LOGIN_URL = 'login'
LOGIN_REDIRECT_URL = 'home'

AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
     'OPTIONS': {'min_length': 8}},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

# django-axes: five failed local sign-ins for one username from one client IP
# (an IPv6 client counts as its /64) lock that pair out for 15 minutes. A
# success resets the count. On top of that, AXES_USERNAME_FAILURE_LIMIT
# failures for one username from any address in AXES_USERNAME_WINDOW lock the
# username out until the window holds fewer (glidepath_app.throttle). Admins
# clear both early with `manage.py axes_reset_username <username>`.
AXES_FAILURE_LIMIT = 5
AXES_COOLOFF_TIME = timedelta(minutes=15)
AXES_LOCKOUT_PARAMETERS = [['username', 'ip_address']]
AXES_RESET_ON_SUCCESS = True
AXES_HANDLER = 'glidepath_app.throttle.ThrottleHandler'
AXES_USERNAME_FAILURE_LIMIT = 50
AXES_USERNAME_WINDOW = timedelta(hours=1)
# The per-username window reads axes' failure log; the handler keeps only the
# last AXES_USERNAME_WINDOW of it.
AXES_ENABLE_ACCESS_FAILURE_LOG = True
# Axes stores each failed request's POST data; mask every password field.
# ('password' itself is always masked.)
AXES_SENSITIVE_PARAMETERS = [
    'username', 'ip_address',
    'current_password', 'old_password', 'new_password1', 'new_password2',
    'csrfmiddlewaretoken',
]
# The lockout page is the login page with the same message as any other
# failure, so it reveals nothing about which usernames exist.
AXES_LOCKOUT_CALLABLE = 'glidepath_app.auth.lockout_response'
AXES_CLIENT_IP_CALLABLE = 'glidepath_app.auth.client_ip'
# Axes logs every failed attempt and lockout. Its lines name the client IP and
# path, never the username (CLAUDE.md, "Logging rule"); the IP shows whether
# GLIDEPATH_TRUSTED_PROXY_COUNT is right.
AXES_CLIENT_STR_CALLABLE = 'glidepath_app.auth.client_str'
AXES_VERBOSE = False
AXES_DISABLE_ACCESS_LOG = True

# How many reverse proxies in front of the app append to X-Forwarded-For. The
# client IP that login throttling uses is the address the outermost of them
# saw. 0 (the default) uses the connection's address, which behind a proxy is
# the proxy for everyone: lockouts then apply per username from any address.
# Set it to the real count; a count that is too high lets a client choose
# its own IP by sending the header.
TRUSTED_PROXY_COUNT = _env_int('GLIDEPATH_TRUSTED_PROXY_COUNT', 0)

# Days a bookmarklet import token stays valid after it is created (#104).
IMPORT_TOKEN_DAYS = _env_int('GLIDEPATH_IMPORT_TOKEN_DAYS', 90)
if not 1 <= IMPORT_TOKEN_DAYS <= 365:
    raise ImproperlyConfigured('GLIDEPATH_IMPORT_TOKEN_DAYS must be between 1 and 365.')

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    # Serves /static/ in every mode (runserver only does so with DEBUG on). It
    # sits before the auth middleware so static files never need a login.
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    # Validates the {% csrf_token %} every POST form already renders. The
    # token-authenticated bookmarklet endpoint stays @csrf_exempt. Same-origin
    # POSTs behind the HTTPS proxy pass Django's Origin check because
    # SECURE_PROXY_SSL_HEADER (above) makes request.scheme match the Origin.
    'django.middleware.csrf.CsrfViewMiddleware',
    # request.user, reloaded on every request: a disabled or deleted user is
    # signed out, and role changes apply at once.
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    # Every view needs a signed-in user unless it is marked
    # @login_not_required (login, OIDC, bookmarklet submit, /healthz).
    'django.contrib.auth.middleware.LoginRequiredMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
    # Last, as django-axes requires.
    'axes.middleware.AxesMiddleware',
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
        'NAME': _env('GLIDEPATH_DB_PATH') or BASE_DIR / 'db.sqlite3',
        'OPTIONS': {
            # Seconds a writer waits for a lock before "database is locked".
            'timeout': 20,
            # Write-ahead logging lets reads run while a write is in progress.
            # The mode is stored in the database file; back it up with
            # `sqlite3 <db> ".backup <dest>"`, not cp (see README).
            'init_command': 'PRAGMA journal_mode=WAL;',
            # Start every transaction.atomic() block with BEGIN IMMEDIATE, so
            # it takes the write lock up front and waits up to `timeout` for
            # it. With the default deferred BEGIN, a transaction that reads
            # and then writes fails at once with "database is locked" when
            # another writer got there first (SQLite skips the busy timeout
            # on a lock upgrade), which dropped parallel login-failure and
            # step-up counts. Raw sqlite3 connections (backup.py) aren't
            # affected.
            'transaction_mode': 'IMMEDIATE',
        },
    }
}

STATIC_URL = 'static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'
# collectstatic also writes a gzipped copy of each file, which WhiteNoise serves
# to browsers that accept it. Not the Manifest variant: hashed file names would
# make any {% static %} reference to a missing file a 500 with DEBUG off, and
# chart.min.js points at a source map that isn't shipped.
STORAGES = {
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
    'staticfiles': {'BACKEND': 'whitenoise.storage.CompressedStaticFilesStorage'},
}
# The production image runs collectstatic at build time and sets
# GLIDEPATH_STATIC_COLLECTED=1, so it serves only the collected (and compressed)
# files. Everywhere else, including a source checkout bind-mounted with DEBUG
# off, WhiteNoise serves straight from the apps' static/ directories, so an
# empty or stale staticfiles/ in a checkout never hides a file. The marker is
# set by the image, not by .env.
WHITENOISE_USE_FINDERS = DEBUG or not _env_bool('GLIDEPATH_STATIC_COLLECTED', False)
# WhiteNoise warns on every start while STATIC_ROOT doesn't exist, which is the
# normal state outside the production image.
warnings.filterwarnings(
    'ignore', message=f'No directory at: {re.escape(str(STATIC_ROOT))}', category=UserWarning,
)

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
    SECURE_HSTS_SECONDS = _env_int('GLIDEPATH_HSTS_SECONDS', 0)

# ADR-0011: the household is in the Eastern time zone, and the database stores
# aware datetimes in UTC. The year rolls over at midnight Eastern. Application
# code uses timezone.now() and timezone.localdate(), never datetime.now().
# Migration 0033 converted the older naive America/Chicago rows to UTC.
TIME_ZONE = 'America/New_York'
USE_TZ = True

# Tests treat Django's naive-datetime RuntimeWarning as an error on every run.
TEST_RUNNER = 'glidepath_project.test_runner.GlidepathTestRunner'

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
        # Failed sign-ins and lockouts (client IP and path only, see
        # AXES_CLIENT_STR_CALLABLE).
        'axes': {
            'handlers': ['console'],
            'level': 'WARNING',
            'propagate': False,
        },
    },
}
