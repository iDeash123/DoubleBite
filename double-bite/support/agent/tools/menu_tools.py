from decimal import Decimal, InvalidOperation
from typing import Any

from django.http import HttpRequest
from menu.models import Dish, UpsellGroup
from menu.selectors import (
    filter_dishes,
    get_active_promotions_for_agent,
    resolve_allergen_exclusion_filters,
    search_dishes_for_agent,
)
from orders.services import CartService

from support.memory import get_customer_memory, parse_customer_dietary_profile
from support.models import ChatSession
from support.services import get_faq_answers

from .common import (
    _INT32_MAX,
    _dish_contains_disliked_term,
    _parse_exclude_allergens,
    _parse_optional_bool,
    _parse_strict_int,
    _resolve_active_session,
)


def _handle_search_dishes(arguments: dict[str, Any]) -> dict[str, Any]:
    query = str(arguments.get('query') or '')
    category_slug = arguments.get('category_slug')
    if category_slug is not None and not isinstance(category_slug, str):
        category_slug = str(category_slug)

    raw_max_price = arguments.get('max_price')
    max_price: Decimal | None = None
    if raw_max_price not in (None, ''):
        if isinstance(raw_max_price, bool):
            return {'error': 'Некоректне значення max_price.'}
        try:
            dec = (
                raw_max_price
                if isinstance(raw_max_price, Decimal)
                else Decimal(str(raw_max_price))
            )
            if not dec.is_finite() or dec < Decimal('0.00'):
                return {'error': 'Некоректне значення max_price.'}
            max_price = dec
        except (InvalidOperation, ValueError, TypeError):
            return {'error': 'Некоректне значення max_price.'}

    is_vegetarian, err = _parse_optional_bool(arguments.get('is_vegetarian'), 'is_vegetarian')
    if err:
        return {'error': err}

    is_vegan, err = _parse_optional_bool(arguments.get('is_vegan'), 'is_vegan')
    if err:
        return {'error': err}

    is_spicy, err = _parse_optional_bool(arguments.get('is_spicy'), 'is_spicy')
    if err:
        return {'error': err}

    safe_for_pregnancy, err = _parse_optional_bool(
        arguments.get('safe_for_pregnancy'),
        'safe_for_pregnancy',
    )
    if err:
        return {'error': err}

    exclude_allergens, err = _parse_exclude_allergens(arguments.get('exclude_allergens'))
    if err:
        return {'error': err}

    raw_max_cal = arguments.get('max_calories')
    max_calories: int | None = None
    if raw_max_cal not in (None, ''):
        max_calories = _parse_strict_int(raw_max_cal, min_value=0, max_value=_INT32_MAX)
        if max_calories is None:
            return {'error': 'Некоректне значення max_calories.'}

    raw_limit = arguments.get('limit')
    limit = 10
    if raw_limit not in (None, ''):
        parsed_limit = _parse_strict_int(raw_limit, min_value=1, max_value=_INT32_MAX)
        if parsed_limit is None:
            return {'error': 'Некоректне значення limit.'}
        limit = min(parsed_limit, 20)

    dishes = search_dishes_for_agent(
        query=query,
        category_slug=category_slug,
        max_price=max_price,
        is_vegetarian=is_vegetarian,
        is_vegan=is_vegan,
        is_spicy=is_spicy,
        safe_for_pregnancy=safe_for_pregnancy,
        max_calories=max_calories,
        exclude_allergens=exclude_allergens,
        limit=limit,
    )
    return {
        'count': len(dishes),
        'dishes': dishes,
    }


def _get_upsell_candidates(
    request: HttpRequest | None,
    session: ChatSession | None,
    *,
    added_dish: Dish,
    limit: int = 2,
) -> list[dict[str, Any]]:
    if added_dish.upsell_group != UpsellGroup.MAIN:
        return []

    effective_session = _resolve_active_session(request, session)
    if effective_session is not None:
        db_offered = (
            ChatSession.objects.filter(pk=effective_session.pk)
            .values_list('upsell_offered_in_order_cycle', flat=True)
            .first()
        )
        already_offered = (
            bool(db_offered)
            if db_offered is not None
            else bool(effective_session.upsell_offered_in_order_cycle)
        )
        effective_session.upsell_offered_in_order_cycle = already_offered
        if session is not None and session is not effective_session:
            session.upsell_offered_in_order_cycle = already_offered
        if already_offered:
            return []

    cart_dish_ids: set[int] = {added_dish.id}
    cart_upsell_groups: set[str] = {added_dish.upsell_group}
    if request is not None:
        cart = CartService.get_cart(request)
        if cart is not None:
            for cart_item in cart.items.select_related('dish').all():
                if cart_item.dish_id:
                    cart_dish_ids.add(cart_item.dish_id)
                if cart_item.dish is not None:
                    cart_upsell_groups.add(cart_item.dish.upsell_group)

    preferred_groups = [
        group
        for group in (
            UpsellGroup.DRINK,
            UpsellGroup.SALAD_STARTER,
            UpsellGroup.DESSERT,
        )
        if group not in cart_upsell_groups
    ]
    if not preferred_groups:
        return []

    memory = get_customer_memory(session=effective_session, request=request)
    profile = parse_customer_dietary_profile(memory)
    qs = filter_dishes(
        exclude_allergens=list(profile.exclude_allergens) or None,
        safe_for_pregnancy=True if profile.safe_for_pregnancy else None,
        is_vegan=True if profile.is_vegan else None,
        is_vegetarian=True if profile.is_vegetarian else None,
        is_spicy=False if profile.exclude_spicy else None,
        only_available=True,
    ).filter(upsell_group__in=preferred_groups).exclude(id__in=cart_dish_ids)
    if profile.exclude_raw_fish:
        qs = qs.filter(contains_raw_fish=False)

    _excluded_codes, allergen_text_terms = resolve_allergen_exclusion_filters(
        profile.exclude_allergens
    )
    candidates_by_group: dict[str, list[Dish]] = {g: [] for g in preferred_groups}
    for dish in qs.order_by('price', 'id'):
        if _dish_contains_disliked_term(dish, profile.disliked_ingredients):
            continue
        if allergen_text_terms:
            allergen_haystack = ' '.join(
                filter(
                    None,
                    (
                        dish.title.casefold(),
                        dish.ingredients.casefold(),
                        dish.description.casefold(),
                        dish.allergens.casefold(),
                    ),
                )
            )
            if any(
                term in allergen_haystack and f'без {term}' not in allergen_haystack
                for term in allergen_text_terms
            ):
                continue
        if dish.upsell_group in candidates_by_group:
            candidates_by_group[dish.upsell_group].append(dish)

    picked: list[Dish] = []
    for group in preferred_groups:
        if candidates_by_group[group] and len(picked) < limit:
            picked.append(candidates_by_group[group][0])
    if len(picked) < limit:
        picked_ids = {d.id for d in picked}
        for group in preferred_groups:
            for dish in candidates_by_group[group]:
                if dish.id not in picked_ids and len(picked) < limit:
                    picked.append(dish)
                    picked_ids.add(dish.id)

    if effective_session is not None and picked:
        updated = ChatSession.objects.filter(
            pk=effective_session.pk,
            upsell_offered_in_order_cycle=False,
        ).update(upsell_offered_in_order_cycle=True)
        effective_session.upsell_offered_in_order_cycle = True
        if session is not None and session is not effective_session:
            session.upsell_offered_in_order_cycle = True
        if updated == 0:
            return []

    return [
        {
            'dish_id': dish.id,
            'title': dish.title,
            'price': float(dish.price),
            'upsell_group': dish.upsell_group,
        }
        for dish in picked[:limit]
    ]


def _handle_get_active_promotions(
    arguments: dict[str, Any],
    request: HttpRequest | None,
) -> dict[str, Any]:
    raw_cart_total = arguments.get('cart_total')
    cart_total: Decimal | None = None
    cart_dish_ids: set[int] | None = None
    cart_category_ids: set[int] | None = None
    if raw_cart_total not in (None, ''):
        if isinstance(raw_cart_total, bool):
            return {'error': 'Некоректне значення cart_total.'}
        try:
            dec = (
                raw_cart_total
                if isinstance(raw_cart_total, Decimal)
                else Decimal(str(raw_cart_total))
            )
            if not dec.is_finite() or dec < Decimal('0.00'):
                return {'error': 'Некоректне значення cart_total.'}
            cart_total = dec
        except (InvalidOperation, ValueError, TypeError):
            return {'error': 'Некоректне значення cart_total.'}
    elif request is not None:
        cart = CartService.get_cart(request)
        if cart is not None:
            available_items = [
                item
                for item in cart.items.select_related('dish', 'dish__category').all()
                if item.is_available
            ]
            cart_total = sum(
                (item.total_price for item in available_items),
                Decimal('0.00'),
            )
            cart_dish_ids = {item.dish_id for item in available_items}
            cart_category_ids = {
                item.dish.category_id for item in available_items if item.dish_id
            }
        else:
            cart_total = Decimal('0.00')
            cart_dish_ids = set()
            cart_category_ids = set()
    else:
        cart_total = Decimal('0.00')

    promotions = get_active_promotions_for_agent(
        cart_total=cart_total,
        cart_dish_ids=cart_dish_ids,
        cart_category_ids=cart_category_ids,
    )
    return {
        'count': len(promotions),
        'promotions': promotions,
    }


def _handle_get_faq_answer(arguments: dict[str, Any]) -> dict[str, Any]:
    query = str(arguments.get('query') or '')
    answers = get_faq_answers(query, limit=5)
    if not answers:
        return {
            'count': 0,
            'faqs': [],
            'message': 'За вашим запитом інформації в базі знань не знайдено.',
        }
    return {
        'count': len(answers),
        'faqs': answers,
    }
