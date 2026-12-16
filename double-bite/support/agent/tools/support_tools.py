from typing import Any

from django.db.models import Q
from django.http import HttpRequest
from orders.codes import normalize_order_code

from support.models import (
    ChatAttachment,
    ChatSession,
    MessageRole,
    TicketReason,
)
from support.services import (
    ChatSessionService,
    SupportDeskError,
    check_order_status_for_request,
    format_order_delivery_info,
    get_latest_order_for_request,
)

from .common import _get_hotline, _parse_optional_bool, _parse_strict_int


def _handle_submit_complaint_or_escalate(
    arguments: dict[str, Any],
    request: HttpRequest | None,
    session: ChatSession | None,
    *,
    legacy_alias: bool = False,
) -> dict[str, Any]:
    raw_reason = str(arguments.get('reason') or TicketReason.HUMAN_REQUESTED).strip().upper()
    valid_reasons = {choice[0] for choice in TicketReason.choices}
    reason = raw_reason if raw_reason in valid_reasons else TicketReason.HUMAN_REQUESTED

    raw_details = str(arguments.get('details') or '').strip()
    effective_details = (
        raw_details[:1000]
        if raw_details
        else 'Клієнт звернувся за допомогою оператора.'
    )

    order_id_raw = arguments.get('order_id')
    if order_id_raw is None or isinstance(order_id_raw, bool):
        order_ref = ''
    else:
        order_ref = str(order_id_raw).strip()

    declined_photo, _ = _parse_optional_bool(
        arguments.get('customer_declined_photo'),
        'customer_declined_photo',
    )
    customer_declined_photo = bool(declined_photo)
    customer_phone = str(arguments.get('customer_phone') or '')

    if session is None and request is not None:
        session = ChatSessionService.get_or_create_active_session(request)

    order = None
    if order_ref:
        if request is not None:
            order_data = check_order_status_for_request(request, order_ref)
            if 'error' not in order_data and order_data.get('order_id'):
                from orders.models import Order

                order = (
                    Order.objects.prefetch_related('items')
                    .filter(id=order_data['order_id'])
                    .first()
                )
        elif session is not None:
            from orders.models import Order

            scoped_qs = Order.objects.prefetch_related('items')
            if session.user_id is not None:
                scoped_qs = scoped_qs.filter(user_id=session.user_id)
            elif session.guest_token:
                scoped_qs = scoped_qs.filter(
                    user__isnull=True,
                    guest_token=session.guest_token.strip(),
                )
            else:
                scoped_qs = scoped_qs.none()

            normalized_ref = normalize_order_code(order_ref)
            if normalized_ref:
                order = scoped_qs.filter(order_number__iexact=normalized_ref).first()
            if order is None:
                parsed_pk = _parse_strict_int(order_ref.lstrip('#'), min_value=1)
                if parsed_pk is not None:
                    order = scoped_qs.filter(id=parsed_pk).first()
    else:
        order = get_latest_order_for_request(request, session)

    has_attached_photos = False
    if session is not None and session.pk is not None:
        complaint_att_qs = (
            ChatAttachment.objects.filter(
                session=session,
                vision_analysis__isnull=True,
            )
            .filter(Q(message__role=MessageRole.USER) | Q(message__isnull=True))
        )
        if order is not None and order.source_chat_session_id == session.pk:
            complaint_att_qs = complaint_att_qs.filter(
                created_at__gte=order.created_at
            )
        has_attached_photos = complaint_att_qs.exists()

    is_complaint_reason = reason in (TicketReason.COMPLAINT, TicketReason.ORDER_ISSUE)
    missing_for_reply: list[str] = []
    if is_complaint_reason:
        if not raw_details:
            missing_for_reply.append('what_happened')
        if not has_attached_photos and not customer_declined_photo:
            missing_for_reply.append('photo')

    if session is not None:
        try:
            ticket = ChatSessionService.escalate_session(
                session=session,
                reason=reason,
                details=effective_details,
                order=order,
                customer_phone=customer_phone,
            )
        except SupportDeskError as exc:
            return {'error': str(exc)}
        if missing_for_reply and not session.complaint_details_requested:
            ChatSession.objects.filter(pk=session.pk).update(
                complaint_details_requested=True
            )
            session.complaint_details_requested = True
        ticket_id = ticket.id
        ticket_status = ticket.status
    else:
        ticket_id = None
        ticket_status = 'PENDING'

    order_found = order is not None
    order_number = order.order_number if order is not None else ''
    order_status_display = order.get_status_display() if order is not None else ''
    delivered_at_kyiv, delivery_info = (
        format_order_delivery_info(order) if order is not None else (None, '')
    )
    delivery_address = order.delivery_address if order is not None else ''
    items_summary = (
        [f'{item.dish_title} × {item.quantity}' for item in order.items.all()]
        if order is not None
        else []
    )
    total_amount = f'{order.total_amount:.2f}' if order is not None else ''

    return {
        'ticket_id': ticket_id,
        'status': ticket_status if legacy_alias else 'ESCALATED',
        'ticket_status': ticket_status,
        'order_found': order_found,
        'order_number': order_number,
        'order_status_display': order_status_display,
        'delivered_at_kyiv': delivered_at_kyiv,
        'delivery_info': delivery_info,
        'delivery_address': delivery_address,
        'items_summary': items_summary,
        'total_amount': total_amount,
        'has_attached_photos': has_attached_photos,
        'missing_for_reply': missing_for_reply,
        'assigned_role': 'RESTAURANT_ADMIN',
        'support_phone': _get_hotline(),
        'message': (
            'Звернення зареєстровано та передано черговому адміністратору ресторану.'
        ),
    }


def _handle_escalate_to_operator(
    arguments: dict[str, Any],
    request: HttpRequest | None,
    session: ChatSession | None,
) -> dict[str, Any]:
    return _handle_submit_complaint_or_escalate(
        arguments,
        request,
        session,
        legacy_alias=True,
    )
