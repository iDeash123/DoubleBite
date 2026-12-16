from typing import Any

from allauth.account import app_settings as account_app_settings
from allauth.account.adapter import DefaultAccountAdapter
from allauth.account.models import EmailAddress
from allauth.socialaccount.adapter import DefaultSocialAccountAdapter
from allauth.socialaccount.models import SocialLogin
from config.constants import DEFAULT_RESTAURANT_ADDRESS, DEFAULT_RESTAURANT_HOTLINE
from config.security import get_client_ip
from config.validators import normalize_email
from django.conf import settings
from django.contrib.auth import get_user_model
from django.http import HttpRequest
from django.utils.encoding import force_str


class DoubleBiteAccountAdapter(DefaultAccountAdapter):
    """Account adapter providing Double Bite email branding and subject formatting."""

    def get_client_ip(self, request: HttpRequest) -> str:
        ip = get_client_ip(request)
        if not ip:
            return super().get_client_ip(request)
        return ip

    def format_email_subject(self, subject: str) -> str:
        prefix = account_app_settings.EMAIL_SUBJECT_PREFIX
        if prefix is None:
            return force_str(subject)
        return f'{prefix}{force_str(subject)}'

    def send_mail(self, template_prefix: str, email: str, context: dict[str, Any]) -> None:
        enriched_context: dict[str, Any] = {
            'restaurant_address': (
                getattr(settings, 'RESTAURANT_ADDRESS', '')
                or DEFAULT_RESTAURANT_ADDRESS
            ),
            'restaurant_hotline': (
                getattr(settings, 'RESTAURANT_HOTLINE', '')
                or DEFAULT_RESTAURANT_HOTLINE
            ),
        }
        user = context.get('user')
        if user is not None and not context.get('customer_name'):
            full_name = user.get_full_name() if hasattr(user, 'get_full_name') else ''
            if full_name:
                enriched_context['customer_name'] = full_name
        enriched_context.update(context)
        super().send_mail(template_prefix, email, enriched_context)


class AccountSecuritySocialAdapter(DefaultSocialAccountAdapter):
    """Social account adapter enforcing no automatic account merging by email."""

    def can_authenticate_by_email(self, login: SocialLogin, email: str) -> bool:
        return False

    def is_auto_signup_allowed(
        self,
        request: HttpRequest,
        sociallogin: SocialLogin,
    ) -> bool:
        candidate_emails: set[str] = set()
        user_email = normalize_email(getattr(sociallogin.user, 'email', None))
        if user_email:
            candidate_emails.add(user_email)
        for address in getattr(sociallogin, 'email_addresses', []) or []:
            normalized = normalize_email(getattr(address, 'email', None))
            if normalized:
                candidate_emails.add(normalized)

        user_model = get_user_model()
        for email in candidate_emails:
            if (
                user_model.objects.filter(email__iexact=email).exists()
                or EmailAddress.objects.filter(email__iexact=email).exists()
            ):
                return False

        return super().is_auto_signup_allowed(request, sociallogin)

    def populate_user(
        self,
        request: HttpRequest,
        sociallogin: SocialLogin,
        data: dict[str, Any],
    ) -> Any:
        user = super().populate_user(request, sociallogin, data)
        if getattr(user, 'email', None):
            user.email = normalize_email(user.email)
        return user
