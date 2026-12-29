"""
Django settings for d2dstore project (Django 5.2 LTS, PostgreSQL 14+).

For more information on this file, see
https://docs.djangoproject.com/en/5.2/topics/settings/

For the full list of settings and their values, see
https://docs.djangoproject.com/en/5.2/ref/settings/
"""

import os
from datetime import timedelta

from dotenv import load_dotenv

from app_utils.helpers import backup_filename

# Build paths inside the project like this: os.path.join(BASE_DIR, ...)
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Specify the path to your .env file
dotenv_path = os.path.join(BASE_DIR, 'app.env')
load_dotenv(dotenv_path)


def env_bool(name, default):
	"""Read a 'true'/'false' env var, falling back to `default` when unset or empty"""
	value = os.getenv(name, '').strip().lower()
	return default if value == '' else value == 'true'


def env_list(name, default):
	"""Read a comma separated env var, falling back to `default` when unset or empty"""
	value = os.getenv(name, '').strip()
	return [item.strip() for item in value.split(',') if item.strip()] if value else default


# SECURITY WARNING: keep the secret key used in production secret!
SECRET_KEY = os.getenv("SECRET", '')

# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = bool(os.getenv('DEBUG', '') == 'true')

# Production accepts only the real domain unless ALLOWED_HOSTS says otherwise
ALLOWED_HOSTS = env_list(
	'ALLOWED_HOSTS',
	['localhost', '127.0.0.1'] if DEBUG else ['.akimanaja.com'],
)

# Application definition

INSTALLED_APPS = [
	'django.contrib.admin',
	'django.contrib.auth',
	'django.contrib.contenttypes',
	'django.contrib.sessions',
	'django.contrib.messages',
	'django.contrib.staticfiles',
	'rest_framework',
	'rest_framework.authtoken',
	'corsheaders',
	'api',
	'apps.users',
	'apps.stores',
	'apps.households',
	'apps.household_members',
	'apps.properties',
	'apps.manage_system',
	'apps.budgeting',
	'apps.budgets',
	'apps.recurring',
	'apps.behavior_ip',
	'dbbackup',  # django-dbbackup
	'graphene_django',
	'graphql_jwt.refresh_token.apps.RefreshTokenConfig',
	'django_crontab'  # For automatic job
]

MIDDLEWARE = [
	'corsheaders.middleware.CorsMiddleware',
	'django.middleware.security.SecurityMiddleware',
	'django.contrib.sessions.middleware.SessionMiddleware',
	'django.middleware.common.CommonMiddleware',
	'django.middleware.csrf.CsrfViewMiddleware',
	'django.contrib.auth.middleware.AuthenticationMiddleware',
	'django.contrib.messages.middleware.MessageMiddleware',
	'django.middleware.clickjacking.XFrameOptionsMiddleware',
	'django.contrib.auth.middleware.AuthenticationMiddleware'
]

ROOT_URLCONF = 'd2dstore.urls'

TEMPLATES = [
	{
		'BACKEND': 'django.template.backends.django.DjangoTemplates',
		'DIRS': [],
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

WSGI_APPLICATION = 'd2dstore.wsgi.application'

# Database
# https://docs.djangoproject.com/en/5.2/ref/settings/#databases

DATABASES = {
	'default': {
		'ENGINE': 'django.db.backends.postgresql',
		'NAME': os.getenv("DB_NAME", ''),
		'USER': os.getenv("DB_USER", ''),
		'PASSWORD': os.getenv("DB_PASSWORD", ''),
		'HOST': os.getenv("DB_HOST", '127.0.0.1'),
		'PORT': os.getenv("DB_PORT", '5432'),
		# The migration history can't build a fresh database (some early migrations add
		# columns their 0001 already created), so test databases are built from the models.
		'TEST': {'MIGRATE': False},
	}
}

# Password validation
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

GRAPHENE = {
	'SCHEMA': 'd2dstore.schema.schema',
	"SCHEMA_INDENT": 2,
	# The debug middleware returns raw SQL and exception details, so it only runs in development
	"MIDDLEWARE": ("graphql_jwt.middleware.JSONWebTokenMiddleware",) + (
		("graphene_django.debug.DjangoDebugMiddleware",) if DEBUG else ()
	),
}
REST_FRAMEWORK = {
	'DEFAULT_RENDERER_CLASSES': [
		'rest_framework.renderers.JSONRenderer',
		'rest_framework.renderers.BrowsableAPIRenderer',
	],
	'DEFAULT_AUTHENTICATION_CLASSES': [
		'rest_framework.authentication.BasicAuthentication',
		# 'rest_framework.authentication.SessionAuthentication',
	],
	'DEFAULT_PARSER_CLASSES': (
		'rest_framework.parsers.JSONParser',
	),
	# DRF falls back to AllowAny when this is not set
	'DEFAULT_PERMISSION_CLASSES': [
		'rest_framework.permissions.IsAuthenticated',
	],
}
GRAPHQL_JWT = {
	'JWT_VERIFY_EXPIRATION': True,
	'JWT_EXPIRATION_DELTA': timedelta(minutes=15),
	'JWT_LONG_RUNNING_REFRESH_TOKEN': True,
	'JWT_REFRESH_EXPIRATION_DELTA': timedelta(days=7),
	# Refresh token lives only in an HttpOnly cookie, never in the response body
	'JWT_REFRESH_TOKEN_COOKIE_NAME': 'refresh-token',
	'JWT_COOKIE_SECURE': env_bool('JWT_C_SECURE', not DEBUG),
	'JWT_COOKIE_SAMESITE': os.getenv('JWT_C_SAMESITE', 'Lax'),
}
# Two-factor authentication
# Fernet key used to encrypt TOTP secrets at rest. Generate one with:
#   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
# Required when DEBUG is off; in development a key is derived from SECRET_KEY.
MFA_ENCRYPTION_KEY = os.getenv('MFA_ENCRYPTION_KEY', '')
MFA_ISSUER_NAME = os.getenv('MFA_ISSUER_NAME', 'D2DTx')

# Used in emails that link to the app, eg: invites
FRONTEND_URL = os.getenv('FRONTEND_URL', '').rstrip('/')
# How long an invited user's temporary password works
INVITE_PASSWORD_VALID_DAYS = int(os.getenv('INVITE_PASSWORD_VALID_DAYS', '7'))

# Currency of money with no owner (system budget items) and of new households
# (apps/users/currencies.py)
SYSTEM_CURRENCY = (os.getenv('SYSTEM_CURRENCY', '').strip() or 'RWF').upper()

# Sign-in protection (apps/users/login_activity.py). After LOGIN_MAX_ATTEMPTS failed sign-ins
# within LOGIN_LOCKOUT_MINUTES, from one IP address or for one email, further attempts are refused
# until the oldest of those failures is LOGIN_LOCKOUT_MINUTES old.
LOGIN_MAX_ATTEMPTS = int(os.getenv('LOGIN_MAX_ATTEMPTS', '3'))
LOGIN_LOCKOUT_MINUTES = int(os.getenv('LOGIN_LOCKOUT_MINUTES', '15'))
# Sign-in history older than this is deleted by the 'purge_login_events' job
LOGIN_EVENT_RETENTION_DAYS = int(os.getenv('LOGIN_EVENT_RETENTION_DAYS', '90'))
# Where import_ssh_events keeps its place in the journal (apps/manage_system/ssh_events.py).
# A lost file is harmless: the next import re-reads the journal and skips entries it already has.
SSH_EVENTS_CURSOR_FILE = os.getenv('SSH_EVENTS_CURSOR_FILE') or os.path.join(BASE_DIR, '.ssh-journal-cursor')
# Who is emailed when an IP address or an email gets locked out; empty sends nothing
SECURITY_ALERT_EMAIL = os.getenv('SECURITY_ALERT_EMAIL', '').strip()

AUTHENTICATION_BACKENDS = [
	# graphql_jwt's backend, plus rejecting tokens issued before a password reset
	'apps.users.backends.SessionAwareJSONWebTokenBackend',
	'django.contrib.auth.backends.ModelBackend',
]
AUTH_USER_MODEL = 'users.User'
CORS_ALLOWED_ORIGINS = env_list(
	'CORS_ORIGINS',
	['http://localhost:8000', 'http://localhost:3000'] if DEBUG else [FRONTEND_URL],
)
CORS_ALLOW_CREDENTIALS = True
# Origins allowed to send unsafe requests with a CSRF cookie, eg: the admin login over HTTPS
CSRF_TRUSTED_ORIGINS = env_list(
	'CSRF_TRUSTED_ORIGINS',
	['http://localhost:8000', 'http://localhost:3000'] if DEBUG
	else ['https://akimanaja.com', 'https://*.akimanaja.com'],
)
# Internationalization
# https://docs.djangoproject.com/en/5.2/topics/i18n/

LANGUAGE_CODE = 'en-us'

TIME_ZONE = 'Africa/Kigali'

USE_I18N = True


USE_TZ = True

# URL prefix the app is mounted under. In production nginx serves the backend at /server and
# strips that prefix before proxying, so FORCE_SCRIPT_NAME=/server makes Django add it back to
# the URLs it builds (admin links, redirects, static files). Empty in development.
# Not named SCRIPT_NAME: gunicorn reads that variable itself and rejects the stripped paths.
FORCE_SCRIPT_NAME = os.getenv('FORCE_SCRIPT_NAME', '').rstrip('/') or None

# Static files (CSS, JavaScript, Images)
# https://docs.djangoproject.com/en/5.2/howto/static-files/
STATIC_ROOT = os.path.join(BASE_DIR, 'django_static/')
# Relative, so Django prefixes it with SCRIPT_NAME: /server/django_static/ in production
STATIC_URL = 'django_static/'

# smtp settings
EMAIL_HOST = os.getenv('EMAIL_HOST', '')
EMAIL_HOST_USER = os.getenv('EMAIL_HOST_USER', '')
EMAIL_HOST_PASSWORD = os.getenv('EMAIL_HOST_PASSWORD', '')
EMAIL_PORT = os.getenv('EMAIL_PORT', '')
EMAIL_USE_LOCALTIME = True
EMAIL_USE_TLS = True
DEFAULT_FROM_EMAIL = os.getenv('DEFAULT_FROM_EMAIL', '')

# GeopIP2
GEOIP_PATH = os.getenv('GEOIP_PATH', '')
# Backup database
# Setting STORAGES replaces Django's defaults, so 'default' and 'staticfiles' are listed too.
# 'dbbackup' is where django-dbbackup writes; for local backups use
# 'django.core.files.storage.FileSystemStorage' with OPTIONS {'location': '<folder>'}.
STORAGES = {
	'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
	'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
	'dbbackup': {
		'BACKEND': 'storages.backends.dropbox.DropboxStorage',
		'OPTIONS': {
			'oauth2_access_token': os.getenv('DROPBOX_TOKEN', ''),
			# 'root_path': os.getenv('DB_BACKUP_ZONE', None)
		},
	},
}

DBBACKUP_FILENAME_TEMPLATE = backup_filename
CRONJOBS = [
	('30 21 * * 7', 'app_utils.background_task.backup_filename'),
	# Summaries go out on the last evening of their period; the task checks the date itself
	('0 20 * * 7', 'app_utils.background_task.send_weekly_summary'),
	('0 21 * * *', 'app_utils.background_task.send_monthly_summary'),
	('30 21 31 12 *', 'app_utils.background_task.send_yearly_summary'),
	('0 3 * * *', 'app_utils.background_task.purge_login_events'),
	('0 1 * * *', 'app_utils.background_task.post_recurring_transactions'),
]

# Security headers and cookies default to secure when DEBUG is off; an explicit env value still wins.
# nginx terminates TLS, so trust its X-Forwarded-Proto header to know a request was HTTPS.
# nginx must set: proxy_set_header X-Forwarded-Proto $scheme;
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
SECURE_HSTS_SECONDS = int(os.getenv('SH_SECONDS') or (0 if DEBUG else 3600))
# These two affect every subdomain and are hard to undo, so they stay opt-in
SECURE_HSTS_INCLUDE_SUBDOMAINS = env_bool('SHI_SUB_DOM', False)
SECURE_HSTS_PRELOAD = env_bool('SH_PRELOAD', False)
SECURE_CONTENT_TYPE_NOSNIFF = env_bool('SCT_NOSNIFF', True)
SECURE_SSL_REDIRECT = env_bool('S_SSL_REDIRECT', not DEBUG)
SESSION_COOKIE_SECURE = env_bool('S_C_SECURE', not DEBUG)
CSRF_COOKIE_SECURE = env_bool('CSRF_C_SECURE', not DEBUG)
X_FRAME_OPTIONS = os.getenv('X_FRAME') or 'DENY'
