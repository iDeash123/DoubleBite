from collections.abc import Collection, Sequence
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from django.db.models import Prefetch, Q
from django.utils import timezone

from menu.models import Category, Dish, Promotion, PromoType

_CENT = Decimal('0.01')
PROMOTIONS_CATEGORY_SLUG = 'promotions'


def _parse_decimal_value(value: Decimal | float | int | str) -> Decimal | None:
    if isinstance(value, bool):
        return None
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not dec.is_finite():
        return None
    return dec


def _format_decimal_compact(value: Decimal) -> str:
    quantized = value.quantize(_CENT, rounding=ROUND_HALF_UP)
    text = f'{quantized:.2f}'
    if text.endswith('.00'):
        return text[:-3]
    if text.endswith('0'):
        return text[:-1]
    return text


def format_promotion_badge(promo: Promotion) -> str:
    val = promo.discount_value if promo.discount_value is not None else Decimal('0.00')
    if promo.promo_type == PromoType.PERCENT:
        return f'-{_format_decimal_compact(val)}%'
    if promo.promo_type == PromoType.FIXED_AMOUNT:
        return f'-{_format_decimal_compact(val)} ₴'
    if val > Decimal('0.00'):
        return f'-{_format_decimal_compact(val)} ₴'
    return 'Спецпропозиція'


def serialize_catalog_promotions(promotions: Sequence[Promotion]) -> list[dict[str, Any]]:
    cards: list[dict[str, Any]] = []
    for promo in promotions:
        cats_objs = [c for c in promo.applicable_categories.all() if c.is_active]
        avail_dishes = [
            d
            for d in promo.applicable_dishes.all()
            if d.is_available and d.category.is_active
        ]
        cats = [c.name for c in cats_objs]
        if not cats and not avail_dishes:
            scope_label = 'На все меню'
        else:
            parts: list[str] = []
            if cats:
                parts.append(', '.join(cats[:3]))
            if avail_dishes:
                parts.append(f'Обрані страви ({len(avail_dishes)})')
            scope_label = ' · '.join(parts)

        if len(cats_objs) == 1 and not avail_dishes:
            cta_url = f'/menu/{cats_objs[0].slug}/'
            cta_label = f'Перейти до «{cats_objs[0].name}»'
        elif len(avail_dishes) == 1 and not cats_objs:
            cta_url = avail_dishes[0].get_absolute_url()
            cta_label = 'Перейти до страви'
        else:
            cta_url = f'/menu/{PROMOTIONS_CATEGORY_SLUG}/'
            cta_label = 'Дивитися акційні страви'

        cards.append({
            'id': promo.id,
            'title': promo.title,
            'description': (promo.description or '').strip(),
            'badge': format_promotion_badge(promo),
            'min_order_amount': promo.min_order_amount,
            'min_order_label': (
                f'Від {_format_decimal_compact(promo.min_order_amount)} грн'
                if promo.min_order_amount and promo.min_order_amount > Decimal('0.00')
                else ''
            ),
            'scope_label': scope_label,
            'ends_at': promo.ends_at,
            'cta_url': cta_url,
            'cta_label': cta_label,
        })
    return cards


def get_active_promotions(*, now: datetime | None = None) -> list[Promotion]:
    current_time = timezone.now() if now is None else now
    if timezone.is_naive(current_time):
        current_time = timezone.make_aware(current_time, UTC)
    else:
        current_time = current_time.astimezone(UTC)

    promotions = (
        Promotion.objects.filter(is_active=True)
        .filter(Q(starts_at__isnull=True) | Q(starts_at__lte=current_time))
        .filter(Q(ends_at__isnull=True) | Q(ends_at__gt=current_time))
        .prefetch_related(
            Prefetch(
                'applicable_categories',
                queryset=Category.objects.order_by('display_order', 'id'),
            ),
            Prefetch(
                'applicable_dishes',
                queryset=Dish.objects.select_related('category').defer('embedding').order_by('id'),
            ),
        )
        .order_by('id')
    )
    active_list: list[Promotion] = []
    for promo in promotions:
        raw_cats = list(promo.applicable_categories.all())
        raw_dishes = list(promo.applicable_dishes.all())
        if raw_cats or raw_dishes:
            has_active_cat = any(cat.is_active for cat in raw_cats)
            has_avail_dish = any(
                dish.is_available and dish.category.is_active for dish in raw_dishes
            )
            if not (has_active_cat or has_avail_dish):
                continue
        active_list.append(promo)
    return active_list


def calculate_promotion_discount(
    promotion: Promotion,
    subtotal: Decimal,
) -> Decimal:
    normalized_subtotal = _parse_decimal_value(subtotal)
    if normalized_subtotal is None:
        return Decimal('0.00')
    quantized_subtotal = normalized_subtotal.quantize(_CENT, rounding=ROUND_HALF_UP)
    if quantized_subtotal <= Decimal('0.00'):
        return Decimal('0.00')

    min_order = promotion.min_order_amount.quantize(_CENT, rounding=ROUND_HALF_UP)
    if quantized_subtotal < min_order:
        return Decimal('0.00')

    if promotion.promo_type == PromoType.PERCENT:
        raw = (
            quantized_subtotal * promotion.discount_value / Decimal('100')
        ).quantize(_CENT, rounding=ROUND_HALF_UP)
        return min(quantized_subtotal, max(Decimal('0.00'), raw))

    if promotion.promo_type == PromoType.FIXED_AMOUNT:
        raw = promotion.discount_value.quantize(_CENT, rounding=ROUND_HALF_UP)
        return min(quantized_subtotal, max(Decimal('0.00'), raw))

    return Decimal('0.00')


def _is_promotion_scope_eligible(
    promo: Promotion,
    cart_dish_ids: set[int],
    cart_category_ids: set[int],
) -> bool:
    raw_cats = list(promo.applicable_categories.all())
    raw_dishes = list(promo.applicable_dishes.all())
    if not raw_cats and not raw_dishes:
        return True
    active_cat_ids = {cat.id for cat in raw_cats if cat.is_active}
    avail_dish_ids = {
        dish.id
        for dish in raw_dishes
        if dish.is_available and dish.category.is_active
    }
    return bool(
        avail_dish_ids.intersection(cart_dish_ids)
        or active_cat_ids.intersection(cart_category_ids)
    )


def get_active_promotions_for_agent(
    *,
    cart_total: Decimal | float | int | str | None = None,
    cart_dish_ids: Collection[int] | None = None,
    cart_category_ids: Collection[int] | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    resolved_total = Decimal('0.00')
    if cart_total is not None:
        parsed_total = _parse_decimal_value(cart_total)
        if parsed_total is not None and parsed_total > Decimal('0.00'):
            resolved_total = parsed_total

    has_cart_scope = cart_dish_ids is not None or cart_category_ids is not None
    dish_id_set = set(cart_dish_ids or ())
    category_id_set = set(cart_category_ids or ())

    active_promotions = get_active_promotions(now=now)
    results: list[dict[str, Any]] = []
    for promo in active_promotions:
        amount_ok = resolved_total >= promo.min_order_amount
        scope_ok = (
            _is_promotion_scope_eligible(promo, dish_id_set, category_id_set)
            if has_cart_scope
            else True
        )
        results.append({
            'id': promo.id,
            'title': promo.title,
            'description': promo.description,
            'promo_type': promo.promo_type,
            'discount_value': float(promo.discount_value),
            'min_order_amount': float(promo.min_order_amount),
            'eligible_now': amount_ok and scope_ok,
        })
    return results
