import asyncio
import importlib
from unittest.mock import AsyncMock, MagicMock, patch

import stripe
from django.test import SimpleTestCase


class RefactoringImportsCompatibilityTests(SimpleTestCase):
    def test_support_views_reexports_all_compatibility_symbols(self) -> None:
        from support import views as support_views

        required = (
            'OPERATOR_HISTORY_PREFIX',
            '_close_non_atomic_connections',
            '_close_thread_connections',
            '_get_history',
            '_iter_async_gen_sync',
            '_iter_async_gen_threaded',
            '_parse_after_id',
            '_parse_json_body',
            '_resolve_sse_after_id',
            '_save_message',
            'chat_stream_view',
            'close_old_connections',
            'consume_rate_limit',
            'subscribe_client_session_events',
            'timezone',
            'validate_uploaded_images',
        )
        for name in required:
            self.assertTrue(
                hasattr(support_views, name),
                f'support.views missing re-export: {name}',
            )

    def test_support_services_package_reexports_all_symbols(self) -> None:
        from support import services as support_services

        required = (
            'ChatSessionService',
            'DeskActionResult',
            'InvalidMessageError',
            'InvalidSessionStateError',
            'OperatorPermissionError',
            'SessionNotFoundError',
            'SessionOwnershipConflictError',
            'SupportDeskError',
            'SupportDeskService',
            '_extract_query_keywords',
            '_score_faq',
            '_sqlite_support_guard',
            'check_order_status_for_request',
            'format_off_hours_notice',
            'format_order_delivery_info',
            'get_faq_answers',
            'get_latest_order_for_request',
            'get_operator_display_name',
            'get_support_working_hours',
            'get_working_hours_label',
            'is_within_working_hours',
            'publish_desk_event',
            'publish_session_event',
            'save_chat_message',
            'timezone',
            'validate_message_content',
            'validate_order_access',
        )
        for name in required:
            self.assertTrue(
                hasattr(support_services, name),
                f'support.services missing re-export: {name}',
            )

    def test_menu_selectors_package_reexports_all_symbols(self) -> None:
        from menu import selectors as menu_selectors

        required = (
            'DEFAULT_COLLECTIONS_DATA',
            'DEFAULT_HERO_DISHES',
            'PROMOTIONS_CATEGORY_SLUG',
            'SORT_OPTIONS',
            'calculate_promotion_discount',
            'extract_query_safety_constraints',
            'filter_dishes',
            'format_promotion_badge',
            'get_active_categories',
            'get_active_category_by_slug',
            'get_active_promotions',
            'get_active_promotions_for_agent',
            'get_available_dish_by_slug',
            'get_available_dishes',
            'get_dish_by_id',
            'get_dish_by_slug',
            'get_home_page_context',
            'resolve_allergen_code',
            'resolve_allergen_exclusion_filters',
            'search_dishes_for_agent',
            'serialize_catalog_promotions',
            'serialize_dish_for_agent',
            'timezone',
        )
        for name in required:
            self.assertTrue(
                hasattr(menu_selectors, name),
                f'menu.selectors missing re-export: {name}',
            )

    def test_orders_services_package_preserves_stripe_module_and_exports(self) -> None:
        from orders import services as orders_services
        from orders.models import Cart

        self.assertIs(orders_services.stripe, stripe)
        self.assertIs(orders_services.Cart, Cart)
        for name in (
            'CartService',
            'CartSummary',
            'ChatOrderResult',
            'OrderPricingBreakdown',
            'OrderService',
            'PricingLineItem',
            'PromotionSpec',
            'StripeService',
            '_sqlite_cart_guard',
            'calculate_order_pricing',
            'quantize_money',
        ):
            self.assertTrue(
                hasattr(orders_services, name),
                f'orders.services missing re-export: {name}',
            )

    def test_support_agent_tools_and_client_packages_reexport_symbols(self) -> None:
        from support.agent import client as agent_client
        from support.agent import tools as agent_tools
        from support.agent.gemini import GeminiClient

        for name in (
            'SUPPORT_AGENT_TOOLS',
            'VISION_AUTO_ADD_CONFIDENCE_THRESHOLD',
            '_find_dish',
            'execute_agent_tool',
        ):
            self.assertTrue(
                hasattr(agent_tools, name),
                f'support.agent.tools missing re-export: {name}',
            )

        self.assertIs(agent_client.GeminiClient, GeminiClient)
        self.assertIs(agent_client.asyncio, asyncio)
        self.assertIs(agent_client.GeminiSupportAgent, agent_client.MistralSupportAgent)
        for name in (
            'CART_MUTATION_TOOLS',
            'DEFAULT_MAX_ROUNDS',
            'INVALID_TOOL_ARGS_ERROR',
            'MAX_RETRIES',
            'RETRY_BASE_DELAY',
            '_SYSTEM_RANDOM',
            '_has_complete_json_object',
            'execute_agent_tool',
        ):
            self.assertTrue(
                hasattr(agent_client, name),
                f'support.agent.client missing re-export: {name}',
            )

    def test_cross_app_refactored_modules_import_cleanly(self) -> None:
        from accounts.services import AccountRegistrationService, DeliveryAddressService
        from menu.models import transliterate_to_ascii as model_transliterate
        from menu.slugs import transliterate_to_ascii as slug_transliterate
        from orders.permissions import user_can_view_order as perm_can_view
        from orders.selectors import find_order_by_code
        from orders.views import user_can_view_order as view_can_view
        from support.agent.client.context import get_hotline as client_get_hotline
        from support.agent.tools.common import _get_hotline as tools_get_hotline
        from support.realtime import (
            _resolve_sender_kind as realtime_sender_kind,
        )
        from support.realtime import (
            resolve_message_sender as realtime_resolve_sender,
        )
        from support.selectors import (
            _resolve_sender_kind as selectors_sender_kind,
        )
        from support.selectors import (
            resolve_message_sender as selectors_resolve_sender,
        )
        from support.services.working_hours import get_restaurant_hotline
        from support.telegram_webhook import TelegramWebhookService

        self.assertIs(model_transliterate, slug_transliterate)
        self.assertIs(perm_can_view, view_can_view)
        self.assertIs(realtime_resolve_sender, realtime_sender_kind)
        self.assertIs(realtime_resolve_sender, selectors_resolve_sender)
        self.assertIs(realtime_resolve_sender, selectors_sender_kind)
        self.assertIs(get_restaurant_hotline, client_get_hotline)
        self.assertIs(get_restaurant_hotline, tools_get_hotline)
        self.assertTrue(callable(find_order_by_code))
        self.assertTrue(callable(AccountRegistrationService.register_user))
        self.assertTrue(callable(DeliveryAddressService.delete_address))
        self.assertTrue(callable(TelegramWebhookService.process_update))
        for module_name in (
            'support.http',
            'support.streaming',
            'support.agent',
            'support.agent.client.agent',
            'support.agent.client.context',
            'support.agent.client.retry',
            'support.agent.client.stream_parser',
            'support.agent.tools.cart_order_tools',
            'support.agent.tools.common',
            'support.agent.tools.menu_tools',
            'support.agent.tools.schemas',
            'support.agent.tools.support_tools',
            'support.agent.tools.vision_tools',
        ):
            self.assertIsNotNone(importlib.import_module(module_name))

    def test_gemini_circuit_breaker_handles_cache_errors_but_does_not_swallow_bugs(self) -> None:
        from support.agent.gemini import CB_STATE_CLOSED, GeminiCircuitBreaker

        with patch('support.agent.gemini.cache.get', side_effect=OSError('redis down')):
            self.assertEqual(GeminiCircuitBreaker.get_state(), CB_STATE_CLOSED)

        with (
            patch('support.agent.gemini.cache.get', side_effect=ZeroDivisionError('bug')),
            self.assertRaises(ZeroDivisionError),
        ):
            GeminiCircuitBreaker.get_state()

    def test_agent_client_retry_honors_patched_random_and_sleep(self) -> None:
        from support.agent.client import GeminiSupportAgent

        class _RateLimitError(Exception):
            status_code = 429

        agent = GeminiSupportAgent(api_key='test-key')
        calls = 0

        async def flaky() -> str:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise _RateLimitError('429 rate limited')
            return 'ok'

        mock_rng = MagicMock()
        mock_rng.uniform.return_value = 0.25
        with (
            patch('support.agent.client._SYSTEM_RANDOM', mock_rng),
            patch('support.agent.client.asyncio.sleep', new_callable=AsyncMock) as mock_sleep,
        ):
            result = asyncio.run(agent._call_with_retry(flaky))

        self.assertEqual(result, 'ok')
        mock_rng.uniform.assert_called_once()
        mock_sleep.assert_awaited_once_with(2.25)
