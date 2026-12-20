import json
import logging
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from config.constants import (
    DEFAULT_DELIVERY_FEE,
    DEFAULT_FREE_DELIVERY_THRESHOLD,
    DEFAULT_MIN_ORDER_AMOUNT,
    DEFAULT_RESTAURANT_ADDRESS,
    DEFAULT_RESTAURANT_HOTLINE,
    DEFAULT_SUPPORT_WORK_END_HOUR,
    DEFAULT_SUPPORT_WORK_START_HOUR,
    calculate_free_delivery_progress,
)
from django.conf import settings
from django.core.exceptions import SynchronousOnlyOperation
from django.db import DatabaseError
from django.utils import timezone

from menu.models import Category, Dish
from menu.templatetags.menu_extras import format_price

from .promotions import get_active_promotions, serialize_catalog_promotions
from .showcase_data import DEFAULT_COLLECTIONS_DATA, DEFAULT_HERO_DISHES

logger = logging.getLogger('menu')

HOME_AI_PROMPTS: tuple[str, ...] = (
    'Підбери вечерю на двох до 800 ₴',
    'Що є вегетаріанського або без глютену?',
    'Порадь сет ролів або піцу на компанію',
    'Які зараз діють акції та знижки?',
)

_DELIVERY_DISTRICTS_TEMPLATE: tuple[dict[str, str], ...] = (
    {
        'name': 'Печерський',
        'eta': '20–25 хв',
        'zone_label': 'Пріоритетна зона',
        'areas': 'Липки, Арсенальна, Кловська, Палац Україна',
    },
    {
        'name': 'Шевченківський',
        'eta': '25–30 хв',
        'zone_label': 'Центральна зона',
        'areas': 'Центр, Золоті Ворота, Лукʼянівка, КПІ',
    },
    {
        'name': 'Подільський',
        'eta': '25–30 хв',
        'zone_label': 'Центральна зона',
        'areas': 'Контрактова площа, Поштова, Воздвиженка, Виноградар',
    },
    {
        'name': 'Оболонський',
        'eta': '35–40 хв',
        'zone_label': 'Північна зона',
        'areas': 'Оболонська набережна, Героїв Дніпра, Мінська',
    },
    {
        'name': 'Голосіївський',
        'eta': '35–45 хв',
        'zone_label': 'Південна зона',
        'areas': 'Деміївка, Голосіївський парк, ВДНГ, Теремки',
    },
    {
        'name': 'Лівий берег',
        'eta': '40–50 хв',
        'zone_label': 'Східна зона',
        'areas': 'Дніпровський та Дарницький райони, Позняки, Осокорки',
    },
)


def _get_kitchen_working_hours() -> tuple[int, int]:
    start_raw = getattr(settings, 'SUPPORT_WORK_START_HOUR', DEFAULT_SUPPORT_WORK_START_HOUR)
    end_raw = getattr(settings, 'SUPPORT_WORK_END_HOUR', DEFAULT_SUPPORT_WORK_END_HOUR)
    if isinstance(start_raw, bool) or isinstance(end_raw, bool):
        return DEFAULT_SUPPORT_WORK_START_HOUR, DEFAULT_SUPPORT_WORK_END_HOUR
    try:
        start_hour = int(start_raw)
        end_hour = int(end_raw)
    except (TypeError, ValueError):
        return DEFAULT_SUPPORT_WORK_START_HOUR, DEFAULT_SUPPORT_WORK_END_HOUR
    if not (0 <= start_hour < end_hour <= 24):
        return DEFAULT_SUPPORT_WORK_START_HOUR, DEFAULT_SUPPORT_WORK_END_HOUR
    return start_hour, end_hour


def get_kitchen_status() -> dict[str, Any]:
    start_hour, end_hour = _get_kitchen_working_hours()
    kyiv_now = timezone.localtime(timezone=ZoneInfo('Europe/Kyiv'))
    is_open = start_hour <= kyiv_now.hour < end_hour
    return {
        'is_open': is_open,
        'start_hour': start_hour,
        'end_hour': end_hour,
        'working_hours_label': f'{start_hour:02d}:00 — {end_hour:02d}:00',
        'open_hour_label': f'{start_hour:02d}:00',
    }


def _match_hero_dishes(hero_dishes: list[dict[str, Any]], db_dishes: list[Dish]) -> None:
    for hero in hero_dishes:
        matched = None
        hero_title_lower = hero['title'].lower()
        for dish in db_dishes:
            dish_title_lower = dish.title.lower()
            if hero_title_lower in dish_title_lower or dish_title_lower in hero_title_lower:
                matched = dish
                break
        if not matched:
            keywords = [k for k in hero_title_lower.split() if len(k) > 4]
            for dish in db_dishes:
                dish_title_lower = dish.title.lower()
                if any(k in dish_title_lower for k in keywords):
                    matched = dish
                    break
        if matched:
            hero['id'] = matched.id
            hero['slug'] = matched.slug
            hero['price'] = str(int(matched.price) if matched.price % 1 == 0 else matched.price)
            if matched.image and matched.image.url:
                hero['image'] = matched.image.url
            if matched.weight_grams:
                hero['weight_grams'] = matched.weight_grams
            if matched.calories:
                hero['calories'] = matched.calories


def _match_collection_dishes(collections_data: list[dict[str, Any]], db_dishes: list[Dish]) -> None:
    for col in collections_data:
        col_slug = col['slug']
        matching_db_dishes = [
            d
            for d in db_dishes
            if (d.category and col_slug in d.category.slug.lower())
            or col['title'].lower() in d.title.lower()
        ]
        if not matching_db_dishes:
            continue
        for idx, item in enumerate(col['dishes']):
            if idx >= len(matching_db_dishes):
                break
            real_d = matching_db_dishes[idx]
            item['id'] = real_d.id
            item['title'] = real_d.title
            item['description'] = real_d.description or item['description']
            item['price'] = str(int(real_d.price) if real_d.price % 1 == 0 else real_d.price)
            item['weight_grams'] = real_d.weight_grams or item['weight_grams']
            item['calories'] = real_d.calories or item['calories']
            item['detail_url'] = real_d.get_absolute_url()
            if real_d.image and real_d.image.url:
                item['image'] = real_d.image.url


def _format_dish_count_uk(count: int) -> str:
    n = max(0, int(count))
    mod100 = n % 100
    mod10 = n % 10
    if 11 <= mod100 <= 14:
        word = 'страв'
    elif mod10 == 1:
        word = 'страва'
    elif 2 <= mod10 <= 4:
        word = 'страви'
    else:
        word = 'страв'
    return f'{n} {word}'


def _select_round_robin_dishes(
    categories: list[Category],
    dishes_by_category: dict[int, list[Dish]],
    *,
    limit: int = 8,
) -> list[Dish]:
    if limit <= 0:
        return []
    buckets: list[list[Dish]] = [
        dishes_by_category[cat.id]
        for cat in categories
        if dishes_by_category.get(cat.id)
    ]
    selected: list[Dish] = []
    round_idx = 0
    while len(selected) < limit and buckets:
        next_buckets: list[list[Dish]] = []
        for bucket in buckets:
            if len(selected) >= limit:
                break
            if round_idx < len(bucket):
                selected.append(bucket[round_idx])
                if round_idx + 1 < len(bucket):
                    next_buckets.append(bucket)
        buckets = next_buckets
        round_idx += 1
    return selected


def get_home_page_context(
    total_amount: Decimal | None = None,
    *,
    include_delivery_progress: bool = True,
) -> dict[str, Any]:
    hero_dishes = [dict(d, id=None) for d in DEFAULT_HERO_DISHES]
    collections_data = [
        {
            'index': c['index'],
            'tag': c['tag'],
            'slug': c['slug'],
            'title': c['title'],
            'subtitle': c['subtitle'],
            'description': c['description'],
            'dishes': [dict(item, id=None, detail_url='') for item in c['dishes']],
        }
        for c in DEFAULT_COLLECTIONS_DATA
    ]
    featured_dishes: list[Dish] = []
    categories: list[Category] = []
    home_categories: list[dict[str, Any]] = []
    home_promotions: list[dict[str, Any]] = []
    home_featured_dishes: list[Dish] = []
    try:
        db_dishes = list(
            Dish.objects.filter(is_available=True, category__is_active=True)
            .select_related('category')
            .prefetch_related('options')
            .defer('embedding')
        )
        categories = list(Category.objects.filter(is_active=True).order_by('display_order', 'name'))

        dishes_by_category: dict[int, list[Dish]] = {}
        for dish in db_dishes:
            dishes_by_category.setdefault(dish.category_id, []).append(dish)

        if db_dishes:
            featured_dishes = db_dishes[:8]
            _match_hero_dishes(hero_dishes, db_dishes)
            _match_collection_dishes(collections_data, db_dishes)
            home_featured_dishes = _select_round_robin_dishes(
                categories,
                dishes_by_category,
                limit=8,
            )

        for cat in categories:
            cat_dishes = dishes_by_category.get(cat.id, [])
            preview_image = ''
            for dish in cat_dishes:
                if dish.image:
                    img_url = dish.image.url
                    if img_url:
                        preview_image = img_url
                        break
            dish_count = len(cat_dishes)
            home_categories.append({
                'id': cat.id,
                'name': cat.name,
                'slug': cat.slug,
                'url': f'/menu/{cat.slug}/',
                'dish_count': dish_count,
                'dish_count_label': _format_dish_count_uk(dish_count),
                'preview_image': preview_image,
            })

        home_promotions = serialize_catalog_promotions(get_active_promotions())
    except (SynchronousOnlyOperation, DatabaseError) as exc:
        logger.warning('Failed to load showcase data from database: %s', exc)

    kitchen_status = get_kitchen_status()
    kitchen_is_open = kitchen_status['is_open']

    context: dict[str, Any] = {
        'hero_dishes': hero_dishes,
        'hero_dishes_json': json.dumps(hero_dishes, ensure_ascii=False),
        'collections_data': collections_data,
        'collections_json': json.dumps(collections_data, ensure_ascii=False),
        'featured_dishes': featured_dishes,
        'categories': categories,
        'kitchen_is_open': kitchen_is_open,
        'kitchen_status': kitchen_status,
        'home_categories': home_categories,
        'home_promotions': home_promotions,
        'home_featured_dishes': home_featured_dishes,
        'home_ai_prompts': list(HOME_AI_PROMPTS),
    }

    if include_delivery_progress:
        free_delivery_threshold = getattr(
            settings, 'FREE_DELIVERY_THRESHOLD', DEFAULT_FREE_DELIVERY_THRESHOLD
        )
        meets_free_delivery, free_delivery_remaining, free_delivery_percent = (
            calculate_free_delivery_progress(total_amount, free_delivery_threshold)
        )
        context.update({
            'free_delivery_threshold': free_delivery_threshold,
            'free_delivery_remaining': free_delivery_remaining,
            'meets_free_delivery': meets_free_delivery,
            'free_delivery_percent': free_delivery_percent,
        })

    return context


def get_delivery_page_context() -> dict[str, Any]:
    from support.selectors import get_grouped_active_faqs

    min_order_raw = getattr(settings, 'MIN_ORDER_AMOUNT', DEFAULT_MIN_ORDER_AMOUNT)
    free_threshold_raw = getattr(
        settings, 'FREE_DELIVERY_THRESHOLD', DEFAULT_FREE_DELIVERY_THRESHOLD
    )
    delivery_fee_raw = getattr(settings, 'DELIVERY_FEE', DEFAULT_DELIVERY_FEE)

    min_order_amount = (
        min_order_raw if format_price(min_order_raw) else DEFAULT_MIN_ORDER_AMOUNT
    )
    free_delivery_threshold = (
        free_threshold_raw
        if format_price(free_threshold_raw)
        else DEFAULT_FREE_DELIVERY_THRESHOLD
    )
    delivery_fee = (
        delivery_fee_raw if format_price(delivery_fee_raw) else DEFAULT_DELIVERY_FEE
    )
    restaurant_address = (
        str(getattr(settings, 'RESTAURANT_ADDRESS', '') or '').strip()
        or DEFAULT_RESTAURANT_ADDRESS
    )
    restaurant_hotline = (
        str(getattr(settings, 'RESTAURANT_HOTLINE', '') or '').strip()
        or DEFAULT_RESTAURANT_HOTLINE
    )

    fee_label = format_price(delivery_fee)
    free_from_label = format_price(free_delivery_threshold)
    delivery_districts = [
        {
            'name': item['name'],
            'eta': item['eta'],
            'zone_label': item['zone_label'],
            'areas': item['areas'],
            'fee': fee_label,
            'free_from': free_from_label,
        }
        for item in _DELIVERY_DISTRICTS_TEMPLATE
    ]

    try:
        faq_groups = get_grouped_active_faqs()
    except (SynchronousOnlyOperation, DatabaseError) as exc:
        logger.warning('Failed to load active FAQ groups from database: %s', exc)
        faq_groups = []

    faq_entities: list[dict[str, Any]] = []
    for group in faq_groups:
        for item in group.get('items', []):
            question = str(item.get('question') or '').strip()
            answer = str(item.get('answer') or '').strip()
            if question and answer:
                faq_entities.append({
                    '@type': 'Question',
                    'name': question,
                    'acceptedAnswer': {
                        '@type': 'Answer',
                        'text': answer,
                    },
                })
    faq_json_ld: dict[str, Any] | None = (
        {
            '@context': 'https://schema.org',
            '@type': 'FAQPage',
            'mainEntity': faq_entities,
        }
        if faq_entities
        else None
    )

    kitchen_status = get_kitchen_status()
    return {
        'delivery_districts': delivery_districts,
        'delivery_districts_json': json.dumps(delivery_districts, ensure_ascii=False),
        'faq_groups': faq_groups,
        'faq_json_ld': faq_json_ld,
        'kitchen_status': kitchen_status,
        'min_order_amount': min_order_amount,
        'free_delivery_threshold': free_delivery_threshold,
        'delivery_fee': delivery_fee,
        'restaurant_address': restaurant_address,
        'restaurant_hotline': restaurant_hotline,
    }
