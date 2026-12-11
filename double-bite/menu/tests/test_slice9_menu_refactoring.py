from datetime import datetime
from decimal import Decimal
from unittest.mock import patch
from zoneinfo import ZoneInfo

from config.constants import calculate_free_delivery_progress
from django.test import TestCase, override_settings

from menu.models import Category, transliterate_to_ascii
from menu.selectors import (
    DEFAULT_COLLECTIONS_DATA,
    DEFAULT_HERO_DISHES,
    PROMOTIONS_CATEGORY_SLUG,
    SORT_OPTIONS,
    get_active_category_by_slug,
    get_home_page_context,
)
from menu.slugs import transliterate_to_ascii as slugs_transliterate


class Slice9MenuRefactoringTest(TestCase):
    def test_slug_transliteration_reexport_matches_module(self) -> None:
        self.assertIs(transliterate_to_ascii, slugs_transliterate)
        self.assertEqual(transliterate_to_ascii('Піца Маргарита'), 'Pitsa Marharyta')

    def test_get_active_category_by_slug_respects_is_active(self) -> None:
        active = Category.objects.create(name='Активна', slug='active-cat-s9', is_active=True)
        Category.objects.create(name='Неактивна', slug='inactive-cat-s9', is_active=False)
        self.assertEqual(get_active_category_by_slug('active-cat-s9'), active)
        self.assertIsNone(get_active_category_by_slug('inactive-cat-s9'))
        self.assertIsNone(get_active_category_by_slug('   '))

    def test_home_context_include_delivery_progress_flag_and_working_hours(self) -> None:
        ctx_without = get_home_page_context(include_delivery_progress=False)
        for key in (
            'meets_free_delivery',
            'free_delivery_remaining',
            'free_delivery_percent',
            'free_delivery_threshold',
        ):
            self.assertNotIn(key, ctx_without)

        ctx_with = get_home_page_context(total_amount=Decimal('250.00'))
        self.assertIn('meets_free_delivery', ctx_with)
        self.assertFalse(ctx_with['meets_free_delivery'])
        self.assertEqual(ctx_with['free_delivery_percent'], 50)

        custom_dt = datetime(2026, 6, 1, 9, 30, tzinfo=ZoneInfo('Europe/Kyiv'))
        with (
            override_settings(SUPPORT_WORK_START_HOUR=9, SUPPORT_WORK_END_HOUR=21),
            patch('menu.selectors.timezone.localtime', return_value=custom_dt),
        ):
            self.assertTrue(get_home_page_context()['kitchen_is_open'])

        with (
            override_settings(SUPPORT_WORK_START_HOUR=10, SUPPORT_WORK_END_HOUR=21),
            patch('menu.selectors.timezone.localtime', return_value=custom_dt),
        ):
            self.assertFalse(get_home_page_context()['kitchen_is_open'])

    def test_shared_free_delivery_progress_helper_edge_cases(self) -> None:
        self.assertEqual(
            calculate_free_delivery_progress(Decimal('0.00'), Decimal('500.00')),
            (False, Decimal('500.00'), 0),
        )
        self.assertEqual(
            calculate_free_delivery_progress(Decimal('500.00'), Decimal('500.00')),
            (True, Decimal('0.00'), 100),
        )
        self.assertEqual(
            calculate_free_delivery_progress(Decimal('100.00'), Decimal('0.00')),
            (True, Decimal('0.00'), 100),
        )
        self.assertEqual(PROMOTIONS_CATEGORY_SLUG, 'promotions')
        self.assertIn('default', SORT_OPTIONS)
        self.assertGreaterEqual(len(DEFAULT_HERO_DISHES), 1)
        self.assertGreaterEqual(len(DEFAULT_COLLECTIONS_DATA), 1)
