import json
import secrets

from config.security import (
    consume_rate_limit,
    get_client_ip,
    rate_limit_429_response,
)
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from support.telegram import (
    get_telegram_support_chat_id,
    get_telegram_webhook_secret,
    is_telegram_enabled,
)
from support.telegram_webhook import TelegramWebhookService


@csrf_exempt
@require_POST
def telegram_webhook_view(request: HttpRequest) -> HttpResponse:
    ip = get_client_ip(request)
    limited, retry_after = consume_rate_limit('telegram_webhook_ip', ip, 120, 60)
    if limited:
        return rate_limit_429_response(
            request,
            retry_after,
            'Забагато запитів webhook.',
            json_body=True,
        )

    if not is_telegram_enabled():
        return JsonResponse(
            {'ok': False, 'error': 'Telegram integration is disabled.'},
            status=503,
        )

    expected_secret = get_telegram_webhook_secret()
    if not expected_secret:
        return JsonResponse(
            {'ok': False, 'error': 'Telegram webhook secret is not configured.'},
            status=503,
        )

    provided_secret = request.headers.get('X-Telegram-Bot-Api-Secret-Token', '')
    if not provided_secret or not secrets.compare_digest(provided_secret, expected_secret):
        return JsonResponse({'ok': False, 'error': 'Forbidden'}, status=403)

    support_chat_id = get_telegram_support_chat_id()
    if support_chat_id is None:
        return JsonResponse(
            {'ok': False, 'error': 'Telegram support chat ID is not configured.'},
            status=503,
        )

    try:
        payload = json.loads(request.body.decode('utf-8'))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({'ok': False, 'error': 'Invalid JSON payload.'}, status=400)

    if not isinstance(payload, dict):
        return JsonResponse({'ok': False, 'error': 'Invalid JSON payload.'}, status=400)

    result = TelegramWebhookService.process_update(
        payload,
        support_chat_id=support_chat_id,
    )
    return JsonResponse(result.payload, status=result.status_code)
