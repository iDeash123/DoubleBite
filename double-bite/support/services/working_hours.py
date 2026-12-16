import sys
import threading
import uuid
from collections.abc import Callable, Sequence
from contextlib import nullcontext
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from config.constants import (
    DEFAULT_RESTAURANT_HOTLINE,
    DEFAULT_SUPPORT_WORK_END_HOUR,
    DEFAULT_SUPPORT_WORK_START_HOUR,
)
from config.validators import extract_phone_digits
from django.conf import settings
from django.db import transaction
from django.http import HttpRequest
from django.utils import timezone
from orders.middleware import get_guest_token, get_pre_login_guest_token
from orders.models import Order

from support.models import (
    ChatSession,
    ChatSessionStatus,
    MessageSource,
    TicketStatus,
)
from support.permissions import is_support_operator
from support.realtime import publish_desk_event, publish_session_event

from .exceptions import (
    InvalidMessageError,
    OperatorPermissionError,
    SessionNotFoundError,
)

_INT32_MAX = 2**31 - 1
_ACTIVE_SESSION_STATUSES = (ChatSessionStatus.ACTIVE, ChatSessionStatus.ESCALATED)
_OPEN_TICKET_STATUSES = (TicketStatus.OPEN, TicketStatus.IN_PROGRESS)
_SQLITE_SUPPORT_LOCK = threading.RLock()
MAX_SUPPORT_MESSAGE_LENGTH = 2000

_VALID_MESSAGE_SOURCES = frozenset(choice[0] for choice in MessageSource.choices)
_CUSTOMER_MESSAGE_SOURCES = frozenset({MessageSource.WEB})
_OPERATOR_MESSAGE_SOURCES = frozenset({MessageSource.WEB, MessageSource.TELEGRAM})


def _get_publish_session_event() -> Callable[..., Any]:
    pkg = sys.modules.get('support.services')
    if pkg is not None:
        fn = getattr(pkg, 'publish_session_event', None)
        if callable(fn):
            return fn
    return publish_session_event


def _get_publish_desk_event() -> Callable[..., Any]:
    pkg = sys.modules.get('support.services')
    if pkg is not None:
        fn = getattr(pkg, 'publish_desk_event', None)
        if callable(fn):
            return fn
    return publish_desk_event


def get_restaurant_hotline() -> str:
    hotline = getattr(settings, 'RESTAURANT_HOTLINE', DEFAULT_RESTAURANT_HOTLINE)
    return str(hotline or DEFAULT_RESTAURANT_HOTLINE)


def get_support_working_hours() -> tuple[int, int]:
    start = int(
        getattr(settings, 'SUPPORT_WORK_START_HOUR', DEFAULT_SUPPORT_WORK_START_HOUR)
    )
    end = int(
        getattr(settings, 'SUPPORT_WORK_END_HOUR', DEFAULT_SUPPORT_WORK_END_HOUR)
    )
    return start, end


def get_working_hours_label() -> str:
    start_hour, end_hour = get_support_working_hours()
    return f'{start_hour:02d}:00–{end_hour:02d}:00'


def is_within_working_hours(now: datetime | None = None) -> bool:
    tz_name = getattr(settings, 'TIME_ZONE', 'Europe/Kyiv') or 'Europe/Kyiv'
    tz = ZoneInfo(tz_name)
    current = timezone.now() if now is None else now
    if timezone.is_naive(current):
        local_dt = current.replace(tzinfo=tz)
    else:
        local_dt = current.astimezone(tz)
    start_hour, end_hour = get_support_working_hours()
    return start_hour <= local_dt.hour < end_hour


def format_off_hours_notice() -> str:
    start_hour, _ = get_support_working_hours()
    label = get_working_hours_label()
    return (
        f'Зараз неробочий час ({label}). Ваше звернення збережено — '
        f'залиште деталі, і адміністратор відповість з {start_hour:02d}:00.'
    )


def get_operator_display_name(user: Any) -> str:
    if user is None:
        return 'Адміністратор ресторану'
    get_full_name = getattr(user, 'get_full_name', None)
    full_name = str(get_full_name() or '').strip() if callable(get_full_name) else ''
    if full_name:
        return full_name
    first_name = str(getattr(user, 'first_name', '') or '').strip()
    last_name = str(getattr(user, 'last_name', '') or '').strip()
    combined = f'{first_name} {last_name}'.strip()
    if combined:
        return combined
    return str(getattr(user, 'email', '') or 'Адміністратор ресторану')


def _sqlite_support_guard() -> Any:
    db_conn = transaction.get_connection()
    if db_conn.vendor == 'sqlite' and not db_conn.in_atomic_block:
        return _SQLITE_SUPPORT_LOCK
    return nullcontext()


def _get_authenticated_user(request: HttpRequest | None) -> Any | None:
    if request is None:
        return None
    user = getattr(request, 'user', None)
    if user is not None and getattr(user, 'is_authenticated', False):
        return user
    return None


def _get_candidate_guest_tokens(request: HttpRequest | None) -> list[str]:
    if request is None:
        return []
    tokens: list[str] = []
    guest_token = get_guest_token(request, create=False)
    if guest_token:
        tokens.append(guest_token)
    pre_token = get_pre_login_guest_token(request)
    if pre_token and pre_token not in tokens:
        tokens.append(pre_token)
    return tokens


def _merge_candidate_guest_memories(user: Any, tokens: Sequence[str]) -> None:
    if not tokens:
        return
    from support.memory import merge_guest_memory_to_user

    seen: set[str] = set()
    for raw_token in tokens:
        token = str(raw_token or '').strip()
        if token and token not in seen:
            seen.add(token)
            merge_guest_memory_to_user(user, token)


def _resolve_customer_phone(
    session: ChatSession,
    order: Order | None = None,
    customer_phone: str = '',
) -> str:
    raw_phone = str(customer_phone or '').strip()
    if not raw_phone and session.user and hasattr(session.user, 'phone'):
        raw_phone = str(session.user.phone or '').strip()
    if not raw_phone and order:
        raw_phone = str(order.customer_phone or '').strip()

    digits = extract_phone_digits(raw_phone, max_len=20)
    if 7 <= len(digits) <= 15:
        return f'+{digits}' if raw_phone.startswith('+') else digits
    return ''


def _resolve_session_uuid(session_or_uuid: ChatSession | uuid.UUID | str) -> uuid.UUID:
    if isinstance(session_or_uuid, ChatSession):
        return session_or_uuid.session_uuid
    if isinstance(session_or_uuid, uuid.UUID):
        return session_or_uuid
    if isinstance(session_or_uuid, str):
        try:
            return uuid.UUID(session_or_uuid)
        except ValueError as exc:
            raise SessionNotFoundError('Сесію чату не знайдено.') from exc
    raise SessionNotFoundError('Сесію чату не знайдено.')


def _lock_session(session_or_uuid: ChatSession | uuid.UUID | str) -> ChatSession:
    session_uuid = _resolve_session_uuid(session_or_uuid)
    try:
        return (
            ChatSession.objects.select_for_update(of=('self',))
            .select_related('user', 'assigned_operator')
            .get(pk=session_uuid)
        )
    except ChatSession.DoesNotExist as exc:
        raise SessionNotFoundError('Сесію чату не знайдено.') from exc


def _require_operator(operator: Any, *, allow_none: bool = False) -> None:
    if operator is None and allow_none:
        return
    if not is_support_operator(operator) or getattr(operator, 'pk', None) is None:
        raise OperatorPermissionError('Доступ дозволено лише менеджерам підтримки.')


def validate_message_content(content: Any, *, allow_empty: bool = False) -> str:
    if content is None:
        if allow_empty:
            return ''
        raise InvalidMessageError('Повідомлення не може бути порожнім.')
    if not isinstance(content, str):
        raise InvalidMessageError('Повідомлення має бути текстом.')
    if '\x00' in content:
        raise InvalidMessageError('Повідомлення містить неприпустимі символи.')
    cleaned = content.strip()
    if not cleaned:
        if allow_empty:
            return ''
        raise InvalidMessageError('Повідомлення не може бути порожнім.')
    if len(cleaned) > MAX_SUPPORT_MESSAGE_LENGTH:
        raise InvalidMessageError(
            f'Повідомлення не може перевищувати {MAX_SUPPORT_MESSAGE_LENGTH} символів.'
        )
    return cleaned


_validate_message_content = validate_message_content


def _validate_message_source(
    source: str,
    *,
    allowed: frozenset[str] = _VALID_MESSAGE_SOURCES,
) -> str:
    if source not in allowed:
        raise ValueError(f'Некоректне джерело повідомлення: {source!r}')
    return source


def _sync_session_attrs(target: Any, source: ChatSession) -> None:
    if not isinstance(target, ChatSession) or target is source:
        return
    target.is_escalated = source.is_escalated
    target.status = source.status
    target.escalation_reason = source.escalation_reason
    target.assigned_operator = source.assigned_operator
    target.assigned_at = source.assigned_at
    target.last_message_at = source.last_message_at
    target.operator_last_read_id = source.operator_last_read_id
    target.updated_at = source.updated_at
