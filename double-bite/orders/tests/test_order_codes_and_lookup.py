import re
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from accounts.models import Role
from django.conf import settings
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.contrib.sessions.backends.db import SessionStore
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.test import Client, RequestFactory, SimpleTestCase, TestCase
from django.urls import reverse
from hypothesis import given
from hypothesis import settings as hp_settings
from hypothesis import strategies as st
from support.agent.tools import execute_agent_tool
from support.models import ChatSession, ChatSessionStatus, SupportTicket, TicketReason
from support.selectors import get_desk_queue
from support.services import check_order_status_for_request

from orders.codes import (
    ORDER_CODE_ALPHABET,
    ORDER_CODE_DIGITS,
    ORDER_CODE_LETTERS,
    generate_alphanumeric_order_number,
    is_valid_alphanumeric_order_number,
    normalize_order_code,
    strip_order_code_separators,
)
from orders.middleware import GUEST_TOKEN_SESSION_KEY
from orders.models import Order, OrderStatus, PaymentMethod

User = get_user_model()

SPEC_ORDER_CODE_RE = re.compile(r'^DB-[2-9A-HJ-NP-Z]{4}-[2-9A-HJ-NP-Z]{4}\Z')
FORBIDDEN_CHARS = frozenset('0O1IL')


def _valid_order_body_strategy() -> st.SearchStrategy[str]:
    return st.text(
        alphabet=ORDER_CODE_ALPHABET,
        min_size=8,
        max_size=8,
    ).filter(
        lambda s: (
            sum(ch in ORDER_CODE_LETTERS for ch in s) >= 2
            and sum(ch in ORDER_CODE_DIGITS for ch in s) >= 2
        )
    )


class OrderCodesPropertyTest(SimpleTestCase):
    @hp_settings(max_examples=200, deadline=None)
    @given(raw=st.text(max_size=64))
    def test_normalize_order_code_is_idempotent(self, raw: str) -> None:
        once = normalize_order_code(raw)
        twice = normalize_order_code(once)
        self.assertEqual(once, twice)

    @hp_settings(max_examples=200, deadline=None)
    @given(
        body=_valid_order_body_strategy(),
        include_prefix=st.booleans(),
        include_hash=st.booleans(),
        lowercase=st.booleans(),
        sep_first=st.sampled_from(('', '-', ' ', ' - ', '\u2013')),
        sep_second=st.sampled_from(('', '-', ' ', '\u2014')),
        lead_ws=st.sampled_from(('', ' ', '\t', '  ')),
        trail_ws=st.sampled_from(('', ' ', '\n')),
    )
    def test_normalize_order_code_recovers_canonical_format(
        self,
        body: str,
        include_prefix: bool,
        include_hash: bool,
        lowercase: bool,
        sep_first: str,
        sep_second: str,
        lead_ws: str,
        trail_ws: str,
    ) -> None:
        expected = f'DB-{body[:4]}-{body[4:]}'
        parts = []
        if include_hash:
            parts.append('#')
        if include_prefix:
            parts.append('DB')
            parts.append(sep_first)
        parts.append(body[:4])
        parts.append(sep_second)
        parts.append(body[4:])
        variant = f'{lead_ws}{"".join(parts)}{trail_ws}'
        if lowercase:
            variant = variant.lower()

        normalized = normalize_order_code(variant)
        self.assertEqual(normalized, expected)
        self.assertTrue(is_valid_alphanumeric_order_number(normalized))

    @hp_settings(max_examples=100, deadline=None)
    @given(
        digits=st.from_regex(r'^[0-9]{1,12}\Z', fullmatch=True),
        prefix_sym=st.sampled_from(('', '#', '№')),
        lowercase=st.booleans(),
        sep=st.sampled_from(('-', ' ', '\u2013')),
    )
    def test_normalize_order_code_preserves_explicit_legacy_db_numeric_codes(
        self,
        digits: str,
        prefix_sym: str,
        lowercase: bool,
        sep: str,
    ) -> None:
        prefix = f'{prefix_sym}db' if lowercase else f'{prefix_sym}DB'
        raw = f'{prefix}{sep}{digits}'
        expected = f'DB-{digits}'
        self.assertEqual(normalize_order_code(raw), expected)
        self.assertEqual(normalize_order_code(expected), expected)

    @hp_settings(max_examples=100, deadline=None)
    @given(
        digits=st.from_regex(r'^[0-9]{1,5}\Z', fullmatch=True),
        include_hash=st.booleans(),
        lowercase=st.booleans(),
        sep=st.sampled_from(('', '-', ' ')),
    )
    def test_normalize_order_code_preserves_legacy_db_numeric_codes(
        self,
        digits: str,
        include_hash: bool,
        lowercase: bool,
        sep: str,
    ) -> None:
        prefix = '#db' if lowercase else '#DB'
        if not include_hash:
            prefix = prefix[1:]
        raw = f'{prefix}{sep}{digits}'
        expected = f'DB-{digits}'
        self.assertEqual(normalize_order_code(raw), expected)
        self.assertEqual(normalize_order_code(expected), expected)

    @hp_settings(max_examples=150, deadline=None)
    @given(st.integers(min_value=1, max_value=150))
    def test_generator_satisfies_all_format_and_alphabet_invariants(
        self,
        _iteration: int,
    ) -> None:
        code = generate_alphanumeric_order_number()
        self.assertRegex(code, SPEC_ORDER_CODE_RE)
        self.assertTrue(is_valid_alphanumeric_order_number(code))

        body = f'{code[3:7]}{code[8:12]}'
        self.assertEqual(len(body), 8)
        self.assertTrue(set(body).isdisjoint(FORBIDDEN_CHARS))
        self.assertGreaterEqual(sum(ch in ORDER_CODE_LETTERS for ch in body), 2)
        self.assertGreaterEqual(sum(ch in ORDER_CODE_DIGITS for ch in body), 2)
        self.assertEqual(normalize_order_code(code), code)

    def test_normalize_order_code_explicit_examples_and_edge_cases(self) -> None:
        self.assertEqual(normalize_order_code('#db-7k4m-9p2x'), 'DB-7K4M-9P2X')
        self.assertEqual(normalize_order_code('№db-7k4m-9p2x'), 'DB-7K4M-9P2X')
        self.assertEqual(normalize_order_code('№ 7k4m-9p2x'), 'DB-7K4M-9P2X')
        self.assertEqual(normalize_order_code('db7k4m9p2x'), 'DB-7K4M-9P2X')
        self.assertEqual(normalize_order_code('7k4m-9p2x'), 'DB-7K4M-9P2X')
        self.assertEqual(normalize_order_code('7K4M9P2X'), 'DB-7K4M-9P2X')
        self.assertEqual(normalize_order_code('DB23-4567'), 'DB-DB23-4567')
        self.assertEqual(normalize_order_code('DB234567'), 'DB-DB23-4567')
        self.assertEqual(normalize_order_code('DB-DB23-4567'), 'DB-DB23-4567')
        self.assertEqual(normalize_order_code('DB-0001'), 'DB-0001')
        self.assertEqual(normalize_order_code('DB-000001'), 'DB-000001')
        self.assertEqual(normalize_order_code('DB-234567'), 'DB-234567')
        self.assertEqual(normalize_order_code('DB-2345678'), 'DB-2345678')
        self.assertEqual(normalize_order_code('DB-23456789'), 'DB-23456789')
        self.assertEqual(normalize_order_code('#db-0001'), 'DB-0001')
        self.assertEqual(normalize_order_code('db0001'), 'DB-0001')
        self.assertEqual(normalize_order_code('delivery'), 'DELIVERY')
        self.assertEqual(normalize_order_code('12345678'), '12345678')
        self.assertEqual(normalize_order_code('   '), '')
        self.assertEqual(normalize_order_code(''), '')
        self.assertEqual(strip_order_code_separators(None), '')
        self.assertEqual(strip_order_code_separators(True), '')

    def test_is_valid_alphanumeric_order_number_rejects_invalid_inputs(self) -> None:
        invalid_samples = (
            '',
            'DB-0001',
            'DB-0K4M-9P2X',
            'DB-OK4M-9P2X',
            'DB-1K4M-9P2X',
            'DB-IK4M-9P2X',
            'DB-LK4M-9P2X',
            'DB-AAAA-BBBB',
            'DB-2345-6789',
            'DB-AAA2-BBBB',
            'DB-234A-6789',
            'db-7k4m-9p2x',
            'DB-7K4M-9P2',
            'DB-7K4M-9P2XX',
            'XX-7K4M-9P2X',
            None,
            12345,
        )
        for sample in invalid_samples:
            self.assertFalse(
                is_valid_alphanumeric_order_number(sample),
                f'Expected {sample!r} to be rejected',
            )


class OrderModelCodeGenerationTest(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(
            email='order.code.owner@doublebite.ua',
            password='StrongPassword123!',
            first_name='Марія',
            last_name='Коваль',
            phone='+380501234567',
        )

    def test_new_order_generates_alphanumeric_code_and_preserves_legacy_explicit(
        self,
    ) -> None:
        generated_numbers = set()
        for idx in range(10):
            order = Order.objects.create(
                user=self.user,
                customer_name=f'Клієнт {idx}',
                customer_phone='+380501234567',
                delivery_address='Київ, вул. Січових Стрільців, 10',
                total_amount=Decimal('350.00'),
            )
            self.assertRegex(order.order_number, SPEC_ORDER_CODE_RE)
            self.assertTrue(is_valid_alphanumeric_order_number(order.order_number))
            body = f'{order.order_number[3:7]}{order.order_number[8:12]}'
            self.assertTrue(set(body).isdisjoint(FORBIDDEN_CHARS))
            generated_numbers.add(order.order_number)
        self.assertEqual(len(generated_numbers), 10)

        legacy = Order.objects.create(
            user=self.user,
            order_number='DB-0001',
            customer_name='Легасі',
            customer_phone='+380501234567',
            delivery_address='Київ',
            total_amount=Decimal('220.00'),
        )
        self.assertEqual(legacy.order_number, 'DB-0001')

        whitespace_order = Order.objects.create(
            user=self.user,
            order_number='   ',
            customer_name='Пробіли',
            customer_phone='+380501234567',
            delivery_address='Київ',
            total_amount=Decimal('220.00'),
        )
        self.assertTrue(is_valid_alphanumeric_order_number(whitespace_order.order_number))

    def test_order_save_retries_on_code_collision_up_to_limit(self) -> None:
        existing = Order.objects.create(
            user=self.user,
            order_number='DB-7K4M-9P2X',
            customer_name='Перший',
            customer_phone='+380501234567',
            delivery_address='Київ',
            total_amount=Decimal('250.00'),
        )
        self.assertEqual(existing.order_number, 'DB-7K4M-9P2X')

        with (
            patch(
                'orders.models.generate_alphanumeric_order_number',
                side_effect=['DB-7K4M-9P2X', 'DB-7K4M-9P2X', 'DB-3M8N-4R6T'],
            ),
            transaction.atomic(),
        ):
            second = Order.objects.create(
                user=self.user,
                customer_name='Другий',
                customer_phone='+380501234567',
                delivery_address='Київ',
                total_amount=Decimal('260.00'),
            )
        self.assertEqual(second.order_number, 'DB-3M8N-4R6T')

    def test_order_save_retries_on_race_integrity_error_inside_atomic(self) -> None:
        Order.objects.create(
            user=self.user,
            order_number='DB-4A5B-6C7D',
            customer_name='Гонка 1',
            customer_phone='+380501234567',
            delivery_address='Київ',
            total_amount=Decimal('250.00'),
        )

        with (
            patch(
                'orders.models.generate_alphanumeric_order_number',
                side_effect=['DB-4A5B-6C7D', 'DB-8E9F-2G3H'],
            ),
            patch.object(Order.objects, 'filter') as mock_filter,
        ):
            mock_filter.return_value.exists.side_effect = [False, True, False]
            with transaction.atomic():
                raced = Order.objects.create(
                    user=self.user,
                    customer_name='Гонка 2',
                    customer_phone='+380501234567',
                    delivery_address='Київ',
                    total_amount=Decimal('260.00'),
                )
        self.assertEqual(raced.order_number, 'DB-8E9F-2G3H')

    def test_order_save_raises_after_20_collisions_and_does_not_swallow_other_integrity_error(
        self,
    ) -> None:
        Order.objects.create(
            user=self.user,
            order_number='DB-2X3Y-4Z5W',
            chat_idempotency_key='idem-key-1',
            customer_name='Існуючий',
            customer_phone='+380501234567',
            delivery_address='Київ',
            total_amount=Decimal('250.00'),
        )

        with (
            patch(
                'orders.models.generate_alphanumeric_order_number',
                return_value='DB-2X3Y-4Z5W',
            ),
            self.assertRaises(RuntimeError),
        ):
            Order.objects.create(
                user=self.user,
                customer_name='Не вдалося',
                customer_phone='+380501234567',
                delivery_address='Київ',
                total_amount=Decimal('250.00'),
            )

        with (
            patch(
                'orders.models.generate_alphanumeric_order_number',
                return_value='DB-9P8Q-7R6S',
            ) as mock_gen,
            self.assertRaises(IntegrityError),
            transaction.atomic(),
        ):
            Order.objects.create(
                user=self.user,
                chat_idempotency_key='idem-key-1',
                customer_name='Дубль ключа',
                customer_phone='+380501234567',
                delivery_address='Київ',
                total_amount=Decimal('250.00'),
            )
        self.assertEqual(mock_gen.call_count, 1)


class OrderLookupViewAndIdorTest(TestCase):
    def setUp(self) -> None:
        cache.clear()
        self.lookup_url = reverse('orders:order_lookup')

        self.owner = User.objects.create_user(
            email='owner@doublebite.ua',
            password='StrongPassword123!',
            role=Role.CUSTOMER,
            first_name='Олександр',
            last_name='Бондар',
            phone='+380501114567',
        )
        self.other_user = User.objects.create_user(
            email='other@doublebite.ua',
            password='StrongPassword123!',
            role=Role.CUSTOMER,
            first_name='Ірина',
            last_name='Ткач',
            phone='+380509998877',
        )
        self.courier = User.objects.create_user(
            email='courier@doublebite.ua',
            password='StrongPassword123!',
            role=Role.COURIER,
            first_name='Петро',
            last_name='Курʼєр',
        )
        self.restaurant_admin = User.objects.create_user(
            email='admin.staff@doublebite.ua',
            password='StrongPassword123!',
            role=Role.RESTAURANT_ADMIN,
            is_staff=True,
            first_name='Олена',
            last_name='Адмін',
        )
        self.superuser = User.objects.create_superuser(
            email='super@doublebite.ua',
            password='StrongPassword123!',
        )

        self.owner_order = Order.objects.create(
            user=self.owner,
            order_number='DB-7K4M-9P2X',
            customer_name='Олександр Бондар',
            customer_phone='+380501114567',
            delivery_address='Київ, вул. Ярославів Вал, 12',
            status=OrderStatus.PREPARING,
            payment_method=PaymentMethod.CASH,
            total_amount=Decimal('540.00'),
        )
        self.guest_order = Order.objects.create(
            user=None,
            guest_token='guest-lookup-token-abc',
            order_number='DB-3N8V-5Q2W',
            customer_name='Гість Трекінг',
            customer_phone='+380673339876',
            delivery_address='Київ, вул. Саксаганського, 7',
            status=OrderStatus.ON_WAY,
            payment_method=PaymentMethod.CARD,
            total_amount=Decimal('420.00'),
        )
        self.legacy_order = Order.objects.create(
            user=self.owner,
            order_number='DB-0001',
            customer_name='Легасі Клієнт',
            customer_phone='+380501114567',
            delivery_address='Київ, вул. Рейтарська, 3',
            status=OrderStatus.PAID,
            total_amount=Decimal('310.00'),
        )

    def test_lookup_page_renders_ukrainian_form(self) -> None:
        resp = self.client.get(self.lookup_url)
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, 'orders/lookup.html')
        self.assertEqual(resp['Cache-Control'], 'no-store')
        html = resp.content.decode('utf-8')
        self.assertIn('Відстежити замовлення', html)
        self.assertIn('name="q"', html)
        self.assertIn('name="phone_last4"', html)
        self.assertNotIn('ORDER_NOT_FOUND', html)

    def test_staff_and_superuser_can_lookup_any_order_in_any_format(self) -> None:
        variants = (
            'DB-7K4M-9P2X',
            '#db-7k4m-9p2x',
            'db7k4m9p2x',
            '7k4m-9p2x',
            '7k4m9p2x',
        )
        expected_url = reverse(
            'orders:tracking',
            kwargs={'order_number': self.owner_order.order_number},
        )

        for staff_user in (self.restaurant_admin, self.superuser):
            cache.clear()
            client = Client()
            client.force_login(staff_user)
            for variant in variants:
                resp = client.get(self.lookup_url, {'q': variant})
                self.assertRedirects(resp, expected_url, fetch_redirect_response=False)

            legacy_resp = client.get(self.lookup_url, {'q': '#db0001'})
            self.assertRedirects(
                legacy_resp,
                reverse('orders:tracking', kwargs={'order_number': 'DB-0001'}),
                fetch_redirect_response=False,
            )

            guest_resp = client.get(self.lookup_url, {'q': '3n8v5q2w'})
            self.assertRedirects(
                guest_resp,
                reverse('orders:tracking', kwargs={'order_number': self.guest_order.order_number}),
                fetch_redirect_response=False,
            )

    def test_owner_and_guest_session_can_lookup_own_order_without_phone_last4(
        self,
    ) -> None:
        owner_client = Client()
        owner_client.force_login(self.owner)
        resp = owner_client.get(self.lookup_url, {'q': '7k4m-9p2x'})
        self.assertRedirects(
            resp,
            reverse('orders:tracking', kwargs={'order_number': 'DB-7K4M-9P2X'}),
        )

        guest_client = Client()
        session = guest_client.session
        session[GUEST_TOKEN_SESSION_KEY] = 'guest-lookup-token-abc'
        session.save()
        guest_resp = guest_client.get(self.lookup_url, {'q': '#db-3n8v-5q2w'})
        self.assertRedirects(
            guest_resp,
            reverse('orders:tracking', kwargs={'order_number': 'DB-3N8V-5Q2W'}),
        )

    def test_lookup_with_matching_phone_last4_grants_session_access_without_token_in_url(
        self,
    ) -> None:
        anon_client = Client()
        resp = anon_client.get(
            self.lookup_url,
            {'q': '7k4m9p2x', 'phone_last4': '4567'},
        )
        expected_url = reverse(
            'orders:tracking',
            kwargs={'order_number': 'DB-7K4M-9P2X'},
        )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp['Location'], expected_url)
        self.assertEqual(resp['Cache-Control'], 'no-store')
        self.assertNotIn('?t=', resp['Location'])

        tracking_resp = anon_client.get(expected_url)
        self.assertEqual(tracking_resp.status_code, 200)
        html = tracking_resp.content.decode('utf-8')
        self.assertIn('DB-7K4M-9P2X', html)
        self.assertIn('Копіювати код', html)

    def test_lookup_with_query_access_token_persists_session_and_opens_tracking(
        self,
    ) -> None:
        anon_client = Client()
        resp = anon_client.get(
            self.lookup_url,
            {'q': '№7k4m-9p2x', 't': self.owner_order.access_token},
        )
        expected_url = reverse(
            'orders:tracking',
            kwargs={'order_number': 'DB-7K4M-9P2X'},
        )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp['Location'], expected_url)
        self.assertEqual(resp['Cache-Control'], 'no-store')
        self.assertNotIn('?t=', resp['Location'])

        tracking_resp = anon_client.get(expected_url)
        self.assertEqual(tracking_resp.status_code, 200)
        self.assertIn('DB-7K4M-9P2X', tracking_resp.content.decode('utf-8'))

    def test_lookup_hides_order_history_link_for_forbidden_staff_roles(self) -> None:
        history_url = reverse('orders:order_list')

        for forbidden_user in (self.restaurant_admin, self.courier):
            cache.clear()
            client = Client()
            client.force_login(forbidden_user)
            resp = client.get(self.lookup_url)
            self.assertEqual(resp.status_code, 200)
            self.assertNotIn(history_url, resp.content.decode('utf-8'))

        for allowed_user in (self.owner, self.superuser):
            cache.clear()
            client = Client()
            client.force_login(allowed_user)
            resp = client.get(self.lookup_url)
            self.assertEqual(resp.status_code, 200)
            self.assertIn(history_url, resp.content.decode('utf-8'))

    def test_lookup_rejects_non_ascii_phone_digits_and_short_order_phone(self) -> None:
        short_phone_order = Order.objects.create(
            user=self.owner,
            order_number='DB-6H7J-8K9M',
            customer_name='Короткий телефон',
            customer_phone='123',
            delivery_address='Київ',
            total_amount=Decimal('210.00'),
        )
        blank_phone_order = Order.objects.create(
            user=self.owner,
            order_number='DB-2C3D-4E5F',
            customer_name='Порожній телефон',
            customer_phone='',
            delivery_address='Київ',
            total_amount=Decimal('210.00'),
        )

        anon_client = Client()
        non_ascii_resp = anon_client.get(
            self.lookup_url,
            {'q': self.owner_order.order_number, 'phone_last4': '٤٥٦٧'},
        )
        self.assertEqual(non_ascii_resp.status_code, 200)
        self.assertEqual(non_ascii_resp.context['error_code'], 'ORDER_NOT_FOUND')

        for target_order, phone_probe in (
            (short_phone_order, '0123'),
            (blank_phone_order, '0000'),
        ):
            resp = anon_client.get(
                self.lookup_url,
                {'q': target_order.order_number, 'phone_last4': phone_probe},
            )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.context['error_code'], 'ORDER_NOT_FOUND')

    def test_slice1_templates_only_use_compiled_tailwind_classes(self) -> None:
        css = (Path(settings.BASE_DIR) / 'static' / 'css' / 'tailwind.css').read_text(
            encoding='utf-8'
        )

        def escape_tw(cls: str) -> str:
            return ''.join(
                f'\\{ch}' if ch in '.:/[]()!@#%' else ch for ch in cls
            )

        for rel in ('templates/orders/lookup.html', 'templates/orders/tracking.html'):
            html = (Path(settings.BASE_DIR) / rel).read_text(encoding='utf-8')
            stripped_html = re.sub(r'\{%.*?%\}', ' ', html)
            classes: set[str] = set()
            for match in re.finditer(r'class="([^"]+)"', stripped_html):
                for tok in match.group(1).split():
                    if '{' not in tok and '}' not in tok and '%' not in tok:
                        classes.add(tok)
            missing = [cls for cls in sorted(classes) if f'.{escape_tw(cls)}' not in css]
            self.assertEqual(
                missing,
                [],
                f'Uncompiled Tailwind classes in {rel}: {missing}',
            )

    def test_idor_protection_returns_identical_neutral_response_without_existence_leak(
        self,
    ) -> None:
        for actor in (None, self.other_user, self.courier):
            cache.clear()
            client = Client()
            if actor is not None:
                client.force_login(actor)

            foreign_no_phone = client.get(self.lookup_url, {'q': 'DB-7K4M-9P2X'})
            nonexistent_no_phone = client.get(self.lookup_url, {'q': 'DB-9Z9Z-9Z9Z'})
            self.assertEqual(foreign_no_phone.status_code, 200)
            self.assertEqual(nonexistent_no_phone.status_code, 200)
            self.assertEqual(foreign_no_phone.context['error_code'], 'ORDER_NOT_FOUND')
            self.assertEqual(nonexistent_no_phone.context['error_code'], 'ORDER_NOT_FOUND')
            self.assertEqual(
                foreign_no_phone.context['error_message'],
                nonexistent_no_phone.context['error_message'],
            )
            self.assertNotIn(self.owner_order.delivery_address, foreign_no_phone.content.decode('utf-8'))
            self.assertNotIn(self.owner_order.customer_name, foreign_no_phone.content.decode('utf-8'))

            foreign_wrong_phone = client.get(
                self.lookup_url,
                {'q': 'DB-7K4M-9P2X', 'phone_last4': '0000'},
            )
            nonexistent_wrong_phone = client.get(
                self.lookup_url,
                {'q': 'DB-9Z9Z-9Z9Z', 'phone_last4': '0000'},
            )
            self.assertEqual(foreign_wrong_phone.status_code, 200)
            self.assertEqual(foreign_wrong_phone.context['error_code'], 'ORDER_NOT_FOUND')
            self.assertEqual(
                foreign_wrong_phone.context['error_message'],
                nonexistent_wrong_phone.context['error_message'],
            )

            short_phone = client.get(
                self.lookup_url,
                {'q': 'DB-7K4M-9P2X', 'phone_last4': '567'},
            )
            self.assertEqual(short_phone.status_code, 200)
            self.assertEqual(short_phone.context['error_code'], 'ORDER_NOT_FOUND')

    def test_tracking_url_normalizes_for_authorized_and_returns_404_for_unauthorized(
        self,
    ) -> None:
        anon_client = Client()
        unauth_resp = anon_client.get(
            reverse('orders:tracking', kwargs={'order_number': 'db7k4m9p2x'})
        )
        self.assertEqual(unauth_resp.status_code, 404)

        owner_client = Client()
        owner_client.force_login(self.owner)
        norm_resp = owner_client.get(
            reverse('orders:tracking', kwargs={'order_number': 'db7k4m9p2x'})
        )
        self.assertRedirects(
            norm_resp,
            reverse('orders:tracking', kwargs={'order_number': 'DB-7K4M-9P2X'}),
        )

    def test_order_lookup_rate_limit_enforces_15_per_60s(self) -> None:
        cache.clear()
        client = Client()
        for attempt in range(15):
            resp = client.get(
                self.lookup_url,
                {'q': f'DB-9Z9Z-9Z{attempt:02d}'},
                REMOTE_ADDR='198.51.100.42',
            )
            self.assertEqual(resp.status_code, 200)

        limited_resp = client.get(
            self.lookup_url,
            {'q': 'DB-7K4M-9P2X'},
            REMOTE_ADDR='198.51.100.42',
        )
        self.assertEqual(limited_resp.status_code, 429)
        self.assertIn('Retry-After', limited_resp)
        self.assertEqual(limited_resp['Cache-Control'], 'no-store')
        self.assertIn('RATE_LIMITED', limited_resp.content.decode('utf-8'))

        other_ip_resp = client.get(
            self.lookup_url,
            {'q': 'DB-7K4M-9P2X'},
            REMOTE_ADDR='198.51.100.99',
        )
        self.assertEqual(other_ip_resp.status_code, 200)


class OmnichannelOrderCodeSearchIntegrationTest(TestCase):
    def setUp(self) -> None:
        cache.clear()
        self.factory = RequestFactory()
        self.customer = User.objects.create_user(
            email='omni.customer@doublebite.ua',
            password='StrongPassword123!',
            role=Role.CUSTOMER,
            first_name='Тарас',
            last_name='Шевченко',
            phone='+380501234567',
        )
        self.other_customer = User.objects.create_user(
            email='omni.other@doublebite.ua',
            password='StrongPassword123!',
            role=Role.CUSTOMER,
            first_name='Леся',
            last_name='Українка',
        )
        self.operator = User.objects.create_user(
            email='omni.operator@doublebite.ua',
            password='StrongPassword123!',
            role=Role.RESTAURANT_ADMIN,
            is_staff=True,
            is_superuser=True,
            first_name='Оператор',
            last_name='Пульту',
        )

        self.order = Order.objects.create(
            user=self.customer,
            order_number='DB-7K4M-9P2X',
            customer_name='Тарас Шевченко',
            customer_phone='+380501234567',
            delivery_address='Київ, вул. Володимирська, 60',
            status=OrderStatus.ON_WAY,
            eta_minutes=20,
            total_amount=Decimal('645.00'),
        )
        self.legacy_order = Order.objects.create(
            user=self.customer,
            order_number='DB-0001',
            customer_name='Тарас Шевченко',
            customer_phone='+380501234567',
            delivery_address='Київ, вул. Володимирська, 60',
            status=OrderStatus.PREPARING,
            eta_minutes=30,
            total_amount=Decimal('320.00'),
        )
        self.guest_order = Order.objects.create(
            user=None,
            guest_token='omni-guest-tok-99',
            order_number='DB-5V6W-8X9Y',
            customer_name='Гість Омні',
            customer_phone='+380671112233',
            delivery_address='Київ, вул. Антоновича, 14',
            status=OrderStatus.PAID,
            total_amount=Decimal('410.00'),
        )

        self.ticket_session = ChatSession.objects.create(
            user=self.customer,
            status=ChatSessionStatus.ESCALATED,
            is_escalated=True,
        )
        SupportTicket.objects.create(
            session=self.ticket_session,
            order=self.order,
            reason=TicketReason.ORDER_ISSUE,
            details='Питання по доставці',
        )

        self.guest_session = ChatSession.objects.create(
            user=None,
            guest_token='omni-guest-tok-99',
            status=ChatSessionStatus.ESCALATED,
            is_escalated=True,
        )
        SupportTicket.objects.create(
            session=self.guest_session,
            reason=TicketReason.HUMAN_REQUESTED,
            details='Потрібна допомога оператора',
        )

    def _make_request(self, *, user=None, guest_token: str = ''):
        req = self.factory.post('/support/chat/stream/')
        req.user = user if user is not None else AnonymousUser()
        session = SessionStore()
        session.create()
        if guest_token:
            session[GUEST_TOKEN_SESSION_KEY] = guest_token
            session.save()
        req.session = session
        return req

    def test_chat_check_order_status_finds_alphanumeric_and_legacy_case_and_dash_insensitively(
        self,
    ) -> None:
        owner_req = self._make_request(user=self.customer)
        for variant in (
            'DB-7K4M-9P2X',
            '#db-7k4m-9p2x',
            '№db-7k4m-9p2x',
            'db7k4m9p2x',
            '7k4m-9p2x',
            '7k4m9p2x',
        ):
            direct = check_order_status_for_request(owner_req, variant)
            self.assertNotIn('error', direct)
            self.assertEqual(direct['order_number'], 'DB-7K4M-9P2X')
            self.assertEqual(
                direct['tracking_url'],
                reverse('orders:tracking', kwargs={'order_number': 'DB-7K4M-9P2X'}),
            )

            via_tool = execute_agent_tool(
                'check_order_status',
                {'order_id': variant},
                request=owner_req,
            )
            self.assertNotIn('error', via_tool)
            self.assertEqual(via_tool['order_number'], 'DB-7K4M-9P2X')

        for legacy_variant in ('DB-0001', '#db-0001', 'db0001', str(self.legacy_order.pk)):
            res = check_order_status_for_request(owner_req, legacy_variant)
            self.assertNotIn('error', res)
            self.assertEqual(res['order_number'], 'DB-0001')

        guest_req = self._make_request(guest_token='omni-guest-tok-99')
        guest_res = check_order_status_for_request(guest_req, '5v6w8x9y')
        self.assertNotIn('error', guest_res)
        self.assertEqual(guest_res['order_number'], 'DB-5V6W-8X9Y')

        other_req = self._make_request(user=self.other_customer)
        blocked = check_order_status_for_request(other_req, 'db7k4m9p2x')
        self.assertIn('error', blocked)

    def test_support_desk_search_finds_sessions_by_alphanumeric_code_without_dashes(
        self,
    ) -> None:
        desk_client = Client()
        desk_client.force_login(self.operator)
        desk_url = reverse('support:desk_index')

        for variant in (
            'DB-7K4M-9P2X',
            '#db-7k4m-9p2x',
            '№db-7k4m-9p2x',
            'db7k4m9p2x',
            '7k4m-9p2x',
            '7k4m9p2x',
        ):
            queue = get_desk_queue(
                tab='waiting',
                query=variant,
                current_operator=self.operator,
            )
            uuids = [item.session_uuid for item in queue['items']]
            self.assertIn(str(self.ticket_session.session_uuid), uuids)
            self.assertNotIn(str(self.guest_session.session_uuid), uuids)

            resp = desk_client.get(desk_url, {'tab': 'waiting', 'q': variant})
            self.assertEqual(resp.status_code, 200)
            self.assertIn(
                str(self.ticket_session.session_uuid),
                resp.content.decode('utf-8'),
            )

        guest_queue = get_desk_queue(
            tab='waiting',
            query='5v6w8x9y',
            current_operator=self.operator,
        )
        guest_uuids = [item.session_uuid for item in guest_queue['items']]
        self.assertIn(str(self.guest_session.session_uuid), guest_uuids)
        self.assertNotIn(str(self.ticket_session.session_uuid), guest_uuids)

        legacy_queue = get_desk_queue(
            tab='waiting',
            query='db0001',
            current_operator=self.operator,
        )
        legacy_uuids = [item.session_uuid for item in legacy_queue['items']]
        self.assertIn(str(self.ticket_session.session_uuid), legacy_uuids)

    def test_order_admin_search_finds_alphanumeric_and_legacy_codes_case_and_dash_insensitively(
        self,
    ) -> None:
        order_admin = admin.site._registry[Order]
        admin_req = self.factory.get('/admin/orders/order/')
        admin_req.user = self.operator

        for variant in (
            'DB-7K4M-9P2X',
            '#db-7k4m-9p2x',
            '№db-7k4m-9p2x',
            'db7k4m9p2x',
            '7k4m-9p2x',
            '7k4m9p2x',
        ):
            qs, _ = order_admin.get_search_results(
                admin_req,
                Order.objects.all(),
                variant,
            )
            self.assertEqual(list(qs.values_list('order_number', flat=True)), ['DB-7K4M-9P2X'])

        legacy_qs, _ = order_admin.get_search_results(
            admin_req,
            Order.objects.all(),
            'db0001',
        )
        self.assertEqual(list(legacy_qs.values_list('order_number', flat=True)), ['DB-0001'])

        admin_client = Client()
        admin_client.force_login(self.operator)
        changelist_url = reverse('admin:orders_order_changelist')
        resp = admin_client.get(changelist_url, {'q': 'db7k4m9p2x'})
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode('utf-8')
        self.assertIn('DB-7K4M-9P2X', html)
        self.assertNotIn('DB-5V6W-8X9Y', html)
