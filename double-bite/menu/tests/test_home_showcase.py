import json
import os
from datetime import datetime
from decimal import Decimal
from html.parser import HTMLParser
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles import finders
from django.db import connection
from django.test import AsyncClient, Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import resolve, reverse
from orders.context_processors import LazyValue

from menu.models import Category, Dish, DishOption, Promotion, PromoType
from menu.selectors import (
    DEFAULT_COLLECTIONS_DATA,
    DEFAULT_HERO_DISHES,
    HOME_AI_PROMPTS,
    get_home_page_context,
)
from menu.views import HomeView

User = get_user_model()


class _AlpineDirectiveScopeParser(HTMLParser):
    VOID_TAGS = frozenset({
        'area',
        'base',
        'br',
        'col',
        'embed',
        'hr',
        'img',
        'input',
        'link',
        'meta',
        'param',
        'source',
        'track',
        'wbr',
    })

    def __init__(self) -> None:
        super().__init__()
        self._stack: list[tuple[str, bool]] = []
        self.orphan_directives: list[tuple[int, str, list[str]]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_names = {name for name, _ in attrs}
        in_scope = 'x-data' in attr_names or any(scoped for _, scoped in self._stack)
        directives = [
            name
            for name, _ in attrs
            if name.startswith(('x-', '@', ':')) and name != 'x-data'
        ]
        if directives and not in_scope:
            self.orphan_directives.append((self.getpos()[0], tag, directives))
        if tag not in self.VOID_TAGS:
            self._stack.append((tag, in_scope))

    def handle_endtag(self, tag: str) -> None:
        while self._stack:
            popped_tag, _ = self._stack.pop()
            if popped_tag == tag:
                break


class HomeShowcaseTest(TestCase):
    def setUp(self):
        self.client = Client()
        self.category = Category.objects.create(
            name='Бургери',
            slug='burgers',
            display_order=1,
            is_active=True,
        )
        self.dish = Dish.objects.create(
            category=self.category,
            title='Truffle Wagyu Burger',
            slug='truffle-wagyu-burger',
            description='Фірмовий мармуровий бургер',
            price=Decimal('485.00'),
            weight_grams=380,
            calories=680,
            is_available=True,
        )

    def test_home_url_routes_to_menu_home_view(self):
        match = resolve(reverse('home'))
        self.assertIs(match.func.view_class, HomeView)

    def test_home_page_template_and_hero_render(self):
        response = self.client.get(reverse('home'))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'home/index.html')
        self.assertTemplateUsed(response, 'base.html')
        self.assertTemplateUsed(response, 'home/partials/hero_showcase.html')
        self.assertTemplateUsed(response, 'home/partials/categories_grid.html')
        self.assertTemplateUsed(response, 'home/partials/featured_dishes.html')
        self.assertTemplateUsed(response, 'home/partials/ai_concierge_banner.html')
        self.assertTemplateUsed(response, 'menu/_dish_modal.html')
        self.assertTemplateNotUsed(response, 'home/partials/promotions_strip.html')

    def test_hero_dishes_context_and_json(self):
        response = self.client.get(reverse('home'))
        self.assertEqual(response.status_code, 200)
        self.assertIn('hero_dishes', response.context)
        self.assertIn('hero_dishes_json', response.context)
        hero_dishes = response.context['hero_dishes']
        self.assertEqual(len(hero_dishes), 4)
        titles = [d['title'] for d in hero_dishes]
        self.assertIn('Truffle Wagyu Burger', titles)
        self.assertIn('Quattro Formaggi al Tartufo', titles)
        self.assertIn('Wild Salmon & Avocado Bowl', titles)
        self.assertIn('Basque Burnt Cheesecake', titles)
        data = json.loads(response.context['hero_dishes_json'])
        self.assertEqual(len(data), 4)

    def test_hero_dishes_match_database_dish_without_modulo_fallback(self):
        response = self.client.get(reverse('home'))
        hero_dishes = response.context['hero_dishes']
        wagyu = next(d for d in hero_dishes if d['title'] == 'Truffle Wagyu Burger')
        self.assertEqual(wagyu['id'], self.dish.id)
        self.assertEqual(wagyu['slug'], self.dish.slug)

        unmatched_hero = [d for d in hero_dishes if d['title'] != 'Truffle Wagyu Burger']
        self.assertEqual(len(unmatched_hero), 3)
        for item in unmatched_hero:
            self.assertIsNone(item['id'])

        collections_data = response.context['collections_data']
        burgers_col = next(c for c in collections_data if c['slug'] == 'burgers')
        self.assertEqual(burgers_col['dishes'][0]['id'], self.dish.id)
        self.assertEqual(burgers_col['dishes'][0]['detail_url'], self.dish.get_absolute_url())
        for extra_item in burgers_col['dishes'][1:]:
            self.assertIsNone(extra_item['id'])
            self.assertEqual(extra_item['detail_url'], '')

        for other_col in collections_data:
            if other_col['slug'] != 'burgers':
                for item in other_col['dishes']:
                    self.assertIsNone(item['id'])

    def test_no_unsplash_urls_in_showcase_or_csp(self):
        self.assertNotIn('unsplash.com', json.dumps(DEFAULT_HERO_DISHES).lower())
        self.assertNotIn('unsplash.com', json.dumps(DEFAULT_COLLECTIONS_DATA).lower())
        img_src = settings.SECURE_CSP.get('img-src', [])
        self.assertFalse(any('unsplash.com' in str(src).lower() for src in img_src))

        ctx = get_home_page_context()
        self.assertNotIn('unsplash.com', ctx['hero_dishes_json'].lower())
        self.assertNotIn('unsplash.com', ctx['collections_json'].lower())

        response = self.client.get(reverse('home'))
        self.assertNotIn('unsplash.com', response.content.decode('utf-8').lower())

    def test_collections_use_bowls_salads_slug_and_existing_static_images(self):
        slugs = [c['slug'] for c in DEFAULT_COLLECTIONS_DATA]
        self.assertIn('bowls-salads', slugs)
        self.assertNotIn('bowls', slugs)

        image_urls = [d['image'] for d in DEFAULT_HERO_DISHES]
        for col in DEFAULT_COLLECTIONS_DATA:
            image_urls.extend(item['image'] for item in col['dishes'])

        static_prefix = getattr(settings, 'STATIC_URL', '/static/') or '/static/'
        for img_url in image_urls:
            self.assertIn('/images/showcase/', img_url)
            relative = img_url.removeprefix(static_prefix).lstrip('/')
            resolved = finders.find(relative)
            self.assertIsNotNone(resolved, f'Static showcase asset {relative} not found')
            self.assertTrue(os.path.exists(resolved), f'File {resolved} does not exist')

    def test_inactive_category_dishes_excluded_from_home_showcase(self):
        inactive_cat = Category.objects.create(
            name='Архівна піца',
            slug='pizza',
            display_order=2,
            is_active=False,
        )
        inactive_dish = Dish.objects.create(
            category=inactive_cat,
            title='Quattro Formaggi al Tartufo',
            slug='quattro-formaggi-inactive',
            price=Decimal('420.00'),
            weight_grams=460,
            is_available=True,
        )
        ctx = get_home_page_context()
        self.assertNotIn(inactive_dish, ctx['featured_dishes'])
        self.assertNotIn(inactive_dish, ctx['home_featured_dishes'])
        self.assertNotIn(inactive_cat.slug, [c['slug'] for c in ctx['home_categories']])
        pizza_hero = next(
            d for d in ctx['hero_dishes'] if d['title'] == 'Quattro Formaggi al Tartufo'
        )
        self.assertIsNone(pizza_hero['id'])

    def test_live_gastro_ticker_content(self):
        response = self.client.get(reverse('delivery'))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'pages/delivery.html')
        self.assertContains(response, 'Щодня 10:00 — 22:00')
        self.assertContains(response, '25–45 хв')
        self.assertContains(response, '500 ₴')
        self.assertContains(response, '65 ₴')
        self.assertContains(response, 'Зони доставки по Києву')
        self.assertContains(response, 'Власна курʼєрська служба')
        self.assertNotContains(response, 'GEMINI')
        self.assertNotContains(response, 'db-ticker__row--big')
        self.assertNotContains(response, 'Live logistics')
        self.assertNotContains(response, '2026-Q1 OK')

    def test_kitchen_is_open_respects_kyiv_operating_hours(self):
        kyiv_tz = ZoneInfo('Europe/Kyiv')

        for hour, minute in ((10, 0), (15, 30), (21, 59)):
            open_dt = datetime(2026, 5, 10, hour, minute, tzinfo=kyiv_tz)
            with patch('menu.selectors.timezone.localtime', return_value=open_dt):
                ctx = get_home_page_context()
                self.assertTrue(ctx['kitchen_is_open'])
                response = self.client.get(reverse('home'))
                self.assertContains(response, 'Кухня відкрита · 10:00 — 22:00')
                self.assertEqual(response.content.decode('utf-8').count('class="db-pulse"'), 1)

        for hour, minute in ((9, 59), (22, 0), (23, 30), (3, 0)):
            closed_dt = datetime(2026, 5, 10, hour, minute, tzinfo=kyiv_tz)
            with patch('menu.selectors.timezone.localtime', return_value=closed_dt):
                ctx = get_home_page_context()
                self.assertFalse(ctx['kitchen_is_open'])
                response = self.client.get(reverse('home'))
                self.assertContains(response, 'Передзамовлення · відкриваємось о 10:00')
                self.assertEqual(response.content.decode('utf-8').count('class="db-pulse"'), 0)

    def test_hero_uses_compact_counter_without_removed_overlays(self):
        response = self.client.get(reverse('home'))
        self.assertContains(response, 'db-hero__counter')
        self.assertNotContains(response, 'db-hero__spot')
        self.assertNotContains(response, 'db-hero__grain')
        self.assertNotContains(response, 'db-hero__index')

    def test_quick_cart_action_via_htmx(self):
        url = reverse('orders:cart_add', kwargs={'dish_id': self.dish.id})
        response = self.client.post(url, {'quantity': 1}, HTTP_HX_REQUEST='true')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers.get('HX-Trigger'), 'open-cart-drawer')
        self.assertContains(response, '1')

    def test_ai_concierge_button_rendered(self):
        response = self.client.get(reverse('home'))
        self.assertContains(response, 'hero-ai-consult-btn')
        self.assertContains(response, 'Запитати AI-консьєржа про страву')
        self.assertContains(response, 'open-ai-chat')

    async def test_home_page_async_client_safety(self):
        async_client = AsyncClient()
        response = await async_client.get(reverse('home'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'double bite')
        self.assertContains(response, 'hero-showcase')
        self.assertContains(response, 'Меню за категоріями')

    def test_about_section_rendered_with_pillar_and_transparency_images(self):
        response = self.client.get(reverse('about'))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'pages/about.html')
        self.assertContains(response, 'pillar-forms.jpg')
        self.assertContains(response, 'pillar-ingredients.jpg')
        self.assertContains(response, 'pillar-proportions.jpg')
        self.assertContains(response, 'origin-beef.jpg')
        self.assertContains(response, 'origin-flour.jpg')
        self.assertContains(response, 'origin-salmon.jpg')
        self.assertContains(response, 'origin-cheese.jpg')
        self.assertContains(response, 'group-hover:scale-105')
        self.assertContains(response, 'ТРИ ФУНДАМЕНТАЛЬНИХ')
        self.assertContains(response, 'INGREDIENT TRANSPARENCY MAP')
        self.assertContains(response, 'ECO-PASTURE CERTIFIED')
        self.assertContains(response, 'ITALIAN D.O.P. 100%')
        self.assertContains(response, 'MSC WILD CHILLED')
        self.assertContains(response, 'ARTISANAL WHOLE MILK')

    def test_about_section_static_assets_exist_on_disk(self):
        required_images = [
            'images/about/pillar-forms.jpg',
            'images/about/pillar-ingredients.jpg',
            'images/about/pillar-proportions.jpg',
            'images/about/origin-beef.jpg',
            'images/about/origin-flour.jpg',
            'images/about/origin-salmon.jpg',
            'images/about/origin-cheese.jpg',
        ]
        for img_path in required_images:
            resolved = finders.find(img_path)
            self.assertIsNotNone(resolved, f'Static asset {img_path} not found by finders')
            self.assertTrue(os.path.exists(resolved), f'File {resolved} does not exist on disk')
            self.assertGreater(os.path.getsize(resolved), 10000, f'File {resolved} is too small')

    def test_get_home_page_context_selector_and_partial_delivery_math(self):
        ctx_full = get_home_page_context(total_amount=Decimal('600.00'))
        self.assertTrue(ctx_full['meets_free_delivery'])
        self.assertEqual(ctx_full['free_delivery_remaining'], Decimal('0.00'))
        self.assertEqual(ctx_full['free_delivery_percent'], 100)
        self.assertEqual(len(ctx_full['hero_dishes']), 4)
        self.assertEqual(len(ctx_full['collections_data']), 5)
        self.assertEqual(ctx_full['home_ai_prompts'], list(HOME_AI_PROMPTS))

        with override_settings(FREE_DELIVERY_THRESHOLD=Decimal('500.00')):
            ctx_half = get_home_page_context(total_amount=Decimal('250.00'))
            self.assertFalse(ctx_half['meets_free_delivery'])
            self.assertEqual(ctx_half['free_delivery_remaining'], Decimal('250.00'))
            self.assertEqual(ctx_half['free_delivery_percent'], 50)

            ctx_empty = get_home_page_context(total_amount=Decimal('0.00'))
            self.assertFalse(ctx_empty['meets_free_delivery'])
            self.assertEqual(ctx_empty['free_delivery_remaining'], Decimal('500.00'))
            self.assertEqual(ctx_empty['free_delivery_percent'], 0)

        with override_settings(FREE_DELIVERY_THRESHOLD=Decimal('0.00')):
            ctx_zero_thresh = get_home_page_context(total_amount=Decimal('0.00'))
            self.assertTrue(ctx_zero_thresh['meets_free_delivery'])
            self.assertEqual(ctx_zero_thresh['free_delivery_remaining'], Decimal('0.00'))
            self.assertEqual(ctx_zero_thresh['free_delivery_percent'], 100)

    @override_settings(
        FREE_DELIVERY_THRESHOLD=Decimal('750.00'),
        DELIVERY_FEE=Decimal('90.00'),
        RESTAURANT_ADDRESS='вул. Сагайдачного, 15, Київ',
        RESTAURANT_HOTLINE='+380 44 999 00 11',
    )
    def test_home_templates_reflect_unified_delivery_and_contact_settings(self):
        home_response = self.client.get(reverse('home'))
        self.assertEqual(home_response.status_code, 200)
        self.assertContains(home_response, 'вул. Сагайдачного, 15, Київ')
        self.assertContains(home_response, '+380 44 999 00 11')

        delivery_response = self.client.get(reverse('delivery'))
        self.assertEqual(delivery_response.status_code, 200)
        self.assertContains(delivery_response, '750 ₴')
        self.assertContains(delivery_response, '90 ₴')
        self.assertContains(delivery_response, 'вул. Сагайдачного, 15, Київ')
        self.assertContains(delivery_response, '+380 44 999 00 11')
        self.assertNotContains(delivery_response, '500 ₴')
        self.assertNotContains(delivery_response, '65 ₴')

    def test_lazy_value_supports_ordering_comparisons(self):
        low = LazyValue(lambda: Decimal('350.00'))
        high = LazyValue(lambda: Decimal('700.00'))
        threshold = Decimal('500.00')

        self.assertTrue(high >= threshold)
        self.assertTrue(high >= 500)
        self.assertFalse(low >= threshold)
        self.assertTrue(low <= threshold)
        self.assertTrue(high >= low)
        self.assertTrue(low <= high)
        self.assertTrue(low < high)
        self.assertTrue(high > low)

    @override_settings(FREE_DELIVERY_THRESHOLD=Decimal('500.00'))
    def test_home_free_delivery_bar_partial_cart_is_dynamic(self):
        half_dish = Dish.objects.create(
            category=self.category,
            title='Half Threshold Burger',
            slug='half-threshold-burger',
            price=Decimal('250.00'),
            weight_grams=250,
            is_available=True,
        )
        add_response = self.client.post(
            reverse('orders:cart_add', args=[half_dish.id]),
            {'quantity': 1},
        )
        self.assertEqual(add_response.status_code, 302)

        home_response = self.client.get(reverse('home'))
        self.assertEqual(home_response.status_code, 200)
        self.assertFalse(bool(home_response.context['meets_free_delivery']))
        self.assertEqual(
            Decimal(str(home_response.context['free_delivery_remaining'])),
            Decimal('250.00'),
        )
        self.assertEqual(int(home_response.context['free_delivery_percent']), 50)

        cart_response = self.client.get(reverse('orders:cart'))
        self.assertEqual(cart_response.status_code, 200)
        self.assertContains(cart_response, 'style="width: 50%"')
        self.assertContains(cart_response, '250 ₴')

    def test_home_free_delivery_bar_caps_at_100_when_threshold_reached(self):
        add_response = self.client.post(
            reverse('orders:cart_add', args=[self.dish.id]),
            {'quantity': 2},
        )
        self.assertEqual(add_response.status_code, 302)

        home_response = self.client.get(reverse('home'))
        self.assertEqual(home_response.status_code, 200)
        self.assertTrue(bool(home_response.context['meets_free_delivery']))
        self.assertEqual(int(home_response.context['free_delivery_percent']), 100)

        cart_response = self.client.get(reverse('orders:cart'))
        self.assertEqual(cart_response.status_code, 200)
        self.assertContains(cart_response, 'Безкоштовна доставка активована')
        self.assertNotContains(cart_response, 'style="width: 194%"')

    def test_home_categories_grid_renders_active_categories_including_sushi_and_drinks(self):
        sushi_cat = Category.objects.create(
            name='Суші та Роли',
            slug='sushi-rolls',
            display_order=2,
            is_active=True,
        )
        drinks_cat = Category.objects.create(
            name='Напої',
            slug='drinks',
            display_order=3,
            is_active=True,
        )
        hidden_cat = Category.objects.create(
            name='Прихована категорія',
            slug='hidden-cat',
            display_order=4,
            is_active=False,
        )
        Dish.objects.create(
            category=sushi_cat,
            title='Філадельфія Делюкс',
            slug='philadelphia-deluxe',
            price=Decimal('390.00'),
            weight_grams=280,
            image='/static/images/showcase/photo-1546069901-ba9599a7e63c.webp',
            is_available=True,
        )
        Dish.objects.create(
            category=drinks_cat,
            title='Крафтовий лимонад Юзу',
            slug='yuzu-lemonade',
            price=Decimal('95.00'),
            weight_grams=330,
            is_available=True,
        )
        Dish.objects.create(
            category=hidden_cat,
            title='Прихована страва',
            slug='hidden-dish',
            price=Decimal('150.00'),
            weight_grams=200,
            is_available=True,
        )

        response = self.client.get(reverse('home'))
        self.assertEqual(response.status_code, 200)
        home_categories = response.context['home_categories']
        slugs = [c['slug'] for c in home_categories]
        self.assertEqual(slugs, ['burgers', 'sushi-rolls', 'drinks'])

        sushi_entry = next(c for c in home_categories if c['slug'] == 'sushi-rolls')
        self.assertEqual(sushi_entry['url'], '/menu/sushi-rolls/')
        self.assertEqual(sushi_entry['dish_count'], 1)
        self.assertEqual(
            sushi_entry['preview_image'],
            '/static/images/showcase/photo-1546069901-ba9599a7e63c.webp',
        )

        drinks_entry = next(c for c in home_categories if c['slug'] == 'drinks')
        self.assertEqual(drinks_entry['preview_image'], '')

        self.assertContains(response, 'Меню за категоріями')
        self.assertContains(response, 'Суші та Роли')
        self.assertContains(response, 'href="/menu/sushi-rolls/"')
        self.assertContains(response, 'Напої')
        self.assertContains(response, 'href="/menu/drinks/"')
        self.assertContains(response, 'loading="lazy"')
        self.assertNotContains(response, 'Прихована категорія')

    def test_home_promotions_strip_hides_when_empty_and_renders_active_promotions(self):
        empty_resp = self.client.get(reverse('home'))
        self.assertEqual(empty_resp.status_code, 200)
        self.assertEqual(empty_resp.context['home_promotions'], [])
        self.assertTemplateNotUsed(empty_resp, 'home/partials/promotions_strip.html')
        self.assertNotContains(empty_resp, 'Актуальні акції')

        promo = Promotion.objects.create(
            title='Знижка -20% на бургери',
            slug='burgers-20-off',
            description='Святкова пропозиція на всі фірмові бургери.',
            promo_type=PromoType.PERCENT,
            discount_value=Decimal('20.00'),
            min_order_amount=Decimal('400.00'),
            is_active=True,
        )
        promo.applicable_categories.add(self.category)

        active_resp = self.client.get(reverse('home'))
        self.assertEqual(active_resp.status_code, 200)
        self.assertTemplateUsed(active_resp, 'home/partials/promotions_strip.html')
        self.assertEqual(len(active_resp.context['home_promotions']), 1)
        self.assertContains(active_resp, 'Актуальні акції')
        self.assertContains(active_resp, 'href="/menu/promotions/"')
        self.assertContains(active_resp, 'Знижка -20% на бургери')
        self.assertContains(active_resp, '-20%')
        self.assertContains(active_resp, 'Від 400 грн')
        self.assertContains(active_resp, 'Перейти до «Бургери»')
        self.assertContains(active_resp, 'href="/menu/burgers/"')

    def test_home_featured_dishes_round_robin_diversity_and_modal_integration(self):
        pizza_cat = Category.objects.create(name='Піца', slug='pizza', display_order=2, is_active=True)
        sushi_cat = Category.objects.create(name='Суші', slug='sushi', display_order=3, is_active=True)
        drinks_cat = Category.objects.create(name='Напої', slug='drinks', display_order=4, is_active=True)

        for idx in range(5):
            Dish.objects.create(
                category=self.category,
                title=f'Бургер {idx}',
                slug=f'burger-rr-{idx}',
                price=Decimal('320.00'),
                weight_grams=300,
                is_available=True,
            )
            Dish.objects.create(
                category=pizza_cat,
                title=f'Піца {idx}',
                slug=f'pizza-rr-{idx}',
                price=Decimal('290.00'),
                weight_grams=450,
                is_available=True,
            )
            Dish.objects.create(
                category=sushi_cat,
                title=f'Рол {idx}',
                slug=f'roll-rr-{idx}',
                price=Decimal('360.00'),
                weight_grams=270,
                is_available=True,
            )
            Dish.objects.create(
                category=drinks_cat,
                title=f'Напій {idx}',
                slug=f'drink-rr-{idx}',
                price=Decimal('85.00'),
                weight_grams=330,
                is_available=True,
            )

        option = DishOption.objects.create(
            dish=self.dish,
            name='Подвійний сир чедер',
            price_delta=Decimal('55.00'),
        )

        response = self.client.get(reverse('home'))
        self.assertEqual(response.status_code, 200)
        featured = response.context['home_featured_dishes']
        self.assertEqual(len(featured), 8)
        represented_categories = {d.category.slug for d in featured}
        self.assertEqual(represented_categories, {'burgers', 'pizza', 'sushi', 'drinks'})

        for dish_obj in featured:
            self.assertIn('options', getattr(dish_obj, '_prefetched_objects_cache', {}))

        content = response.content.decode('utf-8')
        self.assertIn('Обрані страви з меню', content)
        self.assertIn('open-dish-modal', content)
        self.assertIn('dishQuickViewModal()', content)
        self.assertIn('modalSelectedOptionId', content)
        self.assertIn('modalQuantity', content)
        self.assertIn('addModalToCart($event)', content)
        self.assertIn(self.dish, featured)
        self.assertIn(option.name, content)

        htmx_add = self.client.post(
            reverse('orders:cart_add', kwargs={'dish_id': self.dish.id}),
            {'quantity': 2, 'option_id': option.id},
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(htmx_add.status_code, 200)
        self.assertContains(htmx_add, 'id="cart-total-header"')
        self.assertContains(htmx_add, '1080 ₴')

    def test_get_home_page_context_has_constant_queries_without_n_plus_one(self):
        with CaptureQueriesContext(connection) as base_queries:
            get_home_page_context()
        base_count = len(base_queries)

        for cat_idx in range(6):
            cat = Category.objects.create(
                name=f'Категорія {cat_idx}',
                slug=f'cat-n1-{cat_idx}',
                display_order=10 + cat_idx,
                is_active=True,
            )
            for dish_idx in range(4):
                dish = Dish.objects.create(
                    category=cat,
                    title=f'Страва {cat_idx}-{dish_idx}',
                    slug=f'dish-n1-{cat_idx}-{dish_idx}',
                    price=Decimal('200.00'),
                    weight_grams=250,
                    is_available=True,
                )
                DishOption.objects.create(
                    dish=dish,
                    name=f'Опція {dish_idx}',
                    price_delta=Decimal('30.00'),
                )

        with CaptureQueriesContext(connection) as scaled_queries:
            ctx = get_home_page_context()
        self.assertEqual(len(scaled_queries), base_count)
        self.assertEqual(len(ctx['home_featured_dishes']), 8)
        self.assertEqual(len(ctx['home_categories']), 7)

    @override_settings(SUPPORT_WORK_START_HOUR=9, SUPPORT_WORK_END_HOUR=23)
    def test_hero_kitchen_status_reflects_custom_operating_hours(self):
        kyiv_tz = ZoneInfo('Europe/Kyiv')
        open_dt = datetime(2026, 5, 10, 22, 30, tzinfo=kyiv_tz)
        with patch('menu.selectors.timezone.localtime', return_value=open_dt):
            response = self.client.get(reverse('home'))
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, 'Кухня відкрита · 09:00 — 23:00')

        closed_dt = datetime(2026, 5, 10, 8, 30, tzinfo=kyiv_tz)
        with patch('menu.selectors.timezone.localtime', return_value=closed_dt):
            response = self.client.get(reverse('home'))
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, 'Передзамовлення · відкриваємось о 09:00')

    def test_home_handles_empty_catalog_and_unavailable_dishes_gracefully(self):
        Dish.objects.all().update(is_available=False)
        response = self.client.get(reverse('home'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['home_featured_dishes'], [])
        self.assertEqual(len(response.context['home_categories']), 1)
        self.assertEqual(response.context['home_categories'][0]['dish_count'], 0)
        self.assertEqual(response.context['home_categories'][0]['preview_image'], '')
        self.assertContains(response, '0 страв')
        self.assertContains(response, 'Відкрити каталог')

    def test_home_ai_concierge_banner_and_no_legacy_anchors_or_ai_vendors(self):
        response = self.client.get(reverse('home'))
        self.assertEqual(response.status_code, 200)
        content = response.content.decode('utf-8')
        lowered = content.lower()

        for prompt in HOME_AI_PROMPTS:
            self.assertIn(prompt, content)
        self.assertIn('open-ai-chat', content)
        self.assertIn('Або перевірити статус замовлення', content)
        self.assertIn('href="/orders/track/"', content)

        for forbidden_vendor in ('gemini', 'mistral', 'llm', 'gpt'):
            self.assertNotIn(forbidden_vendor, lowered)

        for legacy_marker in ('#collections', '#delivery', '#about', '+68.4°C', '68.4'):
            self.assertNotIn(legacy_marker, content)

    def test_all_alpine_directives_on_home_and_catalog_are_inside_x_data_scope(self):
        DishOption.objects.create(
            dish=self.dish,
            name='Трюфельний соус',
            price_delta=Decimal('45.00'),
        )
        promo = Promotion.objects.create(
            title='Акція на бургери',
            slug='alpine-scope-promo',
            promo_type=PromoType.PERCENT,
            discount_value=Decimal('15.00'),
            is_active=True,
        )
        promo.applicable_categories.add(self.category)

        for route_name in ('home', 'menu:catalog'):
            response = self.client.get(reverse(route_name))
            self.assertEqual(response.status_code, 200)
            parser = _AlpineDirectiveScopeParser()
            parser.feed(response.content.decode('utf-8'))
            self.assertEqual(
                parser.orphan_directives,
                [],
                f'Found Alpine directives outside x-data on {route_name}: {parser.orphan_directives}',
            )

    def test_featured_dish_cards_on_home_use_lazy_images_without_competing_with_hero(self):
        Dish.objects.filter(pk=self.dish.pk).update(
            image='/static/images/showcase/photo-1568901346375-23c9450c58cd.webp',
        )
        home_resp = self.client.get(reverse('home'))
        self.assertEqual(home_resp.status_code, 200)
        home_html = home_resp.content.decode('utf-8')
        featured_idx = home_html.index('id="home-featured-heading"')
        featured_section_end = home_html.index('</section>', featured_idx)
        featured_html = home_html[featured_idx:featured_section_end]
        self.assertIn('loading="lazy"', featured_html)
        self.assertNotIn('fetchpriority="high"', featured_html)

        catalog_resp = self.client.get(reverse('menu:catalog'))
        self.assertEqual(catalog_resp.status_code, 200)
        catalog_html = catalog_resp.content.decode('utf-8')
        self.assertIn('loading="eager" fetchpriority="high"', catalog_html)

    def test_home_view_render_has_constant_queries_with_scaled_categories_dishes_and_promotions(self):
        base_promo = Promotion.objects.create(
            title='Базова акція',
            slug='base-n1-promo',
            promo_type=PromoType.PERCENT,
            discount_value=Decimal('10.00'),
            is_active=True,
        )
        base_promo.applicable_categories.add(self.category)
        self.client.get(reverse('home'))

        with CaptureQueriesContext(connection) as base_queries:
            base_resp = self.client.get(reverse('home'))
        self.assertEqual(base_resp.status_code, 200)
        base_count = len(base_queries)

        for cat_idx in range(6):
            cat = Category.objects.create(
                name=f'Вітрина {cat_idx}',
                slug=f'view-n1-cat-{cat_idx}',
                display_order=20 + cat_idx,
                is_active=True,
            )
            for dish_idx in range(4):
                dish = Dish.objects.create(
                    category=cat,
                    title=f'Вітрина страва {cat_idx}-{dish_idx}',
                    slug=f'view-n1-dish-{cat_idx}-{dish_idx}',
                    price=Decimal('215.00'),
                    weight_grams=290,
                    image='/static/images/showcase/photo-1546069901-ba9599a7e63c.webp',
                    is_available=True,
                )
                DishOption.objects.create(
                    dish=dish,
                    name=f'Додаток {dish_idx}',
                    price_delta=Decimal('35.00'),
                )
            if cat_idx < 3:
                promo = Promotion.objects.create(
                    title=f'Акція {cat_idx}',
                    slug=f'view-n1-promo-{cat_idx}',
                    promo_type=PromoType.FIXED_AMOUNT,
                    discount_value=Decimal('50.00'),
                    is_active=True,
                )
                promo.applicable_categories.add(cat)

        self.client.get(reverse('home'))
        with CaptureQueriesContext(connection) as scaled_queries:
            scaled_resp = self.client.get(reverse('home'))
        self.assertEqual(scaled_resp.status_code, 200)
        self.assertEqual(len(scaled_queries), base_count)
        self.assertEqual(len(scaled_resp.context['home_featured_dishes']), 8)
        self.assertEqual(len(scaled_resp.context['home_categories']), 7)
        self.assertEqual(len(scaled_resp.context['home_promotions']), 4)

    def test_home_categories_grid_renders_fallback_when_no_active_categories(self):
        Category.objects.all().update(is_active=False)
        response = self.client.get(reverse('home'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['home_categories'], [])
        self.assertContains(response, 'Категорії меню наразі оновлюються')
