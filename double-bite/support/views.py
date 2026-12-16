import asyncio
import json
import logging
from collections.abc import AsyncGenerator
from typing import Any

from asgiref.sync import sync_to_async
from config.security import (
    consume_rate_limit,
    get_client_ip,
    rate_limit_429_response,
)
from django.db import close_old_connections
from django.http import (
    HttpRequest,
    HttpResponse,
    JsonResponse,
    StreamingHttpResponse,
)
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from orders.middleware import get_guest_token

from support import services as support_services
from support.agent.client import GeminiSupportAgent
from support.audit import link_ai_turn_audit_messages
from support.http import (
    check_dual_rate_limit,
    no_store_json,
    parse_after_id,
    parse_chat_message_payload,
    parse_escalation_payload,
    parse_json_body,
    resolve_sse_after_id,
)
from support.media import (
    MediaValidationError,
    ValidatedImage,
    read_attachment_bytes,
    user_can_access_attachment,
    validate_uploaded_images,
)
from support.models import (
    ChatSession,
    ChatSessionStatus,
    MessageRole,
    MessageSource,
)
from support.realtime import subscribe_client_session_events
from support.selectors import (
    OPERATOR_HISTORY_PREFIX,
    get_chat_attachment_by_id,
    get_client_session_snapshot,
    get_session_llm_history,
    is_operator_connected,
    serialize_client_message,
)
from support.services import (
    ChatSessionService,
    InvalidMessageError,
    InvalidSessionStateError,
    SessionNotFoundError,
    SupportDeskService,
    save_chat_message,
)
from support.streaming import (
    close_non_atomic_connections,
    close_thread_connections,
    iter_async_gen_new_loop,
    iter_async_gen_sync,
    iter_async_gen_threaded,
)

logger = logging.getLogger('support')

_save_message = save_chat_message
_get_history = get_session_llm_history
_close_non_atomic_connections = close_non_atomic_connections
_close_thread_connections = close_thread_connections
_iter_async_gen_new_loop = iter_async_gen_new_loop
_iter_async_gen_threaded = iter_async_gen_threaded
_iter_async_gen_sync = iter_async_gen_sync
_parse_after_id = parse_after_id
_parse_json_body = parse_json_body
_resolve_sse_after_id = resolve_sse_after_id
_serialize_client_message = serialize_client_message
_is_operator_connected = is_operator_connected

__all__ = [
    'OPERATOR_HISTORY_PREFIX',
    '_close_non_atomic_connections',
    '_close_thread_connections',
    '_get_history',
    '_is_operator_connected',
    '_iter_async_gen_new_loop',
    '_iter_async_gen_sync',
    '_iter_async_gen_threaded',
    '_parse_after_id',
    '_parse_json_body',
    '_resolve_sse_after_id',
    '_save_message',
    '_serialize_client_message',
    'chat_attachment_view',
    'chat_escalate_view',
    'chat_events_view',
    'chat_history_view',
    'chat_message_view',
    'chat_reset_view',
    'chat_stream_view',
    'close_old_connections',
]


def _resolve_client_session_for_events(request: HttpRequest) -> ChatSession | None:
    _close_non_atomic_connections()
    try:
        user = getattr(request, 'user', None)
        if (user is None or not user.is_authenticated) and not get_guest_token(
            request, create=False
        ):
            return None
        return ChatSessionService.get_latest_session(request)
    finally:
        _close_non_atomic_connections()


def _not_escalated_conflict(
    error_message: str,
    *,
    is_escalated: bool = False,
    status: str = ChatSessionStatus.ACTIVE,
) -> JsonResponse:
    return no_store_json(
        {
            'error': error_message,
            'error_code': 'SESSION_NOT_ESCALATED',
            'is_escalated': is_escalated,
            'status': status,
        },
        status=409,
    )


async def chat_stream_view(request: HttpRequest) -> HttpResponse:
    if request.method != 'POST':
        return HttpResponse('Method Not Allowed', status=405)

    raw_message, uploaded_files, parse_err = parse_chat_message_payload(request)
    if parse_err is not None:
        return parse_err

    user_text = str(raw_message or '').replace('\x00', '').strip()
    if not user_text and not uploaded_files:
        return JsonResponse(
            {
                'error': 'Повідомлення не може бути порожнім.',
                'error_code': 'EMPTY_MESSAGE',
            },
            status=400,
        )
    if len(user_text) > 2000:
        user_text = user_text[:2000]

    rate_limit_resp = await sync_to_async(
        check_dual_rate_limit, thread_sensitive=True
    )(
        request,
        ip_bucket='chat_stream_ip',
        session_bucket='chat_stream_session',
        limit=10,
        period=60,
        message='Забагато запитів. Ліміт: 10 повідомлень на хвилину.',
        create_guest=True,
        consume_fn=consume_rate_limit,
    )
    if rate_limit_resp is not None:
        return rate_limit_resp

    validated_images: list[ValidatedImage] = []
    if uploaded_files:
        try:
            validated_images = await sync_to_async(
                validate_uploaded_images, thread_sensitive=True
            )(uploaded_files)
        except MediaValidationError as exc:
            return JsonResponse(
                {'error': str(exc), 'error_code': exc.error_code},
                status=400,
            )

    session = await sync_to_async(
        ChatSessionService.get_or_create_active_session, thread_sensitive=True
    )(request)
    if session.is_escalated or session.status == ChatSessionStatus.ESCALATED:
        return JsonResponse(
            {
                'error': 'Запит передано оператору, очікуйте або почніть новий чат.',
                'error_code': 'SESSION_ESCALATED',
                'is_escalated': True,
                'status': session.status,
            },
            status=409,
        )

    session_uuid = session.session_uuid
    user_msg = await sync_to_async(_save_message, thread_sensitive=True)(
        session_uuid,
        MessageRole.USER,
        user_text,
        attachments=validated_images,
    )
    user_msg_id = user_msg.id if user_msg is not None else None
    history = await sync_to_async(_get_history, thread_sensitive=True)(session_uuid)
    agent = GeminiSupportAgent()

    async def event_generator() -> AsyncGenerator[str, None]:
        assistant_chunks: list[str] = []
        assistant_structured_payload: dict[str, Any] | None = None
        stream: Any = None
        stream_closed = False

        async def _close_stream() -> None:
            nonlocal stream_closed
            if stream_closed or stream is None:
                return
            stream_closed = True
            aclose = getattr(stream, 'aclose', None)
            if callable(aclose):
                await aclose()

        try:
            agent.current_user_message_id = user_msg_id
            stream = agent.stream_chat_response(
                history,
                request=request,
                session=session,
            )
            async for event in stream:
                if 'token' in event:
                    assistant_chunks.append(event['token'])
                if 'payment_card' in event and isinstance(event['payment_card'], dict):
                    assistant_structured_payload = event['payment_card']
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"

            full_reply = ''.join(assistant_chunks).strip()
            assistant_msg = None
            if full_reply or assistant_structured_payload is not None:
                assistant_msg = await sync_to_async(_save_message, thread_sensitive=True)(
                    session_uuid,
                    MessageRole.ASSISTANT,
                    full_reply,
                    structured_payload=assistant_structured_payload,
                    skip_if_operator_taken=True,
                )
            audit_log_id = getattr(agent, 'last_audit_log_id', None)
            if audit_log_id:
                await sync_to_async(
                    link_ai_turn_audit_messages, thread_sensitive=True
                )(
                    audit_log_id,
                    user_message_id=user_msg_id,
                    assistant_message_id=(
                        assistant_msg.id if assistant_msg is not None else None
                    ),
                )
            yield f"data: {json.dumps({'done': True})}\n\n"
        except asyncio.CancelledError:
            logger.info('Chat stream client disconnected (session=%s)', session_uuid)
            await _close_stream()
            raise
        except Exception:
            logger.exception('Stream error')
            err_payload = json.dumps(
                {'error': 'Виникла помилка під час формування відповіді.'},
                ensure_ascii=False,
            )
            yield f'data: {err_payload}\n\n'
        finally:
            try:
                await _close_stream()
            finally:
                await sync_to_async(
                    _close_non_atomic_connections, thread_sensitive=True
                )()

    stream_content: Any = (
        event_generator()
        if hasattr(request, 'scope')
        else _iter_async_gen_sync(event_generator())
    )
    response = StreamingHttpResponse(
        stream_content,
        content_type='text/event-stream',
    )
    response['Cache-Control'] = 'no-cache, no-store'
    response['X-Accel-Buffering'] = 'no'
    response['X-Chat-Session-UUID'] = str(session_uuid)
    return response


@require_POST
def chat_escalate_view(request: HttpRequest) -> HttpResponse:
    parsed, error_response = parse_escalation_payload(request)
    if error_response is not None or parsed is None:
        return error_response or JsonResponse({'error': 'Невірний формат JSON.'}, status=400)

    rate_limit_resp = check_dual_rate_limit(
        request,
        ip_bucket='chat_escalate_ip',
        session_bucket='chat_escalate_session',
        limit=5,
        period=60,
        message='Забагато запитів. Ліміт: 5 викликів оператора на хвилину.',
        create_guest=True,
        consume_fn=consume_rate_limit,
    )
    if rate_limit_resp is not None:
        return rate_limit_resp

    now = timezone.now()
    session = ChatSessionService.get_or_create_active_session(request)
    try:
        ticket = ChatSessionService.escalate_session(
            session=session,
            reason=parsed['reason'],
            details=parsed['details'],
            customer_phone=parsed['customer_phone'],
            now=now,
        )
    except InvalidSessionStateError as exc:
        is_escalated, current_status = ChatSessionService.get_session_conflict_state(session.pk)
        return no_store_json(
            {
                'error': str(exc),
                'is_escalated': is_escalated,
                'status': current_status,
            },
            status=409,
        )

    snapshot = get_client_session_snapshot(session, ticket=ticket)
    return no_store_json({
        'status': session.status,
        'session_uuid': str(session.session_uuid),
        'ticket_id': ticket.id,
        'is_escalated': session.is_escalated,
        'operator_connected': snapshot['operator_connected'],
        'is_working_hours': support_services.is_within_working_hours(now=now),
        'working_hours_label': support_services.get_working_hours_label(),
        'off_hours_notice': support_services.format_off_hours_notice(),
        'last_message_id': snapshot['last_message_id'],
        'messages': snapshot['messages'],
    })


@require_POST
def chat_message_view(request: HttpRequest) -> HttpResponse:
    raw_message, uploaded_files, parse_err = parse_chat_message_payload(request)
    if parse_err is not None:
        return parse_err

    try:
        cleaned_text = support_services.validate_message_content(
            raw_message,
            allow_empty=bool(uploaded_files),
        )
    except InvalidMessageError as exc:
        err_body: dict[str, Any] = {'error': str(exc)}
        if raw_message is None or (
            isinstance(raw_message, str) and not raw_message.strip()
        ):
            err_body['error_code'] = 'EMPTY_MESSAGE'
        return JsonResponse(err_body, status=400)

    rate_limit_resp = check_dual_rate_limit(
        request,
        ip_bucket='chat_message_ip',
        session_bucket='chat_message_session',
        limit=20,
        period=60,
        message='Забагато запитів. Ліміт: 20 повідомлень на хвилину.',
        create_guest=False,
        consume_fn=consume_rate_limit,
    )
    if rate_limit_resp is not None:
        return rate_limit_resp

    validated_images: list[ValidatedImage] = []
    if uploaded_files:
        try:
            validated_images = validate_uploaded_images(uploaded_files)
        except MediaValidationError as exc:
            return JsonResponse(
                {'error': str(exc), 'error_code': exc.error_code},
                status=400,
            )

    session = ChatSessionService.get_active_session(request)
    if session is None:
        latest = ChatSessionService.get_latest_session(request)
        if latest is not None and latest.status == ChatSessionStatus.RESOLVED:
            return _not_escalated_conflict(
                'Звернення завершено. Натисніть «Новий діалог», '
                'щоб почати нову розмову.',
                status=ChatSessionStatus.RESOLVED,
            )
        return _not_escalated_conflict(
            'Повідомлення оператору можна надсилати лише в ескальованій сесії.',
            status=ChatSessionStatus.ACTIVE,
        )

    if session.status != ChatSessionStatus.ESCALATED:
        return _not_escalated_conflict(
            'Повідомлення оператору можна надсилати лише в ескальованій сесії.',
            status=session.status,
        )

    if request.user.is_authenticated and session.user_id is None:
        session = ChatSessionService.attach_guest_session_to_user(request, session)

    try:
        msg = SupportDeskService.send_customer_message(
            session,
            cleaned_text,
            source=MessageSource.WEB,
            attachments=validated_images,
        )
    except InvalidMessageError as exc:
        return JsonResponse(
            {'error': str(exc), 'error_code': 'EMPTY_MESSAGE'},
            status=400,
        )
    except (InvalidSessionStateError, SessionNotFoundError) as exc:
        is_escalated, current_status = ChatSessionService.get_session_conflict_state(session.pk)
        return _not_escalated_conflict(
            str(exc),
            is_escalated=is_escalated,
            status=current_status,
        )

    return no_store_json(
        {
            'message': serialize_client_message(msg),
            'is_working_hours': support_services.is_within_working_hours(),
            'working_hours_label': support_services.get_working_hours_label(),
            'off_hours_notice': support_services.format_off_hours_notice(),
        },
        status=201,
    )


@require_POST
def chat_reset_view(request: HttpRequest) -> HttpResponse:
    limited, retry_after = consume_rate_limit(
        'chat_reset_ip', get_client_ip(request), 10, 60
    )
    if limited:
        return rate_limit_429_response(
            request,
            retry_after,
            'Забагато запитів. Спробуйте пізніше.',
            json_body=True,
        )

    new_session = ChatSessionService.reset_active_session(request)
    return no_store_json({
        'status': 'ok',
        'session_uuid': str(new_session.session_uuid),
        'message': 'Сесію успішно скинуто.',
    })


@require_GET
def chat_history_view(request: HttpRequest) -> JsonResponse:
    after_id, after_id_error = _parse_after_id(request.GET.get('after_id'))
    if after_id_error is not None:
        return JsonResponse({'error': after_id_error}, status=400)

    working_hours = support_services.is_within_working_hours()
    working_hours_label = support_services.get_working_hours_label()
    off_hours_notice = support_services.format_off_hours_notice()

    empty_payload = {
        'session_uuid': None,
        'status': ChatSessionStatus.ACTIVE,
        'is_escalated': False,
        'operator_connected': False,
        'is_working_hours': working_hours,
        'working_hours_label': working_hours_label,
        'off_hours_notice': off_hours_notice,
        'last_message_id': 0,
        'messages': [],
    }

    if not request.user.is_authenticated and not get_guest_token(request, create=False):
        return no_store_json(empty_payload)

    session = ChatSessionService.get_latest_session(request)
    if not session:
        return no_store_json(empty_payload)

    snapshot = get_client_session_snapshot(session, after_id=after_id)
    return no_store_json({
        'session_uuid': str(session.session_uuid),
        'status': session.status,
        'is_escalated': session.is_escalated,
        'operator_connected': snapshot['operator_connected'],
        'is_working_hours': working_hours,
        'working_hours_label': working_hours_label,
        'off_hours_notice': off_hours_notice,
        'last_message_id': snapshot['last_message_id'],
        'messages': snapshot['messages'],
    })


@require_http_methods(['GET'])
async def chat_events_view(request: HttpRequest) -> HttpResponse:
    after_id, after_id_error = _resolve_sse_after_id(request)
    if after_id_error is not None:
        return no_store_json({'error': after_id_error}, status=400)

    session = await sync_to_async(
        _resolve_client_session_for_events, thread_sensitive=True
    )(request)
    if session is None:
        return no_store_json({'error': 'Активну сесію чату не знайдено.'}, status=404)

    if not hasattr(request, 'scope'):
        fallback = HttpResponse(
            'Потік подій доступний лише через ASGI.',
            status=503,
            content_type='text/plain; charset=utf-8',
        )
        fallback['Cache-Control'] = 'no-store'
        fallback['X-SSE-Fallback'] = 'polling'
        return fallback

    response = StreamingHttpResponse(
        subscribe_client_session_events(
            session.session_uuid,
            after_id=after_id,
        ),
        content_type='text/event-stream',
    )
    response['Cache-Control'] = 'no-cache, no-store'
    response['X-Accel-Buffering'] = 'no'
    return response


@require_GET
def chat_attachment_view(request: HttpRequest, attachment_id: int) -> HttpResponse:
    attachment = get_chat_attachment_by_id(attachment_id)
    if attachment is None:
        return no_store_json(
            {'error': 'Вкладення не знайдено.', 'error_code': 'NOT_FOUND'},
            status=404,
        )

    if not user_can_access_attachment(request, attachment):
        return no_store_json(
            {'error': 'Доступ заборонено.', 'error_code': 'FORBIDDEN'},
            status=403,
        )

    payload = read_attachment_bytes(attachment)
    if payload is None:
        return no_store_json(
            {'error': 'Файл вкладення не знайдено.', 'error_code': 'NOT_FOUND'},
            status=404,
        )

    response = HttpResponse(payload, content_type='image/webp')
    response['Cache-Control'] = 'private, max-age=3600'
    response['X-Content-Type-Options'] = 'nosniff'
    return response
