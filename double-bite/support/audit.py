import contextlib
import contextvars
import logging
import re
import uuid
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from config.security import get_client_ip
from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist, SynchronousOnlyOperation
from django.db import DatabaseError

from support.models import AITurnAuditLog, ChatSession, StaffAuditLog

logger = logging.getLogger('support')

_SECRET_SETTINGS_KEYS = (
    'GEMINI_API_KEY',
    'STRIPE_SECRET_KEY',
    'STRIPE_WEBHOOK_SECRET',
    'TELEGRAM_BOT_TOKEN',
    'TELEGRAM_WEBHOOK_SECRET',
    'SECRET_KEY',
)

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r'Bearer\s+[A-Za-z0-9._\-]{12,}'),
    re.compile(r'AIza[0-9A-Za-z_\-]{20,}'),
    re.compile(r'sk_(?:live|test)_[0-9A-Za-z]{12,}'),
    re.compile(r'whsec_[0-9A-Za-z]{12,}'),
)

_MAX_REASONING_TRACE_CHARS = 32000

_staff_audit_actor_var: contextvars.ContextVar[Any] = contextvars.ContextVar(
    'staff_audit_actor',
    default=None,
)
_staff_audit_ip_var: contextvars.ContextVar[str] = contextvars.ContextVar(
    'staff_audit_ip',
    default='',
)


@dataclass(frozen=True)
class ExecutionTraceStep:
    round: int
    phase: str
    summary: str
    reasoning_text: str | None = None
    tool_name: str | None = None
    arguments: dict[str, Any] | None = None
    result_summary: str | None = None
    ok: bool | None = None
    duration_ms: int | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            'round': max(1, int(self.round)),
            'phase': str(self.phase or 'step')[:32],
            'summary': redact_secrets(str(self.summary or ''))[:500],
        }
        if self.reasoning_text is not None and str(self.reasoning_text).strip():
            payload['reasoning_text'] = redact_secrets(str(self.reasoning_text))[:4000]
        if self.tool_name is not None:
            payload['tool_name'] = str(self.tool_name)[:80]
        if self.arguments is not None:
            payload['arguments'] = sanitize_audit_payload(self.arguments)
        if self.result_summary is not None:
            payload['result_summary'] = redact_secrets(str(self.result_summary))[:500]
        if self.ok is not None:
            payload['ok'] = bool(self.ok)
        if self.duration_ms is not None:
            payload['duration_ms'] = max(0, int(self.duration_ms))
        return payload


def redact_secrets(text: str) -> str:
    cleaned = str(text or '')
    if not cleaned:
        return ''
    for key in _SECRET_SETTINGS_KEYS:
        secret_val = str(getattr(settings, key, '') or '').strip()
        if len(secret_val) >= 8 and secret_val in cleaned:
            cleaned = cleaned.replace(secret_val, '[REDACTED]')
    for pattern in _SECRET_PATTERNS:
        cleaned = pattern.sub('[REDACTED]', cleaned)
    return cleaned


def sanitize_audit_payload(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, dict):
        return {
            str(k): sanitize_audit_payload(v)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple, set)):
        return [sanitize_audit_payload(item) for item in value]
    return redact_secrets(str(value))


def extract_actor_role(actor: Any) -> str:
    if actor is None:
        return ''
    role = str(getattr(actor, 'role', '') or '').strip()
    if role:
        return role[:32]
    if getattr(actor, 'is_superuser', False):
        return 'SUPERUSER'
    if getattr(actor, 'is_staff', False):
        return 'STAFF'
    return ''


def build_model_snapshot(
    instance: Any,
    fields: Sequence[str],
) -> dict[str, Any]:
    snapshot: dict[str, Any] = {}
    for field_name in fields:
        snapshot[field_name] = sanitize_audit_payload(getattr(instance, field_name, None))
    return snapshot


@contextlib.contextmanager
def staff_audit_context(
    actor: Any = None,
    ip_address: str = '',
    request: Any = None,
) -> Iterator[None]:
    resolved_actor = actor
    resolved_ip = str(ip_address or '').strip()
    if request is not None:
        if resolved_actor is None:
            req_user = getattr(request, 'user', None)
            if req_user is not None and getattr(req_user, 'is_authenticated', False):
                resolved_actor = req_user
        if not resolved_ip:
            resolved_ip = str(get_client_ip(request) or '').strip()

    actor_token = _staff_audit_actor_var.set(resolved_actor)
    ip_token = _staff_audit_ip_var.set(resolved_ip)
    try:
        yield
    finally:
        _staff_audit_actor_var.reset(actor_token)
        _staff_audit_ip_var.reset(ip_token)


def get_staff_audit_context() -> tuple[Any, str]:
    return _staff_audit_actor_var.get(), _staff_audit_ip_var.get()


def record_ai_turn_audit(
    *,
    session: ChatSession | None,
    model_used: str,
    fallback_used: bool = False,
    reasoning_effort: str = '',
    rounds_used: int = 1,
    usage_totals: dict[str, int] | None = None,
    latency_ms: int = 0,
    reasoning_trace: str = '',
    execution_trace: Sequence[ExecutionTraceStep | dict[str, Any]] = (),
    tools_invoked: Sequence[dict[str, Any]] = (),
    verifier_passed: bool = True,
    verifier_corrections: Sequence[str] = (),
    safety_flags: Sequence[str] = (),
    user_message_id: int | None = None,
    assistant_message_id: int | None = None,
) -> AITurnAuditLog | None:
    if session is None or session.pk is None:
        return None
    totals = usage_totals or {}
    serialized_trace: list[dict[str, Any]] = []
    for step in execution_trace:
        if isinstance(step, ExecutionTraceStep):
            serialized_trace.append(step.to_dict())
        elif isinstance(step, dict):
            serialized_trace.append(sanitize_audit_payload(step))

    safe_reasoning = redact_secrets(str(reasoning_trace or '')).strip()[
        :_MAX_REASONING_TRACE_CHARS
    ]
    safe_tools = [
        sanitize_audit_payload(entry)
        for entry in tools_invoked
        if isinstance(entry, dict)
    ]
    safe_corrections = [redact_secrets(str(c)) for c in verifier_corrections if c]
    safe_flags = list(dict.fromkeys(str(f) for f in safety_flags if f))

    try:
        if not ChatSession.objects.filter(pk=session.pk).exists():
            return None
        return AITurnAuditLog.objects.create(
            session=session,
            user_message_id=user_message_id,
            assistant_message_id=assistant_message_id,
            model_used=str(model_used or '')[:100],
            fallback_used=bool(fallback_used),
            reasoning_effort=str(reasoning_effort or '')[:32],
            rounds_used=max(1, int(rounds_used)),
            prompt_tokens=max(0, int(totals.get('prompt_tokens', 0))),
            cached_tokens=max(0, int(totals.get('cached_tokens', 0))),
            completion_tokens=max(0, int(totals.get('completion_tokens', 0))),
            latency_ms=max(0, int(latency_ms)),
            reasoning_trace=safe_reasoning,
            execution_trace=serialized_trace,
            tools_invoked=safe_tools,
            verifier_passed=bool(verifier_passed),
            verifier_corrections=safe_corrections,
            safety_flags=safe_flags,
        )
    except (DatabaseError, ObjectDoesNotExist, SynchronousOnlyOperation) as exc:
        logger.warning('Failed to persist AITurnAuditLog: %s', exc)
        return None


def link_ai_turn_audit_messages(
    audit_log_id: int | None,
    *,
    user_message_id: int | None = None,
    assistant_message_id: int | None = None,
) -> None:
    if not audit_log_id:
        return
    updates: dict[str, Any] = {}
    if user_message_id is not None:
        updates['user_message_id'] = user_message_id
    if assistant_message_id is not None:
        updates['assistant_message_id'] = assistant_message_id
    if not updates:
        return
    try:
        AITurnAuditLog.objects.filter(pk=audit_log_id).update(**updates)
    except (DatabaseError, ObjectDoesNotExist, SynchronousOnlyOperation) as exc:
        logger.warning('Failed to link messages on AITurnAuditLog %s: %s', audit_log_id, exc)


def record_staff_audit(
    *,
    domain: str,
    action: str,
    target_model: str,
    target_id: Any,
    actor: Any = None,
    actor_role: str = '',
    before_state: dict[str, Any] | None = None,
    after_state: dict[str, Any] | None = None,
    ip_address: str = '',
    request: Any = None,
) -> StaffAuditLog | None:
    ctx_actor, ctx_ip = get_staff_audit_context()
    resolved_actor = actor
    resolved_ip = str(ip_address or '').strip()

    if request is not None:
        if resolved_actor is None:
            req_user = getattr(request, 'user', None)
            if req_user is not None and getattr(req_user, 'is_authenticated', False):
                resolved_actor = req_user
        if not resolved_ip:
            resolved_ip = str(get_client_ip(request) or '').strip()

    if resolved_actor is None:
        resolved_actor = ctx_actor
    if not resolved_ip:
        resolved_ip = ctx_ip

    if resolved_actor is not None and not getattr(resolved_actor, 'pk', None):
        resolved_actor = None

    resolved_role = str(actor_role or '').strip() or extract_actor_role(resolved_actor)
    safe_before = sanitize_audit_payload(before_state) if before_state is not None else None
    safe_after = sanitize_audit_payload(after_state) if after_state is not None else None

    try:
        return StaffAuditLog.objects.create(
            actor=resolved_actor,
            actor_role=resolved_role[:32],
            domain=str(domain)[:24],
            action=str(action)[:48],
            target_model=str(target_model)[:64],
            target_id=str(target_id)[:64],
            before_state=safe_before,
            after_state=safe_after,
            ip_address=resolved_ip[:64],
        )
    except (DatabaseError, ObjectDoesNotExist, SynchronousOnlyOperation) as exc:
        logger.warning('Failed to persist StaffAuditLog (%s:%s): %s', domain, action, exc)
        return None
