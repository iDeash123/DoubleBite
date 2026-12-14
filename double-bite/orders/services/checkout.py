import hashlib
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

import stripe
from config.constants import DEFAULT_MIN_ORDER_AMOUNT
from config.transactions import schedule_on_commit
from config.validators import normalize_email, normalize_phone, phone_validator
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import IntegrityError, transaction
from django.http import HttpRequest
from django.urls import reverse
from django.utils import timezone
from menu.models import DishOption

from orders.exceptions import (
    CartEmptyError,
    CartForbiddenError,
    DishUnavailableError,
    InvalidOptionError,
    InvalidStatusTransitionError,
    OrderMinimumAmountError,
    StripeCheckoutError,
)
from orders.middleware import get_guest_token
from orders.models import (
    Cart,
    CartItem,
    Order,
    OrderItem,
    OrderStatus,
    PaymentMethod,
    PaymentStatus,
)
from orders.permissions import is_staff_blocked

from .cart import CartService, _sqlite_cart_guard
from .payments import StripeService
from .pricing import (
    _CHAT_IDEMPOTENCY_WINDOW_SEC,
    _MANUAL_REFUND_NOTE,
    OrderPricingBreakdown,
    PricingLineItem,
    _append_access_token_param,
    _append_audit_note,
    _get_val,
    _mark_session_modified,
    _parse_finite_decimal,
    _parse_strict_positive_int,
    _promotion_to_spec,
    _safe_cache_get,
    _safe_cache_set,
    calculate_order_pricing,
    quantize_money,
)

logger = logging.getLogger('orders')


@dataclass(frozen=True)
class ChatOrderResult:
    order: Order
    created: bool
    payment_url: str
    tracking_url: str
    receipt_url: str


@dataclass(frozen=True)
class _ValidatedCheckoutInput:
    user: Any
    name: str
    phone: str
    address: str
    notes: str
    method: str
    email: str


class OrderService:
    @staticmethod
    def _validate_checkout_contacts(
        request: HttpRequest,
        *,
        customer_name: str,
        customer_phone: str,
        delivery_address: str,
        payment_method: str,
        notes: str = '',
        customer_email: str = '',
        normalize_method: bool = False,
    ) -> _ValidatedCheckoutInput:
        name = (customer_name or '').strip()
        phone = normalize_phone(customer_phone)
        address = (delivery_address or '').strip()
        cleaned_notes = (notes or '').strip()
        method = (
            str(payment_method or PaymentMethod.ONLINE).strip().upper()
            if normalize_method
            else payment_method
        )

        if not name:
            raise ValidationError({'customer_name': "Вкажіть ваше ім'я."})
        if len(name) > 100:
            raise ValidationError({'customer_name': "Ім'я занадто довге (максимум 100 символів)."})
        if not phone:
            raise ValidationError({'customer_phone': 'Вкажіть контактний номер телефону.'})
        phone_validator(phone)
        if not address:
            raise ValidationError({'delivery_address': 'Вкажіть повну адресу доставки.'})
        if len(address) > 500:
            raise ValidationError({'delivery_address': 'Адреса занадто довга (максимум 500 символів).'})
        if len(cleaned_notes) > 500:
            raise ValidationError({'notes': 'Коментар занадто довгий (максимум 500 символів).'})
        if method not in PaymentMethod.values:
            raise ValidationError({'payment_method': 'Обрано некоректний спосіб оплати.'})

        req_user = getattr(request, 'user', None)
        user = req_user if req_user is not None and req_user.is_authenticated else None
        email = normalize_email(customer_email)
        if not email and user is not None:
            email = normalize_email(getattr(user, 'email', ''))
        if email:
            validate_email(email)

        return _ValidatedCheckoutInput(
            user=user,
            name=name,
            phone=phone,
            address=address,
            notes=cleaned_notes,
            method=method,
            email=email,
        )

    @staticmethod
    def _load_options_by_dish(items: Sequence[CartItem]) -> dict[int, dict[int, DishOption]]:
        dish_ids = {item.dish_id for item in items if item.dish_id is not None}
        options_by_dish: dict[int, dict[int, DishOption]] = {}
        if dish_ids:
            for opt in DishOption.objects.filter(dish_id__in=dish_ids):
                options_by_dish.setdefault(opt.dish_id, {})[opt.id] = opt
        return options_by_dish

    @staticmethod
    def _recalculate_cart_item(
        item: CartItem,
        options_by_dish: dict[int, dict[int, DishOption]],
    ) -> tuple[Decimal, list[dict[str, Any]]]:
        base_price = _parse_finite_decimal(getattr(item.dish, 'price', None))
        if base_price is None or base_price < Decimal('0.00'):
            raise DishUnavailableError('Некоректна ціна страви.')

        raw_opts = item.selected_options
        if raw_opts is None:
            raw_opts_list: list[Any] = []
        elif isinstance(raw_opts, list):
            raw_opts_list = raw_opts
        else:
            raise InvalidOptionError('Некоректний формат опцій страви.')

        dish_opt_map = options_by_dish.get(item.dish_id, {})
        db_delta = Decimal('0.00')
        verified_options: list[dict[str, Any]] = []

        for entry in raw_opts_list:
            if not isinstance(entry, dict):
                raise InvalidOptionError('Некоректний формат опції страви.')
            raw_id = (
                entry['option_id']
                if 'option_id' in entry and entry['option_id'] is not None
                else entry.get('id')
            )
            opt_id = _parse_strict_positive_int(raw_id)
            if opt_id is None:
                raise InvalidOptionError('Опція не містить коректного ідентифікатора.')
            db_opt = dish_opt_map.get(opt_id)
            if db_opt is None:
                raise InvalidOptionError('Обрана опція більше не доступна для цієї страви.')
            opt_delta = _parse_finite_decimal(db_opt.price_delta)
            if opt_delta is None:
                raise InvalidOptionError('Некоректна вартість опції в меню.')
            db_delta += opt_delta
            verified_options.append({
                'option_id': db_opt.id,
                'name': db_opt.name,
                'price_delta': str(opt_delta),
            })

        unit_price = max(Decimal('0.00'), base_price + db_delta)
        return unit_price, verified_options

    @classmethod
    def _bulk_create_order_items(
        cls,
        order: Order,
        prepared_items: Sequence[tuple[CartItem, Decimal, list[dict[str, Any]]]],
    ) -> None:
        OrderItem.objects.bulk_create([
            OrderItem(
                order=order,
                dish=item.dish,
                dish_title=item.dish.title,
                price=unit_price,
                quantity=item.quantity,
                selected_options=verified_options,
            )
            for item, unit_price, verified_options in prepared_items
        ])

    @classmethod
    def transition_order_status(cls, order: Order, target_status: str) -> None:
        with transaction.atomic():
            locked_order = Order.objects.select_for_update().get(pk=order.pk)
            if not locked_order.can_transition_to(target_status):
                raise InvalidStatusTransitionError(
                    f'Неприпустимий перехід статусу з {locked_order.status} до {target_status}.'
                )
            locked_order.status = target_status
            update_fields = ['status', 'payment_status', 'updated_at']
            if target_status == OrderStatus.PAID:
                locked_order.payment_status = PaymentStatus.PAID
            elif target_status == OrderStatus.DELIVERED:
                if (
                    not locked_order.is_online_payment
                    and locked_order.payment_status == PaymentStatus.PENDING
                ):
                    locked_order.payment_status = PaymentStatus.PAID
                if locked_order.delivered_at is None:
                    locked_order.delivered_at = timezone.now()
                    update_fields.append('delivered_at')
            locked_order.save(update_fields=update_fields)
            order.status = locked_order.status
            order.payment_status = locked_order.payment_status
            order.delivered_at = locked_order.delivered_at
            order.updated_at = locked_order.updated_at

            if target_status in (
                OrderStatus.PREPARING,
                OrderStatus.ON_WAY,
                OrderStatus.DELIVERED,
                OrderStatus.CANCELLED,
            ):
                from orders.emails import send_order_status_update_email

                schedule_on_commit(send_order_status_update_email, locked_order)

    @classmethod
    def create_order_from_cart(
        cls,
        request: HttpRequest,
        customer_name: str,
        customer_phone: str,
        delivery_address: str,
        payment_method: str = PaymentMethod.ONLINE,
        notes: str = '',
        customer_email: str = '',
        create_stripe_session: bool = False,
    ) -> Order:
        validated = cls._validate_checkout_contacts(
            request,
            customer_name=customer_name,
            customer_phone=customer_phone,
            delivery_address=delivery_address,
            payment_method=payment_method,
            notes=notes,
            customer_email=customer_email,
            normalize_method=False,
        )

        cart = CartService.get_cart(request)
        if not cart:
            raise CartEmptyError('Кошик порожній. Додайте страви для оформлення замовлення.')

        stale_only_deleted = False
        with transaction.atomic():
            locked_cart = Cart.objects.select_for_update().filter(id=cart.id).first()
            if not locked_cart:
                raise CartEmptyError('Кошик порожній. Додайте страви для оформлення замовлення.')

            all_items = list(
                locked_cart.items.select_related('dish', 'dish__category')
                .select_for_update(of=('self',))
                .all()
            )
            if not all_items:
                raise CartEmptyError('Кошик порожній. Додайте страви для оформлення замовлення.')

            available_items = [item for item in all_items if item.is_available]
            unavailable_items = [item for item in all_items if not item.is_available]

            if not available_items:
                locked_cart.items.filter(id__in=[item.id for item in unavailable_items]).delete()
                CartService._invalidate_cart_cache(request)
                stale_only_deleted = True
            else:
                options_by_dish = cls._load_options_by_dish(available_items)
                prepared_items: list[tuple[CartItem, Decimal, list[dict[str, Any]]]] = []
                total_amount = Decimal('0.00')
                for item in available_items:
                    unit_price, verified_options = cls._recalculate_cart_item(item, options_by_dish)
                    total_amount += unit_price * item.quantity
                    prepared_items.append((item, unit_price, verified_options))

                min_order_amount = getattr(settings, 'MIN_ORDER_AMOUNT', Decimal(200))
                if total_amount < min_order_amount:
                    raise OrderMinimumAmountError(
                        f'Мінімальна сума замовлення становить {min_order_amount} грн. '
                        f'Поточна сума: {total_amount} грн.'
                    )

                guest_token = get_guest_token(request, create=True) if validated.user is None else ''
                order = Order.objects.create(
                    user=validated.user,
                    guest_token=guest_token,
                    customer_name=validated.name,
                    customer_phone=validated.phone,
                    customer_email=validated.email,
                    delivery_address=validated.address,
                    payment_method=validated.method,
                    status=OrderStatus.PENDING,
                    payment_status=PaymentStatus.PENDING,
                    subtotal_amount=quantize_money(total_amount),
                    total_amount=quantize_money(total_amount),
                    notes=validated.notes,
                    eta_minutes=30,
                )

                cls._bulk_create_order_items(order, prepared_items)

                locked_cart.items.all().delete()
                CartService._invalidate_cart_cache(request)

                from support.memory import (
                    reset_upsell_cycle_for_owner,
                    update_customer_memory_from_order,
                )

                from orders.emails import send_order_confirmation_email

                host = request.get_host() if request else None
                proto = 'https' if request and request.is_secure() else 'http'
                schedule_on_commit(
                    send_order_confirmation_email,
                    order,
                    domain=host,
                    protocol=proto,
                )
                schedule_on_commit(
                    reset_upsell_cycle_for_owner,
                    user_id=validated.user.pk if validated.user is not None else None,
                    guest_token=guest_token,
                )
                schedule_on_commit(update_customer_memory_from_order, order.pk)

        if stale_only_deleted:
            raise DishUnavailableError('У вашому кошику немає доступних для замовлення страв.')

        if PaymentMethod.is_online(validated.method) and create_stripe_session:
            try:
                StripeService.create_checkout_session(order, request=request)
            except (stripe.StripeError, ValueError) as exc:
                logger.warning(
                    'Failed to create Stripe session for order %s: %s',
                    order.order_number,
                    exc,
                )

        return order

    @classmethod
    def calculate_cart_pricing(
        cls,
        cart: Cart | None,
        *,
        now: datetime | None = None,
    ) -> OrderPricingBreakdown:
        from menu.selectors import get_active_promotions

        if not cart or not getattr(cart, 'pk', None):
            return calculate_order_pricing((), ())

        available_items = [
            item
            for item in cart.items.select_related('dish', 'dish__category').all()
            if item.is_available
        ]
        if not available_items:
            return calculate_order_pricing((), ())

        options_by_dish = cls._load_options_by_dish(available_items)
        line_items: list[PricingLineItem] = []
        for item in available_items:
            try:
                unit_price, _verified = cls._recalculate_cart_item(item, options_by_dish)
            except (DishUnavailableError, InvalidOptionError):
                unit_price = quantize_money(item.unit_price)
            line_items.append(
                PricingLineItem(
                    dish_id=item.dish_id,
                    category_id=item.dish.category_id if item.dish_id else None,
                    unit_price=unit_price,
                    quantity=item.quantity,
                )
            )

        active_promos = get_active_promotions(now=now)
        promo_specs = [_promotion_to_spec(promo) for promo in active_promos]
        return calculate_order_pricing(line_items, promo_specs)

    @staticmethod
    def _compute_chat_idempotency_key(
        *,
        session_uuid: Any,
        owner_key: str,
        payment_method: str,
        prepared_items: Sequence[tuple[CartItem, Decimal, list[dict[str, Any]]]],
        now: datetime,
    ) -> str:
        bucket = int(now.timestamp()) // _CHAT_IDEMPOTENCY_WINDOW_SEC
        item_parts: list[str] = []
        for item, unit_price, verified_options in prepared_items:
            opt_ids = ','.join(
                str(opt.get('option_id', '')) for opt in verified_options if isinstance(opt, dict)
            )
            item_parts.append(f'{item.dish_id}:{item.quantity}:{unit_price:.2f}:{opt_ids}')
        item_parts.sort()
        raw = '|'.join((
            str(session_uuid or ''),
            owner_key,
            str(payment_method),
            str(bucket),
            ';'.join(item_parts),
        ))
        return hashlib.sha256(raw.encode('utf-8')).hexdigest()[:64]

    @staticmethod
    def _order_belongs_to_requester(
        order: Order,
        *,
        user: Any,
        guest_token: str,
        session: Any,
    ) -> bool:
        if session is not None and order.source_chat_session_id == getattr(session, 'pk', None):
            return True
        if user is not None and order.user_id == user.pk:
            return True
        if user is None and order.user_id is None and guest_token and order.guest_token == guest_token:
            return True
        return False

    @staticmethod
    def _build_chat_order_result(
        order: Order,
        *,
        created: bool,
        payment_url: str = '',
    ) -> ChatOrderResult:
        from orders.receipts import ReceiptService

        tracking_path = reverse('orders:tracking', kwargs={'order_number': order.order_number})
        if order.user_id is None and not order.guest_token and order.access_token:
            tracking_path = _append_access_token_param(tracking_path, order.access_token)

        receipt_path = ''
        if ReceiptService.is_receipt_available(order):
            receipt_path = reverse(
                'orders:order_receipt_pdf',
                kwargs={'order_number': order.order_number},
            )
            if order.user_id is None and not order.guest_token and order.access_token:
                receipt_path = _append_access_token_param(receipt_path, order.access_token)

        return ChatOrderResult(
            order=order,
            created=created,
            payment_url=payment_url,
            tracking_url=tracking_path,
            receipt_url=receipt_path,
        )

    @classmethod
    def _resolve_existing_chat_order_payment_url(
        cls,
        order: Order,
        request: HttpRequest | None,
    ) -> str:
        if not order.is_online_payment:
            return ''
        if order.payment_status == PaymentStatus.PAID or order.status != OrderStatus.PENDING:
            return ''

        cache_key = f'orders:stripe_checkout_url:{order.pk}'
        cached_url = _safe_cache_get(cache_key)
        if isinstance(cached_url, str) and cached_url.strip():
            return cached_url.strip()

        try:
            stripe_session = StripeService.create_checkout_session(order, request=request)
            payment_url = str(_get_val(stripe_session, 'url') or '').strip()
        except (Order.DoesNotExist, stripe.StripeError, ValueError, OSError, TimeoutError) as exc:
            raise StripeCheckoutError(
                'Не вдалося створити платіжну сесію Stripe. Спробуйте ще раз або оберіть оплату курʼєру.'
            ) from exc

        if payment_url:
            _safe_cache_set(cache_key, payment_url, timeout=1800)
        return payment_url

    @classmethod
    def create_order_from_chat(
        cls,
        request: HttpRequest,
        *,
        session: Any = None,
        customer_name: str,
        customer_phone: str,
        delivery_address: str,
        payment_method: str = PaymentMethod.ONLINE,
        customer_email: str = '',
        notes: str = '',
        chat_idempotency_key: str = '',
    ) -> ChatOrderResult:
        from menu.selectors import get_active_promotions
        from support.memory import (
            reset_upsell_cycle_for_owner,
            update_customer_memory_from_order,
        )
        from support.services import _sqlite_support_guard

        from orders.emails import send_order_confirmation_email
        from orders.receipts import ReceiptService

        if is_staff_blocked(getattr(request, 'user', None)):
            raise CartForbiddenError(
                'Персонал ресторану не може оформлювати клієнтські замовлення.'
            )

        validated = cls._validate_checkout_contacts(
            request,
            customer_name=customer_name,
            customer_phone=customer_phone,
            delivery_address=delivery_address,
            payment_method=payment_method,
            notes=notes,
            customer_email=customer_email,
            normalize_method=True,
        )
        user = validated.user
        method = validated.method
        guest_token = get_guest_token(request, create=True) if user is None else ''
        owner_key = f'user:{user.pk}' if user is not None else f'guest:{guest_token}'
        explicit_key = str(chat_idempotency_key or '').strip()[:64]
        now = timezone.now()
        window_cutoff = now - timedelta(seconds=_CHAT_IDEMPOTENCY_WINDOW_SEC)
        is_online = PaymentMethod.is_online(method)
        req_session = getattr(request, 'session', None)

        existing_order: Order | None = None
        created_order: Order | None = None
        cart_id_to_clear: int | None = None
        stale_only_deleted = False

        with _sqlite_support_guard(), _sqlite_cart_guard(), transaction.atomic():
            if explicit_key:
                candidate = (
                    Order.objects.select_for_update(of=('self',))
                    .select_related('applied_promotion')
                    .filter(chat_idempotency_key=explicit_key)
                    .first()
                )
                if candidate is not None and cls._order_belongs_to_requester(
                    candidate, user=user, guest_token=guest_token, session=session
                ):
                    if candidate.status == OrderStatus.CANCELLED:
                        candidate.chat_idempotency_key = ''
                        candidate.save(update_fields=['chat_idempotency_key', 'updated_at'])
                    else:
                        existing_order = candidate

            if existing_order is None:
                cart = CartService.get_cart(request)
                locked_cart = (
                    Cart.objects.select_for_update().filter(id=cart.id).first()
                    if cart is not None
                    else None
                )
                all_items = (
                    list(
                        locked_cart.items.select_related('dish', 'dish__category')
                        .select_for_update(of=('self',))
                        .all()
                    )
                    if locked_cart is not None
                    else []
                )

                if not all_items:
                    if session is not None and getattr(session, 'pk', None) is not None:
                        recent_same = (
                            Order.objects.select_for_update(of=('self',))
                            .select_related('applied_promotion')
                            .filter(
                                source_chat_session=session,
                                payment_method=method,
                                created_at__gte=window_cutoff,
                            )
                            .exclude(status=OrderStatus.CANCELLED)
                            .order_by('-created_at', '-id')
                            .first()
                        )
                        if recent_same is not None:
                            existing_order = recent_same
                    if existing_order is None:
                        raise CartEmptyError(
                            'Кошик порожній. Додайте страви для оформлення замовлення.'
                        )
                else:
                    available_items = [item for item in all_items if item.is_available]
                    unavailable_items = [item for item in all_items if not item.is_available]
                    if not available_items:
                        if locked_cart is not None:
                            locked_cart.items.filter(
                                id__in=[item.id for item in unavailable_items]
                            ).delete()
                            CartService._invalidate_cart_cache(request)
                        stale_only_deleted = True
                    else:
                        options_by_dish = cls._load_options_by_dish(available_items)
                        prepared_items: list[tuple[CartItem, Decimal, list[dict[str, Any]]]] = []
                        pricing_lines: list[PricingLineItem] = []
                        for item in available_items:
                            unit_price, verified_options = cls._recalculate_cart_item(
                                item, options_by_dish
                            )
                            unit_q = quantize_money(unit_price)
                            prepared_items.append((item, unit_q, verified_options))
                            pricing_lines.append(
                                PricingLineItem(
                                    dish_id=item.dish_id,
                                    category_id=item.dish.category_id if item.dish_id else None,
                                    unit_price=unit_q,
                                    quantity=item.quantity,
                                )
                            )

                        computed_key = explicit_key or cls._compute_chat_idempotency_key(
                            session_uuid=getattr(session, 'session_uuid', ''),
                            owner_key=owner_key,
                            payment_method=method,
                            prepared_items=prepared_items,
                            now=now,
                        )
                        dup_candidate = (
                            Order.objects.select_for_update(of=('self',))
                            .select_related('applied_promotion')
                            .filter(chat_idempotency_key=computed_key)
                            .first()
                        )
                        if dup_candidate is not None and cls._order_belongs_to_requester(
                            dup_candidate, user=user, guest_token=guest_token, session=session
                        ):
                            if dup_candidate.status == OrderStatus.CANCELLED:
                                dup_candidate.chat_idempotency_key = ''
                                dup_candidate.save(
                                    update_fields=['chat_idempotency_key', 'updated_at']
                                )
                            else:
                                existing_order = dup_candidate
                        if existing_order is None:
                            active_promos = get_active_promotions(now=now)
                            promo_by_id = {promo.id: promo for promo in active_promos}
                            pricing = calculate_order_pricing(
                                pricing_lines,
                                [_promotion_to_spec(promo) for promo in active_promos],
                            )

                            min_order_amount = quantize_money(
                                getattr(settings, 'MIN_ORDER_AMOUNT', DEFAULT_MIN_ORDER_AMOUNT)
                            )
                            if not pricing.meets_min_amount:
                                raise OrderMinimumAmountError(
                                    f'Мінімальна сума замовлення становить {min_order_amount} грн. '
                                    f'Поточна сума: {pricing.subtotal_amount} грн.'
                                )

                            applied_promo = (
                                promo_by_id.get(pricing.applied_promotion_id)
                                if pricing.applied_promotion_id is not None
                                else None
                            )
                            initial_status = (
                                OrderStatus.PENDING if is_online else OrderStatus.PREPARING
                            )

                            try:
                                with transaction.atomic():
                                    created_order = Order.objects.create(
                                        user=user,
                                        guest_token=guest_token,
                                        customer_name=validated.name,
                                        customer_phone=validated.phone,
                                        customer_email=validated.email,
                                        delivery_address=validated.address,
                                        payment_method=method,
                                        status=initial_status,
                                        payment_status=PaymentStatus.PENDING,
                                        subtotal_amount=pricing.subtotal_amount,
                                        delivery_fee_amount=pricing.delivery_fee_amount,
                                        discount_amount=pricing.discount_amount,
                                        total_amount=pricing.total_amount,
                                        applied_promotion=applied_promo,
                                        source_chat_session=session,
                                        chat_idempotency_key=computed_key,
                                        notes=validated.notes,
                                        eta_minutes=30,
                                    )
                            except IntegrityError:
                                raced = (
                                    Order.objects.select_for_update(of=('self',))
                                    .select_related('applied_promotion')
                                    .filter(chat_idempotency_key=computed_key)
                                    .first()
                                )
                                if raced is not None and cls._order_belongs_to_requester(
                                    raced, user=user, guest_token=guest_token, session=session
                                ):
                                    existing_order = raced
                                    created_order = None
                                else:
                                    raise

                            if created_order is not None:
                                cls._bulk_create_order_items(created_order, prepared_items)

                                if is_online:
                                    cart_id_to_clear = locked_cart.id if locked_cart else None
                                else:
                                    ReceiptService.ensure_receipt_metadata(created_order)
                                    if locked_cart is not None:
                                        locked_cart.items.all().delete()
                                        CartService._invalidate_cart_cache(request)

                                    host = request.get_host() if request else None
                                    proto = 'https' if request and request.is_secure() else 'http'
                                    schedule_on_commit(
                                        send_order_confirmation_email,
                                        created_order,
                                        domain=host,
                                        protocol=proto,
                                    )
                                    schedule_on_commit(
                                        reset_upsell_cycle_for_owner,
                                        user_id=user.pk if user is not None else None,
                                        guest_token=guest_token,
                                    )
                                    schedule_on_commit(
                                        update_customer_memory_from_order,
                                        created_order.pk,
                                    )

        if stale_only_deleted:
            raise DishUnavailableError('У вашому кошику немає доступних для замовлення страв.')

        if existing_order is not None:
            if req_session is not None and existing_order.access_token:
                req_session[f'order_token_{existing_order.pk}'] = existing_order.access_token
                _mark_session_modified(req_session)
            payment_url = cls._resolve_existing_chat_order_payment_url(
                existing_order,
                request=request,
            )
            return cls._build_chat_order_result(
                existing_order,
                created=False,
                payment_url=payment_url,
            )

        if created_order is None:
            raise CartEmptyError('Не вдалося створити замовлення.')

        payment_url = ''
        if is_online:
            try:
                stripe_session = StripeService.create_checkout_session(
                    created_order,
                    request=request,
                )
                payment_url = str(_get_val(stripe_session, 'url') or '').strip()
                if not payment_url:
                    raise StripeCheckoutError(
                        'Не вдалося отримати посилання на оплату Stripe.'
                    )
            except (
                stripe.StripeError,
                StripeCheckoutError,
                ValueError,
                OSError,
                TimeoutError,
            ) as exc:
                logger.error(
                    'Stripe checkout failed for chat order %s, preserving cart: %s',
                    created_order.order_number,
                    exc,
                )
                with _sqlite_support_guard(), _sqlite_cart_guard(), transaction.atomic():
                    Order.objects.filter(
                        pk=created_order.pk,
                        status=OrderStatus.PENDING,
                        payment_status=PaymentStatus.PENDING,
                    ).delete()
                raise StripeCheckoutError(
                    'Не вдалося створити платіжну сесію Stripe. '
                    'Кошик збережено — спробуйте ще раз або оберіть оплату курʼєру.'
                ) from exc

            _safe_cache_set(
                f'orders:stripe_checkout_url:{created_order.pk}',
                payment_url,
                timeout=1800,
            )
            with _sqlite_support_guard(), _sqlite_cart_guard(), transaction.atomic():
                if cart_id_to_clear is not None:
                    locked_cart = (
                        Cart.objects.select_for_update().filter(id=cart_id_to_clear).first()
                    )
                    if locked_cart is not None:
                        locked_cart.items.all().delete()
                        CartService._invalidate_cart_cache(request)
                schedule_on_commit(
                    reset_upsell_cycle_for_owner,
                    user_id=user.pk if user is not None else None,
                    guest_token=guest_token,
                )
                schedule_on_commit(
                    update_customer_memory_from_order,
                    created_order.pk,
                )

        if req_session is not None and created_order.access_token:
            req_session[f'order_token_{created_order.pk}'] = created_order.access_token
            _mark_session_modified(req_session)

        return cls._build_chat_order_result(
            created_order,
            created=True,
            payment_url=payment_url,
        )

    @classmethod
    def cancel_order(cls, order: Order) -> None:
        from orders.emails import send_order_status_update_email

        with transaction.atomic():
            locked_order = Order.objects.select_for_update().get(pk=order.pk)
            if locked_order.status == OrderStatus.CANCELLED:
                order.refresh_from_db()
                return
            if not locked_order.can_transition_to(OrderStatus.CANCELLED):
                raise InvalidStatusTransitionError(
                    f'Неприпустимий перехід статусу з {locked_order.status} '
                    f'до {OrderStatus.CANCELLED}.'
                )

            was_paid_or_partial = locked_order.payment_status in (
                PaymentStatus.PAID,
                PaymentStatus.PARTIALLY_REFUNDED,
            )
            needs_stripe_refund = locked_order.is_online_payment and was_paid_or_partial
            pi_id = locked_order.stripe_payment_intent_id
            order_pk = locked_order.pk
            order_number = locked_order.order_number

            locked_order.status = OrderStatus.CANCELLED
            cancel_fields = ['status', 'updated_at']
            if locked_order.chat_idempotency_key:
                locked_order.chat_idempotency_key = ''
                cancel_fields.append('chat_idempotency_key')
            locked_order.save(update_fields=cancel_fields)
            schedule_on_commit(send_order_status_update_email, locked_order)

        if needs_stripe_refund:
            refund_succeeded = False
            secret_key = StripeService.get_stripe_secret_key()
            if pi_id and secret_key:
                try:
                    stripe.Refund.create(
                        payment_intent=pi_id,
                        idempotency_key=f'refund-order-{order_pk}',
                        api_key=secret_key,
                    )
                    refund_succeeded = True
                except (stripe.StripeError, OSError, TimeoutError, ValueError) as exc:
                    logger.error(
                        'Failed to refund Stripe payment for cancelled order %s: %s',
                        order_number,
                        exc,
                    )
                except Exception:  # noqa: BLE001
                    logger.exception(
                        'Unexpected error while refunding Stripe payment for cancelled order %s',
                        order_number,
                    )

            with transaction.atomic():
                locked_order = Order.objects.select_for_update().get(pk=order_pk)
                if refund_succeeded:
                    locked_order.payment_status = PaymentStatus.REFUNDED
                    locked_order.save(update_fields=['payment_status', 'updated_at'])
                else:
                    locked_order.requires_manual_refund = True
                    locked_order.notes = _append_audit_note(
                        locked_order.notes,
                        _MANUAL_REFUND_NOTE,
                    )
                    locked_order.save(
                        update_fields=['requires_manual_refund', 'notes', 'updated_at']
                    )

        order.refresh_from_db()
