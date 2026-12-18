import logging
from typing import Any

from django.core.cache import cache
from django.core.exceptions import SynchronousOnlyOperation
from django.db import DatabaseError
from django.db.models import Count, Q
from django.http import HttpRequest
from django.urls import reverse
from orders.context_processors import LazyValue
from orders.permissions import can_view_order_list
from orders.selectors import get_active_order_for_user
from redis.exceptions import RedisError

from menu.models import Category
from menu.selectors.home import get_kitchen_status
from menu.selectors.promotions import get_active_promotions

logger = logging.getLogger('menu')

NAV_CACHE_KEY = 'menu:nav_payload:v1'
NAV_CACHE_TTL_SEC = 300
_CACHE_ERRORS = (RedisError, OSError, RuntimeError)


def invalidate_navigation_cache() -> None:
    try:
        cache.delete(NAV_CACHE_KEY)
    except _CACHE_ERRORS as exc:
        logger.warning(
            'Failed to invalidate navigation cache (%s): %s',
            NAV_CACHE_KEY,
            exc,
        )


def _empty_nav_payload() -> dict[str, Any]:
    return {
        'categories': [],
        'active_promotions_count': 0,
    }


def _load_shared_nav_payload() -> dict[str, Any]:
    try:
        cached = cache.get(NAV_CACHE_KEY)
        if (
            isinstance(cached, dict)
            and isinstance(cached.get('categories'), list)
            and isinstance(cached.get('active_promotions_count'), int)
            and not isinstance(cached.get('active_promotions_count'), bool)
        ):
            return cached
    except (*_CACHE_ERRORS, SynchronousOnlyOperation, DatabaseError) as exc:
        logger.warning(
            'Failed to read navigation cache (%s), falling back to DB: %s',
            NAV_CACHE_KEY,
            exc,
        )

    try:
        categories_qs = (
            Category.objects.filter(is_active=True)
            .annotate(
                available_dish_count=Count(
                    'dishes',
                    filter=Q(dishes__is_available=True),
                )
            )
            .order_by('display_order', 'name')
        )
        categories = [
            {
                'id': cat.id,
                'name': cat.name,
                'slug': cat.slug,
                'url': f'/menu/{cat.slug}/',
                'dish_count': int(cat.available_dish_count),
            }
            for cat in categories_qs
        ]
        active_promotions_count = len(get_active_promotions())
    except (SynchronousOnlyOperation, DatabaseError) as exc:
        logger.warning('Failed to load navigation payload from database: %s', exc)
        return _empty_nav_payload()

    payload: dict[str, Any] = {
        'categories': categories,
        'active_promotions_count': int(active_promotions_count),
    }
    try:
        cache.set(NAV_CACHE_KEY, payload, timeout=NAV_CACHE_TTL_SEC)
    except (*_CACHE_ERRORS, SynchronousOnlyOperation, DatabaseError) as exc:
        logger.warning(
            'Failed to store navigation cache (%s): %s',
            NAV_CACHE_KEY,
            exc,
        )
    return payload


def navigation_context(request: HttpRequest) -> dict[str, Any]:
    def _get_nav_payload() -> dict[str, Any]:
        if hasattr(request, '_cached_nav_payload'):
            return request._cached_nav_payload
        payload = _load_shared_nav_payload()
        request._cached_nav_payload = payload
        return payload

    def _can_view_order_list() -> bool:
        if hasattr(request, '_cached_nav_can_view_order_list'):
            return bool(request._cached_nav_can_view_order_list)
        user = getattr(request, 'user', None)
        try:
            allowed = can_view_order_list(user)
        except (SynchronousOnlyOperation, DatabaseError, AttributeError):
            allowed = False
        request._cached_nav_can_view_order_list = allowed
        return allowed

    def _get_active_order() -> dict[str, str] | None:
        if hasattr(request, '_cached_nav_active_order'):
            return request._cached_nav_active_order
        if not _can_view_order_list():
            request._cached_nav_active_order = None
            return None
        user = getattr(request, 'user', None)
        try:
            order = get_active_order_for_user(user)
        except (SynchronousOnlyOperation, DatabaseError, AttributeError):
            order = None
        if order is None:
            result: dict[str, str] | None = None
        else:
            result = {
                'order_number': order.order_number,
                'status': order.status,
                'status_display': order.get_status_display(),
                'url': reverse(
                    'orders:tracking',
                    kwargs={'order_number': order.order_number},
                ),
            }
        request._cached_nav_active_order = result
        return result

    kitchen_status = get_kitchen_status()
    return {
        'nav_categories': LazyValue(lambda: _get_nav_payload()['categories']),
        'nav_active_promotions_count': LazyValue(
            lambda: _get_nav_payload()['active_promotions_count']
        ),
        'nav_kitchen_is_open': kitchen_status['is_open'],
        'nav_working_hours_label': kitchen_status['working_hours_label'],
        'nav_open_hour_label': kitchen_status['open_hour_label'],
        'nav_active_order': LazyValue(_get_active_order),
        'nav_can_view_order_list': LazyValue(_can_view_order_list),
    }
