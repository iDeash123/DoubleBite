import json
import re
from datetime import datetime
from decimal import Decimal
from unittest.mock import patch
from zoneinfo import ZoneInfo

from asgiref.sync import sync_to_async
from config.constants import (
    DEFAULT_DELIVERY_FEE,
    DEFAULT_FREE_DELIVERY_THRESHOLD,
    DEFAULT_MIN_ORDER_AMOUNT,
    DEFAULT_RESTAURANT_ADDRESS,
    DEFAULT_RESTAURANT_HOTLINE,
)
from django.core.exceptions import SynchronousOnlyOperation
from django.db import DatabaseError
from django.test import AsyncClient, Client, TestCase, override_settings
from django.urls import resolve, reverse
from support.models import FAQKnowledge

from menu.models import Category, Dish, Promotion, PromoType
from menu.selectors import get_delivery_page_context
from menu.views import AboutPageView, DeliveryPageView

_FORBIDDEN_PROVIDER_RE = re.compile(r'\b(?:gemini|mistral|llm|gpt)\b', re.IGNORECASE)


class StaticPagesAndPromotionsCTATest(TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = Client()

    def test_delivery_and_about_urls_resolve_to_expected_views(self) -> None:
        delivery_url = reverse('delivery')
        about_url = reverse('about')
        self.assertEqual(delivery_url, '/delivery/')
        self.assertEqual(about_url, '/about/')
        self.assertIs(resolve(delivery_url).func.view_class, DeliveryPageView)
        self.assertIs(resolve(about_url).func.view_class, AboutPageView)

    def test_delivery_page_renders_settings_metrics_districts_payment_and_contacts(self) -> None:
        kyiv_tz = ZoneInfo('Europe/Kyiv')
        open_dt = datetime(2026, 6, 15, 13, 0, tzinfo=kyiv_tz)
        closed_dt = datetime(2026, 6, 15, 23, 30, tzinfo=kyiv_tz)

        with (
            override_settings(
                DELIVERY_FEE=Decimal('95.00'),
                FREE_DELIVERY_THRESHOLD=Decimal('850.00'),
                MIN_ORDER_AMOUNT=Decimal('220.00'),
                RESTAURANT_ADDRESS='вул. Рейтарська, 15, Київ',
                RESTAURANT_HOTLINE='+380 44 555 12 34',
                SUPPORT_WORK_START_HOUR=9,
                SUPPORT_WORK_END_HOUR=23,
            ),
            patch('menu.selectors.timezone.localtime', return_value=open_dt),
        ):
            response = self.client.get(reverse('delivery'))

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'pages/delivery.html')
        html = response.content.decode('utf-8')

        self.assertIn('Доставка, оплата та відповіді на питання', html)
        self.assertIn('95 ₴', html)
        self.assertIn('850 ₴', html)
        self.assertIn('220 ₴', html)
        self.assertIn('09:00 — 23:00', html)
        self.assertIn('Відкрито', html)
        self.assertIn('вул. Рейтарська, 15, Київ', html)
        self.assertIn('+380 44 555 12 34', html)
        self.assertIn('href="tel:+380445551234"', html)
        self.assertIn('role="tabpanel"', html)
        self.assertIn('aria-controls="delivery-district-panel"', html)

        for district_name in (
            'Печерський',
            'Шевченківський',
            'Подільський',
            'Оболонський',
            'Голосіївський',
            'Лівий берег',
        ):
            self.assertIn(district_name, html)

        districts_match = re.search(
            r'<script id="delivery-districts-data" type="application/json">(.*?)</script>',
            html,
            re.DOTALL,
        )
        self.assertIsNotNone(districts_match)
        districts_data = json.loads(districts_match.group(1).strip())
        self.assertEqual(len(districts_data), 6)
        self.assertEqual(districts_data[0]['fee'], '95 ₴')
        self.assertEqual(districts_data[0]['free_from'], '850 ₴')

        self.assertIn('Stripe', html)
        self.assertIn('Apple Pay', html)
        self.assertIn('Google Pay', html)
        self.assertIn('Термінал курʼєру', html)
        self.assertIn('Готівкою курʼєру', html)
        self.assertIn(f'href="{reverse("orders:order_lookup")}"', html)
        self.assertIn('open-ai-chat', html)

        self.assertNotIn('+68.4°C', html)
        self.assertNotIn('Double Bite Sensor', html)
        self.assertIsNone(_FORBIDDEN_PROVIDER_RE.search(html))
        self.assertNotIn('onclick=', html.lower())
        self.assertNotIn('onchange=', html.lower())
        self.assertIn('delivery_districts_json', response.context)
        self.assertEqual(len(json.loads(response.context['delivery_districts_json'])), 6)
        for script_attrs in re.findall(r'<script\b([^>]*)>', html, re.IGNORECASE):
            lowered = script_attrs.lower()
            self.assertTrue(
                'src=' in lowered or 'type="application/json"' in lowered or 'nonce=' in lowered,
                f'Inline script without nonce/json type on /delivery/: <script{script_attrs}>',
            )

        with (
            override_settings(
                SUPPORT_WORK_START_HOUR=9,
                SUPPORT_WORK_END_HOUR=23,
            ),
            patch('menu.selectors.timezone.localtime', return_value=closed_dt),
        ):
            closed_resp = self.client.get(reverse('delivery'))
        closed_html = closed_resp.content.decode('utf-8')
        self.assertIn('Передзамовлення', closed_html)
        self.assertIn('09:00', closed_html)

    def test_delivery_page_renders_active_faqs_hides_inactive_and_emits_json_ld(self) -> None:
        FAQKnowledge.objects.create(
            question='Чи доставляєте ви на Лівий берег?',
            answer='Так, доставка на Лівий берег триває 40–50 хвилин.',
            category='Доставка',
            is_active=True,
        )
        FAQKnowledge.objects.create(
            question='Як оплатити через Apple Pay & "Google Pay" </script>?',
            answer='Оберіть онлайн-оплату Stripe під час оформлення.',
            category='',
            is_active=True,
        )
        FAQKnowledge.objects.create(
            question='Приховане службове питання',
            answer='Ця відповідь не повинна відображатися клієнтам.',
            category='Доставка',
            is_active=False,
        )

        response = self.client.get(reverse('delivery'))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode('utf-8')

        self.assertIn('<details', html)
        self.assertIn('<summary', html)
        self.assertIn('[&::-webkit-details-marker]:hidden', html)
        self.assertIn('Чи доставляєте ви на Лівий берег?', html)
        self.assertIn('Загальні питання', html)
        self.assertNotIn('Приховане службове питання', html)
        self.assertNotIn('Ця відповідь не повинна відображатися клієнтам.', html)

        match = re.search(
            r'<script id="faq-ld-json" type="application/json">(.*?)</script>',
            html,
            re.DOTALL,
        )
        self.assertIsNotNone(match)
        data = json.loads(match.group(1).strip())
        self.assertEqual(data['@context'], 'https://schema.org')
        self.assertEqual(data['@type'], 'FAQPage')
        self.assertEqual(len(data['mainEntity']), 2)
        questions = [entry['name'] for entry in data['mainEntity']]
        self.assertIn('Чи доставляєте ви на Лівий берег?', questions)
        self.assertIn('Як оплатити через Apple Pay & "Google Pay" </script>?', questions)
        self.assertNotIn('Приховане службове питання', questions)

    def test_delivery_page_empty_faq_shows_fallback_and_omits_json_ld(self) -> None:
        FAQKnowledge.objects.create(
            question='Неактивне питання',
            answer='Не показувати.',
            category='Оплата',
            is_active=False,
        )

        response = self.client.get(reverse('delivery'))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode('utf-8')

        self.assertNotIn('id="faq-ld-json"', html)
        self.assertNotIn('Неактивне питання', html)
        self.assertIn('Запитати AI-консьєржа', html)

    def test_delivery_page_handles_faq_database_and_async_errors_and_settings_fallbacks(self) -> None:
        with patch(
            'support.selectors.get_grouped_active_faqs',
            side_effect=DatabaseError('simulated db failure'),
        ):
            response = self.client.get(reverse('delivery'))

        self.assertEqual(response.status_code, 200)
        html = response.content.decode('utf-8')
        self.assertNotIn('id="faq-ld-json"', html)
        self.assertIn('Запитати AI-консьєржа', html)

        with patch(
            'support.selectors.get_grouped_active_faqs',
            side_effect=SynchronousOnlyOperation('simulated async orm access'),
        ):
            ctx_async_err = get_delivery_page_context()
        self.assertEqual(ctx_async_err['faq_groups'], [])
        self.assertIsNone(ctx_async_err['faq_json_ld'])

        with override_settings(
            MIN_ORDER_AMOUNT=None,
            FREE_DELIVERY_THRESHOLD='invalid',
            DELIVERY_FEE=None,
            RESTAURANT_ADDRESS='   ',
            RESTAURANT_HOTLINE='  ',
        ):
            ctx_defaults = get_delivery_page_context()
        self.assertEqual(ctx_defaults['min_order_amount'], DEFAULT_MIN_ORDER_AMOUNT)
        self.assertEqual(ctx_defaults['free_delivery_threshold'], DEFAULT_FREE_DELIVERY_THRESHOLD)
        self.assertEqual(ctx_defaults['delivery_fee'], DEFAULT_DELIVERY_FEE)
        self.assertEqual(ctx_defaults['restaurant_address'], DEFAULT_RESTAURANT_ADDRESS)
        self.assertEqual(ctx_defaults['restaurant_hotline'], DEFAULT_RESTAURANT_HOTLINE)

    def test_about_page_renders_all_seven_images_map_manifesto_and_ctas(self) -> None:
        response = self.client.get(reverse('about'))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'pages/about.html')
        html = response.content.decode('utf-8')

        self.assertIn('Про Double Bite', html)
        self.assertIn('ТРИ ФУНДАМЕНТАЛЬНИХ', html)
        self.assertIn('transparencyMap()', html)
        self.assertIn('INGREDIENT TRANSPARENCY MAP', html)

        for img_name in (
            'pillar-forms.jpg',
            'pillar-ingredients.jpg',
            'pillar-proportions.jpg',
            'origin-beef.jpg',
            'origin-flour.jpg',
            'origin-salmon.jpg',
            'origin-cheese.jpg',
        ):
            self.assertIn(img_name, html)

        for badge in (
            'ECO-PASTURE CERTIFIED',
            'ITALIAN D.O.P. 100%',
            'MSC WILD CHILLED',
            'ARTISANAL WHOLE MILK',
        ):
            self.assertIn(badge, html)

        self.assertIn('Олександр Воронов', html)
        self.assertIn(f'href="{reverse("menu:catalog")}"', html)
        self.assertIn(f'href="{reverse("delivery")}"', html)
        self.assertIn('open-ai-chat', html)
        self.assertIn('role="tabpanel"', html)
        self.assertIn('aria-controls="supplier-origin-panel"', html)

        self.assertIsNone(_FORBIDDEN_PROVIDER_RE.search(html))
        self.assertNotIn('onclick=', html.lower())
        self.assertNotIn('onchange=', html.lower())
        for script_attrs in re.findall(r'<script\b([^>]*)>', html, re.IGNORECASE):
            lowered = script_attrs.lower()
            self.assertTrue(
                'src=' in lowered or 'type="application/json"' in lowered or 'nonce=' in lowered,
                f'Inline script without nonce/json type on /about/: <script{script_attrs}>',
            )

    async def test_delivery_and_about_pages_async_client_safety(self) -> None:
        await sync_to_async(FAQKnowledge.objects.create)(
            question='Чи працює доставка ввечері?',
            answer='Так, до 22:00 щодня.',
            category='Доставка',
            is_active=True,
        )
        async_client = AsyncClient()
        delivery_resp = await async_client.get(reverse('delivery'))
        self.assertEqual(delivery_resp.status_code, 200)
        delivery_html = delivery_resp.content.decode('utf-8')
        self.assertIn('Доставка, оплата та відповіді на питання', delivery_html)
        self.assertIn('Чи працює доставка ввечері?', delivery_html)

        about_resp = await async_client.get(reverse('about'))
        self.assertEqual(about_resp.status_code, 200)
        self.assertIn('ТРИ ФУНДАМЕНТАЛЬНИХ', about_resp.content.decode('utf-8'))

    def test_catalog_promotions_cards_render_clickable_cta_links(self) -> None:
        pizza_cat = Category.objects.create(
            name='Піца',
            slug='pizza',
            display_order=1,
            is_active=True,
        )
        sushi_cat = Category.objects.create(
            name='Суші',
            slug='sushi',
            display_order=2,
            is_active=True,
        )
        pizza_dish = Dish.objects.create(
            category=pizza_cat,
            title='Маргарита',
            slug='margarita-promo-cta',
            price=Decimal('290.00'),
            weight_grams=420,
            is_available=True,
        )
        sushi_dish = Dish.objects.create(
            category=sushi_cat,
            title='Філадельфія',
            slug='philadelphia-promo-cta',
            price=Decimal('360.00'),
            weight_grams=280,
            is_available=True,
        )

        promo_cat = Promotion.objects.create(
            title='Знижка на піцу',
            slug='promo-cat-cta',
            promo_type=PromoType.PERCENT,
            discount_value=Decimal('15.00'),
            is_active=True,
        )
        promo_cat.applicable_categories.set([pizza_cat])

        promo_dish = Promotion.objects.create(
            title='Спецціна на Філадельфію',
            slug='promo-dish-cta',
            promo_type=PromoType.FIXED_AMOUNT,
            discount_value=Decimal('50.00'),
            is_active=True,
        )
        promo_dish.applicable_dishes.set([sushi_dish])

        Promotion.objects.create(
            title='Загальна знижка',
            slug='promo-all-cta',
            promo_type=PromoType.PERCENT,
            discount_value=Decimal('10.00'),
            is_active=True,
        )

        self.assertTrue(pizza_dish.is_available)

        for headers in ({}, {'HTTP_HX_REQUEST': 'true'}):
            response = self.client.get('/menu/promotions/', **headers)
            self.assertEqual(response.status_code, 200)
            html = response.content.decode('utf-8')
            self.assertIn('href="/menu/pizza/"', html)
            self.assertIn('Перейти до «Піца»', html)
            self.assertIn(f'href="{sushi_dish.get_absolute_url()}"', html)
            self.assertIn('Перейти до страви', html)
            self.assertIn('href="/menu/promotions/"', html)
            self.assertIn('Дивитися акційні страви', html)

    def test_sitemap_includes_delivery_about_and_promotions(self) -> None:
        response = self.client.get('/sitemap.xml')
        self.assertEqual(response.status_code, 200)
        xml = response.content.decode('utf-8')
        self.assertIn('<loc>http://testserver/delivery/</loc>', xml)
        self.assertIn('<loc>http://testserver/about/</loc>', xml)
        self.assertIn('<loc>http://testserver/menu/promotions/</loc>', xml)
