import logging
from decimal import Decimal
from typing import Any

from config.constants import DEFAULT_RESTAURANT_HOTLINE
from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist, SynchronousOnlyOperation
from django.db import DatabaseError
from django.http import HttpRequest

from support.media import attachment_to_data_url
from support.memory import (
    format_customer_memory_context,
    format_session_summary_context,
    get_customer_memory,
)
from support.models import ChatAttachment, ChatSession

from ..gemini import DEFAULT_IMAGE_ONLY_PROMPT, build_multimodal_user_content

logger = logging.getLogger('support')


def get_hotline() -> str:
    hotline = getattr(settings, 'RESTAURANT_HOTLINE', DEFAULT_RESTAURANT_HOTLINE)
    return str(hotline or DEFAULT_RESTAURANT_HOTLINE)


def get_cart_context(request: HttpRequest | None) -> str:
    if not request:
        return ''
    try:
        from orders.services import CartService

        cart = CartService.get_cart(request)
        if not cart:
            return 'ПОТОЧНИЙ СТАН КОШИКА КЛІЄНТА: кошик наразі порожній.'
        available_items = [
            item
            for item in cart.items.select_related('dish', 'dish__category').all()
            if item.is_available
        ]
        if not available_items:
            return 'ПОТОЧНИЙ СТАН КОШИКА КЛІЄНТА: кошик наразі порожній.'
        items_desc = [
            f'- {item.dish.title} ({item.quantity} шт., {item.total_price} грн)'
            for item in available_items
        ]
        total_amount = sum(
            (item.total_price for item in available_items),
            Decimal('0.00'),
        )
        return (
            'ПОТОЧНИЙ СТАН КОШИКА КЛІЄНТА:\n'
            + '\n'.join(items_desc)
            + f'\nЗагальна сума: {total_amount} грн'
        )
    except (
        ImportError,
        DatabaseError,
        ObjectDoesNotExist,
        SynchronousOnlyOperation,
        AttributeError,
        KeyError,
        TypeError,
        ValueError,
    ) as exc:
        logger.warning('Failed to load cart context for support agent: %s', exc)
        return ''


def get_active_orders_context(
    request: HttpRequest | None,
    session: ChatSession | None = None,
) -> str:
    try:
        from orders.middleware import get_guest_token
        from orders.models import Order, OrderStatus

        active_statuses = (
            OrderStatus.PENDING,
            OrderStatus.PAID,
            OrderStatus.PREPARING,
            OrderStatus.ON_WAY,
        )
        user_id: int | None = None
        guest_token = ''
        if session is not None and session.user_id is not None:
            user_id = session.user_id
        elif session is not None and session.guest_token:
            guest_token = session.guest_token.strip()
        elif request is not None:
            req_user = getattr(request, 'user', None)
            if req_user is not None and getattr(req_user, 'is_authenticated', False):
                user_id = req_user.pk
            else:
                guest_token = str(get_guest_token(request, create=False) or '').strip()

        if user_id is not None:
            orders_qs = Order.objects.filter(
                user_id=user_id,
                status__in=active_statuses,
            ).order_by('-created_at', '-id')[:3]
        elif guest_token:
            orders_qs = Order.objects.filter(
                user__isnull=True,
                guest_token=guest_token,
                status__in=active_statuses,
            ).order_by('-created_at', '-id')[:3]
        else:
            return ''

        orders = list(orders_qs)
        if not orders:
            return ''
        lines = [
            f'- #{o.order_number}: {o.get_status_display()} ({o.total_amount:.2f} грн)'
            for o in orders
        ]
        return 'АКТИВНІ ЗАМОВЛЕННЯ КЛІЄНТА:\n' + '\n'.join(lines)
    except (
        ImportError,
        DatabaseError,
        ObjectDoesNotExist,
        SynchronousOnlyOperation,
        AttributeError,
        KeyError,
        TypeError,
        ValueError,
    ) as exc:
        logger.warning('Failed to load active orders context for support agent: %s', exc)
        return ''


def build_dynamic_context(
    request: HttpRequest | None,
    session: ChatSession | None = None,
    *,
    cart_context_fn: Any = None,
    orders_context_fn: Any = None,
) -> str:
    sections: list[str] = []
    try:
        memory = get_customer_memory(session=session, request=request)
        memory_context = format_customer_memory_context(memory)
        if memory_context:
            sections.append(memory_context)
    except (DatabaseError, ObjectDoesNotExist, SynchronousOnlyOperation) as exc:
        logger.warning('Failed to load customer memory context: %s', exc)

    summary_context = format_session_summary_context(session)
    if summary_context:
        sections.append(summary_context)

    cart_fn = cart_context_fn or get_cart_context
    cart_context = cart_fn(request)
    if cart_context:
        sections.append(cart_context)

    orders_fn = orders_context_fn or get_active_orders_context
    orders_context = orders_fn(request, session)
    if orders_context:
        sections.append(orders_context)

    if not sections:
        return ''
    joined = '\n\n'.join(sections)
    return f'[КОНТЕКСТ ПОТОЧНОГО КЛІЄНТА]\n{joined}\n[/КОНТЕКСТ]'


def extract_message_media(
    msg: dict[str, Any],
) -> tuple[str, list[str], list[int]]:
    raw_content = msg.get('content', '')
    text_parts: list[str] = []
    image_urls: list[str] = []
    attachment_ids: list[int] = []

    if isinstance(raw_content, list):
        for part in raw_content:
            if isinstance(part, dict):
                part_type = part.get('type')
                if part_type == 'text':
                    txt = str(part.get('text') or '').strip()
                    if txt:
                        text_parts.append(txt)
                elif part_type == 'image_url':
                    img_obj = part.get('image_url')
                    url = (
                        img_obj.get('url')
                        if isinstance(img_obj, dict)
                        else img_obj
                    )
                    if isinstance(url, str) and url.strip().startswith('data:image/'):
                        image_urls.append(url.strip())
    elif raw_content is not None:
        txt = str(raw_content).strip()
        if txt:
            text_parts.append(txt)

    raw_attachments = msg.get('attachments')
    if isinstance(raw_attachments, list):
        for att in raw_attachments:
            if isinstance(att, ChatAttachment):
                if att.id:
                    attachment_ids.append(att.id)
                data_url = attachment_to_data_url(att)
                if data_url:
                    image_urls.append(data_url)
            elif isinstance(att, dict):
                raw_id = att.get('id')
                if isinstance(raw_id, int) and not isinstance(raw_id, bool) and raw_id > 0:
                    attachment_ids.append(raw_id)
                candidate = att.get('data_url') or att.get('url') or ''
                if isinstance(candidate, str) and candidate.strip().startswith('data:image/'):
                    image_urls.append(candidate.strip())
            elif isinstance(att, str) and att.strip().startswith('data:image/'):
                image_urls.append(att.strip())

    text = '\n'.join(text_parts).strip()
    return text, image_urls, attachment_ids


def merge_message_contents(
    prev_content: str | list[dict[str, Any]],
    next_content: str | list[dict[str, Any]],
) -> str | list[dict[str, Any]]:
    if isinstance(prev_content, str) and isinstance(next_content, str):
        return f'{prev_content}\n\n{next_content}' if prev_content else next_content

    prev_parts: list[dict[str, Any]] = (
        list(prev_content)
        if isinstance(prev_content, list)
        else ([{'type': 'text', 'text': prev_content}] if prev_content else [])
    )
    next_parts: list[dict[str, Any]] = (
        list(next_content)
        if isinstance(next_content, list)
        else ([{'type': 'text', 'text': next_content}] if next_content else [])
    )
    combined_text: list[str] = []
    combined_images: list[dict[str, Any]] = []
    for part in (*prev_parts, *next_parts):
        if part.get('type') == 'text':
            txt = str(part.get('text') or '').strip()
            if txt:
                combined_text.append(txt)
        elif part.get('type') == 'image_url':
            combined_images.append(part)

    merged_text = '\n\n'.join(combined_text).strip() or DEFAULT_IMAGE_ONLY_PROMPT
    if not combined_images:
        return merged_text
    return [{'type': 'text', 'text': merged_text}, *combined_images]


def prepend_context_to_content(
    existing: str | list[dict[str, Any]],
    context_text: str,
) -> str | list[dict[str, Any]]:
    if isinstance(existing, list):
        updated = [dict(part) for part in existing]
        for part in updated:
            if part.get('type') == 'text':
                old_text = str(part.get('text') or '')
                part['text'] = f'{context_text}\n\n{old_text}' if old_text else context_text
                return updated
        return [{'type': 'text', 'text': context_text}, *updated]
    return f'{context_text}\n\n{existing}' if existing else context_text


def normalize_gemini_messages(
    static_prefix: str,
    chat_history: list[dict[str, Any]],
    dynamic_context: str = '',
) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = [
        {'role': 'system', 'content': static_prefix}
    ]
    for msg in chat_history:
        role = msg.get('role', 'user')
        if role == 'operator':
            role = 'assistant'
        if role not in ('user', 'assistant'):
            continue

        text, image_urls, attachment_ids = extract_message_media(msg)
        has_media = bool(image_urls or attachment_ids)
        if not text and not has_media:
            continue
        if len(messages) == 1 and role == 'assistant':
            continue

        if role == 'user' and has_media:
            effective_text = text or DEFAULT_IMAGE_ONLY_PROMPT
            if attachment_ids:
                ids_str = ', '.join(f'attachment_id={att_id}' for att_id in attachment_ids)
                effective_text = f'{effective_text}\n[Прикріплені фото: {ids_str}]'
            content_value: str | list[dict[str, Any]] = build_multimodal_user_content(
                effective_text,
                image_urls,
            )
        else:
            content_value = text or DEFAULT_IMAGE_ONLY_PROMPT

        if messages[-1]['role'] == role:
            messages[-1]['content'] = merge_message_contents(
                messages[-1]['content'],
                content_value,
            )
        else:
            messages.append({'role': role, 'content': content_value})

    cleaned_context = dynamic_context.strip()
    if cleaned_context:
        target_idx: int | None = None
        for idx in range(len(messages) - 1, 0, -1):
            if messages[idx]['role'] == 'user':
                target_idx = idx
                break
        if target_idx is not None:
            messages[target_idx]['content'] = prepend_context_to_content(
                messages[target_idx]['content'],
                cleaned_context,
            )
        else:
            messages.append({'role': 'user', 'content': cleaned_context})
    return messages


def extract_latest_user_text(chat_history: list[dict[str, Any]]) -> str:
    for msg in reversed(chat_history):
        if msg.get('role') == 'user':
            text, _images, _att_ids = extract_message_media(msg)
            if text:
                return text
    return ''
