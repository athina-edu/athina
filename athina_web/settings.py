"""
Django settings for athina_web project.

For more information on this file, see
https://docs.djangoproject.com/en/5.2/topics/settings/

For the full list of settings and their values, see
https://docs.djangoproject.com/en/5.2/ref/settings/
"""

import os
import sys

# PyMySQL as MySQLdb drop-in for Django's MySQL backend (avoids needing mysqlclient C library)
import pymysql
pymysql.install_as_MySQLdb()

from .settings_secret import *

# Allow opt-in test mode that forces SQLite in-memory DB so tests can run without a MySQL server.
# To enable this locally or in CI, set the environment variable ATHINA_USE_SQLITE_FOR_TESTS=1
try:
    use_sqlite_tests = os.environ.get('ATHINA_USE_SQLITE_FOR_TESTS', '0') == '1' or any('pytest' in a for a in sys.argv)
except Exception:
    use_sqlite_tests = os.environ.get('ATHINA_USE_SQLITE_FOR_TESTS', '0') == '1'
if use_sqlite_tests:
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': ':memory:',
        }
    }

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Quick-start development settings - unsuitable for production
# See https://docs.djangoproject.com/en/5.2/howto/deployment/checklist/

# Application definition

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'athina_web.assignments',
    'athina_web.accounts',
    'athina_web.filemanager',
    'athina_web.recorder',
    'athina_web.exams',
    'rest_framework',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    # After AuthenticationMiddleware: it reads request.user to decide whether an
    # admin-issued password must be changed before the site is usable.
    'athina_web.accounts.middleware.ForcePasswordChangeMiddleware',
    # Also after AuthenticationMiddleware: activates the display timezone so every
    # template date is rendered in the user's zone (profile setting / browser).
    'athina_web.accounts.middleware.TimezoneMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'athina_web.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [os.path.join(BASE_DIR, 'athina_web', 'templates')],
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

WSGI_APPLICATION = 'athina_web.wsgi.application'
LOGIN_REDIRECT_URL = 'home'
LOGOUT_REDIRECT_URL = 'home'

# Session settings — 30 days when "remember me" is checked (Django's LoginView
# honours this automatically via the remember_me POST parameter).
SESSION_COOKIE_AGE = 30 * 24 * 60 * 60  # 30 days in seconds
SESSION_SAVE_EVERY_REQUEST = False
SESSION_EXPIRE_AT_BROWSER_CLOSE = True   # default; overridden when remember_me is set


# Password validation settings
# https://docs.djangoproject.com/en/5.2/ref/settings/#auth-password-validators

AUTH_PASSWORD_VALIDATORS = [
    {
        'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator',
    },
]


# Internationalization
# https://docs.djangoproject.com/en/5.2/topics/i18n/

LANGUAGE_CODE = 'en-us'

TIME_ZONE = 'UTC'

USE_I18N = True

USE_TZ = True


# Static files (CSS, JavaScript, Images)
# https://docs.djangoproject.com/en/2.0/howto/static-files/

STATIC_URL = '/static/'
STATICFILES_DIRS = [
    os.path.join(BASE_DIR, "athina_web", "static"),
]
STATIC_ROOT = os.path.join(BASE_DIR, "static_files")

# Security headers (SECURE_BROWSER_XSS_FILTER was removed in Django 3.0; modern
# browsers ignore the header it set, and Django no longer emits it).
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = 'DENY'
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = 'Lax'
CSRF_COOKIE_HTTPONLY = True

INTERNAL_IPS = ['127.0.0.1']

MEDIA_ROOT = 'athina_files'

# Default primary key field type
DEFAULT_AUTO_FIELD = 'django.db.models.AutoField'

# django-registration-redux settings
REGISTRATION_OPEN = False
ACCOUNT_ACTIVATION_DAYS = 7

# Student notification emails go through the Resend API (see
# athina_web/accounts/resend_email.py); notification settings are stored per
# faculty profile. Django's own email backend is only a fallback and is not used
# for delivery, so keep it as a no-op rather than accidentally sending.
EMAIL_BACKEND = 'django.core.mail.backends.dummy.EmailBackend'

# Logging — surface application warnings/errors (e.g. Resend delivery failures)
# to stdout so they appear in `docker compose logs`.
LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {
        'verbose': {
            'format': '[{asctime}] {levelname} {name}: {message}',
            'style': '{',
        },
    },
    'handlers': {
        'console': {
            'class': 'logging.StreamHandler',
            'formatter': 'verbose',
        },
    },
    'root': {
        'handlers': ['console'],
        'level': os.environ.get('ATHINA_LOG_LEVEL', 'INFO'),
    },
    'loggers': {
        'django': {
            'handlers': ['console'],
            'level': os.environ.get('ATHINA_LOG_LEVEL', 'INFO'),
            'propagate': False,
        },
        'athina_web': {
            'handlers': ['console'],
            'level': os.environ.get('ATHINA_LOG_LEVEL', 'INFO'),
            'propagate': False,
        },
    },
}

