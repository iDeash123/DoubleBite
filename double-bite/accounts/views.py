import logging
import smtplib
from typing import Any

from config.logging_filters import mask_email
from config.security import (
    consume_rate_limit,
    get_client_ip,
    get_safe_next_url,
    rate_limit_429_response,
    reset_rate_limit,
)
from config.validators import normalize_email
from django.contrib import messages
from django.contrib.auth import login, logout
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.views import (
    PasswordResetCompleteView,
    PasswordResetConfirmView,
    PasswordResetDoneView,
    PasswordResetView,
)
from django.db import IntegrityError
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse, reverse_lazy
from django.views import View

from .forms import (
    CustomPasswordResetForm,
    CustomSetPasswordForm,
    DeliveryAddressForm,
    UserLoginForm,
    UserProfileForm,
    UserRegistrationForm,
)
from .models import DeliveryAddress
from .selectors import (
    get_user_address_by_pk,
    get_user_address_or_404,
    get_user_profile_context,
)
from .services import (
    AccountRegistrationService,
    DeliveryAddressService,
    send_password_changed_email,
    send_verification_email_with_context,
)

logger = logging.getLogger('accounts')
_send_verification_email_with_context = send_verification_email_with_context


def _render_profile_error(
    request: HttpRequest,
    message: str,
    *,
    status: int = 400,
    user_form: UserProfileForm | None = None,
    address_form: DeliveryAddressForm | None = None,
    editing_address: DeliveryAddress | None = None,
    edit_address_form: DeliveryAddressForm | None = None,
) -> HttpResponse:
    messages.error(request, message)
    context = get_user_profile_context(
        request.user,
        user_form or UserProfileForm(instance=request.user),
        address_form or DeliveryAddressForm(),
        editing_address=editing_address,
    )
    if edit_address_form is not None:
        context['edit_address_form'] = edit_address_form
    return render(request, 'accounts/profile.html', context, status=status)


def _parse_address_pk(raw_pk: str | None) -> int | None:
    if not raw_pk:
        return None
    try:
        pk = int(raw_pk)
    except (TypeError, ValueError):
        return None
    return pk if pk > 0 else None


def _handle_address_edit_post(
    request: HttpRequest,
    address: DeliveryAddress,
) -> HttpResponse:
    edit_form = DeliveryAddressForm(request.POST, instance=address)
    if edit_form.is_valid():
        DeliveryAddressService.update_address(edit_form)
        messages.success(request, 'Адресу успішно оновлено.')
        return redirect('accounts:profile')
    return _render_profile_error(
        request,
        'Перевірте коректність даних адреси.',
        status=200,
        editing_address=address,
        edit_address_form=edit_form,
    )


class RegisterView(View):
    def get(self, request: HttpRequest) -> HttpResponse:
        if request.user.is_authenticated:
            return redirect('accounts:profile')
        safe_next = get_safe_next_url(request, request.GET.get('next'), fallback='')
        return render(
            request,
            'accounts/register.html',
            {'form': UserRegistrationForm(), 'next': safe_next},
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        if request.user.is_authenticated:
            return redirect('accounts:profile')
        raw_next = request.POST.get('next') or request.GET.get('next')
        safe_next = get_safe_next_url(request, raw_next, fallback='')
        ip = get_client_ip(request)
        limited, retry_after = consume_rate_limit(
            'register_ip',
            ip,
            limit=10,
            period=60,
        )
        if limited:
            logger.warning('Auth register rate limited: ip=%s', ip)
            msg = 'Забагато спроб реєстрації. Будь ласка, зачекайте хвилину.'
            messages.error(request, msg)
            initial_data = {
                'email': request.POST.get('email', ''),
                'first_name': request.POST.get('first_name', ''),
                'last_name': request.POST.get('last_name', ''),
                'phone': request.POST.get('phone', ''),
            }
            return rate_limit_429_response(
                request,
                retry_after,
                msg,
                template_name='accounts/register.html',
                context={
                    'form': UserRegistrationForm(initial=initial_data),
                    'next': safe_next,
                },
            )

        form = UserRegistrationForm(request.POST)
        if not form.is_valid():
            return render(
                request,
                'accounts/register.html',
                {'form': form, 'next': safe_next},
            )

        try:
            created_user, verification_mode = AccountRegistrationService.register_user(request, form)
        except IntegrityError:
            form.add_error('email', 'Користувач з таким email вже існує.')
            return render(
                request,
                'accounts/register.html',
                {'form': form, 'next': safe_next},
                status=400,
            )

        logger.info('Auth register succeeded: user_id=%s ip=%s', created_user.pk, ip)

        if verification_mode == 'mandatory':
            messages.info(
                request,
                'Реєстрація успішна! На вашу пошту надіслано лист '
                'для підтвердження email.',
            )
            return redirect('account_email_verification_sent')

        messages.success(
            request,
            'Реєстрація успішна! Ласкаво просимо до Double Bite.',
        )
        return redirect(safe_next or reverse('accounts:profile'))


class LoginView(View):
    def get(self, request: HttpRequest) -> HttpResponse:
        if request.user.is_authenticated:
            return redirect('accounts:profile')
        safe_next = get_safe_next_url(request, request.GET.get('next'), fallback='')
        return render(
            request,
            'accounts/login.html',
            {'form': UserLoginForm(), 'next': safe_next},
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        if request.user.is_authenticated:
            return redirect('accounts:profile')
        raw_next = request.POST.get('next') or request.GET.get('next')
        safe_next = get_safe_next_url(request, raw_next, fallback='')
        ip = get_client_ip(request)
        normalized_email = normalize_email(request.POST.get('email'))

        ip_limited, ip_retry_after = consume_rate_limit(
            'login_ip',
            ip,
            limit=5,
            period=60,
        )
        email_limited, email_retry_after = (
            consume_rate_limit('login_email', normalized_email, limit=5, period=60)
            if normalized_email
            else (False, 0)
        )

        if ip_limited or email_limited:
            retry_after = max(ip_retry_after, email_retry_after)
            logger.warning(
                'Auth login rate limited: ip=%s email=%s',
                ip,
                mask_email(normalized_email),
            )
            msg = 'Забагато невдалих спроб входу. Будь ласка, зачекайте хвилину.'
            messages.error(request, msg)
            return rate_limit_429_response(
                request,
                retry_after,
                msg,
                template_name='accounts/login.html',
                context={
                    'form': UserLoginForm(
                        initial={'email': request.POST.get('email', '')}
                    ),
                    'next': safe_next,
                },
            )

        form = UserLoginForm(request.POST)
        if form.is_valid():
            user = form.get_user()
            if user:
                reset_rate_limit('login_ip', ip)
                if normalized_email:
                    reset_rate_limit('login_email', normalized_email)
                login(
                    request,
                    user,
                    backend='django.contrib.auth.backends.ModelBackend',
                )
                logger.info('Auth login succeeded: user_id=%s ip=%s', user.pk, ip)
                messages.success(request, 'Ви успішно увійшли в систему.')
                return redirect(safe_next or reverse('accounts:profile'))

        logger.warning(
            'Auth login failed: ip=%s email=%s',
            ip,
            mask_email(normalized_email),
        )
        return render(
            request,
            'accounts/login.html',
            {'form': form, 'next': safe_next},
        )


class LogoutView(View):
    def post(self, request: HttpRequest) -> HttpResponse:
        user_id = getattr(request.user, 'pk', None) if request.user.is_authenticated else None
        logout(request)
        logger.info('Auth logout: user_id=%s ip=%s', user_id, get_client_ip(request))
        messages.info(request, 'Ви вийшли з облікового запису.')
        return redirect('home')


class ProfileView(LoginRequiredMixin, View):
    login_url = reverse_lazy('accounts:login')

    def get(self, request: HttpRequest) -> HttpResponse:
        edit_pk = _parse_address_pk(request.GET.get('edit'))
        editing_address = (
            get_user_address_by_pk(request.user, edit_pk)
            if edit_pk is not None
            else None
        )
        context = get_user_profile_context(
            request.user,
            UserProfileForm(instance=request.user),
            DeliveryAddressForm(),
            editing_address=editing_address,
        )
        return render(request, 'accounts/profile.html', context)

    def post(self, request: HttpRequest) -> HttpResponse:
        action = request.POST.get('action')
        if action == 'update_profile':
            user_form = UserProfileForm(request.POST, instance=request.user)
            if user_form.is_valid():
                user_form.save()
                messages.success(request, 'Профіль успішно оновлено.')
                return redirect('accounts:profile')
            return render(
                request,
                'accounts/profile.html',
                get_user_profile_context(request.user, user_form, DeliveryAddressForm()),
            )

        if action == 'add_address':
            address_form = DeliveryAddressForm(request.POST)
            if address_form.is_valid():
                DeliveryAddressService.create_address(request.user, address_form)
                messages.success(request, 'Адресу успішно додано.')
                return redirect('accounts:profile')
            return render(
                request,
                'accounts/profile.html',
                get_user_profile_context(
                    request.user,
                    UserProfileForm(instance=request.user),
                    address_form,
                ),
            )

        if action in {'edit_address', 'address_edit'}:
            pk = _parse_address_pk(
                request.POST.get('address_id') or request.POST.get('pk')
            )
            if pk is None:
                return _render_profile_error(
                    request,
                    'Некоректний ідентифікатор адреси.',
                )
            address = get_user_address_or_404(request.user, pk)
            return _handle_address_edit_post(request, address)

        if action in {'set_default_address', 'address_set_default'}:
            pk = _parse_address_pk(
                request.POST.get('address_id') or request.POST.get('pk')
            )
            if pk is None:
                return _render_profile_error(
                    request,
                    'Некоректний ідентифікатор адреси.',
                )
            updated = DeliveryAddressService.set_default_address(request.user, pk)
            if updated is None:
                raise Http404('Адресу доставки не знайдено.')
            messages.success(request, 'Основну адресу оновлено.')
            return redirect('accounts:profile')

        return _render_profile_error(request, 'Невідома дія.')


class AddressEditView(LoginRequiredMixin, View):
    login_url = reverse_lazy('accounts:login')

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        address = get_user_address_or_404(request.user, pk)
        context = get_user_profile_context(
            request.user,
            UserProfileForm(instance=request.user),
            DeliveryAddressForm(),
            editing_address=address,
        )
        return render(request, 'accounts/profile.html', context)

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        address = get_user_address_or_404(request.user, pk)
        action = request.POST.get('action')
        if action and action not in {'edit_address', 'address_edit'}:
            return _render_profile_error(request, 'Невідома дія.')
        return _handle_address_edit_post(request, address)


class AddressSetDefaultView(LoginRequiredMixin, View):
    login_url = reverse_lazy('accounts:login')

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        get_user_address_or_404(request.user, pk)
        action = request.POST.get('action')
        if action and action not in {
            'set_default_address',
            'address_set_default',
        }:
            return _render_profile_error(request, 'Невідома дія.')

        updated = DeliveryAddressService.set_default_address(request.user, pk)
        if updated is None:
            raise Http404('Адресу доставки не знайдено.')
        messages.success(request, 'Основну адресу оновлено.')
        return redirect('accounts:profile')


class AddressDeleteView(LoginRequiredMixin, View):
    login_url = reverse_lazy('accounts:login')

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        deleted = DeliveryAddressService.delete_address(request.user, pk)
        if not deleted:
            raise Http404('Адресу доставки не знайдено.')
        messages.success(request, 'Адресу видалено.')
        return redirect('accounts:profile')


class CustomPasswordResetView(PasswordResetView):
    template_name = 'accounts/password_reset.html'
    email_template_name = 'emails/password_reset_email.txt'
    html_email_template_name = 'emails/password_reset_email.html'
    subject_template_name = 'emails/password_reset_subject.txt'
    success_url = reverse_lazy('accounts:password_reset_done')
    form_class = CustomPasswordResetForm

    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        ip = get_client_ip(request)
        normalized_email = normalize_email(request.POST.get('email'))
        ip_limited, ip_retry_after = consume_rate_limit(
            'pw_reset_ip',
            ip,
            limit=5,
            period=60,
        )
        email_limited, email_retry_after = (
            consume_rate_limit('pw_reset_email', normalized_email, limit=10, period=300)
            if (normalized_email and not ip_limited)
            else (False, 0)
        )
        if ip_limited or email_limited:
            retry_after = max(ip_retry_after, email_retry_after)
            logger.warning(
                'Auth password reset rate limited: ip=%s email=%s',
                ip,
                mask_email(normalized_email),
            )
            msg = 'Забагато запитів на скидання пароля. Будь ласка, зачекайте хвилину.'
            messages.error(request, msg)
            return rate_limit_429_response(
                request,
                retry_after,
                msg,
                template_name=self.template_name,
                context=self.get_context_data(form=self.form_class()),
            )
        logger.info(
            'Auth password reset requested: ip=%s email=%s',
            ip,
            mask_email(normalized_email),
        )
        try:
            return super().post(request, *args, **kwargs)
        except (smtplib.SMTPException, OSError):
            logger.exception('Помилка надсилання листа для відновлення пароля')
            messages.error(
                request,
                'Не вдалося надіслати лист для відновлення пароля. '
                'Будь ласка, спробуйте пізніше.',
            )
            return self.render_to_response(self.get_context_data(form=self.get_form()))


class CustomPasswordResetDoneView(PasswordResetDoneView):
    template_name = 'accounts/password_reset_done.html'


class CustomPasswordResetConfirmView(PasswordResetConfirmView):
    template_name = 'accounts/password_reset_confirm.html'
    success_url = reverse_lazy('accounts:password_reset_complete')
    form_class = CustomSetPasswordForm

    def dispatch(self, *args: Any, **kwargs: Any) -> HttpResponse:
        response = super().dispatch(*args, **kwargs)
        response['Referrer-Policy'] = 'no-referrer'
        return response

    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        ip = get_client_ip(request)
        limited, retry_after = consume_rate_limit(
            'pw_reset_confirm_ip',
            ip,
            limit=10,
            period=60,
        )
        if limited:
            logger.warning('Auth password reset confirm rate limited: ip=%s', ip)
            msg = 'Забагато спроб підтвердження скидання пароля. Будь ласка, зачекайте хвилину.'
            messages.error(request, msg)
            response = rate_limit_429_response(
                request,
                retry_after,
                msg,
                template_name=self.template_name,
                context=self.get_context_data(form=self.get_form()),
            )
            response['Referrer-Policy'] = 'no-referrer'
            return response
        return super().post(request, *args, **kwargs)

    def form_valid(self, form: Any) -> HttpResponse:
        target_user = self.user
        response = super().form_valid(form)
        logger.info(
            'Auth password reset completed: user_id=%s ip=%s',
            getattr(target_user, 'pk', None),
            get_client_ip(self.request),
        )
        send_password_changed_email(target_user, request=self.request)
        return response


class CustomPasswordResetCompleteView(PasswordResetCompleteView):
    template_name = 'accounts/password_reset_complete.html'
