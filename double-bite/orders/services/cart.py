import threading
from contextlib import nullcontext
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.http import HttpRequest
from menu.models import Dish, DishOption

from orders.exceptions import (
    CartEmptyError,
    CartForbiddenError,
    DishNotFoundError,
    DishUnavailableError,
    InvalidOptionError,
)
from orders.middleware import (
    PRE_LOGIN_GUEST_TOKEN_SESSION_KEY,
    get_guest_token,
    get_pre_login_guest_token,
)
from orders.models import Cart, CartItem
from orders.permissions import is_staff_blocked

from .pricing import (
    _mark_session_modified,
    _parse_finite_decimal,
    _parse_strict_positive_int,
    _session_get,
)

_SQLITE_CART_LOCK = threading.RLock()


def _sqlite_cart_guard() -> Any:
    db_conn = transaction.get_connection()
    if db_conn.vendor == 'sqlite' and not db_conn.in_atomic_block:
        return _SQLITE_CART_LOCK
    return nullcontext()


@dataclass(frozen=True)
class CartSummary:
    items: list[CartItem]
    total_amount: Decimal
    total_quantity: int
    meets_min_amount: bool


class CartService:
    @staticmethod
    def has_items(cart: Cart | None) -> bool:
        if cart is None or not getattr(cart, 'pk', None):
            return False
        prefetched = getattr(cart, '_prefetched_objects_cache', None)
        if isinstance(prefetched, dict) and 'items' in prefetched:
            return len(prefetched['items']) > 0
        return cart.items.exists()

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
        if is_staff_blocked(getattr(request, 'user', None)):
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
