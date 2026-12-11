import json
from typing import Any

INVALID_TOOL_ARGS_ERROR = 'Invalid tool arguments, expected JSON object'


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


def summarize_tool_result(result: dict[str, Any]) -> str:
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


def extract_delta_text(content: Any) -> str:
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


def update_round_usage(data: Any, round_usage: dict[str, int]) -> None:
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


def accumulate_tool_calls(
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


def resolve_raw_tool_args(bucket: dict[str, Any]) -> Any:
    if bucket['has_raw_other']:
        return bucket['raw_other']
    if bucket['arg_dict'] is not None and not bucket['arg_parts']:
        return bucket['arg_dict']
    return ''.join(bucket['arg_parts'])


def parse_tool_arguments(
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


def build_assistant_tool_call_message(
    content: str,
    accumulated_calls: list[tuple[dict[str, Any], Any]],
) -> dict[str, Any]:
    serialized_calls: list[dict[str, Any]] = []
    for call_idx, (bucket, raw_args) in enumerate(accumulated_calls):
        parsed_args, parse_error = parse_tool_arguments(raw_args)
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
