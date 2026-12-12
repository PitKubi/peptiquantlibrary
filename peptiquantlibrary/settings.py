"""PeptiQuant Library settings. Everything host-specific comes from environment
variables so the same tree runs on a laptop, pk-main and the production server
unchanged; the production values live in /etc/peptiquantlibrary/env."""
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

SECRET_KEY = os.environ.get('PQL_SECRET_KEY', 'dev-only-insecure-key')
DEBUG = os.environ.get('PQL_DEBUG', '1') == '1'
ALLOWED_HOSTS = [h for h in os.environ.get(
    'PQL_ALLOWED_HOSTS', 'localhost,127.0.0.1').split(',') if h]
CSRF_TRUSTED_ORIGINS = [o for o in os.environ.get(
    'PQL_CSRF_TRUSTED_ORIGINS', '').split(',') if o]

# Shared secret for the /api/admin/ endpoints (deploy, sync, health, logs).
PQL_ADMIN_TOKEN = os.environ.get('PQL_ADMIN_TOKEN', '')

# Read-only DSN to the SysQuan production Postgres, used ONLY by
# `manage.py sync_catalog --from-db`. The public request path never touches it.
SYSQUAN_DB_DSN = os.environ.get('SYSQUAN_DB_DSN', '')

# SysQuan's open, read-only feed of the samples each peptide is a doublet in.
# It needs no credential, so the address can live here; the environment only
# overrides it when SysQuan moves.
SYSQUAN_PEPTIDE_TISSUES_URL = os.environ.get(
    'SYSQUAN_PEPTIDE_TISSUES_URL',
    'https://sysquan.com/core-db/api/peptide-tissues/')

# Reference proteome FASTA paths (comma-separated). When set, sync_catalog
# auto-annotates sequences it has never seen, so the nightly sync keeps new
# peptides annotated without a manual step.
PQL_FASTA_PATHS = [p for p in os.environ.get('PQL_FASTA_PATHS', '').split(',')
                   if p.strip()]

# Where quote requests are mailed. Comma-separated; empty disables mail.
PQL_QUOTE_NOTIFY_EMAILS = [e for e in os.environ.get(
    'PQL_QUOTE_NOTIFY_EMAILS', '').split(',') if e]

# Stored Reactome pathway diagrams (gzipped SVG), outside git.
PQL_DIAGRAM_DIR = os.environ.get('PQL_DIAGRAM_DIR',
                                 str(BASE_DIR / 'media' / 'diagrams'))

PQL_LOG_DIR = os.environ.get('PQL_LOG_DIR', str(BASE_DIR / 'logs'))

INSTALLED_APPS = [
    'django.contrib.contenttypes',
    'django.contrib.auth',
    'django.contrib.sessions',
    'django.contrib.staticfiles',
    'catalog',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    # WhiteNoise serves /static/ from the app itself, so the site works with
    # DEBUG=0 behind bare gunicorn (demo droplet) and without an nginx static
    # block (production).
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'peptiquantlibrary.urls'
WSGI_APPLICATION = 'peptiquantlibrary.wsgi.application'

TEMPLATES = [{
    'BACKEND': 'django.template.backends.django.DjangoTemplates',
    'DIRS': [],
    'APP_DIRS': True,
    'OPTIONS': {'context_processors': [
        'django.template.context_processors.request',
    ]},
}]

# The catalog is a few thousand rows: SQLite keeps the whole instance a single
# directory that can be copied to another server as-is ("moved in an instant").
#
# WAL so a long sync_catalog never blocks the site: in the default rollback
# journal every web request waited on the sync's write lock and 500'd for the
# whole run (2026-11-19, a 576-lot drop took peptiquantlibrary.com down for
# 6+ minutes). With WAL readers keep serving the last committed snapshot.
# WAL persists in the file, so the first connection after deploy converts it.
# Copying the instance now means copying db.sqlite3-wal/-shm too (or running
# PRAGMA wal_checkpoint(TRUNCATE) first). busy_timeout covers the remaining
# writer-vs-writer waits (sync vs session/quote writes) and stays well under
# gunicorn's 60 s worker timeout.
DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.sqlite3',
        'NAME': os.environ.get('PQL_DB_PATH', str(BASE_DIR / 'db.sqlite3')),
        'OPTIONS': {
            'init_command': 'PRAGMA journal_mode=WAL; PRAGMA busy_timeout=20000',
        },
    }
}

EMAIL_BACKEND = os.environ.get(
    'EMAIL_BACKEND', 'django.core.mail.backends.console.EmailBackend')
EMAIL_HOST = os.environ.get('EMAIL_HOST', '')
EMAIL_PORT = int(os.environ.get('EMAIL_PORT', '587'))
EMAIL_HOST_USER = os.environ.get('EMAIL_HOST_USER', '')
EMAIL_HOST_PASSWORD = os.environ.get('EMAIL_HOST_PASSWORD', '')
EMAIL_USE_TLS = os.environ.get('EMAIL_USE_TLS', '1') == '1'
DEFAULT_FROM_EMAIL = os.environ.get('DEFAULT_FROM_EMAIL', 'library@localhost')

STATIC_URL = '/static/'
STATIC_ROOT = BASE_DIR / 'static_root'

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'
LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'America/Montreal'
USE_TZ = True
