import smtplib
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import stripe
from accounts.models import Role
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.db.models.query import QuerySet
from django.test import RequestFactory, TestCase
from django.test.utils import CaptureQueriesContext
from menu.models import Category, Dish, DishOption
from redis.exceptions import RedisError
from support.models import ChatSession

from orders.emails import send_stripe_receipt_email
from orders.models import (
    Cart,
    Order,
    OrderStatus,
    PaymentMethod,
    PaymentStatus,
)
from orders.selectors import find_order_by_code
from orders.services import CartService, OrderService, StripeService
from orders.services import stripe as services_stripe

User = get_user_model()


class _DictSession(dict):
    def __init__(self, session_key: str = 'slice9-sess', guest_token: str = ''):
        super().__init__()
        self.session_key = session_key
        self.modified = False
        if guest_token:
            self['guest_token'] = guest_token

    def create(self) -> None:
        pass

    def save(self) -> None:
        self.modified = False


class Slice9OrdersHardeningTest(TestCase):
    def setUp(self) -> None:
        self.factory = RequestFactory()
        self.user = User.objects.create_user(
            email='slice9orders@example.com',
            password='StrongPassword123!',
            role=Role.CUSTOMER,
        )
        self.category = Category.objects.create(
            name='Піца Слайс 9',
            slug='pizza-slice9',
            display_order=1,
            is_active=True,
        )
        self.dishes: list[Dish] = []
        self.options: list[DishOption] = []
        for idx in range(6):
            dish = Dish.objects.create(
                category=self.category,
                title=f'Піца Тест {idx + 1}',
                slug=f'pizza-test-s9-{idx + 1}',
                price=Decimal('250.00'),
                weight_grams=450,
                is_available=True,
            )
            opt = DishOption.objects.create(
                dish=dish,
                name=f'Додатковий сир {idx + 1}',
                price_delta=Decimal('35.00'),
            )
            self.dishes.append(dish)
            self.options.append(opt)

    def _make_request(
        self,
        *,
        user: Any = None,
        guest_token: str = '',
        session_key: str = 'slice9-sess',
    ) -> Any:
        request = self.factory.post('/')
        request.user = user if user is not None else AnonymousUser()
        request.session = _DictSession(session_key=session_key, guest_token=guest_token)
        if guest_token:
            request.COOKIES['guest_token'] = guest_token
        return request

    def test_p0_1_create_order_from_chat_uses_select_for_update_of_self(self) -> None:
        captured_nullable_joins: list[tuple[str, tuple[str, ...]]] = []
        orig_select_for_update = QuerySet.select_for_update
        orig_select_related = QuerySet.select_related

        def _check_qs(qs: QuerySet) -> None:
            if (
                qs.model is Order
                and qs.query.select_for_update
                and isinstance(qs.query.select_related, dict)
                and 'applied_promotion' in qs.query.select_related
            ):
                captured_nullable_joins.append(
                    (qs.model.__name__, tuple(qs.query.select_for_update_of))
                )

        def _wrapped_sfu(self_qs: QuerySet, *args: Any, **kwargs: Any) -> QuerySet:
            res = orig_select_for_update(self_qs, *args, **kwargs)
            _check_qs(res)
            return res

        def _wrapped_sr(self_qs: QuerySet, *args: Any, **kwargs: Any) -> QuerySet:
            res = orig_select_related(self_qs, *args, **kwargs)
            _check_qs(res)
            return res

        req = self._make_request(user=self.user)
        chat_session = ChatSession.objects.create(user=self.user)
        CartService.add_dish(req, dish_id=self.dishes[0].id, quantity=2)

        with (
            patch.object(QuerySet, 'select_for_update', _wrapped_sfu),
            patch.object(QuerySet, 'select_related', _wrapped_sr),
        ):
            first = OrderService.create_order_from_chat(
                req,
                session=chat_session,
                customer_name='Олег',
                customer_phone='+380501234567',
                delivery_address='вул. Хрещатик, 1',
                payment_method=PaymentMethod.CASH,
                customer_email='oleg@example.com',
                chat_idempotency_key='idem-p01-explicit',
            )
            self.assertTrue(first.created)

            second = OrderService.create_order_from_chat(
                req,
                session=chat_session,
                customer_name='Олег',
                customer_phone='+380501234567',
                delivery_address='вул. Хрещатик, 1',
                payment_method=PaymentMethod.CASH,
                customer_email='oleg@example.com',
                chat_idempotency_key='idem-p01-explicit',
            )
            self.assertFalse(second.created)
            self.assertEqual(second.order.pk, first.order.pk)

            third = OrderService.create_order_from_chat(
                req,
                session=chat_session,
                customer_name='Олег',
                customer_phone='+380501234567',
                delivery_address='вул. Хрещатик, 1',
                payment_method=PaymentMethod.CASH,
                customer_email='oleg@example.com',
            )
            self.assertFalse(third.created)
            self.assertEqual(third.order.pk, first.order.pk)

        self.assertGreaterEqual(len(captured_nullable_joins), 3)
        for model_name, of_targets in captured_nullable_joins:
            self.assertEqual(model_name, 'Order')
            self.assertEqual(of_targets, ('self',))

    def test_p0_1_integrity_error_race_path_uses_select_for_update_of_self(self) -> None:
        captured: list[tuple[str, ...]] = []
        orig_select_related = QuerySet.select_related

        def _wrapped_sr(self_qs: QuerySet, *args: Any, **kwargs: Any) -> QuerySet:
            res = orig_select_related(self_qs, *args, **kwargs)
            if (
                res.model is Order
                and res.query.select_for_update
                and isinstance(res.query.select_related, dict)
                and 'applied_promotion' in res.query.select_related
            ):
                captured.append(tuple(res.query.select_for_update_of))
            return res

        req = self._make_request(user=self.user)
        chat_session = ChatSession.objects.create(user=self.user)
        CartService.add_dish(req, dish_id=self.dishes[0].id, quantity=2)

        with (
            patch.object(QuerySet, 'select_related', _wrapped_sr),
            patch.object(Order.objects, 'create', side_effect=IntegrityError('simulated race')),
            self.assertRaises(IntegrityError),
        ):
            OrderService.create_order_from_chat(
                req,
                session=chat_session,
                customer_name='Олег',
                customer_phone='+380501234567',
                delivery_address='вул. Хрещатик, 1',
                payment_method=PaymentMethod.CASH,
                customer_email='oleg@example.com',
            )

        self.assertGreaterEqual(len(captured), 2)
        for of_targets in captured:
            self.assertEqual(of_targets, ('self',))

    def test_p0_2_cart_mutations_lock_atomically_and_rollback_preserves_upsell_flag(self) -> None:
        req = self._make_request(user=self.user)
        chat_session = ChatSession.objects.create(
            user=self.user,
            upsell_offered_in_order_cycle=True,
        )
        item = CartService.add_dish(req, dish_id=self.dishes[0].id, quantity=2)

        with patch('support.memory.reset_upsell_cycle_for_request', side_effect=RuntimeError('boom')):
            with self.assertRaises(RuntimeError):
                CartService.remove_item(req, item.id)

        chat_session.refresh_from_db()
        self.assertTrue(chat_session.upsell_offered_in_order_cycle)
        cart = CartService.get_cart(req)
        self.assertIsNotNone(cart)
        self.assertEqual(cart.items.count(), 1)

        with patch('support.memory.reset_upsell_cycle_for_request', side_effect=RuntimeError('boom')):
            with self.assertRaises(RuntimeError):
                CartService.update_item_quantity(req, item.id, 0)

        chat_session.refresh_from_db()
        self.assertTrue(chat_session.upsell_offered_in_order_cycle)
        self.assertEqual(Cart.objects.get(pk=cart.pk).items.count(), 1)

        with patch('support.memory.reset_upsell_cycle_for_request', side_effect=RuntimeError('boom')):
            with self.assertRaises(RuntimeError):
                CartService.clear_cart(req)

        chat_session.refresh_from_db()
        self.assertTrue(chat_session.upsell_offered_in_order_cycle)
        self.assertEqual(Cart.objects.get(pk=cart.pk).items.count(), 1)

        CartService.remove_item(req, item.id)
        chat_session.refresh_from_db()
        self.assertFalse(chat_session.upsell_offered_in_order_cycle)

    def test_p0_2_upsell_reset_db_error_uses_savepoint_and_does_not_poison_transaction(self) -> None:
        req = self._make_request(user=self.user)
        chat_session = ChatSession.objects.create(
            user=self.user,
            upsell_offered_in_order_cycle=True,
        )
        item = CartService.add_dish(req, dish_id=self.dishes[0].id, quantity=1)

        with patch.object(
            QuerySet,
            'update',
            side_effect=DatabaseError('simulated lock timeout'),
        ):
            removed = CartService.remove_item(req, item.id)

        self.assertTrue(removed)
        self.assertFalse(connection.needs_rollback)
        cart = CartService.get_cart(req)
        self.assertIsNotNone(cart)
        self.assertEqual(cart.items.count(), 0)
        chat_session.refresh_from_db()
        self.assertTrue(chat_session.upsell_offered_in_order_cycle)

        item2 = CartService.add_dish(req, dish_id=self.dishes[1].id, quantity=1)
        self.assertIsNotNone(item2)
        with transaction.atomic():
            with patch.object(
                QuerySet,
                'update',
                side_effect=DatabaseError('simulated lock timeout'),
            ):
                CartService.clear_cart(req)
            self.assertFalse(connection.needs_rollback)
            self.assertEqual(Cart.objects.get(pk=cart.pk).items.count(), 0)

    def test_p0_3_merge_guest_cart_avoids_n_plus_1_selects(self) -> None:
        def _measure_merge_selects(num_items: int, suffix: str) -> int:
            user = User.objects.create_user(
                email=f'merge_{suffix}@example.com',
                password='StrongPassword123!',
                role=Role.CUSTOMER,
            )
            guest_token = f'guest-merge-{suffix}'
            guest_req = self._make_request(guest_token=guest_token, session_key=f'g-{suffix}')
            for idx in range(num_items):
                CartService.add_dish(
                    guest_req,
                    dish_id=self.dishes[idx].id,
                    quantity=1,
                    option_id=self.options[idx].id,
                )

            user_req = self._make_request(user=user, session_key=f'u-{suffix}')
            CartService.add_dish(
                user_req,
                dish_id=self.dishes[0].id,
                quantity=1,
                option_id=self.options[0].id,
            )

            merge_req = self._make_request(
                user=user,
                guest_token=guest_token,
                session_key=f'm-{suffix}',
            )
            merge_req.session['guest_cart_id'] = CartService.get_cart(guest_req).id

            with CaptureQueriesContext(connection) as ctx:
                CartService.merge_guest_cart(merge_req, user)

            select_queries = [
                q['sql']
                for q in ctx.captured_queries
                if q['sql'].lstrip().upper().startswith('SELECT')
            ]
            return len(select_queries)

        selects_for_2 = _measure_merge_selects(2, 'two')
        selects_for_6 = _measure_merge_selects(6, 'six')
        self.assertEqual(selects_for_2, selects_for_6)

    def test_p0_3_merge_guest_cart_constant_dish_option_and_cart_item_queries(self) -> None:
        user = User.objects.create_user(
            email='merge_bound@example.com',
            password='StrongPassword123!',
            role=Role.CUSTOMER,
        )
        guest_token = 'guest-merge-bound'
        guest_req = self._make_request(guest_token=guest_token, session_key='g-bound')
        for idx in range(6):
            CartService.add_dish(
                guest_req,
                dish_id=self.dishes[idx].id,
                quantity=1,
                option_id=self.options[idx].id,
            )
        guest_cart_id = CartService.get_cart(guest_req).id

        user_req = self._make_request(user=user, session_key='u-bound')
        CartService.add_dish(
            user_req,
            dish_id=self.dishes[0].id,
            quantity=1,
            option_id=self.options[0].id,
        )

        merge_req = self._make_request(
            user=user,
            guest_token=guest_token,
            session_key='m-bound',
        )
        merge_req.session['guest_cart_id'] = guest_cart_id

        with CaptureQueriesContext(connection) as ctx:
            CartService.merge_guest_cart(merge_req, user)

        option_selects = [
            q['sql']
            for q in ctx.captured_queries
            if 'menu_dishoption' in q['sql'].lower()
        ]
        cart_item_selects = [
            q['sql']
            for q in ctx.captured_queries
            if 'orders_cartitem' in q['sql'].lower()
            and q['sql'].lstrip().upper().startswith('SELECT')
        ]
        self.assertEqual(len(option_selects), 1)
        self.assertLessEqual(len(cart_item_selects), 2)

        merged_cart = Cart.objects.get(user=user)
        self.assertEqual(merged_cart.items.count(), 6)
        merged_first = merged_cart.items.get(dish=self.dishes[0])
        self.assertEqual(merged_first.quantity, 2)

    def test_p0_6_chat_checkout_survives_redis_cache_failure(self) -> None:
        req = self._make_request(user=self.user)
        chat_session = ChatSession.objects.create(user=self.user)
        CartService.add_dish(req, dish_id=self.dishes[0].id, quantity=2)

        fake_stripe_session = {'id': 'cs_test_p06', 'url': 'https://checkout.stripe.test/p06'}
        with (
            patch(
                'orders.services.StripeService.create_checkout_session',
                return_value=fake_stripe_session,
            ),
            patch(
                'django.core.cache.cache.set',
                side_effect=RedisError('redis write down'),
            ),
            patch(
                'django.core.cache.cache.get',
                side_effect=RedisError('redis read down'),
            ),
        ):
            res = OrderService.create_order_from_chat(
                req,
                session=chat_session,
                customer_name='Олена',
                customer_phone='+380501234567',
                delivery_address='вул. Хрещатик, 10',
                payment_method=PaymentMethod.ONLINE,
                customer_email='olena@example.com',
                chat_idempotency_key='idem-p06-redis-down',
            )
            self.assertTrue(res.created)
            self.assertEqual(res.payment_url, 'https://checkout.stripe.test/p06')
            self.assertEqual(res.order.status, OrderStatus.PENDING)
            self.assertEqual(res.order.payment_status, PaymentStatus.PENDING)

            cart = CartService.get_cart(req)
            self.assertTrue(cart is None or cart.items.count() == 0)

            res_repeat = OrderService.create_order_from_chat(
                req,
                session=chat_session,
                customer_name='Олена',
                customer_phone='+380501234567',
                delivery_address='вул. Хрещатик, 10',
                payment_method=PaymentMethod.ONLINE,
                customer_email='olena@example.com',
                chat_idempotency_key='idem-p06-redis-down',
            )
            self.assertFalse(res_repeat.created)
            self.assertEqual(res_repeat.order.pk, res.order.pk)
            self.assertEqual(res_repeat.payment_url, 'https://checkout.stripe.test/p06')

    def test_p0_5_unified_find_order_by_code_and_numeric_pk_flag(self) -> None:
        order = Order.objects.create(
            user=self.user,
            customer_name='Тест',
            customer_phone='+380501234567',
            delivery_address='вул. Хрещатик, 5',
            payment_method=PaymentMethod.CASH,
            subtotal_amount=Decimal('300.00'),
            total_amount=Decimal('300.00'),
        )
        compact_code = order.order_number.replace('-', '').lower()
        self.assertEqual(find_order_by_code(order.order_number), order)
        self.assertEqual(find_order_by_code(f'#{compact_code}'), order)
        self.assertIsNone(find_order_by_code(str(order.pk), allow_numeric_pk=False))
        self.assertEqual(find_order_by_code(str(order.pk), allow_numeric_pk=True), order)

        for non_ascii_digits in ('²', '③', '١٢'):
            self.assertIsNone(find_order_by_code(non_ascii_digits, allow_numeric_pk=True))
            req = self._make_request(user=self.user)
            from support.services import check_order_status_for_request

            res = check_order_status_for_request(req, non_ascii_digits)
            self.assertIn('error', res)

    def test_p1_1_order_items_bulk_created_and_locate_order_prefetches_user(self) -> None:
        req = self._make_request(user=self.user)
        for idx in range(4):
            CartService.add_dish(req, dish_id=self.dishes[idx].id, quantity=1)

        with CaptureQueriesContext(connection) as ctx:
            order = OrderService.create_order_from_cart(
                req,
                customer_name='Олег',
                customer_phone='+380501234567',
                delivery_address='вул. Хрещатик, 2',
                payment_method=PaymentMethod.CASH,
                customer_email='oleg@example.com',
            )
        item_inserts = [
            q['sql']
            for q in ctx.captured_queries
            if 'insert into "orders_orderitem"' in q['sql'].lower()
        ]
        self.assertEqual(len(item_inserts), 1)
        self.assertEqual(order.items.count(), 4)

        order.stripe_session_id = 'cs_locate_user_s9'
        order.save(update_fields=['stripe_session_id'])
        with CaptureQueriesContext(connection) as ctx_locate:
            located = StripeService._locate_order_for_update(session_id='cs_locate_user_s9')
            self.assertIsNotNone(located)
            self.assertEqual(located.user.email, self.user.email)
        self.assertEqual(len(ctx_locate.captured_queries), 1)

    def test_transition_delegate_webhook_idempotency_and_email_slot_release(self) -> None:
        self.assertIs(services_stripe, stripe)
        order = Order.objects.create(
            user=self.user,
            customer_name='Олег',
            customer_phone='+380501234567',
            customer_email='oleg@example.com',
            delivery_address='вул. Хрещатик, 3',
            payment_method=PaymentMethod.CASH,
            status=OrderStatus.PENDING,
            subtotal_amount=Decimal('250.00'),
            total_amount=Decimal('250.00'),
        )
        order.transition_to(OrderStatus.PREPARING)
        self.assertEqual(order.status, OrderStatus.PREPARING)

        event = {'id': 'evt_s9_dup_check', 'type': 'unknown.event', 'data': {'object': {}}}
        self.assertTrue(StripeService.process_webhook_event(event))
        self.assertFalse(StripeService.process_webhook_event(event))

        with patch(
            'orders.emails.send_templated_email',
            side_effect=smtplib.SMTPException('smtp down'),
        ):
            sent = send_stripe_receipt_email(order)
        self.assertEqual(sent, 0)
        order.refresh_from_db()
        self.assertIsNone(order.receipt_sent_at)
