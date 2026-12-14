import threading
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext

from allauth.account.internal.flows.email_verification import (
    send_verification_email_to_address,
)
from allauth.account.models import EmailAddress
from allauth.account.signals import user_signed_up
from allauth.core.context import request_context
from config.emails import (
    resolve_site_domain,
    resolve_site_protocol,
    send_templated_email,
)
from config.transactions import schedule_on_commit
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import DisallowedHost
from django.db import transaction
from django.http import HttpRequest

from .forms import DeliveryAddressForm, UserRegistrationForm
from .models import DeliveryAddress, User

_UserModel = get_user_model()
_SQLITE_ADDRESS_LOCK = threading.RLock()


def _sqlite_address_guard(
    using: str | None = None,
) -> AbstractContextManager[object]:
    db_conn = transaction.get_connection(using=using)
    if db_conn.vendor == 'sqlite' and not db_conn.in_atomic_block:
        return _SQLITE_ADDRESS_LOCK
    return nullcontext()


def send_verification_email_with_context(
    request: HttpRequest,
    email_address: EmailAddress,
) -> None:
    with request_context(request):
        send_verification_email_to_address(
            request,
            email_address,
            signup=True,
        )


def send_password_changed_email(
    user: User | None,
    *,
    request: HttpRequest | None = None,
) -> None:
    if user is None or not getattr(user, 'email', None):
        return
    if request is not None:
        protocol = 'https' if request.is_secure() else 'http'
        try:
            domain = request.get_host()
        except DisallowedHost:
            domain = resolve_site_domain()
    else:
        protocol = resolve_site_protocol()
        domain = resolve_site_domain()

    context = {
        'user': user,
        'customer_name': user.get_full_name() or user.email,
        'protocol': protocol,
        'domain': domain,
    }
    schedule_on_commit(
        send_templated_email,
        subject='Double Bite: Ваш пароль було змінено',
        template_prefix='emails/password_changed_email',
        context=context,
        recipient_list=[user.email],
        fail_silently=True,
    )


class AccountRegistrationService:
    @classmethod
    def register_user(
        cls,
        request: HttpRequest,
        form: UserRegistrationForm,
    ) -> tuple[User, str]:
        verification_mode = str(
            getattr(
                settings,
                'ACCOUNT_EMAIL_VERIFICATION',
                'optional',
            )
        )
        with transaction.atomic():
            user = form.save()
            email_address, _ = EmailAddress.objects.update_or_create(
                user=user,
                email=user.email,
                defaults={'verified': False, 'primary': True},
            )
            user_signed_up.send(
                sender=user.__class__,
                request=request,
                user=user,
            )
            if verification_mode != 'none':
                schedule_on_commit(
                    send_verification_email_with_context,
                    request,
                    email_address,
                )
        return user, verification_mode


class DeliveryAddressService:
    @classmethod
    def save_with_default_invariant(
        cls,
        address: DeliveryAddress,
        *,
        save_fn: Callable[[], None],
        using: str | None = None,
    ) -> None:
        if not (address.is_default and address.user_id):
            save_fn()
            return
        with _sqlite_address_guard(using=using), transaction.atomic(using=using):
            _UserModel.objects.using(using).select_for_update().filter(
                pk=address.user_id
            ).exists()
            list(
                DeliveryAddress.objects.using(using)
                .select_for_update()
                .filter(user_id=address.user_id)
            )
            other_defaults = DeliveryAddress.objects.using(using).filter(
                user_id=address.user_id,
                is_default=True,
            )
            if address.pk is not None:
                other_defaults = other_defaults.exclude(pk=address.pk)
            other_defaults.update(is_default=False)
            save_fn()

    @classmethod
    def create_address(
        cls,
        user: User,
        form: DeliveryAddressForm,
    ) -> DeliveryAddress:
        address = form.save(commit=False)
        address.user = user
        address.save()
        return address

    @classmethod
    def update_address(cls, form: DeliveryAddressForm) -> DeliveryAddress:
        return form.save()

    @classmethod
    def set_default_address(
        cls,
        user: User,
        pk: int,
    ) -> DeliveryAddress | None:
        with _sqlite_address_guard(), transaction.atomic():
            _UserModel.objects.select_for_update().filter(pk=user.pk).exists()
            address = (
                DeliveryAddress.objects.select_for_update()
                .filter(pk=pk, user=user)
                .first()
            )
            if address is None:
                return None
            address.is_default = True
            address.save()
            return address

    @classmethod
    def delete_address(cls, user: User, pk: int) -> bool:
        with _sqlite_address_guard(), transaction.atomic():
            _UserModel.objects.select_for_update().filter(pk=user.pk).exists()
            address = (
                DeliveryAddress.objects.select_for_update()
                .filter(pk=pk, user=user)
                .first()
            )
            if address is None:
                return False
            was_default = address.is_default
            address.delete()
            if was_default:
                next_address = (
                    DeliveryAddress.objects.select_for_update()
                    .filter(user=user)
                    .order_by('-created_at', '-pk')
                    .first()
                )
                if next_address is not None:
                    next_address.is_default = True
                    next_address.save()
            return True
