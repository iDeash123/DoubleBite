import logging
import pickle
import re
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any
from urllib.parse import parse_qs, urlsplit

from config.constants import (
    DEFAULT_DELIVERY_FEE,
    DEFAULT_FREE_DELIVERY_THRESHOLD,
    DEFAULT_MIN_ORDER_AMOUNT,
)
from django.conf import settings
from django.core.cache import cache
from menu.models import Promotion, PromoType
from redis.exceptions import RedisError

logger = logging.getLogger('orders')

_STRICT_INT_RE = re.compile(r'-?[0-9]+')
_INT32_MAX = 2**31 - 1
_MANUAL_REFUND_NOTE = '[Потребує ручного повернення коштів через Stripe]'
_CENT = Decimal('0.01')
_CHAT_IDEMPOTENCY_WINDOW_SEC = 600
_CACHE_ERRORS = (
    RedisError,
    OSError,
    TimeoutError,
    ValueError,
    TypeError,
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
