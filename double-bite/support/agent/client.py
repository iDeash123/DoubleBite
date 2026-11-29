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

from asgiref.sync import sync_to_async
from config.constants import (
    DEFAULT_GEMINI_MAX_TOKENS,
    DEFAULT_GEMINI_MODEL,
    DEFAULT_GEMINI_REASONING_EFFORT,
    DEFAULT_GEMINI_TEMPERATURE,
    DEFAULT_GEMINI_TIMEOUT_MS,
    DEFAULT_RESTAURANT_HOTLINE,
)
from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist, SynchronousOnlyOperation
from django.db import DatabaseError
from django.http import HttpRequest

from support.cache import get_static_ai_prefix
from support.models import ChatSession

from .gemini import GeminiClient
from .tools import SUPPORT_AGENT_TOOLS, execute_agent_tool

logger = logging.getLogger('support')

MAX_RETRIES = 3
RETRY_BASE_DELAY = 2
DEFAULT_MAX_ROUNDS = 3
CART_MUTATION_TOOLS = frozenset({'add_to_cart', 'remove_from_cart', 'update_cart_quantity'})
INVALID_TOOL_ARGS_ERROR = 'Invalid tool arguments, expected JSON object'
_SYSTEM_RANDOM = secrets.SystemRandom()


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
    def __init__(
        self,
        api_key: str | None = None,
        model: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        timeout_ms: int | None = None,
        max_rounds: int = DEFAULT_MAX_ROUNDS,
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
        self.max_rounds = max(1, int(max_rounds))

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

    @classmethod
    def _build_dynamic_context(
        cls,
        request: HttpRequest | None,
        session: ChatSession | None = None,
    ) -> str:
        sections: list[str] = []
        cart_context = cls._get_cart_context(request)
        if cart_context:
            sections.append(cart_context)
        if not sections:
            return ''
        joined = '\n\n'.join(sections)
        return f'[КОНТЕКСТ ПОТОЧНОГО КЛІЄНТА]\n{joined}\n[/КОНТЕКСТ]'

    @staticmethod
    def _normalize_gemini_messages(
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
            content = str(msg.get('content', '') or '').strip()
            if not content:
                continue
            if len(messages) == 1 and role == 'assistant':
                continue
            if messages[-1]['role'] == role:
                prev = messages[-1]['content']
                messages[-1]['content'] = f'{prev}\n\n{content}' if prev else content
            else:
                messages.append({'role': role, 'content': content})

        cleaned_context = dynamic_context.strip()
        if cleaned_context:
            target_idx: int | None = None
            for idx in range(len(messages) - 1, 0, -1):
                if messages[idx]['role'] == 'user':
                    target_idx = idx
                    break
            if target_idx is not None:
                existing_text = messages[target_idx]['content']
                messages[target_idx]['content'] = f'{cleaned_context}\n\n{existing_text}'
            else:
                messages.append({'role': 'user', 'content': cleaned_context})
        return messages

    async def stream_chat_response(
        self,
        chat_history: list[dict[str, Any]],
        request: HttpRequest | None = None,
        session: ChatSession | None = None,
    ) -> AsyncGenerator[dict[str, Any], None]:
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

        static_prefix = await sync_to_async(
            get_static_ai_prefix, thread_sensitive=True
        )()
        dynamic_context = await sync_to_async(
            self._build_dynamic_context, thread_sensitive=True
        )(request, session)
        messages = self._normalize_gemini_messages(
            static_prefix,
            chat_history,
            dynamic_context=dynamic_context,
        )

        try:
            async for chunk in self._stream_gemini(messages, request, session):
                yield chunk
            return
        except Exception:
            logger.exception('Gemini API error')

        yield {
            'error': (
                'Вибачте, асистент тимчасово недоступний. '
                'Будь ласка, спробуйте через хвилину або зверніться '
                f'за телефоном: {hotline}.'
            )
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

    async def _stream_gemini(
        self,
        messages: list[dict[str, Any]],
        request: HttpRequest | None,
        session: ChatSession | None,
    ) -> AsyncGenerator[dict[str, Any], None]:
        start_time = time.monotonic()
        rounds_used = 0
        tools_called: list[str] = []
        usage_totals = {
            'prompt_tokens': 0,
            'cached_tokens': 0,
            'completion_tokens': 0,
            'total_tokens': 0,
        }
        pending_cart_mutations: list[dict[str, Any]] = []
        pending_tool_calls = False
        hotline = self._get_hotline()

        async with GeminiClient(api_key=self.api_key, timeout_ms=self.timeout_ms) as client:
            for _round_idx in range(self.max_rounds):
                rounds_used += 1
                stream = await self._call_with_retry(
                    client.chat.stream_async,
                    model=self.model,
                    messages=messages,
                    tools=SUPPORT_AGENT_TOOLS,
                    temperature=self.temperature,
                    max_tokens=self.max_tokens,
                    timeout_ms=self.timeout_ms,
                    reasoning_effort=self.reasoning_effort,
                )
                round_text_parts: list[str] = []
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
                        delta = getattr(choices[0], 'delta', None)
                        if delta is None:
                            continue

                        text = self._extract_delta_text(getattr(delta, 'content', None))
                        if text:
                            round_text_parts.append(text)
                            yield {'token': text}

                        delta_tool_calls = getattr(delta, 'tool_calls', None)
                        if isinstance(delta_tool_calls, (list, tuple)):
                            self._accumulate_tool_calls(
                                delta_tool_calls,
                                tool_calls_by_index,
                                rounds_used,
                            )
                finally:
                    await self._close_stream(stream)

                for key in usage_totals:
                    usage_totals[key] += round_usage[key]

                if not tool_calls_by_index:
                    pending_tool_calls = False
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
                    else:
                        tools_called.append(fn_name)
                        tool_res = await sync_to_async(
                            execute_agent_tool, thread_sensitive=True
                        )(
                            fn_name,
                            parsed_args,
                            request=request,
                            session=session,
                        )

                        if fn_name == 'escalate_to_operator' and 'error' not in tool_res:
                            yield {
                                'escalated': True,
                                'ticket_id': tool_res.get('ticket_id'),
                                'support_phone': tool_res.get(
                                    'support_phone', hotline
                                ),
                            }

                        if (
                            fn_name in CART_MUTATION_TOOLS
                            and tool_res.get('success')
                        ):
                            pending_cart_mutations.append({
                                'cart_mutation': True,
                                'cart_items_count': tool_res.get(
                                    'cart_items_count', 0
                                ),
                                'total_amount': tool_res.get('total_amount', 0.0),
                                'action': tool_res.get('action'),
                                'dish_id': tool_res.get('dish_id'),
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
                final_stream = await self._call_with_retry(
                    client.chat.stream_async,
                    model=self.model,
                    messages=messages,
                    temperature=self.temperature,
                    max_tokens=self.max_tokens,
                    timeout_ms=self.timeout_ms,
                    reasoning_effort=self.reasoning_effort,
                )
                final_usage = {
                    'prompt_tokens': 0,
                    'cached_tokens': 0,
                    'completion_tokens': 0,
                    'total_tokens': 0,
                }
                try:
                    async for chunk in final_stream:
                        data = getattr(chunk, 'data', None)
                        if data is None:
                            continue
                        self._update_round_usage(data, final_usage)
                        choices = getattr(data, 'choices', None)
                        if not choices:
                            continue
                        delta = getattr(choices[0], 'delta', None)
                        if delta is None:
                            continue
                        text = self._extract_delta_text(getattr(delta, 'content', None))
                        if text:
                            yield {'token': text}
                finally:
                    await self._close_stream(final_stream)

                for key in usage_totals:
                    usage_totals[key] += final_usage[key]

            for mutation_event in pending_cart_mutations:
                yield mutation_event

        latency_ms = round((time.monotonic() - start_time) * 1000, 1)
        logger.info(
            'Gemini chat completed: model=%s rounds=%d latency_ms=%.1f '
            'tools_called=%s usage=%s',
            self.model,
            rounds_used,
            latency_ms,
            tools_called,
            json.dumps(usage_totals),
            extra={
                'model': self.model,
                'rounds': rounds_used,
                'latency_ms': latency_ms,
                'tools_called': tools_called,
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
                else:
                    if getattr(exc, 'status_code', None) == 400:
                        logger.error(
                            'Gemini 400 request debug: %s',
                            [
                                (m.get('role'), len(str(m.get('content') or '')), bool(m.get('tool_calls')))
                                for m in (kwargs.get('messages') or [])
                            ],
                        )
                    raise


MistralSupportAgent = GeminiSupportAgent
