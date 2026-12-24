from pathlib import Path
import os

BASE_DIR = Path(__file__).resolve().parent.parent

SECRET_KEY = os.environ.get(
    'DJANGO_SECRET_KEY',
    'django-insecure-ebrt-scheduler-kmio-2026-secret-key-salt'
)

DEBUG = os.environ.get('DJANGO_DEBUG', '1') == '1'

ALLOWED_HOSTS = [
    h.strip() for h in os.environ.get('ALLOWED_HOSTS', '*').split(',') if h.strip()
]

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    
    # EBRT Scheduler Apps
    'apps.core.apps.CoreConfig',
    'apps.patients.apps.PatientsConfig',
    'apps.scheduler.apps.SchedulerConfig',
    'apps.reports.apps.ReportsConfig',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'apps.core.middleware.InactivityLogoutMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'config.urls'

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
                'apps.core.context_processors.role_permissions',
            ],
        },
    },
]

WSGI_APPLICATION = 'config.wsgi.application'

DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.sqlite3',
        'NAME': BASE_DIR / 'db.sqlite3',
        'OPTIONS': {
            'timeout': 30,
        },
    }
}

AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator', 'OPTIONS': {'min_length': 4}},
]

LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'Asia/Kolkata'
USE_I18N = True
USE_TZ = True

URL_PREFIX = os.environ.get('URL_PREFIX', '').strip().rstrip('/')
if URL_PREFIX and not URL_PREFIX.startswith('/'):
    URL_PREFIX = '/' + URL_PREFIX

if URL_PREFIX:
    FORCE_SCRIPT_NAME = URL_PREFIX
    STATIC_URL = f'{URL_PREFIX}/static/'
    SESSION_COOKIE_PATH = f'{URL_PREFIX}/'
    CSRF_COOKIE_PATH = f'{URL_PREFIX}/'
else:
    STATIC_URL = '/static/'
STATICFILES_DIRS = [BASE_DIR / 'static']
STATIC_ROOT = BASE_DIR / 'staticfiles'

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

LOGIN_URL = 'login'
LOGIN_REDIRECT_URL = 'dashboard'
LOGOUT_REDIRECT_URL = 'login'

INACTIVITY_TIMEOUT_SECONDS = int(os.environ.get('INACTIVITY_TIMEOUT_SECONDS', '300'))
SESSION_COOKIE_AGE = INACTIVITY_TIMEOUT_SECONDS
SESSION_SAVE_EVERY_REQUEST = True
SESSION_EXPIRE_AT_BROWSER_CLOSE = True

DATA_UPLOAD_MAX_NUMBER_FIELDS = 10000

# Optional HTTPS / Reverse Proxy Security Settings (enabled when USE_HTTPS=1)
USE_HTTPS = os.environ.get('USE_HTTPS', '0') == '1'
if USE_HTTPS:
    _lan_ip = os.environ.get('SERVER_IP', '192.168.5.99').strip()
    _https_port = os.environ.get('HTTPS_PORT', '443').strip()
    _trusted = [
        f'https://{_lan_ip}',
        f'https://{_lan_ip}:8443',
        'https://localhost',
        'https://127.0.0.1',
    ]
    if _https_port and _https_port != '443':
        _trusted.append(f'https://{_lan_ip}:{_https_port}')
        _trusted.append(f'https://localhost:{_https_port}')
        _trusted.append(f'https://127.0.0.1:{_https_port}')
    _extra = [o.strip() for o in os.environ.get('CSRF_TRUSTED_ORIGINS', '').split(',') if o.strip()]
    CSRF_TRUSTED_ORIGINS = list(dict.fromkeys(_trusted + _extra))

    SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_SSL_REDIRECT = os.environ.get('SECURE_SSL_REDIRECT', '0') == '1'
