from typing import Any

from django.shortcuts import get_object_or_404

from .models import DeliveryAddress, User


def get_user_address_by_pk(user: User, pk: int) -> DeliveryAddress | None:
    return DeliveryAddress.objects.filter(pk=pk, user=user).first()


def get_user_address_or_404(user: User, pk: int) -> DeliveryAddress:
    return get_object_or_404(DeliveryAddress, pk=pk, user=user)


def get_user_profile_context(
    user: User,
    user_form: Any,
    address_form: Any,
    editing_address: DeliveryAddress | None = None,
) -> dict[str, Any]:
    from allauth.socialaccount.models import SocialAccount
    from orders.models import Order

    addresses = list(DeliveryAddress.objects.filter(user=user))
    orders = list(
        Order.objects.filter(user=user)
        .prefetch_related('items')
        .order_by('-created_at')[:5]
    )
    social_accounts = list(SocialAccount.objects.filter(user=user))
    return {
        'user_form': user_form,
        'address_form': address_form,
        'addresses': addresses,
        'orders': orders,
        'social_accounts': social_accounts,
        'editing_address': editing_address,
    }
