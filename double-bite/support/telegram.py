import html
import ipaddress
import json
import logging
import re
from collections.abc import Sequence
from typing import Any
from urllib.parse import urlsplit

import httpx
from config.constants import DEFAULT_TELEGRAM_MEDIA_TIMEOUT_SEC
from config.logging_filters import redact_secrets
from django.conf import settings
from django.db import DatabaseError, IntegrityError
from django.utils import timezone

from support.emails import get_desk_ticket_url
from support.media import attachment_to_telegram_jpeg_bytes
from support.models import (
    ChatAttachment,
    ChatMessage,
    ChatSessionStatus,
    MessageRole,
    MessageSource,
    SupportTicket,
    TicketStatus,
)
from support.selectors import format_session_customer_name
from support.services import (
    format_order_delivery_info,
    get_operator_display_name,
    get_support_working_hours,
    get_working_hours_label,
    is_within_working_hours,
)

logger = logging.getLogger('support')

TELEGRAM_API_BASE_URL = 'https://api.telegram.org'
DEFAULT_TELEGRAM_TIMEOUT = 4.0
TELEGRAM_TOPIC_NAME_LIMIT = 128
TELEGRAM_MESSAGE_LIMIT = 4096
TELEGRAM_CAPTION_LIMIT = 1024
TELEGRAM_EXCERPT_LIMIT = 8
TELEGRAM_ESCALATION_MAX_PHOTOS = 10
TELEGRAM_MEDIA_GROUP_MAX_ITEMS = 10


def get_telegram_bot_token() -> str:
    return str(getattr(settings, 'TELEGRAM_BOT_TOKEN', '') or '').strip()


def get_telegram_support_chat_id() -> int | None:
    raw = getattr(settings, 'TELEGRAM_SUPPORT_CHAT_ID', '')
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    cleaned = str(raw).strip()
    if not cleaned:
        return None
    try:
        return int(cleaned)
    except ValueError:
        return None


def get_telegram_webhook_secret() -> str:
    return str(getattr(settings, 'TELEGRAM_WEBHOOK_SECRET', '') or '').strip()


def is_telegram_enabled() -> bool:
    return bool(
        getattr(settings, 'TELEGRAM_BOT_ENABLED', False)
        and get_telegram_bot_token()
        and get_telegram_support_chat_id() is not None
    )


def call_telegram_api(
    method: str,
    payload: dict[str, Any] | None = None,
    *,
    timeout: float = DEFAULT_TELEGRAM_TIMEOUT,
) -> Any:
    token = get_telegram_bot_token()
    if not token:
        return None

    url = f'{TELEGRAM_API_BASE_URL}/bot{token}/{method}'
    try:
        response = httpx.post(url, json=payload or {}, timeout=timeout)
    except (httpx.HTTPError, OSError, ValueError) as exc:
        logger.warning(
            'Telegram API %s request failed: %s',
            method,
            redact_secrets(str(exc) or type(exc).__name__),
        )
        return None

    try:
        data = response.json()
    except ValueError:
        logger.warning(
            'Telegram API %s returned non-JSON response (status=%s)',
            method,
            response.status_code,
        )
        return None

    if response.status_code >= 400 or not isinstance(data, dict) or not data.get('ok'):
        description = (
            data.get('description')
            if isinstance(data, dict)
            else f'HTTP {response.status_code}'
        )
        logger.warning(
            'Telegram API %s error (status=%s): %s',
            method,
            response.status_code,
            description,
        )
        return None

    return data.get('result')


def get_telegram_media_timeout() -> float:
    raw = getattr(
        settings,
        'TELEGRAM_MEDIA_TIMEOUT_SEC',
        DEFAULT_TELEGRAM_MEDIA_TIMEOUT_SEC,
    )
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return float(DEFAULT_TELEGRAM_MEDIA_TIMEOUT_SEC)
    return max(1.0, value)


def call_telegram_multipart_api(
    method: str,
    data: dict[str, Any],
    files: dict[str, Any] | list[tuple[str, Any]],
    *,
    timeout: float | None = None,
) -> Any:
    token = get_telegram_bot_token()
    if not token:
        return None

    url = f'{TELEGRAM_API_BASE_URL}/bot{token}/{method}'
    resolved_timeout = (
        get_telegram_media_timeout() if timeout is None else float(timeout)
    )
    try:
        response = httpx.post(
            url,
            data=data,
            files=files,
            timeout=resolved_timeout,
        )
    except (httpx.HTTPError, OSError, ValueError) as exc:
        logger.warning(
            'Telegram multipart API %s request failed: %s',
            method,
            redact_secrets(str(exc) or type(exc).__name__),
        )
        return None

    try:
        parsed = response.json()
    except ValueError:
        logger.warning(
            'Telegram multipart API %s returned non-JSON response (status=%s)',
            method,
            response.status_code,
        )
        return None

    if (
        response.status_code >= 400
        or not isinstance(parsed, dict)
        or not parsed.get('ok')
    ):
        description = (
            parsed.get('description')
            if isinstance(parsed, dict)
            else f'HTTP {response.status_code}'
        )
        logger.warning(
            'Telegram multipart API %s error (status=%s): %s',
            method,
            response.status_code,
            description,
        )
        return None

    return parsed.get('result')


def _attachment_to_telegram_jpeg_bytes(attachment: ChatAttachment) -> bytes | None:
    return attachment_to_telegram_jpeg_bytes(attachment)


def download_telegram_file(
    file_id: str,
    *,
    max_bytes: int,
    timeout: float | None = None,
) -> tuple[bytes | None, str]:
    cleaned_id = str(file_id or '').strip()
    if not cleaned_id or max_bytes <= 0:
        return None, ''
    token = get_telegram_bot_token()
    if not token:
        return None, ''

    resolved_timeout = (
        get_telegram_media_timeout() if timeout is None else float(timeout)
    )
    file_meta = call_telegram_api(
        'getFile',
        {'file_id': cleaned_id},
        timeout=resolved_timeout,
    )
    if not isinstance(file_meta, dict):
        return None, ''

    meta_size = file_meta.get('file_size')
    if (
        isinstance(meta_size, int)
        and not isinstance(meta_size, bool)
        and meta_size > max_bytes
    ):
        logger.warning(
            'Telegram file %s exceeds size limit (%s > %s)',
            cleaned_id,
            meta_size,
            max_bytes,
        )
        return None, ''

    file_path = str(file_meta.get('file_path') or '').strip().lstrip('/')
    if not file_path or '..' in file_path or '://' in file_path:
        return None, ''

    download_url = f'{TELEGRAM_API_BASE_URL}/file/bot{token}/{file_path}'
    try:
        with httpx.stream('GET', download_url, timeout=resolved_timeout) as response:
            if response.status_code >= 400:
                logger.warning(
                    'Telegram file download HTTP error (status=%s) for %s',
                    response.status_code,
                    cleaned_id,
                )
                return None, ''
            raw_content_length = response.headers.get('content-length')
            if raw_content_length:
                try:
                    if int(raw_content_length) > max_bytes:
                        logger.warning(
                            'Telegram file %s exceeds Content-Length limit (%s > %s)',
                            cleaned_id,
                            raw_content_length,
                            max_bytes,
                        )
                        return None, ''
                except ValueError:
                    pass
            chunks = bytearray()
            for chunk in response.iter_bytes(chunk_size=65536):
                if not chunk:
                    continue
                chunks.extend(chunk)
                if len(chunks) > max_bytes:
                    logger.warning(
                        'Telegram downloaded file %s exceeded stream limit (>%s bytes)',
                        cleaned_id,
                        max_bytes,
                    )
                    return None, ''
            payload = bytes(chunks)
    except (httpx.HTTPError, OSError, ValueError) as exc:
        logger.warning(
            'Telegram file download failed for %s: %s',
            cleaned_id,
            redact_secrets(str(exc) or type(exc).__name__),
        )
        return None, ''

    if not payload:
        logger.warning(
            'Telegram downloaded file %s invalid size (0 bytes, limit=%s)',
            cleaned_id,
            max_bytes,
        )
        return None, ''
    return payload, file_path


def format_telegram_topic_name(ticket: SupportTicket) -> str:
    customer_name = ' '.join(format_session_customer_name(ticket.session).split())
    reason_display = ' '.join(str(ticket.get_reason_display() or '').split())
    raw_name = f'#{ticket.id} · {customer_name} · {reason_display}'
    if len(raw_name) <= TELEGRAM_TOPIC_NAME_LIMIT:
        return raw_name
    return raw_name[: TELEGRAM_TOPIC_NAME_LIMIT - 1].rstrip() + '…'


def _escape_truncated(raw_text: str, max_escaped_len: int) -> str:
    if max_escaped_len <= 0:
        return ''
    candidate = str(raw_text or '').strip()
    escaped = html.escape(candidate, quote=False)
    if len(escaped) <= max_escaped_len:
        return escaped

    low, high = 0, len(candidate)
    best = ''
    while low <= high:
        mid = (low + high) // 2
        trimmed = candidate[:mid].rstrip()
        if trimmed and mid < len(candidate):
            trimmed += '…'
        probe = html.escape(trimmed, quote=False)
        if len(probe) <= max_escaped_len:
            best = probe
            low = mid + 1
        else:
            high = mid - 1
    return best


_HTML_TAG_RE = re.compile(r'<[^>]+>')


def _safe_truncate_html_fallback(raw_html: str, max_len: int) -> str:
    if len(raw_html) <= max_len:
        return raw_html
    plain = html.unescape(_HTML_TAG_RE.sub('', raw_html))
    return _escape_truncated(plain, max_len)


def _format_telegram_html_message(
    prefix_html: str,
    raw_content: str,
    *,
    max_len: int = TELEGRAM_MESSAGE_LIMIT,
) -> str:
    available = max_len - len(prefix_html)
    if available <= 0:
        return _safe_truncate_html_fallback(prefix_html, max_len)
    return f'{prefix_html}{_escape_truncated(raw_content, available)}'


def _split_telegram_caption(
    prefix_html: str,
    raw_content: str,
    *,
    empty_fallback_html: str,
) -> tuple[str, str | None]:
    cleaned = str(raw_content or '').strip()
    if not cleaned:
        return _safe_truncate_html_fallback(
            empty_fallback_html,
            TELEGRAM_CAPTION_LIMIT,
        ), None

    full_html = f'{prefix_html}{html.escape(cleaned, quote=False)}'
    if len(full_html) <= TELEGRAM_CAPTION_LIMIT:
        return full_html, None

    caption_html = _format_telegram_html_message(
        prefix_html,
        cleaned,
        max_len=TELEGRAM_CAPTION_LIMIT,
    )
    overflow_html = _format_telegram_html_message(
        prefix_html,
        cleaned,
        max_len=TELEGRAM_MESSAGE_LIMIT,
    )
    return caption_html, overflow_html


def _send_attachments_to_telegram_topic(
    *,
    chat_id: int,
    thread_id: int,
    attachments: Sequence[ChatAttachment],
    caption_html: str,
    overflow_text_html: str | None = None,
) -> tuple[bool, int | None, int]:
    prepared: list[tuple[ChatAttachment, bytes]] = []
    for att in attachments:
        jpg_bytes = _attachment_to_telegram_jpeg_bytes(att)
        if jpg_bytes:
            prepared.append((att, jpg_bytes))

    if not prepared:
        return False, None, 0

    any_sent = False
    first_tg_msg_id: int | None = None
    sent_attachments_count = 0
    now = timezone.now()

    for start in range(0, len(prepared), TELEGRAM_MEDIA_GROUP_MAX_ITEMS):
        batch = prepared[start : start + TELEGRAM_MEDIA_GROUP_MAX_ITEMS]
        batch_caption = caption_html if start == 0 else ''
        if len(batch) == 1:
            att, jpg_bytes = batch[0]
            data_payload: dict[str, Any] = {
                'chat_id': str(chat_id),
                'message_thread_id': str(thread_id),
            }
            if batch_caption:
                data_payload['caption'] = batch_caption
                data_payload['parse_mode'] = 'HTML'
            result = call_telegram_multipart_api(
                'sendPhoto',
                data=data_payload,
                files={'photo': ('photo.jpg', jpg_bytes, 'image/jpeg')},
            )
            if isinstance(result, dict):
                any_sent = True
                sent_attachments_count += 1
                if first_tg_msg_id is None:
                    raw_id = result.get('message_id')
                    if isinstance(raw_id, int) and not isinstance(raw_id, bool) and raw_id > 0:
                        first_tg_msg_id = raw_id
                ChatAttachment.objects.filter(
                    pk=att.pk,
                    synced_to_telegram_at__isnull=True,
                ).update(synced_to_telegram_at=now)
        else:
            media_items: list[dict[str, Any]] = []
            files_payload: dict[str, Any] = {}
            for idx, (_att, jpg_bytes) in enumerate(batch):
                attach_key = f'photo_{idx}'
                media_entry: dict[str, Any] = {
                    'type': 'photo',
                    'media': f'attach://{attach_key}',
                }
                if idx == 0 and batch_caption:
                    media_entry['caption'] = batch_caption
                    media_entry['parse_mode'] = 'HTML'
                media_items.append(media_entry)
                files_payload[attach_key] = (
                    f'{attach_key}.jpg',
                    jpg_bytes,
                    'image/jpeg',
                )
            result = call_telegram_multipart_api(
                'sendMediaGroup',
                data={
                    'chat_id': str(chat_id),
                    'message_thread_id': str(thread_id),
                    'media': json.dumps(media_items, ensure_ascii=False),
                },
                files=files_payload,
            )
            if isinstance(result, list) and result:
                any_sent = True
                sent_attachments_count += len(batch)
                if first_tg_msg_id is None and isinstance(result[0], dict):
                    raw_id = result[0].get('message_id')
                    if isinstance(raw_id, int) and not isinstance(raw_id, bool) and raw_id > 0:
                        first_tg_msg_id = raw_id
                ChatAttachment.objects.filter(
                    pk__in=[att.pk for att, _ in batch],
                    synced_to_telegram_at__isnull=True,
                ).update(synced_to_telegram_at=now)

    if any_sent and overflow_text_html:
        call_telegram_api(
            'sendMessage',
            {
                'chat_id': chat_id,
                'message_thread_id': thread_id,
                'text': overflow_text_html,
                'parse_mode': 'HTML',
            },
        )

    return any_sent, first_tg_msg_id, sent_attachments_count


def _is_telegram_button_url_allowed(url: str) -> bool:
    if not url:
        return False
    parsed = urlsplit(url)
    if parsed.scheme.lower() not in ('http', 'https'):
        return False
    host = (parsed.hostname or '').strip().lower().rstrip('.')
    if not host or host in ('localhost', 'testserver'):
        return False
    if host.endswith(('.localhost', '.local', '.internal')):
        return False
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        return '.' in host
    return not (
        ip_obj.is_loopback
        or ip_obj.is_private
        or ip_obj.is_link_local
        or ip_obj.is_unspecified
        or ip_obj.is_reserved
        or ip_obj.is_multicast
    )


def build_ticket_control_keyboard(
    ticket: SupportTicket,
    *,
    force_closed: bool = False,
) -> dict[str, Any]:
    session = ticket.session
    if (
        force_closed
        or ticket.status == TicketStatus.RESOLVED
        or session.status != ChatSessionStatus.ESCALATED
    ):
        return {'inline_keyboard': []}

    desk_url = get_desk_ticket_url(ticket)
    include_url_button = _is_telegram_button_url_allowed(desk_url)
    is_claimed = (
        ticket.status == TicketStatus.IN_PROGRESS
        or session.assigned_operator_id is not None
    )

    if not is_claimed:
        second_row: list[dict[str, str]] = [
            {'text': '✅ Завершити', 'callback_data': f'resolve:{ticket.id}'},
        ]
        if include_url_button:
            second_row.append({'text': '🖥 Відкрити в пульті', 'url': desk_url})
        rows: list[list[dict[str, str]]] = [
            [
                {'text': '✋ Взяти в роботу', 'callback_data': f'claim:{ticket.id}'},
                {'text': '🤖 Повернути AI', 'callback_data': f'return_ai:{ticket.id}'},
            ],
            second_row,
        ]
    else:
        rows = [
            [
                {'text': '🤖 Повернути AI', 'callback_data': f'return_ai:{ticket.id}'},
                {'text': '✅ Завершити', 'callback_data': f'resolve:{ticket.id}'},
            ],
        ]
        if include_url_button:
            rows.append([{'text': '🖥 Відкрити в пульті', 'url': desk_url}])
    return {'inline_keyboard': rows}


def build_ticket_card_text(
    ticket: SupportTicket,
    *,
    outcome: str = '',
    actor_name: str = '',
) -> str:
    session = ticket.session
    user = session.user
    customer_name = format_session_customer_name(session)
    reason_display = ticket.get_reason_display()

    if outcome == 'returned_to_ai':
        status_line = '🤖 Повернуто AI-консьєржу'
    elif outcome == 'client_reset':
        status_line = '🔄 Клієнт почав новий діалог'
    elif outcome in ('resolved', 'admin_resolved'):
        status_line = '✅ Завершено'
    elif ticket.status == TicketStatus.RESOLVED:
        status_line = (
            '🤖 Повернуто AI-консьєржу'
            if session.status == ChatSessionStatus.ACTIVE
            else '✅ Завершено'
        )
    elif ticket.status == TicketStatus.IN_PROGRESS or session.assigned_operator_id is not None:
        owner = ticket.assigned_operator or session.assigned_operator
        owner_label = (
            get_operator_display_name(owner)
            if owner is not None
            else (actor_name or 'Адміністратор (Telegram)')
        )
        status_line = f'🟡 В роботі · {owner_label}'
    else:
        status_line = '🟠 Очікує на адміністратора'

    if outcome and actor_name:
        status_line = f'{status_line} ({actor_name})'

    customer_parts = [_escape_truncated(customer_name, 200)]
    if user is not None and user.email:
        customer_parts.append(_escape_truncated(user.email, 200))
    elif ticket.order is not None and ticket.order.customer_email:
        customer_parts.append(_escape_truncated(ticket.order.customer_email, 200))
    else:
        customer_parts.append('Гість')

    phone = (
        ticket.customer_phone
        or (user.phone if user is not None and user.phone else '')
        or (ticket.order.customer_phone if ticket.order is not None and ticket.order.customer_phone else '')
    )

    start_hour, _ = get_support_working_hours()
    wh_label = get_working_hours_label()
    if is_within_working_hours():
        wh_text = f'Робочий час ({wh_label})'
    else:
        wh_text = (
            f'Поза графіком ({wh_label}) — клієнт попереджений про відповідь з {start_hour:02d}:00'
        )

    lines = [
        f'<b>Звернення #{ticket.id}</b> · {_escape_truncated(reason_display, 160)}',
        f'Статус: <b>{_escape_truncated(status_line, 240)}</b>',
        f'Клієнт: {" · ".join(customer_parts)}',
    ]
    if phone:
        lines.append(f'Телефон: <code>{_escape_truncated(phone, 64)}</code>')
    if ticket.order is not None:
        order = ticket.order
        lines.append(
            'Замовлення: '
            f'<code>{_escape_truncated(order.order_number, 64)}</code> '
            f'({_escape_truncated(order.get_status_display(), 80)}, '
            f'{order.total_amount} грн)'
        )
        delivered_at_kyiv, delivery_info = format_order_delivery_info(order)
        if delivered_at_kyiv:
            lines.append(f'Доставлено: {_escape_truncated(delivered_at_kyiv, 120)}')
        elif delivery_info:
            lines.append(f'Доставка: {_escape_truncated(delivery_info, 200)}')
        if order.delivery_address:
            lines.append(f'Адреса: {_escape_truncated(order.delivery_address, 240)}')
        order_items = list(order.items.all())
        if order_items:
            composition = ', '.join(
                f'{item.dish_title} × {item.quantity}' for item in order_items
            )
            lines.append(f'Склад: {_escape_truncated(composition, 360)}')
    if ticket.details:
        details_budget = max(
            120,
            min(800, TELEGRAM_MESSAGE_LIMIT - len('\n'.join(lines)) - 512),
        )
        safe_details = _escape_truncated(ticket.details, details_budget)
        if safe_details:
            lines.append(f'Деталі: {safe_details}')
    lines.append(f'Графік: {_escape_truncated(wh_text, 240)}')

    desk_url = get_desk_ticket_url(ticket)
    if not _is_telegram_button_url_allowed(desk_url):
        lines.append(f'Пульт: <code>{_escape_truncated(desk_url, 256)}</code>')

    recent_msgs = list(
        session.messages.filter(
            role__in=[
                MessageRole.USER,
                MessageRole.ASSISTANT,
                MessageRole.OPERATOR,
            ]
        )
        .select_related('sender_user')
        .prefetch_related('attachments')
        .order_by('-created_at', '-id')[:TELEGRAM_EXCERPT_LIMIT]
    )
    recent_msgs.reverse()

    header_block = '\n'.join(lines)
    if not recent_msgs:
        return header_block

    excerpt_lines = ['', '<b>Останні повідомлення:</b>']
    for msg in recent_msgs:
        if msg.role == MessageRole.USER:
            speaker = 'Клієнт'
        elif msg.role == MessageRole.OPERATOR:
            speaker = (
                get_operator_display_name(msg.sender_user)
                if msg.sender_user is not None
                else 'Адміністратор'
            )
        else:
            speaker = 'AI'
        snippet = _escape_truncated(' '.join((msg.content or '').split()), 240)
        att_count = len(list(msg.attachments.all()))
        if not snippet and att_count:
            snippet = f'[📷 Фото ({att_count} шт.)]' if att_count > 1 else '[📷 Фото]'
        elif att_count:
            snippet = f'{snippet} [📷 {att_count}]'
        entry = (
            f'• <b>{_escape_truncated(speaker, 120)}:</b> '
            f'{snippet}'
        )
        candidate = '\n'.join([header_block, *excerpt_lines, entry])
        if len(candidate) > TELEGRAM_MESSAGE_LIMIT - 20:
            break
        excerpt_lines.append(entry)

    if len(excerpt_lines) > 2:
        return '\n'.join([header_block, *excerpt_lines])
    return header_block


def _find_ticket_for_session(session_id: Any) -> SupportTicket | None:
    return (
        SupportTicket.objects.select_related(
            'session',
            'session__user',
            'session__assigned_operator',
            'order',
            'assigned_operator',
        )
        .filter(session_id=session_id, telegram_thread_id__isnull=False)
        .order_by('-created_at', '-id')
        .first()
    )


def _save_outbound_telegram_message_id(msg_id: int, tg_message_id: Any) -> None:
    if (
        not isinstance(tg_message_id, int)
        or isinstance(tg_message_id, bool)
        or tg_message_id <= 0
    ):
        return
    try:
        ChatMessage.objects.filter(
            pk=msg_id,
            telegram_message_id__isnull=True,
        ).update(telegram_message_id=tg_message_id)
    except (IntegrityError, DatabaseError) as exc:
        logger.warning(
            'Failed to store telegram_message_id=%s for ChatMessage %s: %s',
            tg_message_id,
            msg_id,
            exc,
        )


def sync_unsynced_session_attachments_to_telegram(
    ticket: SupportTicket,
    *,
    chat_id: int,
) -> int:
    if ticket.telegram_thread_id is None:
        return 0

    unsynced = list(
        ChatAttachment.objects.select_related('message', 'message__sender_user')
        .filter(
            session_id=ticket.session_id,
            synced_to_telegram_at__isnull=True,
        )
        .order_by('-created_at', '-id')[:TELEGRAM_ESCALATION_MAX_PHOTOS]
    )
    if not unsynced:
        return 0
    unsynced.reverse()

    grouped: list[tuple[ChatMessage | None, list[ChatAttachment]]] = []
    for att in unsynced:
        if (
            grouped
            and grouped[-1][0] is not None
            and att.message_id is not None
            and grouped[-1][0].id == att.message_id
        ):
            grouped[-1][1].append(att)
        elif grouped and grouped[-1][0] is None and att.message_id is None:
            grouped[-1][1].append(att)
        else:
            grouped.append((att.message, [att]))

    order_prefix = (
        f'📦 Замовлення <code>{_escape_truncated(ticket.order.order_number, 64)}</code>\n'
        if ticket.order is not None
        else ''
    )
    customer_name = _escape_truncated(
        format_session_customer_name(ticket.session),
        160,
    )
    sent_count = 0
    for msg, att_group in grouped:
        if msg is not None and msg.role == MessageRole.OPERATOR:
            operator_name = _escape_truncated(
                get_operator_display_name(msg.sender_user),
                160,
            )
            prefix = f'{order_prefix}💬 <b>[Веб-пульт · {operator_name}]:</b>\n'
            empty_fallback = (
                f'{order_prefix}📷 💬 <b>[Веб-пульт · {operator_name}]</b> '
                f'надіслав(ла) фото ({len(att_group)} шт.)'
            )
        else:
            prefix = f'{order_prefix}👤 <b>{customer_name}:</b>\n'
            empty_fallback = (
                f'{order_prefix}📷 👤 <b>{customer_name}</b> '
                f'надіслав(ла) фото ({len(att_group)} шт.)'
            )
        raw_text = msg.content if msg is not None else ''
        caption_html, overflow_html = _split_telegram_caption(
            prefix,
            raw_text,
            empty_fallback_html=empty_fallback,
        )
        ok, _, sent_in_group = _send_attachments_to_telegram_topic(
            chat_id=chat_id,
            thread_id=ticket.telegram_thread_id,
            attachments=att_group,
            caption_html=caption_html,
            overflow_text_html=overflow_html,
        )
        if ok:
            sent_count += sent_in_group
    return sent_count


def sync_ticket_escalated_to_telegram(ticket_id: int) -> bool:
    if not is_telegram_enabled():
        return False
    chat_id = get_telegram_support_chat_id()
    if chat_id is None:
        return False

    ticket = (
        SupportTicket.objects.select_related(
            'session',
            'session__user',
            'session__assigned_operator',
            'order',
            'assigned_operator',
        )
        .prefetch_related('order__items')
        .filter(pk=ticket_id)
        .first()
    )
    if (
        ticket is None
        or ticket.telegram_thread_id is not None
        or ticket.status == TicketStatus.RESOLVED
    ):
        return False

    topic_result = call_telegram_api(
        'createForumTopic',
        {
            'chat_id': chat_id,
            'name': format_telegram_topic_name(ticket),
        },
    )
    if not isinstance(topic_result, dict):
        return False
    thread_id = topic_result.get('message_thread_id')
    if not isinstance(thread_id, int) or isinstance(thread_id, bool) or thread_id <= 0:
        return False

    updated_rows = SupportTicket.objects.filter(
        pk=ticket.id,
        telegram_thread_id__isnull=True,
    ).update(telegram_thread_id=thread_id)
    if updated_rows == 0:
        return False
    ticket.telegram_thread_id = thread_id

    card_text = build_ticket_card_text(ticket)
    keyboard = build_ticket_control_keyboard(ticket)
    msg_result = call_telegram_api(
        'sendMessage',
        {
            'chat_id': chat_id,
            'message_thread_id': thread_id,
            'text': card_text,
            'parse_mode': 'HTML',
            'reply_markup': keyboard,
            'disable_web_page_preview': True,
        },
    )
    if isinstance(msg_result, dict):
        control_msg_id = msg_result.get('message_id')
        if (
            isinstance(control_msg_id, int)
            and not isinstance(control_msg_id, bool)
            and control_msg_id > 0
        ):
            SupportTicket.objects.filter(pk=ticket.id).update(
                telegram_control_message_id=control_msg_id
            )
            call_telegram_api(
                'pinChatMessage',
                {
                    'chat_id': chat_id,
                    'message_id': control_msg_id,
                    'disable_notification': True,
                },
            )
    sync_unsynced_session_attachments_to_telegram(ticket, chat_id=chat_id)
    return True


def sync_customer_message_to_telegram(message_id: int) -> bool:
    if not is_telegram_enabled():
        return False
    chat_id = get_telegram_support_chat_id()
    if chat_id is None:
        return False

    msg = (
        ChatMessage.objects.select_related('session', 'session__user')
        .prefetch_related('attachments')
        .filter(pk=message_id)
        .first()
    )
    if msg is None or msg.role != MessageRole.USER:
        return False

    ticket = _find_ticket_for_session(msg.session_id)
    if (
        ticket is None
        or ticket.telegram_thread_id is None
        or ticket.status == TicketStatus.RESOLVED
        or ticket.session.status != ChatSessionStatus.ESCALATED
    ):
        return False

    customer_name = _escape_truncated(
        format_session_customer_name(msg.session),
        160,
    )
    prefix = f'👤 <b>{customer_name}:</b>\n'
    all_attachments = list(msg.attachments.all())
    if all_attachments:
        unsynced = [att for att in all_attachments if att.synced_to_telegram_at is None]
        if not unsynced:
            return False
        empty_fallback = (
            f'📷 👤 <b>{customer_name}</b> надіслав(ла) фото ({len(unsynced)} шт.)'
        )
        caption_html, overflow_html = _split_telegram_caption(
            prefix,
            msg.content,
            empty_fallback_html=empty_fallback,
        )
        ok, tg_msg_id, _ = _send_attachments_to_telegram_topic(
            chat_id=chat_id,
            thread_id=ticket.telegram_thread_id,
            attachments=unsynced,
            caption_html=caption_html,
            overflow_text_html=overflow_html,
        )
        if ok:
            _save_outbound_telegram_message_id(msg.id, tg_msg_id)
        return ok

    if not (msg.content or '').strip():
        return False

    text = _format_telegram_html_message(prefix, msg.content)
    result = call_telegram_api(
        'sendMessage',
        {
            'chat_id': chat_id,
            'message_thread_id': ticket.telegram_thread_id,
            'text': text,
            'parse_mode': 'HTML',
        },
    )
    if isinstance(result, dict):
        _save_outbound_telegram_message_id(msg.id, result.get('message_id'))
        return True
    return False


def sync_operator_message_to_telegram(message_id: int) -> bool:
    if not is_telegram_enabled():
        return False
    chat_id = get_telegram_support_chat_id()
    if chat_id is None:
        return False

    msg = (
        ChatMessage.objects.select_related('session', 'sender_user')
        .prefetch_related('attachments')
        .filter(pk=message_id)
        .first()
    )
    if (
        msg is None
        or msg.role != MessageRole.OPERATOR
        or msg.source != MessageSource.WEB
    ):
        return False

    ticket = _find_ticket_for_session(msg.session_id)
    if (
        ticket is None
        or ticket.telegram_thread_id is None
        or ticket.status == TicketStatus.RESOLVED
        or ticket.session.status != ChatSessionStatus.ESCALATED
    ):
        return False

    operator_name = _escape_truncated(
        get_operator_display_name(msg.sender_user),
        160,
    )
    prefix = f'💬 <b>[Веб-пульт · {operator_name}]:</b>\n'
    all_attachments = list(msg.attachments.all())
    if all_attachments:
        unsynced = [att for att in all_attachments if att.synced_to_telegram_at is None]
        if not unsynced:
            return False
        empty_fallback = (
            f'📷 💬 <b>[Веб-пульт · {operator_name}]</b> '
            f'надіслав(ла) фото ({len(unsynced)} шт.)'
        )
        caption_html, overflow_html = _split_telegram_caption(
            prefix,
            msg.content,
            empty_fallback_html=empty_fallback,
        )
        ok, tg_msg_id, _ = _send_attachments_to_telegram_topic(
            chat_id=chat_id,
            thread_id=ticket.telegram_thread_id,
            attachments=unsynced,
            caption_html=caption_html,
            overflow_text_html=overflow_html,
        )
        if ok:
            _save_outbound_telegram_message_id(msg.id, tg_msg_id)
        return ok

    if not (msg.content or '').strip():
        return False

    text = _format_telegram_html_message(prefix, msg.content)
    result = call_telegram_api(
        'sendMessage',
        {
            'chat_id': chat_id,
            'message_thread_id': ticket.telegram_thread_id,
            'text': text,
            'parse_mode': 'HTML',
        },
    )
    if isinstance(result, dict):
        _save_outbound_telegram_message_id(msg.id, result.get('message_id'))
        return True
    return False


def sync_ticket_card_updated_to_telegram(
    ticket_id: int,
    *,
    actor_name: str = '',
    force_closed: bool = False,
    outcome: str = '',
) -> bool:
    if not is_telegram_enabled():
        return False
    chat_id = get_telegram_support_chat_id()
    if chat_id is None:
        return False

    ticket = (
        SupportTicket.objects.select_related(
            'session',
            'session__user',
            'session__assigned_operator',
            'order',
            'assigned_operator',
        )
        .prefetch_related('order__items')
        .filter(pk=ticket_id)
        .first()
    )
    if (
        ticket is None
        or ticket.telegram_thread_id is None
        or ticket.telegram_control_message_id is None
    ):
        return False

    card_text = build_ticket_card_text(
        ticket,
        outcome=outcome,
        actor_name=actor_name,
    )
    keyboard = build_ticket_control_keyboard(
        ticket,
        force_closed=force_closed,
    )
    result = call_telegram_api(
        'editMessageText',
        {
            'chat_id': chat_id,
            'message_id': ticket.telegram_control_message_id,
            'text': card_text,
            'parse_mode': 'HTML',
            'reply_markup': keyboard,
            'disable_web_page_preview': True,
        },
    )
    return result is not None


def sync_ticket_claimed_to_telegram(
    ticket_id: int,
    *,
    operator_name: str = '',
    is_takeover: bool = False,
    notify_thread: bool = True,
) -> bool:
    if not is_telegram_enabled():
        return False
    chat_id = get_telegram_support_chat_id()
    if chat_id is None:
        return False

    ticket = (
        SupportTicket.objects.select_related(
            'session',
            'session__user',
            'session__assigned_operator',
            'order',
            'assigned_operator',
        )
        .prefetch_related('order__items')
        .filter(pk=ticket_id)
        .first()
    )
    if ticket is None or ticket.telegram_thread_id is None:
        return False

    resolved_actor = operator_name or (
        get_operator_display_name(ticket.assigned_operator)
        if ticket.assigned_operator is not None
        else 'Адміністратор (Telegram)'
    )
    sync_ticket_card_updated_to_telegram(ticket.id, actor_name=resolved_actor)

    if notify_thread:
        safe_actor = html.escape(resolved_actor, quote=False)
        notice = (
            f'🔄 Діалог перехопив: <b>{safe_actor}</b>'
            if is_takeover
            else f'✋ Діалог взяв у роботу: <b>{safe_actor}</b>'
        )
        call_telegram_api(
            'sendMessage',
            {
                'chat_id': chat_id,
                'message_thread_id': ticket.telegram_thread_id,
                'text': notice,
                'parse_mode': 'HTML',
            },
        )
    return True


def sync_ticket_closed_to_telegram(
    ticket_id: int,
    *,
    outcome: str = 'resolved',
    actor_name: str = '',
) -> bool:
    if not is_telegram_enabled():
        return False
    chat_id = get_telegram_support_chat_id()
    if chat_id is None:
        return False

    ticket = (
        SupportTicket.objects.select_related(
            'session',
            'session__user',
            'session__assigned_operator',
            'order',
            'assigned_operator',
        )
        .prefetch_related('order__items')
        .filter(pk=ticket_id)
        .first()
    )
    if ticket is None or ticket.telegram_thread_id is None:
        return False

    sync_ticket_card_updated_to_telegram(
        ticket.id,
        actor_name=actor_name,
        force_closed=True,
        outcome=outcome,
    )

    safe_actor = html.escape(actor_name, quote=False) if actor_name else ''
    actor_suffix = f' ({safe_actor})' if safe_actor else ''
    if outcome == 'returned_to_ai':
        final_text = f'🤖 Діалог повернуто AI-консьєржу{actor_suffix}. Тему закрито.'
    elif outcome == 'client_reset':
        final_text = '🔄 Клієнт почав новий діалог. Тему закрито.'
    else:
        final_text = f'✅ Звернення завершено{actor_suffix}. Тему закрито.'

    call_telegram_api(
        'sendMessage',
        {
            'chat_id': chat_id,
            'message_thread_id': ticket.telegram_thread_id,
            'text': final_text,
            'parse_mode': 'HTML',
        },
    )
    call_telegram_api(
        'closeForumTopic',
        {
            'chat_id': chat_id,
            'message_thread_id': ticket.telegram_thread_id,
        },
    )
    return True


def answer_telegram_callback_query(
    callback_query_id: str,
    text: str = '',
    *,
    show_alert: bool = False,
) -> bool:
    if not is_telegram_enabled() or not callback_query_id:
        return False
    payload: dict[str, Any] = {
        'callback_query_id': callback_query_id,
        'show_alert': show_alert,
    }
    if text:
        payload['text'] = text[:200]
    result = call_telegram_api('answerCallbackQuery', payload)
    return result is not None
