import json
import logging
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from config.constants import (
    DEFAULT_FREE_DELIVERY_THRESHOLD,
    DEFAULT_SUPPORT_WORK_END_HOUR,
    DEFAULT_SUPPORT_WORK_START_HOUR,
    calculate_free_delivery_progress,
)
from django.conf import settings
from django.core.exceptions import SynchronousOnlyOperation
from django.db import DatabaseError
from django.utils import timezone

from menu.models import Category, Dish

from .showcase_data import DEFAULT_COLLECTIONS_DATA, DEFAULT_HERO_DISHES

logger = logging.getLogger('menu')


def _get_kitchen_working_hours() -> tuple[int, int]:
    start_raw = getattr(settings, 'SUPPORT_WORK_START_HOUR', DEFAULT_SUPPORT_WORK_START_HOUR)
    end_raw = getattr(settings, 'SUPPORT_WORK_END_HOUR', DEFAULT_SUPPORT_WORK_END_HOUR)
    try:
        start_hour = int(start_raw)
        end_hour = int(end_raw)
    except (TypeError, ValueError):
        return DEFAULT_SUPPORT_WORK_START_HOUR, DEFAULT_SUPPORT_WORK_END_HOUR
    if not (0 <= start_hour < end_hour <= 24):
        return DEFAULT_SUPPORT_WORK_START_HOUR, DEFAULT_SUPPORT_WORK_END_HOUR
    return start_hour, end_hour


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
    try:
        db_dishes = list(
            Dish.objects.filter(is_available=True, category__is_active=True).select_related('category')
        )
        if db_dishes:
            featured_dishes = db_dishes[:8]
            _match_hero_dishes(hero_dishes, db_dishes)
            _match_collection_dishes(collections_data, db_dishes)

        categories = list(Category.objects.filter(is_active=True).order_by('display_order', 'name'))
    except (SynchronousOnlyOperation, DatabaseError) as exc:
        logger.warning('Failed to load showcase data from database: %s', exc)

    start_hour, end_hour = _get_kitchen_working_hours()
    kyiv_now = timezone.localtime(timezone=ZoneInfo('Europe/Kyiv'))
    kitchen_is_open = start_hour <= kyiv_now.hour < end_hour

    context: dict[str, Any] = {
        'hero_dishes': hero_dishes,
        'hero_dishes_json': json.dumps(hero_dishes, ensure_ascii=False),
        'collections_data': collections_data,
        'collections_json': json.dumps(collections_data, ensure_ascii=False),
        'featured_dishes': featured_dishes,
        'categories': categories,
        'kitchen_is_open': kitchen_is_open,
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
