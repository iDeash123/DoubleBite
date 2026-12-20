import re
from datetime import datetime
from decimal import Decimal
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from accounts.models import Role
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from orders.models import Cart, Order, OrderStatus

from menu.models import Category, Dish, Promotion, PromoType

User = get_user_model()

_HEADER_RE = re.compile(r'<header\b[^>]*>[\s\S]*?</header>', re.IGNORECASE)
_FOOTER_RE = re.compile(r'<footer\b[^>]*>[\s\S]*?</footer>', re.IGNORECASE)
_SCRIPT_RE = re.compile(r'<script(?P<attrs>[^>]*)>(?P<body>[\s\S]*?)</script>', re.IGNORECASE)
_AI_PROVIDER_RE = re.compile(r'\b(?:gemini|mistral|llm|gpt)\b', re.IGNORECASE)


class _AnchorCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.anchors: list[dict[str, str | None]] = []
        self._current: dict[str, str | None] | None = None
        self._text_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == 'a':
            attr_map = dict(attrs)
            self._current = {
                'href': attr_map.get('href'),
                'aria-current': attr_map.get('aria-current'),
                'title': attr_map.get('title'),
            }
            self._text_parts = []

    def handle_data(self, data: str) -> None:
        if self._current is not None:
            self._text_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == 'a' and self._current is not None:
            self._current['text'] = ' '.join(''.join(self._text_parts).split())
            self.anchors.append(self._current)
            self._current = None
            self._text_parts = []


def _extract_block(html: str, pattern: re.Pattern[str]) -> str:
    match = pattern.search(html)
    if match is None:
        return ''
    return match.group(0)


def _extract_anchors(html_fragment: str) -> list[dict[str, str | None]]:
    parser = _AnchorCollector()
    parser.feed(html_fragment)
    parser.close()
    return parser.anchors


class HeaderAndFooterNavigationTest(TestCase):
    def setUp(self) -> None:
        super().setUp()
        cache.clear()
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
        self.cat_drinks = Category.objects.create(
            name='Напої',
            slug='drinks',
            display_order=3,
            is_active=True,
        )
        self.cat_inactive = Category.objects.create(
            name='Прихована категорія',
            slug='hidden-cat',
            display_order=99,
            is_active=False,
        )

        self.dish_pizza = Dish.objects.create(
            category=self.cat_pizza,
            title='Маргарита Наполі',
            slug='margherita-header',
            price=Decimal('250.00'),
            weight_grams=440,
            is_available=True,
        )
        self.dish_sushi = Dish.objects.create(
            category=self.cat_sushi,
            title='Філадельфія Рол',
            slug='philadelphia-header',
            price=Decimal('360.00'),
            weight_grams=280,
            is_available=True,
        )
        self.dish_drink = Dish.objects.create(
            category=self.cat_drinks,
            title='Лимонад Юдзу',
            slug='yuzu-lemonade-header',
            price=Decimal('95.00'),
            weight_grams=330,
            is_available=True,
        )
        self.dish_hidden = Dish.objects.create(
            category=self.cat_inactive,
            title='Секретна страва',
            slug='secret-dish-header',
            price=Decimal('199.00'),
            weight_grams=250,
            is_available=True,
        )

        self.active_promo = Promotion.objects.create(
            title='Знижка 15% на піцу',
            slug='promo-header-15',
            description='Акція для тестів навігації',
            promo_type=PromoType.PERCENT,
            discount_value=Decimal('15.00'),
            is_active=True,
        )
        self.active_promo.applicable_categories.add(self.cat_pizza)

    def tearDown(self) -> None:
        cache.clear()
        super().tearDown()

    def test_header_and_footer_have_zero_homepage_anchors_and_zero_ai_provider_mentions(self) -> None:
        base_template = (Path(settings.BASE_DIR) / 'templates' / 'base.html').read_text(
            encoding='utf-8'
        )
        self.assertNotIn('scrollToTarget', base_template)
        self.assertNotIn('IntersectionObserver', base_template)
        self.assertNotIn('data-nav-hash', base_template)

        for url in (
            reverse('home'),
            reverse('menu:catalog'),
            reverse('delivery'),
            reverse('about'),
            reverse('orders:cart'),
        ):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200, f'Failed GET {url}')
            html = response.content.decode('utf-8')
            header_html = _extract_block(html, _HEADER_RE)
            footer_html = _extract_block(html, _FOOTER_RE)
            self.assertTrue(header_html, f'Missing <header> on {url}')
            self.assertTrue(footer_html, f'Missing <footer> on {url}')

            for forbidden in ('/#collections', '/#delivery', '/#about', 'data-nav-hash'):
                self.assertNotIn(forbidden, header_html, f'{forbidden} leaked in header on {url}')
                self.assertNotIn(forbidden, footer_html, f'{forbidden} leaked in footer on {url}')

            self.assertIsNone(_AI_PROVIDER_RE.search(header_html), f'AI provider leaked in header on {url}')
            self.assertIsNone(_AI_PROVIDER_RE.search(footer_html), f'AI provider leaked in footer on {url}')

            self.assertNotIn('scrollToTarget', html)
            if url != reverse('home'):
                self.assertNotIn('IntersectionObserver', html)

    def test_desktop_four_sections_dropdown_categories_and_two_column_threshold(self) -> None:
        response = self.client.get(reverse('menu:catalog'))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode('utf-8')
        header_html = _extract_block(html, _HEADER_RE)
        footer_html = _extract_block(html, _FOOTER_RE)

        self.assertIn('id="header-menu-dropdown"', header_html)
        self.assertIn('Усі страви каталогу', header_html)
        self.assertIn('Доставка і оплата', header_html)
        self.assertIn('Відстежити', header_html)
        self.assertIn('href="/menu/promotions/"', header_html)
        self.assertIn('href="/delivery/"', header_html)
        self.assertIn('href="/orders/track/"', header_html)

        for cat in (self.cat_pizza, self.cat_sushi, self.cat_drinks):
            self.assertIn(f'href="/menu/{cat.slug}/"', header_html)
            self.assertIn(cat.name, header_html)
            self.assertIn(f'href="/menu/{cat.slug}/"', footer_html)
            self.assertIn(cat.name, footer_html)

        self.assertNotIn(f'href="/menu/{self.cat_inactive.slug}/"', header_html)
        self.assertNotIn(self.cat_inactive.name, header_html)
        self.assertNotIn(f'href="/menu/{self.cat_inactive.slug}/"', footer_html)
        self.assertIn('min-w-[260px]', header_html)
        self.assertNotIn('min-w-[340px]', header_html)

        for idx in range(4, 7):
            Category.objects.create(
                name=f'Категорія {idx}',
                slug=f'extra-cat-{idx}',
                display_order=idx,
                is_active=True,
            )
        cache.clear()

        six_cat_resp = self.client.get(reverse('menu:catalog'))
        self.assertEqual(six_cat_resp.status_code, 200)
        six_header = _extract_block(six_cat_resp.content.decode('utf-8'), _HEADER_RE)
        self.assertIn('min-w-[340px]', six_header)
        self.assertIn('grid-cols-2', six_header)

    def test_aria_current_separates_menu_vs_promotions_and_marks_active_sections(self) -> None:
        menu_resp = self.client.get('/menu/')
        menu_anchors = _extract_anchors(_extract_block(menu_resp.content.decode('utf-8'), _HEADER_RE))
        menu_current = [a['href'] for a in menu_anchors if a['aria-current'] == 'page']
        self.assertIn('/menu/', menu_current)
        self.assertNotIn('/menu/promotions/', menu_current)

        promo_path_resp = self.client.get('/menu/promotions/')
        promo_path_anchors = _extract_anchors(
            _extract_block(promo_path_resp.content.decode('utf-8'), _HEADER_RE)
        )
        promo_path_current = [a['href'] for a in promo_path_anchors if a['aria-current'] == 'page']
        self.assertIn('/menu/promotions/', promo_path_current)
        self.assertNotIn('/menu/', promo_path_current)

        promo_qs_resp = self.client.get('/menu/?category=promotions')
        promo_qs_anchors = _extract_anchors(
            _extract_block(promo_qs_resp.content.decode('utf-8'), _HEADER_RE)
        )
        promo_qs_current = [a['href'] for a in promo_qs_anchors if a['aria-current'] == 'page']
        self.assertIn('/menu/promotions/', promo_qs_current)
        self.assertNotIn('/menu/', promo_qs_current)

        delivery_promo_qs_resp = self.client.get('/delivery/?category=promotions')
        delivery_promo_qs_anchors = _extract_anchors(
            _extract_block(delivery_promo_qs_resp.content.decode('utf-8'), _HEADER_RE)
        )
        delivery_promo_qs_current = [
            a['href'] for a in delivery_promo_qs_anchors if a['aria-current'] == 'page'
        ]
        self.assertIn('/delivery/', delivery_promo_qs_current)
        self.assertNotIn('/menu/promotions/', delivery_promo_qs_current)
        self.assertNotIn('/menu/', delivery_promo_qs_current)

        cat_promo_qs_resp = self.client.get('/menu/pizza/?category=promotions')
        cat_promo_qs_anchors = _extract_anchors(
            _extract_block(cat_promo_qs_resp.content.decode('utf-8'), _HEADER_RE)
        )
        cat_promo_qs_current = [
            a['href'] for a in cat_promo_qs_anchors if a['aria-current'] == 'page'
        ]
        self.assertIn('/menu/', cat_promo_qs_current)
        self.assertNotIn('/menu/promotions/', cat_promo_qs_current)

        cat_qs_resp = self.client.get('/menu/?category=pizza')
        cat_qs_header = _extract_block(cat_qs_resp.content.decode('utf-8'), _HEADER_RE)
        dropdown_match = re.search(
            r'id="header-menu-dropdown"[\s\S]*?Усі страви каталогу', cat_qs_header
        )
        self.assertIsNotNone(dropdown_match)
        self.assertIn('bg-db-boucle text-db-crust-dark font-medium', dropdown_match.group(0))

        delivery_resp = self.client.get(reverse('delivery'))
        delivery_anchors = _extract_anchors(
            _extract_block(delivery_resp.content.decode('utf-8'), _HEADER_RE)
        )
        delivery_current = [a['href'] for a in delivery_anchors if a['aria-current'] == 'page']
        self.assertIn('/delivery/', delivery_current)
        self.assertNotIn('/menu/', delivery_current)

        track_resp = self.client.get(reverse('orders:order_lookup'))
        track_anchors = _extract_anchors(
            _extract_block(track_resp.content.decode('utf-8'), _HEADER_RE)
        )
        track_current = [a['href'] for a in track_anchors if a['aria-current'] == 'page']
        self.assertIn('/orders/track/', track_current)

    def test_promotions_badge_visibility_for_nonzero_and_zero_active_promotions(self) -> None:
        resp_with_promo = self.client.get(reverse('menu:catalog'))
        header_with_promo = _extract_block(resp_with_promo.content.decode('utf-8'), _HEADER_RE)
        self.assertIn('border-db-crust/30', header_with_promo)

        Promotion.objects.all().update(is_active=False)
        cache.clear()

        resp_without_promo = self.client.get(reverse('menu:catalog'))
        header_without_promo = _extract_block(resp_without_promo.content.decode('utf-8'), _HEADER_RE)
        self.assertNotIn('border-db-crust/30', header_without_promo)

    @override_settings(SUPPORT_WORK_START_HOUR=9, SUPPORT_WORK_END_HOUR=23)
    def test_kitchen_status_reflects_open_closed_and_overridden_hours(self) -> None:
        kyiv_tz = ZoneInfo('Europe/Kyiv')
        open_dt = datetime(2026, 12, 18, 15, 0, tzinfo=kyiv_tz)
        closed_dt = datetime(2026, 12, 18, 23, 30, tzinfo=kyiv_tz)

        with patch('menu.selectors.home.timezone.localtime', return_value=open_dt):
            open_resp = self.client.get(reverse('menu:catalog'))
        open_html = open_resp.content.decode('utf-8')
        open_header = _extract_block(open_html, _HEADER_RE)
        open_footer = _extract_block(open_html, _FOOTER_RE)
        self.assertIn('Київ · до 23:00', open_header)
        self.assertIn('Київ · Відкрито 09:00 — 23:00', open_header)
        self.assertIn('09:00 — 23:00', open_footer)

        with patch('menu.selectors.home.timezone.localtime', return_value=closed_dt):
            closed_resp = self.client.get(reverse('menu:catalog'))
        closed_header = _extract_block(closed_resp.content.decode('utf-8'), _HEADER_RE)
        self.assertIn('Київ · з 09:00', closed_header)
        self.assertIn('Передзамовлення · з 09:00', closed_header)

    def test_rbac_guest_customer_courier_and_operator_header_rendering(self) -> None:
        guest_resp = self.client.get(reverse('menu:catalog'))
        guest_header = _extract_block(guest_resp.content.decode('utf-8'), _HEADER_RE)
        self.assertIn('Увійти', guest_header)
        self.assertNotIn('id="header-account-dropdown"', guest_header)
        self.assertNotIn('Пульт підтримки', guest_header)
        self.assertNotIn('Логи та дії', guest_header)
        self.assertIn('href="/orders/track/"', guest_header)

        customer = User.objects.create_user(
            email='nav-customer@example.com',
            password='NavTestPassword123!',
            role=Role.CUSTOMER,
        )
        self.client.force_login(customer)

        cust_no_order_resp = self.client.get(reverse('menu:catalog'))
        cust_no_order_header = _extract_block(cust_no_order_resp.content.decode('utf-8'), _HEADER_RE)
        self.assertIn('id="header-account-dropdown"', cust_no_order_header)
        self.assertIn('nav-customer@example.com', cust_no_order_header)
        self.assertIn('Мої замовлення', cust_no_order_header)
        self.assertIn(f'action="{reverse("accounts:logout")}"', cust_no_order_header)
        self.assertIn('csrfmiddlewaretoken', cust_no_order_header)
        self.assertNotIn('Пульт підтримки', cust_no_order_header)
        self.assertNotIn('/orders/tracking/', cust_no_order_header)

        active_order = Order.objects.create(
            user=customer,
            customer_name='Клієнт Навігації',
            customer_phone='+380501234567',
            delivery_address='Київ, вул. Хрещатик, 1',
            total_amount=Decimal('360.00'),
            status=OrderStatus.PREPARING,
        )
        cust_active_resp = self.client.get(reverse('menu:catalog'))
        cust_active_header = _extract_block(cust_active_resp.content.decode('utf-8'), _HEADER_RE)
        expected_tracking_url = reverse(
            'orders:tracking', kwargs={'order_number': active_order.order_number}
        )
        self.assertIn(f'href="{expected_tracking_url}"', cust_active_header)
        self.assertIn(f'Активне замовлення {active_order.order_number}', cust_active_header)

        active_order.status = OrderStatus.DELIVERED
        active_order.save(update_fields=['status'])
        cust_delivered_resp = self.client.get(reverse('menu:catalog'))
        cust_delivered_header = _extract_block(
            cust_delivered_resp.content.decode('utf-8'), _HEADER_RE
        )
        self.assertNotIn(f'href="{expected_tracking_url}"', cust_delivered_header)

        courier = User.objects.create_user(
            email='nav-courier@example.com',
            password='NavTestPassword123!',
            role=Role.COURIER,
        )
        Order.objects.create(
            user=courier,
            customer_name='Курʼєр',
            customer_phone='+380501112233',
            delivery_address='Київ, вул. Тестова, 2',
            total_amount=Decimal('250.00'),
            status=OrderStatus.ON_WAY,
        )
        self.client.force_login(courier)
        courier_resp = self.client.get(reverse('menu:catalog'))
        courier_header = _extract_block(courier_resp.content.decode('utf-8'), _HEADER_RE)
        self.assertIn('id="header-account-dropdown"', courier_header)
        self.assertIn('nav-courier@example.com', courier_header)
        self.assertNotIn('Мої замовлення', courier_header)
        self.assertNotIn('Пульт підтримки', courier_header)
        self.assertNotIn('/orders/tracking/', courier_header)

        operator = User.objects.create_user(
            email='nav-admin@example.com',
            password='NavTestPassword123!',
            role=Role.RESTAURANT_ADMIN,
        )
        self.client.force_login(operator)
        operator_resp = self.client.get(reverse('menu:catalog'))
        operator_header = _extract_block(operator_resp.content.decode('utf-8'), _HEADER_RE)
        self.assertIn('<span class="hidden xl:inline">Підтримка</span>', operator_header)
        self.assertIn('<span class="hidden xl:inline">Логи та дії</span>', operator_header)
        self.assertIn('Пульт підтримки', operator_header)
        self.assertNotIn('Мої замовлення', operator_header)
        self.assertNotIn('/orders/tracking/', operator_header)

    def test_oob_cart_total_header_sync_on_add_badge_update_remove_and_clear(self) -> None:
        empty_page = self.client.get(reverse('menu:catalog'))
        empty_header = _extract_block(empty_page.content.decode('utf-8'), _HEADER_RE)
        self.assertIn('<span id="cart-total-header" class="hidden"></span>', empty_header)

        add_resp = self.client.post(
            reverse('orders:cart_add', kwargs={'dish_id': self.dish_pizza.id}),
            {'quantity': '2'},
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(add_resp.status_code, 200)
        add_html = add_resp.content.decode('utf-8')
        self.assertIn('id="cart-badge"', add_html)
        self.assertIn('id="cart-badge-mobile" hx-swap-oob="true"', add_html)
        self.assertIn('id="cart-total-header" hx-swap-oob="true"', add_html)
        self.assertIn('500 ₴', add_html)

        badge_resp = self.client.get(reverse('orders:cart_badge'))
        self.assertEqual(badge_resp.status_code, 200)
        badge_html = badge_resp.content.decode('utf-8')
        self.assertIn('id="cart-total-header" hx-swap-oob="true"', badge_html)
        self.assertIn('500 ₴', badge_html)

        filled_page = self.client.get(reverse('menu:catalog'))
        filled_header = _extract_block(filled_page.content.decode('utf-8'), _HEADER_RE)
        self.assertIn('id="cart-total-header"', filled_header)
        self.assertIn('whitespace-nowrap', filled_header)
        self.assertIn('500 ₴', filled_header)

        history_restore_resp = self.client.get(
            reverse('orders:cart'),
            HTTP_HX_REQUEST='true',
            HTTP_HX_HISTORY_RESTORE_REQUEST='true',
        )
        self.assertEqual(history_restore_resp.status_code, 200)
        history_html = history_restore_resp.content.decode('utf-8')
        self.assertEqual(history_html.count('id="cart-total-header"'), 1)
        self.assertEqual(history_html.count('id="cart-badge"'), 1)
        self.assertEqual(history_html.count('id="cart-drawer-count"'), 1)
        self.assertNotIn('hx-swap-oob="true"', history_html)

        delivery_hx_resp = self.client.get(reverse('delivery'), HTTP_HX_REQUEST='true')
        self.assertEqual(delivery_hx_resp.status_code, 200)
        delivery_hx_html = delivery_hx_resp.content.decode('utf-8')
        self.assertEqual(delivery_hx_html.count('id="cart-total-header"'), 1)
        self.assertEqual(delivery_hx_html.count('id="cart-drawer-count"'), 1)
        self.assertNotIn('hx-swap-oob="true"', delivery_hx_html)

        guest_token = self.client.session.get('guest_token')
        cart = Cart.objects.get(guest_token=guest_token, user__isnull=True)
        item = cart.items.first()

        drawer_update_resp = self.client.post(
            reverse('orders:cart_update', kwargs={'item_id': item.id}),
            {'quantity': '3'},
            HTTP_HX_REQUEST='true',
            HTTP_HX_TARGET='cart-drawer-container',
        )
        self.assertEqual(drawer_update_resp.status_code, 200)
        drawer_update_html = drawer_update_resp.content.decode('utf-8')
        self.assertIn('id="cart-total-header" hx-swap-oob="true"', drawer_update_html)
        self.assertIn('750 ₴', drawer_update_html)

        cart_update_resp = self.client.post(
            reverse('orders:cart_update', kwargs={'item_id': item.id}),
            {'quantity': '1'},
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(cart_update_resp.status_code, 200)
        cart_update_html = cart_update_resp.content.decode('utf-8')
        self.assertIn('id="cart-total-header" hx-swap-oob="true"', cart_update_html)
        self.assertIn('250 ₴', cart_update_html)

        drawer_remove_resp = self.client.post(
            reverse('orders:cart_remove', kwargs={'item_id': item.id}),
            HTTP_HX_REQUEST='true',
            HTTP_HX_TARGET='cart-drawer-container',
        )
        self.assertEqual(drawer_remove_resp.status_code, 200)
        self.assertIn(
            '<span id="cart-total-header" hx-swap-oob="true" class="hidden"></span>',
            drawer_remove_resp.content.decode('utf-8'),
        )

        self.client.post(
            reverse('orders:cart_add', kwargs={'dish_id': self.dish_sushi.id}),
            {'quantity': '1'},
            HTTP_HX_REQUEST='true',
        )
        clear_resp = self.client.post(
            reverse('orders:cart_clear'),
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(clear_resp.status_code, 200)
        self.assertIn(
            '<span id="cart-total-header" hx-swap-oob="true" class="hidden"></span>',
            clear_resp.content.decode('utf-8'),
        )

    def test_debug_grid_toggle_is_outside_header_when_debug_true_and_absent_when_false(self) -> None:
        with override_settings(DEBUG=True):
            debug_resp = self.client.get(reverse('menu:catalog'))
        debug_html = debug_resp.content.decode('utf-8')
        debug_header = _extract_block(debug_html, _HEADER_RE)
        self.assertNotIn('data-toggle-grid', debug_header)
        self.assertIn('data-toggle-grid', debug_html)
        self.assertIn('fixed bottom-4 left-4 z-40', debug_html)
        self.assertIn('id="grid-overlay"', debug_html)
        self.assertIn('function toggleGrid()', debug_html)
        self.assertIn("e.code !== 'KeyG'", debug_html)

        with override_settings(DEBUG=False):
            prod_resp = self.client.get(reverse('menu:catalog'))
        prod_html = prod_resp.content.decode('utf-8')
        self.assertNotIn('data-toggle-grid', prod_html)
        self.assertNotIn('id="grid-overlay"', prod_html)
        self.assertNotIn('function toggleGrid()', prod_html)

    def test_quick_search_panel_mobile_menu_and_csp_hygiene(self) -> None:
        response = self.client.get(reverse('menu:catalog'))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode('utf-8')
        header_html = _extract_block(html, _HEADER_RE)

        self.assertIn('id="header-search-panel"', header_html)
        self.assertIn('x-ref="headerSearchInput"', header_html)
        self.assertIn(f'hx-get="{reverse("menu:suggest")}"', header_html)
        self.assertIn('hx-trigger="input changed delay:250ms, search"', header_html)
        self.assertIn('hx-target="#header-search-results"', header_html)
        self.assertIn('hx-indicator="#header-search-spinner"', header_html)
        self.assertIn('aria-label="Пошук страв"', header_html)
        self.assertIn('searchOpen ? (searchOpen = false) : openSearch()', header_html)
        self.assertIn('searchOpen = false; mobileOpen = !mobileOpen', header_html)
        self.assertIn('htmx:beforeSwap', html)
        self.assertIn("detail.target.id === 'header-search-results'", html)

        self.assertIn('id="mobile-nav-drawer"', header_html)
        self.assertIn('id="mobile-menu-categories"', header_html)
        self.assertIn('id="cart-badge-mobile"', header_html)
        self.assertGreaterEqual(header_html.count('min-w-[44px] min-h-[44px]'), 3)

        self.assertEqual(header_html.count('@click="$dispatch(\'open-cart-drawer\')"'), 2)
        self.assertNotIn('onclick=', header_html)
        self.assertNotIn('onchange=', header_html)

        for match in _SCRIPT_RE.finditer(html):
            attrs = match.group('attrs') or ''
            body = (match.group('body') or '').strip()
            if 'src=' in attrs or 'application/ld+json' in attrs or 'application/json' in attrs:
                continue
            if body:
                self.assertIn('nonce=', attrs, f'Inline script missing nonce: {attrs}')

    def test_footer_renders_fallback_category_links_when_no_active_categories_exist(self) -> None:
        Category.objects.all().update(is_active=False)
        cache.clear()

        response = self.client.get(reverse('delivery'))
        self.assertEqual(response.status_code, 200)
        footer_html = _extract_block(response.content.decode('utf-8'), _FOOTER_RE)
        for fallback_slug in ('burgers', 'pizza', 'bowls-salads', 'desserts'):
            self.assertIn(f'href="/menu/?category={fallback_slug}"', footer_html)
        self.assertIn('href="/menu/promotions/"', footer_html)
        self.assertIn('href="/delivery/"', footer_html)
        self.assertIn('href="/orders/track/"', footer_html)
        self.assertIn('href="/orders/cart/"', footer_html)
        self.assertIn('href="/accounts/profile/"', footer_html)
        self.assertIn('href="/about/"', footer_html)

    def test_mobile_header_touch_targets_search_panel_scroll_and_chat_toggle_stacking(self) -> None:
        response = self.client.get(reverse('home'))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode('utf-8')
        header_html = _extract_block(html, _HEADER_RE)

        mobile_bar_match = re.search(
            r'<div class="flex md:hidden items-center justify-between h-16 gap-2 relative">'
            r'[\s\S]*?<div\s+id="mobile-nav-drawer"',
            header_html,
        )
        self.assertIsNotNone(mobile_bar_match)
        mobile_logo_match = re.search(r'<a\s+href="/"[^>]*>', mobile_bar_match.group(0))
        self.assertIsNotNone(mobile_logo_match)
        self.assertIn('min-h-[44px]', mobile_logo_match.group(0))

        search_panel_match = re.search(r'<div\s+id="header-search-panel"[\s\S]*?>', header_html)
        self.assertIsNotNone(search_panel_match)
        search_panel_tag = search_panel_match.group(0)
        self.assertIn('overflow-y-auto', search_panel_tag)
        self.assertIn('max-h-[calc(100vh-5rem)]', search_panel_tag)

        chat_toggle_match = re.search(r'<button\s+id="ai-chat-toggle-btn"[\s\S]*?>', html)
        self.assertIsNotNone(chat_toggle_match)
        chat_toggle_tag = chat_toggle_match.group(0)
        self.assertIn('z-30', chat_toggle_tag)
        self.assertNotIn('z-40', chat_toggle_tag)
