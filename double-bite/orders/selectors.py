from django.db.models import Value
from django.db.models.functions import Replace

from .codes import normalize_order_code, strip_order_code_separators
from .models import Order


def find_order_by_code(
    raw_code: str,
    *,
    prefetch_items: bool = False,
    select_promotion: bool = False,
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
    return None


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
