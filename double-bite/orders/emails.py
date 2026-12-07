import logging
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from config.emails import resolve_site_domain, resolve_site_protocol, send_templated_email
from config.validators import normalize_email
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from .models import Order, PaymentStatus
from .receipts import ReceiptData, ReceiptService

logger = logging.getLogger('orders')


def _extract_field(obj: Any, key: str) -> Any:
    if obj is None:
        return None
    if isinstance(obj, dict):
        return obj.get(key)
    return getattr(obj, key, None)


def _clean_email(value: Any) -> str:
    if not value:
        return ''
    return value.strip() if isinstance(value, str) else str(value)


def _resolve_order_email(order: Any, *candidates: Any) -> str:
    for candidate in candidates:
        cleaned = _clean_email(candidate)
        if cleaned:
            return cleaned

    customer_email = _clean_email(getattr(order, 'customer_email', None))
    if customer_email:
        return customer_email

    user = getattr(order, 'user', None)
    if user:
        user_email = _clean_email(getattr(user, 'email', None))
        if user_email:
            return user_email

    return ''


def get_tracking_url(order: Any, domain: str | None = None, protocol: str | None = None) -> str:
    path = reverse('orders:tracking', kwargs={'order_number': order.order_number})
    token = getattr(order, 'access_token', None)
    if token:
        path = f'{path}?t={token}'
    effective_domain = resolve_site_domain(domain)
    effective_protocol = resolve_site_protocol(protocol)
    return f'{effective_protocol}://{effective_domain}{path}'


def get_receipt_url(order: Any, domain: str | None = None, protocol: str | None = None) -> str:
    path = reverse('orders:order_receipt_pdf', kwargs={'order_number': order.order_number})
    token = getattr(order, 'access_token', None)
    if token:
        path = f'{path}?t={token}'
    effective_domain = resolve_site_domain(domain)
    effective_protocol = resolve_site_protocol(protocol)
    return f'{effective_protocol}://{effective_domain}{path}'


def _build_order_email_context(
    order: Any,
    domain: str | None = None,
    protocol: str | None = None,
    receipt_data: ReceiptData | None = None,
) -> dict[str, Any]:
    effective_domain = resolve_site_domain(domain)
    effective_protocol = resolve_site_protocol(protocol)
    tracking_url = get_tracking_url(
        order,
        domain=effective_domain,
        protocol=effective_protocol,
    )
    receipt_url = get_receipt_url(
        order,
        domain=effective_domain,
        protocol=effective_protocol,
    )
    ctx: dict[str, Any] = {
        'order': order,
        'tracking_url': tracking_url,
        'receipt_url': receipt_url,
        'protocol': effective_protocol,
        'domain': effective_domain,
    }
    if receipt_data is not None:
        ctx['receipt'] = receipt_data
    return ctx


def _claim_receipt_send_slot(
    order: Any,
    *,
    fallback_email: str = '',
) -> tuple[Any, datetime | None, bool]:
    order_pk = getattr(order, 'pk', None)
    if not order_pk:
        return order, None, True

    with transaction.atomic():
        locked_order = (
            Order.objects.select_for_update(of=('self',))
            .select_related('applied_promotion', 'user')
            .prefetch_related('items')
            .get(pk=order_pk)
        )
        if locked_order.receipt_sent_at is not None:
            order.receipt_sent_at = locked_order.receipt_sent_at
            order.receipt_number = locked_order.receipt_number
            order.receipt_issued_at = locked_order.receipt_issued_at
            order.receipt_fiscal_code = locked_order.receipt_fiscal_code
            return locked_order, None, False

        ReceiptService.ensure_receipt_metadata(locked_order)

        claim_ts = timezone.now()
        update_fields = ['receipt_sent_at', 'updated_at']
        locked_order.receipt_sent_at = claim_ts

        if fallback_email and not (locked_order.customer_email or '').strip():
            normalized = normalize_email(fallback_email)
            if normalized:
                try:
                    validate_email(normalized)
                    locked_order.customer_email = normalized
                    update_fields.append('customer_email')
                except ValidationError:
                    pass

        locked_order.save(update_fields=update_fields)
        order.receipt_number = locked_order.receipt_number
        order.receipt_issued_at = locked_order.receipt_issued_at
        order.receipt_fiscal_code = locked_order.receipt_fiscal_code
        order.receipt_sent_at = locked_order.receipt_sent_at
        order.customer_email = locked_order.customer_email
        order.updated_at = locked_order.updated_at
        return locked_order, claim_ts, True


def _release_receipt_send_slot(order: Any, claim_ts: datetime | None) -> None:
    order_pk = getattr(order, 'pk', None)
    if not order_pk or claim_ts is None:
        return
    with transaction.atomic():
        Order.objects.filter(pk=order_pk, receipt_sent_at=claim_ts).update(
            receipt_sent_at=None
        )
    order.receipt_sent_at = None


def send_order_confirmation_email(
    order: Any,
    recipient_email: str | None = None,
    domain: str | None = None,
    protocol: str | None = None,
) -> int:
    to_email = _resolve_order_email(order, recipient_email)
    if not to_email:
        return 0

    attach_receipt = not getattr(order, 'is_online_payment', False)
    if not attach_receipt:
        context = _build_order_email_context(order, domain=domain, protocol=protocol)
        return send_templated_email(
            subject=f'Double Bite: Замовлення #{order.order_number} підтверджено!',
            template_prefix='emails/order_confirmation',
            context=context,
            recipient_list=[to_email],
        )

    locked_order, claim_ts, claimed = _claim_receipt_send_slot(order, fallback_email=to_email)
    if not claimed:
        return 0

    try:
        receipt_data = ReceiptService.build_receipt_data(
            locked_order,
            domain=domain,
            protocol=protocol,
        )
        pdf_bytes = ReceiptService.build_receipt_pdf(
            locked_order,
            domain=domain,
            protocol=protocol,
            receipt_data=receipt_data,
        )
        filename = ReceiptService.get_receipt_filename(locked_order.order_number)
        context = _build_order_email_context(
            locked_order,
            domain=domain,
            protocol=protocol,
            receipt_data=receipt_data,
        )
        sent = send_templated_email(
            subject=f'Double Bite: Замовлення #{locked_order.order_number} підтверджено!',
            template_prefix='emails/order_confirmation',
            context=context,
            recipient_list=[to_email],
            fail_silently=False,
            attachments=[(filename, pdf_bytes, 'application/pdf')],
        )
    except Exception as exc:  # noqa: BLE001
        logger.error(
            'Failed to send confirmation receipt email for order %s: %s',
            getattr(locked_order, 'order_number', ''),
            exc,
        )
        _release_receipt_send_slot(order, claim_ts)
        return 0

    if sent <= 0:
        _release_receipt_send_slot(order, claim_ts)
    return sent


def send_order_status_update_email(
    order: Any,
    recipient_email: str | None = None,
    domain: str | None = None,
    protocol: str | None = None,
) -> int:
    to_email = _resolve_order_email(order, recipient_email)
    if not to_email:
        return 0

    context = _build_order_email_context(order, domain=domain, protocol=protocol)
    status_display = order.get_status_display()
    return send_templated_email(
        subject=f'Double Bite: Статус замовлення #{order.order_number} оновлено — {status_display}',
        template_prefix='emails/status_update',
        context=context,
        recipient_list=[to_email],
    )


def send_stripe_receipt_email(
    order: Any,
    session: Any = None,
    recipient_email: str | None = None,
    domain: str | None = None,
    protocol: str | None = None,
) -> int:
    cust_details = _extract_field(session, 'customer_details')
    to_email = _resolve_order_email(
        order,
        recipient_email,
        _extract_field(cust_details, 'email'),
        _extract_field(session, 'customer_email'),
    )
    if not to_email:
        return 0

    locked_order, claim_ts, claimed = _claim_receipt_send_slot(
        order,
        fallback_email=to_email,
    )
    if not claimed:
        return 0

    try:
        receipt_data = ReceiptService.build_receipt_data(
            locked_order,
            domain=domain,
            protocol=protocol,
        )
        pdf_bytes = ReceiptService.build_receipt_pdf(
            locked_order,
            domain=domain,
            protocol=protocol,
            receipt_data=receipt_data,
        )
        filename = ReceiptService.get_receipt_filename(locked_order.order_number)
        context = _build_order_email_context(
            locked_order,
            domain=domain,
            protocol=protocol,
            receipt_data=receipt_data,
        )
        sent = send_templated_email(
            subject=f'Double Bite: Квитанція про успішну оплату замовлення #{locked_order.order_number}',
            template_prefix='emails/stripe_receipt',
            context=context,
            recipient_list=[to_email],
            fail_silently=False,
            attachments=[(filename, pdf_bytes, 'application/pdf')],
        )
    except Exception as exc:  # noqa: BLE001
        logger.error(
            'Failed to send Stripe fiscal receipt email for order %s: %s',
            getattr(locked_order, 'order_number', ''),
            exc,
        )
        _release_receipt_send_slot(order, claim_ts)
        return 0

    if sent <= 0:
        _release_receipt_send_slot(order, claim_ts)
    return sent


def _parse_refund_amount(order: Any, charge: Any) -> Any:
    refund_amount = None
    if charge:
        amt = _extract_field(charge, 'amount_refunded')
        if amt is not None and not isinstance(amt, bool):
            try:
                raw_dec = Decimal(str(amt))
                if raw_dec.is_finite():
                    refund_amount = (raw_dec / Decimal(100)).quantize(Decimal('0.01'))
            except (InvalidOperation, ValueError, TypeError):
                refund_amount = None
    if refund_amount is None and hasattr(order, 'total_amount'):
        refund_amount = order.total_amount
    return refund_amount


def send_refund_notice_email(
    order: Any,
    charge: Any = None,
    recipient_email: str | None = None,
    domain: str | None = None,
    protocol: str | None = None,
) -> int:
    billing_details = _extract_field(charge, 'billing_details')
    to_email = _resolve_order_email(
        order,
        recipient_email,
        _extract_field(billing_details, 'email'),
        _extract_field(charge, 'receipt_email'),
    )
    if not to_email:
        return 0

    context = _build_order_email_context(order, domain=domain, protocol=protocol)
    context['refund_amount'] = _parse_refund_amount(order, charge)
    context['is_partial_refund'] = (
        getattr(order, 'payment_status', '') == PaymentStatus.PARTIALLY_REFUNDED
    )
    return send_templated_email(
        subject=f'Double Bite: Повернення коштів за замовлення #{order.order_number}',
        template_prefix='emails/refund_notice',
        context=context,
        recipient_list=[to_email],
    )
