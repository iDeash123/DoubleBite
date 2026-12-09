import hashlib
import hmac
import io
import json
import time
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from accounts.models import Role, User
from django.contrib.admin.sites import AdminSite
from django.core import mail
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, RequestFactory, TransactionTestCase, override_settings
from django.urls import reverse
from menu.models import Category, Dish, Promotion, PromoType, UpsellGroup
from orders.admin import OrderAdmin
from orders.models import Order, OrderStatus, PaymentStatus
from PIL import Image
from support.agent.gemini import GeminiCircuitBreaker
from support.models import (
    AITurnAuditLog,
    ChatAttachment,
    ChatMessage,
    ChatSession,
    ChatSessionStatus,
    MessageRole,
    StaffAuditDomain,
    StaffAuditLog,
    SupportTicket,
)


def _make_png_bytes(color: tuple[int, int, int]) -> bytes:
    buf = io.BytesIO()
    Image.new('RGB', (160, 120), color=color).save(buf, format='PNG')
    return buf.getvalue()


def _sign_stripe_payload(payload: bytes, secret: str) -> str:
    timestamp = str(int(time.time()))
    signed_payload = f'{timestamp}.'.encode() + payload
    sig = hmac.new(secret.encode('utf-8'), signed_payload, hashlib.sha256).hexdigest()
    return f't={timestamp},v1={sig}'


class _E2EToolCall:
    def __init__(
        self,
        *,
        index: int = 0,
        call_id: str,
        name: str,
        arguments: dict,
        thought_signature: str = 'e2e_sig_1',
    ) -> None:
        self.index = index
        self.id = call_id
        self.function = SimpleNamespace(
            name=name,
            arguments=json.dumps(arguments, ensure_ascii=False),
        )
        self.extra_content = {'google': {'thought_signature': thought_signature}}


class _E2EChunk:
    def __init__(
        self,
        *,
        content: str | None = None,
        reasoning: str | None = None,
        tool_calls: list | None = None,
        usage: dict | None = None,
    ) -> None:
        self.data = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(
                        content=content,
                        reasoning=reasoning,
                        reasoning_content=None,
                        extra_content=None,
                        tool_calls=tool_calls,
                    )
                )
            ],
            usage=usage,
        )


class _E2EAsyncStream:
    def __init__(self, chunks: list[_E2EChunk]) -> None:
        self._chunks = list(chunks)

    def __aiter__(self):
        return self._iterate()

    async def _iterate(self):
        for chunk in self._chunks:
            yield chunk

    async def close(self) -> None:
        return None


def _parse_sse_events(raw_body: str) -> list[dict]:
    parsed: list[dict] = []
    for line in raw_body.splitlines():
        cleaned = line.strip()
        if cleaned.startswith('data:'):
            payload = cleaned[5:].strip()
            if payload:
                parsed.append(json.loads(payload))
    return parsed


@override_settings(
    GEMINI_API_KEY='e2e-fake-gemini-key',
    GEMINI_INCLUDE_THOUGHTS=True,
    STRIPE_SECRET_KEY='sk_test_e2e_concierge',
    STRIPE_WEBHOOK_SECRET='whsec_e2e_concierge_secret',
    STRIPE_ORDER_SUCCESS_STATUS='PREPARING',
    TELEGRAM_BOT_ENABLED=True,
    TELEGRAM_BOT_TOKEN='123456:e2e-bot-token',
    TELEGRAM_SUPPORT_CHAT_ID='-100999888777',
)
class GeminiConciergeFullJourneyE2ETests(TransactionTestCase):
    def setUp(self) -> None:
        cache.clear()
        GeminiCircuitBreaker.reset()
        mail.outbox.clear()
        self.factory = RequestFactory()
        self.customer = User.objects.create_user(
            email='e2e_guest@example.com',
            password='Password123!',
            first_name='Тарас',
            last_name='Шевченко',
            phone='+380671234567',
            role=Role.CUSTOMER,
        )
        self.operator = User.objects.create_user(
            email='e2e_operator@example.com',
            password='Password123!',
            first_name='Ірина',
            last_name='Оператор',
            role=Role.RESTAURANT_ADMIN,
            is_staff=True,
        )
        self.cat_sets = Category.objects.create(
            name='Сети',
            slug='sets',
            display_order=1,
            is_active=True,
        )
        self.cat_drinks = Category.objects.create(
            name='Напої',
            slug='drinks',
            display_order=2,
            is_active=True,
        )
        self.main_dish = Dish.objects.create(
            category=self.cat_sets,
            title='Філадельфія Сет',
            slug='philadelphia-set',
            price=Decimal('620.00'),
            weight_grams=820,
            calories=1150,
            proteins_grams=54,
            fats_grams=38,
            carbs_grams=145,
            ingredients='лосось, вершковий сир, рис, норі, авокадо',
            allergen_codes=['fish', 'lactose'],
            is_available=True,
            upsell_group=UpsellGroup.MAIN,
        )
        self.drink_dish = Dish.objects.create(
            category=self.cat_drinks,
            title='Лимонад Манго-Маракуя',
            slug='lemonade-mango',
            price=Decimal('95.00'),
            weight_grams=400,
            calories=120,
            ingredients='вода, пюре манго, маракуя, мʼята',
            is_available=True,
            upsell_group=UpsellGroup.DRINK,
        )
        self.promo = Promotion.objects.create(
            title='Знижка 10% на замовлення від 500 грн',
            slug='e2e-10-percent',
            promo_type=PromoType.PERCENT,
            discount_value=Decimal('10.00'),
            min_order_amount=Decimal('500.00'),
            is_active=True,
        )

    def tearDown(self) -> None:
        GeminiCircuitBreaker.reset()
        cache.clear()

    @patch('support.telegram.httpx.post')
    @patch('orders.services.stripe.checkout.Session.create')
    @patch('support.agent.client.GeminiClient')
    def test_full_end_to_end_concierge_vision_checkout_receipt_complaint_telegram_and_logs(
        self,
        mock_gemini_cls,
        mock_stripe_create,
        mock_tg_post,
    ) -> None:
        mock_client = AsyncMock()
        mock_gemini_cls.return_value.__aenter__.return_value = mock_client

        mock_stripe_create.return_value = SimpleNamespace(
            id='cs_test_e2e_100',
            url='https://checkout.stripe.com/c/pay/cs_test_e2e_100',
        )

        def _fake_tg_post(url, **kwargs):
            resp = MagicMock()
            resp.status_code = 200
            if url.endswith('/createForumTopic'):
                resp.json.return_value = {'ok': True, 'result': {'message_thread_id': 5050}}
            elif url.endswith('/sendMessage'):
                resp.json.return_value = {'ok': True, 'result': {'message_id': 6060}}
            elif url.endswith('/pinChatMessage'):
                resp.json.return_value = {'ok': True, 'result': True}
            elif url.endswith('/sendPhoto'):
                resp.json.return_value = {'ok': True, 'result': {'message_id': 7070}}
            else:
                resp.json.return_value = {'ok': True, 'result': {}}
            return resp

        mock_tg_post.side_effect = _fake_tg_post

        customer_client = Client()
        customer_client.force_login(self.customer)

        turn_stage = {'step': 'vision_1'}

        async def fake_stream_async(**kwargs):
            stage = turn_stage['step']
            if stage == 'vision_1':
                att = await ChatAttachment.objects.order_by('-id').afirst()
                turn_stage['step'] = 'vision_2'
                return _E2EAsyncStream([
                    _E2EChunk(
                        reasoning='E2E_THOUGHT_VISION: клієнт надіслав скріншот Філадельфія Сет і хоче замовити.',
                        tool_calls=[
                            _E2EToolCall(
                                call_id='call_e2e_vision',
                                name='recognize_dish_from_attachment',
                                arguments={
                                    'attachment_id': att.id,
                                    'detected_dish_name': 'Філадельфія Сет',
                                    'confidence': 0.95,
                                    'user_wants_to_order': True,
                                },
                            )
                        ],
                        usage={
                            'prompt_tokens': 400,
                            'completion_tokens': 30,
                            'total_tokens': 430,
                            'prompt_tokens_details': {'cached_tokens': 250},
                        },
                    )
                ])
            if stage == 'vision_2':
                return _E2EAsyncStream([
                    _E2EChunk(
                        content=(
                            'Додав **Філадельфія Сет** (620.00 грн) до кошика. '
                            'Додати до замовлення **Лимонад Манго-Маракуя** (95.00 грн)?'
                        ),
                        usage={
                            'prompt_tokens': 450,
                            'completion_tokens': 40,
                            'total_tokens': 490,
                            'prompt_tokens_details': {'cached_tokens': 250},
                        },
                    )
                ])
            if stage == 'checkout_1':
                turn_stage['step'] = 'checkout_2'
                return _E2EAsyncStream([
                    _E2EChunk(
                        reasoning='E2E_THOUGHT_CHECKOUT: оформлюю замовлення з онлайн-оплатою Stripe.',
                        tool_calls=[
                            _E2EToolCall(
                                call_id='call_e2e_checkout',
                                name='prepare_or_create_chat_order',
                                arguments={
                                    'customer_name': 'Тарас Шевченко',
                                    'customer_phone': '+380671234567',
                                    'customer_email': 'e2e_guest@example.com',
                                    'delivery_address': 'вул. Володимирська, 42, кв. 10',
                                    'payment_method': 'ONLINE',
                                },
                            )
                        ],
                    )
                ])
            if stage == 'checkout_2':
                created_order = await Order.objects.filter(user=self.customer).order_by('-id').afirst()
                return _E2EAsyncStream([
                    _E2EChunk(
                        content=(
                            f'Замовлення #{created_order.order_number} на суму '
                            f'{created_order.total_amount:.2f} грн оформлено. '
                            'Натисніть кнопку «Оплатити» нижче.'
                        ),
                    )
                ])
            if stage == 'complaint_1':
                turn_stage['step'] = 'complaint_2'
                return _E2EAsyncStream([
                    _E2EChunk(
                        reasoning='E2E_THOUGHT_COMPLAINT: підтягую останнє замовлення і викликаю оператора.',
                        tool_calls=[
                            _E2EToolCall(
                                call_id='call_e2e_complaint',
                                name='submit_complaint_or_escalate',
                                arguments={
                                    'reason': 'COMPLAINT',
                                    'details': 'Роли приїхали пошкоджені',
                                },
                            )
                        ],
                    )
                ])
            delivered_order = await Order.objects.filter(user=self.customer).order_by('-id').afirst()
            return _E2EAsyncStream([
                _E2EChunk(
                    content=(
                        f'Знайшов замовлення #{delivered_order.order_number} та передав усі дані оператору. '
                        'Надішліть, будь ласка, фото страви прямо в цей чат.'
                    ),
                )
            ])

        mock_client.chat.stream_async.side_effect = fake_stream_async

        screenshot = SimpleUploadedFile(
            'sushi_set.png',
            _make_png_bytes((230, 140, 80)),
            content_type='image/png',
        )
        vision_resp = customer_client.post(
            reverse('support:chat_stream'),
            data={'message': 'Хочу цей сет, додай!', 'attachments': screenshot},
        )
        self.assertEqual(vision_resp.status_code, 200)
        vision_raw = b''.join(vision_resp.streaming_content).decode('utf-8')
        self.assertNotIn('E2E_THOUGHT_VISION', vision_raw)
        vision_events = _parse_sse_events(vision_raw)
        self.assertTrue(any(e.get('cart_mutation') for e in vision_events))
        self.assertIn('Лимонад Манго-Маракуя', vision_raw)

        session = ChatSession.objects.get(user=self.customer, status=ChatSessionStatus.ACTIVE)
        self.assertTrue(session.upsell_offered_in_order_cycle)

        turn_stage['step'] = 'checkout_1'
        checkout_resp = customer_client.post(
            reverse('support:chat_stream'),
            data=json.dumps({'message': 'Оформи замовлення онлайн на вул. Володимирська, 42, кв. 10'}),
            content_type='application/json',
        )
        self.assertEqual(checkout_resp.status_code, 200)
        checkout_raw = b''.join(checkout_resp.streaming_content).decode('utf-8')
        self.assertNotIn('E2E_THOUGHT_CHECKOUT', checkout_raw)
        checkout_events = _parse_sse_events(checkout_raw)
        payment_ev = next((e for e in checkout_events if 'payment_card' in e), None)
        self.assertIsNotNone(payment_ev)

        order = Order.objects.filter(user=self.customer).order_by('-id').first()
        self.assertIsNotNone(order)
        self.assertRegex(order.order_number, r'^DB-[2-9A-HJ-KM-NP-Z]{4}-[2-9A-HJ-KM-NP-Z]{4}$')
        self.assertEqual(order.discount_amount, Decimal('62.00'))
        self.assertEqual(order.total_amount, Decimal('558.00'))
        self.assertEqual(payment_ev['payment_card']['order_number'], order.order_number)

        webhook_event = {
            'id': 'evt_e2e_paid_100',
            'type': 'checkout.session.completed',
            'data': {
                'object': {
                    'id': 'cs_test_e2e_100',
                    'payment_intent': 'pi_test_e2e_100',
                    'payment_status': 'paid',
                    'amount_total': 55800,
                    'currency': 'uah',
                    'metadata': {'order_id': str(order.id)},
                    'customer_details': {'email': 'e2e_guest@example.com'},
                }
            },
        }
        wh_body = json.dumps(webhook_event).encode('utf-8')
        wh_sig = _sign_stripe_payload(wh_body, 'whsec_e2e_concierge_secret')
        wh_resp = customer_client.post(
            reverse('orders:stripe_webhook'),
            data=wh_body,
            content_type='application/json',
            HTTP_STRIPE_SIGNATURE=wh_sig,
        )
        self.assertEqual(wh_resp.status_code, 200)

        order.refresh_from_db()
        self.assertEqual(order.payment_status, PaymentStatus.PAID)
        self.assertEqual(order.status, OrderStatus.PREPARING)
        self.assertTrue(order.receipt_number.startswith('CHK-'))
        self.assertIsNotNone(order.receipt_sent_at)

        receipt_emails = [
            m for m in mail.outbox if any(att[2] == 'application/pdf' for att in m.attachments)
        ]
        self.assertEqual(len(receipt_emails), 1)
        pdf_name, pdf_bytes, pdf_mime = receipt_emails[0].attachments[0]
        self.assertEqual(pdf_name, f'DoubleBite_Receipt_{order.order_number}.pdf')
        self.assertEqual(pdf_mime, 'application/pdf')
        self.assertTrue(pdf_bytes.startswith(b'%PDF-1.'))
        self.assertGreater(len(pdf_bytes), 1024)

        order_paid_msg = ChatMessage.objects.filter(
            session=session,
            role=MessageRole.SYSTEM,
            structured_payload__kind='order_paid',
        ).first()
        self.assertIsNotNone(order_paid_msg)

        order.transition_to(OrderStatus.ON_WAY)
        order_admin = OrderAdmin(Order, AdminSite())
        admin_req = self.factory.post('/admin/orders/order/')
        admin_req.user = self.operator
        admin_req._messages = MagicMock()
        order_admin.action_mark_delivered(admin_req, Order.objects.filter(pk=order.pk))
        order.refresh_from_db()
        self.assertEqual(order.status, OrderStatus.DELIVERED)
        self.assertIsNotNone(order.delivered_at)

        turn_stage['step'] = 'complaint_1'
        complaint_resp = customer_client.post(
            reverse('support:chat_stream'),
            data=json.dumps({'message': 'Роли приїхали пошкоджені!'}),
            content_type='application/json',
        )
        self.assertEqual(complaint_resp.status_code, 200)
        complaint_raw = b''.join(complaint_resp.streaming_content).decode('utf-8')
        self.assertNotIn('E2E_THOUGHT_COMPLAINT', complaint_raw)
        self.assertIn(order.order_number, complaint_raw)

        session.refresh_from_db()
        self.assertEqual(session.status, ChatSessionStatus.ESCALATED)
        ticket = SupportTicket.objects.get(session=session)
        self.assertEqual(ticket.order, order)
        self.assertEqual(ticket.telegram_thread_id, 5050)

        tg_send_msgs = [
            c for c in mock_tg_post.call_args_list if c.args[0].endswith('/sendMessage')
        ]
        self.assertTrue(
            any(
                order.order_number in c.kwargs['json'].get('text', '')
                and 'Доставлено:' in c.kwargs['json'].get('text', '')
                and 'Філадельфія Сет × 1' in c.kwargs['json'].get('text', '')
                and 'вул. Володимирська, 42, кв. 10' in c.kwargs['json'].get('text', '')
                for c in tg_send_msgs
            )
        )

        complaint_photo = SimpleUploadedFile(
            'damaged_rolls.png',
            _make_png_bytes((180, 60, 60)),
            content_type='image/png',
        )
        followup_resp = customer_client.post(
            reverse('support:chat_message'),
            data={
                'message': 'Додаю фото пошкодженої коробки',
                'attachments': complaint_photo,
            },
        )
        self.assertEqual(followup_resp.status_code, 201)

        tg_photo_calls = [
            c for c in mock_tg_post.call_args_list if c.args[0].endswith('/sendPhoto')
        ]
        self.assertTrue(
            any(
                c.kwargs['data']['message_thread_id'] == '5050'
                and 'Додаю фото пошкодженої коробки' in c.kwargs['data']['caption']
                for c in tg_photo_calls
            )
        )

        ai_logs = list(AITurnAuditLog.objects.filter(session=session).order_by('id'))
        self.assertEqual(len(ai_logs), 3)
        self.assertIn('E2E_THOUGHT_VISION', ai_logs[0].reasoning_trace)
        self.assertEqual(ai_logs[0].cached_tokens, 500)
        self.assertEqual(ai_logs[0].tools_invoked[0]['name'], 'recognize_dish_from_attachment')
        self.assertTrue(len(ai_logs[0].execution_trace) >= 3)
        self.assertEqual(ai_logs[1].tools_invoked[0]['name'], 'prepare_or_create_chat_order')
        self.assertEqual(ai_logs[2].tools_invoked[0]['name'], 'submit_complaint_or_escalate')
        session.refresh_from_db()
        self.assertTrue(session.complaint_details_requested)

        self.assertTrue(
            StaffAuditLog.objects.filter(
                domain=StaffAuditDomain.ORDER,
                action='ORDER_STATUS_CHANGED',
                actor=self.operator,
            ).exists()
        )

        operator_client = Client()
        operator_client.force_login(self.operator)
        claim_resp = operator_client.post(
            reverse('support:desk_claim', args=[session.session_uuid]),
            data=json.dumps({}),
            content_type='application/json',
        )
        self.assertEqual(claim_resp.status_code, 200)
        resolve_resp = operator_client.post(
            reverse('support:desk_resolve', args=[session.session_uuid]),
            data=json.dumps({}),
            content_type='application/json',
        )
        self.assertEqual(resolve_resp.status_code, 200)
        self.assertTrue(
            StaffAuditLog.objects.filter(
                domain=StaffAuditDomain.SUPPORT,
                action='TICKET_RESOLVED',
                actor=self.operator,
            ).exists()
        )

        logs_resp = operator_client.get(
            reverse('support:desk_logs') + f'?tab=ai&session={session.session_uuid}'
        )
        self.assertEqual(logs_resp.status_code, 200)
        self.assertContains(logs_resp, 'E2E_THOUGHT_COMPLAINT')

        forbidden_resp = customer_client.get(reverse('support:desk_logs'))
        self.assertEqual(forbidden_resp.status_code, 403)
