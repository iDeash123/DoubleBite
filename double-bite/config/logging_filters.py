import logging
import os
import re
from urllib.parse import urlsplit

from django.conf import settings

SECRET_SETTINGS_KEYS: tuple[str, ...] = (
    'GEMINI_API_KEY',
    'STRIPE_SECRET_KEY',
    'STRIPE_WEBHOOK_SECRET',
    'TELEGRAM_BOT_TOKEN',
    'TELEGRAM_WEBHOOK_SECRET',
    'SECRET_KEY',
)

_SECRET_SUB_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r'Bearer\s+[A-Za-z0-9._\-]{12,}'), '[REDACTED]'),
    (re.compile(r'AIza[0-9A-Za-z_\-]{20,}'), '[REDACTED]'),
    (re.compile(r'sk_(?:live|test)_[0-9A-Za-z]{12,}'), '[REDACTED]'),
    (re.compile(r'whsec_[0-9A-Za-z]{12,}'), '[REDACTED]'),
    (re.compile(r'(/file)?/bot[^/\s\'"]+/'), r'\1/bot[REDACTED]/'),
    (re.compile(r'(?:bot|\b)\d{7,12}:[A-Za-z0-9_\-]{30,}\b'), '[REDACTED]'),
    (
        re.compile(
            r'((?:rediss?|postgres(?:ql)?|amqps?|https?)://[^:@\s/]*:)[^@\s/]+(@)'
        ),
        r'\1[REDACTED]\2',
    ),
    (re.compile(r'([?&]t=)[A-Za-z0-9_\-]{16,}'), r'\1[REDACTED]'),
)

_EXCEPTION_FORMATTER = logging.Formatter()


def _collect_runtime_secrets() -> list[str]:
    if not settings.configured:
        return []
    candidates: set[str] = set()
    for key in SECRET_SETTINGS_KEYS:
        secret_val = str(getattr(settings, key, '') or '').strip()
        if len(secret_val) >= 8:
            candidates.add(secret_val)
    email_pw = os.getenv('EMAIL_HOST_PASSWORD', '').strip()
    if len(email_pw) >= 8:
        candidates.add(email_pw)
    databases = getattr(settings, 'DATABASES', None)
    if isinstance(databases, dict):
        default_db = databases.get('default')
        if isinstance(default_db, dict):
            db_pw = str(default_db.get('PASSWORD') or '').strip()
            if len(db_pw) >= 6:
                candidates.add(db_pw)
    caches_cfg = getattr(settings, 'CACHES', None)
    if isinstance(caches_cfg, dict):
        default_cache = caches_cfg.get('default')
        if isinstance(default_cache, dict):
            location = str(default_cache.get('LOCATION') or '').strip()
            if '://' in location and '@' in location:
                try:
                    parsed = urlsplit(location)
                    if parsed.password and len(parsed.password) >= 6:
                        candidates.add(parsed.password)
                except ValueError:
                    pass
    return sorted(candidates, key=len, reverse=True)


def redact_secrets(text: str) -> str:
    cleaned = str(text or '')
    if not cleaned:
        return ''
    for secret_val in _collect_runtime_secrets():
        if secret_val in cleaned:
            cleaned = cleaned.replace(secret_val, '[REDACTED]')
    for pattern, replacement in _SECRET_SUB_RULES:
        cleaned = pattern.sub(replacement, cleaned)
    return cleaned


def sanitize_log_text(text: str) -> str:
    redacted = redact_secrets(text)
    return redacted.replace('\r', '\\r').replace('\n', '\\n')


def mask_email(raw_email: str | None) -> str:
    cleaned = str(raw_email or '').replace('\r', '').replace('\n', '').strip().lower()
    if not cleaned:
        return ''
    if '@' not in cleaned:
        return '***'
    local, domain = cleaned.split('@', 1)
    prefix = local[:1] if local else ''
    return f'{prefix}***@{domain}'


class SecretRedactionFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except (TypeError, ValueError):
            rendered = str(record.msg)
        record.msg = sanitize_log_text(rendered)
        record.args = None
        if record.exc_text:
            record.exc_text = redact_secrets(record.exc_text)
        elif record.exc_info:
            record.exc_text = redact_secrets(
                _EXCEPTION_FORMATTER.formatException(record.exc_info)
            )
        return True
