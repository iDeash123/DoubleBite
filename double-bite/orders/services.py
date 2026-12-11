import hashlib
import logging
import os
import pickle
import re
import threading
from collections.abc import Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any
from urllib.parse import parse_qs, urlsplit

import stripe
from accounts.models import Role
from config.constants import (
    DEFAULT_DELIVERY_FEE,
    DEFAULT_FREE_DELIVERY_THRESHOLD,
    DEFAULT_MIN_ORDER_AMOUNT,
)
from config.transactions import schedule_on_commit
from config.validators import normalize_email, normalize_phone, phone_validator
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.http import HttpRequest
from django.urls import reverse
from django.utils import timezone
from menu.models import Dish, DishOption, Promotion, PromoType
from redis.exceptions import RedisError

from .exceptions import (
    CartEmptyError,
    CartForbiddenError,
    DishNotFoundError,
    DishUnavailableError,
    InvalidOptionError,
    InvalidStatusTransitionError,
    OrderMinimumAmountError,
    StripeCheckoutError,
)
from .middleware import (
    PRE_LOGIN_GUEST_TOKEN_SESSION_KEY,
    get_guest_token,
    get_pre_login_guest_token,
)
from .models import (
    Cart,
    CartItem,
    Order,
    OrderItem,
    OrderStatus,
    PaymentMethod,
    PaymentStatus,
)

logger = logging.getLogger('orders')

_STRICT_INT_RE = re.compile(r'-?[0-9]+')
_INT32_MAX = 2**31 - 1
_MANUAL_REFUND_NOTE = '[Потребує ручного повернення коштів через Stripe]'
_SQLITE_CART_LOCK = threading.RLock()
_CENT = Decimal('0.01')
_CHAT_IDEMPOTENCY_WINDOW_SEC = 600
_CACHE_ERRORS = (
    RedisError,
    OSError,
    TimeoutError,
    ValueError,
    RuntimeError,
    EOFError,
    pickle.PickleError,
)


def _safe_cache_get(key: str) -> Any:
    try:
        return cache.get(key)
    except _CACHE_ERRORS as exc:
        logger.warning('Cache get failed for key %s: %s', key, exc)
        return None


def _safe_cache_set(key: str, value: Any, *, timeout: int) -> bool:
    try:
        cache.set(key, value, timeout=timeout)
        return True
    except _CACHE_ERRORS as exc:
        logger.warning('Cache set failed for key %s: %s', key, exc)
        return False


def quantize_money(value: Decimal | int | str) -> Decimal:
    dec = value if isinstance(value, Decimal) else Decimal(str(value))
    return dec.quantize(_CENT, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class PricingLineItem:
    dish_id: int
    category_id: int | None
    unit_price: Decimal
    quantity: int

    @property
    def line_total(self) -> Decimal:
        return quantize_money(quantize_money(self.unit_price) * max(0, int(self.quantity)))


@dataclass(frozen=True)
class PromotionSpec:
    promotion_id: int | None
    title: str
    promo_type: str
    discount_value: Decimal
    min_order_amount: Decimal = Decimal('0.00')
    applicable_dish_ids: frozenset[int] = frozenset()
    applicable_category_ids: frozenset[int] = frozenset()


@dataclass(frozen=True)
class OrderPricingBreakdown:
    subtotal_amount: Decimal
    discount_amount: Decimal
    applied_promotion_id: int | None
    applied_promotion_title: str
    delivery_fee_amount: Decimal
    total_amount: Decimal
    free_delivery_remaining: Decimal
    meets_min_amount: bool


@dataclass(frozen=True)
class ChatOrderResult:
    order: Order
    created: bool
    payment_url: str
    tracking_url: str
    receipt_url: str


def calculate_order_pricing(
    items: Sequence[PricingLineItem],
    promotions: Sequence[PromotionSpec] = (),
    *,
    min_order_amount: Decimal | None = None,
    free_delivery_threshold: Decimal | None = None,
    delivery_fee: Decimal | None = None,
) -> OrderPricingBreakdown:
    resolved_min = quantize_money(
        min_order_amount
        if min_order_amount is not None
        else getattr(settings, 'MIN_ORDER_AMOUNT', DEFAULT_MIN_ORDER_AMOUNT)
    )
    resolved_threshold = quantize_money(
        free_delivery_threshold
        if free_delivery_threshold is not None
        else getattr(settings, 'FREE_DELIVERY_THRESHOLD', DEFAULT_FREE_DELIVERY_THRESHOLD)
    )
    resolved_fee = max(
        Decimal('0.00'),
        quantize_money(
            delivery_fee
            if delivery_fee is not None
            else getattr(settings, 'DELIVERY_FEE', DEFAULT_DELIVERY_FEE)
        ),
    )

    subtotal = Decimal('0.00')
    valid_items: list[tuple[PricingLineItem, Decimal]] = []
    for item in items:
        if item.quantity <= 0:
            continue
        unit = max(Decimal('0.00'), quantize_money(item.unit_price))
        line_total = quantize_money(unit * item.quantity)
        subtotal += line_total
        valid_items.append((item, line_total))
    subtotal = quantize_money(subtotal)

    best_discount = Decimal('0.00')
    best_promo_id: int | None = None
    best_promo_title = ''
    best_sort_key: tuple[int, int, str] | None = None

    for promo in promotions:
        promo_min = max(Decimal('0.00'), quantize_money(promo.min_order_amount))
        if subtotal <= Decimal('0.00') or subtotal < promo_min:
            continue

        has_scope = bool(promo.applicable_dish_ids or promo.applicable_category_ids)
        if not has_scope:
            eligible_subtotal = subtotal
        else:
            scoped_sum = Decimal('0.00')
            for item, line_total in valid_items:
                if (
                    item.dish_id in promo.applicable_dish_ids
                    or (
                        item.category_id is not None
                        and item.category_id in promo.applicable_category_ids
                    )
                ):
                    scoped_sum += line_total
            eligible_subtotal = quantize_money(scoped_sum)
            if eligible_subtotal <= Decimal('0.00'):
                continue

        raw_value = max(Decimal('0.00'), quantize_money(promo.discount_value))
        if promo.promo_type == PromoType.PERCENT:
            pct = min(raw_value, Decimal('100.00'))
            candidate_discount = quantize_money((eligible_subtotal * pct) / Decimal('100'))
        elif promo.promo_type == PromoType.FIXED_AMOUNT:
            candidate_discount = raw_value
        elif promo.promo_type == PromoType.BUNDLE_GIFT:
            candidate_discount = raw_value
        else:
            candidate_discount = Decimal('0.00')

        candidate_discount = max(
            Decimal('0.00'),
            min(eligible_subtotal, subtotal, candidate_discount),
        )
        candidate_discount = quantize_money(candidate_discount)
        if candidate_discount <= Decimal('0.00'):
            continue

        sort_key = (
            0 if promo.promotion_id is not None else 1,
            int(promo.promotion_id or 0),
            promo.title,
        )
        if candidate_discount > best_discount or (
            candidate_discount == best_discount
            and (best_sort_key is None or sort_key < best_sort_key)
        ):
            best_discount = candidate_discount
            best_promo_id = promo.promotion_id
            best_promo_title = promo.title
            best_sort_key = sort_key

    after_discount = max(Decimal('0.00'), quantize_money(subtotal - best_discount))
    if subtotal <= Decimal('0.00'):
        applied_delivery = Decimal('0.00')
        free_remaining = max(Decimal('0.00'), resolved_threshold)
    elif resolved_threshold <= Decimal('0.00') or after_discount >= resolved_threshold:
        applied_delivery = Decimal('0.00')
        free_remaining = Decimal('0.00')
    else:
        applied_delivery = resolved_fee
        free_remaining = quantize_money(resolved_threshold - after_discount)

    total = max(Decimal('0.00'), quantize_money(subtotal - best_discount + applied_delivery))
    return OrderPricingBreakdown(
        subtotal_amount=subtotal,
        discount_amount=best_discount,
        applied_promotion_id=best_promo_id,
        applied_promotion_title=best_promo_title,
        delivery_fee_amount=applied_delivery,
        total_amount=total,
        free_delivery_remaining=free_remaining,
        meets_min_amount=subtotal >= resolved_min,
    )


def _promotion_to_spec(promo: Promotion) -> PromotionSpec:
    return PromotionSpec(
        promotion_id=promo.id,
        title=str(promo.title or '').strip(),
        promo_type=str(promo.promo_type or ''),
        discount_value=promo.discount_value,
        min_order_amount=promo.min_order_amount,
        applicable_dish_ids=frozenset(d.id for d in promo.applicable_dishes.all()),
        applicable_category_ids=frozenset(c.id for c in promo.applicable_categories.all()),
    )


def _sqlite_cart_guard() -> Any:
    db_conn = transaction.get_connection()
    if db_conn.vendor == 'sqlite' and not db_conn.in_atomic_block:
        return _SQLITE_CART_LOCK
    return nullcontext()


def _get_val(obj: Any, key: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _parse_strict_positive_int(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        val = raw
    elif isinstance(raw, str):
        text = raw.strip()
        if not _STRICT_INT_RE.fullmatch(text):
            return None
        val = int(text)
    else:
        return None
    if 1 <= val <= _INT32_MAX:
        return val
    return None


def _parse_finite_decimal(raw: Any) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        dec = raw if isinstance(raw, Decimal) else Decimal(str(raw))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not dec.is_finite():
        return None
    return dec


def _append_audit_note(existing: str, note: str) -> str:
    if not note:
        return existing
    if note in (existing or ''):
        return existing
    return f'{existing}\n{note}'.strip() if existing else note


def _resolve_pi_id(payment_intent: Any) -> str:
    raw = None
    if isinstance(payment_intent, str):
        raw = payment_intent
    elif payment_intent is not None:
        raw = _get_val(payment_intent, 'id')
    pi_id = str(raw).strip() if raw else ''
    if pi_id.startswith('cs_'):
        return ''
    return pi_id


def _append_access_token_param(url: str, access_token: str) -> str:
    if not access_token:
        return url
    query_params = parse_qs(urlsplit(url).query)
    if 't' in query_params:
        return url
    sep = '&' if '?' in url else '?'
    return f'{url}{sep}t={access_token}'


def _mark_session_modified(session: Any) -> None:
    if session is not None and hasattr(session, 'modified'):
        session.modified = True


def _session_get(session: Any, key: str, default: Any = None) -> Any:
    if session is not None and hasattr(session, 'get'):
        return session.get(key, default)
    return default


@dataclass(frozen=True)
class CartSummary:
    items: list[CartItem]
    total_amount: Decimal
    total_quantity: int
    meets_min_amount: bool


class CartService:
    @classmethod
    def summary(cls, cart: Cart | None) -> CartSummary:
        if not cart or not getattr(cart, 'pk', None):
            return CartSummary(
                items=[],
                total_amount=Decimal('0.00'),
                total_quantity=0,
                meets_min_amount=False,
            )
        prefetched = getattr(cart, '_prefetched_objects_cache', None)
        if isinstance(prefetched, dict) and 'items' in prefetched:
            items = list(cart.items.all())
        else:
            items = list(cart.items.select_related('dish', 'dish__category').all())

        available_items = [item for item in items if item.is_available]
        total_amount = sum((item.total_price for item in available_items), Decimal('0.00'))
        total_quantity = sum((item.quantity or 0 for item in available_items), 0)
        min_amount = getattr(settings, 'MIN_ORDER_AMOUNT', Decimal(200))
        return CartSummary(
            items=items,
            total_amount=total_amount,
            total_quantity=total_quantity,
            meets_min_amount=total_amount >= min_amount,
        )

    @staticmethod
    def _invalidate_cart_cache(request: HttpRequest) -> None:
        for attr in (
            '_cached_cart_obj',
            '_cached_cart_summary_obj',
            '_cart_items_count_cached',
            '_cached_cart',
        ):
            if hasattr(request, attr):
                delattr(request, attr)

    @staticmethod
    def _get_or_create_user_cart(user: Any) -> Cart:
        with _sqlite_cart_guard():
            cart = Cart.objects.filter(user=user).first()
            if cart is None:
                try:
                    with transaction.atomic():
                        cart = Cart.objects.create(user=user)
                except IntegrityError:
                    cart = Cart.objects.get(user=user)
            return cart

    @staticmethod
    def get_or_create_cart(request: HttpRequest) -> Cart:
        user = getattr(request, 'user', None)
        if user is not None and user.is_authenticated:
            cart = CartService._get_or_create_user_cart(user)
            request._cached_cart_obj = cart
            return cart

        guest_token = get_guest_token(request, create=True)
        session = getattr(request, 'session', None)
        cart_id = _session_get(session, 'guest_cart_id')
        with _sqlite_cart_guard():
            cart = None
            if cart_id:
                cart = Cart.objects.filter(
                    id=cart_id,
                    guest_token=guest_token,
                    user__isnull=True,
                ).first()
            if cart is None:
                cart = Cart.objects.filter(
                    guest_token=guest_token,
                    user__isnull=True,
                ).first()
            if cart is None:
                try:
                    with transaction.atomic():
                        cart = Cart.objects.create(guest_token=guest_token, user=None)
                except IntegrityError:
                    cart = Cart.objects.get(guest_token=guest_token, user__isnull=True)

        if session is not None:
            session['guest_cart_id'] = cart.id
            _mark_session_modified(session)
        request._cached_cart_obj = cart
        return cart

    @staticmethod
    def get_cart(request: HttpRequest) -> Cart | None:
        if hasattr(request, '_cached_cart_obj'):
            return request._cached_cart_obj
        if hasattr(request, '_cached_cart'):
            return request._cached_cart

        cart = None
        user = getattr(request, 'user', None)
        if user is not None and user.is_authenticated:
            cart = Cart.objects.filter(user=user).first()
        else:
            guest_token = get_guest_token(request, create=False)
            if guest_token:
                session = getattr(request, 'session', None)
                cart_id = _session_get(session, 'guest_cart_id')
                if cart_id:
                    cart = Cart.objects.filter(
                        id=cart_id,
                        guest_token=guest_token,
                        user__isnull=True,
                    ).first()
                if cart is None:
                    cart = Cart.objects.filter(
                        guest_token=guest_token,
                        user__isnull=True,
                    ).first()

        request._cached_cart_obj = cart
        return cart

    @classmethod
    def get_items_count(cls, request: HttpRequest) -> int:
        if hasattr(request, '_cart_items_count_cached'):
            return request._cart_items_count_cached

        if hasattr(request, '_cached_cart_summary_obj'):
            count = request._cached_cart_summary_obj.total_quantity
            request._cart_items_count_cached = count
            return count

        cart = cls.get_cart(request)
        if not cart:
            request._cart_items_count_cached = 0
            return 0

        prefetched = getattr(cart, '_prefetched_objects_cache', None)
        if isinstance(prefetched, dict) and 'items' in prefetched:
            count = cart.total_quantity
        else:
            total = cart.items.filter(
                dish__is_available=True,
                dish__category__is_active=True,
            ).aggregate(total=Sum('quantity'))['total']
            count = total or 0

        request._cart_items_count_cached = count
        return count

    @staticmethod
    def _canonicalize_options_for_dish(
        dish: Dish,
        option_id: int | None = None,
        option_ids: list[int] | None = None,
        selected_options: list[dict[str, Any]] | None = None,
        *,
        preloaded_options: dict[int, DishOption] | None = None,
    ) -> list[dict[str, Any]]:
        collected_ids: list[int] = []

        if option_ids is not None:
            if isinstance(option_ids, (str, bytes)) or not hasattr(option_ids, '__iter__'):
                raise InvalidOptionError('Некоректний список опцій.')
            for raw_id in option_ids:
                parsed = _parse_strict_positive_int(raw_id)
                if parsed is None:
                    raise InvalidOptionError('Некоректний ідентифікатор опції.')
                collected_ids.append(parsed)

        if option_id is not None and option_id != '':
            parsed = _parse_strict_positive_int(option_id)
            if parsed is None:
                raise InvalidOptionError('Некоректний ідентифікатор опції.')
            collected_ids.append(parsed)

        if selected_options is not None:
            if not isinstance(selected_options, list):
                raise InvalidOptionError('Некоректний формат обраних опцій.')
            for entry in selected_options:
                if not isinstance(entry, dict):
                    raise InvalidOptionError('Некоректний формат обраної опції.')
                raw_entry_id = (
                    entry['option_id']
                    if 'option_id' in entry and entry['option_id'] is not None
                    else entry.get('id')
                )
                parsed = _parse_strict_positive_int(raw_entry_id)
                if parsed is None:
                    raise InvalidOptionError('Опція повинна містити коректний ідентифікатор.')
                if 'price_delta' in entry and entry['price_delta'] is not None:
                    if _parse_finite_decimal(entry['price_delta']) is None:
                        raise InvalidOptionError('Некоректна вартість опції.')
                collected_ids.append(parsed)

        unique_ids = sorted(set(collected_ids))
        if not unique_ids:
            return []

        if preloaded_options is not None:
            matched = [
                preloaded_options[opt_id]
                for opt_id in unique_ids
                if opt_id in preloaded_options
            ]
        else:
            matched = list(
                DishOption.objects.filter(dish=dish, id__in=unique_ids).order_by('id')
            )
        if len(matched) != len(unique_ids):
            raise InvalidOptionError('Обрана опція недоступна для цієї страви.')

        result: list[dict[str, Any]] = []
        for opt in matched:
            if _parse_finite_decimal(opt.price_delta) is None:
                raise InvalidOptionError('Некоректна вартість опції в меню.')
            result.append({
                'option_id': opt.id,
                'name': opt.name,
                'price_delta': str(opt.price_delta),
            })
        return result

    @staticmethod
    def _extract_option_ids(options: Any) -> tuple[int, ...] | None:
        if not options:
            return ()
        if not isinstance(options, list):
            return None
        ids: list[int] = []
        for entry in options:
            if not isinstance(entry, dict):
                return None
            raw_id = (
                entry['option_id']
                if 'option_id' in entry and entry['option_id'] is not None
                else entry.get('id')
            )
            parsed = _parse_strict_positive_int(raw_id)
            if parsed is None:
                return None
            ids.append(parsed)
        return tuple(sorted(ids))

    @classmethod
    def _items_options_match(
        cls,
        existing_options: Any,
        target_options: list[dict[str, Any]],
        target_sig: tuple[int, ...] | None,
    ) -> bool:
        existing_sig = cls._extract_option_ids(existing_options)
        if target_sig is not None and existing_sig is not None:
            return existing_sig == target_sig
        return existing_options == target_options

    @classmethod
    def add_dish(
        cls,
        request: HttpRequest,
        dish_id: int,
        quantity: int = 1,
        option_id: int | None = None,
        option_ids: list[int] | None = None,
        selected_options: list[dict[str, Any]] | None = None,
    ) -> CartItem:
        user = getattr(request, 'user', None)
        if (
            user is not None
            and user.is_authenticated
            and not user.is_superuser
            and getattr(user, 'role', None) in (
                Role.RESTAURANT_ADMIN,
                Role.COURIER,
            )
        ):
            raise CartForbiddenError(
                'Персонал ресторану не може замовляти страви через клієнтський кошик.'
            )

        if quantity <= 0:
            quantity = 1
        quantity = min(quantity, 99)

        dish = Dish.objects.select_related('category').filter(pk=dish_id).first()
        if dish is None:
            raise DishNotFoundError('Страву не знайдено.')
        if not dish.is_available or not dish.category.is_active:
            raise DishUnavailableError('Ця страва тимчасово недоступна для замовлення.')

        canonical_options = cls._canonicalize_options_for_dish(
            dish,
            option_id=option_id,
            option_ids=option_ids,
            selected_options=selected_options,
        )
        target_sig = cls._extract_option_ids(canonical_options)
        session = getattr(request, 'session', None)

        with _sqlite_cart_guard():
            for attempt in range(2):
                cart = cls.get_or_create_cart(request)
                with transaction.atomic():
                    locked_cart = Cart.objects.select_for_update().filter(id=cart.id).first()
                    if locked_cart is None:
                        cls._invalidate_cart_cache(request)
                        if session is not None and hasattr(session, 'pop'):
                            session.pop('guest_cart_id', None)
                        if attempt == 0:
                            continue
                        raise CartEmptyError('Кошик було видалено. Спробуйте ще раз.')

                    for item in locked_cart.items.filter(dish=dish):
                        if cls._items_options_match(
                            item.selected_options,
                            canonical_options,
                            target_sig,
                        ):
                            item.quantity = min(99, item.quantity + quantity)
                            item.save(update_fields=['quantity', 'updated_at'])
                            cls._invalidate_cart_cache(request)
                            return item

                    new_item = CartItem.objects.create(
                        cart=locked_cart,
                        dish=dish,
                        quantity=quantity,
                        selected_options=canonical_options,
                    )
                    cls._invalidate_cart_cache(request)
                    return new_item

        raise CartEmptyError('Не вдалося додати страву до кошика.')

    @classmethod
    def update_item_quantity(
        cls,
        request: HttpRequest,
        item_id: int,
        quantity: int,
    ) -> CartItem | None:
        cart = cls.get_cart(request)
        if not cart:
            return None

        with _sqlite_cart_guard(), transaction.atomic():
            locked_cart = Cart.objects.select_for_update().filter(id=cart.id).first()
            if locked_cart is None:
                cls._invalidate_cart_cache(request)
                return None

            item = locked_cart.items.select_for_update().filter(id=item_id).first()
            if not item:
                return None

            cls._invalidate_cart_cache(request)
            if quantity <= 0:
                item.delete()
                if not locked_cart.items.exists():
                    from support.memory import reset_upsell_cycle_for_request

                    reset_upsell_cycle_for_request(request)
                return None

            quantity = min(quantity, 99)
            item.quantity = quantity
            item.save(update_fields=['quantity', 'updated_at'])
            return item

    @classmethod
    def remove_item(cls, request: HttpRequest, item_id: int) -> bool:
        cart = cls.get_cart(request)
        if not cart:
            return False

        with _sqlite_cart_guard(), transaction.atomic():
            locked_cart = Cart.objects.select_for_update().filter(id=cart.id).first()
            if locked_cart is None:
                cls._invalidate_cart_cache(request)
                return False

            item = locked_cart.items.select_for_update().filter(id=item_id).first()
            if not item:
                return False

            cls._invalidate_cart_cache(request)
            item.delete()
            if not locked_cart.items.exists():
                from support.memory import reset_upsell_cycle_for_request

                reset_upsell_cycle_for_request(request)
            return True

    @classmethod
    def clear_cart(cls, request: HttpRequest) -> None:
        from support.memory import reset_upsell_cycle_for_request

        cart = cls.get_cart(request)
        with _sqlite_cart_guard(), transaction.atomic():
            if cart is not None:
                locked_cart = Cart.objects.select_for_update().filter(id=cart.id).first()
                if locked_cart is not None:
                    locked_cart.items.all().delete()
                cls._invalidate_cart_cache(request)
            reset_upsell_cycle_for_request(request)

    @classmethod
    def merge_guest_cart(cls, request: HttpRequest, user: Any) -> None:
        if request is None:
            return

        session = getattr(request, 'session', None)
        pre_token = get_pre_login_guest_token(request) or get_guest_token(request, create=False)
        if pre_token and session is not None:
            session[PRE_LOGIN_GUEST_TOKEN_SESSION_KEY] = pre_token
            _mark_session_modified(session)

        memory_tokens: list[str] = []
        if pre_token:
            memory_tokens.append(pre_token)
        current_guest_token = get_guest_token(request, create=False)
        if current_guest_token and current_guest_token not in memory_tokens:
            memory_tokens.append(current_guest_token)
        if memory_tokens:
            from support.memory import merge_guest_memory_to_user

            for token in memory_tokens:
                merge_guest_memory_to_user(user, token)

        cart_id = (
            _session_get(session, 'guest_cart_id')
            or getattr(request, '_pre_login_guest_cart_id', None)
        )

        with _sqlite_cart_guard(), transaction.atomic():
            guest_cart = None
            if cart_id:
                candidate = Cart.objects.select_for_update().filter(
                    id=cart_id,
                    user__isnull=True,
                ).first()
                if candidate and (
                    not pre_token
                    or not candidate.guest_token
                    or candidate.guest_token == pre_token
                ):
                    guest_cart = candidate

            if guest_cart is None and pre_token:
                guest_cart = Cart.objects.select_for_update().filter(
                    guest_token=pre_token,
                    user__isnull=True,
                ).first()

            if guest_cart is None:
                return

            user_cart = Cart.objects.select_for_update().filter(user=user).first()
            if user_cart is None:
                try:
                    with transaction.atomic():
                        user_cart = Cart.objects.create(user=user)
                except IntegrityError:
                    user_cart = Cart.objects.select_for_update().get(user=user)

            guest_items = list(guest_cart.items.select_related('dish').all())
            if guest_items:
                dish_ids = {
                    item.dish_id
                    for item in guest_items
                    if item.dish_id is not None and item.selected_options
                }
                options_by_dish: dict[int, dict[int, DishOption]] = {}
                if dish_ids:
                    for opt in DishOption.objects.filter(dish_id__in=dish_ids).order_by('id'):
                        options_by_dish.setdefault(opt.dish_id, {})[opt.id] = opt

                user_items_by_dish: dict[int, list[CartItem]] = {}
                for existing_user_item in user_cart.items.select_for_update().all():
                    user_items_by_dish.setdefault(existing_user_item.dish_id, []).append(
                        existing_user_item
                    )

                for guest_item in guest_items:
                    guest_options = guest_item.selected_options or []
                    if guest_options:
                        try:
                            guest_options = cls._canonicalize_options_for_dish(
                                guest_item.dish,
                                selected_options=guest_options,
                                preloaded_options=options_by_dish.get(guest_item.dish_id, {}),
                            )
                        except InvalidOptionError:
                            guest_options = (
                                list(guest_options) if isinstance(guest_options, list) else []
                            )

                    guest_sig = cls._extract_option_ids(guest_options)
                    matched = False
                    for user_item in user_items_by_dish.get(guest_item.dish_id, ()):
                        if cls._items_options_match(
                            user_item.selected_options,
                            guest_options,
                            guest_sig,
                        ):
                            user_item.quantity = min(99, user_item.quantity + guest_item.quantity)
                            user_item.save(update_fields=['quantity', 'updated_at'])
                            matched = True
                            break

                    if not matched:
                        guest_item.cart = user_cart
                        guest_item.quantity = min(99, guest_item.quantity)
                        guest_item.selected_options = guest_options
                        guest_item.save(
                            update_fields=['cart', 'quantity', 'selected_options', 'updated_at']
                        )
                        user_items_by_dish.setdefault(guest_item.dish_id, []).append(guest_item)

            guest_cart.delete()
            if session is not None and hasattr(session, 'pop'):
                session.pop('guest_cart_id', None)
                _mark_session_modified(session)
            cls._invalidate_cart_cache(request)

    merge_guest_cart_to_user = merge_guest_cart


class StripeService:
    @classmethod
    def get_stripe_secret_key(cls) -> str:
        return getattr(settings, 'STRIPE_SECRET_KEY', '') or os.getenv('STRIPE_SECRET_KEY', '')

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
                raise ValueError('Створення платіжної сесії можливе лише для замовлень у статусі PENDING.')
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
                raise ValueError('Сума замовлення повинна бути більшою за 0 для створення сесії оплати.')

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
                if _get_val(existing_session, 'status') == 'open' and _get_val(existing_session, 'url'):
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
        order = None
        if session_id:
            order = Order.objects.select_for_update().filter(stripe_session_id=session_id).first()
        if not order and payment_intent_id:
            order = Order.objects.select_for_update().filter(
                stripe_payment_intent_id=payment_intent_id
            ).first()
        if not order and order_number:
            order = Order.objects.select_for_update().filter(order_number=order_number).first()
        if not order and order_id is not None:
            parsed_id = _parse_strict_positive_int(order_id)
            if parsed_id is not None:
                order = Order.objects.select_for_update().filter(id=parsed_id).first()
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
        if success_status == OrderStatus.PREPARING and order.can_transition_to(OrderStatus.PREPARING):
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
        if order.access_token:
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
            or event_type in ('checkout.session.async_payment_failed', 'checkout.session.expired')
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
            or (amount == 0 and amount_refunded > 0 and order_cents > 0 and amount_refunded >= order_cents)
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


class OrderService:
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
        name = (customer_name or '').strip()
        phone = normalize_phone(customer_phone)
        address = (delivery_address or '').strip()
        cleaned_notes = (notes or '').strip()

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

        if payment_method not in PaymentMethod.values:
            raise ValidationError({'payment_method': 'Обрано некоректний спосіб оплати.'})

        req_user = getattr(request, 'user', None)
        user = req_user if req_user is not None and req_user.is_authenticated else None

        email = normalize_email(customer_email)
        if not email and user is not None:
            email = normalize_email(getattr(user, 'email', ''))
        if email:
            validate_email(email)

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
                dish_ids = {item.dish_id for item in available_items}
                options_by_dish: dict[int, dict[int, DishOption]] = {}
                for opt in DishOption.objects.filter(dish_id__in=dish_ids):
                    options_by_dish.setdefault(opt.dish_id, {})[opt.id] = opt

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

                guest_token = get_guest_token(request, create=True) if user is None else ''
                order = Order.objects.create(
                    user=user,
                    guest_token=guest_token,
                    customer_name=name,
                    customer_phone=phone,
                    customer_email=email,
                    delivery_address=address,
                    payment_method=payment_method,
                    status=OrderStatus.PENDING,
                    payment_status=PaymentStatus.PENDING,
                    subtotal_amount=quantize_money(total_amount),
                    total_amount=quantize_money(total_amount),
                    notes=cleaned_notes,
                    eta_minutes=30,
                )

                for item, unit_price, verified_options in prepared_items:
                    OrderItem.objects.create(
                        order=order,
                        dish=item.dish,
                        dish_title=item.dish.title,
                        price=unit_price,
                        quantity=item.quantity,
                        selected_options=verified_options,
                    )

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
                    user_id=user.pk if user is not None else None,
                    guest_token=guest_token,
                )
                schedule_on_commit(update_customer_memory_from_order, order.pk)

        if stale_only_deleted:
            raise DishUnavailableError('У вашому кошику немає доступних для замовлення страв.')

        if PaymentMethod.is_online(payment_method) and create_stripe_session:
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

        dish_ids = {item.dish_id for item in available_items}
        options_by_dish: dict[int, dict[int, DishOption]] = {}
        for opt in DishOption.objects.filter(dish_id__in=dish_ids):
            options_by_dish.setdefault(opt.dish_id, {})[opt.id] = opt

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
        if order.access_token:
            tracking_path = _append_access_token_param(tracking_path, order.access_token)

        receipt_path = ''
        if ReceiptService.is_receipt_available(order):
            receipt_path = reverse(
                'orders:order_receipt_pdf',
                kwargs={'order_number': order.order_number},
            )
            if order.access_token:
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

        req_user = getattr(request, 'user', None)
        if (
            req_user is not None
            and req_user.is_authenticated
            and not req_user.is_superuser
            and getattr(req_user, 'role', None) in (
                Role.RESTAURANT_ADMIN,
                Role.COURIER,
            )
        ):
            raise CartForbiddenError(
                'Персонал ресторану не може оформлювати клієнтські замовлення.'
            )

        name = (customer_name or '').strip()
        phone = normalize_phone(customer_phone)
        address = (delivery_address or '').strip()
        cleaned_notes = (notes or '').strip()
        method = str(payment_method or PaymentMethod.ONLINE).strip().upper()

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

        user = req_user if req_user is not None and req_user.is_authenticated else None
        email = normalize_email(customer_email)
        if not email and user is not None:
            email = normalize_email(getattr(user, 'email', ''))
        if email:
            validate_email(email)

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
                        dish_ids = {item.dish_id for item in available_items}
                        options_by_dish: dict[int, dict[int, DishOption]] = {}
                        for opt in DishOption.objects.filter(dish_id__in=dish_ids):
                            options_by_dish.setdefault(opt.dish_id, {})[opt.id] = opt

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
                                        customer_name=name,
                                        customer_phone=phone,
                                        customer_email=email,
                                        delivery_address=address,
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
                                        notes=cleaned_notes,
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
                                for item, unit_q, verified_options in prepared_items:
                                    OrderItem.objects.create(
                                        order=created_order,
                                        dish=item.dish,
                                        dish_title=item.dish.title,
                                        price=unit_q,
                                        quantity=item.quantity,
                                        selected_options=verified_options,
                                    )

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
                except Exception:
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
