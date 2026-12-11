import json
import uuid
from collections.abc import Callable
from typing import Any

from config.security import consume_rate_limit, get_client_ip, rate_limit_429_response
from django.http import HttpRequest, HttpResponse, JsonResponse
from orders.middleware import get_guest_token

from support.media import extract_uploaded_files
from support.models import TicketReason

_INT64_MAX = 2**63 - 1
CLIENT_ESCALATION_REASONS = frozenset({
    TicketReason.HUMAN_REQUESTED,
    TicketReason.COMPLAINT,
    TicketReason.ORDER_ISSUE,
    TicketReason.BOT_CONFUSED,
})


def no_store_json(payload: dict[str, Any], *, status: int = 200) -> JsonResponse:
    response = JsonResponse(payload, status=status)
    response['Cache-Control'] = 'no-store'
    return response


def parse_optional_uuid(raw: str | None) -> uuid.UUID | None:
    cleaned = (raw or '').strip()
    if not cleaned:
        return None
    try:
        return uuid.UUID(cleaned)
    except ValueError:
        return None


def parse_after_id(raw_value: str | None) -> tuple[int | None, str | None]:
    if raw_value is None or raw_value == '':
        return None, None
    cleaned = raw_value.strip()
    if not cleaned.isascii() or not cleaned.isdigit():
        return None, 'Параметр after_id має бути цілим невідʼємним числом.'
    value = int(cleaned)
    if value > _INT64_MAX:
        return None, 'Параметр after_id перевищує допустиме значення.'
    return value, None


def resolve_sse_after_id(request: HttpRequest) -> tuple[int | None, str | None]:
    query_after_id, error = parse_after_id(request.GET.get('after_id'))
    if error is not None:
        return None, error

    header_after_id, header_error = parse_after_id(
        request.headers.get('Last-Event-ID')
    )
    if header_error is not None:
        header_after_id = None

    if query_after_id is not None and header_after_id is not None:
        return max(query_after_id, header_after_id), None
    if header_after_id is not None:
        return header_after_id, None
    return query_after_id, None


def parse_json_body(
    request: HttpRequest,
    *,
    allow_empty: bool = False,
) -> tuple[dict[str, Any] | None, JsonResponse | None]:
    content_type = (request.content_type or '').lower()
    if allow_empty and content_type in (
        'application/x-www-form-urlencoded',
        'multipart/form-data',
    ):
        return {k: v for k, v in request.POST.items()}, None

    raw_body = request.body
    if allow_empty and (not raw_body or not raw_body.strip()):
        return {}, None
    try:
        parsed = json.loads(raw_body.decode('utf-8'))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None, JsonResponse({'error': 'Невірний формат JSON.'}, status=400)
    if not isinstance(parsed, dict):
        return None, JsonResponse({'error': 'Невірний формат JSON.'}, status=400)
    return parsed, None


def parse_chat_message_payload(
    request: HttpRequest,
    *,
    allow_form_urlencoded: bool = False,
    empty_body_as_empty_message: bool = False,
) -> tuple[Any, list[Any], JsonResponse | None]:
    content_type = (request.content_type or '').lower()
    if content_type.startswith('multipart/form-data'):
        return request.POST.get('message', ''), extract_uploaded_files(request), None
    if allow_form_urlencoded and content_type == 'application/x-www-form-urlencoded':
        return request.POST.get('message'), [], None
    if empty_body_as_empty_message and (not request.body or not request.body.strip()):
        return None, [], no_store_json(
            {
                'error': 'Повідомлення не може бути порожнім.',
                'error_code': 'EMPTY_MESSAGE',
            },
            status=400,
        )
    data, error_response = parse_json_body(request, allow_empty=False)
    if error_response is not None or data is None:
        return (
            None,
            [],
            error_response or no_store_json({'error': 'Невірний формат JSON.'}, status=400),
        )
    return data.get('message'), [], None


def parse_escalation_payload(
    request: HttpRequest,
) -> tuple[dict[str, str] | None, JsonResponse | None]:
    data, error_response = parse_json_body(request, allow_empty=True)
    if error_response is not None or data is None:
        return None, error_response or JsonResponse({'error': 'Невірний формат JSON.'}, status=400)

    raw_reason = data.get('reason')
    if raw_reason is not None and not isinstance(raw_reason, str):
        return None, JsonResponse({'error': 'Невірний формат причини звернення.'}, status=400)
    if isinstance(raw_reason, str) and '\x00' in raw_reason:
        return None, JsonResponse({'error': 'Причина містить неприпустимі символи.'}, status=400)
    normalized_reason = (
        raw_reason.strip()
        if isinstance(raw_reason, str) and raw_reason.strip() in CLIENT_ESCALATION_REASONS
        else TicketReason.HUMAN_REQUESTED
    )

    raw_details = data.get('details')
    if raw_details is not None and not isinstance(raw_details, str):
        return None, JsonResponse({'error': 'Невірний формат опису звернення.'}, status=400)
    if isinstance(raw_details, str) and '\x00' in raw_details:
        return None, JsonResponse({'error': 'Опис містить неприпустимі символи.'}, status=400)
    details = (
        raw_details.strip()[:1000]
        if isinstance(raw_details, str) and raw_details.strip()
        else 'Клієнт запросив підключення адміністратора.'
    )

    raw_phone = data.get('customer_phone')
    if raw_phone is not None and not isinstance(raw_phone, str):
        return None, JsonResponse({'error': 'Невірний формат номера телефону.'}, status=400)
    if isinstance(raw_phone, str) and '\x00' in raw_phone:
        return None, JsonResponse({'error': 'Телефон містить неприпустимі символи.'}, status=400)
    customer_phone = raw_phone.strip()[:20] if isinstance(raw_phone, str) else ''

    return {
        'reason': normalized_reason,
        'details': details,
        'customer_phone': customer_phone,
    }, None


def resolve_rate_limit_identity(
    request: HttpRequest,
    *,
    create_guest: bool = True,
) -> str:
    user = getattr(request, 'user', None)
    if user is not None and user.is_authenticated:
        return f'user:{user.id}'
    token = get_guest_token(request, create=create_guest)
    return f'guest:{token}' if token else ''


def check_dual_rate_limit(
    request: HttpRequest,
    *,
    ip_bucket: str,
    session_bucket: str,
    limit: int,
    period: int,
    message: str,
    create_guest: bool = False,
    consume_fn: Callable[..., tuple[bool, int]] = consume_rate_limit,
) -> HttpResponse | None:
    ip = get_client_ip(request)
    session_identity = resolve_rate_limit_identity(request, create_guest=create_guest)
    ip_limited, ip_retry_after = consume_fn(ip_bucket, ip, limit, period)
    session_limited = False
    session_retry_after = 0
    if session_identity:
        session_limited, session_retry_after = consume_fn(
            session_bucket, session_identity, limit, period
        )
    if ip_limited or session_limited:
        return rate_limit_429_response(
            request,
            max(ip_retry_after, session_retry_after),
            message,
            json_body=True,
        )
    return None
