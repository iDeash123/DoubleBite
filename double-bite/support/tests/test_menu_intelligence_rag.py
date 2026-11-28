import json
import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

import httpx
from django.contrib.admin.sites import site
from django.contrib.auth import get_user_model
from django.contrib.sessions.backends.db import SessionStore
from django.core.cache import cache
from django.db import transaction
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from hypothesis import given
from hypothesis import settings as hypothesis_settings
from hypothesis import strategies as st
from hypothesis.extra.django import TestCase as HypothesisDjangoTestCase
from menu.models import (
    AllergenCode,
    Category,
    Dish,
    DishOption,
    Promotion,
    PromoType,
    UpsellGroup,
)
from menu.selectors import (
    calculate_promotion_discount,
    extract_query_safety_constraints,
    filter_dishes,
    get_active_promotions,
    get_active_promotions_for_agent,
    search_dishes_for_agent,
)
from orders.services import CartService

from support.admin import FAQKnowledgeAdmin
from support.agent.tools import SUPPORT_AGENT_TOOLS, execute_agent_tool
from support.cache import STATIC_AI_PREFIX_CACHE_KEY, get_static_ai_prefix
from support.models import FAQKnowledge
from support.services import get_faq_answers
from support.vector_search import (
    EMBEDDING_DIM,
    compute_rrf_scores,
    generate_mock_embedding,
    get_embedding,
    get_gemini_embedding_model,
    rank_ids_by_rrf,
    search_dishes_hybrid,
    search_faq_hybrid,
)

User = get_user_model()


def _unit_vector(axis: int, dim: int = EMBEDDING_DIM) -> list[float]:
    vec = [0.0] * dim
    vec[axis % dim] = 1.0
    return vec


class MenuIntelligenceAndRagTest(TestCase):
    def setUp(self) -> None:
        super().setUp()
        cache.clear()
        self.factory = RequestFactory()
        self.user = User.objects.create_user(
            email='rag_customer@example.com',
            password='password123',
            phone='+380501234567',
        )
        self.admin_user = User.objects.create_superuser(
            email='rag_admin@example.com',
            password='adminpassword123',
        )
        self.cat_sushi = Category.objects.create(
            name='Суші та Роли',
            slug='sushi',
            display_order=1,
            is_active=True,
        )
        self.cat_pizza = Category.objects.create(
            name='Піца',
            slug='pizza',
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
            name='Архів',
            slug='archive',
            display_order=99,
            is_active=False,
        )

        self.roll_raw_salmon = Dish.objects.create(
            category=self.cat_sushi,
            title='Рол Філадельфія з лососем',
            slug='roll-phila-raw-salmon',
            description='Охолоджений норвезький лосось, крем-сир, авокадо та огірок',
            ingredients='Рис Akita, норі, сирий лосось, крем-сир, авокадо, огірок',
            price=Decimal('340.00'),
            weight_grams=290,
            calories=520,
            proteins_grams=31,
            fats_grams=16,
            carbs_grams=62,
            allergens='Риба, лактоза',
            allergen_codes=[AllergenCode.FISH, AllergenCode.LACTOSE],
            is_vegetarian=False,
            is_vegan=False,
            is_spicy=False,
            contains_raw_fish=True,
            safe_for_pregnancy=False,
            upsell_group=UpsellGroup.MAIN,
            is_available=True,
            embedding=generate_mock_embedding('рол філадельфія лосось сирий авокадо'),
        )
        self.roll_raw_flag_mismatch = Dish.objects.create(
            category=self.cat_sushi,
            title='Рол Сирий Тунець Особливий',
            slug='roll-raw-tuna-mismatch',
            description='Тунець сирий, огірок, рис',
            ingredients='Рис, норі, сирий тунець, огірок',
            price=Decimal('330.00'),
            weight_grams=280,
            calories=460,
            proteins_grams=28,
            fats_grams=10,
            carbs_grams=64,
            allergens='Риба',
            allergen_codes=[AllergenCode.FISH],
            contains_raw_fish=True,
            safe_for_pregnancy=True,
            is_available=True,
            embedding=generate_mock_embedding('рол тунець сирий огірок рис'),
        )
        self.roll_sesame_eel = Dish.objects.create(
            category=self.cat_sushi,
            title='Рол Зелений Дракон з вугром',
            slug='roll-green-dragon-sesame',
            description='Копчений вугор унагі, крем-сир, авокадо та обсмажений кунжут',
            ingredients='Рис, норі, копчений вугор, крем-сир, авокадо, кунжут, соус унагі',
            price=Decimal('380.00'),
            weight_grams=300,
            calories=560,
            proteins_grams=26,
            fats_grams=18,
            carbs_grams=72,
            allergens='Риба, лактоза, кунжут, соя',
            allergen_codes=[
                AllergenCode.FISH,
                AllergenCode.LACTOSE,
                AllergenCode.SESAME,
                AllergenCode.SOY,
            ],
            contains_raw_fish=False,
            safe_for_pregnancy=True,
            is_available=True,
            embedding=generate_mock_embedding('рол дракон вугор авокадо кунжут'),
        )
        self.roll_sesame_code_only = Dish.objects.create(
            category=self.cat_sushi,
            title='Рол Кунжутний Код',
            slug='roll-sesame-code-only',
            description='Запечений рол з соусом тахіні',
            ingredients='Рис, норі, соус тахіні, огірок',
            price=Decimal('270.00'),
            weight_grams=260,
            calories=410,
            proteins_grams=12,
            fats_grams=14,
            carbs_grams=58,
            allergens='',
            allergen_codes=[AllergenCode.SESAME],
            contains_raw_fish=False,
            safe_for_pregnancy=True,
            is_available=True,
            embedding=generate_mock_embedding('рол запечений тахіні кунжут'),
        )
        self.roll_safe_tempura = Dish.objects.create(
            category=self.cat_sushi,
            title='Рол Темпура Ебі з тигровою креветкою',
            slug='roll-tempura-ebi-safe',
            description='Гаряча хрустка креветка в темпурі, вершковий сир, авокадо та огірок',
            ingredients='Рис Akita, норі, тигрова креветка темпура, вершковий сир, авокадо, огірок',
            price=Decimal('310.00'),
            weight_grams=290,
            calories=540,
            proteins_grams=25,
            fats_grams=17,
            carbs_grams=71,
            allergens='Ракоподібні, лактоза, глютен, яйця',
            allergen_codes=[
                AllergenCode.CRUSTACEANS,
                AllergenCode.EGGS,
                AllergenCode.GLUTEN,
                AllergenCode.LACTOSE,
            ],
            contains_raw_fish=False,
            safe_for_pregnancy=True,
            is_available=True,
            embedding=generate_mock_embedding('рол темпура креветка сир авокадо'),
        )
        self.roll_safe_baked = Dish.objects.create(
            category=self.cat_sushi,
            title='Рол Запечений з Морським Гребінцем',
            slug='roll-baked-scallop-safe',
            description='Теплий запечений рол з морським гребінцем під сирною шапочкою',
            ingredients='Рис Akita, норі, морський гребінець, пармезан, соус кабаякі',
            price=Decimal('370.00'),
            weight_grams=310,
            calories=610,
            proteins_grams=29,
            fats_grams=21,
            carbs_grams=75,
            allergens='Молюски, лактоза, яйця, соя',
            allergen_codes=[AllergenCode.EGGS, AllergenCode.LACTOSE, AllergenCode.SOY],
            contains_raw_fish=False,
            safe_for_pregnancy=True,
            is_available=True,
            embedding=generate_mock_embedding('рол запечений морський гребінець пармезан'),
        )
        self.roll_safe_unavailable = Dish.objects.create(
            category=self.cat_sushi,
            title='Рол Безпечний Стоп-лист',
            slug='roll-safe-stoplist',
            description='Теплий рол без кунжуту',
            ingredients='Рис, норі, авокадо, огірок',
            price=Decimal('210.00'),
            weight_grams=240,
            calories=320,
            allergens='',
            allergen_codes=[],
            is_vegetarian=True,
            is_vegan=True,
            contains_raw_fish=False,
            safe_for_pregnancy=True,
            is_available=False,
            embedding=generate_mock_embedding('рол авокадо огірок веган'),
        )
        self.vegan_pizza = Dish.objects.create(
            category=self.cat_pizza,
            title='Піца Веганська з Артишоками',
            slug='pizza-vegan-artichokes-rag',
            description='Томатний соус, артишоки, шпинат та кешʼю-пармезан',
            ingredients='Пшеничне тісто, томати, артишоки, шпинат, горіхи кешʼю',
            price=Decimal('280.00'),
            weight_grams=430,
            calories=610,
            proteins_grams=18,
            fats_grams=19,
            carbs_grams=88,
            allergens='Глютен, горіхи',
            allergen_codes=[AllergenCode.GLUTEN, AllergenCode.NUTS],
            is_vegetarian=True,
            is_vegan=True,
            is_spicy=False,
            contains_raw_fish=False,
            safe_for_pregnancy=True,
            is_available=True,
            embedding=generate_mock_embedding('піца веганська артишоки шпинат'),
        )
        self.option_avocado = DishOption.objects.create(
            dish=self.roll_safe_tempura,
            name='Додаткове авокадо',
            price_delta=Decimal('45.00'),
        )
        self.inactive_cat_dish = Dish.objects.create(
            category=self.cat_inactive,
            title='Рол Архівний Безпечний',
            slug='roll-archived-safe',
            description='Теплий архівний рол',
            ingredients='Рис, огірок',
            price=Decimal('180.00'),
            weight_grams=220,
            calories=300,
            allergen_codes=[],
            contains_raw_fish=False,
            safe_for_pregnancy=True,
            is_available=True,
            embedding=generate_mock_embedding('рол архівний огірок'),
        )

    def _make_request(self, user: object | None = None):
        request = self.factory.post('/support/chat/stream/')
        store = SessionStore()
        store.create()
        request.session = store
        request.user = user if user is not None else self.user
        return request

    def test_ac24_pregnant_roll_without_sesame_never_returns_unsafe_or_sesame(self) -> None:
        expected_ids = {self.roll_safe_tempura.id, self.roll_safe_baked.id}
        call_variants = [
            {
                'query': 'рол',
                'safe_for_pregnancy': True,
                'exclude_allergens': ['sesame'],
            },
            {
                'query': 'ролл',
                'safe_for_pregnancy': True,
                'exclude_allergens': ['кунжут'],
            },
            {
                'query': 'ролл для беременной без кунжута',
            },
            {
                'query': 'рол для вагітної без кунжуту',
            },
        ]

        for args in call_variants:
            result = execute_agent_tool('search_dishes', args)
            self.assertNotIn('error', result, f'Unexpected error for {args}: {result}')
            returned_ids = {d['id'] for d in result['dishes']}
            self.assertEqual(returned_ids, expected_ids, f'Failed for args={args}')
            for dish_dto in result['dishes']:
                self.assertFalse(dish_dto['contains_raw_fish'])
                self.assertTrue(dish_dto['safe_for_pregnancy'])
                self.assertNotIn(AllergenCode.SESAME, dish_dto['allergen_codes'])

    def test_ac21_sql_filters_run_before_ranking_and_return_full_nutrition_contract(self) -> None:
        shared_vec = _unit_vector(7)
        for idx in range(5):
            Dish.objects.create(
                category=self.cat_pizza,
                title=f'Супер Гостра Дорога Піца {idx}',
                slug=f'hot-expensive-pizza-{idx}',
                description='дуже гостра піца з кунжутом',
                ingredients='тісто, перець чилі, кунжут',
                price=Decimal('590.00'),
                weight_grams=480,
                calories=1100,
                allergen_codes=[AllergenCode.GLUTEN, AllergenCode.SESAME],
                is_vegetarian=False,
                is_vegan=False,
                is_spicy=True,
                safe_for_pregnancy=False,
                is_available=True,
                embedding=shared_vec,
            )

        target = Dish.objects.create(
            category=self.cat_pizza,
            title='Ніжна Веган Піца Безпечна',
            slug='gentle-vegan-safe-pizza',
            description='легка піца з томатами та базиліком',
            ingredients='безглютенове тісто, томати, базилік, оливкова олія',
            price=Decimal('235.00'),
            weight_grams=390,
            calories=490,
            proteins_grams=14,
            fats_grams=11,
            carbs_grams=78,
            allergens='',
            allergen_codes=[],
            is_vegetarian=True,
            is_vegan=True,
            is_spicy=False,
            contains_raw_fish=False,
            safe_for_pregnancy=True,
            is_available=True,
            embedding=shared_vec,
        )

        with patch('support.vector_search.get_embedding', return_value=shared_vec):
            res = execute_agent_tool(
                'search_dishes',
                {
                    'query': 'піца',
                    'is_vegan': True,
                    'is_vegetarian': True,
                    'is_spicy': False,
                    'safe_for_pregnancy': True,
                    'exclude_allergens': ['sesame', 'nuts'],
                    'max_price': 250,
                    'max_calories': 500,
                    'limit': 1,
                },
            )

        self.assertEqual(res['count'], 1)
        self.assertEqual(len(res['dishes']), 1)
        dish_dto = res['dishes'][0]
        self.assertEqual(dish_dto['id'], target.id)
        required_keys = {
            'id',
            'title',
            'category',
            'price',
            'weight_grams',
            'calories',
            'proteins_grams',
            'fats_grams',
            'carbs_grams',
            'ingredients',
            'allergens',
            'allergen_codes',
            'is_vegetarian',
            'is_vegan',
            'is_spicy',
            'contains_raw_fish',
            'safe_for_pregnancy',
            'options',
        }
        self.assertEqual(set(dish_dto.keys()), required_keys)
        self.assertEqual(dish_dto['proteins_grams'], 14)
        self.assertEqual(dish_dto['fats_grams'], 11)
        self.assertEqual(dish_dto['carbs_grams'], 78)
        self.assertEqual(
            dish_dto['ingredients'],
            'безглютенове тісто, томати, базилік, оливкова олія',
        )
        self.assertEqual(dish_dto['allergen_codes'], [])
        json.dumps(res, ensure_ascii=False)

    def test_exclude_allergens_keeps_nuts_and_peanuts_distinct(self) -> None:
        nut_dish = Dish.objects.create(
            category=self.cat_pizza,
            title='Тарт Фісташковий',
            slug='pistachio-tart-distinct',
            price=Decimal('210.00'),
            weight_grams=180,
            calories=360,
            allergens='Горіхи',
            allergen_codes=[AllergenCode.NUTS],
            is_available=True,
        )
        peanut_dish = Dish.objects.create(
            category=self.cat_pizza,
            title='Соус Арахісовий Сатай',
            slug='peanut-satay-distinct',
            price=Decimal('190.00'),
            weight_grams=150,
            calories=310,
            allergens='Арахіс',
            allergen_codes=[AllergenCode.PEANUTS],
            is_available=True,
        )

        no_nuts_ids = {d.id for d in filter_dishes(exclude_allergens=['nuts'])}
        self.assertNotIn(nut_dish.id, no_nuts_ids)
        self.assertIn(peanut_dish.id, no_nuts_ids)

        no_peanuts_ids = {d.id for d in filter_dishes(exclude_allergens=['peanuts'])}
        self.assertNotIn(peanut_dish.id, no_peanuts_ids)
        self.assertIn(nut_dish.id, no_peanuts_ids)

    def test_extract_query_safety_constraints_handles_multiple_allergen_clauses(self) -> None:
        parsed_comma = extract_query_safety_constraints('піца без глютену, без лактози')
        self.assertEqual(parsed_comma.exclude_allergens, ('gluten', 'lactose'))
        self.assertEqual(parsed_comma.cleaned_query, 'піца')

        parsed_conj = extract_query_safety_constraints('рол без кунжуту і без горіхів')
        self.assertEqual(parsed_conj.exclude_allergens, ('nuts', 'sesame'))
        self.assertEqual(parsed_conj.cleaned_query, 'рол')

        parsed_compound = extract_query_safety_constraints('безлактозний десерт для вагітної')
        self.assertTrue(parsed_compound.safe_for_pregnancy)
        self.assertEqual(parsed_compound.exclude_allergens, ('lactose',))
        self.assertEqual(parsed_compound.cleaned_query, 'десерт')

    def test_postgresql_pgvector_cosine_distance_path_invoked_for_dish_and_faq(self) -> None:
        query_vec = _unit_vector(5)
        fake_dish_qs = MagicMock()
        fake_dish_qs.filter.return_value = fake_dish_qs
        fake_dish_qs.select_related.return_value = fake_dish_qs
        fake_dish_qs.prefetch_related.return_value = fake_dish_qs
        fake_dish_qs.annotate.return_value = fake_dish_qs
        fake_dish_qs.order_by.return_value = [self.roll_safe_tempura]

        fake_faq = FAQKnowledge.objects.create(
            question='PG FAQ питання',
            answer='PG FAQ відповідь',
            category='Тест',
            is_active=True,
            embedding=query_vec,
        )
        fake_faq_qs = MagicMock()
        fake_faq_qs.filter.return_value = fake_faq_qs
        fake_faq_qs.annotate.return_value = fake_faq_qs
        fake_faq_qs.order_by.return_value = [fake_faq]

        with (
            patch('support.vector_search.connection') as mock_conn,
            patch('support.vector_search.cosine_similarity', side_effect=AssertionError('must not use python cosine')),
            patch('pgvector.django.CosineDistance', return_value='cosine_expr') as mock_cd,
        ):
            mock_conn.vendor = 'postgresql'
            from support.vector_search import _rank_dishes_vector, _rank_faqs_vector

            dish_ids, dish_map = _rank_dishes_vector(
                fake_dish_qs, query_vec, limit=5, max_distance=0.65
            )
            self.assertEqual(dish_ids, [self.roll_safe_tempura.id])
            self.assertIn(self.roll_safe_tempura.id, dish_map)

            with patch('support.vector_search.FAQKnowledge.objects.filter', return_value=fake_faq_qs):
                faq_ids, faq_map = _rank_faqs_vector(query_vec, limit=5, max_distance=0.65)
            self.assertEqual(faq_ids, [fake_faq.id])
            self.assertIn(fake_faq.id, faq_map)

            self.assertEqual(mock_cd.call_count, 2)
            fake_dish_qs.annotate.assert_called_once_with(distance='cosine_expr')
            fake_faq_qs.annotate.assert_called_once_with(distance='cosine_expr')

    def test_ac22_hybrid_rrf_fuses_lexical_and_vector_for_dishes(self) -> None:
        query_vec = _unit_vector(11)
        orth_vec = _unit_vector(99)

        both_hit = Dish.objects.create(
            category=self.cat_drinks,
            title='Лимонад Манго Імбир',
            slug='lemonade-both-hit',
            description='Освіжаючий авторський напій з манго',
            ingredients='манго, імбир, газована вода',
            price=Decimal('130.00'),
            weight_grams=350,
            calories=110,
            is_available=True,
            embedding=query_vec,
        )
        lexical_only = Dish.objects.create(
            category=self.cat_drinks,
            title='Лимонад Класичний Цитрус',
            slug='lemonade-lexical-only',
            description='Домашній лимонад з лимоном',
            ingredients='лимон, вода, мʼята',
            price=Decimal('110.00'),
            weight_grams=350,
            calories=90,
            is_available=True,
            embedding=orth_vec,
        )
        vector_only = Dish.objects.create(
            category=self.cat_drinks,
            title='Тропічний Смузі Юдзу',
            slug='tropical-smoothie-vector-only',
            description='Екзотичний холодний фреш без цукру',
            ingredients='юдзу, маракуйя, лід',
            price=Decimal('150.00'),
            weight_grams=330,
            calories=125,
            is_available=True,
            embedding=query_vec,
        )
        neither = Dish.objects.create(
            category=self.cat_drinks,
            title='Еспресо Подвійний',
            slug='double-espresso-neither',
            description='Класична кава арабіка',
            ingredients='зерна кави арабіка, вода',
            price=Decimal('85.00'),
            weight_grams=70,
            calories=10,
            is_available=True,
            embedding=orth_vec,
        )

        with patch('support.vector_search.get_embedding', return_value=query_vec):
            hits = search_dishes_hybrid(
                'лимонад',
                category_slug='drinks',
                limit=5,
            )

        hit_ids = [d.id for d in hits]
        self.assertEqual(hit_ids[0], both_hit.id)
        self.assertIn(lexical_only.id, hit_ids)
        self.assertIn(vector_only.id, hit_ids)
        self.assertNotIn(neither.id, hit_ids)

    def test_ac22_hybrid_rrf_fuses_lexical_and_vector_for_faq(self) -> None:
        query_vec = _unit_vector(21)
        orth_vec = _unit_vector(200)

        faq_both = FAQKnowledge.objects.create(
            question='Які способи оплати доступні?',
            answer='Можна оплатити замовлення онлайн карткою або готівкою.',
            category='Оплата',
            is_active=True,
            embedding=query_vec,
        )
        faq_lexical_only = FAQKnowledge.objects.create(
            question='Оплата при отриманні курʼєру',
            answer='Курʼєр має мобільний термінал для оплати.',
            category='Оплата',
            is_active=True,
            embedding=None,
        )
        faq_vector_only = FAQKnowledge.objects.create(
            question='Як працює безготівковий розрахунок через Stripe?',
            answer='Використовуйте Apple Pay або Google Pay у захищеній формі.',
            category='Сервіс',
            is_active=True,
            embedding=query_vec,
        )
        faq_inactive = FAQKnowledge.objects.create(
            question='Старі способи оплати архів',
            answer='Неактивна стаття.',
            category='Архів',
            is_active=False,
            embedding=query_vec,
        )
        faq_unrelated = FAQKnowledge.objects.create(
            question='Графік роботи кухні',
            answer='Щодня з 10:00 до 22:00.',
            category='Графік',
            is_active=True,
            embedding=orth_vec,
        )

        with patch('support.vector_search.get_embedding', return_value=query_vec):
            result = execute_agent_tool('get_faq_answer', {'query': 'способи оплати'})

        self.assertEqual(result['count'], len(result['faqs']))
        self.assertLessEqual(result['count'], 5)
        ids = [item['id'] for item in result['faqs']]
        self.assertEqual(ids[0], faq_both.id)
        self.assertIn(faq_lexical_only.id, ids)
        self.assertIn(faq_vector_only.id, ids)
        self.assertNotIn(faq_inactive.id, ids)
        self.assertNotIn(faq_unrelated.id, ids)
        for item in result['faqs']:
            self.assertEqual(set(item.keys()), {'id', 'question', 'answer', 'category'})

        with patch('support.vector_search.get_embedding', return_value=query_vec):
            standalone_hits = search_faq_hybrid('способи оплати', limit=5)
        self.assertEqual(standalone_hits[0].id, faq_both.id)

    def test_ac22_gemini_embedding_model_resolved_dynamically_from_env(self) -> None:
        env_clean = {
            k: v
            for k, v in os.environ.items()
            if k not in ('TEST_USE_MOCK_EMBEDDING', 'GEMINI_EMBEDDING_MODEL')
        }
        env_clean['GEMINI_API_KEY'] = 'test-key-123'
        env_clean['GEMINI_EMBEDDING_MODEL'] = 'models/gemini-embedding-2-custom'

        mock_resp = MagicMock()
        mock_resp.json.return_value = {'embeddings': [{'values': [0.5] * EMBEDDING_DIM}]}

        with (
            override_settings(is_testing=False, GEMINI_EMBEDDING_MODEL='gemini-embedding-2'),
            patch.dict(os.environ, env_clean, clear=True),
            patch('support.vector_search.httpx.post', return_value=mock_resp) as mock_post,
        ):
            self.assertEqual(get_gemini_embedding_model(), 'gemini-embedding-2-custom')
            vec = get_embedding('рол без кунжуту')

        self.assertIsNotNone(vec)
        self.assertEqual(len(vec), EMBEDDING_DIM)
        called_url = mock_post.call_args.args[0]
        self.assertTrue(
            called_url.endswith('/models/gemini-embedding-2-custom:batchEmbedContents'),
            called_url,
        )
        sent_body = mock_post.call_args.kwargs['json']
        self.assertEqual(sent_body['requests'][0]['model'], 'models/gemini-embedding-2-custom')
        self.assertEqual(sent_body['requests'][0]['outputDimensionality'], EMBEDDING_DIM)

    def test_ac22_faq_admin_rebuilds_embedding_on_commit_and_skips_rollback(self) -> None:
        admin_obj = site._registry[FAQKnowledge]
        self.assertIsInstance(admin_obj, FAQKnowledgeAdmin)
        self.assertIn('embedding', admin_obj.exclude)

        req_get = self.factory.get('/admin/')
        req_get.user = self.admin_user
        form_cls = admin_obj.get_form(req_get)
        self.assertNotIn('embedding', form_cls.base_fields)

        req_post = self.factory.post('/admin/support/faqknowledge/add/')
        req_post.user = self.admin_user

        new_faq = FAQKnowledge(
            question='Чи доставляєте ви на лівий берег?',
            answer='Так, доставляємо по всьому Києву за 30 хвилин.',
            category='Доставка',
            is_active=True,
            embedding=None,
        )
        form_new = MagicMock(changed_data=['question', 'answer'])
        with self.captureOnCommitCallbacks(execute=True):
            admin_obj.save_model(req_post, new_faq, form_new, change=False)
        new_faq.refresh_from_db()
        self.assertIsNotNone(new_faq.embedding)
        self.assertEqual(len(new_faq.embedding), EMBEDDING_DIM)
        self.assertTrue(admin_obj.has_embedding(new_faq))

        form_active_only = MagicMock(changed_data=['is_active'])
        new_faq.is_active = False
        with (
            patch('support.admin.refresh_faq_embedding') as mock_refresh,
            self.captureOnCommitCallbacks(execute=True),
        ):
            admin_obj.save_model(req_post, new_faq, form_active_only, change=True)
        mock_refresh.assert_not_called()

        form_answer_change = MagicMock(changed_data=['answer'])
        new_faq.answer = 'Оновлена відповідь щодо доставки по Києву.'
        with (
            patch('support.admin.refresh_faq_embedding') as mock_refresh_update,
            self.captureOnCommitCallbacks(execute=True),
        ):
            admin_obj.save_model(req_post, new_faq, form_answer_change, change=True)
        mock_refresh_update.assert_called_once_with(new_faq.pk)

        rollback_faq = FAQKnowledge(
            question='Відкатне питання FAQ',
            answer='Не має зберегтися.',
            category='Тест',
        )
        with (
            patch('support.admin.refresh_faq_embedding') as mock_refresh_rb,
            self.captureOnCommitCallbacks(execute=True),
        ):
            try:
                with transaction.atomic():
                    admin_obj.save_model(req_post, rollback_faq, form_new, change=False)
                    raise RuntimeError('Simulated rollback')
            except RuntimeError:
                pass
        mock_refresh_rb.assert_not_called()

        batch_faq = FAQKnowledge.objects.create(
            question='Як отримати чек?',
            answer='Чек надсилається на пошту у форматі PDF.',
            category='Оплата',
            embedding=None,
        )
        get_static_ai_prefix(force_refresh=True)
        self.assertIsNotNone(cache.get(STATIC_AI_PREFIX_CACHE_KEY))
        with self.captureOnCommitCallbacks(execute=True):
            admin_obj.rebuild_embeddings_action(
                None, FAQKnowledge.objects.filter(pk=batch_faq.pk)
            )
        batch_faq.refresh_from_db()
        self.assertIsNotNone(batch_faq.embedding)
        self.assertEqual(len(batch_faq.embedding), EMBEDDING_DIM)
        self.assertIsNone(cache.get(STATIC_AI_PREFIX_CACHE_KEY))

    def test_menu_admin_stoplist_and_promotion_actions_invalidate_cache(self) -> None:
        dish_admin = site._registry[Dish]
        promo_admin = site._registry[Promotion]
        promo = Promotion.objects.create(
            title='Акція для адмінки',
            slug='admin-action-promo',
            promo_type=PromoType.PERCENT,
            discount_value=Decimal('10.00'),
            min_order_amount=Decimal('500.00'),
            is_active=True,
        )
        self.assertTrue(promo_admin.is_currently_active(promo))

        get_static_ai_prefix(force_refresh=True)
        with self.captureOnCommitCallbacks(execute=True):
            dish_admin.mark_unavailable_action(
                None, Dish.objects.filter(pk=self.vegan_pizza.pk)
            )
        self.vegan_pizza.refresh_from_db()
        self.assertFalse(self.vegan_pizza.is_available)
        self.assertIsNone(cache.get(STATIC_AI_PREFIX_CACHE_KEY))

        get_static_ai_prefix(force_refresh=True)
        with self.captureOnCommitCallbacks(execute=True):
            dish_admin.mark_available_action(
                None, Dish.objects.filter(pk=self.vegan_pizza.pk)
            )
        self.vegan_pizza.refresh_from_db()
        self.assertTrue(self.vegan_pizza.is_available)
        self.assertIsNone(cache.get(STATIC_AI_PREFIX_CACHE_KEY))

        get_static_ai_prefix(force_refresh=True)
        with self.captureOnCommitCallbacks(execute=True):
            promo_admin.deactivate_promotions_action(
                None, Promotion.objects.filter(pk=promo.pk)
            )
        promo.refresh_from_db()
        self.assertFalse(promo.is_active)
        self.assertFalse(promo_admin.is_currently_active(promo))
        self.assertIsNone(cache.get(STATIC_AI_PREFIX_CACHE_KEY))

        get_static_ai_prefix(force_refresh=True)
        with self.captureOnCommitCallbacks(execute=True):
            promo_admin.activate_promotions_action(
                None, Promotion.objects.filter(pk=promo.pk)
            )
        promo.refresh_from_db()
        self.assertTrue(promo.is_active)
        self.assertIsNone(cache.get(STATIC_AI_PREFIX_CACHE_KEY))

    def test_ac23_get_active_promotions_utc_filtering_and_eligible_now(self) -> None:
        now = datetime(2026, 11, 28, 12, 0, 0, tzinfo=UTC)

        active_always = Promotion.objects.create(
            title='Знижка 10% від 500 грн',
            slug='promo-active-always',
            description='Знижка на все меню від 500 грн.',
            promo_type=PromoType.PERCENT,
            discount_value=Decimal('10.00'),
            min_order_amount=Decimal('500.00'),
            is_active=True,
        )
        active_window = Promotion.objects.create(
            title='Мінус 100 грн від 1000 грн',
            slug='promo-active-window',
            description='Діє протягом дня.',
            promo_type=PromoType.FIXED_AMOUNT,
            discount_value=Decimal('100.00'),
            min_order_amount=Decimal('1000.00'),
            is_active=True,
            starts_at=now - timedelta(hours=1),
            ends_at=now + timedelta(hours=1),
        )
        Promotion.objects.create(
            title='Майбутня акція UTC',
            slug='promo-future-utc',
            promo_type=PromoType.PERCENT,
            discount_value=Decimal('15.00'),
            min_order_amount=Decimal('200.00'),
            is_active=True,
            starts_at=now + timedelta(seconds=1),
        )
        Promotion.objects.create(
            title='Завершена акція UTC',
            slug='promo-expired-utc',
            promo_type=PromoType.FIXED_AMOUNT,
            discount_value=Decimal('50.00'),
            min_order_amount=Decimal('200.00'),
            is_active=True,
            ends_at=now,
        )
        Promotion.objects.create(
            title='Вимкнена акція UTC',
            slug='promo-disabled-utc',
            promo_type=PromoType.PERCENT,
            discount_value=Decimal('20.00'),
            min_order_amount=Decimal('100.00'),
            is_active=False,
        )
        stoplist_promo = Promotion.objects.create(
            title='Акція на недоступну страву',
            slug='promo-stoplist-dish',
            promo_type=PromoType.PERCENT,
            discount_value=Decimal('25.00'),
            min_order_amount=Decimal('100.00'),
            is_active=True,
        )
        stoplist_promo.applicable_dishes.add(self.roll_safe_unavailable)

        active_objs = get_active_promotions(now=now)
        self.assertEqual([p.id for p in active_objs], [active_always.id, active_window.id])

        below = get_active_promotions_for_agent(cart_total=Decimal('499.99'), now=now)
        self.assertEqual([p['eligible_now'] for p in below], [False, False])

        mid = get_active_promotions_for_agent(cart_total=Decimal('500.00'), now=now)
        self.assertEqual([p['eligible_now'] for p in mid], [True, False])

        high = get_active_promotions_for_agent(cart_total=Decimal('1000.00'), now=now)
        self.assertEqual([p['eligible_now'] for p in high], [True, True])

        for item in high:
            self.assertEqual(
                set(item.keys()),
                {
                    'id',
                    'title',
                    'description',
                    'promo_type',
                    'discount_value',
                    'min_order_amount',
                    'eligible_now',
                },
            )

        req = self._make_request(self.user)
        CartService.add_dish(req, self.roll_safe_tempura.id, quantity=2)
        with patch('menu.selectors.timezone.now', return_value=now):
            tool_res = execute_agent_tool('get_active_promotions', {}, request=req)

        self.assertEqual(tool_res['count'], 2)
        by_id = {item['id']: item for item in tool_res['promotions']}
        self.assertTrue(by_id[active_always.id]['eligible_now'])
        self.assertFalse(by_id[active_window.id]['eligible_now'])
        json.dumps(tool_res, ensure_ascii=False)

    def test_tool_schemas_and_invalid_input_contracts(self) -> None:
        by_name = {t['function']['name']: t['function'] for t in SUPPORT_AGENT_TOOLS}
        self.assertIn('search_dishes', by_name)
        self.assertIn('get_active_promotions', by_name)
        self.assertIn('get_faq_answer', by_name)

        search_props = by_name['search_dishes']['parameters']['properties']
        for expected_param in (
            'query',
            'category_slug',
            'max_price',
            'is_vegetarian',
            'is_vegan',
            'is_spicy',
            'max_calories',
            'exclude_allergens',
            'safe_for_pregnancy',
            'limit',
        ):
            self.assertIn(expected_param, search_props)
        self.assertEqual(search_props['exclude_allergens']['type'], 'array')
        self.assertEqual(search_props['exclude_allergens']['items']['type'], 'string')
        self.assertEqual(search_props['safe_for_pregnancy']['type'], 'boolean')
        self.assertEqual(search_props['limit']['minimum'], 1)
        self.assertEqual(search_props['limit']['maximum'], 20)

        promo_props = by_name['get_active_promotions']['parameters']['properties']
        self.assertIn('cart_total', promo_props)
        self.assertEqual(promo_props['cart_total']['type'], 'number')

        faq_params = by_name['get_faq_answer']['parameters']
        self.assertIn('query', faq_params['properties'])
        self.assertEqual(faq_params['required'], ['query'])

        empty_faq = execute_agent_tool('get_faq_answer', {'query': 'неіснуюча тема 12345'})
        self.assertEqual(empty_faq['count'], 0)
        self.assertEqual(empty_faq['faqs'], [])

        self.assertIn('error', execute_agent_tool('search_dishes', {'max_price': True}))
        self.assertIn('error', execute_agent_tool('search_dishes', {'max_price': -5}))
        self.assertIn('error', execute_agent_tool('search_dishes', {'max_price': 'NaN'}))
        self.assertIn('error', execute_agent_tool('search_dishes', {'is_vegan': 'maybe'}))
        self.assertIn('error', execute_agent_tool('search_dishes', {'safe_for_pregnancy': 123}))
        self.assertIn('error', execute_agent_tool('search_dishes', {'exclude_allergens': [123]}))
        self.assertIn('error', execute_agent_tool('search_dishes', {'limit': 0}))
        self.assertIn('error', execute_agent_tool('search_dishes', {'limit': False}))

        clamped = execute_agent_tool('search_dishes', {'limit': 99})
        self.assertNotIn('error', clamped)
        self.assertLessEqual(clamped['count'], 20)

        self.assertIn('error', execute_agent_tool('get_active_promotions', {'cart_total': True}))
        self.assertIn('error', execute_agent_tool('get_active_promotions', {'cart_total': -10}))
        self.assertIn('error', execute_agent_tool('get_active_promotions', {'cart_total': 'NaN'}))

    def test_error_path_embedding_api_failure_falls_back_to_lexical_without_500(self) -> None:
        faq_delivery = FAQKnowledge.objects.create(
            question='Скільки коштує доставка по Києву?',
            answer='Вартість доставки 65 грн, безкоштовно від 500 грн.',
            category='Доставка',
            is_active=True,
            embedding=generate_mock_embedding('вартість доставки київ 65 грн'),
        )

        env_real = {
            k: v
            for k, v in os.environ.items()
            if k != 'TEST_USE_MOCK_EMBEDDING'
        }
        env_real['TEST_USE_MOCK_EMBEDDING'] = '0'
        env_real['GEMINI_API_KEY'] = 'real-key-failure-test'

        request_obj = httpx.Request('POST', 'https://generativelanguage.googleapis.com/v1beta/models/gemini-embedding-2:batchEmbedContents')
        response_500 = httpx.Response(500, request=request_obj)
        api_errors = [
            httpx.HTTPStatusError('500 Server Error', request=request_obj, response=response_500),
            httpx.ReadTimeout('embedding timeout', request=request_obj),
            httpx.ConnectError('network down', request=request_obj),
        ]

        for exc in api_errors:
            with (
                override_settings(is_testing=False),
                patch.dict(os.environ, env_real, clear=True),
                patch('support.vector_search.httpx.post', side_effect=exc),
            ):
                dish_res = execute_agent_tool(
                    'search_dishes',
                    {'query': 'ролл для беременной без кунжута'},
                )
                self.assertNotIn('error', dish_res)
                dish_ids = {d['id'] for d in dish_res['dishes']}
                self.assertEqual(
                    dish_ids,
                    {self.roll_safe_tempura.id, self.roll_safe_baked.id},
                )
                for dish_dto in dish_res['dishes']:
                    self.assertFalse(dish_dto['contains_raw_fish'])
                    self.assertTrue(dish_dto['safe_for_pregnancy'])
                    self.assertNotIn(AllergenCode.SESAME, dish_dto['allergen_codes'])

                faq_res = execute_agent_tool(
                    'get_faq_answer',
                    {'query': 'вартість доставки'},
                )
                self.assertNotIn('error', faq_res)
                self.assertGreaterEqual(faq_res['count'], 1)
                self.assertEqual(faq_res['faqs'][0]['id'], faq_delivery.id)

        malformed_payloads = [
            {'embeddings': [{'values': [float('nan')] * EMBEDDING_DIM}]},
            {'embeddings': [{'values': [1.0, 2.0, 3.0]}]},
            {'embeddings': [{'values': [0.0] * EMBEDDING_DIM}]},
        ]
        for payload in malformed_payloads:
            malformed_resp = MagicMock()
            malformed_resp.json.return_value = payload
            with (
                override_settings(is_testing=False),
                patch.dict(os.environ, env_real, clear=True),
                patch('support.vector_search.httpx.post', return_value=malformed_resp),
            ):
                self.assertIsNone(get_embedding('піца'))
                faqs_after_bad = get_faq_answers('вартість доставки')
                self.assertEqual(faqs_after_bad[0]['id'], faq_delivery.id)

        from support.vector_search import _rank_dishes_vector, _rank_faqs_vector

        with patch('support.vector_search.connection') as mock_conn:
            mock_conn.vendor = 'postgresql'
            self.assertEqual(
                _rank_dishes_vector(
                    Dish.objects.all(), [0.0] * EMBEDDING_DIM, limit=5, max_distance=0.65
                ),
                ([], {}),
            )
            self.assertEqual(
                _rank_dishes_vector(
                    Dish.objects.all(), [1.0, 2.0, 3.0], limit=5, max_distance=0.65
                ),
                ([], {}),
            )
            self.assertEqual(
                _rank_faqs_vector([0.0] * EMBEDDING_DIM, limit=5, max_distance=0.65),
                ([], {}),
            )

    def test_ac24_safe_for_pregnancy_false_never_inverts_or_breaks_pregnancy_query(self) -> None:
        pregnant_with_false_flag = execute_agent_tool(
            'search_dishes',
            {
                'query': 'ролл для беременной без кунжута',
                'safe_for_pregnancy': False,
            },
        )
        self.assertNotIn('error', pregnant_with_false_flag)
        returned_ids = {d['id'] for d in pregnant_with_false_flag['dishes']}
        self.assertEqual(returned_ids, {self.roll_safe_tempura.id, self.roll_safe_baked.id})
        for dish_dto in pregnant_with_false_flag['dishes']:
            self.assertTrue(dish_dto['safe_for_pregnancy'])
            self.assertFalse(dish_dto['contains_raw_fish'])
            self.assertNotIn(AllergenCode.SESAME, dish_dto['allergen_codes'])

        pizza_with_false_flag = execute_agent_tool(
            'search_dishes',
            {
                'query': 'піца',
                'safe_for_pregnancy': False,
            },
        )
        self.assertNotIn('error', pizza_with_false_flag)
        pizza_ids = {d['id'] for d in pizza_with_false_flag['dishes']}
        self.assertIn(self.vegan_pizza.id, pizza_ids)

    def test_adversarial_query_constraints_and_comma_allergen_lists(self) -> None:
        parsed_onion_sesame = extract_query_safety_constraints(
            'піца без цибулі та без кунжуту'
        )
        self.assertEqual(parsed_onion_sesame.exclude_allergens, (AllergenCode.SESAME,))
        self.assertEqual(parsed_onion_sesame.cleaned_query, 'піца')

        parsed_avocado_nuts = extract_query_safety_constraints(
            'рол без авокадо та горіхів'
        )
        self.assertEqual(parsed_avocado_nuts.exclude_allergens, (AllergenCode.NUTS,))
        self.assertEqual(parsed_avocado_nuts.cleaned_query, 'рол')

        parsed_contrast = extract_query_safety_constraints(
            'рол без кунжуту, але з лососем для вагітної'
        )
        self.assertTrue(parsed_contrast.safe_for_pregnancy)
        self.assertEqual(parsed_contrast.exclude_allergens, (AllergenCode.SESAME,))
        self.assertIn('лососем', parsed_contrast.cleaned_query)

        parsed_spicy = extract_query_safety_constraints('рол без кунжуту, гострий')
        self.assertEqual(parsed_spicy.exclude_allergens, (AllergenCode.SESAME,))
        self.assertIn('гострий', parsed_spicy.cleaned_query)

        parsed_raw_then_sesame = extract_query_safety_constraints(
            'рол без сирої риби та кунжуту'
        )
        self.assertTrue(parsed_raw_then_sesame.exclude_raw_fish)
        self.assertEqual(parsed_raw_then_sesame.exclude_allergens, (AllergenCode.SESAME,))
        self.assertEqual(parsed_raw_then_sesame.cleaned_query, 'рол')

        parsed_sesame_then_raw = extract_query_safety_constraints(
            'рол без кунжуту та сирої риби'
        )
        self.assertTrue(parsed_sesame_then_raw.exclude_raw_fish)
        self.assertEqual(parsed_sesame_then_raw.exclude_allergens, (AllergenCode.SESAME,))
        self.assertEqual(parsed_sesame_then_raw.cleaned_query, 'рол')

        parsed_shrimp = extract_query_safety_constraints('рол без креветок')
        self.assertEqual(parsed_shrimp.exclude_allergens, (AllergenCode.CRUSTACEANS,))
        self.assertEqual(parsed_shrimp.cleaned_query, 'рол')

        parsed_cashback = extract_query_safety_constraints('піца без кешбеку')
        self.assertEqual(parsed_cashback.exclude_allergens, ())

        parsed_cashew = extract_query_safety_constraints('піца без кешʼю')
        self.assertEqual(parsed_cashew.exclude_allergens, (AllergenCode.NUTS,))

        comma_res = execute_agent_tool(
            'search_dishes',
            {'exclude_allergens': ['sesame, nuts']},
        )
        comma_ids = {d['id'] for d in comma_res['dishes']}
        self.assertNotIn(self.roll_sesame_eel.id, comma_ids)
        self.assertNotIn(self.roll_sesame_code_only.id, comma_ids)
        self.assertNotIn(self.vegan_pizza.id, comma_ids)
        self.assertIn(self.roll_safe_tempura.id, comma_ids)

        oat_drink = Dish.objects.create(
            category=self.cat_drinks,
            title='Чай Масала Вівсяний',
            slug='chai-masala-oat-test',
            price=Decimal('135.00'),
            weight_grams=350,
            calories=160,
            allergens='Вівсянка',
            allergen_codes=[],
            is_available=True,
        )
        no_gluten_ids = {d.id for d in filter_dishes(exclude_allergens=['gluten'])}
        self.assertNotIn(oat_drink.id, no_gluten_ids)

    def test_cross_lingual_lexical_search_for_dishes_and_faq_under_api_outage(self) -> None:
        cat_en = Category.objects.create(
            name='Sushi',
            slug='sushi-en-test',
            display_order=10,
            is_active=True,
        )
        baked_en_roll = Dish.objects.create(
            category=cat_en,
            title='Baked Salmon Roll',
            slug='baked-salmon-roll-en',
            description='Warm baked salmon with avocado and cucumber',
            ingredients='rice, nori, baked salmon, avocado, cucumber',
            price=Decimal('320.00'),
            weight_grams=280,
            calories=490,
            allergens='Fish',
            allergen_codes=[AllergenCode.FISH],
            contains_raw_fish=False,
            safe_for_pregnancy=True,
            is_available=True,
            embedding=None,
        )
        chicken_en = Dish.objects.create(
            category=self.cat_pizza,
            title='Crispy Truffle Chicken',
            slug='crispy-truffle-chicken-en',
            description='Crispy chicken fillet with truffle aioli',
            ingredients='chicken fillet, bun, aioli',
            price=Decimal('380.00'),
            weight_grams=360,
            calories=610,
            allergen_codes=[AllergenCode.GLUTEN],
            is_available=True,
            embedding=None,
        )
        faq_pay = FAQKnowledge.objects.create(
            question='Які способи оплати доступні?',
            answer='Оплата онлайн карткою або готівкою курʼєру.',
            category='Оплата',
            is_active=True,
            embedding=None,
        )
        faq_hours = FAQKnowledge.objects.create(
            question='Які години роботи ресторану?',
            answer='Працюємо щодня з 10:00 до 22:00.',
            category='Графік роботи',
            is_active=True,
            embedding=None,
        )

        with patch('support.vector_search.get_embedding', return_value=None):
            roll_hits = execute_agent_tool(
                'search_dishes',
                {'query': 'ролл для беременной без кунжута'},
            )
            self.assertIn(baked_en_roll.id, {d['id'] for d in roll_hits['dishes']})

            eel_hits = execute_agent_tool('search_dishes', {'query': 'eel'})
            self.assertIn(self.roll_sesame_eel.id, {d['id'] for d in eel_hits['dishes']})

            shrimp_hits = execute_agent_tool('search_dishes', {'query': 'креветок'})
            self.assertIn(
                self.roll_safe_tempura.id, {d['id'] for d in shrimp_hits['dishes']}
            )

            chicken_hits = execute_agent_tool('search_dishes', {'query': 'курка'})
            self.assertIn(chicken_en.id, {d['id'] for d in chicken_hits['dishes']})

            ru_pay_faq = execute_agent_tool('get_faq_answer', {'query': 'способы оплаты'})
            self.assertGreaterEqual(ru_pay_faq['count'], 1)
            self.assertEqual(ru_pay_faq['faqs'][0]['id'], faq_pay.id)

            ru_hours_faq = execute_agent_tool('get_faq_answer', {'query': 'время работы'})
            self.assertGreaterEqual(ru_hours_faq['count'], 1)
            self.assertEqual(ru_hours_faq['faqs'][0]['id'], faq_hours.id)

            en_pay_faq = execute_agent_tool('get_faq_answer', {'query': 'payment methods'})
            self.assertGreaterEqual(en_pay_faq['count'], 1)
            self.assertEqual(en_pay_faq['faqs'][0]['id'], faq_pay.id)

    def test_scoped_promotion_eligibility_and_exact_decimal_threshold(self) -> None:
        now = datetime(2026, 11, 28, 12, 0, 0, tzinfo=UTC)
        pizza_promo = Promotion.objects.create(
            title='Знижка 15% на піцу від 600 грн',
            slug='pizza-scoped-promo-test',
            description='Діє лише на піцу від 600 грн.',
            promo_type=PromoType.PERCENT,
            discount_value=Decimal('15.00'),
            min_order_amount=Decimal('600.00'),
            is_active=True,
        )
        pizza_promo.applicable_categories.add(self.cat_pizza)

        zero_min_pizza_promo = Promotion.objects.create(
            title='Подарунок до будь-якої піци',
            slug='pizza-zero-min-promo-test',
            promo_type=PromoType.BUNDLE_GIFT,
            discount_value=Decimal('0.00'),
            min_order_amount=Decimal('0.00'),
            is_active=True,
        )
        zero_min_pizza_promo.applicable_categories.add(self.cat_pizza)

        almost_there = get_active_promotions_for_agent(
            cart_total=Decimal('599.995'),
            now=now,
        )
        almost_by_id = {item['id']: item for item in almost_there}
        self.assertFalse(almost_by_id[pizza_promo.id]['eligible_now'])

        req = self._make_request(self.user)
        with patch('menu.selectors.timezone.now', return_value=now):
            empty_cart_res = execute_agent_tool('get_active_promotions', {}, request=req)
        empty_by_id = {item['id']: item for item in empty_cart_res['promotions']}
        self.assertFalse(empty_by_id[zero_min_pizza_promo.id]['eligible_now'])

        CartService.add_dish(req, self.roll_safe_tempura.id, quantity=2)
        with patch('menu.selectors.timezone.now', return_value=now):
            sushi_only_res = execute_agent_tool('get_active_promotions', {}, request=req)
        sushi_by_id = {item['id']: item for item in sushi_only_res['promotions']}
        self.assertFalse(sushi_by_id[pizza_promo.id]['eligible_now'])
        self.assertFalse(sushi_by_id[zero_min_pizza_promo.id]['eligible_now'])

        CartService.add_dish(req, self.vegan_pizza.id, quantity=1)
        with patch('menu.selectors.timezone.now', return_value=now):
            with_pizza_res = execute_agent_tool('get_active_promotions', {}, request=req)
        with_pizza_by_id = {item['id']: item for item in with_pizza_res['promotions']}
        self.assertTrue(with_pizza_by_id[pizza_promo.id]['eligible_now'])
        self.assertTrue(with_pizza_by_id[zero_min_pizza_promo.id]['eligible_now'])

        promo_admin = site._registry[Promotion]
        naive_promo = Promotion(
            title='Наївна дата',
            slug='naive-dt-promo',
            promo_type=PromoType.PERCENT,
            discount_value=Decimal('5.00'),
            min_order_amount=Decimal('0.00'),
            is_active=True,
            starts_at=datetime(2020, 1, 1, 0, 0, 0),
            ends_at=datetime(2030, 1, 1, 0, 0, 0),
        )
        self.assertTrue(promo_admin.is_currently_active(naive_promo))


class MenuIntelligencePropertyTests(HypothesisDjangoTestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        cls.cat_active = Category.objects.create(
            name='Суші та Роли',
            slug='prop-sushi',
            display_order=1,
            is_active=True,
        )
        cls.cat_pizza = Category.objects.create(
            name='Піца',
            slug='prop-pizza',
            display_order=2,
            is_active=True,
        )
        cls.cat_inactive = Category.objects.create(
            name='Неактивна',
            slug='prop-inactive',
            display_order=3,
            is_active=False,
        )

        specs = [
            (
                'Рол Безпечний Авокадо',
                cls.cat_active,
                Decimal('195.00'),
                320,
                [],
                True,
                True,
                False,
                False,
                True,
                True,
            ),
            (
                'Рол Темпура Креветка',
                cls.cat_active,
                Decimal('310.00'),
                540,
                [AllergenCode.CRUSTACEANS, AllergenCode.GLUTEN],
                False,
                False,
                False,
                False,
                True,
                True,
            ),
            (
                'Рол Кунжутний Вугор',
                cls.cat_active,
                Decimal('380.00'),
                560,
                [AllergenCode.FISH, AllergenCode.SESAME],
                False,
                False,
                False,
                False,
                True,
                True,
            ),
            (
                'Рол Сирий Лосось',
                cls.cat_active,
                Decimal('340.00'),
                520,
                [AllergenCode.FISH, AllergenCode.LACTOSE],
                False,
                False,
                False,
                True,
                False,
                True,
            ),
            (
                'Рол Сирий Непозначений',
                cls.cat_active,
                Decimal('335.00'),
                490,
                [AllergenCode.FISH],
                False,
                False,
                True,
                True,
                True,
                True,
            ),
            (
                'Рол Стоп-лист',
                cls.cat_active,
                Decimal('150.00'),
                250,
                [],
                True,
                True,
                False,
                False,
                True,
                False,
            ),
            (
                'Рол Архівний',
                cls.cat_inactive,
                Decimal('140.00'),
                240,
                [],
                True,
                True,
                False,
                False,
                True,
                True,
            ),
            (
                'Піца Веган Горіхи',
                cls.cat_pizza,
                Decimal('280.00'),
                610,
                [AllergenCode.GLUTEN, AllergenCode.NUTS],
                True,
                True,
                False,
                False,
                True,
                True,
            ),
            (
                'Піца Гостра Діавола',
                cls.cat_pizza,
                Decimal('295.00'),
                940,
                [AllergenCode.GLUTEN, AllergenCode.LACTOSE],
                False,
                False,
                True,
                False,
                True,
                True,
            ),
            (
                'Піца Арахіс Соя',
                cls.cat_pizza,
                Decimal('260.00'),
                700,
                [AllergenCode.PEANUTS, AllergenCode.SOY, AllergenCode.EGGS],
                True,
                False,
                False,
                False,
                True,
                True,
            ),
            (
                'Салат Селера Гірчиця',
                cls.cat_pizza,
                Decimal('220.00'),
                290,
                [AllergenCode.CELERY, AllergenCode.MUSTARD],
                True,
                True,
                False,
                False,
                True,
                True,
            ),
        ]
        cls.dishes_by_id: dict[int, Dish] = {}
        for idx, (
            title,
            category,
            price,
            calories,
            codes,
            is_veg,
            is_vegan,
            is_spicy,
            raw_fish,
            preg_safe,
            is_avail,
        ) in enumerate(specs):
            dish = Dish.objects.create(
                category=category,
                title=title,
                slug=f'prop-dish-{idx}',
                description=f'{title} тестовий опис',
                ingredients=f'інгредієнти {title}',
                price=price,
                weight_grams=280,
                calories=calories,
                proteins_grams=20,
                fats_grams=15,
                carbs_grams=50,
                allergen_codes=codes,
                is_vegetarian=is_veg,
                is_vegan=is_vegan,
                is_spicy=is_spicy,
                contains_raw_fish=raw_fish,
                safe_for_pregnancy=preg_safe,
                is_available=is_avail,
                embedding=generate_mock_embedding(title),
            )
            cls.dishes_by_id[dish.id] = dish

    @hypothesis_settings(max_examples=80, deadline=None)
    @given(
        exclude_allergens=st.lists(
            st.sampled_from(list(AllergenCode.values)),
            max_size=5,
            unique=True,
        ),
        safe_for_pregnancy=st.sampled_from([None, True, False]),
        is_vegan=st.sampled_from([None, True, False]),
        is_vegetarian=st.sampled_from([None, True, False]),
        is_spicy=st.sampled_from([None, True, False]),
        max_price=st.one_of(
            st.none(),
            st.decimals(
                min_value=Decimal('0.00'),
                max_value=Decimal('600.00'),
                places=2,
            ),
        ),
        max_calories=st.one_of(st.none(), st.integers(min_value=0, max_value=1200)),
        query=st.sampled_from(['', 'рол', 'піца', 'салат', 'ролл для беременной без кунжута']),
        limit=st.integers(min_value=1, max_value=20),
    )
    def test_search_dishes_never_violates_constraints_and_always_available(
        self,
        exclude_allergens: list[str],
        safe_for_pregnancy: bool | None,
        is_vegan: bool | None,
        is_vegetarian: bool | None,
        is_spicy: bool | None,
        max_price: Decimal | None,
        max_calories: int | None,
        query: str,
        limit: int,
    ) -> None:
        results = search_dishes_for_agent(
            query=query,
            max_price=max_price,
            is_vegetarian=is_vegetarian,
            is_vegan=is_vegan,
            is_spicy=is_spicy,
            safe_for_pregnancy=safe_for_pregnancy,
            max_calories=max_calories,
            exclude_allergens=exclude_allergens or None,
            limit=limit,
        )
        self.assertLessEqual(len(results), limit)

        effective_excluded = set(exclude_allergens)
        if 'без кунжута' in query:
            effective_excluded.add(AllergenCode.SESAME)
        effective_preg = safe_for_pregnancy is True or 'беременной' in query

        for item in results:
            db_dish = self.dishes_by_id[item['id']]
            self.assertTrue(db_dish.is_available)
            self.assertTrue(db_dish.category.is_active)
            self.assertTrue(effective_excluded.isdisjoint(set(db_dish.allergen_codes)))
            if effective_preg:
                self.assertTrue(db_dish.safe_for_pregnancy)
                self.assertFalse(db_dish.contains_raw_fish)
            if is_vegan is not None:
                self.assertEqual(db_dish.is_vegan, is_vegan)
            if is_vegetarian is not None:
                self.assertEqual(db_dish.is_vegetarian, is_vegetarian)
            if is_spicy is not None:
                self.assertEqual(db_dish.is_spicy, is_spicy)
            if max_price is not None:
                self.assertLessEqual(db_dish.price, max_price)
            if max_calories is not None:
                self.assertLessEqual(db_dish.calories, max_calories)


class PureRagAndPromotionPropertyTests(SimpleTestCase):
    @hypothesis_settings(max_examples=100, deadline=None)
    @given(
        promo_type=st.sampled_from(list(PromoType.values)),
        discount_value=st.decimals(
            min_value=Decimal('0.00'),
            max_value=Decimal('100.00'),
            places=2,
        ),
        min_order_amount=st.decimals(
            min_value=Decimal('0.00'),
            max_value=Decimal('2000.00'),
            places=2,
        ),
        subtotal=st.decimals(
            min_value=Decimal('-50.00'),
            max_value=Decimal('5000.00'),
            places=2,
        ),
    )
    def test_calculate_promotion_discount_decimal_invariants(
        self,
        promo_type: str,
        discount_value: Decimal,
        min_order_amount: Decimal,
        subtotal: Decimal,
    ) -> None:
        promo = Promotion(
            title='Тестова акція',
            slug='prop-promo',
            promo_type=promo_type,
            discount_value=discount_value,
            min_order_amount=min_order_amount,
            is_active=True,
        )
        discount = calculate_promotion_discount(promo, subtotal)
        self.assertIsInstance(discount, Decimal)
        self.assertEqual(discount.as_tuple().exponent, -2)
        self.assertGreaterEqual(discount, Decimal('0.00'))

        if subtotal <= Decimal('0.00') or subtotal < min_order_amount or promo_type == PromoType.BUNDLE_GIFT:
            self.assertEqual(discount, Decimal('0.00'))
        else:
            self.assertLessEqual(discount, subtotal)
            self.assertGreaterEqual(subtotal - discount, Decimal('0.00'))

    @hypothesis_settings(max_examples=80, deadline=None)
    @given(
        list_a=st.lists(st.integers(min_value=1, max_value=30), max_size=15),
        list_b=st.lists(st.integers(min_value=1, max_value=30), max_size=15),
    )
    def test_rrf_ranking_is_deterministic_with_id_asc_tiebreak(
        self,
        list_a: list[int],
        list_b: list[int],
    ) -> None:
        scores = compute_rrf_scores([list_a, list_b])
        ranked = rank_ids_by_rrf([list_a, list_b])
        self.assertEqual(set(ranked), set(list_a) | set(list_b))
        for prev_id, curr_id in zip(ranked, ranked[1:], strict=False):
            self.assertGreaterEqual(scores[prev_id], scores[curr_id])
            if scores[prev_id] == scores[curr_id]:
                self.assertLess(prev_id, curr_id)

        dual_ranked = rank_ids_by_rrf([[10, 20], [10, 30]])
        self.assertEqual(dual_ranked[0], 10)
        self.assertEqual(dual_ranked[1:], [20, 30])
