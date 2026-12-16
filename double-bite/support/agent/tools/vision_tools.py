import math
import re
from typing import Any

from django.db.models import Q
from django.http import Http404, HttpRequest
from menu.models import Dish
from menu.selectors import search_dishes_for_agent, serialize_dish_for_agent
from orders.exceptions import (
    CartEmptyError,
    CartForbiddenError,
    DishNotFoundError,
    DishUnavailableError,
    InvalidOptionError,
)
from orders.services import CartService

from support.media import user_can_access_attachment
from support.models import ChatAttachment, ChatSession

from .common import (
    VISION_AUTO_ADD_CONFIDENCE_THRESHOLD,
    _extract_meaningful_keywords,
    _has_conflicting_options,
    _parse_optional_bool,
    _parse_strict_int,
)
from .menu_tools import _get_upsell_candidates


def _match_dishes_for_vision(
    detected_dish_name: str,
    detected_keywords: list[str],
) -> tuple[Dish | None, list[Dish], bool, bool]:
    available_dishes = list(
        Dish.objects.filter(is_available=True, category__is_active=True)
        .select_related('category')
        .prefetch_related('options')
        .order_by('id')
    )
    if not available_dishes:
        return None, [], False, False

    cleaned_name = ' '.join(detected_dish_name.strip().split())
    target_cf = cleaned_name.casefold()
    name_keywords = _extract_meaningful_keywords(target_cf) if target_cf else []

    if target_cf:
        exact_matches = [
            dish for dish in available_dishes if dish.title.strip().casefold() == target_cf
        ]
        if len(exact_matches) == 1:
            return exact_matches[0], exact_matches, False, False
        if len(exact_matches) > 1:
            return None, exact_matches[:5], True, False

        unavailable_titles = (
            Dish.objects.filter(Q(is_available=False) | Q(category__is_active=False))
            .values_list('title', flat=True)
        )
        has_unavailable_exact = any(
            str(title or '').strip().casefold() == target_cf
            for title in unavailable_titles
        )
        if has_unavailable_exact:
            alternatives = [
                dish
                for dish in available_dishes
                if target_cf in dish.title.casefold()
                or (
                    name_keywords
                    and all(kw in dish.title.casefold() for kw in name_keywords)
                )
            ]
            alternatives.sort(key=lambda d: (len(d.title), d.id))
            return None, alternatives[:5], False, True

        substring_matches = [
            dish
            for dish in available_dishes
            if target_cf in dish.title.casefold()
            or (len(dish.title.strip()) >= 4 and dish.title.strip().casefold() in target_cf)
        ]
        if len(substring_matches) == 1:
            if name_keywords:
                return substring_matches[0], substring_matches, False, False
            return None, substring_matches, True, False
        if len(substring_matches) > 1:
            substring_matches.sort(key=lambda d: (len(d.title), d.id))
            return None, substring_matches[:5], True, False

    extra_keywords: list[str] = []
    for raw_kw in detected_keywords:
        for token in _extract_meaningful_keywords(raw_kw.casefold()):
            if token not in name_keywords and token not in extra_keywords:
                extra_keywords.append(token)
    all_keywords = [*name_keywords, *extra_keywords]

    if all_keywords:
        scored: list[tuple[int, bool, int, Dish]] = []
        for dish in available_dishes:
            title_cf = dish.title.casefold()
            body_cf = ' '.join(
                filter(
                    None,
                    (
                        dish.description.casefold(),
                        dish.ingredients.casefold(),
                        dish.category.name.casefold(),
                    ),
                )
            )
            score = 0
            all_name_in_title = bool(name_keywords) and all(
                kw in title_cf for kw in name_keywords
            )
            if all_name_in_title:
                score += 10
            for kw in name_keywords:
                if kw in title_cf:
                    score += 4
                elif kw in body_cf:
                    score += 1
            for kw in extra_keywords:
                if kw in title_cf:
                    score += 3
                elif kw in body_cf:
                    score += 1
            if score > 0:
                scored.append((score, all_name_in_title, len(dish.title), dish))

        if scored:
            scored.sort(key=lambda item: (-item[0], not item[1], item[2], item[3].id))
            top_score, top_all_title, _, top_dish = scored[0]
            if len(scored) == 1:
                return top_dish, [top_dish], False, False
            second_score = scored[1][0]
            if top_all_title and top_score >= second_score + 4:
                return top_dish, [top_dish], False, False
            return None, [item[3] for item in scored[:5]], True, False

    fallback_query = ' '.join(filter(None, [cleaned_name, *detected_keywords])).strip()
    if fallback_query:
        agent_results = search_dishes_for_agent(query=fallback_query, limit=5)
        if agent_results:
            by_id = {dish.id: dish for dish in available_dishes}
            ordered = [by_id[row['id']] for row in agent_results if row.get('id') in by_id]
            if len(ordered) == 1:
                return ordered[0], ordered, False, False
            if len(ordered) > 1:
                return None, ordered[:5], True, False

    return None, [], False, False


def _handle_recognize_dish_from_attachment(
    arguments: dict[str, Any],
    request: HttpRequest | None,
    session: ChatSession | None,
) -> dict[str, Any]:
    attachment_id = _parse_strict_int(arguments.get('attachment_id'), min_value=1)
    if attachment_id is None:
        return {
            'matched': False,
            'auto_added': False,
            'ambiguous': False,
            'confidence': 0.0,
            'candidates': [],
            'upsell_candidates': [],
            'error': 'Некоректний ідентифікатор вкладення.',
        }

    attachment = (
        ChatAttachment.objects.select_related('session', 'session__user')
        .filter(pk=attachment_id)
        .first()
    )
    if attachment is None:
        return {
            'matched': False,
            'auto_added': False,
            'ambiguous': False,
            'confidence': 0.0,
            'candidates': [],
            'upsell_candidates': [],
            'error': 'Вкладення не знайдено.',
        }

    if session is not None and attachment.session_id != session.session_uuid:
        return {
            'matched': False,
            'auto_added': False,
            'ambiguous': False,
            'confidence': 0.0,
            'candidates': [],
            'upsell_candidates': [],
            'error': 'Доступ до вкладення заборонено.',
        }
    if session is None and request is not None and not user_can_access_attachment(request, attachment):
        return {
            'matched': False,
            'auto_added': False,
            'ambiguous': False,
            'confidence': 0.0,
            'candidates': [],
            'upsell_candidates': [],
            'error': 'Доступ до вкладення заборонено.',
        }

    raw_confidence = arguments.get('confidence')
    if raw_confidence is None or isinstance(raw_confidence, bool):
        return {
            'matched': False,
            'auto_added': False,
            'ambiguous': False,
            'confidence': 0.0,
            'candidates': [],
            'upsell_candidates': [],
            'error': 'Некоректне значення confidence.',
        }
    try:
        confidence = float(raw_confidence)
    except (TypeError, ValueError):
        return {
            'matched': False,
            'auto_added': False,
            'ambiguous': False,
            'confidence': 0.0,
            'candidates': [],
            'upsell_candidates': [],
            'error': 'Некоректне значення confidence.',
        }
    if not math.isfinite(confidence) or not (0.0 <= confidence <= 1.0):
        return {
            'matched': False,
            'auto_added': False,
            'ambiguous': False,
            'confidence': 0.0,
            'candidates': [],
            'upsell_candidates': [],
            'error': 'Некоректне значення confidence.',
        }

    user_wants_to_order, wants_err = _parse_optional_bool(
        arguments.get('user_wants_to_order'),
        'user_wants_to_order',
    )
    if wants_err or user_wants_to_order is None:
        return {
            'matched': False,
            'auto_added': False,
            'ambiguous': False,
            'confidence': confidence,
            'candidates': [],
            'upsell_candidates': [],
            'error': wants_err or 'Некоректне значення user_wants_to_order.',
        }

    detected_dish_name = str(arguments.get('detected_dish_name') or '').strip()
    raw_keywords = arguments.get('detected_keywords')
    detected_keywords: list[str] = []
    if isinstance(raw_keywords, (list, tuple)):
        detected_keywords = [
            str(item).strip()
            for item in raw_keywords
            if isinstance(item, str) and item.strip()
        ]
    elif isinstance(raw_keywords, str) and raw_keywords.strip():
        detected_keywords = [
            part.strip() for part in re.split(r'[,;]', raw_keywords) if part.strip()
        ]

    if not detected_dish_name:
        cached_analysis: dict[str, Any] | None = (
            attachment.vision_analysis
            if isinstance(attachment.vision_analysis, dict)
            else None
        )
        if cached_analysis is None and attachment.sha256_hash:
            cached_att = (
                ChatAttachment.objects.filter(
                    sha256_hash=attachment.sha256_hash,
                    vision_analysis__isnull=False,
                )
                .exclude(pk=attachment.pk)
                .order_by('-created_at', '-id')
                .first()
            )
            if cached_att is not None and isinstance(cached_att.vision_analysis, dict):
                cached_analysis = cached_att.vision_analysis
        if cached_analysis is not None:
            cached_name = str(
                cached_analysis.get('detected_dish_name') or ''
            ).strip()
            if cached_name:
                detected_dish_name = cached_name
            if not detected_keywords and isinstance(
                cached_analysis.get('detected_keywords'), list
            ):
                detected_keywords = [
                    str(k).strip()
                    for k in cached_analysis['detected_keywords']
                    if isinstance(k, str) and k.strip()
                ]

    matched_dish, candidate_dishes, ambiguous, unavailable_exact = _match_dishes_for_vision(
        detected_dish_name,
        detected_keywords,
    )
    serialized_candidates = [serialize_dish_for_agent(d) for d in candidate_dishes]
    serialized_dish = (
        serialize_dish_for_agent(matched_dish)
        if matched_dish is not None and not ambiguous and not unavailable_exact
        else None
    )

    has_conflicting_options = (
        _has_conflicting_options(list(matched_dish.options.all()))
        if matched_dish is not None
        else False
    )

    can_auto_add = bool(
        matched_dish is not None
        and not ambiguous
        and not unavailable_exact
        and confidence >= VISION_AUTO_ADD_CONFIDENCE_THRESHOLD
        and user_wants_to_order
        and not has_conflicting_options
        and request is not None
    )

    if can_auto_add and matched_dish is not None and request is not None:
        try:
            cart_item = CartService.add_dish(
                request=request,
                dish_id=matched_dish.id,
                quantity=1,
            )
            if hasattr(request, 'session'):
                request.session.save()
            cart = CartService.get_cart(request)
            total_amount = float(cart.total_amount) if cart else 0.0
            items_count = CartService.get_items_count(request)
            upsell_candidates = _get_upsell_candidates(
                request,
                session or attachment.session,
                added_dish=matched_dish,
            )
            attachment.vision_analysis = {
                'detected_dish_name': detected_dish_name,
                'detected_keywords': detected_keywords,
                'confidence': confidence,
                'matched_dish_id': matched_dish.id,
                'matched_dish_title': matched_dish.title,
                'auto_added': True,
            }
            attachment.save(update_fields=['vision_analysis'])
            return {
                'matched': True,
                'auto_added': True,
                'ambiguous': False,
                'confidence': confidence,
                'dish': serialized_dish,
                'candidates': [serialized_dish] if serialized_dish else [],
                'upsell_candidates': upsell_candidates,
                'action': 'add_to_cart',
                'dish_id': matched_dish.id,
                'dish_title': cart_item.dish.title,
                'unit_price': float(cart_item.unit_price),
                'total_amount': total_amount,
                'cart_items_count': items_count,
                'message': (
                    f'Страву «{cart_item.dish.title}» '
                    f'({float(cart_item.unit_price):.2f} грн) розпізнано та '
                    'додано до кошика.'
                ),
            }
        except (
            Http404,
            CartEmptyError,
            CartForbiddenError,
            DishNotFoundError,
            DishUnavailableError,
            InvalidOptionError,
        ) as exc:
            return {
                'matched': True,
                'auto_added': False,
                'ambiguous': False,
                'confidence': confidence,
                'dish': serialized_dish,
                'candidates': serialized_candidates,
                'upsell_candidates': [],
                'error': str(exc),
            }

    attachment.vision_analysis = {
        'detected_dish_name': detected_dish_name,
        'detected_keywords': detected_keywords,
        'confidence': confidence,
        'matched_dish_id': matched_dish.id if matched_dish is not None else None,
        'ambiguous': ambiguous,
        'auto_added': False,
    }
    attachment.save(update_fields=['vision_analysis'])

    if unavailable_exact:
        return {
            'matched': False,
            'auto_added': False,
            'ambiguous': False,
            'confidence': confidence,
            'dish': None,
            'candidates': serialized_candidates,
            'upsell_candidates': [],
            'message': (
                'На жаль, ця страва зараз у стоп-листі (недоступна). '
                'Запропонуйте клієнту доступні альтернативи та запитайте підтвердження.'
                if serialized_candidates
                else 'На жаль, ця страва зараз недоступна (у стоп-листі).'
            ),
        }

    if not candidate_dishes:
        return {
            'matched': False,
            'auto_added': False,
            'ambiguous': False,
            'confidence': confidence,
            'dish': None,
            'candidates': [],
            'upsell_candidates': [],
            'message': 'На жаль, точної відповідності у доступному меню не знайдено.',
        }

    return {
        'matched': True,
        'auto_added': False,
        'ambiguous': ambiguous,
        'confidence': confidence,
        'dish': serialized_dish,
        'candidates': serialized_candidates,
        'upsell_candidates': [],
        'requires_option_choice': has_conflicting_options,
        'message': (
            'Знайдено кілька схожих позицій — уточніть у клієнта точний вибір.'
            if ambiguous
            else (
                'Страва має кілька обовʼязкових варіантів опцій — уточніть вибір.'
                if has_conflicting_options
                else 'Страву знайдено в меню — назвіть точну назву, ціну та запитайте підтвердження.'
            )
        ),
    }
