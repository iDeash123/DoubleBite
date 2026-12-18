import ipaddress
import mimetypes
import os
import sys
import tempfile
from decimal import Decimal
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from django.utils.csp import CSP
from dotenv import load_dotenv

from config.constants import (
    DEFAULT_AI_CHAT_MAX_ATTACHMENT_MB,
    DEFAULT_AI_CHAT_MAX_ATTACHMENTS,
    DEFAULT_AI_MAX_RESPONSE_SENTENCES,
    DEFAULT_AI_MEMORY_SUMMARY_TRIGGER_MSGS,
    DEFAULT_AI_MENU_CACHE_TTL_SEC,
    DEFAULT_DELIVERY_FEE,
    DEFAULT_FREE_DELIVERY_THRESHOLD,
    DEFAULT_GEMINI_CIRCUIT_BREAKER_COOLDOWN_SEC,
    DEFAULT_GEMINI_CIRCUIT_BREAKER_THRESHOLD,
    DEFAULT_GEMINI_EMBEDDING_MODEL,
    DEFAULT_GEMINI_FALLBACK_MODEL,
    DEFAULT_GEMINI_INCLUDE_THOUGHTS,
    DEFAULT_GEMINI_MAX_TOKENS,
    DEFAULT_GEMINI_MODEL,
    DEFAULT_GEMINI_REASONING_EFFORT,
    DEFAULT_GEMINI_TEMPERATURE,
    DEFAULT_GEMINI_TIMEOUT_MS,
    DEFAULT_GEMINI_VISION_MODEL,
    DEFAULT_MIN_ORDER_AMOUNT,
    DEFAULT_PASSWORD_RESET_TIMEOUT,
    DEFAULT_RECEIPT_FISCAL_POS_ID,
    DEFAULT_RECEIPT_MERCHANT_NAME,
    DEFAULT_RECEIPT_MERCHANT_TAX_ID,
    DEFAULT_RESTAURANT_ADDRESS,
    DEFAULT_RESTAURANT_HOTLINE,
    DEFAULT_SUPPORT_WORK_END_HOUR,
    DEFAULT_SUPPORT_WORK_START_HOUR,
    DEFAULT_TELEGRAM_MEDIA_TIMEOUT_SEC,
    DISALLOWED_ALLOWED_HOSTS,
    MAX_PASSWORD_RESET_TIMEOUT,
    MIN_PASSWORD_RESET_TIMEOUT,
    env_bool,
    env_decimal,
    env_int,
    env_str,
    normalize_admin_url,
)

mimetypes.add_type('image/webp', '.webp')
mimetypes.add_type('font/woff2', '.woff2')

BASE_DIR = Path(__file__).resolve().parent.parent

load_dotenv(BASE_DIR / '.env')
load_dotenv(BASE_DIR.parent / '.env')

MIN_ORDER_AMOUNT = env_decimal('MIN_ORDER_AMOUNT', DEFAULT_MIN_ORDER_AMOUNT)
FREE_DELIVERY_THRESHOLD = env_decimal('FREE_DELIVERY_THRESHOLD', DEFAULT_FREE_DELIVERY_THRESHOLD)
DELIVERY_FEE = env_decimal('DELIVERY_FEE', DEFAULT_DELIVERY_FEE)
RESTAURANT_ADDRESS = env_str('RESTAURANT_ADDRESS', DEFAULT_RESTAURANT_ADDRESS)
RESTAURANT_HOTLINE = env_str('RESTAURANT_HOTLINE', DEFAULT_RESTAURANT_HOTLINE)
SUPPORT_WORK_START_HOUR = env_int('SUPPORT_WORK_START_HOUR', DEFAULT_SUPPORT_WORK_START_HOUR)
SUPPORT_WORK_END_HOUR = env_int('SUPPORT_WORK_END_HOUR', DEFAULT_SUPPORT_WORK_END_HOUR)
if not (0 <= SUPPORT_WORK_START_HOUR <= 23):
    raise ImproperlyConfigured('SUPPORT_WORK_START_HOUR must be between 0 and 23')
if not (1 <= SUPPORT_WORK_END_HOUR <= 24):
    raise ImproperlyConfigured('SUPPORT_WORK_END_HOUR must be between 1 and 24')
if SUPPORT_WORK_START_HOUR >= SUPPORT_WORK_END_HOUR:
    raise ImproperlyConfigured(
        'SUPPORT_WORK_START_HOUR must be less than SUPPORT_WORK_END_HOUR'
    )

DEBUG = env_bool('DEBUG', False)
is_testing = (
    'pytest' in sys.modules
    or (len(sys.argv) > 1 and sys.argv[1] == 'test')
    or env_bool('DJANGO_TESTING', False)
)
IS_TESTING = is_testing

TELEGRAM_BOT_ENABLED = False if is_testing else env_bool('TELEGRAM_BOT_ENABLED', False)
TELEGRAM_BOT_TOKEN = os.getenv('TELEGRAM_BOT_TOKEN', '').strip()
TELEGRAM_SUPPORT_CHAT_ID = os.getenv('TELEGRAM_SUPPORT_CHAT_ID', '').strip()
TELEGRAM_WEBHOOK_SECRET = os.getenv('TELEGRAM_WEBHOOK_SECRET', '').strip()
TELEGRAM_MEDIA_TIMEOUT_SEC = env_int(
    'TELEGRAM_MEDIA_TIMEOUT_SEC', DEFAULT_TELEGRAM_MEDIA_TIMEOUT_SEC
)
if TELEGRAM_MEDIA_TIMEOUT_SEC < 1:
    raise ImproperlyConfigured('TELEGRAM_MEDIA_TIMEOUT_SEC must be >= 1')

GEMINI_API_KEY = env_str('GEMINI_API_KEY', '')
GEMINI_MODEL = env_str('GEMINI_MODEL', DEFAULT_GEMINI_MODEL)
GEMINI_FALLBACK_MODEL = env_str('GEMINI_FALLBACK_MODEL', DEFAULT_GEMINI_FALLBACK_MODEL)
GEMINI_VISION_MODEL = env_str('GEMINI_VISION_MODEL', DEFAULT_GEMINI_VISION_MODEL)
GEMINI_EMBEDDING_MODEL = env_str('GEMINI_EMBEDDING_MODEL', DEFAULT_GEMINI_EMBEDDING_MODEL)
GEMINI_TEMPERATURE = env_decimal('GEMINI_TEMPERATURE', DEFAULT_GEMINI_TEMPERATURE)
if not (Decimal('0.0') <= GEMINI_TEMPERATURE <= Decimal('2.0')):
    raise ImproperlyConfigured('GEMINI_TEMPERATURE must be between 0.0 and 2.0')
GEMINI_MAX_TOKENS = env_int('GEMINI_MAX_TOKENS', DEFAULT_GEMINI_MAX_TOKENS)
if GEMINI_MAX_TOKENS < 1:
    raise ImproperlyConfigured('GEMINI_MAX_TOKENS must be >= 1')
GEMINI_TIMEOUT_MS = env_int('GEMINI_TIMEOUT_MS', DEFAULT_GEMINI_TIMEOUT_MS)
if GEMINI_TIMEOUT_MS < 1:
    raise ImproperlyConfigured('GEMINI_TIMEOUT_MS must be >= 1')
GEMINI_REASONING_EFFORT = env_str('GEMINI_REASONING_EFFORT', DEFAULT_GEMINI_REASONING_EFFORT)
GEMINI_INCLUDE_THOUGHTS = env_bool('GEMINI_INCLUDE_THOUGHTS', DEFAULT_GEMINI_INCLUDE_THOUGHTS)
GEMINI_CIRCUIT_BREAKER_THRESHOLD = env_int(
    'GEMINI_CIRCUIT_BREAKER_THRESHOLD', DEFAULT_GEMINI_CIRCUIT_BREAKER_THRESHOLD
)
if GEMINI_CIRCUIT_BREAKER_THRESHOLD < 1:
    raise ImproperlyConfigured('GEMINI_CIRCUIT_BREAKER_THRESHOLD must be >= 1')
GEMINI_CIRCUIT_BREAKER_COOLDOWN_SEC = env_int(
    'GEMINI_CIRCUIT_BREAKER_COOLDOWN_SEC', DEFAULT_GEMINI_CIRCUIT_BREAKER_COOLDOWN_SEC
)
if GEMINI_CIRCUIT_BREAKER_COOLDOWN_SEC < 1:
    raise ImproperlyConfigured('GEMINI_CIRCUIT_BREAKER_COOLDOWN_SEC must be >= 1')

AI_MENU_CACHE_TTL_SEC = env_int('AI_MENU_CACHE_TTL_SEC', DEFAULT_AI_MENU_CACHE_TTL_SEC)
if AI_MENU_CACHE_TTL_SEC < 1:
    raise ImproperlyConfigured('AI_MENU_CACHE_TTL_SEC must be >= 1')
AI_MEMORY_SUMMARY_TRIGGER_MSGS = env_int(
    'AI_MEMORY_SUMMARY_TRIGGER_MSGS', DEFAULT_AI_MEMORY_SUMMARY_TRIGGER_MSGS
)
if AI_MEMORY_SUMMARY_TRIGGER_MSGS < 2:
    raise ImproperlyConfigured('AI_MEMORY_SUMMARY_TRIGGER_MSGS must be >= 2')
AI_MAX_RESPONSE_SENTENCES = env_int(
    'AI_MAX_RESPONSE_SENTENCES', DEFAULT_AI_MAX_RESPONSE_SENTENCES
)
if not (1 <= AI_MAX_RESPONSE_SENTENCES <= 10):
    raise ImproperlyConfigured('AI_MAX_RESPONSE_SENTENCES must be between 1 and 10')
AI_CHAT_MAX_ATTACHMENTS = env_int('AI_CHAT_MAX_ATTACHMENTS', DEFAULT_AI_CHAT_MAX_ATTACHMENTS)
if not (1 <= AI_CHAT_MAX_ATTACHMENTS <= 10):
    raise ImproperlyConfigured('AI_CHAT_MAX_ATTACHMENTS must be between 1 and 10')
AI_CHAT_MAX_ATTACHMENT_MB = env_int(
    'AI_CHAT_MAX_ATTACHMENT_MB', DEFAULT_AI_CHAT_MAX_ATTACHMENT_MB
)
if not (1 <= AI_CHAT_MAX_ATTACHMENT_MB <= 20):
    raise ImproperlyConfigured('AI_CHAT_MAX_ATTACHMENT_MB must be between 1 and 20')

RECEIPT_MERCHANT_NAME = env_str('RECEIPT_MERCHANT_NAME', DEFAULT_RECEIPT_MERCHANT_NAME)
RECEIPT_MERCHANT_TAX_ID = env_str('RECEIPT_MERCHANT_TAX_ID', DEFAULT_RECEIPT_MERCHANT_TAX_ID)
RECEIPT_FISCAL_POS_ID = env_str('RECEIPT_FISCAL_POS_ID', DEFAULT_RECEIPT_FISCAL_POS_ID)

DJANGO_ADMIN_URL = normalize_admin_url(os.getenv('DJANGO_ADMIN_URL', 'admin/'))

SECRET_KEY = os.getenv('SECRET_KEY', '')
if not is_testing and not DEBUG:
    if (
        not SECRET_KEY
        or SECRET_KEY.startswith('django-insecure-')
        or len(SECRET_KEY) < 50
        or len(set(SECRET_KEY)) < 5
    ):
        raise ImproperlyConfigured(
            'A strong SECRET_KEY (>= 50 chars, >= 5 unique chars, not django-insecure-*) '
            'is required when DEBUG=False'
        )
elif not SECRET_KEY:
    SECRET_KEY = (
        'django-insecure-doublebite-dev-secret-key-change-in-production-2026!'  # noqa: S105
    )

ALLOWED_HOSTS = [h.strip() for h in os.getenv('ALLOWED_HOSTS', '').split(',') if h.strip()]
if not is_testing and not DEBUG:
    if (
        not ALLOWED_HOSTS
        or '*' in ALLOWED_HOSTS
        or any(host in DISALLOWED_ALLOWED_HOSTS for host in ALLOWED_HOSTS)
    ):
        raise ImproperlyConfigured(
            'ALLOWED_HOSTS must be explicitly configured without testserver or wildcards when DEBUG=False'
        )
elif not ALLOWED_HOSTS:
    ALLOWED_HOSTS = ['localhost', '127.0.0.1']
if is_testing and 'testserver' not in ALLOWED_HOSTS:
    ALLOWED_HOSTS.append('testserver')

_domain_candidates = [
    cleaned
    for h in ALLOWED_HOSTS
    if '*' not in h
    and (cleaned := h.strip().lstrip('.'))
    and cleaned not in DISALLOWED_ALLOWED_HOSTS
]
SITE_DOMAIN = (
    os.getenv('SITE_DOMAIN', '').strip()
    or (_domain_candidates[0] if _domain_candidates else '127.0.0.1:8000')
)
SITE_PROTOCOL = (
    os.getenv('SITE_PROTOCOL', '').strip()
    or ('http' if (DEBUG or is_testing) else 'https')
)

CSRF_TRUSTED_ORIGINS = [
    origin.strip()
    for origin in os.getenv('CSRF_TRUSTED_ORIGINS', '').split(',')
    if origin.strip()
]

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'django.contrib.postgres',
    'django.contrib.sitemaps',
    'allauth',
    'allauth.account',
    'allauth.socialaccount',
    'allauth.socialaccount.providers.google',
    'allauth.socialaccount.providers.github',
    'accounts',
    'menu',
    'orders',
    'support',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.middleware.csp.ContentSecurityPolicyMiddleware',
    'config.middleware.SecurityHeadersMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'orders.middleware.PreserveSessionKeyMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'config.middleware.AdminLoginRateLimitMiddleware',
    'allauth.account.middleware.AccountMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

SECURE_CSP = {
    'default-src': [CSP.SELF],
    'script-src': [CSP.SELF, CSP.NONCE, CSP.UNSAFE_EVAL, 'https://js.stripe.com'],
    'style-src': [CSP.SELF, CSP.UNSAFE_INLINE],
    'img-src': [CSP.SELF, 'data:', 'https://*.stripe.com'],
    'font-src': [CSP.SELF, 'data:'],
    'connect-src': [CSP.SELF, 'https://api.stripe.com'],
    'frame-src': [CSP.SELF, 'https://checkout.stripe.com', 'https://js.stripe.com'],
    'frame-ancestors': [CSP.SELF],
    'form-action': [CSP.SELF],
    'object-src': [CSP.NONE],
    'base-uri': [CSP.SELF],
}
if not DEBUG:
    SECURE_CSP['upgrade-insecure-requests'] = True

TRUST_PROXY_HEADERS = env_bool('TRUST_PROXY_HEADERS', False)
TRUSTED_PROXY_IPS = [
    ip.strip()
    for ip in os.getenv('TRUSTED_PROXY_IPS', '').split(',')
    if ip.strip()
]
for _proxy_entry in TRUSTED_PROXY_IPS:
    try:
        ipaddress.ip_network(_proxy_entry, strict=False)
    except ValueError as exc:
        raise ImproperlyConfigured(f'Invalid TRUSTED_PROXY_IPS entry: {_proxy_entry!r}') from exc

NUM_PROXIES = env_int('NUM_PROXIES', 0)
if NUM_PROXIES < 0:
    raise ImproperlyConfigured('NUM_PROXIES must be non-negative')

if not DEBUG:
    if TRUST_PROXY_HEADERS:
        SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
    SECURE_SSL_REDIRECT = env_bool('SECURE_SSL_REDIRECT', True)
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_HSTS_SECONDS = env_int('SECURE_HSTS_SECONDS', 31536000)
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = True
    SECURE_CROSS_ORIGIN_OPENER_POLICY = 'same-origin'

SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = 'Lax'

if DEBUG and not is_testing:
    INSTALLED_APPS.append('debug_toolbar')
    MIDDLEWARE.insert(0, 'debug_toolbar.middleware.DebugToolbarMiddleware')

INTERNAL_IPS = [
    '127.0.0.1',
    '::1',
    'localhost',
]

DEBUG_TOOLBAR_CONFIG = {
    'SHOW_TOOLBAR_CALLBACK': (
        lambda request: DEBUG
        and not is_testing
        and not request.headers.get('HX-Request')
        and 'text/event-stream' not in request.headers.get('Accept', '')
        and not request.GET.get('no_toolbar')
    ),
}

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
                'django.template.context_processors.csp',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'orders.context_processors.cart_context',
                'support.context_processors.support_context',
                'menu.context_processors.navigation_context',
            ],
        },
    },
]

WSGI_APPLICATION = 'config.wsgi.application'

use_postgres_for_tests = is_testing and env_bool('TEST_WITH_POSTGRES', False)
db_engine = os.getenv('DB_ENGINE', '').strip()

if is_testing and not use_postgres_for_tests:
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': BASE_DIR / 'test_db.sqlite3',
        }
    }
elif use_postgres_for_tests or 'postgresql' in db_engine:
    if use_postgres_for_tests and db_engine and 'postgresql' not in db_engine:
        raise ImproperlyConfigured(
            'PostgreSQL DB_ENGINE is required when TEST_WITH_POSTGRES=1'
        )
    resolved_engine = db_engine or 'django.db.backends.postgresql'
    db_name = os.getenv('DB_NAME', '').strip()
    db_user = os.getenv('DB_USER', '').strip()
    db_password = os.getenv('DB_PASSWORD', '').strip()
    if (not is_testing or use_postgres_for_tests) and (
        not db_name or not db_user or not db_password
    ):
        raise ImproperlyConfigured(
            'DB_NAME, DB_USER, and DB_PASSWORD environment variables are required for PostgreSQL'
        )
    if not is_testing and not DEBUG and db_password.lower() in {
        'postgres',
        'change_this_to_a_secure_db_password',
    }:
        raise ImproperlyConfigured(
            'DB_PASSWORD must not use default or placeholder credentials when DEBUG=False'
        )
    DATABASES = {
        'default': {
            'ENGINE': resolved_engine,
            'NAME': db_name,
            'USER': db_user,
            'PASSWORD': db_password,
            'HOST': os.getenv('DB_HOST', 'localhost'),
            'PORT': os.getenv('DB_PORT', '5432'),
        }
    }
else:
    if not is_testing and not DEBUG:
        raise ImproperlyConfigured('PostgreSQL database engine is required when DEBUG=False')
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': BASE_DIR / 'db.sqlite3',
        }
    }

PASSWORD_HASHERS = [
    'django.contrib.auth.hashers.Argon2PasswordHasher',
    'django.contrib.auth.hashers.PBKDF2PasswordHasher',
    'django.contrib.auth.hashers.PBKDF2SHA1PasswordHasher',
    'django.contrib.auth.hashers.BCryptSHA256PasswordHasher',
    'django.contrib.auth.hashers.ScryptPasswordHasher',
]

PASSWORD_RESET_TIMEOUT = env_int(
    'PASSWORD_RESET_TIMEOUT', DEFAULT_PASSWORD_RESET_TIMEOUT
)
if not (MIN_PASSWORD_RESET_TIMEOUT <= PASSWORD_RESET_TIMEOUT <= MAX_PASSWORD_RESET_TIMEOUT):
    raise ImproperlyConfigured(
        f'PASSWORD_RESET_TIMEOUT must be between {MIN_PASSWORD_RESET_TIMEOUT} '
        f'and {MAX_PASSWORD_RESET_TIMEOUT} seconds'
    )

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

AUTH_USER_MODEL = 'accounts.User'

LANGUAGE_CODE = 'uk'

TIME_ZONE = 'Europe/Kyiv'

USE_I18N = True

USE_TZ = True

STATIC_URL = 'static/'
STATICFILES_DIRS = [BASE_DIR / 'static'] if (BASE_DIR / 'static').exists() else []
STATIC_ROOT = BASE_DIR / 'staticfiles'

STORAGES = {
    'default': {
        'BACKEND': 'django.core.files.storage.FileSystemStorage',
    },
    'private_attachments': {
        'BACKEND': 'support.storage.PrivateAttachmentStorage',
    },
    'staticfiles': {
        'BACKEND': (
            'whitenoise.storage.CompressedManifestStaticFilesStorage'
            if not is_testing and not DEBUG
            else 'django.contrib.staticfiles.storage.StaticFilesStorage'
        ),
    },
}

MEDIA_URL = '/media/'
MEDIA_ROOT = BASE_DIR / 'media'
PRIVATE_MEDIA_ROOT = (
    Path(tempfile.gettempdir()) / 'double_bite_test_private_media'
    if is_testing
    else BASE_DIR / 'private_media'
)

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

ADMIN_NAME = env_str('ADMIN_NAME', 'Double Bite Admin')
ADMIN_EMAIL = os.getenv('ADMIN_EMAIL', 'admin@doublebite.ua').strip()
ADMINS = [(ADMIN_NAME, ADMIN_EMAIL)] if ADMIN_EMAIL else []

LOGS_DIR = BASE_DIR.parent / 'logs' if (BASE_DIR.parent / 'logs').exists() else BASE_DIR / 'logs'
LOG_TO_FILE = not is_testing and env_bool('LOG_TO_FILE', True)
if LOG_TO_FILE:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)

ACTIVE_LOG_HANDLERS = ['console', 'file'] if LOG_TO_FILE else ['console']
REQUEST_LOG_HANDLERS = (
    [*ACTIVE_LOG_HANDLERS, 'mail_admins']
    if not DEBUG and not is_testing and ADMINS
    else ACTIVE_LOG_HANDLERS
)

LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'filters': {
        'secret_redaction': {
            '()': 'config.logging_filters.SecretRedactionFilter',
        },
    },
    'formatters': {
        'verbose': {
            'format': '{levelname} {asctime} {module} {message}',
            'style': '{',
        },
    },
    'handlers': {
        'console': {
            'class': 'logging.StreamHandler',
            'formatter': 'verbose',
            'filters': ['secret_redaction'],
        },
        'file': {
            'class': 'logging.handlers.RotatingFileHandler',
            'filename': LOGS_DIR / 'double_bite.log',
            'maxBytes': 5 * 1024 * 1024,
            'backupCount': 5,
            'encoding': 'utf-8',
            'delay': True,
            'formatter': 'verbose',
            'filters': ['secret_redaction'],
        },
        'mail_admins': {
            'level': 'ERROR',
            'class': 'django.utils.log.AdminEmailHandler',
            'filters': ['secret_redaction'],
        },
    },
    'loggers': {
        'support': {
            'handlers': ACTIVE_LOG_HANDLERS,
            'level': 'INFO',
            'propagate': True,
        },
        'orders': {
            'handlers': ACTIVE_LOG_HANDLERS,
            'level': 'WARNING',
            'propagate': True,
        },
        'accounts': {
            'handlers': ACTIVE_LOG_HANDLERS,
            'level': 'INFO',
            'propagate': True,
        },
        'menu': {
            'handlers': ACTIVE_LOG_HANDLERS,
            'level': 'INFO',
            'propagate': True,
        },
        'config': {
            'handlers': ACTIVE_LOG_HANDLERS,
            'level': 'INFO',
            'propagate': True,
        },
        'httpx': {
            'handlers': ACTIVE_LOG_HANDLERS,
            'level': 'WARNING',
            'propagate': False,
        },
        'httpcore': {
            'handlers': ACTIVE_LOG_HANDLERS,
            'level': 'WARNING',
            'propagate': False,
        },
        'django.request': {
            'handlers': REQUEST_LOG_HANDLERS,
            'level': 'ERROR',
            'propagate': False,
        },
        'django.security': {
            'handlers': ACTIVE_LOG_HANDLERS,
            'level': 'WARNING',
            'propagate': False,
        },
    },
}

if is_testing:
    EMAIL_BACKEND = 'django.core.mail.backends.locmem.EmailBackend'
else:
    EMAIL_BACKEND = env_str('EMAIL_BACKEND', 'django.core.mail.backends.smtp.EmailBackend')

EMAIL_HOST = env_str('EMAIL_HOST', 'localhost')
EMAIL_PORT = env_int('EMAIL_PORT', 1025)
EMAIL_USE_TLS = env_bool('EMAIL_USE_TLS', False)
EMAIL_USE_SSL = env_bool('EMAIL_USE_SSL', False)
if EMAIL_USE_TLS and EMAIL_USE_SSL:
    raise ImproperlyConfigured('EMAIL_USE_TLS and EMAIL_USE_SSL cannot both be True')
EMAIL_TIMEOUT = env_int('EMAIL_TIMEOUT', 10)
EMAIL_HOST_USER = os.getenv('EMAIL_HOST_USER', '')
EMAIL_HOST_PASSWORD = os.getenv('EMAIL_HOST_PASSWORD', '')
DEFAULT_FROM_EMAIL = env_str('DEFAULT_FROM_EMAIL', 'Double Bite <noreply@doublebite.ua>')

STRIPE_PUBLIC_KEY = os.getenv('STRIPE_PUBLIC_KEY', '')
STRIPE_SECRET_KEY = os.getenv('STRIPE_SECRET_KEY', '')
STRIPE_WEBHOOK_SECRET = os.getenv('STRIPE_WEBHOOK_SECRET', '')
STRIPE_ORDER_SUCCESS_STATUS = env_str('STRIPE_ORDER_SUCCESS_STATUS', 'PAID')

redis_url = os.getenv('REDIS_URL', '').strip()
if is_testing and not env_bool('TEST_WITH_REDIS', False):
    CACHES = {
        'default': {
            'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
            'LOCATION': 'double-bite-test-cache',
        }
    }
else:
    if not redis_url and not DEBUG and not is_testing:
        raise ImproperlyConfigured('REDIS_URL environment variable is required when DEBUG=False')
    if is_testing and not redis_url:
        raise ImproperlyConfigured('REDIS_URL environment variable is required when TEST_WITH_REDIS=1')
    if redis_url:
        CACHES = {
            'default': {
                'BACKEND': 'django.core.cache.backends.redis.RedisCache',
                'LOCATION': redis_url,
                'OPTIONS': {
                    'socket_connect_timeout': 2,
                    'socket_timeout': 2,
                },
            }
        }
    else:
        CACHES = {
            'default': {
                'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
            }
        }

AUTHENTICATION_BACKENDS = [
    'django.contrib.auth.backends.ModelBackend',
    'allauth.account.auth_backends.AuthenticationBackend',
]

ACCOUNT_ADAPTER = 'accounts.adapter.DoubleBiteAccountAdapter'
ACCOUNT_EMAIL_SUBJECT_PREFIX = ''
ACCOUNT_USER_MODEL_USERNAME_FIELD = None
ACCOUNT_LOGIN_METHODS = {'email'}
ACCOUNT_SIGNUP_FIELDS = ['email*']
ACCOUNT_EMAIL_VERIFICATION = 'mandatory'
ACCOUNT_EMAIL_CONFIRMATION_EXPIRE_DAYS = 1
ACCOUNT_MAX_EMAIL_ADDRESSES = 3
ACCOUNT_LOGOUT_ON_PASSWORD_CHANGE = False
SOCIALACCOUNT_EMAIL_VERIFICATION = 'mandatory'
SOCIALACCOUNT_AUTO_SIGNUP = True
SOCIALACCOUNT_EMAIL_AUTHENTICATION = False
SOCIALACCOUNT_EMAIL_AUTHENTICATION_AUTO_CONNECT = False
SOCIALACCOUNT_ADAPTER = 'accounts.adapter.AccountSecuritySocialAdapter'
LOGIN_REDIRECT_URL = 'accounts:profile'

SOCIALACCOUNT_PROVIDERS = {
    'google': {
        'APPS': [
            {
                'client_id': os.getenv('GOOGLE_CLIENT_ID', ''),
                'secret': os.getenv('GOOGLE_CLIENT_SECRET', ''),
                'key': '',
            },
        ],
        'SCOPE': [
            'profile',
            'email',
        ],
        'AUTH_PARAMS': {
            'access_type': 'online',
        },
    },
    'github': {
        'APPS': [
            {
                'client_id': os.getenv('GITHUB_CLIENT_ID', ''),
                'secret': os.getenv('GITHUB_CLIENT_SECRET', ''),
                'key': '',
            },
        ],
        'SCOPE': [
            'user:email',
        ],
    },
}

