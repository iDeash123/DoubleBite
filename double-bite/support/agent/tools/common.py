import re
from decimal import Decimal
from typing import Any

from config.constants import DEFAULT_RESTAURANT_HOTLINE
from django.conf import settings
from django.http import HttpRequest
from menu.models import Dish, DishOption

from support.models import ChatSession
from support.services import ChatSessionService

_STRICT_INT_RE = re.compile(r'-?[0-9]+')
_INT32_MAX = 2**31 - 1
_MAX_INT_STR_LEN = 12
_DISH_STOP_WORDS = frozenset({
    'піца',
    'рол',
    'бургер',
    'салат',
    'боул',
    'сет',
    'десерт',
    'та',
    'і',
    'з',
    'в',
    'для',
    'на',
})
_PUNCT_STRIP = '.,!?:;"\'«»()[]{}'
VISION_AUTO_ADD_CONFIDENCE_THRESHOLD = 0.85
_CONFLICTING_SIZE_RE = re.compile(
    r'\b\d+(?:[.,]\d+)?\s*(?:см|cm|мл|ml|л|l)\b',
    re.IGNORECASE,
)
_CONFLICTING_VARIANT_RE = re.compile(
    r'\b(?:маленьк\w*|середн\w*|велик\w*|стандарт\w*|на\s+вибір|small|medium|large)\b',
    re.IGNORECASE,
)


def _parse_strict_int(
    raw: Any,
    *,
    min_value: int = 1,
    max_value: int = _INT32_MAX,
) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        val = raw
    elif isinstance(raw, str):
        text = raw.strip()
        if not text or len(text) > _MAX_INT_STR_LEN or not _STRICT_INT_RE.fullmatch(text):
            return None
        val = int(text)
    else:
        return None
    if min_value <= val <= max_value:
        return val
    return None


def _extract_meaningful_keywords(text_cf: str) -> list[str]:
    words = [w.strip(_PUNCT_STRIP) for w in text_cf.split()]
    return [w for w in words if len(w) > 2 and w not in _DISH_STOP_WORDS]


def _get_hotline() -> str:
    hotline = getattr(settings, 'RESTAURANT_HOTLINE', DEFAULT_RESTAURANT_HOTLINE)
    return str(hotline or DEFAULT_RESTAURANT_HOTLINE)


def _find_dish(dish_id: int | None = None, dish_name: str | None = None) -> Dish | None:
    available_qs = Dish.objects.filter(
        is_available=True,
        category__is_active=True,
    ).select_related('category')

    parsed_id = _parse_strict_int(dish_id, min_value=1)
    if parsed_id is not None:
        dish = available_qs.filter(id=parsed_id).first()
        if dish is not None:
            return dish

    if dish_name and isinstance(dish_name, str):
        name = ' '.join(dish_name.strip().split())
        if not name:
            return None
        target_cf = name.casefold()
        dishes = list(available_qs.order_by('id'))

        for dish in dishes:
            if dish.title.strip().casefold() == target_cf:
                return dish

        substring_matches = [
            dish for dish in dishes if target_cf in dish.title.casefold()
        ]
        if substring_matches:
            substring_matches.sort(key=lambda d: (len(d.title), d.id))
            return substring_matches[0]

        keywords = _extract_meaningful_keywords(target_cf)
        if keywords:
            keyword_matches = [
                dish
                for dish in dishes
                if all(kw in dish.title.casefold() for kw in keywords)
            ]
            if keyword_matches:
                keyword_matches.sort(key=lambda d: (len(d.title), d.id))
                return keyword_matches[0]

    return None


def _item_matches_option_id(item: Any, option_id: int) -> bool:
    opts = item.selected_options if isinstance(item.selected_options, list) else []
    for opt in opts:
        if not isinstance(opt, dict):
            continue
        raw_id = opt.get('option_id') if opt.get('option_id') is not None else opt.get('id')
        if _parse_strict_int(raw_id, min_value=1) == option_id:
            return True
    return False


def _item_matches_option_name(item: Any, option_cf: str, *, exact: bool) -> bool:
    opts = item.selected_options if isinstance(item.selected_options, list) else []
    for opt in opts:
        if not isinstance(opt, dict):
            continue
        name = str(opt.get('name') or '').strip().casefold()
        if not name:
            continue
        if exact and name == option_cf:
            return True
        if not exact and option_cf in name:
            return True
    return False


def _resolve_cart_item(
    cart: Any,
    arguments: dict[str, Any],
) -> tuple[Any | None, dict[str, Any] | None]:
    raw_item_id = arguments.get('cart_item_id')
    if raw_item_id in (None, ''):
        raw_item_id = arguments.get('item_id')
    raw_dish_id = arguments.get('dish_id')
    dish_name = arguments.get('dish_name')
    raw_option_id = arguments.get('option_id')
    option_name = arguments.get('option_name')

    item_id: int | None = None
    if raw_item_id not in (None, ''):
        item_id = _parse_strict_int(raw_item_id, min_value=1)
        if item_id is None:
            msg = 'Некоректний ідентифікатор позиції кошика.'
            return None, {'success': False, 'error': msg, 'message': msg}

    dish_id: int | None = None
    if raw_dish_id not in (None, ''):
        dish_id = _parse_strict_int(raw_dish_id, min_value=1)

    option_id: int | None = None
    if raw_option_id not in (None, ''):
        option_id = _parse_strict_int(raw_option_id, min_value=1)
        if option_id is None:
            msg = 'Некоректний ідентифікатор опції.'
            return None, {'success': False, 'error': msg, 'message': msg}

    cart_items = list(cart.items.select_related('dish').all())

    if item_id is not None:
        matched_by_id = [it for it in cart_items if it.id == item_id]
        if matched_by_id:
            return matched_by_id[0], None
        msg = f'Позицію «{item_id}» не знайдено у вашому кошику.'
        return None, {'success': False, 'error': msg, 'message': msg}

    candidates: list[Any] = []
    if dish_id is not None:
        candidates = [it for it in cart_items if it.dish_id == dish_id]

    if not candidates and dish_name and isinstance(dish_name, str):
        name = ' '.join(dish_name.strip().split())
        if name:
            target_cf = name.casefold()
            candidates = [
                it
                for it in cart_items
                if it.dish and it.dish.title.strip().casefold() == target_cf
            ]
            if not candidates:
                candidates = [
                    it
                    for it in cart_items
                    if it.dish and target_cf in it.dish.title.casefold()
                ]
            if not candidates:
                keywords = _extract_meaningful_keywords(target_cf)
                if keywords:
                    candidates = [
                        it
                        for it in cart_items
                        if it.dish
                        and all(kw in it.dish.title.casefold() for kw in keywords)
                    ]

    if option_id is not None and candidates:
        candidates = [it for it in candidates if _item_matches_option_id(it, option_id)]

    if option_name and isinstance(option_name, str) and candidates:
        opt_cf = option_name.strip().casefold()
        if opt_cf:
            exact_opts = [
                it for it in candidates if _item_matches_option_name(it, opt_cf, exact=True)
            ]
            candidates = exact_opts or [
                it for it in candidates if _item_matches_option_name(it, opt_cf, exact=False)
            ]

    if not candidates:
        identifier = dish_name or raw_dish_id or raw_item_id or 'вказану страву'
        msg = f'Позицію «{identifier}» не знайдено у вашому кошику.'
        return None, {'success': False, 'error': msg, 'message': msg}

    if len(candidates) == 1:
        return candidates[0], None

    candidates_payload = [
        {
            'cart_item_id': it.id,
            'item_id': it.id,
            'dish_id': it.dish_id,
            'title': it.dish.title if it.dish else 'Страва',
            'quantity': it.quantity,
            'selected_options': it.selected_options or [],
        }
        for it in candidates
    ]
    ambiguous_msg = (
        'У кошику знайдено кілька позицій цієї страви з різними опціями. '
        'Уточніть cart_item_id, option_id або option_name.'
    )
    return None, {
        'success': False,
        'error': ambiguous_msg,
        'message': ambiguous_msg,
        'ambiguous': True,
        'candidates': candidates_payload,
    }


def _parse_optional_bool(raw: Any, field_name: str) -> tuple[bool | None, str | None]:
    if raw is None or raw == '':
        return None, None
    if isinstance(raw, bool):
        return raw, None
    if isinstance(raw, str):
        cleaned = raw.strip().lower()
        if cleaned in ('true', '1'):
            return True, None
        if cleaned in ('false', '0'):
            return False, None
    return None, f'Некоректне значення {field_name}.'


def _parse_exclude_allergens(raw: Any) -> tuple[list[str] | None, str | None]:
    if raw is None or raw == '':
        return None, None
    if isinstance(raw, str):
        parts = [part.strip() for part in re.split(r'[,;]', raw) if part.strip()]
        return parts or None, None
    if isinstance(raw, (list, tuple, set)):
        items: list[str] = []
        for entry in raw:
            if not isinstance(entry, str):
                return None, 'Некоректне значення exclude_allergens.'
            for part in re.split(r'[,;]', entry):
                cleaned = part.strip()
                if cleaned:
                    items.append(cleaned)
        return items or None, None
    return None, 'Некоректне значення exclude_allergens.'


def _has_conflicting_options(options: list[DishOption]) -> bool:
    if len(options) < 2:
        return False
    zero_delta_count = sum(
        1 for opt in options if opt.price_delta == Decimal('0.00')
    )
    if zero_delta_count >= 2:
        return True
    size_matches = sum(
        1 for opt in options if _CONFLICTING_SIZE_RE.search(opt.name or '')
    )
    if size_matches >= 2:
        return True
    variant_matches = sum(
        1 for opt in options if _CONFLICTING_VARIANT_RE.search(opt.name or '')
    )
    return variant_matches >= 2


def _dish_contains_disliked_term(
    dish: Dish,
    disliked_terms: tuple[str, ...] | list[str],
) -> bool:
    if not disliked_terms:
        return False
    haystack = ' '.join(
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
    return any(term in haystack for term in disliked_terms)


def _resolve_active_session(
    request: HttpRequest | None,
    session: ChatSession | None,
) -> ChatSession | None:
    if session is not None:
        return session
    if request is not None:
        return ChatSessionService.get_active_session(request)
    return None
