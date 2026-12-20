import json
from datetime import datetime, timedelta
from decimal import Decimal
from unittest.mock import patch
from zoneinfo import ZoneInfo

from accounts.models import Role
from asgiref.sync import sync_to_async
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.core.exceptions import SynchronousOnlyOperation
from django.db import DatabaseError, connection, transaction
from django.template import Context, Template
from django.test import AsyncClient, Client, RequestFactory, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from django.utils.functional import SimpleLazyObject
from orders.context_processors import LazyValue
from orders.models import Order, OrderStatus
from orders.selectors import ACTIVE_TRACKING_ORDER_STATUSES, get_active_order_for_user
from redis.exceptions import ConnectionError as RedisConnectionError
from support.models import FAQKnowledge
from support.selectors import get_grouped_active_faqs

from menu.context_processors import (
    NAV_CACHE_KEY,
    NAV_CACHE_TTL_SEC,
    invalidate_navigation_cache,
    navigation_context,
)
from menu.models import Category, Dish, Promotion, PromoType
from menu.selectors import (
    PROMOTIONS_CATEGORY_SLUG,
    get_active_promotions,
    get_delivery_page_context,
    get_home_page_context,
    get_kitchen_status,
    serialize_catalog_promotions,
)
from menu.signals import _schedule_nav_cache_invalidation_m2m

User = get_user_model()


class NavigationContextAndSelectorsTest(TestCase):
    def setUp(self) -> None:
        super().setUp()
        cache.clear()
        self.factory = RequestFactory()
        self.client = Client()

        self.cat_pizza = Category.objects.create(
            name='Піца',
            slug='pizza',
            display_order=1,
            is_active=True,
        )
        self.cat_sushi = Category.objects.create(
            name='Суші та Роли',
            slug='sushi-rolls',
            display_order=2,
            is_active=True,
        )
        self.cat_inactive = Category.objects.create(
            name='Архівне меню',
            slug='archived-menu',
            display_order=3,
            is_active=False,
        )

        self.pizza_dish = Dish.objects.create(
            category=self.cat_pizza,
            title='Маргарита',
            slug='margherita-nav',
            price=Decimal('290.00'),
            weight_grams=420,
            is_available=True,
        )
        self.pizza_unavailable = Dish.objects.create(
            category=self.cat_pizza,
            title='Піца у стоп-листі',
            slug='stoplist-pizza-nav',
            price=Decimal('340.00'),
            weight_grams=430,
            is_available=False,
        )
        self.sushi_dish = Dish.objects.create(
            category=self.cat_sushi,
            title='Філадельфія Класік',
            slug='philadelphia-nav',
            price=Decimal('360.00'),
            weight_grams=280,
            is_available=True,
        )
        self.inactive_cat_dish = Dish.objects.create(
            category=self.cat_inactive,
            title='Архівна страва',
            slug='archived-dish-nav',
            price=Decimal('210.00'),
            weight_grams=300,
            is_available=True,
        )

        self.active_promo = Promotion.objects.create(
            title='Знижка 15% на все меню',
            slug='promo-15-all-nav',
            description='Весняна пропозиція',
            promo_type=PromoType.PERCENT,
            discount_value=Decimal('15.00'),
            min_order_amount=Decimal('500.00'),
            is_active=True,
        )
        self.inactive_promo = Promotion.objects.create(
            title='Неактивна акція',
            slug='promo-inactive-nav',
            promo_type=PromoType.FIXED_AMOUNT,
            discount_value=Decimal('50.00'),
            is_active=False,
        )
        self.expired_promo = Promotion.objects.create(
            title='Завершена акція',
            slug='promo-expired-nav',
            promo_type=PromoType.FIXED_AMOUNT,
            discount_value=Decimal('70.00'),
            is_active=True,
            ends_at=timezone.now() - timedelta(hours=2),
        )

        self.customer = User.objects.create_user(
            email='customer_nav@example.com',
            password='password123',
            role=Role.CUSTOMER,
            phone='+380501112233',
        )
        self.other_customer = User.objects.create_user(
            email='other_customer_nav@example.com',
            password='password123',
            role=Role.CUSTOMER,
            phone='+380509998877',
        )
        self.courier = User.objects.create_user(
            email='courier_nav@example.com',
            password='password123',
            role=Role.COURIER,
            phone='+380504445566',
        )
        self.admin_user = User.objects.create_user(
            email='admin_nav@example.com',
            password='password123',
            role=Role.RESTAURANT_ADMIN,
            is_staff=True,
            phone='+380507778899',
        )
        cache.clear()

    def tearDown(self) -> None:
        cache.clear()
        super().tearDown()

    def _make_request(self, user: object | None = None):
        request = self.factory.get('/')
        request.user = user if user is not None else AnonymousUser()
        return request

    def _create_order(self, *, user: object, status: str) -> Order:
        return Order.objects.create(
            user=user,
            customer_name='Тестовий Клієнт',
            customer_phone='+380501112233',
            delivery_address='вул. Хрещатик, 1',
            total_amount=Decimal('520.00'),
            status=status,
        )

    def test_nav_payload_populates_cache_and_subsequent_requests_use_zero_queries(self) -> None:
        self.assertEqual(NAV_CACHE_KEY, 'menu:nav_payload:v1')
        self.assertEqual(NAV_CACHE_TTL_SEC, 300)
        self.assertIsNone(cache.get(NAV_CACHE_KEY))

        req1 = self._make_request()
        ctx1 = navigation_context(req1)
        self.assertIsInstance(ctx1['nav_categories'], LazyValue)
        self.assertIsInstance(ctx1['nav_active_promotions_count'], LazyValue)
        self.assertIsInstance(ctx1['nav_active_order'], LazyValue)
        self.assertIsInstance(ctx1['nav_can_view_order_list'], LazyValue)

        categories = list(ctx1['nav_categories'])
        promo_count = int(ctx1['nav_active_promotions_count'])

        self.assertEqual(
            categories,
            [
                {
                    'id': self.cat_pizza.id,
                    'name': 'Піца',
                    'slug': 'pizza',
                    'url': '/menu/pizza/',
                    'dish_count': 1,
                },
                {
                    'id': self.cat_sushi.id,
                    'name': 'Суші та Роли',
                    'slug': 'sushi-rolls',
                    'url': '/menu/sushi-rolls/',
                    'dish_count': 1,
                },
            ],
        )
        self.assertEqual(promo_count, 1)

        cached = cache.get(NAV_CACHE_KEY)
        self.assertIsInstance(cached, dict)
        self.assertEqual(cached['categories'], categories)
        self.assertEqual(cached['active_promotions_count'], 1)
        self.assertNotIn('active_order', cached)

        req2 = self._make_request()
        ctx2 = navigation_context(req2)
        with self.assertNumQueries(0):
            self.assertEqual(list(ctx2['nav_categories']), categories)
            self.assertEqual(int(ctx2['nav_active_promotions_count']), 1)

    def test_nav_payload_request_level_memoization_avoids_repeated_cache_hits(self) -> None:
        req = self._make_request()
        ctx = navigation_context(req)
        self.assertEqual(len(ctx['nav_categories']), 2)

        with patch('menu.context_processors.cache.get') as mock_cache_get:
            self.assertEqual(int(ctx['nav_active_promotions_count']), 1)
            self.assertEqual(len(ctx['nav_categories']), 2)
            mock_cache_get.assert_not_called()

    def test_signals_invalidate_nav_cache_on_category_dish_promotion_and_m2m_commit(self) -> None:
        def _warm_cache() -> dict:
            req = self._make_request()
            ctx = navigation_context(req)
            _ = list(ctx['nav_categories'])
            cached_payload = cache.get(NAV_CACHE_KEY)
            self.assertIsNotNone(cached_payload)
            return cached_payload

        _warm_cache()
        with self.captureOnCommitCallbacks(execute=True):
            new_cat = Category.objects.create(
                name='Напої',
                slug='drinks',
                display_order=4,
                is_active=True,
            )
        self.assertIsNone(cache.get(NAV_CACHE_KEY))

        payload_after_cat = _warm_cache()
        self.assertIn('drinks', [c['slug'] for c in payload_after_cat['categories']])

        with self.captureOnCommitCallbacks(execute=True):
            new_cat.is_active = False
            new_cat.save(update_fields=['is_active'])
        self.assertIsNone(cache.get(NAV_CACHE_KEY))

        payload_after_hide = _warm_cache()
        self.assertNotIn('drinks', [c['slug'] for c in payload_after_hide['categories']])

        with self.captureOnCommitCallbacks(execute=True):
            self.pizza_unavailable.is_available = True
            self.pizza_unavailable.save(update_fields=['is_available'])
        self.assertIsNone(cache.get(NAV_CACHE_KEY))

        payload_after_dish = _warm_cache()
        pizza_entry = next(c for c in payload_after_dish['categories'] if c['slug'] == 'pizza')
        self.assertEqual(pizza_entry['dish_count'], 2)

        with self.captureOnCommitCallbacks(execute=True):
            promo_scoped = Promotion.objects.create(
                title='Знижка на суші',
                slug='promo-sushi-nav',
                promo_type=PromoType.PERCENT,
                discount_value=Decimal('10.00'),
                is_active=True,
            )
        self.assertIsNone(cache.get(NAV_CACHE_KEY))

        payload_after_promo = _warm_cache()
        self.assertEqual(payload_after_promo['active_promotions_count'], 2)

        with self.captureOnCommitCallbacks(execute=True):
            promo_scoped.applicable_categories.add(self.cat_inactive)
        self.assertIsNone(cache.get(NAV_CACHE_KEY))

        payload_after_m2m_cat = _warm_cache()
        self.assertEqual(payload_after_m2m_cat['active_promotions_count'], 1)

        with self.captureOnCommitCallbacks(execute=True):
            promo_scoped.applicable_dishes.add(self.sushi_dish)
        self.assertIsNone(cache.get(NAV_CACHE_KEY))

        payload_after_m2m_dish = _warm_cache()
        self.assertEqual(payload_after_m2m_dish['active_promotions_count'], 2)

        with self.captureOnCommitCallbacks(execute=True):
            promo_scoped.applicable_dishes.remove(self.sushi_dish)
        self.assertIsNone(cache.get(NAV_CACHE_KEY))

        _warm_cache()
        with self.captureOnCommitCallbacks(execute=True):
            promo_scoped.applicable_categories.clear()
        self.assertIsNone(cache.get(NAV_CACHE_KEY))

        _warm_cache()
        with self.captureOnCommitCallbacks(execute=True):
            _schedule_nav_cache_invalidation_m2m(action='pre_add')
        self.assertIsNotNone(cache.get(NAV_CACHE_KEY))

        with self.captureOnCommitCallbacks(execute=True):
            created_dish = Dish.objects.create(
                category=self.cat_sushi,
                title='Каліфорнія',
                slug='california-nav',
                price=Decimal('320.00'),
                weight_grams=260,
                is_available=True,
            )
        self.assertIsNone(cache.get(NAV_CACHE_KEY))

        _warm_cache()
        with self.captureOnCommitCallbacks(execute=True):
            created_dish.delete()
        self.assertIsNone(cache.get(NAV_CACHE_KEY))

        _warm_cache()
        with (
            self.assertRaises(RuntimeError),
            self.captureOnCommitCallbacks(execute=True),
            transaction.atomic(),
        ):
            Category.objects.create(
                name='Відкочена категорія',
                slug='rolled-back-cat',
                display_order=9,
                is_active=True,
            )
            raise RuntimeError('rollback test')
        self.assertIsNotNone(cache.get(NAV_CACHE_KEY))

        with self.captureOnCommitCallbacks(execute=True):
            promo_scoped.delete()
        self.assertIsNone(cache.get(NAV_CACHE_KEY))

        with self.captureOnCommitCallbacks(execute=True):
            new_cat.delete()
        self.assertIsNone(cache.get(NAV_CACHE_KEY))

    def test_cache_and_db_errors_handled_safely_without_poisoning_cache(self) -> None:
        with patch('menu.context_processors.cache.delete', side_effect=OSError('cache down')):
            invalidate_navigation_cache()

        with patch(
            'menu.context_processors.cache.delete',
            side_effect=RedisConnectionError('redis down'),
        ):
            invalidate_navigation_cache()

        with patch(
            'menu.context_processors.cache.delete',
            side_effect=SynchronousOnlyOperation('async cache'),
        ):
            invalidate_navigation_cache()

        cache.set(
            NAV_CACHE_KEY,
            {'categories': ['corrupted'], 'active_promotions_count': -5},
        )
        req_corrupted = self._make_request()
        ctx_corrupted = navigation_context(req_corrupted)
        self.assertEqual(len(ctx_corrupted['nav_categories']), 2)
        self.assertEqual(int(ctx_corrupted['nav_active_promotions_count']), 1)

        with (
            patch('menu.context_processors.cache.get', side_effect=RuntimeError('read err')),
            patch('menu.context_processors.cache.set', side_effect=OSError('write err')),
        ):
            req = self._make_request()
            ctx = navigation_context(req)
            self.assertEqual(len(ctx['nav_categories']), 2)
            self.assertEqual(int(ctx['nav_active_promotions_count']), 1)

        cache.clear()
        with patch(
            'menu.context_processors.Category.objects.filter',
            side_effect=SynchronousOnlyOperation('async context'),
        ):
            req = self._make_request()
            ctx = navigation_context(req)
            self.assertEqual(list(ctx['nav_categories']), [])
            self.assertEqual(int(ctx['nav_active_promotions_count']), 0)
        self.assertIsNone(cache.get(NAV_CACHE_KEY))

        with patch(
            'menu.context_processors.Category.objects.filter',
            side_effect=DatabaseError('db down'),
        ):
            req = self._make_request()
            ctx = navigation_context(req)
            self.assertEqual(list(ctx['nav_categories']), [])
            self.assertEqual(int(ctx['nav_active_promotions_count']), 0)
        self.assertIsNone(cache.get(NAV_CACHE_KEY))

    def test_nav_active_order_rbac_and_idor_isolation(self) -> None:
        self.assertEqual(
            ACTIVE_TRACKING_ORDER_STATUSES,
            (
                OrderStatus.PENDING,
                OrderStatus.PAID,
                OrderStatus.PREPARING,
                OrderStatus.ON_WAY,
            ),
        )
        self.assertIsNone(get_active_order_for_user(None))
        self.assertIsNone(get_active_order_for_user(AnonymousUser()))
        self.assertIsNone(get_active_order_for_user(User(email='unsaved_nav@example.com')))

        self._create_order(user=self.customer, status=OrderStatus.DELIVERED)
        self._create_order(user=self.customer, status=OrderStatus.CANCELLED)
        self.assertIsNone(get_active_order_for_user(self.customer))

        ctx_customer_none = navigation_context(self._make_request(self.customer))
        self.assertTrue(bool(ctx_customer_none['nav_can_view_order_list']))
        self.assertEqual(ctx_customer_none['nav_active_order'], None)

        older_active = self._create_order(user=self.customer, status=OrderStatus.PENDING)
        latest_active = self._create_order(user=self.customer, status=OrderStatus.ON_WAY)
        Order.objects.filter(pk=older_active.pk).update(
            created_at=timezone.now() - timedelta(minutes=20)
        )
        Order.objects.filter(pk=latest_active.pk).update(
            created_at=timezone.now() - timedelta(minutes=5)
        )
        other_order = self._create_order(user=self.other_customer, status=OrderStatus.PREPARING)
        Order.objects.filter(pk=other_order.pk).update(created_at=timezone.now())

        ctx_customer = navigation_context(self._make_request(self.customer))
        active_order_data = dict(ctx_customer['nav_active_order'])
        self.assertEqual(active_order_data['order_number'], latest_active.order_number)
        self.assertEqual(active_order_data['status'], OrderStatus.ON_WAY)
        self.assertEqual(active_order_data['status_display'], latest_active.get_status_display())
        self.assertEqual(
            active_order_data['url'],
            reverse('orders:tracking', kwargs={'order_number': latest_active.order_number}),
        )

        ctx_guest = navigation_context(self._make_request(AnonymousUser()))
        self.assertFalse(bool(ctx_guest['nav_can_view_order_list']))
        self.assertEqual(ctx_guest['nav_active_order'], None)

        self._create_order(user=self.courier, status=OrderStatus.PAID)
        ctx_courier = navigation_context(self._make_request(self.courier))
        self.assertFalse(bool(ctx_courier['nav_can_view_order_list']))
        self.assertEqual(ctx_courier['nav_active_order'], None)

        self._create_order(user=self.admin_user, status=OrderStatus.PREPARING)
        ctx_admin = navigation_context(self._make_request(self.admin_user))
        self.assertFalse(bool(ctx_admin['nav_can_view_order_list']))
        self.assertEqual(ctx_admin['nav_active_order'], None)

        with patch(
            'menu.context_processors.get_active_order_for_user',
            side_effect=SynchronousOnlyOperation('async'),
        ):
            ctx_async_err = navigation_context(self._make_request(self.customer))
            self.assertEqual(ctx_async_err['nav_active_order'], None)

        bad_code_order = Order(
            id=999999,
            order_number='BAD/SLASH',
            status=OrderStatus.PREPARING,
        )
        with patch(
            'menu.context_processors.get_active_order_for_user',
            return_value=bad_code_order,
        ):
            ctx_bad_code = navigation_context(self._make_request(self.customer))
            self.assertEqual(ctx_bad_code['nav_active_order'], None)

        superuser = User.objects.create_superuser(
            email='superuser_nav@example.com',
            password='password123',
        )
        super_order = self._create_order(user=superuser, status=OrderStatus.PAID)
        ctx_super = navigation_context(self._make_request(superuser))
        self.assertTrue(bool(ctx_super['nav_can_view_order_list']))
        self.assertEqual(dict(ctx_super['nav_active_order'])['order_number'], super_order.order_number)

    def test_kitchen_status_and_delivery_page_context_respect_settings_and_timezone(self) -> None:
        kyiv_tz = ZoneInfo('Europe/Kyiv')

        open_dt = datetime(2026, 6, 15, 14, 30, tzinfo=kyiv_tz)
        with patch('menu.selectors.timezone.localtime', return_value=open_dt):
            status = get_kitchen_status()
            self.assertTrue(status['is_open'])
            self.assertEqual(status['start_hour'], 10)
            self.assertEqual(status['end_hour'], 22)
            self.assertEqual(status['working_hours_label'], '10:00 — 22:00')
            self.assertEqual(status['open_hour_label'], '10:00')

            nav_ctx = navigation_context(self._make_request())
            self.assertTrue(nav_ctx['nav_kitchen_is_open'])
            self.assertEqual(nav_ctx['nav_working_hours_label'], '10:00 — 22:00')
            self.assertEqual(nav_ctx['nav_open_hour_label'], '10:00')

            home_ctx = get_home_page_context()
            self.assertTrue(home_ctx['kitchen_is_open'])

        closed_dt = datetime(2026, 6, 15, 22, 15, tzinfo=kyiv_tz)
        with patch('menu.selectors.timezone.localtime', return_value=closed_dt):
            status_closed = get_kitchen_status()
            self.assertFalse(status_closed['is_open'])
            self.assertFalse(get_home_page_context()['kitchen_is_open'])

        with (
            override_settings(
                SUPPORT_WORK_START_HOUR=9,
                SUPPORT_WORK_END_HOUR=23,
                MIN_ORDER_AMOUNT=Decimal('250.00'),
                FREE_DELIVERY_THRESHOLD=Decimal('750.00'),
                DELIVERY_FEE=Decimal('90.00'),
                RESTAURANT_ADDRESS='вул. Тестова, 10, Київ',
                RESTAURANT_HOTLINE='+380 44 999 00 11',
            ),
            patch('menu.selectors.timezone.localtime', return_value=closed_dt),
        ):
            delivery_ctx = get_delivery_page_context()
            self.assertTrue(delivery_ctx['kitchen_status']['is_open'])
            self.assertEqual(delivery_ctx['kitchen_status']['working_hours_label'], '09:00 — 23:00')
            self.assertEqual(delivery_ctx['kitchen_status']['open_hour_label'], '09:00')
            self.assertEqual(delivery_ctx['min_order_amount'], Decimal('250.00'))
            self.assertEqual(delivery_ctx['free_delivery_threshold'], Decimal('750.00'))
            self.assertEqual(delivery_ctx['delivery_fee'], Decimal('90.00'))
            self.assertEqual(delivery_ctx['restaurant_address'], 'вул. Тестова, 10, Київ')
            self.assertEqual(delivery_ctx['restaurant_hotline'], '+380 44 999 00 11')
            self.assertEqual(len(delivery_ctx['delivery_districts']), 6)
            self.assertEqual(delivery_ctx['delivery_districts'][0]['fee'], '90 ₴')
            self.assertEqual(delivery_ctx['delivery_districts'][0]['free_from'], '750 ₴')
            parsed_districts = json.loads(delivery_ctx['delivery_districts_json'])
            self.assertEqual(len(parsed_districts), 6)

        with (
            override_settings(
                SUPPORT_WORK_START_HOUR=False,
                SUPPORT_WORK_END_HOUR=True,
            ),
            patch('menu.selectors.timezone.localtime', return_value=open_dt),
        ):
            status_bool_guard = get_kitchen_status()
            self.assertEqual(status_bool_guard['start_hour'], 10)
            self.assertEqual(status_bool_guard['end_hour'], 22)
            self.assertEqual(status_bool_guard['working_hours_label'], '10:00 — 22:00')

        with patch(
            'support.selectors.get_grouped_active_faqs',
            side_effect=DatabaseError('faq db error'),
        ):
            delivery_ctx_fallback = get_delivery_page_context()
            self.assertEqual(delivery_ctx_fallback['faq_groups'], [])

    def test_get_grouped_active_faqs_groups_excludes_inactive_and_defers_embedding(self) -> None:
        faq_general_explicit = FAQKnowledge.objects.create(
            question='Чи є програма лояльності?',
            answer='Так, накопичувальні бонуси.',
            category='Загальні питання',
            is_active=True,
        )
        faq_deliv_1 = FAQKnowledge.objects.create(
            question='Скільки триває доставка?',
            answer='25–45 хвилин.',
            category='Доставка',
            is_active=True,
        )
        faq_deliv_2 = FAQKnowledge.objects.create(
            question='Чи є безкоштовна доставка?',
            answer='Так, від 500 грн.',
            category=' Доставка ',
            is_active=True,
        )
        faq_uncat = FAQKnowledge.objects.create(
            question='Чи працюєте у вихідні?',
            answer='Так, щодня.',
            category='',
            is_active=True,
        )
        faq_whitespace = FAQKnowledge.objects.create(
            question='Як звʼязатись?',
            answer='Через гарячу лінію або чат.',
            category='   ',
            is_active=True,
        )
        FAQKnowledge.objects.create(
            question='Приховане питання',
            answer='Не показувати.',
            category='Доставка',
            is_active=False,
        )

        with CaptureQueriesContext(connection) as captured:
            groups = get_grouped_active_faqs()

        self.assertEqual(len(captured), 1)
        self.assertNotIn('embedding', captured[0]['sql'].lower())

        self.assertEqual([g['category'] for g in groups], ['Доставка', 'Загальні питання'])
        by_cat = {g['category']: g['items'] for g in groups}
        self.assertEqual(
            [item['id'] for item in by_cat['Доставка']],
            [faq_deliv_1.id, faq_deliv_2.id],
        )
        self.assertEqual(
            [item['id'] for item in by_cat['Загальні питання']],
            [faq_general_explicit.id, faq_uncat.id, faq_whitespace.id],
        )

    def test_serialize_catalog_promotions_generates_cta_url_and_cta_label(self) -> None:
        promo_one_cat = Promotion.objects.create(
            title='Тільки піца -10%',
            slug='promo-one-cat-nav',
            promo_type=PromoType.PERCENT,
            discount_value=Decimal('10.00'),
            is_active=True,
        )
        promo_one_cat.applicable_categories.set([self.cat_pizza, self.cat_inactive])

        promo_one_dish = Promotion.objects.create(
            title='Знижка на Філадельфію',
            slug='promo-one-dish-nav',
            promo_type=PromoType.FIXED_AMOUNT,
            discount_value=Decimal('40.00'),
            is_active=True,
        )
        promo_one_dish.applicable_dishes.set([self.sushi_dish, self.pizza_unavailable])

        promo_two_cats = Promotion.objects.create(
            title='Піца та суші',
            slug='promo-two-cats-nav',
            promo_type=PromoType.PERCENT,
            discount_value=Decimal('12.00'),
            is_active=True,
        )
        promo_two_cats.applicable_categories.set([self.cat_pizza, self.cat_sushi])

        promo_mixed = Promotion.objects.create(
            title='Категорія + страва',
            slug='promo-mixed-nav',
            promo_type=PromoType.PERCENT,
            discount_value=Decimal('8.00'),
            is_active=True,
        )
        promo_mixed.applicable_categories.set([self.cat_pizza])
        promo_mixed.applicable_dishes.set([self.sushi_dish])

        with CaptureQueriesContext(connection) as promo_queries:
            active_promos = get_active_promotions()
        for q in promo_queries:
            self.assertNotIn('embedding', q['sql'].lower())

        serialized = serialize_catalog_promotions(active_promos)
        by_id = {card['id']: card for card in serialized}

        self.assertEqual(by_id[self.active_promo.id]['cta_url'], f'/menu/{PROMOTIONS_CATEGORY_SLUG}/')
        self.assertEqual(by_id[self.active_promo.id]['cta_label'], 'Дивитися акційні страви')

        self.assertEqual(by_id[promo_one_cat.id]['cta_url'], '/menu/pizza/')
        self.assertEqual(by_id[promo_one_cat.id]['cta_label'], 'Перейти до «Піца»')

        self.assertEqual(by_id[promo_one_dish.id]['cta_url'], self.sushi_dish.get_absolute_url())
        self.assertEqual(by_id[promo_one_dish.id]['cta_label'], 'Перейти до страви')

        self.assertEqual(by_id[promo_two_cats.id]['cta_url'], f'/menu/{PROMOTIONS_CATEGORY_SLUG}/')
        self.assertEqual(by_id[promo_two_cats.id]['cta_label'], 'Дивитися акційні страви')

        self.assertEqual(by_id[promo_mixed.id]['cta_url'], f'/menu/{PROMOTIONS_CATEGORY_SLUG}/')
        self.assertEqual(by_id[promo_mixed.id]['cta_label'], 'Дивитися акційні страви')

    def test_lazy_values_render_cleanly_in_django_templates(self) -> None:
        template = Template(
            '{% if nav_active_order %}ORDER:{{ nav_active_order.url }}|{{ nav_active_order.order_number }}'
            '{% else %}NO_ORDER{% endif %};'
            '{% if nav_can_view_order_list %}CAN_VIEW{% else %}NO_VIEW{% endif %};'
            '{% if nav_active_promotions_count > 0 %}PROMOS:{{ nav_active_promotions_count }}'
            '{% else %}NO_PROMOS{% endif %};'
            '{% for c in nav_categories %}[{{ c.slug }}:{{ c.dish_count }}]{% endfor %}'
        )

        guest_ctx = navigation_context(self._make_request(AnonymousUser()))
        rendered_guest = template.render(Context(guest_ctx))
        self.assertEqual(
            rendered_guest,
            'NO_ORDER;NO_VIEW;PROMOS:1;[pizza:1][sushi-rolls:1]',
        )

        active_order = self._create_order(user=self.customer, status=OrderStatus.PREPARING)
        customer_ctx = navigation_context(self._make_request(self.customer))
        rendered_customer = template.render(Context(customer_ctx))
        expected_url = reverse('orders:tracking', kwargs={'order_number': active_order.order_number})
        self.assertEqual(
            rendered_customer,
            f'ORDER:{expected_url}|{active_order.order_number};CAN_VIEW;PROMOS:1;[pizza:1][sushi-rolls:1]',
        )

    async def test_async_client_renders_home_and_menu_without_synchronous_only_error(self) -> None:
        cache.clear()
        direct_async_ctx = navigation_context(self._make_request(AnonymousUser()))
        self.assertEqual(list(direct_async_ctx['nav_categories']), [])
        self.assertEqual(int(direct_async_ctx['nav_active_promotions_count']), 0)
        self.assertIs(bool(direct_async_ctx['nav_can_view_order_list']), False)
        self.assertEqual(direct_async_ctx['nav_active_order'], None)
        self.assertIsNone(cache.get(NAV_CACHE_KEY))

        async_client = AsyncClient()
        for url in (reverse('home'), reverse('menu:catalog')):
            response = await async_client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertIn('nav_categories', response.context)
            self.assertIn('nav_active_promotions_count', response.context)
            self.assertIn('nav_kitchen_is_open', response.context)
            self.assertIn('nav_working_hours_label', response.context)
            self.assertIn('nav_open_hour_label', response.context)
            self.assertIn('nav_active_order', response.context)
            self.assertIn('nav_can_view_order_list', response.context)
            self.assertEqual(
                [c['slug'] for c in response.context['nav_categories']],
                ['pizza', 'sushi-rolls'],
            )
            self.assertEqual(int(response.context['nav_active_promotions_count']), 1)
            self.assertIs(bool(response.context['nav_can_view_order_list']), False)
            self.assertEqual(response.context['nav_active_order'], None)

        active_order = await sync_to_async(self._create_order)(
            user=self.customer,
            status=OrderStatus.ON_WAY,
        )
        await async_client.aforce_login(self.customer)
        auth_resp = await async_client.get(reverse('home'))
        self.assertEqual(auth_resp.status_code, 200)

        def _evaluate_in_sync_render(ctx: object) -> tuple[list[dict], int, bool, dict | None]:
            active = ctx['nav_active_order']
            return (
                list(ctx['nav_categories']),
                int(ctx['nav_active_promotions_count']),
                bool(ctx['nav_can_view_order_list']),
                dict(active) if active else None,
            )

        cats, promos, can_view, active_data = await sync_to_async(_evaluate_in_sync_render)(
            auth_resp.context
        )
        self.assertEqual([c['slug'] for c in cats], ['pizza', 'sushi-rolls'])
        self.assertEqual(promos, 1)
        self.assertTrue(can_view)
        self.assertIsNotNone(active_data)
        self.assertEqual(active_data['order_number'], active_order.order_number)

        def _raise_sync_only() -> object:
            raise SynchronousOnlyOperation('lazy user load in async context')

        lazy_req = self.factory.get('/')
        lazy_req.user = SimpleLazyObject(_raise_sync_only)
        lazy_ctx = navigation_context(lazy_req)
        self.assertIs(bool(lazy_ctx['nav_can_view_order_list']), False)
        self.assertEqual(lazy_ctx['nav_active_order'], None)
