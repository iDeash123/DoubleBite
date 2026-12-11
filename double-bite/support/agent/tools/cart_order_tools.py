from decimal import Decimal
from typing import Any

from django.core.exceptions import ValidationError
from django.http import Http404, HttpRequest
from orders.exceptions import (
    CartEmptyError,
    CartForbiddenError,
    DishNotFoundError,
    DishUnavailableError,
    InvalidOptionError,
    OrderMinimumAmountError,
    StripeCheckoutError,
)
from orders.models import PaymentMethod, PaymentStatus
from orders.services import CartService, OrderService

from support.memory import get_customer_memory, reset_upsell_cycle_for_session
from support.models import ChatSession
from support.services import ChatSessionService, check_order_status_for_request

from .common import (
    _INT32_MAX,
    _find_dish,
    _parse_strict_int,
    _resolve_active_session,
    _resolve_cart_item,
)
from .menu_tools import _get_upsell_candidates


def _handle_check_order_status(
    arguments: dict[str, Any],
    request: HttpRequest | None,
) -> dict[str, Any]:
    order_id = arguments.get('order_id')
    if (
        order_id is None
        or isinstance(order_id, bool)
        or (isinstance(order_id, str) and not order_id.strip())
        or order_id == 0
    ):
        return {'error': 'Будь ласка, вкажіть номер замовлення.'}
    if request is None:
        return {'error': 'Запит не надано для перевірки прав доступу.'}
    return check_order_status_for_request(request, order_id)


def _handle_add_to_cart(
    arguments: dict[str, Any],
    request: HttpRequest | None,
    session: ChatSession | None = None,
) -> dict[str, Any]:
    if request is None:
        return {'error': 'Неможливо оновити кошик: сесія не знайдена.'}

    dish_id_raw = arguments.get('dish_id')
    dish_id = (
        _parse_strict_int(dish_id_raw, min_value=1)
        if dish_id_raw not in (None, '')
        else None
    )
    dish_name = arguments.get('dish_name')

    qty_raw = arguments.get('quantity')
    if qty_raw in (None, ''):
        quantity = 1
    else:
        parsed_qty = _parse_strict_int(
            qty_raw, min_value=-_INT32_MAX, max_value=_INT32_MAX
        )
        if parsed_qty is None:
            return {'error': 'Некоректна кількість порцій.'}
        quantity = 1 if parsed_qty <= 0 else min(parsed_qty, 99)

    option_id_raw = arguments.get('option_id')
    option_id: int | None = None
    if option_id_raw not in (None, ''):
        option_id = _parse_strict_int(option_id_raw, min_value=1)
        if option_id is None:
            return {'error': 'Некоректний ідентифікатор опції.'}

    dish = _find_dish(dish_id=dish_id, dish_name=dish_name)
    if not dish:
        identifier = dish_name or dish_id_raw or 'невідома страва'
        return {
            'error': (
                f'Страву «{identifier}» не знайдено в меню. '
                'Будь ласка, перевірте назву або скористайтеся пошуком.'
            )
        }

    try:
        item = CartService.add_dish(
            request=request,
            dish_id=dish.id,
            quantity=quantity,
            option_id=option_id,
        )
        if hasattr(request, 'session'):
            request.session.save()

        cart = CartService.get_cart(request)
        total_amount = float(cart.total_amount) if cart else 0.0
        items_count = CartService.get_items_count(request)
        upsell_candidates = _get_upsell_candidates(
            request,
            session,
            added_dish=dish,
        )

        return {
            'success': True,
            'action': 'add_to_cart',
            'dish_id': dish.id,
            'dish_title': item.dish.title,
            'quantity': item.quantity,
            'added_quantity': quantity,
            'unit_price': float(item.unit_price),
            'total_amount': total_amount,
            'cart_items_count': items_count,
            'upsell_candidates': upsell_candidates,
            'message': (
                f'Страву «{item.dish.title}» ({quantity} шт.) '
                'успішно додано до кошика.'
            ),
        }
    except (
        Http404,
        CartEmptyError,
        CartForbiddenError,
        DishNotFoundError,
        DishUnavailableError,
        InvalidOptionError,
    ) as exc:
        return {'error': str(exc)}
    except (ValueError, KeyError, TypeError) as exc:
        return {'error': f'Помилка при додаванні до кошика: {exc!s}'}


def _handle_update_cart_quantity(
    arguments: dict[str, Any],
    request: HttpRequest | None,
    session: ChatSession | None = None,
) -> dict[str, Any]:
    if request is None:
        return {
            'success': False,
            'error': 'Неможливо оновити кошик: сесія не знайдена.',
        }

    quantity = _parse_strict_int(
        arguments.get('quantity'),
        min_value=0,
        max_value=_INT32_MAX,
    )
    if quantity is None:
        return {
            'success': False,
            'error': 'Некоректна кількість порцій. Вкажіть ціле число від 0.',
        }

    cart = CartService.get_cart(request)
    if not cart or cart.items.count() == 0:
        return {
            'success': False,
            'error': 'Ваш кошик наразі порожній, немає страв для зміни кількості.',
        }

    target_item, resolve_error = _resolve_cart_item(cart, arguments)
    if resolve_error is not None or target_item is None:
        return resolve_error or {
            'success': False,
            'error': 'Позицію не знайдено у вашому кошику.',
        }

    dish_title = target_item.dish.title
    dish_id_val = target_item.dish_id
    target_item_id = target_item.id

    if quantity <= 0:
        CartService.remove_item(request, target_item_id)
        actual_quantity = 0
        action_desc = f'Позицію «{dish_title}» видалено з кошика.'
    else:
        updated_item = CartService.update_item_quantity(
            request, target_item_id, quantity
        )
        if updated_item is None:
            return {
                'success': False,
                'error': f'Позицію «{dish_title}» не знайдено у вашому кошику.',
            }
        actual_quantity = updated_item.quantity
        action_desc = (
            f'Кількість страви «{dish_title}» успішно оновлено '
            f'до {actual_quantity} шт.'
        )

    if hasattr(request, 'session'):
        request.session.save()

    cart = CartService.get_cart(request)
    total_amount = float(cart.total_amount) if cart else 0.0
    items_count = CartService.get_items_count(request)
    if items_count == 0:
        effective_session = _resolve_active_session(request, session)
        reset_upsell_cycle_for_session(effective_session)
        if session is not None:
            session.upsell_offered_in_order_cycle = False

    return {
        'success': True,
        'action': 'update_cart_quantity',
        'cart_item_id': target_item_id,
        'dish_id': dish_id_val,
        'dish_title': dish_title,
        'quantity': actual_quantity,
        'total_amount': total_amount,
        'cart_items_count': items_count,
        'message': action_desc,
    }


def _handle_remove_from_cart(
    arguments: dict[str, Any],
    request: HttpRequest | None,
    session: ChatSession | None = None,
) -> dict[str, Any]:
    if request is None:
        return {
            'success': False,
            'error': 'Неможливо оновити кошик: сесія не знайдена.',
        }

    cart = CartService.get_cart(request)
    if not cart or cart.items.count() == 0:
        return {
            'success': False,
            'error': 'Кошик порожній.',
            'message': 'Кошик порожній.',
        }

    target_item, resolve_error = _resolve_cart_item(cart, arguments)
    if resolve_error is not None or target_item is None:
        return resolve_error or {
            'success': False,
            'error': 'Позицію не знайдено у вашому кошику.',
            'message': 'Позицію не знайдено у вашому кошику.',
        }

    dish_title = target_item.dish.title
    dish_id_val = target_item.dish_id
    target_item_id = target_item.id
    CartService.remove_item(request, target_item_id)
    if hasattr(request, 'session'):
        request.session.save()

    cart = CartService.get_cart(request)
    total_amount = float(cart.total_amount) if cart else 0.0
    items_count = CartService.get_items_count(request)
    if items_count == 0:
        effective_session = _resolve_active_session(request, session)
        reset_upsell_cycle_for_session(effective_session)
        if session is not None:
            session.upsell_offered_in_order_cycle = False

    return {
        'success': True,
        'action': 'remove_from_cart',
        'cart_item_id': target_item_id,
        'dish_id': dish_id_val,
        'dish_title': dish_title,
        'total_amount': total_amount,
        'cart_items_count': items_count,
        'message': f'Позицію «{dish_title}» успішно видалено з кошика.',
    }


def _normalize_payment_method(raw: Any) -> str:
    if raw is None or isinstance(raw, bool):
        return ''
    text = str(raw).strip()
    if not text:
        return ''
    upper = text.upper()
    if upper in PaymentMethod.values:
        return upper
    lower = text.casefold()
    if any(tok in lower for tok in ('stripe', 'онлайн', 'online', 'apple pay', 'google pay', 'сайт')):
        return PaymentMethod.ONLINE
    if any(tok in lower for tok in ('готівк', 'налич', 'cash')):
        return PaymentMethod.CASH
    if any(tok in lower for tok in ('термінал', 'терминал', 'курʼєр', "кур'єр", 'курьер', 'card')):
        return PaymentMethod.CARD
    return ''


def _extract_validation_error_message(exc: ValidationError) -> str:
    if hasattr(exc, 'message_dict') and isinstance(exc.message_dict, dict):
        parts: list[str] = []
        for msgs in exc.message_dict.values():
            if isinstance(msgs, (list, tuple)):
                parts.extend(str(m) for m in msgs if m)
            elif msgs:
                parts.append(str(msgs))
        if parts:
            return ' '.join(parts)
    if getattr(exc, 'messages', None):
        return ' '.join(str(m) for m in exc.messages if m)
    return str(exc)


def _prefill_checkout_profile(
    request: HttpRequest,
    session: ChatSession | None,
    arguments: dict[str, Any],
) -> dict[str, str]:
    memory = get_customer_memory(session=session, request=request)
    user = getattr(request, 'user', None)
    is_auth = bool(user is not None and getattr(user, 'is_authenticated', False))

    user_name = ''
    user_phone = ''
    user_email = ''
    user_address = ''
    if is_auth and user is not None:
        first_name = str(getattr(user, 'first_name', '') or '').strip()
        last_name = str(getattr(user, 'last_name', '') or '').strip()
        user_name = f'{first_name} {last_name}'.strip()
        user_phone = str(getattr(user, 'phone', '') or '').strip()
        user_email = str(getattr(user, 'email', '') or '').strip()
        addresses_mgr = getattr(user, 'addresses', None)
        if addresses_mgr is not None:
            saved_addrs = list(addresses_mgr.all())
            default_addr = next((a for a in saved_addrs if getattr(a, 'is_default', False)), None)
            picked_addr = default_addr or (saved_addrs[0] if saved_addrs else None)
            if picked_addr is not None and hasattr(picked_addr, 'format_full_address'):
                user_address = str(picked_addr.format_full_address() or '').strip()

    mem_name = str(getattr(memory, 'preferred_name', '') or '').strip() if memory else ''
    mem_phone = str(getattr(memory, 'preferred_phone', '') or '').strip() if memory else ''
    mem_email = str(getattr(memory, 'preferred_email', '') or '').strip() if memory else ''
    mem_address = str(getattr(memory, 'preferred_address', '') or '').strip() if memory else ''

    arg_name = str(arguments.get('customer_name') or '').strip()
    arg_phone = str(arguments.get('customer_phone') or '').strip()
    arg_email = str(arguments.get('customer_email') or '').strip()
    arg_address = str(arguments.get('delivery_address') or '').strip()
    arg_method = _normalize_payment_method(arguments.get('payment_method'))

    return {
        'customer_name': arg_name or user_name or mem_name,
        'customer_phone': arg_phone or user_phone or mem_phone,
        'customer_email': arg_email or user_email or mem_email,
        'delivery_address': arg_address or user_address or mem_address,
        'payment_method': arg_method,
    }


def _handle_prepare_or_create_chat_order(
    arguments: dict[str, Any],
    request: HttpRequest | None,
    session: ChatSession | None = None,
) -> dict[str, Any]:
    if request is None:
        return {
            'status': 'error',
            'error': 'Неможливо оформити замовлення: сесія не знайдена.',
        }

    effective_session = _resolve_active_session(request, session)
    if effective_session is None:
        effective_session = ChatSessionService.get_or_create_active_session(request)

    resolved = _prefill_checkout_profile(request, effective_session, arguments)
    prefilled = {k: v for k, v in resolved.items() if v}

    missing: list[str] = []
    for required_field in (
        'customer_name',
        'customer_phone',
        'delivery_address',
        'payment_method',
    ):
        if not resolved.get(required_field):
            missing.append(required_field)

    if missing and not resolved.get('customer_email'):
        missing.append('customer_email')

    if missing:
        cart = CartService.get_cart(request)
        has_cart_items = bool(
            cart is not None
            and any(
                item.is_available
                for item in cart.items.select_related('dish', 'dish__category').all()
            )
        )
        if not has_cart_items:
            return {
                'status': 'error',
                'error': 'Кошик порожній. Спочатку додайте страви для оформлення замовлення.',
            }
        return {
            'status': 'missing_fields',
            'missing': missing,
            'prefilled': prefilled,
            'message': 'Для оформлення замовлення уточніть, будь ласка, відсутні реквізити.',
        }

    notes = str(arguments.get('notes') or '').strip()
    try:
        result = OrderService.create_order_from_chat(
            request=request,
            session=effective_session,
            customer_name=resolved['customer_name'],
            customer_phone=resolved['customer_phone'],
            delivery_address=resolved['delivery_address'],
            payment_method=resolved['payment_method'],
            customer_email=resolved['customer_email'],
            notes=notes,
        )
    except ValidationError as exc:
        return {
            'status': 'error',
            'error': _extract_validation_error_message(exc),
        }
    except (
        CartEmptyError,
        CartForbiddenError,
        DishUnavailableError,
        InvalidOptionError,
        OrderMinimumAmountError,
        StripeCheckoutError,
    ) as exc:
        return {
            'status': 'error',
            'error': str(exc),
        }

    if hasattr(request, 'session') and hasattr(request.session, 'save'):
        request.session.save()

    order = result.order
    promo_title = (
        str(order.applied_promotion.title)
        if order.applied_promotion_id and order.applied_promotion is not None
        else ''
    )
    payload: dict[str, Any] = {
        'status': 'created',
        'order_number': order.order_number,
        'payment_method': order.payment_method,
        'subtotal_amount': f'{order.subtotal_amount:.2f}',
        'discount_amount': f'{order.discount_amount:.2f}',
        'applied_promotion_title': promo_title,
        'delivery_fee_amount': f'{order.delivery_fee_amount:.2f}',
        'total_amount': f'{order.total_amount:.2f}',
        'tracking_url': result.tracking_url,
        'cart_items_count': 0,
        'action': 'create_order',
    }
    if result.payment_url:
        payload['payment_url'] = result.payment_url
        payload['payment_card'] = {
            'kind': 'payment_card',
            'order_number': order.order_number,
            'payment_method': order.payment_method,
            'total_amount': f'{order.total_amount:.2f}',
            'currency': 'грн',
            'payment_url': result.payment_url,
            'tracking_url': result.tracking_url,
            'subtitle': 'Картка, Apple Pay, Google Pay',
        }
    if result.receipt_url:
        payload['receipt_url'] = result.receipt_url

    has_order_email = bool(
        (order.customer_email or '').strip()
        or (order.user_id and order.user and (order.user.email or '').strip())
    )
    if order.is_online_payment and result.payment_url:
        payload['message'] = (
            f'Замовлення #{order.order_number} на суму {order.total_amount:.2f} грн '
            'створено. Натисніть кнопку «Оплатити» нижче для завершення оплати.'
        )
    elif order.is_online_payment and order.payment_status == PaymentStatus.PAID:
        payload['message'] = (
            f'Замовлення #{order.order_number} на суму {order.total_amount:.2f} грн '
            'вже оплачено та передано на кухню.'
        )
    elif order.is_online_payment:
        payload['message'] = (
            f'Замовлення #{order.order_number} на суму {order.total_amount:.2f} грн '
            'створено.'
        )
    elif has_order_email:
        payload['message'] = (
            f'Замовлення #{order.order_number} на суму {order.total_amount:.2f} грн '
            'передано на кухню, а товарний PDF-чек надіслано на вашу пошту.'
        )
    else:
        payload['message'] = (
            f'Замовлення #{order.order_number} на суму {order.total_amount:.2f} грн '
            'передано на кухню. Товарний PDF-чек доступний за посиланням замовлення.'
        )
    return payload


def _handle_view_cart(request: HttpRequest | None) -> dict[str, Any]:
    if request is None:
        return {'error': 'Неможливо отримати кошик: сесія не знайдена.'}

    cart = CartService.get_cart(request)
    pricing = OrderService.calculate_cart_pricing(cart)
    if not cart or cart.items.count() == 0:
        return {
            'items': [],
            'subtotal_amount': 0.0,
            'discount_amount': 0.0,
            'applied_promotion_title': '',
            'delivery_fee_amount': 0.0,
            'total_amount': 0.0,
            'estimated_order_total': 0.0,
            'free_delivery_remaining': float(pricing.free_delivery_remaining),
            'meets_min_amount': False,
            'cart_items_count': 0,
            'message': 'Ваш кошик наразі порожній.',
        }

    items_list = [
        {
            'item_id': item.id,
            'cart_item_id': item.id,
            'dish_id': item.dish_id,
            'title': item.dish.title if item.dish else 'Страва',
            'quantity': item.quantity,
            'unit_price': float(item.unit_price),
            'total_price': float(item.total_price),
            'selected_options': item.selected_options or [],
            'is_available': item.is_available,
        }
        for item in cart.items.select_related('dish').all()
    ]
    items_after_discount = max(
        Decimal('0.00'),
        pricing.subtotal_amount - pricing.discount_amount,
    )
    return {
        'items': items_list,
        'subtotal_amount': float(pricing.subtotal_amount),
        'discount_amount': float(pricing.discount_amount),
        'applied_promotion_title': pricing.applied_promotion_title,
        'delivery_fee_amount': float(pricing.delivery_fee_amount),
        'total_amount': float(items_after_discount),
        'estimated_order_total': float(pricing.total_amount),
        'free_delivery_remaining': float(pricing.free_delivery_remaining),
        'meets_min_amount': pricing.meets_min_amount,
        'cart_items_count': CartService.get_items_count(request),
    }
