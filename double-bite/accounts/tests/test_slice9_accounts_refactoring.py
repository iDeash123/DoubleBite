from unittest.mock import patch

from allauth.socialaccount.models import SocialAccount
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import Client, RequestFactory, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from accounts.forms import DeliveryAddressForm, UserRegistrationForm
from accounts.models import DeliveryAddress, Role
from accounts.selectors import get_user_address_by_pk
from accounts.services import AccountRegistrationService, DeliveryAddressService

User = get_user_model()


class Slice9AccountsRefactoringTest(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(
            email='slice9_acc@example.com',
            password='StrongPassword123!',
            role=Role.CUSTOMER,
        )
        self.other_user = User.objects.create_user(
            email='slice9_other@example.com',
            password='StrongPassword123!',
            role=Role.CUSTOMER,
        )
        self.client = Client()
        self.client.force_login(self.user)

    def test_profile_view_queries_social_accounts_only_once(self) -> None:
        SocialAccount.objects.create(
            user=self.user,
            provider='google',
            uid='slice9-google-uid-1',
            extra_data={'email': self.user.email},
        )
        DeliveryAddress.objects.create(
            user=self.user,
            title='Дім',
            city='Київ',
            street='Хрещатик',
            building='10',
            is_default=True,
        )

        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(reverse('accounts:profile'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'google')
        social_queries = [
            q['sql']
            for q in ctx.captured_queries
            if 'socialaccount_socialaccount' in q['sql'].lower()
        ]
        self.assertEqual(len(social_queries), 1)

    def test_delivery_address_service_crud_and_default_promotion(self) -> None:
        form1 = DeliveryAddressForm(
            data={
                'title': 'Дім',
                'city': 'Київ',
                'street': 'Хрещатик',
                'building': '1',
                'apartment': '12',
                'floor': '4',
                'intercom': '12K',
                'is_default': True,
            }
        )
        self.assertTrue(form1.is_valid())
        addr1 = DeliveryAddressService.create_address(self.user, form1)
        self.assertTrue(addr1.is_default)
        self.assertEqual(
            addr1.format_full_address(),
            'Київ, Хрещатик 1, кв. 12, поверх 4, домофон 12K',
        )

        form2 = DeliveryAddressForm(
            data={
                'title': 'Офіс',
                'city': 'Київ',
                'street': 'Велика Васильківська',
                'building': '72',
                'is_default': False,
            }
        )
        self.assertTrue(form2.is_valid())
        addr2 = DeliveryAddressService.create_address(self.user, form2)
        self.assertFalse(addr2.is_default)

        self.assertIsNone(DeliveryAddressService.set_default_address(self.other_user, addr2.pk))
        promoted = DeliveryAddressService.set_default_address(self.user, addr2.pk)
        self.assertIsNotNone(promoted)
        addr1.refresh_from_db()
        addr2.refresh_from_db()
        self.assertFalse(addr1.is_default)
        self.assertTrue(addr2.is_default)

        self.assertFalse(DeliveryAddressService.delete_address(self.other_user, addr2.pk))
        self.assertTrue(DeliveryAddressService.delete_address(self.user, addr2.pk))
        addr1.refresh_from_db()
        self.assertTrue(addr1.is_default)
        self.assertIsNotNone(get_user_address_by_pk(self.user, addr1.pk))
        self.assertIsNone(get_user_address_by_pk(self.other_user, addr1.pk))

    def test_direct_model_save_preserves_single_default_invariant(self) -> None:
        addr1 = DeliveryAddress.objects.create(
            user=self.user,
            title='Перша',
            city='Київ',
            street='Сагайдачного',
            building='5',
            is_default=True,
        )
        addr2 = DeliveryAddress.objects.create(
            user=self.user,
            title='Друга',
            city='Київ',
            street='Ярославів Вал',
            building='12',
            is_default=True,
        )
        addr1.refresh_from_db()
        addr2.refresh_from_db()
        self.assertFalse(addr1.is_default)
        self.assertTrue(addr2.is_default)

    def test_account_registration_service_rolls_back_on_signal_error(self) -> None:
        factory = RequestFactory()
        request = factory.post(reverse('accounts:register'))
        form = UserRegistrationForm(
            data={
                'email': 'rollback_user@example.com',
                'first_name': 'Іван',
                'last_name': 'Петренко',
                'phone': '+380501234567',
                'password': 'VeryStrongPass123!',
                'password_confirm': 'VeryStrongPass123!',
            }
        )
        self.assertTrue(form.is_valid())

        with (
            patch('accounts.services.user_signed_up.send', side_effect=RuntimeError('signal fail')),
            self.assertRaises(RuntimeError),
        ):
            AccountRegistrationService.register_user(request, form)

        self.assertFalse(User.objects.filter(email='rollback_user@example.com').exists())
