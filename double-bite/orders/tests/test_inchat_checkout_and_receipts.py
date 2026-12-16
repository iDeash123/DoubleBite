import json
import re
import shutil
import smtplib
import subprocess
from decimal import Decimal
from typing import Any
from unittest.mock import MagicMock, patch

import stripe
from accounts.models import DeliveryAddress, Role
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.core import mail
from django.core.cache import cache
from django.template.loader import render_to_string
from django.test import (
    AsyncClient,
    Client,
    RequestFactory,
    SimpleTestCase,
    TestCase,
    override_settings,
)
from django.urls import reverse
from hypothesis import given
from hypothesis import settings as hypothesis_settings
from hypothesis import strategies as st
from menu.models import Category, Dish, DishOption, Promotion, PromoType
from support.agent.client import GeminiSupportAgent
from support.agent.tools import SUPPORT_AGENT_TOOLS, execute_agent_tool
from support.models import (
    ChatMessage,
    ChatSession,
    CustomerMemory,
    MessageRole,
)
from support.realtime import sanitize_event_for_client

from orders.admin import OrderAdmin
from orders.codes import is_valid_alphanumeric_order_number
from orders.models import (
    Cart,
    Order,
    OrderItem,
    OrderStatus,
    PaymentMethod,
    PaymentStatus,
)
from orders.receipts import ReceiptService
from orders.services import (
    CartService,
    OrderService,
    PricingLineItem,
    PromotionSpec,
    calculate_order_pricing,
)

User = get_user_model()

_MONEY_DEC = st.decimals(
    min_value=Decimal('0.00'),
    max_value=Decimal('5000.00'),
    places=2,
    allow_nan=False,
    allow_infinity=False,
)


class _DictSession(dict):
    def __init__(self, session_key: str = 'slice6-sess', guest_token: str = ''):
        super().__init__()
        self.session_key = session_key
        self.modified = False
        if guest_token:
            self['guest_token'] = guest_token

    def create(self) -> None:
        pass

    def save(self) -> None:
        self.modified = False


class _FakeDelta:
    def __init__(self, content: str = '', tool_calls: list[dict[str, Any]] | None = None):
        self.content = content
        self.tool_calls = tool_calls


class _FakeChoice:
    def __init__(self, delta: _FakeDelta):
        self.delta = delta


class _FakeChunkData:
    def __init__(self, delta: _FakeDelta, usage: dict[str, Any] | None = None):
        self.choices = [_FakeChoice(delta)]
        self.usage = usage


class _FakeChunk:
    def __init__(self, data: _FakeChunkData):
        self.data = data


class _FakeStream:
    def __init__(self, chunks: list[_FakeChunk]):
        self._chunks = chunks
        self._index = 0

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._index >= len(self._chunks):
            raise StopAsyncIteration
        chunk = self._chunks[self._index]
        self._index += 1
        return chunk

    async def close(self) -> None:
        pass


class _FakeGeminiClient:
    def __init__(self, rounds: list[list[_FakeChunk]]):
        self._rounds = list(rounds)
        self._call_idx = 0
        self.chat = self

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def stream_async(self, **kwargs: Any) -> _FakeStream:
        idx = min(self._call_idx, len(self._rounds) - 1)
        self._call_idx += 1
        return _FakeStream(self._rounds[idx])


class PricingArithmeticPropertyTest(SimpleTestCase):
    @hypothesis_settings(max_examples=120, deadline=None)
    @given(
        items=st.lists(
            st.builds(
                PricingLineItem,
                dish_id=st.integers(min_value=1, max_value=10),
                category_id=st.one_of(st.none(), st.integers(min_value=1, max_value=5)),
                unit_price=_MONEY_DEC,
                quantity=st.integers(min_value=0, max_value=12),
            ),
            min_size=0,
            max_size=8,
        ),
        promotions=st.lists(
            st.builds(
                PromotionSpec,
                promotion_id=st.integers(min_value=1, max_value=100),
                title=st.text(min_size=1, max_size=24),
                promo_type=st.sampled_from([
                    PromoType.PERCENT,
                    PromoType.FIXED_AMOUNT,
                    PromoType.BUNDLE_GIFT,
                ]),
                discount_value=_MONEY_DEC,
                min_order_amount=_MONEY_DEC,
                applicable_dish_ids=st.frozensets(st.integers(min_value=1, max_value=10), max_size=3),
                applicable_category_ids=st.frozensets(st.integers(min_value=1, max_value=5), max_size=2),
            ),
            min_size=0,
            max_size=5,
        ),
        min_order=_MONEY_DEC,
        free_threshold=_MONEY_DEC,
        delivery_fee=st.decimals(
            min_value=Decimal('0.00'),
            max_value=Decimal('250.00'),
            places=2,
            allow_nan=False,
            allow_infinity=False,
        ),
    )
    def test_decimal_pricing_invariants_hold_for_all_inputs(
        self,
        items: list[PricingLineItem],
        promotions: list[PromotionSpec],
        min_order: Decimal,
        free_threshold: Decimal,
        delivery_fee: Decimal,
    ) -> None:
        result = calculate_order_pricing(
            items,
            promotions,
            min_order_amount=min_order,
            free_delivery_threshold=free_threshold,
            delivery_fee=delivery_fee,
        )
        cent = Decimal('0.01')
        for amount in (
            result.subtotal_amount,
            result.discount_amount,
            result.delivery_fee_amount,
            result.total_amount,
            result.free_delivery_remaining,
        ):
            self.assertIsInstance(amount, Decimal)
            self.assertEqual(amount, amount.quantize(cent))
            self.assertGreaterEqual(amount, Decimal('0.00'))

        self.assertLessEqual(result.discount_amount, result.subtotal_amount)
        self.assertEqual(
            result.subtotal_amount - result.discount_amount + result.delivery_fee_amount,
            result.total_amount,
        )
        self.assertEqual(result.meets_min_amount, result.subtotal_amount >= min_order)

        if result.subtotal_amount == Decimal('0.00'):
            self.assertEqual(result.discount_amount, Decimal('0.00'))
            self.assertEqual(result.delivery_fee_amount, Decimal('0.00'))
            self.assertEqual(result.total_amount, Decimal('0.00'))

        if result.applied_promotion_id is not None:
            matched_promos = [
                p for p in promotions if p.promotion_id == result.applied_promotion_id
            ]
            self.assertTrue(any(p.min_order_amount <= result.subtotal_amount for p in matched_promos))


class InChatCheckoutAndReceiptsTest(TestCase):
    def setUp(self) -> None:
        cache.clear()
        mail.outbox.clear()
        self.factory = RequestFactory()
        self.user = User.objects.create_user(
            email='o.kovalenko@doublebite.ua',
            password='StrongPassword123!',
            first_name='Олександр',
            last_name='Коваленко',
            phone='+380501234567',
        )
        self.other_user = User.objects.create_user(
            email='other.client@doublebite.ua',
            password='StrongPassword123!',
            first_name='Ірина',
            last_name='Сидоренко',
            phone='+380671112233',
        )
        self.admin_user = User.objects.create_user(
            email='admin.rest@doublebite.ua',
            password='StrongPassword123!',
            role=Role.RESTAURANT_ADMIN,
        )
        self.courier_user = User.objects.create_user(
            email='courier.rest@doublebite.ua',
            password='StrongPassword123!',
            role=Role.COURIER,
        )
        self.superuser = User.objects.create_superuser(
            email='super@doublebite.ua',
            password='StrongPassword123!',
        )
        self.default_address = DeliveryAddress.objects.create(
            user=self.user,
            title='Дім',
            city='Київ',
            street='вул. Євгена Коновальця',
            building='15',
            apartment='42',
            is_default=True,
        )

        self.cat_pizza = Category.objects.create(
            name='Піца',
            slug='pizza-slice6',
            display_order=1,
            is_active=True,
        )
        self.cat_drinks = Category.objects.create(
            name='Напої',
            slug='drinks-slice6',
            display_order=2,
            is_active=True,
        )
        self.dish_pizza = Dish.objects.create(
            category=self.cat_pizza,
            title='Піца Їжак з ґрунтовими грибами та європейським сиром',
            slug='pizza-ukrainian-chars',
            price=Decimal('320.00'),
            weight_grams=520,
            calories=890,
            is_available=True,
        )
        self.dish_drink = Dish.objects.create(
            category=self.cat_drinks,
            title='Лимонад Юдзу & Імбир',
            slug='lemonade-yuzu-slice6',
            price=Decimal('95.00'),
            weight_grams=350,
            calories=110,
            is_available=True,
        )
        self.opt_truffle = DishOption.objects.create(
            dish=self.dish_pizza,
            name='Трюфельна олія та європейський пармезан',
            price_delta=Decimal('45.00'),
        )

    def _make_request(
        self,
        *,
        user: Any = None,
        guest_token: str = '',
        path: str = '/support/chat/stream/',
    ):
        req = self.factory.post(path)
        req.user = user if user is not None else AnonymousUser()
        req.session = _DictSession(guest_token=guest_token)
        return req

    def test_tool_schema_contains_prepare_or_create_chat_order(self) -> None:
        by_name = {t['function']['name']: t['function'] for t in SUPPORT_AGENT_TOOLS}
        self.assertIn('prepare_or_create_chat_order', by_name)
        props = by_name['prepare_or_create_chat_order']['parameters']['properties']
        for field in (
            'customer_name',
            'customer_phone',
            'customer_email',
            'delivery_address',
            'payment_method',
            'notes',
            'confirm_saved_profile',
        ):
            self.assertIn(field, props)
        self.assertEqual(props['payment_method']['enum'], ['ONLINE', 'CASH', 'CARD'])

    def test_ac61_prefills_user_profile_and_memory_and_requests_only_missing_fields(self) -> None:
        req_user = self._make_request(user=self.user)
        CartService.add_dish(req_user, dish_id=self.dish_pizza.id, quantity=1)
        chat_session = ChatSession.objects.create(user=self.user)

        res = execute_agent_tool(
            'prepare_or_create_chat_order',
            {},
            request=req_user,
            session=chat_session,
        )
        self.assertEqual(res['status'], 'missing_fields')
        self.assertEqual(res['missing'], ['payment_method'])
        self.assertEqual(res['prefilled']['customer_name'], 'Олександр Коваленко')
        self.assertEqual(res['prefilled']['customer_phone'], '+380501234567')
        self.assertEqual(res['prefilled']['customer_email'], 'o.kovalenko@doublebite.ua')
        self.assertIn('Євгена Коновальця', res['prefilled']['delivery_address'])

        guest_tok = 'guest-mem-checkout-001'
        CustomerMemory.objects.create(
            guest_token=guest_tok,
            preferred_name='Іван Ґонта',
            preferred_phone='+380931112233',
            preferred_email='gonta@example.com',
        )
        req_guest = self._make_request(guest_token=guest_tok)
        CartService.add_dish(req_guest, dish_id=self.dish_pizza.id, quantity=1)
        guest_session = ChatSession.objects.create(guest_token=guest_tok)

        guest_res = execute_agent_tool(
            'prepare_or_create_chat_order',
            {'payment_method': 'CASH'},
            request=req_guest,
            session=guest_session,
        )
        self.assertEqual(guest_res['status'], 'missing_fields')
        self.assertEqual(guest_res['missing'], ['delivery_address'])
        self.assertEqual(guest_res['prefilled']['customer_name'], 'Іван Ґонта')
        self.assertEqual(guest_res['prefilled']['customer_phone'], '+380931112233')
        self.assertEqual(guest_res['prefilled']['customer_email'], 'gonta@example.com')

    @override_settings(STRIPE_SECRET_KEY='sk_test_slice6_online')
    @patch('stripe.checkout.Session.create')
    def test_ac61_applies_best_promotion_creates_online_order_and_emits_payment_card(
        self,
        mock_stripe_create: MagicMock,
    ) -> None:
        promo_10 = Promotion.objects.create(
            title='Знижка 10% на все меню',
            slug='promo-10-all',
            promo_type=PromoType.PERCENT,
            discount_value=Decimal('10.00'),
            min_order_amount=Decimal('500.00'),
            is_active=True,
        )
        promo_fixed = Promotion.objects.create(
            title='Мінус 120 грн на піцу',
            slug='promo-120-pizza',
            promo_type=PromoType.FIXED_AMOUNT,
            discount_value=Decimal('120.00'),
            min_order_amount=Decimal('600.00'),
            is_active=True,
        )
        promo_fixed.applicable_categories.add(self.cat_pizza)

        mock_session = MagicMock()
        mock_session.id = 'cs_test_chat_promo_1'
        mock_session.url = 'https://checkout.stripe.com/c/pay/cs_test_chat_promo_1'
        mock_stripe_create.return_value = mock_session

        req = self._make_request(user=self.user)
        CartService.add_dish(
            req,
            dish_id=self.dish_pizza.id,
            quantity=2,
            option_id=self.opt_truffle.id,
        )
        chat_session = ChatSession.objects.create(user=self.user)

        with self.captureOnCommitCallbacks(execute=True):
            res = execute_agent_tool(
                'prepare_or_create_chat_order',
                {'payment_method': 'ONLINE'},
                request=req,
                session=chat_session,
            )

        self.assertEqual(res['status'], 'created')
        self.assertTrue(is_valid_alphanumeric_order_number(res['order_number']))
        self.assertEqual(res['subtotal_amount'], '730.00')
        self.assertEqual(res['discount_amount'], '120.00')
        self.assertEqual(res['applied_promotion_title'], promo_fixed.title)
        self.assertEqual(res['delivery_fee_amount'], '0.00')
        self.assertEqual(res['total_amount'], '610.00')
        self.assertEqual(res['payment_url'], mock_session.url)
        self.assertEqual(res['payment_card']['kind'], 'payment_card')
        self.assertEqual(res['payment_card']['order_number'], res['order_number'])
        self.assertEqual(res['payment_card']['total_amount'], '610.00')
        self.assertEqual(res['payment_card']['payment_url'], mock_session.url)
        self.assertNotEqual(promo_10.id, promo_fixed.id)

        order = Order.objects.get(order_number=res['order_number'])
        self.assertEqual(order.applied_promotion_id, promo_fixed.id)
        self.assertEqual(order.source_chat_session_id, chat_session.pk)
        self.assertEqual(order.status, OrderStatus.PENDING)
        self.assertEqual(order.total_amount, Decimal('610.00'))

        _, stripe_kwargs = mock_stripe_create.call_args
        charged_cents = sum(
            li['price_data']['unit_amount'] * li['quantity']
            for li in stripe_kwargs['line_items']
        )
        self.assertEqual(charged_cents, 61000)

        cart = CartService.get_cart(req)
        self.assertEqual(cart.items.count(), 0)

    @override_settings(STRIPE_SECRET_KEY='sk_test_slice6_stream_card')
    @patch('stripe.checkout.Session.create')
    async def test_agent_streams_payment_card_sse_event_and_persists_structured_payload(
        self,
        mock_stripe_create: MagicMock,
    ) -> None:
        mock_session = MagicMock()
        mock_session.id = 'cs_test_stream_card_01'
        mock_session.url = 'https://checkout.stripe.com/c/pay/cs_test_stream_card_01'
        mock_stripe_create.return_value = mock_session

        async_client = AsyncClient()
        await async_client.aforce_login(self.user)
        await async_client.post(
            reverse('orders:cart_add', kwargs={'dish_id': self.dish_pizza.id}),
            {'quantity': '2'},
        )

        round1 = [
            _FakeChunk(
                _FakeChunkData(
                    _FakeDelta(
                        tool_calls=[{
                            'index': 0,
                            'id': 'call_checkout_1',
                            'function': {
                                'name': 'prepare_or_create_chat_order',
                                'arguments': json.dumps({'payment_method': 'ONLINE'}),
                            },
                        }]
                    )
                )
            )
        ]
        round2 = [
            _FakeChunk(
                _FakeChunkData(
                    _FakeDelta(
                        content='Замовлення оформлено! Натисніть «Оплатити» нижче.'
                    ),
                    usage={'prompt_tokens': 120, 'completion_tokens': 14, 'total_tokens': 134},
                )
            )
        ]

        with (
            patch.object(
                GeminiSupportAgent,
                '__init__',
                lambda self, **kw: (
                    setattr(self, 'api_key', 'fake-key'),
                    setattr(self, 'model', 'gemini-2.5-flash'),
                    setattr(self, 'vision_model', ''),
                    setattr(self, 'temperature', 0.3),
                    setattr(self, 'max_tokens', 512),
                    setattr(self, 'timeout_ms', 5000),
                    setattr(self, 'reasoning_effort', 'low'),
                    setattr(self, 'max_rounds', 3),
                )
                and None,
            ),
            patch(
                'support.agent.client.GeminiClient',
                return_value=_FakeGeminiClient([round1, round2]),
            ),
        ):
            resp = await async_client.post(
                reverse('support:chat_stream'),
                data=json.dumps({'message': 'Оформи замовлення онлайн'}),
                content_type='application/json',
            )
            self.assertEqual(resp.status_code, 200)
            chunks = [chunk async for chunk in resp.streaming_content]
            body_text = b''.join(
                c if isinstance(c, bytes) else str(c).encode('utf-8') for c in chunks
            ).decode('utf-8')

        events = []
        for line in body_text.splitlines():
            if line.startswith('data: '):
                events.append(json.loads(line[6:]))

        payment_events = [ev for ev in events if 'payment_card' in ev]
        self.assertEqual(len(payment_events), 1)
        card = payment_events[0]['payment_card']
        self.assertEqual(card['kind'], 'payment_card')
        self.assertEqual(card['payment_url'], mock_session.url)
        self.assertTrue(is_valid_alphanumeric_order_number(card['order_number']))

        history_resp = await async_client.get(reverse('support:chat_history'))
        self.assertEqual(history_resp.status_code, 200)
        history_data = history_resp.json()
        assistant_msgs = [m for m in history_data['messages'] if m['role'] == 'assistant']
        self.assertTrue(assistant_msgs)
        self.assertEqual(
            assistant_msgs[-1].get('structured_payload', {}).get('kind'),
            'payment_card',
        )

    def test_ac63_cash_and_card_orders_transition_to_preparing_with_pdf_receipt(self) -> None:
        for idx, method in enumerate((PaymentMethod.CASH, PaymentMethod.CARD)):
            mail.outbox.clear()
            guest_tok = f'guest-cod-token-{idx}'
            req = self._make_request(guest_token=guest_tok)
            CartService.add_dish(
                req,
                dish_id=self.dish_pizza.id,
                quantity=1,
                option_id=self.opt_truffle.id,
            )
            chat_session = ChatSession.objects.create(guest_token=guest_tok)

            with self.captureOnCommitCallbacks(execute=True):
                res = execute_agent_tool(
                    'prepare_or_create_chat_order',
                    {
                        'customer_name': 'Іван Ґонта',
                        'customer_phone': '+380501234567',
                        'customer_email': f'cod{idx}@example.com',
                        'delivery_address': 'Київ, вул. Євгена Коновальця, 15',
                        'payment_method': method,
                    },
                    request=req,
                    session=chat_session,
                )

            self.assertEqual(res['status'], 'created')
            self.assertTrue(res.get('receipt_url'))
            self.assertNotIn('payment_card', res)

            order = Order.objects.get(order_number=res['order_number'])
            self.assertEqual(order.status, OrderStatus.PREPARING)
            self.assertEqual(order.subtotal_amount, Decimal('365.00'))
            self.assertEqual(order.delivery_fee_amount, Decimal('65.00'))
            self.assertEqual(order.total_amount, Decimal('430.00'))
            self.assertTrue(order.receipt_number.startswith('CHK-'))
            self.assertRegex(order.receipt_fiscal_code, r'^[0-9A-F]{4}-[0-9A-F]{4}$')
            self.assertIsNotNone(order.receipt_sent_at)

            self.assertEqual(len(mail.outbox), 1)
            sent = mail.outbox[0]
            self.assertEqual(sent.to, [f'cod{idx}@example.com'])
            self.assertEqual(len(sent.attachments), 1)
            att_name, att_bytes, att_mime = sent.attachments[0]
            self.assertEqual(att_name, f'DoubleBite_Receipt_{order.order_number}.pdf')
            self.assertEqual(att_mime, 'application/pdf')
            self.assertTrue(att_bytes.startswith(b'%PDF-1.'))
            self.assertGreater(len(att_bytes), 1024)

    @override_settings(
        STRIPE_SECRET_KEY='sk_test_slice6_wh',
        STRIPE_WEBHOOK_SECRET='whsec_slice6_test',
    )
    @patch('support.realtime.publish_session_event')
    @patch('stripe.Webhook.construct_event')
    @patch('stripe.checkout.Session.create')
    def test_ac62_stripe_webhook_populates_email_sends_fiscal_pdf_and_publishes_order_paid_sse(
        self,
        mock_stripe_create: MagicMock,
        mock_construct_event: MagicMock,
        mock_publish_sse: MagicMock,
    ) -> None:
        mock_session = MagicMock()
        mock_session.id = 'cs_test_guest_email_fallback'
        mock_session.url = 'https://checkout.stripe.com/c/pay/cs_test_guest_email_fallback'
        mock_stripe_create.return_value = mock_session

        guest_tok = 'guest-stripe-sync-001'
        req = self._make_request(guest_token=guest_tok)
        CartService.add_dish(
            req,
            dish_id=self.dish_pizza.id,
            quantity=2,
            option_id=self.opt_truffle.id,
        )
        chat_session = ChatSession.objects.create(guest_token=guest_tok)

        with self.captureOnCommitCallbacks(execute=True):
            res = execute_agent_tool(
                'prepare_or_create_chat_order',
                {
                    'customer_name': 'Іван Ґонта',
                    'customer_phone': '+380509876543',
                    'delivery_address': 'Київ, вул. Євгена Коновальця, 15',
                    'payment_method': 'ONLINE',
                },
                request=req,
                session=chat_session,
            )

        self.assertEqual(res['status'], 'created')
        order = Order.objects.get(order_number=res['order_number'])
        self.assertEqual(order.customer_email, '')
        self.assertEqual(len(mail.outbox), 0)

        webhook_event = {
            'id': 'evt_slice6_paid_001',
            'type': 'checkout.session.completed',
            'data': {
                'object': {
                    'id': 'cs_test_guest_email_fallback',
                    'payment_status': 'paid',
                    'amount_total': int(order.total_amount * 100),
                    'currency': 'uah',
                    'client_reference_id': order.order_number,
                    'payment_intent': 'pi_slice6_fiscal_001',
                    'customer_details': {'email': 'stripe.buyer@example.com'},
                    'metadata': {
                        'order_number': order.order_number,
                        'order_id': str(order.pk),
                    },
                }
            },
        }
        mock_construct_event.return_value = webhook_event

        client = Client()
        with self.captureOnCommitCallbacks(execute=True):
            wh_resp = client.post(
                reverse('orders:stripe_webhook'),
                data=json.dumps(webhook_event),
                content_type='application/json',
                HTTP_STRIPE_SIGNATURE='t=123,v1=valid',
            )
        self.assertEqual(wh_resp.status_code, 200)

        order.refresh_from_db()
        self.assertEqual(order.payment_status, PaymentStatus.PAID)
        self.assertIn(order.status, (OrderStatus.PAID, OrderStatus.PREPARING))
        self.assertEqual(order.customer_email, 'stripe.buyer@example.com')
        self.assertTrue(order.receipt_number.startswith('CHK-'))
        self.assertRegex(order.receipt_fiscal_code, r'^[0-9A-F]{4}-[0-9A-F]{4}$')
        self.assertIsNotNone(order.receipt_issued_at)
        self.assertIsNotNone(order.receipt_sent_at)

        self.assertEqual(len(mail.outbox), 1)
        receipt_mail = mail.outbox[0]
        self.assertEqual(receipt_mail.to, ['stripe.buyer@example.com'])
        self.assertIn(order.receipt_number, receipt_mail.body)
        self.assertIn(order.receipt_fiscal_code, receipt_mail.body)
        html_body = receipt_mail.alternatives[0][0]
        self.assertIn(order.receipt_number, html_body)
        self.assertIn(order.receipt_fiscal_code, html_body)
        self.assertIn('Завантажити чек (PDF)', html_body)
        self.assertNotIn('display: flex', html_body.lower())

        self.assertEqual(len(receipt_mail.attachments), 1)
        att_name, att_bytes, att_mime = receipt_mail.attachments[0]
        self.assertEqual(att_name, f'DoubleBite_Receipt_{order.order_number}.pdf')
        self.assertEqual(att_mime, 'application/pdf')
        self.assertTrue(att_bytes.startswith(b'%PDF-1.'))
        self.assertGreater(len(att_bytes), 1024)
        self.assertIn(b'%%EOF', att_bytes)

        paid_msgs = list(
            ChatMessage.objects.filter(session=chat_session, role=MessageRole.SYSTEM)
        )
        self.assertEqual(len(paid_msgs), 1)
        self.assertEqual(
            paid_msgs[0].content,
            f'Оплачено · замовлення #{order.order_number} передано на кухню',
        )
        sp = paid_msgs[0].structured_payload
        self.assertEqual(sp['kind'], 'order_paid')
        self.assertEqual(sp['order_number'], order.order_number)
        self.assertTrue(sp['receipt_emailed'])
        self.assertIn(f'/orders/tracking/{order.order_number}/', sp['tracking_url'])
        self.assertIn(f'/orders/receipt/{order.order_number}/', sp['receipt_url'])

        order_paid_calls = [
            call for call in mock_publish_sse.call_args_list if call.args[1] == 'order_paid'
        ]
        self.assertEqual(len(order_paid_calls), 1)
        self.assertEqual(order_paid_calls[0].args[0], chat_session.session_uuid)

        sanitized = sanitize_event_for_client({
            'type': 'order_paid',
            'session_uuid': str(chat_session.session_uuid),
            'event_id': paid_msgs[0].id,
            'data': order_paid_calls[0].args[2],
        })
        self.assertEqual(sanitized['type'], 'order_paid')
        self.assertEqual(
            sanitized['data']['structured_payload']['kind'],
            'order_paid',
        )

    def test_pdf_receipt_contract_with_ukrainian_characters_and_discount(self) -> None:
        promo = Promotion.objects.create(
            title='Європейська знижка «Їжак і Ґрунт» 15%',
            slug='uk-promo-chars',
            promo_type=PromoType.PERCENT,
            discount_value=Decimal('15.00'),
            min_order_amount=Decimal('200.00'),
            is_active=True,
        )
        order = Order.objects.create(
            user=self.user,
            customer_name='Іван Ґонта-Їжакевич',
            customer_phone='+380501234567',
            customer_email='uk@example.com',
            delivery_address='Київ, вул. Євгена Коновальця, 15, підʼїзд 2',
            payment_method=PaymentMethod.ONLINE,
            status=OrderStatus.PAID,
            payment_status=PaymentStatus.PAID,
            subtotal_amount=Decimal('730.00'),
            discount_amount=Decimal('109.50'),
            delivery_fee_amount=Decimal('0.00'),
            total_amount=Decimal('620.50'),
            applied_promotion=promo,
            stripe_payment_intent_id='pi_uk_chars_999',
        )
        OrderItem.objects.create(
            order=order,
            dish=self.dish_pizza,
            dish_title=self.dish_pizza.title,
            price=Decimal('365.00'),
            quantity=2,
            selected_options=[{'option_id': self.opt_truffle.id, 'name': self.opt_truffle.name}],
        )

        data = ReceiptService.build_receipt_data(order)
        self.assertTrue(data.is_fiscal)
        self.assertTrue(data.receipt_number.startswith('CHK-'))
        self.assertRegex(data.fiscal_code, r'^[0-9A-F]{4}-[0-9A-F]{4}$')
        self.assertEqual(data.subtotal_amount, Decimal('730.00'))
        self.assertEqual(data.discount_amount, Decimal('109.50'))
        self.assertEqual(data.total_amount, Decimal('620.50'))
        self.assertEqual(data.promotion_title, promo.title)
        self.assertEqual(data.stripe_payment_intent_id, 'pi_uk_chars_999')
        self.assertIn(order.order_number, data.tracking_url)

        pdf_bytes = ReceiptService.build_receipt_pdf(order)
        self.assertTrue(pdf_bytes.startswith(b'%PDF-1.'))
        self.assertGreater(len(pdf_bytes), 2048)
        self.assertIn(b'%%EOF', pdf_bytes)
        self.assertIn(b'JetBrainsMono', pdf_bytes)

    @override_settings(STRIPE_SECRET_KEY='sk_test_slice6_idem')
    @patch('stripe.checkout.Session.create')
    def test_idempotency_double_prepare_or_create_chat_order_creates_single_order(
        self,
        mock_stripe_create: MagicMock,
    ) -> None:
        mock_session = MagicMock()
        mock_session.id = 'cs_test_idem_001'
        mock_session.url = 'https://checkout.stripe.com/c/pay/cs_test_idem_001'
        mock_stripe_create.return_value = mock_session

        req = self._make_request(user=self.user)
        CartService.add_dish(req, dish_id=self.dish_pizza.id, quantity=2)
        chat_session = ChatSession.objects.create(user=self.user)

        with self.captureOnCommitCallbacks(execute=True):
            first = execute_agent_tool(
                'prepare_or_create_chat_order',
                {'payment_method': 'ONLINE'},
                request=req,
                session=chat_session,
            )
            second = execute_agent_tool(
                'prepare_or_create_chat_order',
                {'payment_method': 'ONLINE'},
                request=req,
                session=chat_session,
            )

        self.assertEqual(first['status'], 'created')
        self.assertEqual(second['status'], 'created')
        self.assertEqual(first['order_number'], second['order_number'])
        self.assertEqual(first['payment_url'], second['payment_url'])
        self.assertEqual(Order.objects.filter(source_chat_session=chat_session).count(), 1)
        self.assertEqual(mock_stripe_create.call_count, 1)

        CartService.add_dish(req, dish_id=self.dish_pizza.id, quantity=1)
        with self.captureOnCommitCallbacks(execute=True):
            r1 = OrderService.create_order_from_chat(
                req,
                session=chat_session,
                customer_name='Олександр Коваленко',
                customer_phone='+380501234567',
                delivery_address='Київ, вул. Євгена Коновальця, 15',
                payment_method=PaymentMethod.CASH,
                customer_email='o.kovalenko@doublebite.ua',
                chat_idempotency_key='explicit-key-123',
            )
            r2 = OrderService.create_order_from_chat(
                req,
                session=chat_session,
                customer_name='Олександр Коваленко',
                customer_phone='+380501234567',
                delivery_address='Київ, вул. Євгена Коновальця, 15',
                payment_method=PaymentMethod.CASH,
                customer_email='o.kovalenko@doublebite.ua',
                chat_idempotency_key='explicit-key-123',
            )
        self.assertTrue(r1.created)
        self.assertFalse(r2.created)
        self.assertEqual(r1.order.pk, r2.order.pk)

    @override_settings(STRIPE_WEBHOOK_SECRET='whsec_idem_double')
    @patch('support.realtime.publish_session_event')
    @patch('stripe.Webhook.construct_event')
    def test_idempotency_double_stripe_webhook_sends_one_receipt_and_one_order_paid_message(
        self,
        mock_construct_event: MagicMock,
        mock_publish_sse: MagicMock,
    ) -> None:
        chat_session = ChatSession.objects.create(user=self.user)
        order = Order.objects.create(
            user=self.user,
            customer_name='Олександр Коваленко',
            customer_phone='+380501234567',
            customer_email=self.user.email,
            delivery_address='Київ, вул. Євгена Коновальця, 15',
            payment_method=PaymentMethod.ONLINE,
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            subtotal_amount=Decimal('640.00'),
            total_amount=Decimal('640.00'),
            stripe_session_id='cs_double_wh_1',
            source_chat_session=chat_session,
        )
        OrderItem.objects.create(
            order=order,
            dish=self.dish_pizza,
            dish_title=self.dish_pizza.title,
            price=Decimal('320.00'),
            quantity=2,
        )

        payload_obj = {
            'id': 'cs_double_wh_1',
            'payment_status': 'paid',
            'amount_total': 64000,
            'currency': 'uah',
            'client_reference_id': order.order_number,
            'payment_intent': 'pi_double_wh_1',
            'customer_details': {'email': self.user.email},
            'metadata': {'order_number': order.order_number, 'order_id': str(order.pk)},
        }

        client = Client()
        for evt_id in ('evt_double_1', 'evt_double_1', 'evt_double_2_retry'):
            mock_construct_event.return_value = {
                'id': evt_id,
                'type': 'checkout.session.completed',
                'data': {'object': payload_obj},
            }
            with self.captureOnCommitCallbacks(execute=True):
                resp = client.post(
                    reverse('orders:stripe_webhook'),
                    data=json.dumps({'id': evt_id}),
                    content_type='application/json',
                    HTTP_STRIPE_SIGNATURE='t=123,v1=sig',
                )
            self.assertEqual(resp.status_code, 200)

        from orders.emails import send_stripe_receipt_email

        extra_sent = send_stripe_receipt_email(order, session=payload_obj)
        self.assertEqual(extra_sent, 0)

        self.assertEqual(len(mail.outbox), 1)
        paid_msgs = ChatMessage.objects.filter(session=chat_session, role=MessageRole.SYSTEM)
        self.assertEqual(paid_msgs.count(), 1)
        order_paid_events = [
            call for call in mock_publish_sse.call_args_list if call.args[1] == 'order_paid'
        ]
        self.assertEqual(len(order_paid_events), 1)

    @override_settings(STRIPE_SECRET_KEY='sk_test_slice6_fail')
    @patch('stripe.checkout.Session.create', side_effect=stripe.APIConnectionError('Stripe down'))
    def test_error_path_stripe_failure_returns_clean_error_and_preserves_cart(
        self,
        mock_stripe_create: MagicMock,
    ) -> None:
        req = self._make_request(user=self.user)
        CartService.add_dish(req, dish_id=self.dish_pizza.id, quantity=2)
        chat_session = ChatSession.objects.create(user=self.user)

        before_orders = Order.objects.count()
        res = execute_agent_tool(
            'prepare_or_create_chat_order',
            {'payment_method': 'ONLINE'},
            request=req,
            session=chat_session,
        )

        self.assertEqual(res['status'], 'error')
        self.assertIn('Stripe', res['error'])
        self.assertEqual(Order.objects.count(), before_orders)

        cart = Cart.objects.get(user=self.user)
        self.assertEqual(cart.items.count(), 1)
        self.assertEqual(cart.items.first().quantity, 2)
        self.assertEqual(mock_stripe_create.call_count, 1)

    @override_settings(STRIPE_WEBHOOK_SECRET='whsec_smtp_fail')
    @patch('config.emails.EmailMultiAlternatives.send', side_effect=smtplib.SMTPException('SMTP down'))
    @patch('stripe.Webhook.construct_event')
    def test_error_path_smtp_failure_does_not_rollback_paid_status(
        self,
        mock_construct_event: MagicMock,
        mock_email_send: MagicMock,
    ) -> None:
        order = Order.objects.create(
            user=self.user,
            customer_name='Олександр Коваленко',
            customer_phone='+380501234567',
            customer_email=self.user.email,
            delivery_address='Київ, вул. Євгена Коновальця, 15',
            payment_method=PaymentMethod.ONLINE,
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            subtotal_amount=Decimal('320.00'),
            delivery_fee_amount=Decimal('65.00'),
            total_amount=Decimal('385.00'),
            stripe_session_id='cs_smtp_fail_1',
        )
        OrderItem.objects.create(
            order=order,
            dish=self.dish_pizza,
            dish_title=self.dish_pizza.title,
            price=Decimal('320.00'),
            quantity=1,
        )

        mock_construct_event.return_value = {
            'id': 'evt_smtp_fail_1',
            'type': 'checkout.session.completed',
            'data': {
                'object': {
                    'id': 'cs_smtp_fail_1',
                    'payment_status': 'paid',
                    'amount_total': 38500,
                    'currency': 'uah',
                    'client_reference_id': order.order_number,
                    'payment_intent': 'pi_smtp_fail_1',
                    'customer_details': {'email': self.user.email},
                    'metadata': {'order_number': order.order_number},
                }
            },
        }

        client = Client()
        with self.captureOnCommitCallbacks(execute=True):
            resp = client.post(
                reverse('orders:stripe_webhook'),
                data=json.dumps({'id': 'evt_smtp_fail_1'}),
                content_type='application/json',
                HTTP_STRIPE_SIGNATURE='t=123,v1=sig',
            )

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(mock_email_send.call_count, 1)

        order.refresh_from_db()
        self.assertEqual(order.payment_status, PaymentStatus.PAID)
        self.assertIn(order.status, (OrderStatus.PAID, OrderStatus.PREPARING))
        self.assertTrue(order.receipt_number.startswith('CHK-'))
        self.assertIsNone(order.receipt_sent_at)

    def test_ac64_receipt_pdf_endpoint_and_idor_protection(self) -> None:
        paid_order = Order.objects.create(
            user=self.user,
            customer_name='Олександр Коваленко',
            customer_phone='+380501234567',
            customer_email=self.user.email,
            delivery_address='Київ, вул. Євгена Коновальця, 15',
            payment_method=PaymentMethod.ONLINE,
            status=OrderStatus.PAID,
            payment_status=PaymentStatus.PAID,
            subtotal_amount=Decimal('640.00'),
            total_amount=Decimal('640.00'),
        )
        OrderItem.objects.create(
            order=paid_order,
            dish=self.dish_pizza,
            dish_title=self.dish_pizza.title,
            price=Decimal('320.00'),
            quantity=2,
        )
        unpaid_online = Order.objects.create(
            user=self.user,
            customer_name='Олександр Коваленко',
            customer_phone='+380501234567',
            delivery_address='Київ',
            payment_method=PaymentMethod.ONLINE,
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            total_amount=Decimal('320.00'),
        )
        cancelled_cod = Order.objects.create(
            user=self.user,
            customer_name='Олександр Коваленко',
            customer_phone='+380501234567',
            delivery_address='Київ',
            payment_method=PaymentMethod.CASH,
            status=OrderStatus.CANCELLED,
            payment_status=PaymentStatus.PENDING,
            total_amount=Decimal('320.00'),
        )
        guest_cod = Order.objects.create(
            user=None,
            guest_token='guest-receipt-owner-tok',
            customer_name='Гість Чек',
            customer_phone='+380501112233',
            delivery_address='Київ, вул. Франка, 5',
            payment_method=PaymentMethod.CASH,
            status=OrderStatus.PREPARING,
            payment_status=PaymentStatus.PENDING,
            total_amount=Decimal('385.00'),
        )

        paid_url = reverse('orders:order_receipt_pdf', kwargs={'order_number': paid_order.order_number})
        unpaid_url = reverse('orders:order_receipt_pdf', kwargs={'order_number': unpaid_online.order_number})
        cancelled_url = reverse('orders:order_receipt_pdf', kwargs={'order_number': cancelled_cod.order_number})
        guest_url = reverse('orders:order_receipt_pdf', kwargs={'order_number': guest_cod.order_number})

        anon_client = Client()
        self.assertEqual(anon_client.get(paid_url).status_code, 404)
        self.assertEqual(anon_client.get(f'{paid_url}?t=wrong-token').status_code, 404)

        other_client = Client()
        other_client.force_login(self.other_user)
        self.assertEqual(other_client.get(paid_url).status_code, 404)

        courier_client = Client()
        courier_client.force_login(self.courier_user)
        self.assertEqual(courier_client.get(paid_url).status_code, 404)

        owner_client = Client()
        owner_client.force_login(self.user)
        owner_resp = owner_client.get(paid_url)
        self.assertEqual(owner_resp.status_code, 200)
        self.assertEqual(owner_resp['Content-Type'], 'application/pdf')
        self.assertIn(
            f'DoubleBite_Receipt_{paid_order.order_number}.pdf',
            owner_resp['Content-Disposition'],
        )
        self.assertTrue(owner_resp.content.startswith(b'%PDF-1.'))
        self.assertGreater(len(owner_resp.content), 1024)

        self.assertEqual(owner_client.get(unpaid_url).status_code, 404)
        self.assertEqual(owner_client.get(cancelled_url).status_code, 404)

        tracking_paid_resp = owner_client.get(
            reverse('orders:tracking', kwargs={'order_number': paid_order.order_number})
        )
        self.assertEqual(tracking_paid_resp.status_code, 200)
        paid_html = tracking_paid_resp.content.decode('utf-8')
        self.assertIn(paid_url, paid_html)
        self.assertIn('Завантажити чек (PDF)', paid_html)

        tracking_unpaid_resp = owner_client.get(
            reverse('orders:tracking', kwargs={'order_number': unpaid_online.order_number})
        )
        self.assertEqual(tracking_unpaid_resp.status_code, 200)
        unpaid_html = tracking_unpaid_resp.content.decode('utf-8')
        self.assertNotIn(unpaid_url, unpaid_html)

        order_admin = OrderAdmin(Order, None)
        self.assertIn(paid_url, order_admin.receipt_pdf_link(paid_order))
        self.assertEqual(order_admin.receipt_pdf_link(unpaid_online), '—')

        status_req = self._make_request(user=self.user)
        status_paid = execute_agent_tool(
            'check_order_status',
            {'order_id': paid_order.order_number},
            request=status_req,
        )
        self.assertIn(paid_url, status_paid.get('receipt_url', ''))

        staff_req = self._make_request(user=self.courier_user)
        staff_res = execute_agent_tool(
            'prepare_or_create_chat_order',
            {
                'customer_name': 'Курʼєр',
                'customer_phone': '+380501234567',
                'delivery_address': 'Київ',
                'payment_method': 'CASH',
            },
            request=staff_req,
        )
        self.assertEqual(staff_res['status'], 'error')

        low_req = self._make_request(user=self.user)
        CartService.add_dish(low_req, dish_id=self.dish_drink.id, quantity=1)
        low_res = execute_agent_tool(
            'prepare_or_create_chat_order',
            {'payment_method': 'CASH'},
            request=low_req,
        )
        self.assertEqual(low_res['status'], 'error')
        self.assertIn('Мінімальна сума', low_res['error'])

        token_resp = anon_client.get(f'{guest_url}?t={guest_cod.access_token}')
        self.assertEqual(token_resp.status_code, 200)
        self.assertEqual(token_resp['Content-Type'], 'application/pdf')
        self.assertTrue(token_resp.content.startswith(b'%PDF-1.'))

        admin_client = Client()
        admin_client.force_login(self.admin_user)
        admin_resp = admin_client.get(paid_url)
        self.assertEqual(admin_resp.status_code, 200)
        self.assertTrue(admin_resp.content.startswith(b'%PDF-1.'))

        super_client = Client()
        super_client.force_login(self.superuser)
        super_resp = super_client.get(paid_url)
        self.assertEqual(super_resp.status_code, 200)
        self.assertTrue(super_resp.content.startswith(b'%PDF-1.'))

    def test_ac64_chat_widget_renders_payment_card_and_order_paid_events(self) -> None:
        node_bin = shutil.which('node')
        self.assertIsNotNone(node_bin, 'Node.js is required to test chat_widget.html JS')

        req = self.factory.get('/menu/')
        req.user = AnonymousUser()
        rendered = render_to_string(
            'support/chat_widget.html',
            {'cart_items_count': 0, 'csp_nonce': 'slice6-nonce'},
            request=req,
        )
        self.assertIn('Оплата замовлення', rendered)
        self.assertIn('Оплатити', rendered)
        self.assertIn('Електронний чек надіслано на вашу пошту', rendered)
        self.assertIn('Відстежити замовлення', rendered)
        self.assertIn('Завантажити чек (PDF)', rendered)
        self.assertNotIn('gemini', rendered.lower())
        self.assertNotIn('mistral', rendered.lower())

        xdata_match = re.search(
            r'id="ai-chat-widget"\s+x-data="(\{[\s\S]*?\n {2}\})"',
            rendered,
        )
        self.assertIsNotNone(xdata_match)
        xdata_expr = xdata_match.group(1)

        harness = f"""
        const vm = require('vm');
        const esListeners = {{}};
        class FakeEventSource {{
          constructor(url) {{
            this.url = url;
            this.readyState = 1;
          }}
          addEventListener(ev, fn) {{
            (esListeners[ev] ||= []).push(fn);
          }}
          close() {{ this.readyState = 2; }}
        }}
        FakeEventSource.CLOSED = 2;
        const streamPayload = [
          'data: ' + JSON.stringify({{ token: 'Замовлення #DB-7K4M-9P2X створено.' }}),
          'data: ' + JSON.stringify({{
            payment_card: {{
              kind: 'payment_card',
              order_number: 'DB-7K4M-9P2X',
              payment_method: 'ONLINE',
              total_amount: '645.00',
              currency: 'грн',
              payment_url: 'https://checkout.stripe.com/c/pay/cs_vm_test',
              tracking_url: '/orders/tracking/DB-7K4M-9P2X/?t=tok',
              subtitle: 'Картка, Apple Pay, Google Pay',
            }}
          }}),
          'data: ' + JSON.stringify({{ done: true }}),
        ].join('\\n') + '\\n';
        const encoded = new TextEncoder().encode(streamPayload);
        let readOnce = false;
        const fetchImpl = async (url) => {{
          if (url.includes('/support/chat/stream/')) {{
            return {{
              ok: true,
              status: 200,
              headers: {{ get: (k) => (k === 'X-Chat-Session-UUID' ? 'sess-uuid-1' : null) }},
              body: {{
                getReader: () => ({{
                  read: async () => {{
                    if (!readOnce) {{
                      readOnce = true;
                      return {{ done: false, value: encoded }};
                    }}
                    return {{ done: true, value: undefined }};
                  }},
                  cancel: async () => {{}},
                }}),
              }},
            }};
          }}
          return {{
            ok: true,
            status: 200,
            json: async () => ({{
              session_uuid: null,
              status: 'ACTIVE',
              is_escalated: false,
              operator_connected: false,
              is_working_hours: true,
              working_hours_label: '10:00–22:00',
              last_message_id: 0,
              messages: [],
            }}),
          }};
        }};
        const doc = {{
          hidden: false,
          cookie: 'csrftoken=tok',
          querySelector: () => null,
          getElementById: () => null,
          addEventListener: () => {{}},
          removeEventListener: () => {{}},
        }};
        const sandbox = {{
          document: doc,
          window: {{ htmx: null, EventSource: FakeEventSource }},
          EventSource: FakeEventSource,
          fetch: fetchImpl,
          AbortController,
          TextDecoder,
          encodeURIComponent,
          decodeURIComponent,
          JSON, Math, Array, Boolean, String, Number, Date, Set,
          setTimeout: () => 1,
          clearTimeout: () => {{}},
        }};
        const w = vm.runInNewContext('(' + {json.dumps(xdata_expr)} + ')', sandbox);
        w.$nextTick = (cb) => cb();
        w.$refs = {{
          msgContainer: {{ scrollTop: 0, scrollHeight: 400, clientHeight: 400 }},
          chatInput: {{ style: {{ height: '' }}, scrollHeight: 44 }},
        }};
        (async () => {{
          await w.init();
          w.open = true;
          w.input = 'Оформи замовлення';
          await w.sendMessage();
          const paymentMsg = w.messages.find(m => w.isPaymentCardMessage(m));
          const orderPaidHandlers = esListeners['order_paid'] || [];
          const paidEvt = {{
            data: JSON.stringify({{
              type: 'order_paid',
              session_uuid: 'sess-uuid-1',
              event_id: 99,
              data: {{
                id: 99,
                role: 'system',
                sender: 'system',
                content: 'Оплачено · замовлення #DB-7K4M-9P2X передано на кухню',
                structured_payload: {{
                  kind: 'order_paid',
                  order_number: 'DB-7K4M-9P2X',
                  tracking_url: '/orders/tracking/DB-7K4M-9P2X/?t=tok',
                  receipt_url: '/orders/receipt/DB-7K4M-9P2X/?t=tok',
                  receipt_emailed: true,
                }},
                created_at: '19:42',
              }},
            }}),
          }};
          for (const fn of orderPaidHandlers) fn(paidEvt);
          for (const fn of orderPaidHandlers) fn(paidEvt);
          const paidMsgs = w.messages.filter(m => w.isOrderPaidMessage(m));
          process.stdout.write(JSON.stringify({{
            hasPaymentCard: Boolean(paymentMsg),
            paymentOrder: paymentMsg?.structured_payload?.order_number || '',
            orderPaidCount: paidMsgs.length,
            paidContent: paidMsgs[0]?.content || '',
            paidReceiptUrl: paidMsgs[0]?.structured_payload?.receipt_url || '',
            blocksJsPaymentUrl: !w.isSafeExternalUrl('javascript:alert(1)'),
            blocksBadRelativeUrl: !w.isSafeRelativeOrderUrl('//evil.com/orders/receipt/x'),
          }}));
        }})();
        """
        proc = subprocess.run(  # noqa: S603
            [str(node_bin), '-'],
            input=harness,
            capture_output=True,
            text=True,
            encoding='utf-8',
            check=True,
        )
        out = json.loads(proc.stdout)
        self.assertTrue(out['hasPaymentCard'])
        self.assertEqual(out['paymentOrder'], 'DB-7K4M-9P2X')
        self.assertEqual(out['orderPaidCount'], 1)
        self.assertEqual(
            out['paidContent'],
            'Оплачено · замовлення #DB-7K4M-9P2X передано на кухню',
        )
        self.assertEqual(
            out['paidReceiptUrl'],
            '/orders/receipt/DB-7K4M-9P2X/?t=tok',
        )
        self.assertTrue(out['blocksJsPaymentUrl'])
        self.assertTrue(out['blocksBadRelativeUrl'])

    @override_settings(STRIPE_SECRET_KEY='sk_test_slice6_cancel_retry')
    @patch('stripe.checkout.Session.create')
    def test_cancelled_chat_order_allows_reordering_within_idempotency_window(
        self,
        mock_stripe_create: MagicMock,
    ) -> None:
        s1 = MagicMock()
        s1.id = 'cs_cancel_retry_1'
        s1.url = 'https://checkout.stripe.com/c/pay/cs_cancel_retry_1'
        s2 = MagicMock()
        s2.id = 'cs_cancel_retry_2'
        s2.url = 'https://checkout.stripe.com/c/pay/cs_cancel_retry_2'
        mock_stripe_create.side_effect = [s1, s2]

        req = self._make_request(user=self.user)
        chat_session = ChatSession.objects.create(user=self.user)
        CartService.add_dish(req, dish_id=self.dish_pizza.id, quantity=1)

        with self.captureOnCommitCallbacks(execute=True):
            first = OrderService.create_order_from_chat(
                req,
                session=chat_session,
                customer_name='Олександр Коваленко',
                customer_phone='+380501234567',
                delivery_address='Київ, вул. Євгена Коновальця, 15',
                payment_method=PaymentMethod.ONLINE,
                customer_email=self.user.email,
            )
        self.assertTrue(first.created)
        first_order = first.order
        self.assertTrue(first_order.chat_idempotency_key)

        OrderService.cancel_order(first_order)
        first_order.refresh_from_db()
        self.assertEqual(first_order.status, OrderStatus.CANCELLED)
        self.assertEqual(first_order.chat_idempotency_key, '')

        CartService.add_dish(req, dish_id=self.dish_pizza.id, quantity=1)
        with self.captureOnCommitCallbacks(execute=True):
            second = OrderService.create_order_from_chat(
                req,
                session=chat_session,
                customer_name='Олександр Коваленко',
                customer_phone='+380501234567',
                delivery_address='Київ, вул. Євгена Коновальця, 15',
                payment_method=PaymentMethod.ONLINE,
                customer_email=self.user.email,
            )
        self.assertTrue(second.created)
        self.assertNotEqual(second.order.pk, first_order.pk)
        self.assertEqual(second.order.status, OrderStatus.PENDING)
        self.assertEqual(second.payment_url, s2.url)
        self.assertEqual(Cart.objects.get(user=self.user).items.count(), 0)

        legacy_cancelled = Order.objects.create(
            user=self.user,
            customer_name='Олександр Коваленко',
            customer_phone='+380501234567',
            customer_email=self.user.email,
            delivery_address='Київ, вул. Євгена Коновальця, 15',
            payment_method=PaymentMethod.CASH,
            status=OrderStatus.CANCELLED,
            payment_status=PaymentStatus.PENDING,
            subtotal_amount=Decimal('320.00'),
            total_amount=Decimal('385.00'),
            source_chat_session=chat_session,
            chat_idempotency_key='cancel-retry-explicit-1',
        )
        CartService.add_dish(req, dish_id=self.dish_pizza.id, quantity=1)
        with self.captureOnCommitCallbacks(execute=True):
            third = OrderService.create_order_from_chat(
                req,
                session=chat_session,
                customer_name='Олександр Коваленко',
                customer_phone='+380501234567',
                delivery_address='Київ, вул. Євгена Коновальця, 15',
                payment_method=PaymentMethod.CASH,
                customer_email=self.user.email,
                chat_idempotency_key='cancel-retry-explicit-1',
            )
        self.assertTrue(third.created)
        self.assertNotEqual(third.order.pk, legacy_cancelled.pk)
        self.assertEqual(third.order.status, OrderStatus.PREPARING)
        legacy_cancelled.refresh_from_db()
        self.assertEqual(legacy_cancelled.chat_idempotency_key, '')

    @override_settings(STRIPE_SECRET_KEY='sk_test_slice6_mismatch_guard')
    @patch('stripe.checkout.Session.create')
    def test_stripe_checkout_falls_back_to_exact_total_even_with_zero_delivery(
        self,
        mock_stripe_create: MagicMock,
    ) -> None:
        from orders.services import StripeService

        mock_session = MagicMock()
        mock_session.id = 'cs_test_exact_total_001'
        mock_session.url = 'https://checkout.stripe.com/c/pay/cs_test_exact_total_001'
        mock_stripe_create.return_value = mock_session

        order = Order.objects.create(
            user=self.user,
            customer_name='Олександр Коваленко',
            customer_phone='+380501234567',
            delivery_address='Київ, вул. Євгена Коновальця, 15',
            payment_method=PaymentMethod.ONLINE,
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            subtotal_amount=Decimal('320.00'),
            discount_amount=Decimal('0.00'),
            delivery_fee_amount=Decimal('0.00'),
            total_amount=Decimal('300.00'),
        )
        OrderItem.objects.create(
            order=order,
            dish=self.dish_pizza,
            dish_title=self.dish_pizza.title,
            price=Decimal('320.00'),
            quantity=1,
        )

        StripeService.create_checkout_session(order)
        _, stripe_kwargs = mock_stripe_create.call_args
        charged_cents = sum(
            li['price_data']['unit_amount'] * li['quantity']
            for li in stripe_kwargs['line_items']
        )
        self.assertEqual(charged_cents, 30000)

    @override_settings(
        STRIPE_SECRET_KEY='sk_test_slice6_mem_sync',
        STRIPE_WEBHOOK_SECRET='whsec_slice6_mem_sync',
    )
    @patch('support.realtime.publish_session_event')
    @patch('stripe.Webhook.construct_event')
    @patch('stripe.checkout.Session.create')
    def test_stripe_webhook_email_backfill_updates_guest_customer_memory(
        self,
        mock_stripe_create: MagicMock,
        mock_construct_event: MagicMock,
        _mock_publish_sse: MagicMock,
    ) -> None:
        mock_session = MagicMock()
        mock_session.id = 'cs_test_mem_backfill_1'
        mock_session.url = 'https://checkout.stripe.com/c/pay/cs_test_mem_backfill_1'
        mock_stripe_create.return_value = mock_session

        guest_tok = 'guest-mem-backfill-001'
        req = self._make_request(guest_token=guest_tok)
        CartService.add_dish(req, dish_id=self.dish_pizza.id, quantity=2)
        chat_session = ChatSession.objects.create(guest_token=guest_tok)

        with self.captureOnCommitCallbacks(execute=True):
            res = execute_agent_tool(
                'prepare_or_create_chat_order',
                {
                    'customer_name': 'Іван Ґонта',
                    'customer_phone': '+380509876543',
                    'delivery_address': 'Київ, вул. Євгена Коновальця, 15',
                    'payment_method': 'ONLINE',
                },
                request=req,
                session=chat_session,
            )
        order = Order.objects.get(order_number=res['order_number'])
        mock_construct_event.return_value = {
            'id': 'evt_mem_backfill_1',
            'type': 'checkout.session.completed',
            'data': {
                'object': {
                    'id': 'cs_test_mem_backfill_1',
                    'payment_status': 'paid',
                    'amount_total': int(order.total_amount * 100),
                    'currency': 'uah',
                    'client_reference_id': order.order_number,
                    'payment_intent': 'pi_mem_backfill_1',
                    'customer_details': {'email': 'backfilled@example.com'},
                    'metadata': {'order_number': order.order_number, 'order_id': str(order.pk)},
                }
            },
        }
        client = Client()
        with self.captureOnCommitCallbacks(execute=True):
            resp = client.post(
                reverse('orders:stripe_webhook'),
                data=json.dumps({'id': 'evt_mem_backfill_1'}),
                content_type='application/json',
                HTTP_STRIPE_SIGNATURE='t=123,v1=valid',
            )
        self.assertEqual(resp.status_code, 200)
        memory = CustomerMemory.objects.get(guest_token=guest_tok)
        self.assertEqual(memory.preferred_email, 'backfilled@example.com')

    def test_response_verifier_accepts_view_cart_percent_discount_amount(self) -> None:
        from support.agent.verifier import ResponseVerifier, TurnFactLedger

        ledger = TurnFactLedger()
        ledger.record_promotion(
            title='Знижка 10% на все меню',
            promo_type=PromoType.PERCENT,
            discount_value=Decimal('10.00'),
        )
        ledger.record_tool_result(
            'view_cart',
            {},
            {
                'items': [{'dish_id': self.dish_pizza.id, 'title': self.dish_pizza.title, 'unit_price': 365.0}],
                'subtotal_amount': 730.0,
                'discount_amount': 73.0,
                'applied_promotion_title': 'Знижка 10% на все меню',
                'delivery_fee_amount': 65.0,
                'total_amount': 657.0,
                'estimated_order_total': 722.0,
                'free_delivery_remaining': 0.0,
            },
        )
        reply = (
            f'У кошику {self.dish_pizza.title} (2 шт.) на 730.00 грн, '
            'знижка 73.00 грн — разом 657.00 грн.'
        )
        res = ResponseVerifier.verify(reply, ledger)
        self.assertTrue(res.passed, msg=f'Unexpected violations: {res.violations}')

    def test_cod_without_email_and_paid_online_retry_messages_are_accurate(self) -> None:
        guest_tok = 'guest-no-email-cod-001'
        req = self._make_request(guest_token=guest_tok)
        CartService.add_dish(req, dish_id=self.dish_pizza.id, quantity=1)
        chat_session = ChatSession.objects.create(guest_token=guest_tok)

        with self.captureOnCommitCallbacks(execute=True):
            cod_res = execute_agent_tool(
                'prepare_or_create_chat_order',
                {
                    'customer_name': 'Гість Без Пошти',
                    'customer_phone': '+380501112233',
                    'delivery_address': 'Київ, вул. Франка, 1',
                    'payment_method': 'CASH',
                },
                request=req,
                session=chat_session,
            )
        self.assertEqual(cod_res['status'], 'created')
        self.assertEqual(len(mail.outbox), 0)
        self.assertNotIn('надіслано на вашу пошту', cod_res['message'])

        paid_session = ChatSession.objects.create(user=self.user)
        paid_order = Order.objects.create(
            user=self.user,
            customer_name='Олександр Коваленко',
            customer_phone='+380501234567',
            customer_email=self.user.email,
            delivery_address='Київ, вул. Євгена Коновальця, 15',
            payment_method=PaymentMethod.ONLINE,
            status=OrderStatus.PAID,
            payment_status=PaymentStatus.PAID,
            subtotal_amount=Decimal('320.00'),
            total_amount=Decimal('320.00'),
            source_chat_session=paid_session,
        )
        paid_req = self._make_request(user=self.user)
        retry_res = execute_agent_tool(
            'prepare_or_create_chat_order',
            {'payment_method': 'ONLINE'},
            request=paid_req,
            session=paid_session,
        )
        self.assertEqual(retry_res['status'], 'created')
        self.assertEqual(retry_res['order_number'], paid_order.order_number)
        self.assertIn('вже оплачено', retry_res['message'])
        self.assertNotIn('Оплатити', retry_res['message'])

    def test_chat_widget_polling_fallback_and_no_cart_cta_on_payment_card(self) -> None:
        from pathlib import Path

        from django.conf import settings as dj_settings

        css = (Path(dj_settings.BASE_DIR) / 'static' / 'css' / 'tailwind.css').read_text(
            encoding='utf-8'
        )
        self.assertIn(r'.text-emerald-950', css)
        self.assertIn(r'.hover\:bg-emerald-50', css)

        node_bin = shutil.which('node')
        self.assertIsNotNone(node_bin)
        req = self.factory.get('/menu/')
        req.user = AnonymousUser()
        rendered = render_to_string(
            'support/chat_widget.html',
            {'cart_items_count': 2, 'csp_nonce': 'slice6-poll-nonce'},
            request=req,
        )
        xdata_match = re.search(
            r'id="ai-chat-widget"\s+x-data="(\{[\s\S]*?\n {2}\})"',
            rendered,
        )
        self.assertIsNotNone(xdata_match)
        xdata_expr = xdata_match.group(1)

        harness = f"""
        const vm = require('vm');
        const streamPayload = [
          'data: ' + JSON.stringify({{ token: 'Замовлення #DB-9M3K-2P4X створено.' }}),
          'data: ' + JSON.stringify({{
            cart_mutation: true,
            cart_items_count: 0,
            total_amount: 0.0,
            action: 'create_order',
            dish_id: null,
          }}),
          'data: ' + JSON.stringify({{
            payment_card: {{
              kind: 'payment_card',
              order_number: 'DB-9M3K-2P4X',
              payment_method: 'ONLINE',
              total_amount: '640.00',
              currency: 'грн',
              payment_url: 'https://checkout.stripe.com/c/pay/cs_poll_test',
              tracking_url: '/orders/tracking/DB-9M3K-2P4X/?t=tok',
              subtitle: 'Картка, Apple Pay, Google Pay',
            }}
          }}),
          'data: ' + JSON.stringify({{ done: true }}),
        ].join('\\n') + '\\n';
        const encoded = new TextEncoder().encode(streamPayload);
        let readOnce = false;
        let pollCalls = 0;
        const pollUrls = [];
        const fetchImpl = async (url) => {{
          if (url.includes('/support/chat/stream/')) {{
            return {{
              ok: true,
              status: 200,
              headers: {{ get: (k) => (k === 'X-Chat-Session-UUID' ? 'sess-poll-1' : null) }},
              body: {{
                getReader: () => ({{
                  read: async () => {{
                    if (!readOnce) {{
                      readOnce = true;
                      return {{ done: false, value: encoded }};
                    }}
                    return {{ done: true, value: undefined }};
                  }},
                  cancel: async () => {{}},
                }}),
              }},
            }};
          }}
          if (url.includes('after_id=')) {{
            pollCalls += 1;
            pollUrls.push(url);
            if (pollCalls === 1) {{
              return {{
                ok: true,
                status: 200,
                json: async () => ({{
                  session_uuid: 'sess-poll-1',
                  status: 'ACTIVE',
                  is_escalated: false,
                  operator_connected: false,
                  is_working_hours: true,
                  working_hours_label: '10:00–22:00',
                  last_message_id: 102,
                  messages: [],
                }}),
              }};
            }}
            return {{
              ok: true,
              status: 200,
              json: async () => ({{
                session_uuid: 'sess-poll-1',
                status: 'ACTIVE',
                is_escalated: false,
                operator_connected: false,
                is_working_hours: true,
                working_hours_label: '10:00–22:00',
                last_message_id: 501,
                messages: [
                  {{
                    id: 501,
                    role: 'system',
                    sender: 'system',
                    content: 'Оплачено · замовлення #DB-9M3K-2P4X передано на кухню',
                    structured_payload: {{
                      kind: 'order_paid',
                      order_number: 'DB-9M3K-2P4X',
                      tracking_url: '/orders/tracking/DB-9M3K-2P4X/?t=tok',
                      receipt_url: '/orders/receipt/DB-9M3K-2P4X/?t=tok',
                      receipt_emailed: true,
                    }},
                    created_at: '19:45',
                  }},
                ],
              }}),
            }};
          }}
          return {{
            ok: true,
            status: 200,
            json: async () => ({{
              session_uuid: null,
              status: 'ACTIVE',
              is_escalated: false,
              operator_connected: false,
              is_working_hours: true,
              working_hours_label: '10:00–22:00',
              last_message_id: 0,
              messages: [],
            }}),
          }};
        }};
        let nextTimerId = 0;
        const activeTimers = new Map();
        const setTimeoutStub = (fn, delay) => {{
          const id = ++nextTimerId;
          activeTimers.set(id, {{ fn, delay }});
          return id;
        }};
        const clearTimeoutStub = (id) => {{
          activeTimers.delete(id);
        }};
        const doc = {{
          hidden: false,
          cookie: 'csrftoken=tok',
          querySelector: () => null,
          getElementById: () => null,
          addEventListener: () => {{}},
          removeEventListener: () => {{}},
        }};
        const sandbox = {{
          document: doc,
          window: {{ htmx: null }},
          fetch: fetchImpl,
          AbortController,
          TextDecoder,
          encodeURIComponent,
          decodeURIComponent,
          JSON, Math, Array, Boolean, String, Number, Date,
          setTimeout: setTimeoutStub,
          clearTimeout: clearTimeoutStub,
        }};
        const w = vm.runInNewContext('(' + {json.dumps(xdata_expr)} + ')', sandbox);
        w.$nextTick = (cb) => cb();
        w.$refs = {{
          msgContainer: {{ scrollTop: 0, scrollHeight: 400, clientHeight: 400 }},
          chatInput: {{ style: {{ height: '' }}, scrollHeight: 44 }},
        }};
        let lastPollPromise = null;
        const origPollHistory = w.pollHistory.bind(w);
        w.pollHistory = function(...args) {{
          lastPollPromise = origPollHistory.apply(this, args);
          return lastPollPromise;
        }};
        const runScheduledPollTick = async () => {{
          const timerId = w.pollTimer;
          const entry = activeTimers.get(timerId);
          if (!entry) return false;
          activeTimers.delete(timerId);
          entry.fn();
          if (lastPollPromise) {{
            await lastPollPromise;
          }}
          return true;
        }};
        (async () => {{
          await w.init();
          w.open = true;
          const pollBeforeCard = w.shouldPoll();
          w.input = 'Оформи замовлення';
          await w.sendMessage();
          const paymentMsg = w.messages.find(m => w.isPaymentCardMessage(m));
          const pollWithPendingCard = w.shouldPoll();
          const cartUpdatedOnCard = Boolean(paymentMsg && paymentMsg.cartUpdated);
          const pollScheduledAfterSend = Boolean(w.pollTimer && activeTimers.has(w.pollTimer));

          const ranTick1 = await runScheduledPollTick();
          const pollAfterTick1 = w.shouldPoll();
          const pollScheduledAfterTick1 = Boolean(w.pollTimer && activeTimers.has(w.pollTimer));
          const paidPresentAfterTick1 = Boolean(w.messages.find(m => w.isOrderPaidMessage(m)));

          const ranTick2 = await runScheduledPollTick();
          const paidMsg = w.messages.find(m => w.isOrderPaidMessage(m)) || null;
          const pollAfterPaid = w.shouldPoll();
          const pollTimerAfterPaid = w.pollTimer;
          const activeTimersAfterPaid = activeTimers.size;

          w.isEscalated = true;
          w.startPolling(false);
          const timerWhileEscalated = Boolean(w.pollTimer && activeTimers.has(w.pollTimer));
          w.applySessionState({{ status: 'ACTIVE', is_escalated: false }}, false);
          const timerAfterDeescalateNoCard = w.pollTimer;
          const activeTimersAfterDeescalate = activeTimers.size;

          process.stdout.write(JSON.stringify({{
            pollBeforeCard,
            pollWithPendingCard,
            cartUpdatedOnCard,
            cartItemsCountAfterOrder: w.cartItemsCount,
            pollScheduledAfterSend,
            ranTick1,
            pollAfterTick1,
            pollScheduledAfterTick1,
            paidPresentAfterTick1,
            ranTick2,
            pollCalls,
            pollUrls,
            paidContent: paidMsg ? paidMsg.content : '',
            paidOrderNumber: paidMsg && paidMsg.structured_payload ? paidMsg.structured_payload.order_number : '',
            pollAfterPaid,
            pollTimerAfterPaid,
            activeTimersAfterPaid,
            timerWhileEscalated,
            timerAfterDeescalateNoCard,
            activeTimersAfterDeescalate,
          }}));
        }})();
        """
        proc = subprocess.run(  # noqa: S603
            [str(node_bin), '-'],
            input=harness,
            capture_output=True,
            text=True,
            encoding='utf-8',
            check=True,
        )
        out = json.loads(proc.stdout)
        self.assertFalse(out['pollBeforeCard'])
        self.assertTrue(out['pollWithPendingCard'])
        self.assertFalse(out['cartUpdatedOnCard'])
        self.assertEqual(out['cartItemsCountAfterOrder'], 0)
        self.assertTrue(out['pollScheduledAfterSend'])
        self.assertTrue(out['ranTick1'])
        self.assertTrue(out['pollAfterTick1'])
        self.assertTrue(out['pollScheduledAfterTick1'])
        self.assertFalse(out['paidPresentAfterTick1'])
        self.assertTrue(out['ranTick2'])
        self.assertEqual(out['pollCalls'], 2)
        self.assertIn('after_id=102', out['pollUrls'][1])
        self.assertEqual(
            out['paidContent'],
            'Оплачено · замовлення #DB-9M3K-2P4X передано на кухню',
        )
        self.assertEqual(out['paidOrderNumber'], 'DB-9M3K-2P4X')
        self.assertFalse(out['pollAfterPaid'])
        self.assertIsNone(out['pollTimerAfterPaid'])
        self.assertEqual(out['activeTimersAfterPaid'], 0)
        self.assertTrue(out['timerWhileEscalated'])
        self.assertIsNone(out['timerAfterDeescalateNoCard'])
        self.assertEqual(out['activeTimersAfterDeescalate'], 0)

    def test_chat_widget_sse_degradation_connecting_recovery_and_reopen_resilience(self) -> None:
        node_bin = shutil.which('node')
        self.assertIsNotNone(node_bin)
        req = self.factory.get('/menu/')
        req.user = AnonymousUser()
        rendered = render_to_string(
            'support/chat_widget.html',
            {'cart_items_count': 2, 'csp_nonce': 'slice6-sse-degrade-nonce'},
            request=req,
        )
        xdata_match = re.search(
            r'id="ai-chat-widget"\s+x-data="(\{[\s\S]*?\n {2}\})"',
            rendered,
        )
        self.assertIsNotNone(xdata_match)
        xdata_expr = xdata_match.group(1)

        harness = f"""
        const vm = require('vm');
        let streamCalls = 0;
        let pollCalls = 0;
        let failHistoryOnce = false;
        const fetchImpl = async (url) => {{
          if (url.includes('/support/chat/stream/')) {{
            streamCalls += 1;
            const payload = streamCalls === 1
              ? [
                  'data: ' + JSON.stringify({{ token: 'Вітаю, чим допомогти?' }}),
                  'data: ' + JSON.stringify({{ done: true }}),
                ].join('\\n') + '\\n'
              : [
                  'data: ' + JSON.stringify({{ token: 'Замовлення #DB-7K4M-9P2X створено.' }}),
                  'data: ' + JSON.stringify({{
                    cart_mutation: true,
                    cart_items_count: 0,
                    action: 'create_order',
                  }}),
                  'data: ' + JSON.stringify({{
                    payment_card: {{
                      kind: 'payment_card',
                      order_number: 'DB-7K4M-9P2X',
                      payment_method: 'ONLINE',
                      total_amount: '480.00',
                      currency: 'грн',
                      payment_url: 'https://checkout.stripe.com/c/pay/cs_sse_test',
                      tracking_url: '/orders/tracking/DB-7K4M-9P2X/?t=tok',
                      subtitle: 'Картка, Apple Pay, Google Pay',
                    }},
                  }}),
                  'data: ' + JSON.stringify({{ done: true }}),
                ].join('\\n') + '\\n';
            const encoded = new TextEncoder().encode(payload);
            let sent = false;
            return {{
              ok: true,
              status: 200,
              headers: {{ get: (k) => (k === 'X-Chat-Session-UUID' ? 'sess-sse-1' : null) }},
              body: {{
                getReader: () => ({{
                  read: async () => {{
                    if (!sent) {{
                      sent = true;
                      return {{ done: false, value: encoded }};
                    }}
                    return {{ done: true, value: undefined }};
                  }},
                  cancel: async () => {{}},
                }}),
              }},
            }};
          }}
          if (url.includes('after_id=')) {{
            pollCalls += 1;
            if (pollCalls === 1) {{
              return {{
                ok: true,
                status: 200,
                json: async () => ({{
                  session_uuid: 'sess-sse-1',
                  status: 'ACTIVE',
                  is_escalated: false,
                  operator_connected: false,
                  is_working_hours: true,
                  working_hours_label: '10:00–22:00',
                  last_message_id: 202,
                  messages: [
                    {{
                      id: 201,
                      role: 'user',
                      sender: 'user',
                      content: 'Оформи замовлення',
                      created_at: '19:40',
                    }},
                    {{
                      id: 202,
                      role: 'assistant',
                      sender: 'ai',
                      content: 'Замовлення #DB-7K4M-9P2X створено.',
                      structured_payload: {{
                        kind: 'payment_card',
                        order_number: 'DB-7K4M-9P2X',
                        payment_method: 'ONLINE',
                        total_amount: '480.00',
                        currency: 'грн',
                        payment_url: 'https://checkout.stripe.com/c/pay/cs_sse_test',
                        tracking_url: '/orders/tracking/DB-7K4M-9P2X/?t=tok',
                        subtitle: 'Картка, Apple Pay, Google Pay',
                      }},
                      created_at: '19:40',
                    }},
                  ],
                }}),
              }};
            }}
            return {{
              ok: true,
              status: 200,
              json: async () => ({{
                session_uuid: 'sess-sse-1',
                status: 'ACTIVE',
                is_escalated: false,
                operator_connected: false,
                is_working_hours: true,
                working_hours_label: '10:00–22:00',
                last_message_id: 203,
                messages: [
                  {{
                    id: 203,
                    role: 'system',
                    sender: 'system',
                    content: 'Оплачено · замовлення #DB-7K4M-9P2X передано на кухню',
                    structured_payload: {{
                      kind: 'order_paid',
                      order_number: 'DB-7K4M-9P2X',
                      tracking_url: '/orders/tracking/DB-7K4M-9P2X/?t=tok',
                      receipt_url: '/orders/receipt/DB-7K4M-9P2X/?t=tok',
                      receipt_emailed: true,
                    }},
                    created_at: '19:42',
                  }},
                ],
              }}),
            }};
          }}
          if (failHistoryOnce) {{
            failHistoryOnce = false;
            return {{ ok: false, status: 502 }};
          }}
          return {{
            ok: true,
            status: 200,
            json: async () => ({{
              session_uuid: null,
              status: 'ACTIVE',
              is_escalated: false,
              operator_connected: false,
              is_working_hours: true,
              working_hours_label: '10:00–22:00',
              last_message_id: 0,
              messages: [],
            }}),
          }};
        }};
        const createdES = [];
        class FakeEventSource {{
          constructor(url) {{
            this.url = url;
            this.readyState = 0;
            this.listeners = {{}};
            this.onopen = null;
            this.onerror = null;
            createdES.push(this);
          }}
          addEventListener(type, fn) {{
            this.listeners[type] = fn;
          }}
          close() {{
            this.readyState = 2;
          }}
        }}
        FakeEventSource.CLOSED = 2;
        let nextTimerId = 0;
        const activeTimers = new Map();
        const setTimeoutStub = (fn, delay) => {{
          const id = ++nextTimerId;
          activeTimers.set(id, {{ fn, delay }});
          return id;
        }};
        const clearTimeoutStub = (id) => {{
          activeTimers.delete(id);
        }};
        const doc = {{
          hidden: false,
          cookie: 'csrftoken=tok',
          querySelector: () => null,
          getElementById: () => null,
          addEventListener: () => {{}},
          removeEventListener: () => {{}},
        }};
        const sandbox = {{
          document: doc,
          window: {{ htmx: null, EventSource: FakeEventSource }},
          EventSource: FakeEventSource,
          fetch: fetchImpl,
          AbortController,
          TextDecoder,
          encodeURIComponent,
          decodeURIComponent,
          JSON, Math, Array, Boolean, String, Number, Date,
          setTimeout: setTimeoutStub,
          clearTimeout: clearTimeoutStub,
        }};
        const w = vm.runInNewContext('(' + {json.dumps(xdata_expr)} + ')', sandbox);
        w.$nextTick = (cb) => cb();
        w.$refs = {{
          msgContainer: {{ scrollTop: 0, scrollHeight: 400, clientHeight: 400 }},
          chatInput: {{ style: {{ height: '' }}, scrollHeight: 44 }},
        }};
        let lastPollPromise = null;
        const origPollHistory = w.pollHistory.bind(w);
        w.pollHistory = function(...args) {{
          lastPollPromise = origPollHistory.apply(this, args);
          return lastPollPromise;
        }};
        const runScheduledPollTick = async () => {{
          const timerId = w.pollTimer;
          const entry = activeTimers.get(timerId);
          if (!entry) return false;
          activeTimers.delete(timerId);
          entry.fn();
          if (lastPollPromise) {{
            await lastPollPromise;
          }}
          return true;
        }};
        (async () => {{
          await w.init();
          w.open = true;
          w.input = 'Привіт';
          await w.sendMessage();
          const es0 = createdES[0];
          es0.readyState = 0;
          es0.onerror();
          const pollBeforeCard = w.pollTimer;

          w.input = 'Оформи замовлення';
          await w.sendMessage();
          const pollTimerWhileEsConnecting = w.pollTimer;
          w.startPolling(false);
          const pollTimerUnchangedOnRepeatStart = w.pollTimer === pollTimerWhileEsConnecting;

          es0.onopen();
          const pollTimerAfterEsOpen = w.pollTimer;

          es0.readyState = 2;
          es0.onerror();
          const pollTimerAfterEsClosed = w.pollTimer;

          const ranTick1 = await runScheduledPollTick();
          const paymentCardCountAfterTick1 = w.messages.filter(m => w.isPaymentCardMessage(m)).length;
          const pollStillActiveAfterTick1 = Boolean(w.pollTimer && activeTimers.has(w.pollTimer));

          w.sseClosedErrors = 4;
          w.closeChat();
          failHistoryOnce = true;
          w.openChat();
          await new Promise(resolve => setImmediate(resolve));
          const sseErrorsResetOnReopen = w.sseClosedErrors;
          const esReconnectedAfterFailedHistory = Boolean(w.eventSource);

          const esAfterReopen = w.eventSource;
          esAfterReopen.readyState = 2;
          esAfterReopen.onerror();
          const pollTimerAfterReopenEsClosed = w.pollTimer;

          const ranTick2 = await runScheduledPollTick();
          const paidMsg = w.messages.find(m => w.isOrderPaidMessage(m)) || null;
          const pollTimerAfterPaid = w.pollTimer;
          const shouldPollAfterPaid = w.shouldPoll();

          process.stdout.write(JSON.stringify({{
            pollBeforeCard,
            pollTimerWhileEsConnecting,
            pollTimerUnchangedOnRepeatStart,
            pollTimerAfterEsOpen,
            pollTimerAfterEsClosed,
            ranTick1,
            paymentCardCountAfterTick1,
            pollStillActiveAfterTick1,
            sseErrorsResetOnReopen,
            esReconnectedAfterFailedHistory,
            pollTimerAfterReopenEsClosed,
            ranTick2,
            paidOrderNumber: paidMsg && paidMsg.structured_payload ? paidMsg.structured_payload.order_number : '',
            pollTimerAfterPaid,
            shouldPollAfterPaid,
          }}));
        }})();
        """
        proc = subprocess.run(  # noqa: S603
            [str(node_bin), '-'],
            input=harness,
            capture_output=True,
            text=True,
            encoding='utf-8',
            check=True,
        )
        out = json.loads(proc.stdout)
        self.assertIsNone(out['pollBeforeCard'])
        self.assertIsNotNone(out['pollTimerWhileEsConnecting'])
        self.assertTrue(out['pollTimerUnchangedOnRepeatStart'])
        self.assertIsNone(out['pollTimerAfterEsOpen'])
        self.assertIsNotNone(out['pollTimerAfterEsClosed'])
        self.assertTrue(out['ranTick1'])
        self.assertEqual(out['paymentCardCountAfterTick1'], 1)
        self.assertTrue(out['pollStillActiveAfterTick1'])
        self.assertEqual(out['sseErrorsResetOnReopen'], 0)
        self.assertTrue(out['esReconnectedAfterFailedHistory'])
        self.assertIsNotNone(out['pollTimerAfterReopenEsClosed'])
        self.assertTrue(out['ranTick2'])
        self.assertEqual(out['paidOrderNumber'], 'DB-7K4M-9P2X')
        self.assertIsNone(out['pollTimerAfterPaid'])
        self.assertFalse(out['shouldPollAfterPaid'])

    def test_chat_widget_xdata_html_attribute_integrity(self):
        from html.parser import HTMLParser

        from django.template.loader import render_to_string

        node_bin = shutil.which('node')
        if node_bin is None:
            self.skipTest('Node.js is not installed')

        rendered = render_to_string(
            'support/chat_widget.html',
            {'csp_nonce': 'test-nonce', 'cart_items_count': 0},
        )
        extracted: list[str] = []

        class _WidgetParser(HTMLParser):
            def handle_starttag(self, tag, attrs):
                attr_map = dict(attrs)
                if attr_map.get('id') == 'ai-chat-widget' and 'x-data' in attr_map:
                    extracted.append(attr_map['x-data'])

        _WidgetParser().feed(rendered)
        self.assertEqual(len(extracted), 1)
        xdata_expr = extracted[0]
        self.assertTrue(xdata_expr.strip().endswith('}'))

        harness = f"""
        const vm = require('vm');
        const sandbox = {{
          document: {{
            hidden: false,
            cookie: '',
            querySelector: () => null,
            getElementById: () => null,
            addEventListener: () => {{}},
            removeEventListener: () => {{}},
          }},
          window: {{}},
          JSON, Math, Array, Boolean, String, Number, Date,
        }};
        const w = vm.runInNewContext('(' + {json.dumps(xdata_expr)} + ')', sandbox);
        process.stdout.write(JSON.stringify({{
          validExternal: w.isSafeExternalUrl('https://checkout.stripe.com/c/pay/cs_123'),
          rejectsQuoteExternal: w.isSafeExternalUrl('https://checkout.stripe.com/c/pay/"xss'),
          validRelative: w.isSafeRelativeOrderUrl('/orders/tracking/DB-7K4M-9P2X/?t=abc'),
          rejectsQuoteRelative: w.isSafeRelativeOrderUrl('/orders/tracking/DB-7K4M-9P2X/"xss'),
        }}));
        """
        proc = subprocess.run(  # noqa: S603
            [str(node_bin), '-'],
            input=harness,
            capture_output=True,
            text=True,
            encoding='utf-8',
            check=True,
        )
        out = json.loads(proc.stdout)
        self.assertTrue(out['validExternal'])
        self.assertFalse(out['rejectsQuoteExternal'])
        self.assertTrue(out['validRelative'])
        self.assertFalse(out['rejectsQuoteRelative'])
