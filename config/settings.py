import os
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured

BASE_DIR = Path(__file__).resolve().parent.parent
DEBUG = os.getenv("DJANGO_DEBUG") == "1"
PRODUCTION = os.getenv("DJANGO_PRODUCTION") == "1"
SECRET_KEY = os.getenv("DJANGO_SECRET_KEY", "")
if PRODUCTION and DEBUG:
    raise ImproperlyConfigured("Disable DJANGO_DEBUG in production.")
if PRODUCTION and len(SECRET_KEY) < 50:
    raise ImproperlyConfigured("Set DJANGO_SECRET_KEY to at least 50 random characters.")
INSECURE_LOCAL_SECRET_KEY = "django-insecure-local-development-only"
SECRET_KEY = SECRET_KEY or INSECURE_LOCAL_SECRET_KEY
ALLOWED_HOSTS = os.getenv("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1").split(",")
CSRF_TRUSTED_ORIGINS = os.getenv("DJANGO_CSRF_TRUSTED_ORIGINS", "").split()
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https") if PRODUCTION else None
SECURE_SSL_REDIRECT = PRODUCTION
SECURE_REDIRECT_EXEMPT = [r"^healthz/$"]
SECURE_HSTS_SECONDS = 86400 if PRODUCTION else 0
SECURE_HSTS_INCLUDE_SUBDOMAINS = PRODUCTION and os.getenv("DJANGO_HSTS_SUBDOMAINS") == "1"
SECURE_HSTS_PRELOAD = PRODUCTION and os.getenv("DJANGO_HSTS_PRELOAD") == "1"
SECURE_CROSS_ORIGIN_OPENER_POLICY = "same-origin"
SESSION_COOKIE_SECURE = PRODUCTION
CSRF_COOKIE_SECURE = PRODUCTION
SESSION_COOKIE_AGE = 60 * 60 * 24 * 7
X_FRAME_OPTIONS = "DENY"
SECURE_REFERRER_POLICY = "same-origin"

INSTALLED_APPS = [
    "django.contrib.auth", "django.contrib.contenttypes", "django.contrib.sessions",
    "django.contrib.messages", "django.contrib.staticfiles", "resale",
]
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware", "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware", "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware", "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware", "django.middleware.clickjacking.XFrameOptionsMiddleware",
]
ROOT_URLCONF = "config.urls"
TEMPLATES = [{
    "BACKEND": "django.template.backends.django.DjangoTemplates",
    "DIRS": [BASE_DIR / "templates"],
    "APP_DIRS": True,
    "OPTIONS": {"context_processors": [
        "django.template.context_processors.request",
        "django.contrib.auth.context_processors.auth",
        "django.contrib.messages.context_processors.messages",
    ]},
}]
WSGI_APPLICATION = "config.wsgi.application"
DATABASES = {"default": {
    "ENGINE": "django.db.backends.sqlite3",
    "NAME": os.getenv("SQLITE_PATH", str(BASE_DIR / "db.sqlite3")),
}}
if os.getenv("CELERY_TASK_ALWAYS_EAGER") == "1":
    DATABASES["default"]["OPTIONS"] = {"transaction_mode": "IMMEDIATE"}
if os.getenv("POSTGRES_HOST"):
    DATABASES["default"] = {
        "ENGINE": "django.db.backends.postgresql",
        "HOST": os.environ["POSTGRES_HOST"],
        "PORT": os.getenv("POSTGRES_PORT", "5432"),
        "NAME": os.getenv("POSTGRES_DB", "sellhub"),
        "USER": os.getenv("POSTGRES_USER", "sellhub"),
        "PASSWORD": os.getenv("POSTGRES_PASSWORD", ""),
        "CONN_MAX_AGE": 60,
        "CONN_HEALTH_CHECKS": True,
        "TEST": {"CHARSET": "UTF8", "TEMPLATE": "template0"},
    }
elif PRODUCTION:
    raise ImproperlyConfigured("Set POSTGRES_HOST in production.")
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": f"django.contrib.auth.password_validation.{name}"}
    for name in ("UserAttributeSimilarityValidator", "MinimumLengthValidator", "CommonPasswordValidator",
                 "NumericPasswordValidator")
]
LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "dashboard"
LOGOUT_REDIRECT_URL = "login"
USE_TZ = True
TIME_ZONE = "UTC"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [BASE_DIR / "static"]
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedStaticFilesStorage"},
}
MEDIA_ROOT = Path(os.getenv("PRIVATE_MEDIA_ROOT", str(BASE_DIR / "private-media")))
FILE_UPLOAD_PERMISSIONS = 0o640
FILE_UPLOAD_MAX_MEMORY_SIZE = 2 * 1024 * 1024
DATA_UPLOAD_MAX_NUMBER_FILES = 8
DATA_UPLOAD_MAX_MEMORY_SIZE = 2 * 1024 * 1024
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")
MARKETPLACE_KEYS = os.getenv("MARKETPLACE_ENCRYPTION_KEYS", "").split()
EBAY_ENABLE_BROWSE = os.getenv("EBAY_ENABLE_BROWSE") == "1"
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4.1-mini")
AI_DAILY_ANALYSES = int(os.getenv("AI_DAILY_ANALYSES", "10"))
BROWSER_WORKFLOW_ISOLATED = os.getenv("SELLHUB_BROWSER_WORKFLOW_ISOLATED") == "1"
BROWSER_WORKFLOW_WORKER_URL = os.getenv("SELLHUB_BROWSER_WORKER_URL", "")
BROWSER_WORKFLOW_DEMO_ENABLED = BROWSER_WORKFLOW_ISOLATED or (
    DEBUG and not PRODUCTION and os.getenv("SELLHUB_BROWSER_WORKFLOW_DEMO") == "1"
)
BROWSER_WORKFLOW_CHROMIUM = os.getenv("SELLHUB_BROWSER_PATH", "") or None
BROWSER_VIEWER_URL = os.getenv("SELLHUB_BROWSER_VIEWER_URL", "")
BROWSER_VIEWER_KEY = os.getenv("SELLHUB_BROWSER_VIEWER_KEY", "")
OFFERUP_VIEWER_ENABLED = os.getenv("SELLHUB_OFFERUP_VIEWER_ENABLED") == "1"
CRAIGSLIST_VIEWER_ENABLED = os.getenv("SELLHUB_CRAIGSLIST_VIEWER_ENABLED") == "1"
COMPOSER_VIEWER_ENABLED = os.getenv("SELLHUB_COMPOSER_VIEWER_ENABLED") == "1"
FACEBOOK_OPENTABS_URL = os.getenv("SELLHUB_FACEBOOK_OPENTABS_URL", "")
FACEBOOK_OPENTABS_TOKEN = os.getenv("SELLHUB_FACEBOOK_OPENTABS_TOKEN", "")
FACEBOOK_OPENTABS_OWNER = os.getenv("SELLHUB_FACEBOOK_OPENTABS_OWNER", "")
FACEBOOK_MANAGED_BROWSER = os.getenv("SELLHUB_FACEBOOK_MANAGED_BROWSER") == "1"
OWNED_INVENTORY_PILOT = os.getenv("SELLHUB_OWNED_INVENTORY_PILOT") == "1"
CELERY_BROKER_URL = os.getenv("CELERY_BROKER_URL", "redis://localhost:6379/0")
CELERY_BROKER_CONNECTION_TIMEOUT = 3
CELERY_TASK_PUBLISH_RETRY = False
CELERY_BROKER_TRANSPORT_OPTIONS = {"socket_connect_timeout": 3, "socket_timeout": 3}
CELERY_TASK_ALWAYS_EAGER = os.getenv("CELERY_TASK_ALWAYS_EAGER") == "1"
CELERY_TASK_EAGER_PROPAGATES = True
CELERY_TASK_IGNORE_RESULT = True
CELERY_WORKER_PREFETCH_MULTIPLIER = 1
CELERY_TASK_TIME_LIMIT = 240
CELERY_BEAT_SCHEDULE = {
    "recover-durable-operations": {"task": "resale.tasks.dispatch_due", "schedule": 15},
    "schedule-browser-inboxes": {"task": "resale.tasks.schedule_browser_inboxes", "schedule": 60},
    "schedule-browser-verifications": {"task": "resale.tasks.schedule_browser_verifications", "schedule": 60},
    "purge-expired-browser-data": {"task": "resale.tasks.cleanup_browser_data", "schedule": 300},
}
