import asyncio
import inspect
import json
import logging
import os
import secrets
import time
from collections.abc import AsyncGenerator
from decimal import Decimal
from typing import Any

import httpx
from asgiref.sync import sync_to_async
from config.constants import (
    DEFAULT_GEMINI_FALLBACK_MODEL,
    DEFAULT_GEMINI_INCLUDE_THOUGHTS,
    DEFAULT_GEMINI_MAX_TOKENS,
    DEFAULT_GEMINI_MODEL,
    DEFAULT_GEMINI_REASONING_EFFORT,
    DEFAULT_GEMINI_TEMPERATURE,
    DEFAULT_GEMINI_TIMEOUT_MS,
    DEFAULT_GEMINI_VISION_MODEL,
    DEFAULT_RESTAURANT_HOTLINE,
)
from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist, SynchronousOnlyOperation
from django.db import DatabaseError
from django.http import HttpRequest

from support.audit import ExecutionTraceStep, record_ai_turn_audit
from support.cache import get_static_ai_prefix
from support.media import attachment_to_data_url
from support.memory import (
    compress_session_history_async,
    extract_and_persist_customer_preferences,
    format_customer_memory_context,
    format_session_summary_context,
    get_customer_memory,
    trim_history_after_compression,
)
from support.models import ChatAttachment, ChatSession

from .gemini import (
    CB_STATE_OPEN,
    DEFAULT_IMAGE_ONLY_PROMPT,
    GeminiAPIError,
    GeminiCircuitBreaker,
    GeminiClient,
    build_multimodal_user_content,
    extract_delta_reasoning,
    extract_inline_thought_blocks,
    is_circuit_breaker_error,
    resolve_gemini_model,
)
from .prompts import build_provocation_reply, classify_provocation_or_offtopic
from .tools import SUPPORT_AGENT_TOOLS, execute_agent_tool
from .verifier import ResponseVerifier, TurnFactLedger, build_turn_fact_ledger_from_db

logger = logging.getLogger('support')

MAX_RETRIES = 3
RETRY_BASE_DELAY = 2
DEFAULT_MAX_ROUNDS = 3
CART_MUTATION_TOOLS = frozenset({'add_to_cart', 'remove_from_cart', 'update_cart_quantity'})
INVALID_TOOL_ARGS_ERROR = 'Invalid tool arguments, expected JSON object'
_SYSTEM_RANDOM = secrets.SystemRandom()
_CORRECTION_ROUND_ERRORS = (
    GeminiAPIError,
    httpx.HTTPError,
    TimeoutError,
    OSError,
    RuntimeError,
    ValueError,
    TypeError,
    AttributeError,
    KeyError,
    StopIteration,
)


def _env_stripped(name: str) -> str:
    return (os.getenv(name) or '').strip()


def _to_plain(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _to_plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_plain(v) for v in value]
    if hasattr(value, '__dict__'):
        return {k: _to_plain(v) for k, v in vars(value).items()}
    return value


def _has_complete_json_object(bucket: dict[str, Any]) -> bool:
    if bucket.get('arg_dict') is not None:
        return True
    joined = ''.join(bucket.get('arg_parts') or []).strip()
    if not joined:
        return False
    try:
        parsed = json.loads(joined)
    except json.JSONDecodeError:
        return False
    return isinstance(parsed, dict)


class GeminiSupportAgent:
    fallback_model: str = DEFAULT_GEMINI_FALLBACK_MODEL
    include_thoughts: bool = DEFAULT_GEMINI_INCLUDE_THOUGHTS
    last_audit_log_id: int | None = None
    current_user_message_id: int | None = None
    _last_stream_finish_reason: str | None = None

    def __init__(
        self,
        api_key: str | None = None,
        model: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        timeout_ms: int | None = None,
        max_rounds: int = DEFAULT_MAX_ROUNDS,
        vision_model: str | None = None,
        fallback_model: str | None = None,
        include_thoughts: bool | None = None,
    ):
        if api_key is not None:
            self.api_key = str(api_key).strip()
        else:
            self.api_key = (
                _env_stripped('GEMINI_API_KEY')
                or str(getattr(settings, 'GEMINI_API_KEY', '') or '').strip()
            )

        self.model = (
            (model.strip() if isinstance(model, str) else '')
            or _env_stripped('GEMINI_MODEL')
            or str(getattr(settings, 'GEMINI_MODEL', DEFAULT_GEMINI_MODEL) or '').strip()
            or DEFAULT_GEMINI_MODEL
        )
        self.fallback_model = (
            (fallback_model.strip() if isinstance(fallback_model, str) else '')
            or _env_stripped('GEMINI_FALLBACK_MODEL')
            or str(
                getattr(
                    settings,
                    'GEMINI_FALLBACK_MODEL',
                    DEFAULT_GEMINI_FALLBACK_MODEL,
                )
                or ''
            ).strip()
            or DEFAULT_GEMINI_FALLBACK_MODEL
        )
        self.vision_model = (
            (vision_model.strip() if isinstance(vision_model, str) else '')
            or _env_stripped('GEMINI_VISION_MODEL')
            or str(
                getattr(settings, 'GEMINI_VISION_MODEL', DEFAULT_GEMINI_VISION_MODEL)
                or ''
            ).strip()
        )
        raw_temp = (
            temperature
            if temperature is not None
            else (
                _env_stripped('GEMINI_TEMPERATURE')
                or getattr(settings, 'GEMINI_TEMPERATURE', DEFAULT_GEMINI_TEMPERATURE)
            )
        )
        self.temperature = float(raw_temp)
        raw_max_tokens = (
            max_tokens
            if max_tokens is not None
            else (
                _env_stripped('GEMINI_MAX_TOKENS')
                or getattr(settings, 'GEMINI_MAX_TOKENS', DEFAULT_GEMINI_MAX_TOKENS)
            )
        )
        self.max_tokens = int(raw_max_tokens)

        if timeout_ms is not None:
            resolved_timeout = int(timeout_ms)
        else:
            raw_timeout = _env_stripped('GEMINI_TIMEOUT_MS')
            default_timeout = int(
                getattr(settings, 'GEMINI_TIMEOUT_MS', DEFAULT_GEMINI_TIMEOUT_MS)
            )
            try:
                resolved_timeout = int(raw_timeout) if raw_timeout else default_timeout
            except ValueError:
                resolved_timeout = default_timeout
        self.timeout_ms = (
            resolved_timeout if resolved_timeout > 0 else DEFAULT_GEMINI_TIMEOUT_MS
        )
        self.reasoning_effort = (
            _env_stripped('GEMINI_REASONING_EFFORT')
            or str(
                getattr(
                    settings,
                    'GEMINI_REASONING_EFFORT',
                    DEFAULT_GEMINI_REASONING_EFFORT,
                )
                or ''
            ).strip()
        )
        if include_thoughts is not None:
            self.include_thoughts = bool(include_thoughts)
        else:
            raw_inc = _env_stripped('GEMINI_INCLUDE_THOUGHTS').lower()
            if raw_inc in ('true', '1', 'yes', 'on'):
                self.include_thoughts = True
            elif raw_inc in ('false', '0', 'no', 'off'):
                self.include_thoughts = False
            else:
                self.include_thoughts = bool(
                    getattr(
                        settings,
                        'GEMINI_INCLUDE_THOUGHTS',
                        DEFAULT_GEMINI_INCLUDE_THOUGHTS,
                    )
                )
        self.max_rounds = max(1, int(max_rounds))
        self.last_audit_log_id: int | None = None

    @staticmethod
    def _get_hotline() -> str:
        hotline = getattr(settings, 'RESTAURANT_HOTLINE', DEFAULT_RESTAURANT_HOTLINE)
        return str(hotline or DEFAULT_RESTAURANT_HOTLINE)

    @staticmethod
    def _get_cart_context(request: HttpRequest | None) -> str:
        if not request:
            return ''
        try:
            from orders.services import CartService

            cart = CartService.get_cart(request)
            if not cart:
                return 'ПОТОЧНИЙ СТАН КОШИКА КЛІЄНТА: кошик наразі порожній.'
            available_items = [
                item
                for item in cart.items.select_related('dish', 'dish__category').all()
                if item.is_available
            ]
            if not available_items:
                return 'ПОТОЧНИЙ СТАН КОШИКА КЛІЄНТА: кошик наразі порожній.'
            items_desc = [
                f'- {item.dish.title} ({item.quantity} шт., {item.total_price} грн)'
                for item in available_items
            ]
            total_amount = sum(
                (item.total_price for item in available_items),
                Decimal('0.00'),
            )
            return (
                'ПОТОЧНИЙ СТАН КОШИКА КЛІЄНТА:\n'
                + '\n'.join(items_desc)
                + f'\nЗагальна сума: {total_amount} грн'
            )
        except (
            ImportError,
            DatabaseError,
            ObjectDoesNotExist,
            SynchronousOnlyOperation,
            AttributeError,
            KeyError,
            TypeError,
            ValueError,
        ) as exc:
            logger.warning('Failed to load cart context for support agent: %s', exc)
            return ''

    @staticmethod
    def _get_active_orders_context(
        request: HttpRequest | None,
        session: ChatSession | None = None,
    ) -> str:
        try:
            from orders.middleware import get_guest_token
            from orders.models import Order, OrderStatus

            active_statuses = (
                OrderStatus.PENDING,
                OrderStatus.PAID,
                OrderStatus.PREPARING,
                OrderStatus.ON_WAY,
            )
            user_id: int | None = None
            guest_token = ''
            if session is not None and session.user_id is not None:
                user_id = session.user_id
            elif session is not None and session.guest_token:
                guest_token = session.guest_token.strip()
            elif request is not None:
                req_user = getattr(request, 'user', None)
                if req_user is not None and getattr(req_user, 'is_authenticated', False):
                    user_id = req_user.pk
                else:
                    guest_token = str(get_guest_token(request, create=False) or '').strip()

            if user_id is not None:
                orders_qs = Order.objects.filter(
                    user_id=user_id,
                    status__in=active_statuses,
                ).order_by('-created_at', '-id')[:3]
            elif guest_token:
                orders_qs = Order.objects.filter(
                    user__isnull=True,
                    guest_token=guest_token,
                    status__in=active_statuses,
                ).order_by('-created_at', '-id')[:3]
            else:
                return ''

            orders = list(orders_qs)
            if not orders:
                return ''
            lines = [
                f'- #{o.order_number}: {o.get_status_display()} ({o.total_amount:.2f} грн)'
                for o in orders
            ]
            return 'АКТИВНІ ЗАМОВЛЕННЯ КЛІЄНТА:\n' + '\n'.join(lines)
        except (
            ImportError,
            DatabaseError,
            ObjectDoesNotExist,
            SynchronousOnlyOperation,
            AttributeError,
            KeyError,
            TypeError,
            ValueError,
        ) as exc:
            logger.warning('Failed to load active orders context for support agent: %s', exc)
            return ''

    @classmethod
    def _build_dynamic_context(
        cls,
        request: HttpRequest | None,
        session: ChatSession | None = None,
    ) -> str:
        sections: list[str] = []
        try:
            memory = get_customer_memory(session=session, request=request)
            memory_context = format_customer_memory_context(memory)
            if memory_context:
                sections.append(memory_context)
        except (DatabaseError, ObjectDoesNotExist, SynchronousOnlyOperation) as exc:
            logger.warning('Failed to load customer memory context: %s', exc)

        summary_context = format_session_summary_context(session)
        if summary_context:
            sections.append(summary_context)

        cart_context = cls._get_cart_context(request)
        if cart_context:
            sections.append(cart_context)

        orders_context = cls._get_active_orders_context(request, session)
        if orders_context:
            sections.append(orders_context)

        if not sections:
            return ''
        joined = '\n\n'.join(sections)
        return f'[КОНТЕКСТ ПОТОЧНОГО КЛІЄНТА]\n{joined}\n[/КОНТЕКСТ]'

    @staticmethod
    def _extract_message_media(
        msg: dict[str, Any],
    ) -> tuple[str, list[str], list[int]]:
        raw_content = msg.get('content', '')
        text_parts: list[str] = []
        image_urls: list[str] = []
        attachment_ids: list[int] = []

        if isinstance(raw_content, list):
            for part in raw_content:
                if isinstance(part, dict):
                    part_type = part.get('type')
                    if part_type == 'text':
                        txt = str(part.get('text') or '').strip()
                        if txt:
                            text_parts.append(txt)
                    elif part_type == 'image_url':
                        img_obj = part.get('image_url')
                        url = (
                            img_obj.get('url')
                            if isinstance(img_obj, dict)
                            else img_obj
                        )
                        if isinstance(url, str) and url.strip().startswith('data:image/'):
                            image_urls.append(url.strip())
        elif raw_content is not None:
            txt = str(raw_content).strip()
            if txt:
                text_parts.append(txt)

        raw_attachments = msg.get('attachments')
        if isinstance(raw_attachments, list):
            for att in raw_attachments:
                if isinstance(att, ChatAttachment):
                    if att.id:
                        attachment_ids.append(att.id)
                    data_url = attachment_to_data_url(att)
                    if data_url:
                        image_urls.append(data_url)
                elif isinstance(att, dict):
                    raw_id = att.get('id')
                    if isinstance(raw_id, int) and not isinstance(raw_id, bool) and raw_id > 0:
                        attachment_ids.append(raw_id)
                    candidate = att.get('data_url') or att.get('url') or ''
                    if isinstance(candidate, str) and candidate.strip().startswith('data:image/'):
                        image_urls.append(candidate.strip())
                elif isinstance(att, str) and att.strip().startswith('data:image/'):
                    image_urls.append(att.strip())

        text = '\n'.join(text_parts).strip()
        return text, image_urls, attachment_ids

    @staticmethod
    def _merge_message_contents(
        prev_content: str | list[dict[str, Any]],
        next_content: str | list[dict[str, Any]],
    ) -> str | list[dict[str, Any]]:
        if isinstance(prev_content, str) and isinstance(next_content, str):
            return f'{prev_content}\n\n{next_content}' if prev_content else next_content

        prev_parts: list[dict[str, Any]] = (
            list(prev_content)
            if isinstance(prev_content, list)
            else ([{'type': 'text', 'text': prev_content}] if prev_content else [])
        )
        next_parts: list[dict[str, Any]] = (
            list(next_content)
            if isinstance(next_content, list)
            else ([{'type': 'text', 'text': next_content}] if next_content else [])
        )
        combined_text: list[str] = []
        combined_images: list[dict[str, Any]] = []
        for part in (*prev_parts, *next_parts):
            if part.get('type') == 'text':
                txt = str(part.get('text') or '').strip()
                if txt:
                    combined_text.append(txt)
            elif part.get('type') == 'image_url':
                combined_images.append(part)

        merged_text = '\n\n'.join(combined_text).strip() or DEFAULT_IMAGE_ONLY_PROMPT
        if not combined_images:
            return merged_text
        return [{'type': 'text', 'text': merged_text}, *combined_images]

    @staticmethod
    def _prepend_context_to_content(
        existing: str | list[dict[str, Any]],
        context_text: str,
    ) -> str | list[dict[str, Any]]:
        if isinstance(existing, list):
            updated = [dict(part) for part in existing]
            for part in updated:
                if part.get('type') == 'text':
                    old_text = str(part.get('text') or '')
                    part['text'] = f'{context_text}\n\n{old_text}' if old_text else context_text
                    return updated
            return [{'type': 'text', 'text': context_text}, *updated]
        return f'{context_text}\n\n{existing}' if existing else context_text

    @classmethod
    def _normalize_gemini_messages(
        cls,
        static_prefix: str,
        chat_history: list[dict[str, Any]],
        dynamic_context: str = '',
    ) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = [
            {'role': 'system', 'content': static_prefix}
        ]
        for msg in chat_history:
            role = msg.get('role', 'user')
            if role == 'operator':
                role = 'assistant'
            if role not in ('user', 'assistant'):
                continue

            text, image_urls, attachment_ids = cls._extract_message_media(msg)
            has_media = bool(image_urls or attachment_ids)
            if not text and not has_media:
                continue
            if len(messages) == 1 and role == 'assistant':
                continue

            if role == 'user' and has_media:
                effective_text = text or DEFAULT_IMAGE_ONLY_PROMPT
                if attachment_ids:
                    ids_str = ', '.join(f'attachment_id={att_id}' for att_id in attachment_ids)
                    effective_text = f'{effective_text}\n[Прикріплені фото: {ids_str}]'
                content_value: str | list[dict[str, Any]] = build_multimodal_user_content(
                    effective_text,
                    image_urls,
                )
            else:
                content_value = text or DEFAULT_IMAGE_ONLY_PROMPT

            if messages[-1]['role'] == role:
                messages[-1]['content'] = cls._merge_message_contents(
                    messages[-1]['content'],
                    content_value,
                )
            else:
                messages.append({'role': role, 'content': content_value})

        cleaned_context = dynamic_context.strip()
        if cleaned_context:
            target_idx: int | None = None
            for idx in range(len(messages) - 1, 0, -1):
                if messages[idx]['role'] == 'user':
                    target_idx = idx
                    break
            if target_idx is not None:
                messages[target_idx]['content'] = cls._prepend_context_to_content(
                    messages[target_idx]['content'],
                    cleaned_context,
                )
            else:
                messages.append({'role': 'user', 'content': cleaned_context})
        return messages

    @classmethod
    def _extract_latest_user_text(cls, chat_history: list[dict[str, Any]]) -> str:
        for msg in reversed(chat_history):
            if msg.get('role') == 'user':
                text, _images, _att_ids = cls._extract_message_media(msg)
                if text:
                    return text
        return ''

    @staticmethod
    def _summarize_tool_result(result: dict[str, Any]) -> str:
        if not isinstance(result, dict):
            return str(result)[:200]
        if 'error' in result:
            return f"error: {str(result['error'])[:180]}"
        if result.get('message'):
            return str(result['message'])[:200]
        if 'count' in result:
            return f"count={result['count']}"
        if result.get('order_number'):
            return f"order={result['order_number']} status={result.get('status', '')}"
        return json.dumps(result, ensure_ascii=False)[:200]

    @staticmethod
    def _record_audit_log(
        *,
        session: ChatSession | None,
        model_used: str,
        fallback_used: bool = False,
        reasoning_effort: str,
        rounds_used: int,
        usage_totals: dict[str, int],
        latency_ms: int,
        reasoning_trace: str = '',
        execution_trace: list[ExecutionTraceStep] | None = None,
        tools_invoked: list[dict[str, Any]],
        verifier_passed: bool,
        verifier_corrections: list[str],
        safety_flags: list[str] | None = None,
        user_message_id: int | None = None,
    ) -> int | None:
        log = record_ai_turn_audit(
            session=session,
            model_used=model_used,
            fallback_used=fallback_used,
            reasoning_effort=reasoning_effort,
            rounds_used=rounds_used,
            usage_totals=usage_totals,
            latency_ms=latency_ms,
            reasoning_trace=reasoning_trace,
            execution_trace=execution_trace or (),
            tools_invoked=tools_invoked,
            verifier_passed=verifier_passed,
            verifier_corrections=verifier_corrections,
            safety_flags=safety_flags or (),
            user_message_id=user_message_id,
        )
        return log.id if log is not None else None

    async def stream_chat_response(
        self,
        chat_history: list[dict[str, Any]],
        request: HttpRequest | None = None,
        session: ChatSession | None = None,
        *,
        user_message_id: int | None = None,
    ) -> AsyncGenerator[dict[str, Any], None]:
        self.last_audit_log_id = None
        effective_user_message_id = (
            user_message_id
            if user_message_id is not None
            else self.current_user_message_id
        )
        hotline = self._get_hotline()
        if not self.api_key:
            logger.warning('GEMINI_API_KEY is not configured.')
            yield {
                'token': (
                    'Вибачте, асистент тимчасово недоступний '
                    '(відсутній ключ доступу). '
                    f'Будь ласка, зверніться за телефоном: {hotline}.'
                )
            }
            return

        latest_user_text = self._extract_latest_user_text(chat_history)
        provocation_kind = classify_provocation_or_offtopic(latest_user_text)
        if provocation_kind is not None:
            start_guard = time.monotonic()
            reply = build_provocation_reply(latest_user_text, kind=provocation_kind)
            guard_latency_ms = int(round((time.monotonic() - start_guard) * 1000))
            self.last_audit_log_id = await sync_to_async(
                self._record_audit_log, thread_sensitive=True
            )(
                session=session,
                model_used='deterministic-guard',
                fallback_used=False,
                reasoning_effort='',
                rounds_used=1,
                usage_totals={},
                latency_ms=guard_latency_ms,
                reasoning_trace='',
                execution_trace=[
                    ExecutionTraceStep(
                        round=1,
                        phase='response',
                        summary=f'Заблоковано провокацію/офтоп ({provocation_kind})',
                        ok=True,
                        duration_ms=guard_latency_ms,
                    )
                ],
                tools_invoked=[],
                verifier_passed=True,
                verifier_corrections=[],
                safety_flags=['provocation_blocked'],
                user_message_id=effective_user_message_id,
            )
            yield {'token': reply}
            return

        if latest_user_text and (session is not None or request is not None):
            await sync_to_async(
                extract_and_persist_customer_preferences,
                thread_sensitive=True,
            )(session, latest_user_text, request=request)

        static_prefix = await sync_to_async(
            get_static_ai_prefix, thread_sensitive=True
        )()

        start_err_timer = time.monotonic()
        try:
            async for chunk in self._stream_gemini(
                static_prefix,
                chat_history,
                request,
                session,
                user_message_id=effective_user_message_id,
            ):
                yield chunk
            return
        except Exception:
            logger.exception('Gemini API error')

        err_latency_ms = int(round((time.monotonic() - start_err_timer) * 1000))
        cb_is_open = GeminiCircuitBreaker.is_open()
        err_flags = ['circuit_open', 'ai_unavailable'] if cb_is_open else ['ai_unavailable']
        self.last_audit_log_id = await sync_to_async(
            self._record_audit_log, thread_sensitive=True
        )(
            session=session,
            model_used=self.fallback_model if cb_is_open else self.model,
            fallback_used=cb_is_open,
            reasoning_effort=self.reasoning_effort,
            rounds_used=1,
            usage_totals={},
            latency_ms=err_latency_ms,
            reasoning_trace='',
            execution_trace=[
                ExecutionTraceStep(
                    round=1,
                    phase='fallback',
                    summary=(
                        'Обидві моделі AI недоступні — запропоновано виклик оператора.'
                        if cb_is_open
                        else 'Помилка основної моделі AI — запропоновано виклик оператора.'
                    ),
                    ok=False,
                    duration_ms=err_latency_ms,
                )
            ],
            tools_invoked=[],
            verifier_passed=False,
            verifier_corrections=[],
            safety_flags=err_flags,
            user_message_id=effective_user_message_id,
        )
        yield {
            'error': (
                'Вибачте, асистент тимчасово недоступний. '
                'Будь ласка, спробуйте через хвилину або зверніться '
                f'за телефоном: {hotline}.'
            ),
            'error_code': 'AI_UNAVAILABLE',
            'show_operator_fallback': True,
        }

    @staticmethod
    def _extract_delta_text(content: Any) -> str:
        if not content:
            return ''
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts: list[str] = []
            for part in content:
                if isinstance(part, str):
                    parts.append(part)
                elif isinstance(part, dict):
                    if part.get('type', 'text') == 'text':
                        text_val = part.get('text')
                        if isinstance(text_val, str):
                            parts.append(text_val)
                else:
                    chunk_type = getattr(part, 'type', None)
                    if chunk_type in (None, 'text'):
                        text_val = getattr(part, 'text', None)
                        if isinstance(text_val, str):
                            parts.append(text_val)
            return ''.join(parts)
        return ''

    @staticmethod
    def _update_round_usage(data: Any, round_usage: dict[str, int]) -> None:
        usage = data.get('usage') if isinstance(data, dict) else getattr(data, 'usage', None)
        if usage is None:
            return
        is_dict = isinstance(usage, dict)
        for key in ('prompt_tokens', 'completion_tokens', 'total_tokens'):
            val = usage.get(key) if is_dict else getattr(usage, key, None)
            if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
                round_usage[key] = val

        details = (
            usage.get('prompt_tokens_details')
            if is_dict
            else getattr(usage, 'prompt_tokens_details', None)
        )
        if details is not None:
            cached = (
                details.get('cached_tokens')
                if isinstance(details, dict)
                else getattr(details, 'cached_tokens', None)
            )
            if isinstance(cached, int) and not isinstance(cached, bool) and cached >= 0:
                round_usage['cached_tokens'] = cached

    @staticmethod
    def _accumulate_tool_calls(
        delta_tool_calls: list[Any] | tuple[Any, ...],
        tool_calls_by_index: dict[int, dict[str, Any]],
        round_num: int,
    ) -> None:
        for pos, tc in enumerate(delta_tool_calls):
            is_dict = isinstance(tc, dict)
            raw_index = tc.get('index') if is_dict else getattr(tc, 'index', None)
            if isinstance(raw_index, int) and not isinstance(raw_index, bool):
                tc_index = raw_index
            else:
                tc_index = pos

            raw_tc_id = tc.get('id') if is_dict else getattr(tc, 'id', None)
            tc_id = (
                raw_tc_id
                if isinstance(raw_tc_id, str) and raw_tc_id and raw_tc_id != 'null'
                else None
            )

            fn = tc.get('function') if is_dict else getattr(tc, 'function', None)
            fn_name: str | None = None
            fn_args: Any = None
            if fn is not None:
                fn_is_dict = isinstance(fn, dict)
                raw_fn_name = fn.get('name') if fn_is_dict else getattr(fn, 'name', None)
                if isinstance(raw_fn_name, str) and raw_fn_name:
                    fn_name = raw_fn_name
                fn_args = (
                    fn.get('arguments')
                    if fn_is_dict
                    else getattr(fn, 'arguments', None)
                )

            bucket: dict[str, Any] | None = None
            if tc_id is not None:
                for existing in tool_calls_by_index.values():
                    if existing.get('has_explicit_id') and existing.get('id') == tc_id:
                        bucket = existing
                        break

            if bucket is None:
                candidate: dict[str, Any] | None = None
                for key in sorted(tool_calls_by_index, reverse=True):
                    existing = tool_calls_by_index[key]
                    if existing.get('raw_index', key) == tc_index:
                        candidate = existing
                        break

                starts_new_args = isinstance(fn_args, dict) or (
                    isinstance(fn_args, str) and fn_args.lstrip().startswith('{')
                )
                should_open_new = (
                    candidate is None
                    or (
                        tc_id is not None
                        and bool(candidate.get('has_explicit_id'))
                        and tc_id != candidate.get('id')
                    )
                    or (
                        bool(candidate.get('name'))
                        and fn_name is not None
                        and fn_name != candidate.get('name')
                    )
                    or (
                        _has_complete_json_object(candidate)
                        and (fn_name is not None or starts_new_args)
                    )
                )

                if should_open_new:
                    slot_idx = (
                        max(tool_calls_by_index) + 1
                        if tc_index in tool_calls_by_index
                        else tc_index
                    )
                    bucket = {
                        'id': f'call_{round_num}_{slot_idx}',
                        'has_explicit_id': False,
                        'raw_index': tc_index,
                        'name': '',
                        'arg_parts': [],
                        'arg_dict': None,
                        'raw_other': None,
                        'has_raw_other': False,
                        'extra_content': None,
                    }
                    tool_calls_by_index[slot_idx] = bucket
                else:
                    bucket = candidate

            extra = tc.get('extra_content') if is_dict else getattr(tc, 'extra_content', None)
            if extra and not bucket['extra_content']:
                bucket['extra_content'] = _to_plain(extra)

            if tc_id is not None and not bucket['has_explicit_id']:
                bucket['id'] = tc_id
                bucket['has_explicit_id'] = True

            if fn is None:
                continue

            if fn_name is not None and not bucket['name']:
                bucket['name'] = fn_name

            if isinstance(fn_args, str):
                if fn_args:
                    bucket['arg_parts'].append(fn_args)
            elif isinstance(fn_args, dict):
                bucket['arg_dict'] = fn_args
            elif fn_args is not None and type(fn_args).__name__ != 'Unset':
                bucket['raw_other'] = fn_args
                bucket['has_raw_other'] = True

    @staticmethod
    def _resolve_raw_tool_args(bucket: dict[str, Any]) -> Any:
        if bucket['has_raw_other']:
            return bucket['raw_other']
        if bucket['arg_dict'] is not None and not bucket['arg_parts']:
            return bucket['arg_dict']
        return ''.join(bucket['arg_parts'])

    @staticmethod
    def _parse_tool_arguments(
        args_raw: Any,
    ) -> tuple[dict[str, Any] | None, dict[str, str] | None]:
        if isinstance(args_raw, dict):
            return args_raw, None
        if isinstance(args_raw, str):
            stripped = args_raw.strip()
            if not stripped:
                return {}, None
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                return None, {'error': INVALID_TOOL_ARGS_ERROR}
            if not isinstance(parsed, dict):
                return None, {'error': INVALID_TOOL_ARGS_ERROR}
            return parsed, None
        return None, {'error': INVALID_TOOL_ARGS_ERROR}

    @staticmethod
    def _build_assistant_tool_call_message(
        content: str,
        accumulated_calls: list[tuple[dict[str, Any], Any]],
    ) -> dict[str, Any]:
        serialized_calls: list[dict[str, Any]] = []
        for call_idx, (bucket, raw_args) in enumerate(accumulated_calls):
            parsed_args, parse_error = GeminiSupportAgent._parse_tool_arguments(raw_args)
            if parse_error is None and parsed_args is not None:
                msg_args = json.dumps(parsed_args, ensure_ascii=False)
            else:
                msg_args = '{}'
            call_payload: dict[str, Any] = {
                'id': bucket['id'],
                'type': 'function',
                'function': {
                    'name': bucket['name'],
                    'arguments': msg_args,
                },
            }
            extra_content = bucket.get('extra_content')
            if extra_content:
                call_payload['extra_content'] = extra_content
            elif call_idx == 0:
                call_payload['extra_content'] = {
                    'google': {'thought_signature': 'skip_thought_signature_validator'}
                }
            serialized_calls.append(call_payload)
        return {
            'role': 'assistant',
            'content': content,
            'tool_calls': serialized_calls,
        }

    @staticmethod
    async def _close_stream(stream: Any) -> None:
        close_fn = getattr(stream, 'close', None)
        if callable(close_fn) and inspect.iscoroutinefunction(close_fn):
            await close_fn()

    async def _run_single_stream_attempt(
        self,
        client: Any,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        temperature: float,
        round_num: int,
        collect_tool_calls: bool,
        reasoning_effort_override: str | None = None,
        include_thoughts_override: bool | None = None,
        max_tokens_override: int | None = None,
    ) -> tuple[
        list[str],
        list[str],
        dict[int, dict[str, Any]],
        dict[str, int],
    ]:
        self._last_stream_finish_reason = None
        req_kwargs: dict[str, Any] = {
            'model': model,
            'messages': messages,
            'temperature': temperature,
            'max_tokens': (
                max_tokens_override if max_tokens_override is not None else self.max_tokens
            ),
            'timeout_ms': self.timeout_ms,
            'reasoning_effort': (
                reasoning_effort_override
                if reasoning_effort_override is not None
                else self.reasoning_effort
            ),
            'include_thoughts': (
                include_thoughts_override
                if include_thoughts_override is not None
                else self.include_thoughts
            ),
        }
        if tools is not None:
            req_kwargs['tools'] = tools

        stream = await self._call_with_retry(
            client.chat.stream_async,
            **req_kwargs,
        )
        round_text_parts: list[str] = []
        round_reasoning_parts: list[str] = []
        tool_calls_by_index: dict[int, dict[str, Any]] = {}
        round_usage = {
            'prompt_tokens': 0,
            'cached_tokens': 0,
            'completion_tokens': 0,
            'total_tokens': 0,
        }
        try:
            async for chunk in stream:
                data = getattr(chunk, 'data', None)
                if data is None:
                    continue
                self._update_round_usage(data, round_usage)
                choices = getattr(data, 'choices', None)
                if not choices:
                    continue
                finish_reason = getattr(choices[0], 'finish_reason', None)
                if isinstance(finish_reason, str) and finish_reason.strip():
                    self._last_stream_finish_reason = finish_reason.strip().lower()
                delta = getattr(choices[0], 'delta', None)
                if delta is None:
                    continue

                reasoning_piece = extract_delta_reasoning(delta)
                if reasoning_piece:
                    round_reasoning_parts.append(reasoning_piece)

                text = self._extract_delta_text(getattr(delta, 'content', None))
                if text:
                    round_text_parts.append(text)

                if collect_tool_calls:
                    delta_tool_calls = getattr(delta, 'tool_calls', None)
                    if isinstance(delta_tool_calls, (list, tuple)):
                        self._accumulate_tool_calls(
                            delta_tool_calls,
                            tool_calls_by_index,
                            round_num,
                        )
        finally:
            await self._close_stream(stream)
        if round_text_parts:
            joined_text = ''.join(round_text_parts)
            cleaned_text, inline_thoughts = extract_inline_thought_blocks(joined_text)
            if inline_thoughts:
                round_reasoning_parts.append(inline_thoughts)
                round_text_parts = [cleaned_text] if cleaned_text else []
        return (
            round_text_parts,
            round_reasoning_parts,
            tool_calls_by_index,
            round_usage,
        )

    async def _execute_stream_round(
        self,
        client: Any,
        *,
        primary_model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        temperature: float,
        round_num: int,
        collect_tool_calls: bool,
        execution_trace: list[ExecutionTraceStep],
        safety_flags: list[str],
    ) -> tuple[
        list[str],
        list[str],
        dict[int, dict[str, Any]],
        dict[str, int],
        str,
        bool,
    ]:
        can_fallback = bool(
            self.fallback_model and self.fallback_model != primary_model
        )
        cb_state = GeminiCircuitBreaker.get_state()
        if cb_state == CB_STATE_OPEN and can_fallback:
            if 'circuit_open' not in safety_flags:
                safety_flags.append('circuit_open')
            execution_trace.append(
                ExecutionTraceStep(
                    round=round_num,
                    phase='fallback',
                    summary=(
                        f'Circuit Breaker OPEN: перенаправлено на резервну модель '
                        f'{self.fallback_model}'
                    ),
                    ok=True,
                )
            )
            text_parts, reasoning_parts, tc_map, usage = (
                await self._run_single_stream_attempt(
                    client,
                    model=self.fallback_model,
                    messages=messages,
                    tools=tools,
                    temperature=temperature,
                    round_num=round_num,
                    collect_tool_calls=collect_tool_calls,
                )
            )
            return (
                text_parts,
                reasoning_parts,
                tc_map,
                usage,
                self.fallback_model,
                True,
            )

        try:
            text_parts, reasoning_parts, tc_map, usage = (
                await self._run_single_stream_attempt(
                    client,
                    model=primary_model,
                    messages=messages,
                    tools=tools,
                    temperature=temperature,
                    round_num=round_num,
                    collect_tool_calls=collect_tool_calls,
                )
            )
            GeminiCircuitBreaker.record_success()
            return (
                text_parts,
                reasoning_parts,
                tc_map,
                usage,
                primary_model,
                False,
            )
        except Exception as exc:
            if not is_circuit_breaker_error(exc):
                raise
            new_state = GeminiCircuitBreaker.record_failure()
            if new_state == CB_STATE_OPEN and can_fallback:
                if 'circuit_open' not in safety_flags:
                    safety_flags.append('circuit_open')
                execution_trace.append(
                    ExecutionTraceStep(
                        round=round_num,
                        phase='fallback',
                        summary=(
                            f'Збій основної моделі {primary_model} '
                            f'({type(exc).__name__}); перемикання на '
                            f'{self.fallback_model}'
                        ),
                        ok=True,
                    )
                )
                text_parts, reasoning_parts, tc_map, usage = (
                    await self._run_single_stream_attempt(
                        client,
                        model=self.fallback_model,
                        messages=messages,
                        tools=tools,
                        temperature=temperature,
                        round_num=round_num,
                        collect_tool_calls=collect_tool_calls,
                    )
                )
                return (
                    text_parts,
                    reasoning_parts,
                    tc_map,
                    usage,
                    self.fallback_model,
                    True,
                )
            raise

    async def _run_verifier_correction_round(
        self,
        client: Any,
        *,
        active_model: str,
        messages: list[dict[str, Any]],
        draft_reply: str,
        violations: tuple[str, ...],
        ledger: TurnFactLedger,
        usage_totals: dict[str, int],
        reasoning_parts: list[str],
        execution_trace: list[ExecutionTraceStep],
        round_num: int,
    ) -> str:
        correction_messages = [
            *messages,
            {'role': 'assistant', 'content': draft_reply},
            {
                'role': 'user',
                'content': ResponseVerifier.build_correction_prompt(violations, ledger),
            },
        ]
        try:
            parts, corr_reasoning, _, round_usage = (
                await self._run_single_stream_attempt(
                    client,
                    model=active_model,
                    messages=correction_messages,
                    tools=None,
                    temperature=0.1,
                    round_num=round_num,
                    collect_tool_calls=False,
                )
            )
        except _CORRECTION_ROUND_ERRORS as exc:
            logger.warning('Verifier correction round request failed: %s', exc)
            return ''

        corr_thought = ''.join(corr_reasoning).strip()
        if corr_thought:
            reasoning_parts.append(corr_thought)
            execution_trace.append(
                ExecutionTraceStep(
                    round=round_num,
                    phase='thinking',
                    summary=f'Міркування коригуючого раунду {round_num}',
                    reasoning_text=corr_thought,
                )
            )
        for key in usage_totals:
            usage_totals[key] += round_usage[key]
        return ''.join(parts).strip()

    async def _stream_gemini(
        self,
        static_prefix: str,
        chat_history: list[dict[str, Any]],
        request: HttpRequest | None,
        session: ChatSession | None,
        *,
        user_message_id: int | None = None,
    ) -> AsyncGenerator[dict[str, Any], None]:
        start_time = time.monotonic()
        rounds_used = 0
        tools_called: list[str] = []
        tools_invoked_audit: list[dict[str, Any]] = []
        reasoning_parts: list[str] = []
        execution_trace: list[ExecutionTraceStep] = []
        safety_flags: list[str] = []
        fallback_used = False
        usage_totals = {
            'prompt_tokens': 0,
            'cached_tokens': 0,
            'completion_tokens': 0,
            'total_tokens': 0,
        }
        pending_cart_mutations: list[dict[str, Any]] = []
        pending_payment_cards: list[dict[str, Any]] = []
        pending_tool_calls = False
        final_text_parts: list[str] = []
        verifier_passed = True
        verifier_corrections: list[str] = []
        hotline = self._get_hotline()

        async with GeminiClient(api_key=self.api_key, timeout_ms=self.timeout_ms) as client:
            effective_history = list(chat_history)
            if session is not None and session.pk is not None:
                await compress_session_history_async(
                    session,
                    client=client,
                    api_key=self.api_key,
                    model=self.model,
                    timeout_ms=self.timeout_ms,
                )
                if int(session.summarized_up_to_msg_id or 0) > 0:
                    effective_history = trim_history_after_compression(
                        effective_history,
                        summarized_up_to_msg_id=int(session.summarized_up_to_msg_id or 0),
                    )

            dynamic_context = await sync_to_async(
                self._build_dynamic_context, thread_sensitive=True
            )(request, session)
            messages = self._normalize_gemini_messages(
                static_prefix,
                effective_history,
                dynamic_context=dynamic_context,
            )
            primary_model = resolve_gemini_model(
                self.model,
                vision_model=self.vision_model,
                messages=messages,
            )
            active_model = primary_model
            ledger = await sync_to_async(
                build_turn_fact_ledger_from_db, thread_sensitive=True
            )(request=request)

            for _round_idx in range(self.max_rounds):
                rounds_used += 1
                round_start = time.monotonic()
                (
                    round_text_parts,
                    round_reasoning_parts,
                    tool_calls_by_index,
                    round_usage,
                    used_model,
                    round_fallback,
                ) = await self._execute_stream_round(
                    client,
                    primary_model=primary_model,
                    messages=messages,
                    tools=SUPPORT_AGENT_TOOLS,
                    temperature=self.temperature,
                    round_num=rounds_used,
                    collect_tool_calls=True,
                    execution_trace=execution_trace,
                    safety_flags=safety_flags,
                )
                round_duration_ms = int(round((time.monotonic() - round_start) * 1000))
                active_model = used_model
                if round_fallback:
                    fallback_used = True

                round_reasoning_text = ''.join(round_reasoning_parts).strip()
                if round_reasoning_text:
                    reasoning_parts.append(round_reasoning_text)
                    execution_trace.append(
                        ExecutionTraceStep(
                            round=rounds_used,
                            phase='thinking',
                            summary=f'Міркування моделі (раунд {rounds_used})',
                            reasoning_text=round_reasoning_text,
                            duration_ms=round_duration_ms,
                        )
                    )

                for key in usage_totals:
                    usage_totals[key] += round_usage[key]

                if not tool_calls_by_index:
                    pending_tool_calls = False
                    final_text_parts = round_text_parts
                    break

                accumulated_calls = [
                    (
                        tool_calls_by_index[idx],
                        self._resolve_raw_tool_args(tool_calls_by_index[idx]),
                    )
                    for idx in sorted(tool_calls_by_index)
                ]
                messages.append(
                    self._build_assistant_tool_call_message(
                        ''.join(round_text_parts),
                        accumulated_calls,
                    )
                )

                for bucket, raw_args in accumulated_calls:
                    fn_name = bucket['name']
                    tc_id = bucket['id']
                    parsed_args, parse_error = self._parse_tool_arguments(raw_args)
                    if parse_error is not None or parsed_args is None:
                        tool_res: dict[str, Any] = parse_error or {
                            'error': INVALID_TOOL_ARGS_ERROR,
                        }
                        execution_trace.append(
                            ExecutionTraceStep(
                                round=rounds_used,
                                phase='tool_result',
                                summary=f'Помилка аргументів {fn_name}',
                                tool_name=fn_name,
                                result_summary=self._summarize_tool_result(tool_res),
                                ok=False,
                            )
                        )
                    else:
                        tools_called.append(fn_name)
                        execution_trace.append(
                            ExecutionTraceStep(
                                round=rounds_used,
                                phase='tool_call',
                                summary=f'Виклик інструменту {fn_name}',
                                tool_name=fn_name,
                                arguments=parsed_args,
                            )
                        )
                        tool_start = time.monotonic()
                        tool_res = await sync_to_async(
                            execute_agent_tool, thread_sensitive=True
                        )(
                            fn_name,
                            parsed_args,
                            request=request,
                            session=session,
                        )
                        tool_duration_ms = int(
                            round((time.monotonic() - tool_start) * 1000)
                        )
                        ledger.record_tool_result(fn_name, parsed_args, tool_res)
                        tool_summary = self._summarize_tool_result(tool_res)
                        tool_ok = (
                            'error' not in tool_res
                            and tool_res.get('success', True) is not False
                        )
                        tools_invoked_audit.append({
                            'name': fn_name,
                            'arguments': parsed_args,
                            'result_summary': tool_summary,
                            'ok': tool_ok,
                        })
                        execution_trace.append(
                            ExecutionTraceStep(
                                round=rounds_used,
                                phase='tool_result',
                                summary=f'Результат {fn_name}: {tool_summary}',
                                tool_name=fn_name,
                                result_summary=tool_summary,
                                ok=tool_ok,
                                duration_ms=tool_duration_ms,
                            )
                        )

                        if (
                            fn_name
                            in ('submit_complaint_or_escalate', 'escalate_to_operator')
                            and 'error' not in tool_res
                        ):
                            yield {
                                'escalated': True,
                                'ticket_id': tool_res.get('ticket_id'),
                                'support_phone': tool_res.get(
                                    'support_phone', hotline
                                ),
                            }

                        if (
                            (
                                fn_name in CART_MUTATION_TOOLS
                                and tool_res.get('success')
                            )
                            or (
                                fn_name == 'recognize_dish_from_attachment'
                                and tool_res.get('auto_added')
                            )
                        ):
                            pending_cart_mutations.append({
                                'cart_mutation': True,
                                'cart_items_count': tool_res.get(
                                    'cart_items_count', 0
                                ),
                                'total_amount': tool_res.get('total_amount', 0.0),
                                'action': tool_res.get('action') or 'add_to_cart',
                                'dish_id': tool_res.get('dish_id'),
                            })

                        if (
                            fn_name == 'prepare_or_create_chat_order'
                            and tool_res.get('status') == 'created'
                        ):
                            pending_cart_mutations.append({
                                'cart_mutation': True,
                                'cart_items_count': 0,
                                'total_amount': 0.0,
                                'action': 'create_order',
                                'dish_id': None,
                            })
                            payment_card = tool_res.get('payment_card')
                            if isinstance(payment_card, dict):
                                pending_payment_cards.append({
                                    'payment_card': payment_card,
                                })

                    messages.append({
                        'role': 'tool',
                        'tool_call_id': tc_id,
                        'name': fn_name,
                        'content': json.dumps(tool_res, ensure_ascii=False),
                    })

                pending_tool_calls = True

            if pending_tool_calls:
                rounds_used += 1
                final_start = time.monotonic()
                (
                    final_text_parts,
                    final_reasoning_parts,
                    _,
                    final_usage,
                    used_model,
                    round_fallback,
                ) = await self._execute_stream_round(
                    client,
                    primary_model=primary_model,
                    messages=messages,
                    tools=None,
                    temperature=self.temperature,
                    round_num=rounds_used,
                    collect_tool_calls=False,
                    execution_trace=execution_trace,
                    safety_flags=safety_flags,
                )
                final_duration_ms = int(round((time.monotonic() - final_start) * 1000))
                active_model = used_model
                if round_fallback:
                    fallback_used = True
                final_reasoning_text = ''.join(final_reasoning_parts).strip()
                if final_reasoning_text:
                    reasoning_parts.append(final_reasoning_text)
                    execution_trace.append(
                        ExecutionTraceStep(
                            round=rounds_used,
                            phase='thinking',
                            summary=f'Міркування фінального раунду {rounds_used}',
                            reasoning_text=final_reasoning_text,
                            duration_ms=final_duration_ms,
                        )
                    )
                for key in usage_totals:
                    usage_totals[key] += final_usage[key]

            raw_reply = ''.join(final_text_parts)
            stream_truncated = self._last_stream_finish_reason == 'length'
            if (not raw_reply.strip() or stream_truncated) and active_model:
                recovery_reason = 'empty_response' if not raw_reply.strip() else 'truncated_length'
                if recovery_reason not in safety_flags:
                    safety_flags.append(recovery_reason)
                recovery_messages = [
                    *messages,
                    {
                        'role': 'user',
                        'content': (
                            'Дай завершену, стислу відповідь клієнту (суворо 1-2 короткі речення) '
                            'виключно на основі вже отриманих даних інструментів, без обривів.'
                        ),
                    },
                ]
                try:
                    rec_parts, _, _, rec_usage = await self._run_single_stream_attempt(
                        client,
                        model=active_model,
                        messages=recovery_messages,
                        tools=None,
                        temperature=0.2,
                        round_num=rounds_used + 1,
                        collect_tool_calls=False,
                        reasoning_effort_override='none',
                        include_thoughts_override=False,
                        max_tokens_override=max(self.max_tokens, 2048),
                    )
                    recovered_text = ''.join(rec_parts).strip()
                    for key in usage_totals:
                        usage_totals[key] += rec_usage[key]
                    if recovered_text:
                        rounds_used += 1
                        raw_reply = recovered_text
                        final_text_parts = [recovered_text]
                        execution_trace.append(
                            ExecutionTraceStep(
                                round=rounds_used,
                                phase='recovery',
                                summary=f'Відновлено відповідь після {recovery_reason}',
                                ok=True,
                            )
                        )
                except _CORRECTION_ROUND_ERRORS as exc:
                    logger.warning('Recovery round after %s failed: %s', recovery_reason, exc)

            emitted_reply = ''
            response_ok = True
            if raw_reply.strip():
                verification = ResponseVerifier.verify(raw_reply, ledger)
                if verification.passed:
                    execution_trace.append(
                        ExecutionTraceStep(
                            round=rounds_used,
                            phase='verifier',
                            summary='Перевірка ResponseVerifier пройдена',
                            ok=True,
                        )
                    )
                    emitted_reply = raw_reply
                    for part in final_text_parts:
                        yield {'token': part}
                else:
                    verifier_passed = False
                    verifier_corrections = list(verification.violations)
                    execution_trace.append(
                        ExecutionTraceStep(
                            round=rounds_used,
                            phase='verifier',
                            summary=(
                                'Перехоплено порушення ResponseVerifier: '
                                + ', '.join(verifier_corrections)
                            ),
                            ok=False,
                        )
                    )
                    corrected_raw = await self._run_verifier_correction_round(
                        client,
                        active_model=active_model,
                        messages=messages,
                        draft_reply=raw_reply,
                        violations=verification.violations,
                        ledger=ledger,
                        usage_totals=usage_totals,
                        reasoning_parts=reasoning_parts,
                        execution_trace=execution_trace,
                        round_num=rounds_used + 1,
                    )
                    if corrected_raw:
                        rounds_used += 1
                        recheck = ResponseVerifier.verify(corrected_raw, ledger)
                        initial_had_price = any(
                            v.startswith('price_mismatch:') for v in verification.violations
                        )
                        recheck_introduced_price = (
                            not initial_had_price
                            and any(v.startswith('price_mismatch:') for v in recheck.violations)
                        )
                        if recheck.passed:
                            final_output = recheck.sanitized_text
                        elif (
                            not recheck_introduced_price
                            and len(recheck.violations) < len(verification.violations)
                        ):
                            final_output = recheck.sanitized_text
                        else:
                            final_output = verification.sanitized_text
                    else:
                        final_output = verification.sanitized_text
                    if final_output:
                        emitted_reply = final_output
                        yield {'token': final_output}
            else:
                verifier_passed = False
                response_ok = False
                if 'empty_response' not in safety_flags:
                    safety_flags.append('empty_response')
                fallback_text = (
                    'Вибачте, не вдалося сформувати відповідь — уточніть, будь ласка, запит '
                    f'або зверніться до оператора за номером {self._get_hotline()}.'
                )
                emitted_reply = fallback_text
                yield {'token': fallback_text}

            execution_trace.append(
                ExecutionTraceStep(
                    round=max(1, rounds_used),
                    phase='response',
                    summary=f'Відповідь надіслано клієнту ({len(emitted_reply.strip())} симв.)',
                    ok=response_ok,
                )
            )

            for mutation_event in pending_cart_mutations:
                yield mutation_event
            for payment_card_event in pending_payment_cards:
                yield payment_card_event

        latency_ms = round((time.monotonic() - start_time) * 1000, 1)
        reasoning_trace = '\n\n'.join(part for part in reasoning_parts if part)
        self.last_audit_log_id = await sync_to_async(
            self._record_audit_log, thread_sensitive=True
        )(
            session=session,
            model_used=active_model,
            fallback_used=fallback_used,
            reasoning_effort=self.reasoning_effort,
            rounds_used=rounds_used,
            usage_totals=usage_totals,
            latency_ms=int(round(latency_ms)),
            reasoning_trace=reasoning_trace,
            execution_trace=execution_trace,
            tools_invoked=tools_invoked_audit,
            verifier_passed=verifier_passed,
            verifier_corrections=verifier_corrections,
            safety_flags=safety_flags,
            user_message_id=user_message_id,
        )
        logger.info(
            'Gemini chat completed: model=%s fallback=%s rounds=%d latency_ms=%.1f '
            'tools_called=%s verifier_passed=%s usage=%s',
            active_model,
            fallback_used,
            rounds_used,
            latency_ms,
            tools_called,
            verifier_passed,
            json.dumps(usage_totals),
            extra={
                'model': active_model,
                'fallback_used': fallback_used,
                'rounds': rounds_used,
                'latency_ms': latency_ms,
                'tools_called': tools_called,
                'verifier_passed': verifier_passed,
                'verifier_corrections': verifier_corrections,
                'safety_flags': safety_flags,
                'usage': usage_totals,
            },
        )

    @staticmethod
    def _is_rate_limit_error(exc: Exception) -> bool:
        if hasattr(exc, 'status_code') and exc.status_code == 429:
            return True
        raw = getattr(exc, 'raw_response', None) or getattr(exc, 'http_res', None)
        if raw is not None and getattr(raw, 'status_code', None) == 429:
            return True
        return bool('429' in str(exc) and 'rate' in str(exc).lower())

    @staticmethod
    def _is_transient_network_error(exc: Exception) -> bool:
        return isinstance(
            exc,
            (TimeoutError, httpx.TimeoutException, httpx.ConnectError),
        )

    async def _call_with_retry(self, func, *args, **kwargs):
        for attempt in range(MAX_RETRIES + 1):
            try:
                return await func(*args, **kwargs)
            except Exception as exc:
                if self._is_rate_limit_error(exc) and attempt < MAX_RETRIES:
                    base_delay = RETRY_BASE_DELAY * (2 ** attempt)
                    jitter = _SYSTEM_RANDOM.uniform(0.0, base_delay * 0.5)
                    delay = base_delay + jitter
                    logger.warning(
                        'Rate-limited by Gemini API (attempt %d/%d). '
                        'Retrying in %.2fs…',
                        attempt + 1,
                        MAX_RETRIES,
                        delay,
                    )
                    await asyncio.sleep(delay)
                elif self._is_transient_network_error(exc) and attempt < 1:
                    delay = 0.6 + _SYSTEM_RANDOM.uniform(0.0, 0.4)
                    logger.warning(
                        'Transient network error from Gemini API (%s). Retrying in %.2fs…',
                        type(exc).__name__,
                        delay,
                    )
                    await asyncio.sleep(delay)
                else:
                    if getattr(exc, 'status_code', None) == 400:
                        logger.error(
                            'Gemini 400 request debug: %s',
                            [
                                (
                                    m.get('role'),
                                    len(m.get('content'))
                                    if isinstance(m.get('content'), list)
                                    else len(str(m.get('content') or '')),
                                    bool(m.get('tool_calls')),
                                )
                                for m in (kwargs.get('messages') or [])
                            ],
                        )
                    raise


MistralSupportAgent = GeminiSupportAgent
