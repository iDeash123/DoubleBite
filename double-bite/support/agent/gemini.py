import json
from collections.abc import Sequence
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import httpx

GEMINI_OPENAI_BASE_URL = 'https://generativelanguage.googleapis.com/v1beta/openai'
DEFAULT_IMAGE_ONLY_PROMPT = (
    'Клієнт надіслав(ла) фото без тексту. Розпізнай страву на зображенні.'
)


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
    def __init__(self, status_code: int, body: str):
        super().__init__(f'Gemini API error {status_code}: {body[:500]}')
        self.status_code = status_code
        self.body = body


def _to_ns(value: Any) -> Any:
    if isinstance(value, dict):
        return SimpleNamespace(**{k: _to_ns(v) for k, v in value.items()})
    if isinstance(value, list):
        return [_to_ns(v) for v in value]
    return value


class _GeminiStream:
    def __init__(self, response: httpx.Response):
        self._response = response

    def __aiter__(self):
        return self._iterate()

    async def _iterate(self):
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
    def __init__(self, client: httpx.AsyncClient, api_key: str):
        self._client = client
        self._api_key = api_key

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
        if reasoning_effort:
            body['reasoning_effort'] = reasoning_effort
        if temperature is not None:
            body['temperature'] = temperature
        if max_tokens is not None:
            body['max_tokens'] = max_tokens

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
        response = await self._client.send(request, stream=True)
        if response.status_code >= 400:
            try:
                text = (await response.aread()).decode('utf-8', 'replace')
            finally:
                await response.aclose()
            raise GeminiAPIError(response.status_code, text)
        return _GeminiStream(response)


class GeminiClient:
    def __init__(self, api_key: str, timeout_ms: int = 30000):
        self._api_key = api_key
        self._http = httpx.AsyncClient(timeout=timeout_ms / 1000)
        self.chat = _GeminiChat(self._http, api_key)

    async def __aenter__(self) -> 'GeminiClient':
        return self

    async def __aexit__(self, *exc_info) -> None:
        await self._http.aclose()
