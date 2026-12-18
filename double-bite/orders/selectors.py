import datetime
from collections.abc import Sequence
from typing import Any

from django.db.models import QuerySet, Value
from django.db.models.functions import Replace
from django.http import HttpRequest
from django.utils import timezone

from .codes import normalize_order_code, strip_order_code_separators
from .middleware import get_guest_token
from .models import Order, OrderStatus, PaymentMethod
from .permissions import (
    matches_order_access_token,
    matches_order_phone_last4,
    user_can_view_order,
)

_INT32_MAX = 2**31 - 1

ACTIVE_TRACKING_ORDER_STATUSES: tuple[str, ...] = (
    OrderStatus.PENDING,
    OrderStatus.PAID,
    OrderStatus.PREPARING,
    OrderStatus.ON_WAY,
)


def get_active_order_for_user(user: Any) -> Order | None:
    if (
        user is None
        or not getattr(user, 'is_authenticated', False)
        or getattr(user, 'pk', None) is None
    ):
        return None
    return (
        Order.objects.filter(
            user=user,
            status__in=ACTIVE_TRACKING_ORDER_STATUSES,
        )
        .exclude(order_number='')
        .only('id', 'order_number', 'status', 'created_at')
        .order_by('-created_at', '-id')
        .first()
    )


def find_order_by_code(
    raw_code: str,
    *,
    prefetch_items: bool = False,
    select_promotion: bool = False,
    allow_numeric_pk: bool = False,
) -> Order | None:
    cleaned = str(raw_code or '').strip()
    if not cleaned or len(cleaned) > 64:
        return None
    qs = Order.objects.all()
    if select_promotion:
        qs = qs.select_related('applied_promotion', 'user')
    if prefetch_items:
        qs = qs.prefetch_related('items')

    normalized = normalize_order_code(cleaned)
    if normalized:
        order = qs.filter(order_number__iexact=normalized).first()
        if order is not None:
            return order

    stripped = cleaned.lstrip('#№').strip()
    if stripped and stripped.upper() != normalized:
        order = qs.filter(order_number__iexact=stripped).first()
        if order is not None:
            return order

    compact = strip_order_code_separators(cleaned)
    if compact:
        order = (
            qs.annotate(
                _compact_order_number=Replace('order_number', Value('-'), Value(''))
            )
            .filter(_compact_order_number__iexact=compact)
            .first()
        )
        if order is not None:
            return order

    if allow_numeric_pk and stripped.isascii() and stripped.isdigit():
        parsed_pk = int(stripped)
        if 1 <= parsed_pk <= _INT32_MAX:
            return qs.filter(pk=parsed_pk).first()

    return None


def get_order_by_code(
    order_number: str,
    *,
    prefetch_items: bool = False,
) -> Order | None:
    qs = Order.objects.prefetch_related('items') if prefetch_items else Order.objects.all()
    order = qs.filter(order_number=order_number).first()
    if order is not None:
        return order
    return find_order_by_code(order_number, prefetch_items=prefetch_items)


def get_order_for_receipt(order_number: str) -> Order | None:
    qs = Order.objects.select_related('applied_promotion', 'user').prefetch_related('items')
    order = qs.filter(order_number=order_number).first()
    if order is not None:
        return order
    return find_order_by_code(
        order_number,
        prefetch_items=True,
        select_promotion=True,
    )


def find_recent_pending_order(request: HttpRequest) -> Order | None:
    cutoff = timezone.now() - datetime.timedelta(minutes=30)

    if request.user.is_authenticated:
        return (
            Order.objects.filter(
                user=request.user,
                created_at__gte=cutoff,
                status__in=(OrderStatus.PENDING, OrderStatus.PAID),
            )
            .order_by('-created_at')
            .first()
        )

    guest_token = get_guest_token(request, create=False)
    if guest_token:
        return (
            Order.objects.filter(
                guest_token=guest_token,
                user__isnull=True,
                created_at__gte=cutoff,
                status__in=(OrderStatus.PENDING, OrderStatus.PAID),
            )
            .order_by('-created_at')
            .first()
        )

    return None


def get_customer_orders(user: Any) -> QuerySet[Order]:
    return (
        Order.objects.filter(user=user)
        .prefetch_related('items')
        .order_by('-created_at')
    )


def get_user_saved_addresses(user: Any) -> list[Any]:
    if user is None or not user.is_authenticated:
        return []
    return list(user.addresses.all())


def build_checkout_initial_data(
    user: Any,
    saved_addresses: Sequence[Any],
) -> dict[str, Any]:
    initial_data: dict[str, Any] = {'payment_method': PaymentMethod.ONLINE}
    if user is not None and user.is_authenticated:
        full_name = f'{user.first_name} {user.last_name}'.strip()
        initial_data['customer_name'] = full_name or user.email.split('@')[0]
        if getattr(user, 'email', None):
            initial_data['customer_email'] = user.email
        if getattr(user, 'phone', None):
            initial_data['customer_phone'] = user.phone
        default_address = next((addr for addr in saved_addresses if addr.is_default), None)
        if default_address:
            initial_data['delivery_address'] = default_address.format_full_address()
    return initial_data


def resolve_order_lookup(
    request: HttpRequest,
    raw_query: str,
    raw_phone_last4: str,
) -> tuple[Order | None, bool]:
    if not raw_query:
        return None, False
    order = find_order_by_code(raw_query)
    if order is None:
        return None, False
    if user_can_view_order(request, order):
        should_store = matches_order_access_token(order, request.GET.get('t'))
        return order, should_store
    if matches_order_phone_last4(order, raw_phone_last4):
        return order, True
    return None, False
