import logging
from collections.abc import Awaitable, Callable
from typing import Any

from asgiref.sync import iscoroutinefunction, sync_to_async
from django.conf import settings
from django.http import HttpRequest, HttpResponseBase
from django.utils.decorators import sync_and_async_middleware

from config.logging_filters import mask_email
from config.security import (
    consume_rate_limit,
    get_client_ip,
    rate_limit_429_response,
    reset_rate_limit,
)

logger = logging.getLogger('config')

PERMISSIONS_POLICY_VALUE = 'camera=(), microphone=(), geolocation=(), payment=(), usb=()'

NO_REFERRER_PATH_PREFIXES: tuple[str, ...] = (
    '/accounts/reset/',
    '/accounts/password/reset/key/',
)

TOKEN_QUERY_PATH_PREFIXES: tuple[str, ...] = (
    '/orders/tracking/',
    '/orders/receipt/',
    '/orders/track/',
)

PII_NO_STORE_PREFIXES: tuple[str, ...] = (
    '/accounts/profile/',
    '/accounts/address/',
    '/accounts/email/',
    '/orders/tracking/',
    '/orders/history/',
    '/orders/checkout/',
    '/support/desk/',
)

ADMIN_LOGIN_RATE_LIMIT = 5
ADMIN_LOGIN_RATE_PERIOD = 60


def _apply_security_headers(request: HttpRequest, response: HttpResponseBase) -> HttpResponseBase:
    if 'Permissions-Policy' not in response:
        response['Permissions-Policy'] = PERMISSIONS_POLICY_VALUE

    path = getattr(request, 'path', '') or ''
    if path.startswith(NO_REFERRER_PATH_PREFIXES) or (
        path.startswith(TOKEN_QUERY_PATH_PREFIXES) and request.GET.get('t')
    ):
        response['Referrer-Policy'] = 'no-referrer'

    if path.startswith(PII_NO_STORE_PREFIXES) and 'Cache-Control' not in response:
        response['Cache-Control'] = 'private, no-store'

    return response


@sync_and_async_middleware
def SecurityHeadersMiddleware(
    get_response: Callable[[HttpRequest], Any],
) -> Callable[[HttpRequest], Any]:
    if iscoroutinefunction(get_response):

        async def async_middleware(request: HttpRequest) -> HttpResponseBase:
            response = await get_response(request)
            return _apply_security_headers(request, response)

        return async_middleware

    def middleware(request: HttpRequest) -> HttpResponseBase:
        response = get_response(request)
        return _apply_security_headers(request, response)

    return middleware


def _admin_login_path() -> str:
    admin_prefix = str(getattr(settings, 'DJANGO_ADMIN_URL', 'admin/') or 'admin/').strip('/')
    return f'/{admin_prefix}/login/'


def _check_admin_login_rate_limit(request: HttpRequest) -> tuple[bool, int, str, str]:
    ip = get_client_ip(request) or 'unknown'
    raw_user = str(request.POST.get('username') or '').strip().lower()
    ip_limited, ip_retry = consume_rate_limit(
        'admin_login_ip',
        ip,
        limit=ADMIN_LOGIN_RATE_LIMIT,
        period=ADMIN_LOGIN_RATE_PERIOD,
    )
    user_limited, user_retry = (
        consume_rate_limit(
            'admin_login_user',
            raw_user,
            limit=ADMIN_LOGIN_RATE_LIMIT,
            period=ADMIN_LOGIN_RATE_PERIOD,
        )
        if (raw_user and not ip_limited)
        else (False, 0)
    )
    if ip_limited or user_limited:
        return True, max(ip_retry, user_retry), ip, raw_user
    return False, 0, ip, raw_user


def _reset_admin_login_rate_limit(ip: str, raw_user: str) -> None:
    reset_rate_limit('admin_login_ip', ip)
    if raw_user:
        reset_rate_limit('admin_login_user', raw_user)


def _build_admin_429_response(request: HttpRequest, retry_after: int, ip: str, raw_user: str) -> HttpResponseBase:
    logger.warning(
        'Auth admin login rate limited: ip=%s user=%s',
        ip,
        mask_email(raw_user) if '@' in raw_user else ('***' if raw_user else ''),
    )
    response = rate_limit_429_response(
        request,
        retry_after,
        'Забагато невдалих спроб входу до адмін-панелі. Будь ласка, зачекайте хвилину.',
    )
    response['Cache-Control'] = 'private, no-store'
    return response


@sync_and_async_middleware
def AdminLoginRateLimitMiddleware(
    get_response: Callable[[HttpRequest], Any],
) -> Callable[[HttpRequest], Any]:
    if iscoroutinefunction(get_response):

        async def async_middleware(request: HttpRequest) -> HttpResponseBase:
            if request.method == 'POST' and request.path == _admin_login_path():
                limited, retry_after, ip, raw_user = await sync_to_async(
                    _check_admin_login_rate_limit, thread_sensitive=True
                )(request)
                if limited:
                    return _build_admin_429_response(request, retry_after, ip, raw_user)
                response: HttpResponseBase = await get_response(request)
                req_user = getattr(request, 'user', None)
                if (
                    getattr(response, 'status_code', None) == 302
                    and req_user is not None
                    and getattr(req_user, 'is_authenticated', False)
                ):
                    await sync_to_async(
                        _reset_admin_login_rate_limit, thread_sensitive=True
                    )(ip, raw_user)
                return response
            result: Awaitable[HttpResponseBase] = get_response(request)
            return await result

        return async_middleware

    def middleware(request: HttpRequest) -> HttpResponseBase:
        if request.method == 'POST' and request.path == _admin_login_path():
            limited, retry_after, ip, raw_user = _check_admin_login_rate_limit(request)
            if limited:
                return _build_admin_429_response(request, retry_after, ip, raw_user)
            response = get_response(request)
            req_user = getattr(request, 'user', None)
            if (
                getattr(response, 'status_code', None) == 302
                and req_user is not None
                and getattr(req_user, 'is_authenticated', False)
            ):
                _reset_admin_login_rate_limit(ip, raw_user)
            return response
        return get_response(request)

    return middleware
