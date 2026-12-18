from decimal import Decimal
from typing import Any, cast
from unittest.mock import patch
from urllib.parse import quote

from asgiref.sync import async_to_sync
from django.core.cache import cache
from django.db import connection
from django.test import AsyncClient, TestCase
from django.urls import resolve, reverse

from menu.models import Category, Dish
from menu.selectors import suggest_dishes
from menu.views import menu_suggest_view


class SuggestDishesSelectorTests(TestCase):
    def setUp(self) -> None:
        self.cat_pizza = Category.objects.create(
            name='Піца',
            slug='pizza',
            display_order=1,
            is_active=True,
        )
        self.cat_burgers = Category.objects.create(
            name='Бургери',
            slug='burgers',
            display_order=2,
            is_active=True,
        )
        self.cat_hidden = Category.objects.create(
            name='Архівна Піца',
            slug='archived-pizza',
            display_order=3,
            is_active=False,
        )

        self.dish_prefix_b = Dish.objects.create(
            category=self.cat_pizza,
            title='Піца Пепероні',
            slug='pizza-pepperoni',
            price=Decimal('320.00'),
            weight_grams=480,
            ingredients='томати, пепероні, моцарела',
            description='Класична гостра страва',
            is_available=True,
        )
        self.dish_prefix_a = Dish.objects.create(
            category=self.cat_pizza,
            title='Піца Маргарита',
            slug='pizza-margarita',
            price=Decimal('260.00'),
            weight_grams=450,
            ingredients='томати, базилік, моцарела',
            description='Італійська класика',
            is_available=True,
        )
        self.dish_contains = Dish.objects.create(
            category=self.cat_burgers,
            title='Міні-піца Бургер',
            slug='mini-pizza-burger',
            price=Decimal('290.00'),
            weight_grams=360,
            ingredients='яловичина, чедер',
            description='Авторський мікс',
            is_available=True,
        )
        self.dish_category_match = Dish.objects.create(
            category=self.cat_pizza,
            title='Кальцоне з куркою',
            slug='calzone-chicken',
            price=Decimal('275.00'),
            weight_grams=420,
            ingredients='курка, вершковий соус',
            description='Закритий пиріг з печі',
            is_available=True,
        )
        self.dish_ingredient_match = Dish.objects.create(
            category=self.cat_burgers,
            title='Фокача домашня',
            slug='focaccia-home',
            price=Decimal('140.00'),
            weight_grams=220,
            ingredients='тісто для піца-основи, розмарин',
            description='Хрусткий хліб',
            is_available=True,
        )
        self.dish_description_match = Dish.objects.create(
            category=self.cat_burgers,
            title='Соус фірмовий',
            slug='signature-sauce',
            price=Decimal('45.00'),
            weight_grams=60,
            ingredients='томати, часник',
            description='Ідеально пасує коли замовляєте піца сет',
            is_available=True,
        )
        self.dish_unavailable = Dish.objects.create(
            category=self.cat_pizza,
            title='Піца Недоступна',
            slug='pizza-unavailable',
            price=Decimal('300.00'),
            weight_grams=450,
            is_available=False,
        )
        self.dish_inactive_category = Dish.objects.create(
            category=self.cat_hidden,
            title='Піца Прихована',
            slug='pizza-hidden',
            price=Decimal('310.00'),
            weight_grams=450,
            is_available=True,
        )
        self.dish_latin = Dish.objects.create(
            category=self.cat_burgers,
            title='Double Smash Burger',
            slug='double-smash-burger',
            price=Decimal('340.00'),
            weight_grams=380,
            ingredients='beef, cheddar, brioche',
            description='Juicy double burger',
            is_available=True,
        )

    def test_cyrillic_search_priority_and_single_query(self) -> None:
        with self.assertNumQueries(1):
            results = suggest_dishes('піца', limit=6)

        titles = [dish.title for dish in results]
        self.assertEqual(
            titles,
            [
                'Піца Маргарита',
                'Піца Пепероні',
                'Міні-піца Бургер',
                'Кальцоне з куркою',
                'Соус фірмовий',
                'Фокача домашня',
            ],
        )
        self.assertNotIn('Піца Недоступна', titles)
        self.assertNotIn('Піца Прихована', titles)
        self.assertIn('embedding', results[0].get_deferred_fields())

    def test_multiword_cyrillic_and_latin_case_insensitive_search(self) -> None:
        cyrillic_results = suggest_dishes('піца маргарита')
        self.assertEqual([d.slug for d in cyrillic_results], ['pizza-margarita'])

        latin_results = suggest_dishes('sMaSh')
        self.assertEqual([d.slug for d in latin_results], ['double-smash-burger'])

    def test_short_query_and_non_positive_limit_return_empty_without_queries(self) -> None:
        with self.assertNumQueries(0):
            self.assertEqual(suggest_dishes(''), [])
            self.assertEqual(suggest_dishes('   '), [])
            self.assertEqual(suggest_dishes('п'), [])
            self.assertEqual(suggest_dishes('  п  '), [])
            self.assertEqual(suggest_dishes('піца', limit=0), [])
            self.assertEqual(suggest_dishes('піца', limit=-3), [])
            self.assertEqual(suggest_dishes('піца', limit=False), [])
            self.assertEqual(suggest_dishes('піца', limit=True), [])
            self.assertEqual(suggest_dishes('піца', limit=cast(Any, None)), [])
            self.assertEqual(suggest_dishes('піца', limit=cast(Any, '6')), [])
            self.assertEqual(suggest_dishes('піца', limit=cast(Any, 2.5)), [])
            self.assertEqual(suggest_dishes('\x00\x00'), [])
            self.assertEqual(suggest_dishes('п' + ' ' * 120 + 'іца'), [])

    def test_cyrillic_prepositions_hyphens_apostrophes_and_nul_sanitization(self) -> None:
        vegan_pizza = Dish.objects.create(
            category=self.cat_pizza,
            title='Піца Веганська з Артишоками',
            slug='pizza-vegan-artichoke',
            price=Decimal('310.00'),
            weight_grams=460,
            is_available=True,
        )
        mini_burgers = Dish.objects.create(
            category=self.cat_burgers,
            title='Міні-бургери Слайдери Тріо',
            slug='mini-burgers-sliders',
            price=Decimal('350.00'),
            weight_grams=420,
            is_available=True,
        )
        bbq_pizza = Dish.objects.create(
            category=self.cat_pizza,
            title="Піца BBQ М'ясний Карнавал",
            slug='pizza-bbq-meat',
            price=Decimal('340.00'),
            weight_grams=490,
            is_available=True,
        )

        self.assertEqual(
            [d.pk for d in suggest_dishes('піца веганська з артишоками')],
            [vegan_pizza.pk],
        )
        self.assertEqual(
            [d.pk for d in suggest_dishes('міні-бургери слайдери тріо')],
            [mini_burgers.pk],
        )
        self.assertEqual(
            [d.pk for d in suggest_dishes("піца bbq м'ясний карнавал")],
            [bbq_pizza.pk],
        )
        self.assertEqual(
            [d.pk for d in suggest_dishes('піца\x00 маргарита')],
            [self.dish_prefix_a.pk],
        )

    def test_non_sqlite_branch_uses_single_query_priority(self) -> None:
        with patch.object(connection, 'vendor', 'postgresql'):
            with self.assertNumQueries(1):
                results = suggest_dishes('Double', limit=6)
        self.assertEqual([d.slug for d in results], ['double-smash-burger'])

    def test_limit_caps_results_and_truncates_long_query(self) -> None:
        for idx in range(8):
            Dish.objects.create(
                category=self.cat_pizza,
                title=f'Піца Серія {idx:02d}',
                slug=f'pizza-series-{idx:02d}',
                price=Decimal('250.00'),
                weight_grams=400,
                is_available=True,
            )

        self.assertEqual(len(suggest_dishes('піца')), 6)
        self.assertEqual(len(suggest_dishes('піца', limit=3)), 3)

        long_prefix = 'А' * 100
        long_dish = Dish.objects.create(
            category=self.cat_pizza,
            title=long_prefix + ' Завершення',
            slug='long-title-dish',
            price=Decimal('200.00'),
            weight_grams=300,
            is_available=True,
        )
        results = suggest_dishes(long_prefix + 'X' * 50)
        self.assertEqual([d.pk for d in results], [long_dish.pk])

    def test_sql_wildcard_characters_are_treated_literally(self) -> None:
        self.assertEqual(suggest_dishes('%%'), [])
        self.assertEqual(suggest_dishes('__'), [])


class MenuSuggestViewTests(TestCase):
    def setUp(self) -> None:
        cache.clear()
        self.url = reverse('menu:suggest')
        self.cat_pizza = Category.objects.create(
            name='Піца',
            slug='pizza',
            display_order=1,
            is_active=True,
        )
        self.cat_inactive = Category.objects.create(
            name='Прихована',
            slug='hidden',
            display_order=2,
            is_active=False,
        )
        self.dish_margarita = Dish.objects.create(
            category=self.cat_pizza,
            title='Піца Маргарита',
            slug='pizza-margarita',
            price=Decimal('265.00'),
            weight_grams=450,
            ingredients='томати, моцарела',
            is_available=True,
        )
        self.dish_burger = Dish.objects.create(
            category=self.cat_pizza,
            title='Classic Cheese Burger',
            slug='classic-cheese-burger',
            price=Decimal('310.50'),
            weight_grams=390,
            ingredients='beef, cheese',
            is_available=True,
        )
        self.dish_unavailable = Dish.objects.create(
            category=self.cat_pizza,
            title='Піца Архів',
            slug='pizza-archive',
            price=Decimal('250.00'),
            weight_grams=400,
            is_available=False,
        )
        self.dish_hidden_cat = Dish.objects.create(
            category=self.cat_inactive,
            title='Піца Секретна',
            slug='pizza-secret',
            price=Decimal('270.00'),
            weight_grams=400,
            is_available=True,
        )

    def tearDown(self) -> None:
        cache.clear()

    def _assert_suggest_headers(self, response) -> None:
        self.assertEqual(response['Cache-Control'], 'no-store')
        vary_tokens = [v.strip() for v in response.headers.get('Vary', '').split(',')]
        self.assertIn('HX-Request', vary_tokens)

    def test_url_resolves_to_suggest_view_without_slug_dispatch_conflict(self) -> None:
        self.assertEqual(self.url, '/menu/suggest/')
        self.assertIs(resolve('/menu/suggest/').func, menu_suggest_view)

        Dish.objects.create(
            category=self.cat_pizza,
            title='Конфліктна страва',
            slug='suggest',
            price=Decimal('199.00'),
            weight_grams=300,
            is_available=True,
        )
        response = self.client.get('/menu/suggest/', {'q': 'Піца'})
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'menu/_search_suggest.html')
        self.assertNotContains(response, '<!DOCTYPE html>')

    def test_get_suggest_cyrillic_and_latin_results_and_headers(self) -> None:
        response = self.client.get(self.url, {'q': 'піца'})
        self.assertEqual(response.status_code, 200)
        self._assert_suggest_headers(response)
        self.assertTemplateUsed(response, 'menu/_search_suggest.html')

        html = response.content.decode('utf-8')
        self.assertIn('Піца Маргарита', html)
        self.assertIn('265 ₴', html)
        self.assertIn(f'href="{self.dish_margarita.get_absolute_url()}"', html)
        self.assertIn(f'/menu/?q={quote("піца")}', html)
        self.assertIn('Усі результати за запитом «піца»', html)
        self.assertNotIn('Піца Архів', html)
        self.assertNotIn('Піца Секретна', html)

        latin_resp = self.client.get(self.url, {'q': 'burger'})
        self.assertEqual(latin_resp.status_code, 200)
        latin_html = latin_resp.content.decode('utf-8')
        self.assertIn('Classic Cheese Burger', latin_html)
        self.assertIn('310,50 ₴', latin_html)

    def test_suggest_renders_thumbnail_when_image_present_and_fallback_when_absent(self) -> None:
        Dish.objects.filter(pk=self.dish_margarita.pk).update(image='dishes/margarita.jpg')
        storage = Dish._meta.get_field('image').storage
        with (
            patch.object(storage, 'exists', return_value=False),
            patch.object(storage, 'url', return_value='/media/dishes/margarita.jpg'),
        ):
            resp_with_img = self.client.get(self.url, {'q': 'Маргарита'})
        self.assertEqual(resp_with_img.status_code, 200)
        self.assertContains(resp_with_img, 'src="/media/dishes/margarita.jpg"')

        resp_without_img = self.client.get(self.url, {'q': 'Classic'})
        self.assertEqual(resp_without_img.status_code, 200)
        self.assertNotContains(resp_without_img, '<img')
        self.assertContains(resp_without_img, '<svg')

    def test_suggest_caps_results_at_six(self) -> None:
        for idx in range(8):
            Dish.objects.create(
                category=self.cat_pizza,
                title=f'Піца Хіт {idx:02d}',
                slug=f'pizza-hit-{idx:02d}',
                price=Decimal('220.00'),
                weight_grams=410,
                is_available=True,
            )
        response = self.client.get(self.url, {'q': 'Піца Хіт'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context['dishes']), 6)

    def test_short_or_missing_query_returns_too_short_state(self) -> None:
        for params in ({}, {'q': ''}, {'q': '   '}, {'q': 'п'}):
            response = self.client.get(self.url, params)
            self.assertEqual(response.status_code, 200)
            self._assert_suggest_headers(response)
            self.assertTrue(response.context['too_short'])
            self.assertEqual(response.context['dishes'], [])
            self.assertContains(response, 'Введіть щонайменше 2 символи для пошуку')

    def test_empty_results_show_ai_concierge_cta_without_provider_mentions(self) -> None:
        response = self.client.get(self.url, {'q': 'неіснуючастрава'})
        self.assertEqual(response.status_code, 200)
        html = response.content.decode('utf-8')
        self.assertIn('Нічого не знайдено за запитом «неіснуючастрава»', html)
        self.assertIn('Запитати AI-консьєржа', html)
        self.assertIn("searchOpen = false; $dispatch('open-ai-chat'", html)
        lowered = html.lower()
        for forbidden in ('gemini', 'mistral', 'llm', 'gpt'):
            self.assertNotIn(forbidden, lowered)

    def test_xss_payload_is_escaped_in_empty_and_matching_states(self) -> None:
        xss_query = '<script>alert(1)</script>'
        response = self.client.get(self.url, {'q': xss_query})
        self.assertEqual(response.status_code, 200)
        html = response.content.decode('utf-8')
        self.assertNotIn('<script>alert(1)</script>', html)
        self.assertNotIn('<script>', html)
        self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt;', html)
        self.assertIn(r'\u003Cscript\u003Ealert(1)\u003C/script\u003E', html)

        attr_xss = '\'"><img src=x onerror=alert(1)>'
        resp_attr = self.client.get(self.url, {'q': attr_xss})
        self.assertEqual(resp_attr.status_code, 200)
        attr_html = resp_attr.content.decode('utf-8')
        self.assertNotIn('<img src=x onerror=alert(1)>', attr_html)
        self.assertNotIn('onerror=alert(1)>', attr_html)

        Dish.objects.create(
            category=self.cat_pizza,
            title='Піца <script>alert(1)</script> Спец',
            slug='pizza-xss-title',
            price=Decimal('299.00'),
            weight_grams=430,
            is_available=True,
        )
        matched_resp = self.client.get(self.url, {'q': xss_query})
        self.assertEqual(matched_resp.status_code, 200)
        matched_html = matched_resp.content.decode('utf-8')
        self.assertNotIn('<script>alert(1)</script>', matched_html)
        self.assertNotIn('<script>', matched_html)
        self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt;', matched_html)
        self.assertIn(f'/menu/?q={quote(xss_query, safe="")}', matched_html)

    def test_long_query_is_truncated_to_100_chars_in_view(self) -> None:
        raw_query = '  ' + ('Б' * 130) + '  '
        response = self.client.get(self.url, {'q': raw_query})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['query'], 'Б' * 100)
        self._assert_suggest_headers(response)

        padded_resp = self.client.get(self.url, {'q': 'п' + ' ' * 120 + 'іца'})
        self.assertEqual(padded_resp.status_code, 200)
        self.assertTrue(padded_resp.context['too_short'])
        self.assertEqual(padded_resp.context['query'], 'п')
        self.assertEqual(padded_resp.context['dishes'], [])

        nul_only_resp = self.client.get(self.url, {'q': '\x00\x00\x00'})
        self.assertEqual(nul_only_resp.status_code, 200)
        self.assertTrue(nul_only_resp.context['too_short'])
        self.assertEqual(nul_only_resp.context['query'], '')

        nul_mixed_resp = self.client.get(self.url, {'q': 'пі\x00ца'})
        self.assertEqual(nul_mixed_resp.status_code, 200)
        self.assertFalse(nul_mixed_resp.context['too_short'])
        self.assertEqual(nul_mixed_resp.context['query'], 'піца')
        self.assertContains(nul_mixed_resp, 'Піца Маргарита')

    def test_suggest_view_executes_single_query_and_is_async_client_safe(self) -> None:
        with self.assertNumQueries(1):
            response = self.client.get(self.url, {'q': 'піца'})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Піца Маргарита')

        async def _fetch_async():
            async_client = AsyncClient()
            return await async_client.get(self.url, {'q': 'піца'})

        async_resp = async_to_sync(_fetch_async)()
        self.assertEqual(async_resp.status_code, 200)
        self._assert_suggest_headers(async_resp)
        self.assertContains(async_resp, 'Піца Маргарита')

    def test_rate_limit_fallback_unknown_ip(self) -> None:
        with patch(
            'menu.views.consume_rate_limit',
            return_value=(False, 0),
        ) as mock_rl:
            response = self.client.get(self.url, {'q': 'піца'}, REMOTE_ADDR='')
        self.assertEqual(response.status_code, 200)
        mock_rl.assert_called_once_with('menu_suggest_ip', 'unknown', limit=60, period=60)

    def test_rate_limit_returns_429_with_retry_after_and_headers(self) -> None:
        with patch(
            'menu.views.consume_rate_limit',
            return_value=(True, 42),
        ) as mock_rl:
            response = self.client.get(self.url, {'q': 'піца'})

        mock_rl.assert_called_once_with('menu_suggest_ip', '127.0.0.1', limit=60, period=60)
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response['Retry-After'], '42')
        self._assert_suggest_headers(response)
        self.assertTrue(response.context['rate_limited'])
        self.assertContains(response, 'Забагато пошукових запитів', status_code=429)

    def test_real_rate_limit_counter_blocks_after_60_requests(self) -> None:
        for _ in range(60):
            ok_resp = self.client.get(self.url, {'q': 'піца'})
            self.assertEqual(ok_resp.status_code, 200)

        blocked_resp = self.client.get(self.url, {'q': 'піца'})
        self.assertEqual(blocked_resp.status_code, 429)
        self.assertGreaterEqual(int(blocked_resp['Retry-After']), 1)
        self._assert_suggest_headers(blocked_resp)

    def test_non_get_methods_return_405(self) -> None:
        for method in ('post', 'put', 'delete'):
            response = getattr(self.client, method)(self.url, {'q': 'піца'})
            self.assertEqual(response.status_code, 405)
