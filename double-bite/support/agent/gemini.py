import json
import logging
import pickle
import re
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import httpx
from config.constants import (
    DEFAULT_GEMINI_CIRCUIT_BREAKER_COOLDOWN_SEC,
    DEFAULT_GEMINI_CIRCUIT_BREAKER_THRESHOLD,
)
from django.conf import settings
from django.core.cache import cache
from redis.exceptions import RedisError

logger = logging.getLogger('support')

_CIRCUIT_BREAKER_CACHE_ERRORS = (
    RedisError,
    OSError,
    TimeoutError,
    ValueError,
    TypeError,
    RuntimeError,
    EOFError,
    pickle.PickleError,
)

GEMINI_OPENAI_BASE_URL = 'https://generativelanguage.googleapis.com/v1beta/openai'
DEFAULT_IMAGE_ONLY_PROMPT = (
    'Клієнт надіслав(ла) фото без тексту. Розпізнай страву на зображенні.'
)
CIRCUIT_BREAKER_FAILURES_KEY = 'support:ai:cb:failures'
CIRCUIT_BREAKER_STATE_KEY = 'support:ai:cb:state'
CIRCUIT_BREAKER_FAILURES_TTL_SEC = 300
CB_STATE_CLOSED = 'CLOSED'
CB_STATE_OPEN = 'OPEN'
CB_STATE_HALF_OPEN = 'HALF_OPEN'
_REASONING_PART_TYPES = frozenset({'thinking', 'reasoning', 'thought'})
_INLINE_THOUGHT_RE = re.compile(
    r'<thought>(.*?)(?:</thought>|\Z)',
    re.DOTALL | re.IGNORECASE,
)


def extract_inline_thought_blocks(text: str) -> tuple[str, str]:
    raw = str(text or '')
    if '<thought>' not in raw.lower():
        return raw, ''
    thoughts: list[str] = []

    def _collect(match: re.Match[str]) -> str:
        inner = str(match.group(1) or '').strip()
        if inner:
            thoughts.append(inner)
        return ''

    cleaned = _INLINE_THOUGHT_RE.sub(_collect, raw).lstrip()
    return cleaned, '\n\n'.join(thoughts)


@dataclass(frozen=True)
class GeminiUsage:
    prompt_tokens: int = 0
    cached_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


def build_multimodal_user_content(
    text: str,
    image_data_urls: Sequence[str],
) -> str | list[dict[str, Any]]:
    cleaned_urls = [
        str(url).strip()
        for url in image_data_urls
        if isinstance(url, str) and str(url).strip().startswith('data:image/')
    ]
    cleaned_text = str(text or '').strip()
    if not cleaned_urls:
        return cleaned_text
    effective_text = cleaned_text or DEFAULT_IMAGE_ONLY_PROMPT
    parts: list[dict[str, Any]] = [{'type': 'text', 'text': effective_text}]
    for data_url in cleaned_urls:
        parts.append({
            'type': 'image_url',
            'image_url': {'url': data_url},
        })
    return parts


def _extract_attachment_data_urls(raw_attachments: Any) -> list[str]:
    if not isinstance(raw_attachments, list):
        return []
    data_urls: list[str] = []
    for entry in raw_attachments:
        if isinstance(entry, str) and entry.strip().startswith('data:image/'):
            data_urls.append(entry.strip())
        elif isinstance(entry, dict):
            candidate = entry.get('data_url') or entry.get('url') or ''
            if isinstance(candidate, str) and candidate.strip().startswith('data:image/'):
                data_urls.append(candidate.strip())
    return data_urls


def message_contains_images(message: dict[str, Any]) -> bool:
    content = message.get('content')
    if isinstance(content, list):
        for part in content:
            if isinstance(part, dict) and part.get('type') == 'image_url':
                img_obj = part.get('image_url')
                url = img_obj.get('url') if isinstance(img_obj, dict) else img_obj
                if isinstance(url, str) and url.strip().startswith('data:image/'):
                    return True
    return bool(_extract_attachment_data_urls(message.get('attachments')))


def messages_contain_images(messages: Sequence[dict[str, Any]]) -> bool:
    return any(
        isinstance(msg, dict) and message_contains_images(msg) for msg in messages
    )


def resolve_gemini_model(
    default_model: str,
    *,
    vision_model: str = '',
    messages: Sequence[dict[str, Any]] | None = None,
) -> str:
    cleaned_vision = str(vision_model or '').strip()
    if cleaned_vision and messages and messages_contain_images(messages):
        return cleaned_vision
    return default_model


def _normalize_outgoing_messages(
    messages: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        item = dict(msg)
        raw_attachments = item.pop('attachments', None)
        data_urls = _extract_attachment_data_urls(raw_attachments)
        if data_urls:
            content = item.get('content')
            if isinstance(content, list):
                parts = list(content)
                for url in data_urls:
                    parts.append({'type': 'image_url', 'image_url': {'url': url}})
                item['content'] = parts
            else:
                item['content'] = build_multimodal_user_content(
                    str(content or ''),
                    data_urls,
                )
        normalized.append(item)
    return normalized


class GeminiAPIError(Exception):
    def __init__(self, status_code: int, body: str) -> None:
        super().__init__(f'Gemini API error {status_code}: {body[:500]}')
        self.status_code = status_code
        self.body = body


def is_circuit_breaker_error(exc: Exception) -> bool:
    if isinstance(exc, GeminiAPIError):
        return exc.status_code == 429 or exc.status_code >= 500
    status_code = getattr(exc, 'status_code', None)
    if isinstance(status_code, int) and not isinstance(status_code, bool):
        return status_code == 429 or status_code >= 500
    return isinstance(exc, (TimeoutError, httpx.HTTPError, OSError))


class GeminiCircuitBreaker:
    @staticmethod
    def get_threshold() -> int:
        raw = getattr(
            settings,
            'GEMINI_CIRCUIT_BREAKER_THRESHOLD',
            DEFAULT_GEMINI_CIRCUIT_BREAKER_THRESHOLD,
        )
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return DEFAULT_GEMINI_CIRCUIT_BREAKER_THRESHOLD
        return max(1, value)

    @staticmethod
    def get_cooldown_sec() -> int:
        raw = getattr(
            settings,
            'GEMINI_CIRCUIT_BREAKER_COOLDOWN_SEC',
            DEFAULT_GEMINI_CIRCUIT_BREAKER_COOLDOWN_SEC,
        )
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return DEFAULT_GEMINI_CIRCUIT_BREAKER_COOLDOWN_SEC
        return max(1, value)

    @classmethod
    def get_failure_count(cls) -> int:
        try:
            raw = cache.get(CIRCUIT_BREAKER_FAILURES_KEY)
            if raw is None or isinstance(raw, bool):
                return 0
            return max(0, int(raw))
        except _CIRCUIT_BREAKER_CACHE_ERRORS as exc:
            logger.warning('Circuit breaker cache read failed: %s', exc)
            return 0

    @classmethod
    def get_state(cls) -> str:
        try:
            raw_state = cache.get(CIRCUIT_BREAKER_STATE_KEY)
            if raw_state == CB_STATE_OPEN:
                return CB_STATE_OPEN
            if raw_state == CB_STATE_HALF_OPEN:
                return CB_STATE_HALF_OPEN
            failures = cls.get_failure_count()
            if failures >= cls.get_threshold():
                return CB_STATE_HALF_OPEN
            return CB_STATE_CLOSED
        except _CIRCUIT_BREAKER_CACHE_ERRORS as exc:
            logger.warning('Circuit breaker state read failed: %s', exc)
            return CB_STATE_CLOSED

    @classmethod
    def is_open(cls) -> bool:
        return cls.get_state() == CB_STATE_OPEN

    @classmethod
    def record_success(cls) -> None:
        try:
            cache.delete(CIRCUIT_BREAKER_FAILURES_KEY)
            cache.delete(CIRCUIT_BREAKER_STATE_KEY)
        except _CIRCUIT_BREAKER_CACHE_ERRORS as exc:
            logger.warning('Circuit breaker reset on success failed: %s', exc)

    @classmethod
    def record_failure(cls) -> str:
        threshold = cls.get_threshold()
        cooldown = cls.get_cooldown_sec()
        failures_ttl = max(CIRCUIT_BREAKER_FAILURES_TTL_SEC, cooldown * 2)
        try:
            cache.add(CIRCUIT_BREAKER_FAILURES_KEY, 0, timeout=failures_ttl)
            try:
                failures = int(cache.incr(CIRCUIT_BREAKER_FAILURES_KEY))
            except (ValueError, TypeError):
                failures = cls.get_failure_count() + 1
                cache.set(CIRCUIT_BREAKER_FAILURES_KEY, failures, timeout=failures_ttl)
            if failures >= threshold:
                cache.set(CIRCUIT_BREAKER_STATE_KEY, CB_STATE_OPEN, timeout=cooldown)
                return CB_STATE_OPEN
            return CB_STATE_CLOSED
        except _CIRCUIT_BREAKER_CACHE_ERRORS as exc:
            logger.warning('Circuit breaker record_failure failed: %s', exc)
            return CB_STATE_CLOSED

    @classmethod
    def reset(cls) -> None:
        cls.record_success()


def _extract_text_from_reasoning_value(raw: Any) -> str:
    if raw is None or isinstance(raw, bool):
        return ''
    if isinstance(raw, str):
        return raw
    if isinstance(raw, dict):
        for key in ('text', 'thought', 'reasoning', 'content'):
            val = raw.get(key)
            if isinstance(val, str) and val:
                return val
        return ''
    if isinstance(raw, (list, tuple)):
        parts: list[str] = []
        for item in raw:
            extracted = _extract_text_from_reasoning_value(item)
            if extracted:
                parts.append(extracted)
        return ''.join(parts)
    for attr in ('text', 'thought', 'reasoning', 'content'):
        val = getattr(raw, attr, None)
        if isinstance(val, str) and val:
            return val
    return ''


def extract_delta_reasoning(delta: Any) -> str:
    if delta is None:
        return ''
    is_dict = isinstance(delta, dict)
    chunks: list[str] = []

    for field_name in ('reasoning', 'reasoning_content'):
        raw_val = delta.get(field_name) if is_dict else getattr(delta, field_name, None)
        text = _extract_text_from_reasoning_value(raw_val)
        if text:
            chunks.append(text)

    extra = delta.get('extra_content') if is_dict else getattr(delta, 'extra_content', None)
    if extra is not None:
        extra_is_dict = isinstance(extra, dict)
        google_obj = extra.get('google') if extra_is_dict else getattr(extra, 'google', None)
        if google_obj is not None:
            g_is_dict = isinstance(google_obj, dict)
            for key in ('thought', 'thoughts', 'reasoning'):
                val = google_obj.get(key) if g_is_dict else getattr(google_obj, key, None)
                text = _extract_text_from_reasoning_value(val)
                if text:
                    chunks.append(text)
        direct_thought = extra.get('thought') if extra_is_dict else getattr(extra, 'thought', None)
        text = _extract_text_from_reasoning_value(direct_thought)
        if text:
            chunks.append(text)

    content = delta.get('content') if is_dict else getattr(delta, 'content', None)
    if isinstance(content, (list, tuple)):
        for part in content:
            if isinstance(part, dict):
                part_type = str(part.get('type') or '').lower()
                if part_type in _REASONING_PART_TYPES or part.get('thought') is True:
                    txt = _extract_text_from_reasoning_value(part.get('text') or part.get('thought'))
                    if txt:
                        chunks.append(txt)
            else:
                part_type = str(getattr(part, 'type', '') or '').lower()
                is_thought_flag = getattr(part, 'thought', None) is True
                if part_type in _REASONING_PART_TYPES or is_thought_flag:
                    txt = _extract_text_from_reasoning_value(
                        getattr(part, 'text', None) or getattr(part, 'thought', None)
                    )
                    if txt:
                        chunks.append(txt)

    return ''.join(chunks)


def _to_ns(value: Any) -> Any:
    if isinstance(value, dict):
        return SimpleNamespace(**{k: _to_ns(v) for k, v in value.items()})
    if isinstance(value, list):
        return [_to_ns(v) for v in value]
    return value


class _GeminiStream:
    def __init__(self, response: httpx.Response) -> None:
        self._response = response

    def __aiter__(self) -> AsyncIterator[SimpleNamespace]:
        return self._iterate()

    async def _iterate(self) -> AsyncIterator[SimpleNamespace]:
        async for line in self._response.aiter_lines():
            line = line.strip()
            if not line.startswith('data:'):
                continue
            payload = line[5:].strip()
            if not payload:
                continue
            if payload == '[DONE]':
                break
            try:
                parsed = json.loads(payload)
            except json.JSONDecodeError:
                continue
            yield SimpleNamespace(data=_to_ns(parsed))

    async def close(self) -> None:
        await self._response.aclose()


class _GeminiChat:
    def __init__(self, client: httpx.AsyncClient, api_key: str) -> None:
        self._client = client
        self._api_key = api_key

    async def _send_stream_request(
        self,
        body: dict[str, Any],
        timeout_ms: int | None,
    ) -> httpx.Response:
        req_kwargs: dict[str, Any] = {
            'json': body,
            'headers': {'Authorization': f'Bearer {self._api_key}'},
        }
        if timeout_ms is not None and timeout_ms > 0:
            req_kwargs['timeout'] = timeout_ms / 1000
        request = self._client.build_request(
            'POST',
            f'{GEMINI_OPENAI_BASE_URL}/chat/completions',
            **req_kwargs,
        )
        return await self._client.send(request, stream=True)

    async def stream_async(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        timeout_ms: int | None = None,
        reasoning_effort: str | None = None,
        vision_model: str | None = None,
        include_thoughts: bool | None = None,
    ) -> _GeminiStream:
        outgoing_messages = _normalize_outgoing_messages(messages)
        resolved_model = resolve_gemini_model(
            model,
            vision_model=vision_model or '',
            messages=outgoing_messages,
        )
        body: dict[str, Any] = {
            'model': resolved_model,
            'messages': outgoing_messages,
            'stream': True,
            'stream_options': {'include_usage': True},
        }
        if tools:
            body['tools'] = tools
            body['tool_choice'] = 'auto'
        cleaned_effort = str(reasoning_effort or '').strip()
        should_include_thoughts = bool(include_thoughts)
        if (
            should_include_thoughts
            and cleaned_effort
            and cleaned_effort.lower() != 'none'
        ):
            body['extra_body'] = {
                'google': {
                    'thinking_config': {
                        'thinking_level': cleaned_effort.lower(),
                        'include_thoughts': True,
                    },
                },
            }
        elif cleaned_effort:
            body['reasoning_effort'] = cleaned_effort
        if temperature is not None:
            body['temperature'] = temperature
        if max_tokens is not None:
            body['max_tokens'] = max_tokens

        response = await self._send_stream_request(body, timeout_ms)
        if response.status_code == 400 and 'extra_body' in body:
            try:
                first_err = (await response.aread()).decode('utf-8', 'replace')
            finally:
                await response.aclose()
            logger.warning(
                'Gemini endpoint rejected extra_body thinking_config (400): %s; retrying without extra_body.',
                first_err[:200],
            )
            fallback_body = dict(body)
            fallback_body.pop('extra_body', None)
            if cleaned_effort:
                fallback_body['reasoning_effort'] = cleaned_effort
            response = await self._send_stream_request(fallback_body, timeout_ms)

        if response.status_code >= 400:
            try:
                text = (await response.aread()).decode('utf-8', 'replace')
            finally:
                await response.aclose()
            raise GeminiAPIError(response.status_code, text)
        return _GeminiStream(response)


class GeminiClient:
    def __init__(self, api_key: str, timeout_ms: int = 30000) -> None:
        self._api_key = api_key
        self._http = httpx.AsyncClient(timeout=timeout_ms / 1000)
        self.chat = _GeminiChat(self._http, api_key)

    async def __aenter__(self) -> 'GeminiClient':
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        await self._http.aclose()
