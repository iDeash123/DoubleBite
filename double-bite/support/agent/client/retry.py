import asyncio
import inspect
import logging
import secrets
import sys
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from support.audit import ExecutionTraceStep

from ..gemini import (
    CB_STATE_OPEN,
    GeminiCircuitBreaker,
    extract_delta_reasoning,
    extract_inline_thought_blocks,
    is_circuit_breaker_error,
)
from .stream_parser import (
    accumulate_tool_calls,
    extract_delta_text,
    update_round_usage,
)

logger = logging.getLogger('support')

MAX_RETRIES = 3
RETRY_BASE_DELAY = 2
_SYSTEM_RANDOM = secrets.SystemRandom()


def resolve_client_pkg_attr(name: str, default: Any) -> Any:
    pkg = sys.modules.get('support.agent.client')
    if pkg is not None:
        return getattr(pkg, name, default)
    return default


def is_rate_limit_error(exc: Exception) -> bool:
    if hasattr(exc, 'status_code') and exc.status_code == 429:
        return True
    raw = getattr(exc, 'raw_response', None) or getattr(exc, 'http_res', None)
    if raw is not None and getattr(raw, 'status_code', None) == 429:
        return True
    return bool('429' in str(exc) and 'rate' in str(exc).lower())


def is_transient_network_error(exc: Exception) -> bool:
    return isinstance(
        exc,
        (TimeoutError, httpx.TimeoutException, httpx.ConnectError),
    )


async def close_stream(stream: Any) -> None:
    close_fn = getattr(stream, 'close', None)
    if callable(close_fn) and inspect.iscoroutinefunction(close_fn):
        await close_fn()


async def call_with_retry(
    func: Callable[..., Awaitable[Any]],
    *args: Any,
    **kwargs: Any,
) -> Any:
    for attempt in range(MAX_RETRIES + 1):
        try:
            return await func(*args, **kwargs)
        except Exception as exc:
            rng = resolve_client_pkg_attr('_SYSTEM_RANDOM', _SYSTEM_RANDOM)
            asyncio_mod = resolve_client_pkg_attr('asyncio', asyncio)
            if is_rate_limit_error(exc) and attempt < MAX_RETRIES:
                base_delay = RETRY_BASE_DELAY * (2 ** attempt)
                jitter = rng.uniform(0.0, base_delay * 0.5)
                delay = base_delay + jitter
                logger.warning(
                    'Rate-limited by Gemini API (attempt %d/%d). '
                    'Retrying in %.2fs…',
                    attempt + 1,
                    MAX_RETRIES,
                    delay,
                )
                await asyncio_mod.sleep(delay)
            elif is_transient_network_error(exc) and attempt < 1:
                delay = 0.6 + rng.uniform(0.0, 0.4)
                logger.warning(
                    'Transient network error from Gemini API (%s). Retrying in %.2fs…',
                    type(exc).__name__,
                    delay,
                )
                await asyncio_mod.sleep(delay)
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


async def run_single_stream_attempt(
    client: Any,
    *,
    model: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
    temperature: float,
    max_tokens: int,
    timeout_ms: int,
    reasoning_effort: str,
    include_thoughts: bool,
    round_num: int,
    collect_tool_calls: bool,
    call_with_retry_fn: Callable[..., Awaitable[Any]] = call_with_retry,
    close_stream_fn: Callable[[Any], Awaitable[None]] = close_stream,
) -> tuple[
    list[str],
    list[str],
    dict[int, dict[str, Any]],
    dict[str, int],
    str | None,
]:
    last_finish_reason: str | None = None
    req_kwargs: dict[str, Any] = {
        'model': model,
        'messages': messages,
        'temperature': temperature,
        'max_tokens': max_tokens,
        'timeout_ms': timeout_ms,
        'reasoning_effort': reasoning_effort,
        'include_thoughts': include_thoughts,
    }
    if tools is not None:
        req_kwargs['tools'] = tools

    stream = await call_with_retry_fn(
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
            update_round_usage(data, round_usage)
            choices = getattr(data, 'choices', None)
            if not choices:
                continue
            finish_reason = getattr(choices[0], 'finish_reason', None)
            if isinstance(finish_reason, str) and finish_reason.strip():
                last_finish_reason = finish_reason.strip().lower()
            delta = getattr(choices[0], 'delta', None)
            if delta is None:
                continue

            reasoning_piece = extract_delta_reasoning(delta)
            if reasoning_piece:
                round_reasoning_parts.append(reasoning_piece)

            text = extract_delta_text(getattr(delta, 'content', None))
            if text:
                round_text_parts.append(text)

            if collect_tool_calls:
                delta_tool_calls = getattr(delta, 'tool_calls', None)
                if isinstance(delta_tool_calls, (list, tuple)):
                    accumulate_tool_calls(
                        delta_tool_calls,
                        tool_calls_by_index,
                        round_num,
                    )
    finally:
        await close_stream_fn(stream)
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
        last_finish_reason,
    )


async def execute_stream_round(
    client: Any,
    *,
    primary_model: str,
    fallback_model: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
    temperature: float,
    round_num: int,
    collect_tool_calls: bool,
    execution_trace: list[ExecutionTraceStep],
    safety_flags: list[str],
    run_attempt_fn: Callable[..., Awaitable[Any]],
) -> tuple[
    list[str],
    list[str],
    dict[int, dict[str, Any]],
    dict[str, int],
    str,
    bool,
]:
    can_fallback = bool(fallback_model and fallback_model != primary_model)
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
                    f'{fallback_model}'
                ),
                ok=True,
            )
        )
        text_parts, reasoning_parts, tc_map, usage = await run_attempt_fn(
            client,
            model=fallback_model,
            messages=messages,
            tools=tools,
            temperature=temperature,
            round_num=round_num,
            collect_tool_calls=collect_tool_calls,
        )
        return (
            text_parts,
            reasoning_parts,
            tc_map,
            usage,
            fallback_model,
            True,
        )

    try:
        text_parts, reasoning_parts, tc_map, usage = await run_attempt_fn(
            client,
            model=primary_model,
            messages=messages,
            tools=tools,
            temperature=temperature,
            round_num=round_num,
            collect_tool_calls=collect_tool_calls,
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
                        f'{fallback_model}'
                    ),
                    ok=True,
                )
            )
            text_parts, reasoning_parts, tc_map, usage = await run_attempt_fn(
                client,
                model=fallback_model,
                messages=messages,
                tools=tools,
                temperature=temperature,
                round_num=round_num,
                collect_tool_calls=collect_tool_calls,
            )
            return (
                text_parts,
                reasoning_parts,
                tc_map,
                usage,
                fallback_model,
                True,
            )
        raise
