from typing import Any

from django.http import HttpRequest

from support.models import ChatSession

from .cart_order_tools import (
    _extract_validation_error_message,
    _handle_add_to_cart,
    _handle_check_order_status,
    _handle_prepare_or_create_chat_order,
    _handle_remove_from_cart,
    _handle_update_cart_quantity,
    _handle_view_cart,
    _normalize_payment_method,
    _prefill_checkout_profile,
)
from .common import (
    VISION_AUTO_ADD_CONFIDENCE_THRESHOLD,
    _dish_contains_disliked_term,
    _extract_meaningful_keywords,
    _find_dish,
    _get_hotline,
    _has_conflicting_options,
    _item_matches_option_id,
    _item_matches_option_name,
    _parse_exclude_allergens,
    _parse_optional_bool,
    _parse_strict_int,
    _resolve_active_session,
    _resolve_cart_item,
)
from .menu_tools import (
    _get_upsell_candidates,
    _handle_get_active_promotions,
    _handle_get_faq_answer,
    _handle_search_dishes,
)
from .schemas import SUPPORT_AGENT_TOOLS
from .support_tools import (
    _handle_escalate_to_operator,
    _handle_submit_complaint_or_escalate,
)
from .vision_tools import (
    _handle_recognize_dish_from_attachment,
    _match_dishes_for_vision,
)


def execute_agent_tool(
    tool_name: str,
    arguments: dict[str, Any],
    request: HttpRequest | None = None,
    session: ChatSession | None = None,
) -> dict[str, Any]:
    if not isinstance(arguments, dict):
        return {'error': 'Некоректні аргументи інструменту.'}

    if tool_name == 'check_order_status':
        return _handle_check_order_status(arguments, request)
    if tool_name == 'search_dishes':
        return _handle_search_dishes(arguments)
    if tool_name == 'recognize_dish_from_attachment':
        return _handle_recognize_dish_from_attachment(arguments, request, session)
    if tool_name == 'get_active_promotions':
        return _handle_get_active_promotions(arguments, request)
    if tool_name == 'get_faq_answer':
        return _handle_get_faq_answer(arguments)
    if tool_name == 'submit_complaint_or_escalate':
        return _handle_submit_complaint_or_escalate(
            arguments,
            request,
            session,
            legacy_alias=False,
        )
    if tool_name == 'escalate_to_operator':
        return _handle_escalate_to_operator(arguments, request, session)
    if tool_name == 'add_to_cart':
        return _handle_add_to_cart(arguments, request, session)
    if tool_name == 'update_cart_quantity':
        return _handle_update_cart_quantity(arguments, request, session)
    if tool_name == 'remove_from_cart':
        return _handle_remove_from_cart(arguments, request, session)
    if tool_name == 'view_cart':
        return _handle_view_cart(request)
    if tool_name == 'prepare_or_create_chat_order':
        return _handle_prepare_or_create_chat_order(arguments, request, session)
    return {'error': f'Невідомий інструмент: {tool_name}'}


__all__ = [
    'SUPPORT_AGENT_TOOLS',
    'VISION_AUTO_ADD_CONFIDENCE_THRESHOLD',
    '_dish_contains_disliked_term',
    '_extract_meaningful_keywords',
    '_extract_validation_error_message',
    '_find_dish',
    '_get_hotline',
    '_get_upsell_candidates',
    '_handle_add_to_cart',
    '_handle_check_order_status',
    '_handle_escalate_to_operator',
    '_handle_get_active_promotions',
    '_handle_get_faq_answer',
    '_handle_prepare_or_create_chat_order',
    '_handle_recognize_dish_from_attachment',
    '_handle_remove_from_cart',
    '_handle_search_dishes',
    '_handle_submit_complaint_or_escalate',
    '_handle_update_cart_quantity',
    '_handle_view_cart',
    '_has_conflicting_options',
    '_item_matches_option_id',
    '_item_matches_option_name',
    '_match_dishes_for_vision',
    '_normalize_payment_method',
    '_parse_exclude_allergens',
    '_parse_optional_bool',
    '_parse_strict_int',
    '_prefill_checkout_profile',
    '_resolve_active_session',
    '_resolve_cart_item',
    'execute_agent_tool',
]
