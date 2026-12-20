import logging
import re
from collections.abc import Sequence
from decimal import Decimal, InvalidOperation
from typing import Any

from django.core.exceptions import SynchronousOnlyOperation
from django.db import DatabaseError, connection
from django.db.models import Case, IntegerField, Q, QuerySet, TextField, Value, When
from django.db.models.functions import Cast

from menu.models import Category, Dish, Promotion

from .allergens import (
    _build_allergens_text_q,
    _sqlite_text_variants,
    extract_query_safety_constraints,
    resolve_allergen_exclusion_filters,
)
from .promotions import get_active_promotions

logger = logging.getLogger('menu')

SORT_OPTIONS: dict[str, list[str]] = {
    'default': ['category__display_order', 'title'],
    'price_asc': ['price', 'title'],
    'price_desc': ['-price', 'title'],
    'name_asc': ['title'],
    'name_desc': ['-title'],
    'calories_asc': ['calories', 'title'],
    'calories_desc': ['-calories', 'title'],
}


def get_active_categories() -> QuerySet[Category]:
    return Category.objects.filter(is_active=True).order_by('display_order', 'name')


def get_active_category_by_slug(slug: str) -> Category | None:
    cleaned = str(slug or '').strip()
    if not cleaned:
        return None
    return Category.objects.filter(slug=cleaned, is_active=True).first()


def get_available_dishes() -> QuerySet[Dish]:
    return (
        Dish.objects.filter(is_available=True, category__is_active=True)
        .select_related('category')
        .prefetch_related('options')
        .order_by('category__display_order', 'title')
    )


def get_dish_by_slug(category_slug: str, dish_slug: str) -> Dish | None:
    try:
        return (
            Dish.objects.select_related('category')
            .prefetch_related('options')
            .get(category__slug=category_slug, slug=dish_slug)
        )
    except Dish.DoesNotExist:
        return None


def get_available_dish_by_slug(
    dish_slug: str,
    category_slug: str | None = None,
) -> Dish | None:
    try:
        qs = (
            Dish.objects.filter(is_available=True, category__is_active=True)
            .select_related('category')
            .prefetch_related('options')
        )
        if category_slug:
            qs = qs.filter(category__slug=category_slug)
        return qs.get(slug=dish_slug)
    except Dish.DoesNotExist:
        return None


def get_dish_by_id(dish_id: int) -> Dish | None:
    try:
        return (
            Dish.objects.select_related('category')
            .prefetch_related('options')
            .get(pk=dish_id)
        )
    except Dish.DoesNotExist:
        return None


def _parse_decimal_bound(value: Decimal | float | int | str) -> Decimal | None:
    if isinstance(value, bool):
        return None
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not dec.is_finite():
        return None
    return dec


def _parse_int_bound(value: int | str) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None
        try:
            return int(cleaned)
        except ValueError:
            return None
    return None


def filter_dishes(
    *,
    category_slug: str | None = None,
    query: str | None = None,
    max_price: Decimal | float | int | None = None,
    is_vegetarian: bool | None = None,
    is_vegan: bool | None = None,
    is_spicy: bool | None = None,
    safe_for_pregnancy: bool | None = None,
    max_calories: int | None = None,
    exclude_allergens: Sequence[str] | None = None,
    only_available: bool = True,
    only_promoted: bool = False,
    active_promotions: Sequence[Promotion] | None = None,
    ordering: str | None = None,
    prefetch_options: bool = False,
) -> QuerySet[Dish]:
    queryset = Dish.objects.select_related('category')
    if prefetch_options:
        queryset = queryset.prefetch_related('options')

    if only_available:
        queryset = queryset.filter(is_available=True, category__is_active=True)

    if category_slug:
        cleaned_slug = str(category_slug).strip()
        if cleaned_slug:
            queryset = queryset.filter(category__slug=cleaned_slug)

    if only_promoted:
        promos = list(active_promotions) if active_promotions is not None else get_active_promotions()
        if not promos:
            return queryset.none()
        has_global_promo = False
        promo_dish_ids: set[int] = set()
        promo_cat_ids: set[int] = set()
        for promo in promos:
            raw_dishes = list(promo.applicable_dishes.all())
            raw_cats = list(promo.applicable_categories.all())
            if not raw_dishes and not raw_cats:
                has_global_promo = True
                break
            promo_dish_ids.update(d.id for d in raw_dishes)
            promo_cat_ids.update(c.id for c in raw_cats if c.is_active)
        if not has_global_promo:
            if not promo_dish_ids and not promo_cat_ids:
                return queryset.none()
            promo_q = Q()
            if promo_dish_ids:
                promo_q |= Q(id__in=promo_dish_ids)
            if promo_cat_ids:
                promo_q |= Q(category_id__in=promo_cat_ids)
            queryset = queryset.filter(promo_q).distinct()

    if query:
        cleaned_query = str(query).strip()
        if cleaned_query:
            if connection.vendor == 'sqlite' and not cleaned_query.isascii():
                q_filter = Q()
                for v in _sqlite_text_variants(cleaned_query):
                    q_filter |= (
                        Q(title__icontains=v)
                        | Q(description__icontains=v)
                        | Q(ingredients__icontains=v)
                        | Q(allergens__icontains=v)
                        | Q(category__name__icontains=v)
                    )
                queryset = queryset.filter(q_filter)
            else:
                queryset = queryset.filter(
                    Q(title__icontains=cleaned_query)
                    | Q(description__icontains=cleaned_query)
                    | Q(ingredients__icontains=cleaned_query)
                    | Q(allergens__icontains=cleaned_query)
                    | Q(category__name__icontains=cleaned_query)
                )

    if max_price is not None:
        price_dec = _parse_decimal_bound(max_price)
        if price_dec is None:
            return queryset.none()
        queryset = queryset.filter(price__lte=price_dec)

    if is_vegetarian is not None:
        queryset = queryset.filter(is_vegetarian=bool(is_vegetarian))

    if is_vegan is not None:
        queryset = queryset.filter(is_vegan=bool(is_vegan))

    if is_spicy is not None:
        queryset = queryset.filter(is_spicy=bool(is_spicy))

    if safe_for_pregnancy is True:
        queryset = queryset.filter(safe_for_pregnancy=True, contains_raw_fish=False)
    elif safe_for_pregnancy is False:
        queryset = queryset.filter(Q(safe_for_pregnancy=False) | Q(contains_raw_fish=True))

    if max_calories is not None:
        calories_int = _parse_int_bound(max_calories)
        if calories_int is None:
            return queryset.none()
        queryset = queryset.filter(calories__lte=calories_int)

    if exclude_allergens:
        excluded_codes, excluded_text_terms = resolve_allergen_exclusion_filters(
            exclude_allergens
        )
        if excluded_codes:
            if connection.vendor == 'postgresql':
                code_q = Q()
                for code in sorted(excluded_codes):
                    code_q |= Q(allergen_codes__contains=[code])
                queryset = queryset.exclude(code_q)
            else:
                queryset = queryset.alias(
                    _allergen_codes_text=Cast('allergen_codes', TextField())
                )
                code_q = Q()
                for code in sorted(excluded_codes):
                    code_q |= Q(_allergen_codes_text__icontains=f'"{code}"')
                queryset = queryset.exclude(code_q)
        if excluded_text_terms:
            text_q = Q()
            for term in sorted(excluded_text_terms):
                text_q |= _build_allergens_text_q(term)
            queryset = queryset.exclude(text_q)

    order_fields = SORT_OPTIONS.get(ordering or '', SORT_OPTIONS['default'])
    return queryset.order_by(*order_fields)


_UK_TITLE_LOWER_WORDS = frozenset({
    'з',
    'із',
    'зі',
    'в',
    'у',
    'та',
    'і',
    'й',
    'на',
    'до',
    'від',
    'для',
    'під',
    'по',
    'про',
    'без',
    'шт',
})
_SUGGEST_WORD_RE = re.compile(r"[A-Za-zА-Яа-яІіЇїЄєҐґ'ʼ’-]+")


def _sqlite_suggest_variants(cleaned: str) -> list[str]:
    variants = set(_sqlite_text_variants(cleaned))
    variants.add(cleaned.title())

    def _cap_word(match: re.Match[str]) -> str:
        word = match.group(0)
        lowered = word.lower()
        if lowered in _UK_TITLE_LOWER_WORDS:
            return lowered
        return word[0].upper() + word[1:].lower()

    variants.add(_SUGGEST_WORD_RE.sub(_cap_word, cleaned))
    return sorted(variants)


def suggest_dishes(query: str, *, limit: int = 6) -> list[Dish]:
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        return []
    cleaned = str(query or '').replace('\x00', '').strip()[:100].strip()
    if len(cleaned) < 2:
        return []

    if connection.vendor == 'sqlite' and not cleaned.isascii():
        variants = _sqlite_suggest_variants(cleaned)
    else:
        variants = [cleaned]

    title_prefix_q = Q()
    title_contains_q = Q()
    secondary_q = Q()
    for variant in variants:
        title_prefix_q |= Q(title__istartswith=variant)
        title_contains_q |= Q(title__icontains=variant)
        secondary_q |= (
            Q(category__name__icontains=variant)
            | Q(ingredients__icontains=variant)
            | Q(description__icontains=variant)
        )

    queryset = (
        Dish.objects.filter(is_available=True, category__is_active=True)
        .select_related('category')
        .defer('embedding')
        .filter(title_contains_q | secondary_q)
        .alias(
            _suggest_priority=Case(
                When(title_prefix_q, then=Value(0)),
                When(title_contains_q, then=Value(1)),
                default=Value(2),
                output_field=IntegerField(),
            )
        )
        .order_by('_suggest_priority', 'title', 'id')
    )
    return list(queryset[:limit])


def serialize_dish_for_agent(dish: Dish) -> dict[str, Any]:
    options = [
        {
            'id': opt.id,
            'name': opt.name,
            'price_delta': float(opt.price_delta),
        }
        for opt in dish.options.all()
    ]
    return {
        'id': dish.id,
        'title': dish.title,
        'category': dish.category.name,
        'price': float(dish.price),
        'weight_grams': dish.weight_grams,
        'calories': dish.calories,
        'proteins_grams': dish.proteins_grams,
        'fats_grams': dish.fats_grams,
        'carbs_grams': dish.carbs_grams,
        'ingredients': dish.ingredients,
        'allergens': dish.allergens,
        'allergen_codes': list(dish.allergen_codes or []),
        'is_vegetarian': dish.is_vegetarian,
        'is_vegan': dish.is_vegan,
        'is_spicy': dish.is_spicy,
        'contains_raw_fish': dish.contains_raw_fish,
        'safe_for_pregnancy': dish.safe_for_pregnancy,
        'options': options,
    }


def search_dishes_for_agent(
    *,
    query: str = '',
    category_slug: str | None = None,
    max_price: Decimal | float | int | None = None,
    is_vegetarian: bool | None = None,
    is_vegan: bool | None = None,
    is_spicy: bool | None = None,
    safe_for_pregnancy: bool | None = None,
    max_calories: int | None = None,
    exclude_allergens: Sequence[str] | None = None,
    limit: int = 10,
) -> list[dict[str, Any]]:
    if limit <= 0:
        return []

    parsed = extract_query_safety_constraints(query)
    effective_query = parsed.cleaned_query
    effective_safe_for_pregnancy = (
        True
        if (safe_for_pregnancy is True or parsed.safe_for_pregnancy is True)
        else None
    )
    merged_exclude_allergens: list[str] = list(exclude_allergens or [])
    for code in parsed.exclude_allergens:
        if code not in merged_exclude_allergens:
            merged_exclude_allergens.append(code)

    base_qs = filter_dishes(
        category_slug=category_slug,
        query=None,
        max_price=max_price,
        is_vegetarian=is_vegetarian,
        is_vegan=is_vegan,
        is_spicy=is_spicy,
        safe_for_pregnancy=effective_safe_for_pregnancy,
        max_calories=max_calories,
        exclude_allergens=merged_exclude_allergens or None,
        only_available=True,
        prefetch_options=True,
    )
    if parsed.exclude_raw_fish:
        base_qs = base_qs.filter(contains_raw_fish=False)

    if not effective_query:
        if not category_slug:
            candidates = list(base_qs.order_by('category__display_order', 'category_id', 'id'))
            buckets: dict[int, list[Dish]] = {}
            for dish_obj in candidates:
                buckets.setdefault(dish_obj.category_id, []).append(dish_obj)
            dishes: list[Dish] = []
            round_idx = 0
            while len(dishes) < limit:
                added_in_round = False
                for bucket in buckets.values():
                    if round_idx < len(bucket):
                        dishes.append(bucket[round_idx])
                        added_in_round = True
                        if len(dishes) >= limit:
                            break
                if not added_in_round:
                    break
                round_idx += 1
        else:
            dishes = list(base_qs.order_by('id')[:limit])
    else:
        direct_title_matches = list(
            base_qs.filter(title__icontains=effective_query).order_by('id')[: max(limit, 4)]
        )
        if 1 <= len(direct_title_matches) <= 3:
            dishes = direct_title_matches
        else:
            try:
                from support.vector_search import search_dishes_hybrid

                dishes = search_dishes_hybrid(
                    query=effective_query,
                    base_qs=base_qs,
                    limit=limit,
                )
            except (
                ImportError,
                DatabaseError,
                SynchronousOnlyOperation,
                ValueError,
                TypeError,
                RuntimeError,
                OSError,
            ) as exc:
                logger.warning('Hybrid dish search failed for query %r: %s', query, exc)
                fallback_qs = filter_dishes(
                    category_slug=category_slug,
                    query=effective_query,
                    max_price=max_price,
                    is_vegetarian=is_vegetarian,
                    is_vegan=is_vegan,
                    is_spicy=is_spicy,
                    safe_for_pregnancy=effective_safe_for_pregnancy,
                    max_calories=max_calories,
                    exclude_allergens=merged_exclude_allergens or None,
                    only_available=True,
                    prefetch_options=True,
                )
                if parsed.exclude_raw_fish:
                    fallback_qs = fallback_qs.filter(contains_raw_fish=False)
                dishes = list(fallback_qs.order_by('id')[:limit])

    return [serialize_dish_for_agent(dish) for dish in dishes[:limit]]
