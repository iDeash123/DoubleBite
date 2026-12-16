import json
import logging
import os
import re
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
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
)
from django.conf import settings
from django.http import HttpRequest

from support.audit import ExecutionTraceStep, record_ai_turn_audit, redact_secrets
from support.cache import get_static_ai_prefix
from support.memory import (
    compress_session_history_async,
    extract_and_persist_customer_preferences,
    trim_history_after_compression,
)
from support.models import ChatSession

from ..gemini import (
    GeminiAPIError,
    GeminiCircuitBreaker,
    GeminiClient,
    resolve_gemini_model,
)
from ..prompts import build_provocation_reply, classify_provocation_or_offtopic
from ..tools import SUPPORT_AGENT_TOOLS, execute_agent_tool
from ..verifier import ResponseVerifier, TurnFactLedger, build_turn_fact_ledger_from_db
from .context import (
    build_dynamic_context,
    extract_latest_user_text,
    extract_message_media,
    get_active_orders_context,
    get_cart_context,
    get_hotline,
    merge_message_contents,
    normalize_gemini_messages,
    prepend_context_to_content,
)
from .retry import (
    call_with_retry,
    close_stream,
    execute_stream_round,
    is_rate_limit_error,
    is_transient_network_error,
    resolve_client_pkg_attr,
    run_single_stream_attempt,
)
from .stream_parser import (
    INVALID_TOOL_ARGS_ERROR,
    accumulate_tool_calls,
    build_assistant_tool_call_message,
    extract_delta_text,
    parse_tool_arguments,
    resolve_raw_tool_args,
    summarize_tool_result,
    update_round_usage,
)

logger = logging.getLogger('support')

_THOUGHT_TAG_BLOCK_RE = re.compile(
    r'<\s*thought\b[^>]*>[\s\S]*?(?:<\s*/\s*thought\s*>|\Z)',
    re.IGNORECASE,
)
_ORPHAN_THOUGHT_CLOSE_RE = re.compile(r'<\s*/\s*thought\s*>', re.IGNORECASE)
_INTERNAL_PROMPT_MARKER_RE = re.compile(
    r'\[/?КОНТЕКСТ(?:\s+ПОТОЧНОГО\s+КЛІЄНТА)?\]|ПРАВИЛА\s+ТА\s+ОБМЕЖЕННЯ\s*\(КРИТИЧНО\s+ВАЖЛИВО\):?',
    re.IGNORECASE,
)


def sanitize_client_reply(text: str) -> str:
    cleaned = str(text or '')
    if not cleaned:
        return ''
    cleaned = _THOUGHT_TAG_BLOCK_RE.sub('', cleaned)
    cleaned = _ORPHAN_THOUGHT_CLOSE_RE.sub('', cleaned)
    cleaned = _INTERNAL_PROMPT_MARKER_RE.sub('', cleaned)
    cleaned = redact_secrets(cleaned)
    return cleaned.strip()

DEFAULT_MAX_ROUNDS = 3
CART_MUTATION_TOOLS = frozenset({'add_to_cart', 'remove_from_cart', 'update_cart_quantity'})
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
    ) -> None:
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
        return get_hotline()

    @staticmethod
    def _get_cart_context(request: HttpRequest | None) -> str:
        return get_cart_context(request)

    @staticmethod
    def _get_active_orders_context(
        request: HttpRequest | None,
        session: ChatSession | None = None,
    ) -> str:
        return get_active_orders_context(request, session)

    @classmethod
    def _build_dynamic_context(
        cls,
        request: HttpRequest | None,
        session: ChatSession | None = None,
    ) -> str:
        return build_dynamic_context(
            request,
            session,
            cart_context_fn=cls._get_cart_context,
            orders_context_fn=cls._get_active_orders_context,
        )

    @staticmethod
    def _extract_message_media(
        msg: dict[str, Any],
    ) -> tuple[str, list[str], list[int]]:
        return extract_message_media(msg)

    @staticmethod
    def _merge_message_contents(
        prev_content: str | list[dict[str, Any]],
        next_content: str | list[dict[str, Any]],
    ) -> str | list[dict[str, Any]]:
        return merge_message_contents(prev_content, next_content)

    @staticmethod
    def _prepend_context_to_content(
        existing: str | list[dict[str, Any]],
        context_text: str,
    ) -> str | list[dict[str, Any]]:
        return prepend_context_to_content(existing, context_text)

    @classmethod
    def _normalize_gemini_messages(
        cls,
        static_prefix: str,
        chat_history: list[dict[str, Any]],
        dynamic_context: str = '',
    ) -> list[dict[str, Any]]:
        return normalize_gemini_messages(
            static_prefix,
            chat_history,
            dynamic_context=dynamic_context,
        )

    @classmethod
    def _extract_latest_user_text(cls, chat_history: list[dict[str, Any]]) -> str:
        return extract_latest_user_text(chat_history)

    @staticmethod
    def _summarize_tool_result(result: dict[str, Any]) -> str:
        return summarize_tool_result(result)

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
        return extract_delta_text(content)

    @staticmethod
    def _update_round_usage(data: Any, round_usage: dict[str, int]) -> None:
        update_round_usage(data, round_usage)

    @staticmethod
    def _accumulate_tool_calls(
        delta_tool_calls: list[Any] | tuple[Any, ...],
        tool_calls_by_index: dict[int, dict[str, Any]],
        round_num: int,
    ) -> None:
        accumulate_tool_calls(delta_tool_calls, tool_calls_by_index, round_num)

    @staticmethod
    def _resolve_raw_tool_args(bucket: dict[str, Any]) -> Any:
        return resolve_raw_tool_args(bucket)

    @staticmethod
    def _parse_tool_arguments(
        args_raw: Any,
    ) -> tuple[dict[str, Any] | None, dict[str, str] | None]:
        return parse_tool_arguments(args_raw)

    @staticmethod
    def _build_assistant_tool_call_message(
        content: str,
        accumulated_calls: list[tuple[dict[str, Any], Any]],
    ) -> dict[str, Any]:
        return build_assistant_tool_call_message(content, accumulated_calls)

    @staticmethod
    async def _close_stream(stream: Any) -> None:
        await close_stream(stream)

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
        (
            round_text_parts,
            round_reasoning_parts,
            tool_calls_by_index,
            round_usage,
            last_finish_reason,
        ) = await run_single_stream_attempt(
            client,
            model=model,
            messages=messages,
            tools=tools,
            temperature=temperature,
            max_tokens=(
                max_tokens_override if max_tokens_override is not None else self.max_tokens
            ),
            timeout_ms=self.timeout_ms,
            reasoning_effort=(
                reasoning_effort_override
                if reasoning_effort_override is not None
                else self.reasoning_effort
            ),
            include_thoughts=(
                include_thoughts_override
                if include_thoughts_override is not None
                else self.include_thoughts
            ),
            round_num=round_num,
            collect_tool_calls=collect_tool_calls,
            call_with_retry_fn=self._call_with_retry,
            close_stream_fn=self._close_stream,
        )
        self._last_stream_finish_reason = last_finish_reason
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
        return await execute_stream_round(
            client,
            primary_model=primary_model,
            fallback_model=self.fallback_model,
            messages=messages,
            tools=tools,
            temperature=temperature,
            round_num=round_num,
            collect_tool_calls=collect_tool_calls,
            execution_trace=execution_trace,
            safety_flags=safety_flags,
            run_attempt_fn=self._run_single_stream_attempt,
        )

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

        client_cls = resolve_client_pkg_attr('GeminiClient', GeminiClient)
        tool_executor = resolve_client_pkg_attr('execute_agent_tool', execute_agent_tool)

        async with client_cls(api_key=self.api_key, timeout_ms=self.timeout_ms) as client:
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
                            tool_executor, thread_sensitive=True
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
                    sanitized_reply = sanitize_client_reply(raw_reply)
                    if sanitized_reply == raw_reply.strip():
                        emitted_reply = raw_reply
                        for part in final_text_parts:
                            yield {'token': part}
                    elif sanitized_reply:
                        if 'output_sanitized' not in safety_flags:
                            safety_flags.append('output_sanitized')
                        emitted_reply = sanitized_reply
                        yield {'token': sanitized_reply}
                    else:
                        verifier_passed = False
                        response_ok = False
                        if 'output_sanitized' not in safety_flags:
                            safety_flags.append('output_sanitized')
                        fallback_text = (
                            'Вибачте, не вдалося сформувати відповідь — уточніть, будь ласка, запит '
                            f'або зверніться до оператора за номером {self._get_hotline()}.'
                        )
                        emitted_reply = fallback_text
                        yield {'token': fallback_text}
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
                    safe_final = sanitize_client_reply(final_output)
                    if safe_final != str(final_output or '').strip() and 'output_sanitized' not in safety_flags:
                        safety_flags.append('output_sanitized')
                    if safe_final:
                        emitted_reply = safe_final
                        yield {'token': safe_final}
                    else:
                        response_ok = False
                        fallback_text = (
                            'Вибачте, не вдалося сформувати відповідь — уточніть, будь ласка, запит '
                            f'або зверніться до оператора за номером {self._get_hotline()}.'
                        )
                        emitted_reply = fallback_text
                        yield {'token': fallback_text}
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
        return is_rate_limit_error(exc)

    @staticmethod
    def _is_transient_network_error(exc: Exception) -> bool:
        return is_transient_network_error(exc)

    async def _call_with_retry(
        self,
        func: Callable[..., Awaitable[Any]],
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        return await call_with_retry(func, *args, **kwargs)


MistralSupportAgent = GeminiSupportAgent
