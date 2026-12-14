import logging
import os
import threading
from contextlib import nullcontext
from decimal import Decimal
from typing import Any

import stripe
from config.transactions import schedule_on_commit
from config.validators import normalize_email
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import IntegrityError, transaction
from django.http import HttpRequest
from django.urls import reverse

from orders.models import Order, OrderStatus, PaymentStatus, ProcessedStripeEvent

from .pricing import (
    _append_access_token_param,
    _append_audit_note,
    _get_val,
    _parse_strict_positive_int,
    _resolve_pi_id,
    quantize_money,
)

logger = logging.getLogger('orders')
_SQLITE_WEBHOOK_LOCK = threading.Lock()


class StripeService:
    @classmethod
    def get_stripe_secret_key(cls) -> str:
        return getattr(settings, 'STRIPE_SECRET_KEY', '') or os.getenv('STRIPE_SECRET_KEY', '')

    @classmethod
    def process_webhook_event(cls, event: Any) -> bool:
        event_id = getattr(event, 'id', None) or (
            event.get('id') if isinstance(event, dict) else None
        )
        event_type = getattr(event, 'type', None) or (
            event.get('type') if isinstance(event, dict) else None
        )
        data_object = None
        if hasattr(event, 'data') and hasattr(event.data, 'object'):
            data_object = event.data.object
        elif isinstance(event, dict):
            data_object = event.get('data', {}).get('object')

        db_conn = transaction.get_connection()
        use_sqlite_lock = db_conn.vendor == 'sqlite' and not db_conn.in_atomic_block
        guard = _SQLITE_WEBHOOK_LOCK if use_sqlite_lock else nullcontext()

        with guard, transaction.atomic():
            if event_id:
                try:
                    with transaction.atomic():
                        ProcessedStripeEvent.objects.create(
                            event_id=event_id,
                            event_type=event_type or '',
                        )
                except IntegrityError:
                    logger.info('Stripe event already processed: %s', event_id)
                    return False

            if event_type in (
                'checkout.session.completed',
                'checkout.session.async_payment_succeeded',
            ) and data_object:
                cls.handle_checkout_session_completed(data_object)
            elif event_type in (
                'payment_intent.payment_failed',
                'checkout.session.async_payment_failed',
                'checkout.session.expired',
            ) and data_object:
                cls.handle_payment_failed(data_object, event_type=event_type)
            elif event_type == 'charge.refunded' and data_object:
                cls.handle_charge_refunded(data_object)

        return True

    @classmethod
    def create_checkout_session(
        cls,
        order: Order,
        request: HttpRequest | None = None,
        success_url: str | None = None,
        cancel_url: str | None = None,
    ) -> Any:
        secret_key = cls.get_stripe_secret_key()
        if not secret_key:
            raise ValueError('STRIPE_SECRET_KEY is not configured.')

        with transaction.atomic():
            locked_order = (
                Order.objects.select_for_update(of=('self',))
                .select_related('user')
                .get(pk=order.pk)
            )
            if not locked_order.is_online_payment:
                raise ValueError('Онлайн-оплата доступна лише для методу оплати ONLINE.')
            if locked_order.status != OrderStatus.PENDING:
                raise ValueError(
                    'Створення платіжної сесії можливе лише для замовлень у статусі PENDING.'
                )
            if locked_order.payment_status == PaymentStatus.PAID:
                raise ValueError('Це замовлення вже оплачено.')

            db_items = list(locked_order.items.select_related('dish').all())
            source_items = db_items if db_items else list(order.items.all())

            expected_total_cents = int(
                (quantize_money(locked_order.total_amount or Decimal('0.00')) * 100).quantize(
                    Decimal(1)
                )
            )
            discount_amount = quantize_money(locked_order.discount_amount or Decimal('0.00'))
            delivery_fee_amount = quantize_money(
                locked_order.delivery_fee_amount or Decimal('0.00')
            )
            delivery_cents = int((delivery_fee_amount * 100).quantize(Decimal(1)))

            line_items = []
            if discount_amount <= Decimal('0.00'):
                items_cents_sum = 0
                for item in source_items:
                    price = item.price if item.price is not None else Decimal('0.00')
                    unit_amount = int((price * 100).quantize(Decimal(1)))
                    qty = item.quantity or 1
                    if unit_amount > 0:
                        items_cents_sum += unit_amount * qty
                        line_items.append({
                            'price_data': {
                                'currency': 'uah',
                                'unit_amount': unit_amount,
                                'product_data': {
                                    'name': item.dish_title or 'Страва',
                                },
                            },
                            'quantity': qty,
                        })
                if line_items and delivery_cents > 0:
                    line_items.append({
                        'price_data': {
                            'currency': 'uah',
                            'unit_amount': delivery_cents,
                            'product_data': {
                                'name': 'Доставка',
                            },
                        },
                        'quantity': 1,
                    })
                    items_cents_sum += delivery_cents
                if (
                    line_items
                    and expected_total_cents > 0
                    and items_cents_sum != expected_total_cents
                ):
                    line_items = []

            if not line_items and expected_total_cents > 0:
                product_data: dict[str, Any] = {
                    'name': f'Замовлення {locked_order.order_number}',
                }
                desc_parts: list[str] = []
                if discount_amount > Decimal('0.00'):
                    desc_parts.append(f'Знижка: -{discount_amount:.2f} грн')
                if delivery_fee_amount > Decimal('0.00'):
                    desc_parts.append(f'Доставка: {delivery_fee_amount:.2f} грн')
                if desc_parts:
                    product_data['description'] = ', '.join(desc_parts)
                line_items.append({
                    'price_data': {
                        'currency': 'uah',
                        'unit_amount': expected_total_cents,
                        'product_data': product_data,
                    },
                    'quantity': 1,
                })

            if not line_items:
                raise ValueError(
                    'Сума замовлення повинна бути більшою за 0 для створення сесії оплати.'
                )

            order_pk = locked_order.pk
            order_number = locked_order.order_number
            existing_session_id = locked_order.stripe_session_id or ''
            customer_email = locked_order.customer_email or (
                locked_order.user.email if locked_order.user else ''
            )
            is_guest_order = locked_order.user_id is None and bool(locked_order.access_token)
            access_token = locked_order.access_token if is_guest_order else ''

        if existing_session_id:
            try:
                existing_session = stripe.checkout.Session.retrieve(
                    existing_session_id,
                    api_key=secret_key,
                )
                if _get_val(existing_session, 'status') == 'open' and _get_val(
                    existing_session, 'url'
                ):
                    return existing_session
            except stripe.StripeError:
                pass

        if request:
            tracking_path = reverse('orders:tracking', kwargs={'order_number': order_number})
            default_success_url = (
                request.build_absolute_uri(tracking_path) + '?session_id={CHECKOUT_SESSION_ID}'
            )
            default_cancel_url = request.build_absolute_uri(tracking_path)
        else:
            default_success_url = (
                f'/orders/tracking/{order_number}/?session_id={{CHECKOUT_SESSION_ID}}'
            )
            default_cancel_url = f'/orders/tracking/{order_number}/'

        resolved_success_url = success_url or default_success_url
        resolved_cancel_url = cancel_url or default_cancel_url
        if is_guest_order:
            resolved_success_url = _append_access_token_param(resolved_success_url, access_token)
            resolved_cancel_url = _append_access_token_param(resolved_cancel_url, access_token)

        session_params: dict[str, Any] = {
            'payment_method_types': ['card'],
            'line_items': line_items,
            'mode': 'payment',
            'client_reference_id': order_number,
            'metadata': {
                'order_number': order_number,
                'order_id': str(order_pk),
            },
            'payment_intent_data': {
                'metadata': {
                    'order_number': order_number,
                    'order_id': str(order_pk),
                },
                'description': f'Замовлення {order_number}',
            },
            'success_url': resolved_success_url,
            'cancel_url': resolved_cancel_url,
        }
        if customer_email:
            session_params['customer_email'] = customer_email

        idempotency_key = (
            f'checkout-order-{order_pk}-retry-{existing_session_id}'
            if existing_session_id
            else f'checkout-order-{order_pk}'
        )
        session = stripe.checkout.Session.create(
            api_key=secret_key,
            idempotency_key=idempotency_key,
            **session_params,
        )
        new_session_id = _get_val(session, 'id')
        if new_session_id:
            with transaction.atomic():
                locked_order = Order.objects.select_for_update().get(pk=order_pk)
                locked_order.stripe_session_id = new_session_id
                locked_order.save(update_fields=['stripe_session_id', 'updated_at'])
                order.stripe_session_id = locked_order.stripe_session_id
                order.updated_at = locked_order.updated_at
        return session

    @classmethod
    def _locate_order_for_update(
        cls,
        *,
        session_id: str = '',
        payment_intent_id: str = '',
        order_number: str = '',
        order_id: Any = None,
    ) -> Order | None:
        base_qs = Order.objects.select_for_update(of=('self',)).select_related('user')
        order = None
        if session_id:
            order = base_qs.filter(stripe_session_id=session_id).first()
        if not order and payment_intent_id:
            order = base_qs.filter(stripe_payment_intent_id=payment_intent_id).first()
        if not order and order_number:
            order = base_qs.filter(order_number=order_number).first()
        if not order and order_id is not None:
            parsed_id = _parse_strict_positive_int(order_id)
            if parsed_id is not None:
                order = base_qs.filter(id=parsed_id).first()
        return order

    @classmethod
    @transaction.atomic
    def handle_checkout_session_completed(
        cls,
        session: Any,
        target_status: str | None = None,
    ) -> Order | None:
        payment_status = _get_val(session, 'payment_status')
        if payment_status != 'paid':
            logger.warning('Checkout session payment status is not paid: %s', payment_status)
            return None

        client_ref = _get_val(session, 'client_reference_id')
        raw_session_id = _get_val(session, 'id')
        session_id = str(raw_session_id).strip() if raw_session_id else ''
        metadata = _get_val(session, 'metadata') or {}
        payment_intent = _get_val(session, 'payment_intent')

        order_number = client_ref or _get_val(metadata, 'order_number') or ''
        order_id = _get_val(metadata, 'order_id')

        order = cls._locate_order_for_update(
            session_id=session_id,
            order_number=str(order_number) if order_number else '',
            order_id=order_id,
        )
        if not order:
            logger.warning(
                'Order not found for Stripe session: order_number=%s, session_id=%s, order_id=%s',
                order_number,
                session_id,
                order_id,
            )
            return None

        if order.payment_status == PaymentStatus.PAID:
            return order

        pi_id = _resolve_pi_id(payment_intent)
        audit_fields = ['requires_manual_refund', 'notes', 'updated_at']
        if session_id and not order.stripe_session_id:
            order.stripe_session_id = session_id
            audit_fields.append('stripe_session_id')
        if pi_id and not order.stripe_payment_intent_id:
            order.stripe_payment_intent_id = pi_id
            audit_fields.append('stripe_payment_intent_id')

        if order.status == OrderStatus.CANCELLED:
            order.requires_manual_refund = True
            order.notes = _append_audit_note(
                order.notes,
                '[Потребує ручного повернення коштів через Stripe: '
                'оплата надійшла після скасування замовлення]',
            )
            order.save(update_fields=audit_fields)
            logger.error(
                'Stripe payment completed for already CANCELLED order %s (session=%s)',
                order.order_number,
                session_id,
            )
            return order

        amount_total = _get_val(session, 'amount_total')
        currency = _get_val(session, 'currency')
        expected_cents = int(
            ((order.total_amount or Decimal('0.00')) * 100).quantize(Decimal(1))
        )

        amount_valid = False
        if amount_total is not None and not isinstance(amount_total, bool):
            if not (isinstance(amount_total, float) and not amount_total.is_integer()):
                try:
                    amount_valid = int(amount_total) == expected_cents
                except (ValueError, TypeError):
                    amount_valid = False

        currency_valid = bool(currency) and str(currency).strip().lower() == 'uah'
        if not amount_valid or not currency_valid:
            order.requires_manual_refund = True
            order.notes = _append_audit_note(
                order.notes,
                f'[Потребує ручного повернення коштів через Stripe: '
                f'невідповідність суми або валюти ({amount_total}/{currency}, '
                f'очікувалося {expected_cents}/uah)]',
            )
            order.save(update_fields=audit_fields)
            logger.error(
                'Amount or currency mismatch for %s: session=%s/%s, expected=%s/uah',
                order.order_number,
                amount_total,
                currency,
                expected_cents,
            )
            return None

        update_fields = ['status', 'payment_status', 'updated_at']
        if 'stripe_session_id' in audit_fields:
            update_fields.append('stripe_session_id')
        if 'stripe_payment_intent_id' in audit_fields:
            update_fields.append('stripe_payment_intent_id')

        cust_details = _get_val(session, 'customer_details')
        stripe_email = _get_val(cust_details, 'email') or _get_val(session, 'customer_email')
        email_backfilled = False
        if not (order.customer_email or '').strip() and stripe_email:
            cleaned_email = normalize_email(str(stripe_email))
            if cleaned_email:
                try:
                    validate_email(cleaned_email)
                    order.customer_email = cleaned_email
                    update_fields.append('customer_email')
                    email_backfilled = True
                except ValidationError:
                    pass

        order.payment_status = PaymentStatus.PAID
        if order.can_transition_to(OrderStatus.PAID):
            order.status = OrderStatus.PAID

        success_status = target_status or getattr(
            settings,
            'STRIPE_ORDER_SUCCESS_STATUS',
            OrderStatus.PAID,
        )
        if success_status == OrderStatus.PREPARING and order.can_transition_to(
            OrderStatus.PREPARING
        ):
            order.status = OrderStatus.PREPARING

        order.save(update_fields=update_fields)

        from orders.receipts import ReceiptService

        ReceiptService.ensure_receipt_metadata(order)

        logger.info(
            'Order %s updated via Stripe webhook: status=%s, payment_status=%s',
            order.order_number,
            order.status,
            order.payment_status,
        )

        if order.source_chat_session_id is not None:
            resolved_email = (order.customer_email or '').strip() or (
                (order.user.email or '').strip() if order.user_id and order.user else ''
            )
            cls._publish_order_paid_to_chat(order, receipt_emailed=bool(resolved_email))

        from orders.emails import send_order_status_update_email, send_stripe_receipt_email

        if order.status == OrderStatus.PREPARING:
            schedule_on_commit(send_order_status_update_email, order)
        schedule_on_commit(send_stripe_receipt_email, order, session=session)
        if email_backfilled:
            from support.memory import update_customer_memory_from_order

            schedule_on_commit(update_customer_memory_from_order, order.pk)
        return order

    @staticmethod
    def _publish_order_paid_to_chat(order: Order, *, receipt_emailed: bool) -> None:
        from support.models import ChatMessage, ChatSession, MessageRole, MessageSource
        from support.realtime import build_message_event_data, publish_session_event

        chat_session = (
            ChatSession.objects.select_for_update()
            .filter(pk=order.source_chat_session_id)
            .first()
        )
        if chat_session is None:
            return

        existing_system_msgs = list(
            chat_session.messages.filter(role=MessageRole.SYSTEM).order_by('-id')[:30]
        )
        for existing in existing_system_msgs:
            payload = existing.structured_payload
            if (
                isinstance(payload, dict)
                and payload.get('kind') == 'order_paid'
                and payload.get('order_number') == order.order_number
            ):
                return

        tracking_path = reverse('orders:tracking', kwargs={'order_number': order.order_number})
        receipt_path = reverse(
            'orders:order_receipt_pdf', kwargs={'order_number': order.order_number}
        )
        if order.user_id is None and not order.guest_token and order.access_token:
            tracking_path = _append_access_token_param(tracking_path, order.access_token)
            receipt_path = _append_access_token_param(receipt_path, order.access_token)

        structured = {
            'kind': 'order_paid',
            'order_number': order.order_number,
            'tracking_url': tracking_path,
            'receipt_url': receipt_path,
            'receipt_emailed': bool(receipt_emailed),
        }
        sys_msg = ChatMessage.objects.create(
            session=chat_session,
            role=MessageRole.SYSTEM,
            source=MessageSource.SYSTEM,
            content=f'Оплачено · замовлення #{order.order_number} передано на кухню',
            structured_payload=structured,
        )
        chat_session.last_message_at = sys_msg.created_at
        chat_session.updated_at = sys_msg.created_at
        chat_session.save(update_fields=['last_message_at', 'updated_at'])

        event_data = build_message_event_data(sys_msg, session=chat_session)
        schedule_on_commit(
            publish_session_event,
            chat_session.session_uuid,
            'order_paid',
            event_data,
            event_id=sys_msg.id,
        )

    @classmethod
    @transaction.atomic
    def handle_payment_failed(cls, obj: Any, event_type: str | None = None) -> Order | None:
        raw_obj_id = _get_val(obj, 'id')
        obj_id = str(raw_obj_id).strip() if raw_obj_id else ''
        obj_type = _get_val(obj, 'object')
        is_checkout_session = (
            obj_type == 'checkout.session'
            or obj_id.startswith('cs_')
            or event_type
            in ('checkout.session.async_payment_failed', 'checkout.session.expired')
        )

        metadata = _get_val(obj, 'metadata') or {}
        client_ref = _get_val(obj, 'client_reference_id')
        order_number = client_ref or _get_val(metadata, 'order_number') or ''
        order_id = _get_val(metadata, 'order_id')
        pi_from_obj = _resolve_pi_id(_get_val(obj, 'payment_intent'))

        order = cls._locate_order_for_update(
            session_id=obj_id if is_checkout_session else '',
            payment_intent_id=(
                pi_from_obj
                or (obj_id if not is_checkout_session and not obj_id.startswith('cs_') else '')
            ),
            order_number=str(order_number) if order_number else '',
            order_id=order_id,
        )
        if not order:
            logger.warning('Order not found for failed Stripe payment object: %s', obj_id)
            return None

        if order.payment_status in (
            PaymentStatus.PAID,
            PaymentStatus.REFUNDED,
            PaymentStatus.PARTIALLY_REFUNDED,
        ):
            logger.warning(
                'Ignoring payment failed webhook for order %s with payment_status=%s',
                order.order_number,
                order.payment_status,
            )
            return order

        order.payment_status = PaymentStatus.FAILED
        update_fields = ['payment_status', 'updated_at']
        if is_checkout_session and obj_id and not order.stripe_session_id:
            order.stripe_session_id = obj_id
            update_fields.append('stripe_session_id')
        effective_pi = pi_from_obj or (
            obj_id if not is_checkout_session and obj_id and not obj_id.startswith('cs_') else ''
        )
        if effective_pi and not order.stripe_payment_intent_id:
            order.stripe_payment_intent_id = effective_pi
            update_fields.append('stripe_payment_intent_id')

        order.save(update_fields=update_fields)
        logger.info('Order %s marked as payment failed via Stripe webhook', order.order_number)
        return order

    @classmethod
    @transaction.atomic
    def handle_charge_refunded(cls, charge: Any) -> Order | None:
        pi_id = _resolve_pi_id(_get_val(charge, 'payment_intent'))
        metadata = _get_val(charge, 'metadata') or {}
        order_number = _get_val(metadata, 'order_number') or ''

        order = cls._locate_order_for_update(
            payment_intent_id=pi_id,
            order_number=str(order_number) if order_number else '',
        )
        if not order:
            logger.warning('Order not found for refunded charge: payment_intent=%s', pi_id)
            return None

        refunded = _get_val(charge, 'refunded')
        raw_amount = _get_val(charge, 'amount')
        raw_refunded = _get_val(charge, 'amount_refunded')
        try:
            amount = int(raw_amount) if raw_amount is not None else 0
        except (ValueError, TypeError):
            amount = 0
        try:
            amount_refunded = int(raw_refunded) if raw_refunded is not None else 0
        except (ValueError, TypeError):
            amount_refunded = 0

        if refunded is not True and amount == 0 and amount_refunded == 0:
            logger.info(
                'Ignoring zero-amount refund webhook for order %s',
                order.order_number,
            )
            return order

        order_cents = int(((order.total_amount or Decimal('0.00')) * 100).quantize(Decimal(1)))
        is_full_refund = (
            refunded is True
            or (amount > 0 and amount_refunded >= amount)
            or (
                amount == 0
                and amount_refunded > 0
                and order_cents > 0
                and amount_refunded >= order_cents
            )
        )

        update_fields = ['payment_status', 'updated_at']
        if is_full_refund:
            order.payment_status = PaymentStatus.REFUNDED
            if order.status not in (OrderStatus.CANCELLED, OrderStatus.DELIVERED):
                order.status = OrderStatus.CANCELLED
                update_fields.append('status')
        else:
            order.payment_status = PaymentStatus.PARTIALLY_REFUNDED

        order.save(update_fields=update_fields)
        logger.info(
            'Order %s marked as %s via Stripe webhook',
            order.order_number,
            order.payment_status,
        )

        from orders.emails import send_refund_notice_email

        schedule_on_commit(send_refund_notice_email, order, charge=charge)
        return order
