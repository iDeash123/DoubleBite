import logging
import os
import re
from decimal import Decimal
from typing import Any

import stripe
from config.partials import render_partial_or_full
from config.security import consume_rate_limit, get_client_ip, rate_limit_429_response
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseForbidden
from django.shortcuts import redirect, render
from django.urls import reverse, reverse_lazy
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from .codes import normalize_order_code
from .exceptions import (
    CartEmptyError,
    CartForbiddenError,
    DishNotFoundError,
    DishUnavailableError,
    InvalidOptionError,
    InvalidStatusTransitionError,
    OrderMinimumAmountError,
)
from .forms import OrderCheckoutForm
from .models import Order, OrderStatus, PaymentMethod, PaymentStatus
from .permissions import (
    can_pay_order_online,
    can_view_order_list,
    is_order_staff,
    is_staff_blocked,
    matches_order_access_token,
    user_can_cancel_order,
    user_can_view_order,
)
from .receipts import ReceiptService
from .selectors import (
    build_checkout_initial_data,
    find_recent_pending_order,
    get_customer_orders,
    get_order_by_code,
    get_order_for_receipt,
    get_user_saved_addresses,
    resolve_order_lookup,
)
from .services import CartService, OrderService, StripeService

logger = logging.getLogger('orders')

_STRICT_INT_RE = re.compile(r'-?[0-9]+')
_INT32_MIN = -(2**31)
_INT32_MAX = 2**31 - 1
_ORDER_LOOKUP_RATE_LIMIT = 15
_ORDER_LOOKUP_CODE_RATE_LIMIT = 10
_ORDER_LOOKUP_RATE_PERIOD = 60
_ORDER_LOOKUP_NEUTRAL_ERROR = (
    'Замовлення не знайдено або немає доступу. '
    'Перевірте код замовлення та останні 4 цифри телефону.'
)


def _parse_strict_int(raw: Any) -> int | None:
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
    if _INT32_MIN <= val <= _INT32_MAX:
        return val
    return None


def _store_order_access_in_session(request: HttpRequest, order: Order) -> None:
    session = getattr(request, 'session', None)
    if session is None:
        return
    session[f'order_token_{order.pk}'] = order.access_token
    if hasattr(session, 'modified'):
        session.modified = True


def _safe_referer_redirect(
    request: HttpRequest,
    fallback: str = 'menu:catalog',
) -> HttpResponse:
    referer = request.META.get('HTTP_REFERER')
    if referer and url_has_allowed_host_and_scheme(
        url=referer,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return redirect(referer)
    return redirect(fallback)


def _build_cart_context(
    request: HttpRequest,
    *,
    include_min_diff: bool = False,
) -> dict[str, Any]:
    cart = CartService.get_cart(request)
    summary = CartService.summary(cart)
    request._cached_cart_summary_obj = summary
    min_order_amount = getattr(settings, 'MIN_ORDER_AMOUNT', Decimal(200))
    context: dict[str, Any] = {
        'cart': cart,
        'items': summary.items,
        'total_amount': summary.total_amount,
        'total_quantity': summary.total_quantity,
        'min_order_amount': min_order_amount,
        'meets_min_amount': summary.meets_min_amount,
    }
    if include_min_diff:
        context['min_diff'] = max(Decimal('0.00'), min_order_amount - summary.total_amount)
    return context


def _get_order_or_404(order_number: str, *, prefetch_items: bool = False) -> Order:
    order = get_order_by_code(order_number, prefetch_items=prefetch_items)
    if order is None:
        raise Http404('Замовлення не знайдено.')
    return order


def _redirect_to_recent_order(request: HttpRequest, recent_order: Order) -> HttpResponse:
    _store_order_access_in_session(request, recent_order)
    messages.info(
        request,
        f'Ваше замовлення {recent_order.order_number} вже оформлено. '
        f'Ви можете відстежити його статус.',
    )
    return redirect('orders:tracking', order_number=recent_order.order_number)


def cart_view(request: HttpRequest) -> HttpResponse:
    context = _build_cart_context(request, include_min_diff=True)
    if request.headers.get('HX-Request') and not request.headers.get('HX-History-Restore-Request'):
        context['render_cart_oob'] = True
        return render_partial_or_full(request, 'orders/cart.html#cart-content', context)
    return render_partial_or_full(request, 'orders/cart.html', context)


def cart_drawer_view(request: HttpRequest) -> HttpResponse:
    context = _build_cart_context(request, include_min_diff=False)
    if request.headers.get('HX-Request') and not request.headers.get('HX-History-Restore-Request'):
        context['render_cart_oob'] = True
        return render_partial_or_full(
            request,
            'partials/cart_drawer.html#cart-drawer-content',
            context,
        )
    return render(request, 'partials/cart_drawer.html', context)


@require_GET
def cart_badge_view(request: HttpRequest) -> HttpResponse:
    summary = CartService.summary(CartService.get_cart(request))
    request._cached_cart_summary_obj = summary
    return render(
        request,
        'partials/cart_badge.html',
        {
            'cart_items_count': summary.total_quantity,
            'total_amount': summary.total_amount,
        },
    )


@require_POST
def cart_add_view(request: HttpRequest, dish_id: int) -> HttpResponse:
    if is_staff_blocked(getattr(request, 'user', None)):
        return HttpResponseForbidden(
            'Персонал ресторану не може замовляти страви через клієнтський кошик.'
        )

    raw_qty = request.POST.get('quantity')
    if raw_qty is None or str(raw_qty).strip() == '':
        quantity = 1
    else:
        parsed_qty = _parse_strict_int(raw_qty)
        if parsed_qty is None or not (1 <= parsed_qty <= 99):
            return HttpResponse('Некоректна кількість страви.', status=400)
        quantity = parsed_qty

    raw_option_id = request.POST.get('option_id', '')
    option_id: int | None = None
    if str(raw_option_id).strip() != '':
        parsed_option = _parse_strict_int(raw_option_id)
        if parsed_option is None or parsed_option <= 0:
            return HttpResponse('Некоректний ідентифікатор опції.', status=400)
        option_id = parsed_option

    option_ids: list[int] = []
    for raw_opt in request.POST.getlist('option_ids'):
        stripped = str(raw_opt).strip()
        if not stripped:
            continue
        parsed_opt = _parse_strict_int(stripped)
        if parsed_opt is None or parsed_opt <= 0:
            return HttpResponse('Некоректний ідентифікатор опції.', status=400)
        option_ids.append(parsed_opt)

    try:
        CartService.add_dish(
            request,
            dish_id=dish_id,
            quantity=quantity,
            option_id=option_id,
            option_ids=option_ids or None,
        )
    except CartForbiddenError as exc:
        return HttpResponseForbidden(str(exc))
    except DishNotFoundError as exc:
        raise Http404(str(exc)) from exc
    except (DishUnavailableError, InvalidOptionError) as exc:
        if request.headers.get('HX-Request'):
            return HttpResponse(str(exc), status=400)
        messages.error(request, str(exc))
        return _safe_referer_redirect(request, fallback='menu:catalog')

    if request.headers.get('HX-Request'):
        summary = CartService.summary(CartService.get_cart(request))
        request._cached_cart_summary_obj = summary
        response = render(
            request,
            'partials/cart_badge.html',
            {
                'cart_items_count': summary.total_quantity,
                'total_amount': summary.total_amount,
            },
        )
        response['HX-Trigger'] = 'open-cart-drawer'
        return response

    return _safe_referer_redirect(request, fallback='menu:catalog')


def _cart_mutation_response(request: HttpRequest) -> HttpResponse:
    if request.headers.get('HX-Request'):
        if 'cart-drawer' in request.headers.get('HX-Target', ''):
            return cart_drawer_view(request)
        return cart_view(request)
    return redirect('orders:cart')


@require_POST
def cart_update_view(request: HttpRequest, item_id: int) -> HttpResponse:
    quantity = _parse_strict_int(request.POST.get('quantity'))
    if quantity is None or not (0 <= quantity <= 99):
        return HttpResponse('Некоректна кількість страви.', status=400)
    CartService.update_item_quantity(request, item_id=item_id, quantity=quantity)
    return _cart_mutation_response(request)


@require_POST
def cart_remove_view(request: HttpRequest, item_id: int) -> HttpResponse:
    CartService.remove_item(request, item_id=item_id)
    return _cart_mutation_response(request)


@require_POST
def cart_clear_view(request: HttpRequest) -> HttpResponse:
    CartService.clear_cart(request)
    return _cart_mutation_response(request)


def checkout_view(request: HttpRequest) -> HttpResponse:
    if is_staff_blocked(getattr(request, 'user', None)):
        return HttpResponseForbidden(
            'Персонал ресторану не може оформлювати клієнтські замовлення.'
        )

    cart = CartService.get_cart(request)
    if not CartService.has_items(cart):
        recent_order = find_recent_pending_order(request)
        if recent_order:
            return _redirect_to_recent_order(request, recent_order)
        messages.warning(request, 'Кошик порожній. Додайте страви для оформлення замовлення.')
        return redirect('orders:cart')

    summary = CartService.summary(cart)
    request._cached_cart_summary_obj = summary
    min_order_amount = getattr(settings, 'MIN_ORDER_AMOUNT', Decimal(200))

    if not summary.meets_min_amount:
        messages.warning(
            request,
            f'Мінімальна сума замовлення — {min_order_amount} грн. Додайте ще страв до кошика.',
        )
        return redirect('orders:cart')

    saved_addresses = get_user_saved_addresses(request.user)

    if request.method == 'POST':
        form = OrderCheckoutForm(request.POST)
        if form.is_valid():
            try:
                payment_method = form.cleaned_data['payment_method']
                order = OrderService.create_order_from_cart(
                    request=request,
                    customer_name=form.cleaned_data['customer_name'],
                    customer_phone=form.cleaned_data['customer_phone'],
                    delivery_address=form.cleaned_data['delivery_address'],
                    payment_method=payment_method,
                    notes=form.cleaned_data.get('notes', ''),
                    customer_email=form.cleaned_data.get('customer_email', ''),
                    create_stripe_session=False,
                )

                _store_order_access_in_session(request, order)
                redirect_url = reverse(
                    'orders:tracking',
                    kwargs={'order_number': order.order_number},
                )

                if PaymentMethod.is_online(payment_method):
                    try:
                        session = StripeService.create_checkout_session(order, request=request)
                        if session and getattr(session, 'url', None):
                            return redirect(session.url)
                    except (stripe.StripeError, ValueError) as exc:
                        logger.error('Error creating Stripe checkout session: %s', exc)
                        messages.warning(
                            request,
                            f'Замовлення {order.order_number} створено, але не вдалося '
                            f'перенаправити на оплату. Ви можете оплатити на сторінці замовлення.',
                        )
                        return redirect(redirect_url)

                messages.success(request, f'Замовлення {order.order_number} успішно оформлено!')
                return redirect(redirect_url)
            except CartEmptyError as exc:
                recent_order = find_recent_pending_order(request)
                if recent_order:
                    return _redirect_to_recent_order(request, recent_order)
                form.add_error(None, str(exc))
            except (
                DishUnavailableError,
                InvalidOptionError,
                OrderMinimumAmountError,
            ) as exc:
                form.add_error(None, str(exc))
            except ValidationError as exc:
                form.add_error(None, exc)
    else:
        form = OrderCheckoutForm(
            initial=build_checkout_initial_data(request.user, saved_addresses)
        )

    context = {
        'form': form,
        'cart': cart,
        'items': summary.items,
        'total_amount': summary.total_amount,
        'total_quantity': summary.total_quantity,
        'saved_addresses': saved_addresses,
    }
    return render(request, 'orders/checkout.html', context)


@require_GET
def order_lookup_view(request: HttpRequest) -> HttpResponse:
    raw_query = (request.GET.get('q') or '').strip()
    raw_phone_last4 = (request.GET.get('phone_last4') or '').strip()
    user = getattr(request, 'user', None)
    is_staff_lookup = is_order_staff(user)
    can_view_list = can_view_order_list(user)

    ip_limited, ip_retry_after = consume_rate_limit(
        'order_lookup_ip',
        get_client_ip(request) or 'unknown',
        limit=_ORDER_LOOKUP_RATE_LIMIT,
        period=_ORDER_LOOKUP_RATE_PERIOD,
    )
    code_limited = False
    code_retry_after = 0
    if raw_query and not ip_limited:
        normalized_code = normalize_order_code(raw_query) or raw_query.upper()[:64]
        code_limited, code_retry_after = consume_rate_limit(
            'order_lookup_code',
            normalized_code,
            limit=_ORDER_LOOKUP_CODE_RATE_LIMIT,
            period=_ORDER_LOOKUP_RATE_PERIOD,
        )
    if ip_limited or code_limited:
        retry_after = max(ip_retry_after, code_retry_after)
        response = rate_limit_429_response(
            request,
            retry_after,
            'Забагато спроб пошуку замовлення. Спробуйте ще раз через хвилину.',
            template_name='orders/lookup.html',
            context={
                'query': raw_query,
                'phone_last4': raw_phone_last4,
                'error_code': 'RATE_LIMITED',
                'error_message': '',
                'is_staff_lookup': is_staff_lookup,
                'can_view_order_list': can_view_list,
            },
        )
        response['Cache-Control'] = 'no-store'
        return response

    error_code = ''
    error_message = ''

    if raw_query:
        order, should_store_token = resolve_order_lookup(request, raw_query, raw_phone_last4)
        if order is not None:
            if should_store_token:
                _store_order_access_in_session(request, order)
            redirect_response = redirect('orders:tracking', order_number=order.order_number)
            redirect_response['Cache-Control'] = 'no-store'
            return redirect_response
        error_code = 'ORDER_NOT_FOUND'
        error_message = _ORDER_LOOKUP_NEUTRAL_ERROR
    elif 'q' in request.GET:
        error_code = 'ORDER_NOT_FOUND'
        error_message = _ORDER_LOOKUP_NEUTRAL_ERROR

    response = render(
        request,
        'orders/lookup.html',
        {
            'query': raw_query,
            'phone_last4': raw_phone_last4,
            'error_code': error_code,
            'error_message': error_message,
            'is_staff_lookup': is_staff_lookup,
            'can_view_order_list': can_view_list,
        },
    )
    response['Cache-Control'] = 'no-store'
    return response


def _build_tracking_context(request: HttpRequest, order: Order) -> dict[str, Any]:
    return {
        'order': order,
        'can_cancel': user_can_cancel_order(request, order),
        'can_pay_online': can_pay_order_online(order),
        'can_download_receipt': ReceiptService.is_receipt_available(order),
    }


def tracking_view(request: HttpRequest, order_number: str) -> HttpResponse:
    order = _get_order_or_404(order_number, prefetch_items=True)
    if not user_can_view_order(request, order):
        raise Http404('Замовлення не знайдено.')

    if matches_order_access_token(order, request.GET.get('t')):
        _store_order_access_in_session(request, order)
        return redirect('orders:tracking', order_number=order.order_number)

    if order.order_number != order_number:
        return redirect('orders:tracking', order_number=order.order_number)

    return render(request, 'orders/tracking.html', _build_tracking_context(request, order))


def tracking_status_view(request: HttpRequest, order_number: str) -> HttpResponse:
    order = _get_order_or_404(order_number, prefetch_items=True)
    if not user_can_view_order(request, order):
        raise Http404('Замовлення не знайдено.')

    return render_partial_or_full(
        request,
        'orders/tracking.html#order-status',
        _build_tracking_context(request, order),
    )


@require_GET
def order_receipt_pdf_view(request: HttpRequest, order_number: str) -> HttpResponse:
    order = get_order_for_receipt(order_number)
    if order is None or not user_can_view_order(request, order):
        raise Http404('Замовлення не знайдено.')
    if not ReceiptService.is_receipt_available(order):
        raise Http404('Чек для цього замовлення ще недоступний.')

    pdf_bytes = ReceiptService.build_receipt_pdf(
        order,
        domain=request.get_host(),
        protocol='https' if request.is_secure() else 'http',
    )
    filename = ReceiptService.get_receipt_filename(order.order_number)
    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    response['Content-Disposition'] = f'inline; filename="{filename}"'
    response['X-Content-Type-Options'] = 'nosniff'
    response['Cache-Control'] = 'private, no-store'
    return response


@require_POST
def order_cancel_view(request: HttpRequest, order_number: str) -> HttpResponse:
    order = _get_order_or_404(order_number)
    if not user_can_view_order(request, order):
        raise Http404('Замовлення не знайдено.')

    if not user_can_cancel_order(request, order):
        return HttpResponseForbidden('Ви не маєте прав для скасування цього замовлення.')

    try:
        OrderService.cancel_order(order)
        messages.info(request, f'Замовлення {order.order_number} успішно скасовано.')
    except InvalidStatusTransitionError as exc:
        messages.error(request, str(exc))

    return redirect('orders:tracking', order_number=order.order_number)


@login_required(login_url=reverse_lazy('accounts:login'))
def order_list_view(request: HttpRequest) -> HttpResponse:
    if not can_view_order_list(request.user):
        return HttpResponseForbidden('Перегляд списку замовлень доступний лише клієнтам.')
    paginator = Paginator(get_customer_orders(request.user), 15)
    page_obj = paginator.get_page(request.GET.get('page'))
    return render(
        request,
        'orders/order_list.html',
        {'orders': page_obj, 'page_obj': page_obj},
    )


@csrf_exempt
@require_POST
def stripe_webhook_view(request: HttpRequest) -> HttpResponse:
    sig_header = (
        request.headers.get('Stripe-Signature')
        or request.META.get('HTTP_STRIPE_SIGNATURE', '')
    )
    webhook_secret = (
        getattr(settings, 'STRIPE_WEBHOOK_SECRET', '')
        or os.getenv('STRIPE_WEBHOOK_SECRET', '')
    )

    if not sig_header:
        logger.warning('Stripe webhook called without Stripe-Signature header.')
        return HttpResponse('Missing signature header', status=400)

    if not webhook_secret:
        logger.error('STRIPE_WEBHOOK_SECRET is not configured.')
        return HttpResponse('Webhook secret not configured', status=500)

    try:
        event = stripe.Webhook.construct_event(
            payload=request.body,
            sig_header=sig_header,
            secret=webhook_secret,
        )
    except ValueError as exc:
        logger.warning('Invalid Stripe webhook payload: %s', exc)
        return HttpResponse('Invalid payload', status=400)
    except stripe.SignatureVerificationError as exc:
        logger.warning('Invalid Stripe webhook signature: %s', exc)
        return HttpResponse('Invalid signature', status=400)
    except stripe.StripeError as exc:
        logger.error('Unexpected error in Stripe webhook verification: %s', exc)
        return HttpResponse('Webhook verification failed', status=400)

    StripeService.process_webhook_event(event)
    return HttpResponse(status=200)


@require_POST
def stripe_checkout_view(request: HttpRequest, order_number: str) -> HttpResponse:
    order = _get_order_or_404(order_number)
    if not user_can_view_order(request, order):
        raise Http404('Замовлення не знайдено.')

    if not order.is_online_payment:
        messages.error(request, 'Онлайн-оплата недоступна для обраного способу оплати.')
        return redirect('orders:tracking', order_number=order.order_number)

    if order.payment_status == PaymentStatus.PAID:
        messages.info(request, 'Це замовлення вже оплачено.')
        return redirect('orders:tracking', order_number=order.order_number)

    if order.status != OrderStatus.PENDING:
        msg = (
            'Це замовлення було скасовано.'
            if order.status == OrderStatus.CANCELLED
            else 'Оплата онлайн недоступна у поточному статусі замовлення.'
        )
        messages.error(request, msg)
        return redirect('orders:tracking', order_number=order.order_number)

    try:
        session = StripeService.create_checkout_session(order, request=request)
        if session and getattr(session, 'url', None):
            return redirect(session.url)
    except (stripe.StripeError, ValueError) as exc:
        logger.error('Error creating Stripe checkout session: %s', exc)
        messages.error(request, 'Помилка ініціалізації онлайн-оплати.')

    return redirect('orders:tracking', order_number=order.order_number)
