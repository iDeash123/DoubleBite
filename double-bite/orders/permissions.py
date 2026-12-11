import secrets
from typing import Any

from accounts.models import Role
from config.validators import extract_phone_digits
from django.http import HttpRequest

from .middleware import get_guest_token, get_pre_login_guest_token
from .models import Order, OrderStatus, PaymentStatus


def is_staff_blocked(user: Any) -> bool:
    return bool(
        user is not None
        and user.is_authenticated
        and not user.is_superuser
        and getattr(user, 'role', None)
        in (
            Role.RESTAURANT_ADMIN,
            Role.COURIER,
        )
    )


def is_order_staff(user: Any) -> bool:
    return bool(
        user is not None
        and user.is_authenticated
        and (
            user.is_superuser
            or getattr(user, 'role', None) == Role.RESTAURANT_ADMIN
        )
    )


def can_view_order_list(user: Any) -> bool:
    return bool(
        user is not None
        and user.is_authenticated
        and (
            user.is_superuser
            or getattr(user, 'role', None) == Role.CUSTOMER
        )
    )


def matches_order_access_token(order: Order, raw_token: Any) -> bool:
    return bool(
        raw_token
        and getattr(order, 'access_token', None)
        and secrets.compare_digest(str(raw_token), str(order.access_token))
    )


def matches_order_phone_last4(order: Order, raw_phone_last4: str) -> bool:
    if len(raw_phone_last4) > 32:
        return False
    submitted_digits = extract_phone_digits(raw_phone_last4, max_len=20)
    if len(submitted_digits) != 4:
        return False
    order_digits = extract_phone_digits(order.customer_phone, max_len=20)
    if len(order_digits) < 4:
        return False
    return secrets.compare_digest(order_digits[-4:], submitted_digits)


def user_can_view_order(request: HttpRequest, order: Order) -> bool:
    user = request.user
    if user.is_authenticated and (
        user.is_superuser or getattr(user, 'role', None) == Role.RESTAURANT_ADMIN
    ):
        return True
    if user.is_authenticated and order.user_id == user.id:
        return True

    session = getattr(request, 'session', None)
    session_token = session.get(f'order_token_{order.pk}') if session is not None else None
    token = request.GET.get('t') or session_token
    if matches_order_access_token(order, token):
        return True

    if order.user_id is None and order.guest_token:
        guest_token = get_guest_token(request, create=False)
        if guest_token and secrets.compare_digest(str(order.guest_token), str(guest_token)):
            return True
        pre_token = get_pre_login_guest_token(request)
        if pre_token and secrets.compare_digest(str(order.guest_token), str(pre_token)):
            return True

    return False


def user_can_cancel_order(request: HttpRequest, order: Order) -> bool:
    if order.status not in (OrderStatus.PENDING, OrderStatus.PAID):
        return False
    return user_can_view_order(request, order)


def can_pay_order_online(order: Order) -> bool:
    return bool(
        order.is_online_payment
        and order.status == OrderStatus.PENDING
        and order.payment_status != PaymentStatus.PAID
    )
