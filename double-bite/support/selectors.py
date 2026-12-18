import json
import logging
import re
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.exceptions import SynchronousOnlyOperation
from django.db import DatabaseError
from django.db.models import Count, F, Max, OuterRef, Q, Subquery, Value
from django.db.models.functions import Coalesce, Concat, Replace
from django.http import HttpRequest
from django.urls import reverse
from django.utils import timezone
from orders.codes import normalize_order_code, strip_order_code_separators
from orders.middleware import get_guest_token, get_pre_login_guest_token
from orders.models import Cart, Order, OrderStatus
from orders.selectors import find_order_by_code
from orders.services import CartService, CartSummary

from support.media import attachment_to_data_url, serialize_message_attachments
from support.models import (
    AITurnAuditLog,
    ChatAttachment,
    ChatMessage,
    ChatSession,
    ChatSessionStatus,
    FAQKnowledge,
    MessageRole,
    MessageSource,
    StaffAuditDomain,
    StaffAuditLog,
    SupportTicket,
    TicketStatus,
)
from support.realtime import resolve_message_sender, sanitize_structured_payload
from support.services.working_hours import (
    _get_authenticated_user,
    _get_candidate_guest_tokens,
    get_operator_display_name,
)

logger = logging.getLogger('support')
OPERATOR_HISTORY_PREFIX = '[Відповідь адміністратора ресторану]: '

_APOSTROPHES_RE = re.compile(r'[’ʼ`]')
_WORD_RE = re.compile(r"[0-9a-zа-яіїєґёъыэ']+")
_FAQ_STOPWORDS = frozenset({
    'яка', 'які', 'який', 'яке', 'що', 'як', 'чи', 'де', 'коли', 'скільки',
    'хто', 'чому', 'куди', 'звідки', 'ви', 'вас', 'вам', 'ваші', 'ваша', 'ваше',
    'ваш', 'на', 'у', 'в', 'з', 'із', 'зі', 'до', 'від', 'за', 'по', 'про',
    'для', 'при', 'під', 'над', 'без', 'та', 'і', 'й', 'або', 'але', 'не',
    'це', 'є', 'буде', 'можна', 'треба', 'потрібно', 'скажіть', 'підкажіть',
    'сколько', 'можно', 'ли', 'как', 'где', 'когда', 'какие', 'какая', 'какой',
    'что', 'есть', 'или', 'вы', 'ваши', 'can', 'how', 'the', 'and',
    'for', 'with',
})
_UKRAINIAN_SUFFIXES = (
    'енням', 'енню', 'ення', 'анням', 'анню', 'ання',
    'ості', 'істю', 'ість',
    'ами', 'ями', 'ою', 'ею', 'єю',
    'ої', 'ій', 'ий', 'их', 'им', 'ый', 'ая', 'ое', 'ые', 'ых', 'ым',
    'ом', 'ем', 'єм', 'ов',
    'ів', 'їв', 'ей', 'ень', 'ань',
    'ах', 'ях', 'ам', 'ям',
    'єте', 'ємо', 'ють', 'уть', 'ати', 'яти', 'ити', 'іти', 'ать', 'ить',
    'а', 'я', 'у', 'ю', 'и', 'і', 'ї', 'о', 'е', 'є', 'ы',
)

DESK_TABS = ('waiting', 'in_progress', 'ai', 'resolved')
_OPEN_TICKET_STATUSES = (TicketStatus.OPEN, TicketStatus.IN_PROGRESS)
_INT32_MAX = 2**31 - 1


def normalize_desk_tab(raw_tab: str | None) -> str:
    cleaned = (raw_tab or '').strip()
    return cleaned if cleaned in DESK_TABS else 'waiting'


def resolve_default_tab_for_session(session: ChatSession) -> str:
    if session.status == ChatSessionStatus.ACTIVE:
        return 'ai'
    if session.status == ChatSessionStatus.RESOLVED:
        return 'resolved'
    if session.assigned_operator_id is not None:
        return 'in_progress'
    return 'waiting'


def format_session_customer_name(session: ChatSession) -> str:
    if session.user is not None:
        full_name = str(session.user.get_full_name() or '').strip()
        return full_name or session.user.email
    token_preview = session.guest_token[:8] if session.guest_token else 'anon'
    return f'Гість ({token_preview})'


def format_waiting_duration(
    since: datetime | None,
    now: datetime | None = None,
) -> str:
    if since is None:
        return '—'
    current = timezone.now() if now is None else now
    delta_seconds = max(0, int((current - since).total_seconds()))
    minutes = delta_seconds // 60
    if minutes < 1:
        return 'щойно'
    if minutes < 60:
        return f'{minutes} хв'
    hours, rem_minutes = divmod(minutes, 60)
    if hours < 24:
        return f'{hours} год {rem_minutes} хв' if rem_minutes else f'{hours} год'
    days, rem_hours = divmod(hours, 24)
    return f'{days} д {rem_hours} год' if rem_hours else f'{days} д'


def _to_localtime(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return timezone.localtime(dt) if timezone.is_aware(dt) else dt


def _truncate_preview(text: str, limit: int = 90) -> str:
    normalized = ' '.join((text or '').split())
    if len(normalized) <= limit:
        return normalized
    return normalized[: limit - 1].rstrip() + '…'


@dataclass(frozen=True)
class DeskQueueItem:
    session: ChatSession
    session_uuid: str
    customer_name: str
    is_guest: bool
    ticket: SupportTicket | None
    ticket_id: int | None
    reason: str | None
    reason_display: str | None
    last_message_preview: str
    last_activity_at: datetime | None
    waiting_since: datetime | None
    waiting_label: str
    unread_count: int
    owner_label: str
    is_owned_by_me: bool
    is_active_selected: bool


@dataclass(frozen=True)
class DeskMessageView:
    id: int
    role: str
    sender: str
    sender_label: str
    operator_name: str | None
    source: str
    source_badge: str
    content: str
    created_at_str: str
    show_divider_before: bool
    attachments: tuple[dict[str, Any], ...] = ()
    ai_audit: dict[str, Any] | None = None


@dataclass(frozen=True)
class PastSessionSummary:
    session: ChatSession
    session_uuid: str
    date_label: str
    ticket: SupportTicket | None
    reason_display: str
    status_display: str
    message_count: int
    preview: str


def get_desk_tab_counts() -> dict[str, int]:
    counts = ChatSession.objects.aggregate(
        waiting=Count(
            'pk',
            filter=Q(
                status=ChatSessionStatus.ESCALATED,
                assigned_operator__isnull=True,
            ),
        ),
        in_progress=Count(
            'pk',
            filter=Q(
                status=ChatSessionStatus.ESCALATED,
                assigned_operator__isnull=False,
            ),
        ),
        ai=Count(
            'pk',
            filter=Q(status=ChatSessionStatus.ACTIVE),
        ),
        resolved=Count(
            'pk',
            filter=Q(status=ChatSessionStatus.RESOLVED),
        ),
    )
    return {
        'waiting': int(counts.get('waiting') or 0),
        'in_progress': int(counts.get('in_progress') or 0),
        'ai': int(counts.get('ai') or 0),
        'resolved': int(counts.get('resolved') or 0),
    }


def _apply_desk_search(qs: Any, query: str) -> Any:
    cleaned = (query or '').strip()
    if not cleaned:
        return qs

    qs = qs.annotate(
        _search_full_name=Concat(
            Coalesce('user__first_name', Value('')),
            Value(' '),
            Coalesce('user__last_name', Value('')),
        )
    )

    normalized_code = normalize_order_code(cleaned)
    compact_code = strip_order_code_separators(cleaned)
    order_code_q = Q(order_number__icontains=cleaned)
    if normalized_code and normalized_code.casefold() != cleaned.casefold():
        order_code_q |= Q(order_number__icontains=normalized_code)
    if compact_code:
        order_code_q |= Q(_compact_order_number__icontains=compact_code)

    annotated_orders = Order.objects.annotate(
        _compact_order_number=Replace('order_number', Value('-'), Value(''))
    )
    order_details_q = (
        order_code_q
        | Q(customer_phone__icontains=cleaned)
        | Q(customer_name__icontains=cleaned)
        | Q(customer_email__icontains=cleaned)
    )

    matching_order_ids = annotated_orders.filter(order_code_q).values('pk')
    matching_guest_orders = (
        annotated_orders.filter(user__isnull=True)
        .exclude(guest_token='')
        .filter(order_details_q)
        .values('guest_token')
    )
    matching_user_orders = (
        annotated_orders.filter(user__isnull=False)
        .filter(order_details_q)
        .values('user_id')
    )

    search_q = (
        Q(user__email__icontains=cleaned)
        | Q(user__first_name__icontains=cleaned)
        | Q(user__last_name__icontains=cleaned)
        | Q(user__isnull=False, _search_full_name__icontains=cleaned)
        | Q(user__phone__icontains=cleaned)
        | (Q(user__isnull=True) & ~Q(guest_token='') & Q(guest_token__icontains=cleaned))
        | (Q(user__isnull=True) & ~Q(guest_token='') & Q(guest_token__in=matching_guest_orders))
        | Q(escalation_reason__icontains=cleaned)
        | Q(tickets__customer_phone__icontains=cleaned)
        | Q(tickets__details__icontains=cleaned)
        | Q(tickets__order_id__in=matching_order_ids)
        | Q(created_orders__id__in=matching_order_ids)
        | Q(user_id__in=matching_user_orders)
        | Q(messages__content__icontains=cleaned)
    )
    if normalized_code and normalized_code.casefold() != cleaned.casefold():
        search_q |= Q(messages__content__icontains=normalized_code)

    numeric_part = cleaned.lstrip('#№').strip()
    if numeric_part.isascii() and numeric_part.isdigit():
        ticket_id = int(numeric_part)
        if 1 <= ticket_id <= _INT32_MAX:
            search_q |= Q(tickets__id=ticket_id)

    return qs.filter(search_q).distinct()


def get_desk_queue(
    *,
    tab: str = 'waiting',
    query: str = '',
    current_operator: Any = None,
    active_session_uuid: str | uuid.UUID | None = None,
) -> dict[str, Any]:
    normalized_tab = normalize_desk_tab(tab)
    cleaned_query = (query or '').strip()
    counts = get_desk_tab_counts()

    base_qs = ChatSession.objects.select_related('user', 'assigned_operator')
    if normalized_tab == 'waiting':
        open_ticket_created = Subquery(
            SupportTicket.objects.filter(
                session=OuterRef('pk'),
                status__in=_OPEN_TICKET_STATUSES,
            )
            .order_by('-created_at', '-id')
            .values('created_at')[:1]
        )
        qs = (
            base_qs.filter(
                status=ChatSessionStatus.ESCALATED,
                assigned_operator__isnull=True,
            )
            .annotate(
                waiting_anchor=Coalesce(
                    open_ticket_created,
                    'last_message_at',
                    'created_at',
                )
            )
            .order_by('waiting_anchor', 'created_at', 'pk')
        )
    elif normalized_tab == 'in_progress':
        qs = (
            base_qs.filter(
                status=ChatSessionStatus.ESCALATED,
                assigned_operator__isnull=False,
            )
            .annotate(
                activity_anchor=Coalesce(
                    'last_message_at',
                    'assigned_at',
                    'updated_at',
                    'created_at',
                )
            )
            .order_by('-activity_anchor', '-created_at', 'pk')
        )
    elif normalized_tab == 'ai':
        qs = (
            base_qs.filter(status=ChatSessionStatus.ACTIVE)
            .annotate(
                activity_anchor=Coalesce(
                    'last_message_at',
                    'updated_at',
                    'created_at',
                )
            )
            .order_by('-activity_anchor', '-created_at', 'pk')
        )
    else:
        qs = (
            base_qs.filter(status=ChatSessionStatus.RESOLVED)
            .annotate(
                activity_anchor=Coalesce(
                    'last_message_at',
                    'updated_at',
                    'created_at',
                )
            )
            .order_by('-activity_anchor', '-created_at', 'pk')
        )

    qs = _apply_desk_search(qs, cleaned_query)
    limit = 50 if normalized_tab == 'resolved' else 100
    sessions = list(qs[:limit])

    session_pks = [s.session_uuid for s in sessions]
    active_ticket_map: dict[uuid.UUID, SupportTicket] = {}
    latest_ticket_map: dict[uuid.UUID, SupportTicket] = {}
    last_msg_map: dict[uuid.UUID, ChatMessage] = {}
    unread_map: dict[uuid.UUID, int] = {}

    if session_pks:
        tickets = (
            SupportTicket.objects.filter(session_id__in=session_pks)
            .select_related('assigned_operator')
            .order_by('-created_at', '-id')
        )
        for t in tickets:
            if t.session_id not in latest_ticket_map:
                latest_ticket_map[t.session_id] = t
            if t.status in _OPEN_TICKET_STATUSES and t.session_id not in active_ticket_map:
                active_ticket_map[t.session_id] = t

        last_msg_ids = [
            row['last_id']
            for row in ChatMessage.objects.filter(session_id__in=session_pks)
            .exclude(role=MessageRole.TOOL)
            .values('session_id')
            .annotate(last_id=Max('id'))
            if row['last_id'] is not None
        ]
        if last_msg_ids:
            for msg in ChatMessage.objects.filter(id__in=last_msg_ids).prefetch_related(
                'attachments'
            ):
                last_msg_map[msg.session_id] = msg

        unread_rows = (
            ChatMessage.objects.filter(
                session_id__in=session_pks,
                role=MessageRole.USER,
                id__gt=F('session__operator_last_read_id'),
            )
            .values('session_id')
            .annotate(cnt=Count('id'))
        )
        for row in unread_rows:
            unread_map[row['session_id']] = int(row['cnt'] or 0)

    now = timezone.now()
    active_uuid_str = str(active_session_uuid) if active_session_uuid else ''
    current_op_id = getattr(current_operator, 'id', None)

    items: list[DeskQueueItem] = []
    for s in sessions:
        active_ticket = active_ticket_map.get(s.session_uuid)
        latest_ticket = latest_ticket_map.get(s.session_uuid)
        ticket = active_ticket or latest_ticket
        last_msg = last_msg_map.get(s.session_uuid)
        last_activity = _to_localtime(
            s.last_message_at or s.updated_at or s.created_at
        )
        waiting_since = (
            active_ticket.created_at
            if active_ticket is not None
            else (s.last_message_at or s.created_at)
        )
        is_owned_by_me = bool(
            current_op_id is not None and s.assigned_operator_id == current_op_id
        )
        if s.assigned_operator_id is None:
            owner_label = ''
        elif is_owned_by_me:
            owner_label = 'Ви'
        else:
            owner_label = get_operator_display_name(s.assigned_operator)

        unread_count = (
            unread_map.get(s.session_uuid, 0)
            if s.status == ChatSessionStatus.ESCALATED
            else 0
        )

        if last_msg is not None:
            preview_text = _truncate_preview(last_msg.content)
            if not preview_text and list(last_msg.attachments.all()):
                preview_text = 'Фото'
        else:
            preview_text = 'Немає повідомлень'

        items.append(
            DeskQueueItem(
                session=s,
                session_uuid=str(s.session_uuid),
                customer_name=format_session_customer_name(s),
                is_guest=s.user_id is None,
                ticket=ticket,
                ticket_id=ticket.id if ticket else None,
                reason=ticket.reason if ticket else None,
                reason_display=ticket.get_reason_display() if ticket else None,
                last_message_preview=preview_text,
                last_activity_at=last_activity,
                waiting_since=waiting_since,
                waiting_label=format_waiting_duration(waiting_since, now),
                unread_count=unread_count,
                owner_label=owner_label,
                is_owned_by_me=is_owned_by_me,
                is_active_selected=(
                    bool(active_uuid_str) and str(s.session_uuid) == active_uuid_str
                ),
            )
        )

    return {
        'tab': normalized_tab,
        'query': cleaned_query,
        'counts': counts,
        'items': items,
    }


_resolve_sender_kind = resolve_message_sender


def serialize_desk_message(
    msg: ChatMessage,
    *,
    customer_name: str,
    show_divider_before: bool = False,
    ai_audit: dict[str, Any] | None = None,
) -> DeskMessageView:
    created_local = _to_localtime(msg.created_at)
    created_str = created_local.strftime('%H:%M') if created_local else ''
    sender = _resolve_sender_kind(msg.role)
    operator_name: str | None = None
    source_badge = ''
    if msg.role == MessageRole.OPERATOR:
        operator_name = (
            get_operator_display_name(msg.sender_user)
            if msg.sender_user is not None
            else 'Адміністратор ресторану'
        )
        sender_label = operator_name
        source_badge = 'TG' if msg.source == MessageSource.TELEGRAM else 'Web'
    elif msg.role == MessageRole.USER:
        sender_label = customer_name
    elif msg.role == MessageRole.SYSTEM:
        sender_label = 'Система'
    else:
        sender_label = 'AI-консьєрж'

    return DeskMessageView(
        id=msg.id,
        role=msg.role,
        sender=sender,
        sender_label=sender_label,
        operator_name=operator_name,
        source=msg.source,
        source_badge=source_badge,
        content=msg.content,
        created_at_str=created_str,
        show_divider_before=show_divider_before,
        attachments=tuple(serialize_message_attachments(msg)),
        ai_audit=ai_audit,
    )


def _get_recent_orders_for_session(session: ChatSession) -> list[Order]:
    if session.user_id is not None:
        qs = Order.objects.filter(user_id=session.user_id)
    elif session.guest_token:
        qs = Order.objects.filter(
            user__isnull=True,
            guest_token=session.guest_token,
        )
    else:
        return []
    return list(qs.prefetch_related('items').order_by('-created_at')[:5])


def _get_cart_summary_for_session(session: ChatSession) -> CartSummary:
    cart: Cart | None = None
    if session.user_id is not None:
        cart = Cart.objects.filter(user_id=session.user_id).first()
    elif session.guest_token:
        cart = Cart.objects.filter(
            user__isnull=True,
            guest_token=session.guest_token,
        ).first()
    return CartService.summary(cart)


def _get_past_sessions_for_session(session: ChatSession) -> list[PastSessionSummary]:
    if session.user_id is not None:
        past_qs = ChatSession.objects.filter(
            user_id=session.user_id,
            status=ChatSessionStatus.RESOLVED,
        ).exclude(pk=session.pk)
    elif session.guest_token:
        past_qs = ChatSession.objects.filter(
            user__isnull=True,
            guest_token=session.guest_token,
            status=ChatSessionStatus.RESOLVED,
        ).exclude(pk=session.pk)
    else:
        return []

    past_sessions = list(past_qs.order_by('-updated_at', '-created_at')[:10])
    if not past_sessions:
        return []

    past_pks = [s.session_uuid for s in past_sessions]
    ticket_map: dict[uuid.UUID, SupportTicket] = {}
    for t in SupportTicket.objects.filter(session_id__in=past_pks).order_by(
        '-created_at', '-id'
    ):
        if t.session_id not in ticket_map:
            ticket_map[t.session_id] = t

    count_map: dict[uuid.UUID, int] = {}
    last_id_map: dict[uuid.UUID, int] = {}
    for row in (
        ChatMessage.objects.filter(session_id__in=past_pks)
        .exclude(role=MessageRole.TOOL)
        .values('session_id')
        .annotate(cnt=Count('id'), last_id=Max('id'))
    ):
        count_map[row['session_id']] = int(row['cnt'] or 0)
        if row['last_id'] is not None:
            last_id_map[row['session_id']] = row['last_id']

    last_msg_map: dict[uuid.UUID, ChatMessage] = {}
    if last_id_map:
        for msg in ChatMessage.objects.filter(
            id__in=list(last_id_map.values())
        ).prefetch_related('attachments'):
            last_msg_map[msg.session_id] = msg

    summaries: list[PastSessionSummary] = []
    for past in past_sessions:
        ticket = ticket_map.get(past.session_uuid)
        last_msg = last_msg_map.get(past.session_uuid)
        dt = _to_localtime(past.last_message_at or past.updated_at or past.created_at)
        date_label = dt.strftime('%d.%m.%Y %H:%M') if dt else ''
        if last_msg is None:
            preview = 'Немає повідомлень'
        elif (last_msg.content or '').strip():
            preview = _truncate_preview(last_msg.content, limit=80)
        elif list(last_msg.attachments.all()):
            preview = 'Фото'
        else:
            preview = 'Немає повідомлень'
        summaries.append(
            PastSessionSummary(
                session=past,
                session_uuid=str(past.session_uuid),
                date_label=date_label,
                ticket=ticket,
                reason_display=(
                    ticket.get_reason_display() if ticket is not None else 'AI-чат'
                ),
                status_display=(
                    ticket.get_status_display()
                    if ticket is not None
                    else past.get_status_display()
                ),
                message_count=count_map.get(past.session_uuid, 0),
                preview=preview,
            )
        )
    return summaries


def get_desk_session_context(
    session: ChatSession,
    *,
    current_operator: Any = None,
) -> dict[str, Any]:
    customer_name = format_session_customer_name(session)
    tickets = list(
        session.tickets.select_related('order', 'assigned_operator').order_by(
            '-created_at', '-id'
        )
    )
    active_ticket = next(
        (t for t in tickets if t.status in _OPEN_TICKET_STATUSES),
        None,
    )
    latest_ticket = active_ticket or (tickets[0] if tickets else None)

    raw_messages = list(
        session.messages.exclude(role=MessageRole.TOOL)
        .select_related('sender_user')
        .prefetch_related('attachments')
        .order_by('created_at', 'id')
    )

    divider_msg_id: int | None = None
    escalation_time_label = ''
    if latest_ticket is not None:
        local_ticket_dt = _to_localtime(latest_ticket.created_at)
        escalation_time_label = (
            local_ticket_dt.strftime('%H:%M') if local_ticket_dt else ''
        )
        ticket_marker = f'#{latest_ticket.id}'
        for m in raw_messages:
            if m.role == MessageRole.SYSTEM and ticket_marker in m.content:
                divider_msg_id = m.id
                break
        if divider_msg_id is None:
            for m in raw_messages:
                if m.created_at >= latest_ticket.created_at:
                    divider_msg_id = m.id
                    break

    session_audit_base_qs = AITurnAuditLog.objects.filter(session=session)
    session_audit_logs = list(
        session_audit_base_qs.select_related(
            'user_message',
            'assistant_message',
        ).order_by('-created_at', '-id')[:50]
    )
    session_audit_total = (
        session_audit_base_qs.count()
        if len(session_audit_logs) == 50
        else len(session_audit_logs)
    )
    serialized_session_audits = [
        serialize_ai_audit_log(audit_row, customer_name=customer_name)
        for audit_row in session_audit_logs
    ]
    audit_by_assistant_id: dict[int, dict[str, Any]] = {}
    for audit_row, serialized_audit in zip(
        session_audit_logs,
        serialized_session_audits,
        strict=True,
    ):
        if (
            audit_row.assistant_message_id is not None
            and audit_row.assistant_message_id not in audit_by_assistant_id
        ):
            audit_by_assistant_id[audit_row.assistant_message_id] = serialized_audit

    messages = [
        serialize_desk_message(
            m,
            customer_name=customer_name,
            show_divider_before=(divider_msg_id is not None and m.id == divider_msg_id),
            ai_audit=(
                audit_by_assistant_id.get(m.id)
                if m.role == MessageRole.ASSISTANT
                else None
            ),
        )
        for m in raw_messages
    ]
    audit_panel_limit = 20
    audit_panel_rows = serialized_session_audits[:audit_panel_limit]
    audit_panel_has_more = len(session_audit_logs) > audit_panel_limit
    audit_panel_data = {
        'session_uuid': str(session.session_uuid),
        'logs': audit_panel_rows,
        'has_more': audit_panel_has_more,
        'next_before_id': (
            audit_panel_rows[-1]['id']
            if audit_panel_has_more and audit_panel_rows
            else None
        ),
        'total_count': session_audit_total,
    }
    show_escalation_divider_at_end = bool(
        latest_ticket is not None and divider_msg_id is None
    )
    last_message_id = max((m.id for m in raw_messages), default=0)

    recent_orders = _get_recent_orders_for_session(session)
    cart_summary = _get_cart_summary_for_session(session)
    past_sessions = _get_past_sessions_for_session(session)

    user = session.user
    email = (
        user.email
        if user is not None
        else next((o.customer_email for o in recent_orders if o.customer_email), '')
    )
    phone = (
        (user.phone if user is not None and user.phone else '')
        or (
            latest_ticket.customer_phone
            if latest_ticket is not None and latest_ticket.customer_phone
            else ''
        )
        or next((o.customer_phone for o in recent_orders if o.customer_phone), '')
    )
    registered_at = ''
    if user is not None:
        reg_dt = getattr(user, 'created_at', None) or getattr(user, 'date_joined', None)
        local_reg = _to_localtime(reg_dt)
        if local_reg is not None:
            registered_at = local_reg.strftime('%d.%m.%Y')

    guest_order_name = (
        next((o.customer_name for o in recent_orders if o.customer_name), '')
        if user is None
        else ''
    )

    current_op_id = getattr(current_operator, 'id', None)
    is_owned_by_me = bool(
        current_op_id is not None and session.assigned_operator_id == current_op_id
    )
    assigned_operator_name = (
        get_operator_display_name(session.assigned_operator)
        if session.assigned_operator is not None
        else ''
    )
    can_reply = bool(
        session.status == ChatSessionStatus.ESCALATED and is_owned_by_me
    )

    return {
        'session': session,
        'session_uuid': str(session.session_uuid),
        'customer': {
            'name': customer_name,
            'order_name': guest_order_name,
            'email': email or 'Не вказано',
            'phone': phone or 'Не вказано',
            'is_registered': user is not None,
            'registered_at': registered_at,
        },
        'active_ticket': active_ticket,
        'ticket': latest_ticket,
        'ticket_waiting_label': (
            format_waiting_duration(active_ticket.created_at)
            if active_ticket is not None
            else ''
        ),
        'messages': messages,
        'last_message_id': last_message_id,
        'escalation_time_label': escalation_time_label,
        'show_escalation_divider_at_end': show_escalation_divider_at_end,
        'recent_orders': recent_orders,
        'cart_summary': cart_summary,
        'past_sessions': past_sessions,
        'audit_logs': audit_panel_data,
        'is_owned_by_me': is_owned_by_me,
        'assigned_operator_name': assigned_operator_name,
        'can_reply': can_reply,
    }


def get_past_session_for_desk(
    past_session_uuid: uuid.UUID,
    *,
    current_session_uuid: uuid.UUID,
) -> dict[str, Any] | None:
    if current_session_uuid is None:
        return None

    past_session = (
        ChatSession.objects.select_related('user', 'assigned_operator')
        .filter(
            session_uuid=past_session_uuid,
            status=ChatSessionStatus.RESOLVED,
        )
        .first()
    )
    if past_session is None:
        return None

    current_session = ChatSession.objects.filter(
        session_uuid=current_session_uuid
    ).first()
    if current_session is None or current_session.pk == past_session.pk:
        return None
    if current_session.user_id is not None:
        if past_session.user_id != current_session.user_id:
            return None
    elif current_session.guest_token:
        if (
            past_session.user_id is not None
            or past_session.guest_token != current_session.guest_token
        ):
            return None
    else:
        return None

    customer_name = format_session_customer_name(past_session)
    ticket = (
        past_session.tickets.select_related('order', 'assigned_operator')
        .order_by('-created_at', '-id')
        .first()
    )
    raw_messages = list(
        past_session.messages.exclude(role=MessageRole.TOOL)
        .select_related('sender_user')
        .prefetch_related('attachments')
        .order_by('created_at', 'id')
    )
    messages = [
        serialize_desk_message(m, customer_name=customer_name)
        for m in raw_messages
    ]
    dt = _to_localtime(
        past_session.last_message_at
        or past_session.updated_at
        or past_session.created_at
    )
    return {
        'past_session': past_session,
        'ticket': ticket,
        'date_label': dt.strftime('%d.%m.%Y %H:%M') if dt else '',
        'messages': messages,
    }


def parse_positive_int_param(
    raw_value: Any,
    *,
    default: int | None = None,
    min_value: int = 1,
    max_value: int = _INT32_MAX,
) -> int | None:
    if raw_value is None or raw_value == '':
        return default
    cleaned = str(raw_value).strip()
    if not cleaned.isascii() or not cleaned.isdigit():
        return default
    parsed = int(cleaned)
    if parsed < min_value:
        return min_value
    if parsed > max_value:
        return max_value
    return parsed


def serialize_ai_audit_log(
    log: AITurnAuditLog,
    *,
    customer_name: str | None = None,
) -> dict[str, Any]:
    created_local = _to_localtime(log.created_at)
    raw_tools = log.tools_invoked if isinstance(log.tools_invoked, list) else []
    tools: list[dict[str, Any]] = []
    for entry in raw_tools:
        if not isinstance(entry, dict):
            continue
        args = entry.get('arguments')
        tools.append({
            'name': str(entry.get('name') or ''),
            'arguments': args if isinstance(args, dict) else {},
            'arguments_json': (
                json.dumps(args, ensure_ascii=False, indent=2)
                if args
                else '{}'
            ),
            'result_summary': str(entry.get('result_summary') or ''),
            'ok': bool(entry.get('ok', True)),
        })

    raw_trace = log.execution_trace if isinstance(log.execution_trace, list) else []
    trace_steps: list[dict[str, Any]] = []
    for step in raw_trace:
        if not isinstance(step, dict):
            continue
        step_args = step.get('arguments')
        trace_steps.append({
            'round': step.get('round', 1),
            'phase': str(step.get('phase') or 'step'),
            'summary': str(step.get('summary') or ''),
            'reasoning_text': str(step.get('reasoning_text') or ''),
            'tool_name': str(step.get('tool_name') or ''),
            'arguments': step_args if isinstance(step_args, dict) else None,
            'arguments_json': (
                json.dumps(step_args, ensure_ascii=False)
                if isinstance(step_args, dict) and step_args
                else ''
            ),
            'result_summary': str(step.get('result_summary') or ''),
            'ok': step.get('ok'),
            'duration_ms': step.get('duration_ms'),
        })

    user_msg = getattr(log, 'user_message', None)
    assistant_msg = getattr(log, 'assistant_message', None)
    if customer_name is None:
        session_obj = getattr(log, 'session', None)
        resolved_customer_name = (
            format_session_customer_name(session_obj)
            if session_obj is not None
            else ''
        )
    else:
        resolved_customer_name = customer_name

    return {
        'id': log.id,
        'session_uuid': str(log.session_id),
        'customer_name': resolved_customer_name,
        'user_message_id': log.user_message_id,
        'assistant_message_id': log.assistant_message_id,
        'user_message_preview': (
            _truncate_preview(user_msg.content, limit=180)
            if user_msg is not None and user_msg.content
            else ''
        ),
        'assistant_message_preview': (
            _truncate_preview(assistant_msg.content, limit=240)
            if assistant_msg is not None and assistant_msg.content
            else ''
        ),
        'model_used': log.model_used,
        'fallback_used': bool(log.fallback_used),
        'reasoning_effort': log.reasoning_effort,
        'rounds_used': log.rounds_used,
        'prompt_tokens': log.prompt_tokens,
        'cached_tokens': log.cached_tokens,
        'completion_tokens': log.completion_tokens,
        'latency_ms': log.latency_ms,
        'reasoning_trace': log.reasoning_trace or '',
        'execution_trace': trace_steps,
        'tools_invoked': tools,
        'tools_count': len(tools),
        'verifier_passed': bool(log.verifier_passed),
        'verifier_corrections': (
            list(log.verifier_corrections)
            if isinstance(log.verifier_corrections, list)
            else []
        ),
        'safety_flags': (
            list(log.safety_flags)
            if isinstance(log.safety_flags, list)
            else []
        ),
        'created_at_str': (
            created_local.strftime('%d.%m.%Y %H:%M:%S')
            if created_local is not None
            else ''
        ),
        'created_at_iso': (
            created_local.isoformat() if created_local is not None else ''
        ),
    }


def serialize_staff_audit_log(log: StaffAuditLog) -> dict[str, Any]:
    created_local = _to_localtime(log.created_at)
    before = log.before_state if isinstance(log.before_state, dict) else None
    after = log.after_state if isinstance(log.after_state, dict) else None

    changed_fields: list[dict[str, str]] = []
    all_keys: list[str] = []
    if before:
        all_keys.extend(before.keys())
    if after:
        for k in after:
            if k not in all_keys:
                all_keys.append(k)

    for key in all_keys:
        b_val = before.get(key) if before is not None else None
        a_val = after.get(key) if after is not None else None
        if before is None or after is None or b_val != a_val:
            changed_fields.append({
                'field': str(key),
                'before': (
                    json.dumps(b_val, ensure_ascii=False)
                    if isinstance(b_val, (dict, list))
                    else ('—' if b_val is None else str(b_val))
                ),
                'after': (
                    json.dumps(a_val, ensure_ascii=False)
                    if isinstance(a_val, (dict, list))
                    else ('—' if a_val is None else str(a_val))
                ),
            })

    actor_label = (
        get_operator_display_name(log.actor)
        if log.actor is not None
        else 'Система'
    )
    if log.actor is not None and getattr(log.actor, 'email', ''):
        actor_email = log.actor.email
    else:
        actor_email = ''

    return {
        'id': log.id,
        'actor_label': actor_label,
        'actor_email': actor_email,
        'actor_role': log.actor_role or '—',
        'domain': log.domain,
        'domain_display': log.get_domain_display(),
        'action': log.action,
        'target_model': log.target_model,
        'target_id': log.target_id,
        'before_state': before,
        'after_state': after,
        'before_state_json': (
            json.dumps(before, ensure_ascii=False, indent=2)
            if before is not None
            else '—'
        ),
        'after_state_json': (
            json.dumps(after, ensure_ascii=False, indent=2)
            if after is not None
            else '—'
        ),
        'changed_fields': changed_fields,
        'ip_address': log.ip_address or '—',
        'created_at_str': (
            created_local.strftime('%d.%m.%Y %H:%M:%S')
            if created_local is not None
            else ''
        ),
    }


def get_session_ai_audit_logs(
    session_uuid: uuid.UUID,
    *,
    before_id: int | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    clamped_limit = max(1, min(50, int(limit)))
    base_qs = AITurnAuditLog.objects.filter(session_id=session_uuid)
    total_count = base_qs.count()
    qs = base_qs.select_related(
        'session',
        'session__user',
        'user_message',
        'assistant_message',
    ).order_by('-created_at', '-id')
    if before_id is not None and before_id > 0:
        qs = qs.filter(id__lt=before_id)

    rows = list(qs[: clamped_limit + 1])
    has_more = len(rows) > clamped_limit
    page_rows = rows[:clamped_limit]
    serialized = [serialize_ai_audit_log(row) for row in page_rows]
    next_before_id = page_rows[-1].id if has_more and page_rows else None

    return {
        'session_uuid': str(session_uuid),
        'logs': serialized,
        'has_more': has_more,
        'next_before_id': next_before_id,
        'total_count': total_count,
    }


def get_logs_page_data(params: Any) -> dict[str, Any]:
    raw_tab = str(params.get('tab', 'ai') or 'ai').strip().lower()
    tab = raw_tab if raw_tab in ('ai', 'staff') else 'ai'
    q = str(params.get('q', '') or '').strip()
    session_param = str(params.get('session', '') or '').strip()
    model_param = str(params.get('model', '') or '').strip()
    tool_param = str(params.get('tool', '') or '').strip()
    domain_param = str(params.get('domain', '') or '').strip().upper()
    verifier_param = str(params.get('verifier', '') or '').strip().lower()
    fallback_param = str(params.get('fallback', '') or '').strip().lower()
    before_id = parse_positive_int_param(params.get('before_id'), default=None, min_value=1)
    limit = parse_positive_int_param(params.get('limit'), default=25, min_value=1, max_value=50) or 25

    ai_total_count = AITurnAuditLog.objects.count()
    staff_total_count = StaffAuditLog.objects.count()
    available_models = (
        list(
            AITurnAuditLog.objects.exclude(model_used='')
            .order_by('model_used')
            .values_list('model_used', flat=True)
            .distinct()
        )
        if tab == 'ai'
        else []
    )
    available_domains = [
        {'value': code, 'label': label} for code, label in StaffAuditDomain.choices
    ]

    items: list[dict[str, Any]] = []
    has_more = False
    next_before_id: int | None = None

    if tab == 'ai':
        qs = AITurnAuditLog.objects.select_related(
            'session',
            'session__user',
            'user_message',
            'assistant_message',
        ).order_by('-created_at', '-id')

        if session_param:
            try:
                parsed_uuid = uuid.UUID(session_param)
                qs = qs.filter(session_id=parsed_uuid)
            except ValueError:
                qs = qs.none()
        if model_param:
            qs = qs.filter(model_used=model_param)
        if verifier_param in ('passed', 'true', '1'):
            qs = qs.filter(verifier_passed=True)
        elif verifier_param in ('failed', 'false', '0'):
            qs = qs.filter(verifier_passed=False)
        if fallback_param in ('true', '1', 'yes'):
            qs = qs.filter(fallback_used=True)
        elif fallback_param in ('false', '0', 'no'):
            qs = qs.filter(fallback_used=False)
        if q:
            q_filter = (
                Q(model_used__icontains=q)
                | Q(reasoning_trace__icontains=q)
                | Q(user_message__content__icontains=q)
                | Q(assistant_message__content__icontains=q)
                | Q(session__user__email__icontains=q)
            )
            try:
                q_uuid = uuid.UUID(q)
                q_filter |= Q(session_id=q_uuid)
            except ValueError:
                pass
            qs = qs.filter(q_filter)
        if before_id is not None:
            qs = qs.filter(id__lt=before_id)

        if tool_param:
            tool_cf = tool_param.casefold()
            matched_rows: list[AITurnAuditLog] = []
            for row in qs[:500]:
                invoked = row.tools_invoked if isinstance(row.tools_invoked, list) else []
                if any(
                    isinstance(t, dict)
                    and tool_cf in str(t.get('name') or '').casefold()
                    for t in invoked
                ):
                    matched_rows.append(row)
                    if len(matched_rows) > limit:
                        break
            has_more = len(matched_rows) > limit
            page_rows = matched_rows[:limit]
        else:
            rows = list(qs[: limit + 1])
            has_more = len(rows) > limit
            page_rows = rows[:limit]

        items = [serialize_ai_audit_log(row) for row in page_rows]
        next_before_id = page_rows[-1].id if has_more and page_rows else None
    else:
        qs = StaffAuditLog.objects.select_related('actor').order_by('-created_at', '-id')
        if domain_param and domain_param in StaffAuditDomain.values:
            qs = qs.filter(domain=domain_param)
        if q:
            qs = qs.filter(
                Q(action__icontains=q)
                | Q(target_model__icontains=q)
                | Q(target_id__icontains=q)
                | Q(actor__email__icontains=q)
                | Q(actor_role__icontains=q)
                | Q(ip_address__icontains=q)
            )
        if before_id is not None:
            qs = qs.filter(id__lt=before_id)

        rows = list(qs[: limit + 1])
        has_more = len(rows) > limit
        page_rows = rows[:limit]
        items = [serialize_staff_audit_log(row) for row in page_rows]
        next_before_id = page_rows[-1].id if has_more and page_rows else None

    return {
        'tab': tab,
        'filters': {
            'q': q,
            'session': session_param,
            'model': model_param,
            'tool': tool_param,
            'domain': domain_param,
            'verifier': verifier_param,
            'fallback': fallback_param,
            'limit': limit,
        },
        'items': items,
        'has_more': has_more,
        'next_before_id': next_before_id,
        'ai_total_count': ai_total_count,
        'staff_total_count': staff_total_count,
        'available_models': available_models,
        'available_domains': available_domains,
    }


def _normalize_text(text: str) -> str:
    return _APOSTROPHES_RE.sub("'", text.casefold())


def _ukrainian_stem(word: str) -> str:
    try:
        from support.vector_search import stem_faq_token

        return stem_faq_token(word)
    except ImportError:
        if len(word) < 4:
            return word
        for suffix in _UKRAINIAN_SUFFIXES:
            if word.endswith(suffix):
                stem = word[: -len(suffix)]
                min_stem_len = 4 if len(suffix) == 1 and len(word) >= 5 else 3
                if len(stem) >= min_stem_len:
                    return stem
        return word


def _tokenize_with_stems(text: str) -> tuple[set[str], set[str]]:
    tokens = set(_WORD_RE.findall(_normalize_text(text)))
    stems = {_ukrainian_stem(tok) for tok in tokens}
    return tokens, stems


def _extract_query_keywords(normalized_query: str) -> list[tuple[str, str]]:
    raw_tokens = _WORD_RE.findall(normalized_query)
    if not raw_tokens:
        return []
    seen: set[str] = set()
    filtered: list[str] = []
    for tok in raw_tokens:
        if tok in seen:
            continue
        if len(tok) > 2 and tok not in _FAQ_STOPWORDS:
            seen.add(tok)
            filtered.append(tok)
    if not filtered:
        for tok in raw_tokens:
            if tok not in seen and tok not in _FAQ_STOPWORDS:
                seen.add(tok)
                filtered.append(tok)
    if not filtered:
        for tok in raw_tokens:
            if tok not in seen:
                seen.add(tok)
                filtered.append(tok)
    return [(tok, _ukrainian_stem(tok)) for tok in filtered]


def _score_faq(
    faq: FAQKnowledge,
    query_cf: str,
    keywords: list[tuple[str, str]],
) -> int:
    q_cf = _normalize_text(faq.question)
    a_cf = _normalize_text(faq.answer)
    c_cf = _normalize_text(faq.category)

    q_tokens, q_stems = _tokenize_with_stems(faq.question)
    a_tokens, a_stems = _tokenize_with_stems(faq.answer)
    c_tokens, c_stems = _tokenize_with_stems(faq.category)

    score = 0
    if len(query_cf) >= 3:
        if query_cf in q_cf:
            score += 20
        if query_cf in a_cf:
            score += 10
        if query_cf in c_cf:
            score += 8

    matched_keywords = 0
    for kw, kw_stem in keywords:
        kw_matched = False

        if kw in q_tokens or (len(kw) >= 4 and kw in q_cf):
            score += 6
            kw_matched = True
        elif kw_stem in q_stems or (
            len(kw_stem) >= 4 and any(t.startswith(kw_stem) for t in q_tokens)
        ):
            score += 4
            kw_matched = True

        if kw in c_tokens or (len(kw) >= 4 and kw in c_cf):
            score += 4
            kw_matched = True
        elif kw_stem in c_stems or (
            len(kw_stem) >= 4 and any(t.startswith(kw_stem) for t in c_tokens)
        ):
            score += 2
            kw_matched = True

        if kw in a_tokens or (len(kw) >= 4 and kw in a_cf):
            score += 3
            kw_matched = True
        elif kw_stem in a_stems or (
            len(kw_stem) >= 4 and any(t.startswith(kw_stem) for t in a_tokens)
        ):
            score += 2
            kw_matched = True

        if kw_matched:
            matched_keywords += 1

    if matched_keywords > 0:
        score += matched_keywords * 4
        if len(keywords) > 1 and matched_keywords == len(keywords):
            score += 5

    return score


def format_order_delivery_info(order: Order) -> tuple[str | None, str]:
    tz_name = getattr(settings, 'TIME_ZONE', 'Europe/Kyiv') or 'Europe/Kyiv'
    tz = ZoneInfo(tz_name)

    def _to_kyiv_str(dt: datetime | None) -> str:
        if dt is None:
            return ''
        local_dt = dt.replace(tzinfo=tz) if timezone.is_naive(dt) else dt.astimezone(tz)
        return local_dt.strftime('%d.%m.%Y о %H:%M (Київ)')

    if order.status == OrderStatus.DELIVERED:
        effective_dt = order.delivered_at or order.updated_at or order.created_at
        delivered_str = _to_kyiv_str(effective_dt)
        return delivered_str, f'Доставлено: {delivered_str}'

    created_str = _to_kyiv_str(order.created_at)
    status_display = order.get_status_display()
    eta = int(order.eta_minutes or 30)
    if created_str:
        info = f'{status_display} (оформлено {created_str}, орієнтовний час доставки {eta} хв)'
    else:
        info = f'{status_display} (орієнтовний час доставки {eta} хв)'
    return None, info


def validate_order_access(order: Order, request: HttpRequest) -> bool:
    user = _get_authenticated_user(request)
    if user is not None and order.user_id == user.id:
        return True

    if order.user_id is None and order.guest_token:
        guest_token = get_guest_token(request, create=False)
        if guest_token and secrets.compare_digest(str(order.guest_token), str(guest_token)):
            return True
        pre_token = get_pre_login_guest_token(request)
        if pre_token and secrets.compare_digest(str(order.guest_token), str(pre_token)):
            return True

    return False


def get_latest_order_for_request(
    request: HttpRequest | None,
    session: ChatSession | None = None,
) -> Order | None:
    user = _get_authenticated_user(request)
    if user is None and session is not None and session.user_id is not None:
        user = session.user

    qs = Order.objects.prefetch_related('items').order_by('-created_at', '-id')
    if user is not None:
        order = qs.filter(user_id=user.pk).first()
        if order is not None and (request is None or validate_order_access(order, request)):
            return order

    candidate_tokens = _get_candidate_guest_tokens(request)
    if session is not None and session.guest_token:
        sess_token = session.guest_token.strip()
        if sess_token and sess_token not in candidate_tokens:
            candidate_tokens.append(sess_token)

    if candidate_tokens:
        order = qs.filter(
            user__isnull=True,
            guest_token__in=candidate_tokens,
        ).first()
        if order is not None and (request is None or validate_order_access(order, request)):
            return order
    return None


def check_order_status_for_request(
    request: HttpRequest,
    order_id: int | str,
) -> dict[str, Any]:
    if order_id is None or isinstance(order_id, bool):
        return {'error': 'Замовлення не знайдено або доступ заборонено'}

    cleaned_id = str(order_id).strip()
    if not cleaned_id or len(cleaned_id) > 64:
        return {'error': 'Замовлення не знайдено або доступ заборонено'}

    order = find_order_by_code(
        cleaned_id,
        prefetch_items=True,
        allow_numeric_pk=True,
    )

    if not order or not validate_order_access(order, request):
        return {'error': 'Замовлення не знайдено або доступ заборонено'}

    items_summary = [
        f'{item.dish_title} x {item.quantity}'
        for item in order.items.all()
    ]

    from orders.receipts import ReceiptService

    tracking_url = reverse(
        'orders:tracking',
        kwargs={'order_number': order.order_number},
    )
    receipt_url = ''
    if ReceiptService.is_receipt_available(order):
        receipt_url = reverse(
            'orders:order_receipt_pdf',
            kwargs={'order_number': order.order_number},
        )

    delivered_at_kyiv, delivery_info = format_order_delivery_info(order)
    payload: dict[str, Any] = {
        'order_id': order.id,
        'order_number': order.order_number,
        'status': order.status,
        'status_display': order.get_status_display(),
        'eta_minutes': order.eta_minutes,
        'delivery_info': delivery_info,
        'address': order.delivery_address,
        'customer_name': order.customer_name,
        'total_amount': float(order.total_amount),
        'payment_status': order.get_payment_status_display(),
        'tracking_url': tracking_url,
        'created_at': order.created_at.strftime('%d.%m.%Y %H:%M'),
        'items': items_summary,
    }
    if delivered_at_kyiv:
        payload['delivered_at_kyiv'] = delivered_at_kyiv
    if receipt_url:
        payload['receipt_url'] = receipt_url
    return payload


def get_faq_answers(query: str, *, limit: int = 5) -> list[dict[str, Any]]:
    cleaned_query = str(query or '').strip()
    if not cleaned_query or limit <= 0:
        return []

    query_cf = _normalize_text(cleaned_query)
    keywords = _extract_query_keywords(query_cf)
    scored: list[tuple[int, FAQKnowledge]] = []

    for faq in FAQKnowledge.objects.filter(is_active=True):
        score = _score_faq(faq, query_cf, keywords)
        if score > 0:
            scored.append((score, faq))

    scored.sort(key=lambda item: (-item[0], item[1].id))
    lexical_faqs = [faq for _, faq in scored]

    try:
        from support.vector_search import search_faq_hybrid

        ranked_faqs = search_faq_hybrid(
            cleaned_query,
            lexical_ranked=lexical_faqs,
            limit=limit,
        )
    except (
        ImportError,
        DatabaseError,
        SynchronousOnlyOperation,
        ValueError,
        TypeError,
        RuntimeError,
        OSError,
    ) as exc:
        logger.warning('Hybrid FAQ search failed for query %r: %s', cleaned_query, exc)
        ranked_faqs = lexical_faqs[:limit]

    return [
        {
            'id': faq.id,
            'question': faq.question,
            'answer': faq.answer,
            'category': faq.category,
        }
        for faq in ranked_faqs[:limit]
    ]


def serialize_client_message(msg: ChatMessage) -> dict[str, Any]:
    created_at = (
        timezone.localtime(msg.created_at)
        if timezone.is_aware(msg.created_at)
        else msg.created_at
    )
    payload: dict[str, Any] = {
        'id': msg.id,
        'role': msg.role,
        'sender': resolve_message_sender(msg.role),
        'content': msg.content,
        'attachments': serialize_message_attachments(msg),
        'created_at': created_at.strftime('%H:%M'),
    }
    structured = sanitize_structured_payload(getattr(msg, 'structured_payload', None))
    if structured is not None:
        payload['structured_payload'] = structured
    return payload


def is_operator_connected(
    session: ChatSession,
    *,
    ticket: SupportTicket | None = None,
) -> bool:
    if session.status != ChatSessionStatus.ESCALATED:
        return False
    if session.assigned_operator_id is not None:
        return True
    if ticket is not None:
        return ticket.status == TicketStatus.IN_PROGRESS
    return session.tickets.filter(status=TicketStatus.IN_PROGRESS).exists()


def get_session_llm_history(session_uuid: Any) -> list[dict[str, Any]]:
    session = ChatSession.objects.get(session_uuid=session_uuid)
    qs = session.messages.filter(
        role__in=[
            MessageRole.USER,
            MessageRole.ASSISTANT,
            MessageRole.OPERATOR,
        ],
    )
    if session.summarized_up_to_msg_id:
        qs = qs.filter(id__gt=session.summarized_up_to_msg_id)
    msgs = list(
        qs.prefetch_related('attachments').order_by('-created_at', '-id')[:20]
    )
    msgs.reverse()

    trailing_user_indices: set[int] = set()
    for idx in range(len(msgs) - 1, -1, -1):
        if msgs[idx].role == MessageRole.USER:
            trailing_user_indices.add(idx)
        else:
            break

    history: list[dict[str, Any]] = []
    for idx, m in enumerate(msgs):
        content = m.content
        if m.role == MessageRole.OPERATOR:
            content = f'{OPERATOR_HISTORY_PREFIX}{content}'
        entry: dict[str, Any] = {'id': m.id, 'role': m.role, 'content': content}
        att_list = list(m.attachments.all())
        if att_list:
            include_bytes = idx in trailing_user_indices
            serialized_atts: list[dict[str, Any]] = []
            for att in att_list:
                att_info: dict[str, Any] = {
                    'id': att.id,
                    'width': att.width,
                    'height': att.height,
                }
                if include_bytes:
                    data_url = attachment_to_data_url(att)
                    if data_url:
                        att_info['data_url'] = data_url
                serialized_atts.append(att_info)
            entry['attachments'] = serialized_atts
        history.append(entry)
    return history


def get_client_session_snapshot(
    session: ChatSession,
    *,
    after_id: int | None = None,
    ticket: SupportTicket | None = None,
) -> dict[str, Any]:
    visible_qs = session.messages.exclude(role=MessageRole.TOOL).prefetch_related(
        'attachments'
    )
    if after_id is not None:
        msg_objs = list(visible_qs.filter(id__gt=after_id).order_by('created_at', 'id'))
        if msg_objs:
            last_message_id = max(m.id for m in msg_objs)
        else:
            last_message_id = (
                visible_qs.order_by('-id').values_list('id', flat=True).first() or 0
            )
    else:
        msg_objs = list(visible_qs.order_by('created_at', 'id'))
        last_message_id = max((m.id for m in msg_objs), default=0)

    return {
        'messages': [serialize_client_message(m) for m in msg_objs],
        'last_message_id': last_message_id,
        'operator_connected': is_operator_connected(session, ticket=ticket),
    }


def get_chat_attachment_by_id(attachment_id: int) -> ChatAttachment | None:
    return (
        ChatAttachment.objects.select_related('session', 'session__user')
        .filter(pk=attachment_id)
        .first()
    )


def get_session_for_desk(session_uuid: uuid.UUID) -> ChatSession | None:
    return (
        ChatSession.objects.select_related('user', 'assigned_operator')
        .filter(session_uuid=session_uuid)
        .first()
    )


def session_exists(session_uuid: uuid.UUID) -> bool:
    return ChatSession.objects.filter(session_uuid=session_uuid).exists()


def serialize_desk_message_dict(msg_view: DeskMessageView) -> dict[str, Any]:
    return {
        'id': msg_view.id,
        'role': msg_view.role,
        'sender': msg_view.sender,
        'sender_label': msg_view.sender_label,
        'operator_name': msg_view.operator_name,
        'source': msg_view.source,
        'source_badge': msg_view.source_badge,
        'content': msg_view.content,
        'attachments': list(msg_view.attachments),
        'created_at': msg_view.created_at_str,
    }


def get_desk_session_messages_payload(
    session: ChatSession,
    *,
    current_operator: Any,
    after_id: int | None = None,
) -> dict[str, Any]:
    visible_qs = (
        session.messages.exclude(role=MessageRole.TOOL)
        .select_related('sender_user')
        .prefetch_related('attachments')
    )
    if after_id is not None:
        msg_objs = list(visible_qs.filter(id__gt=after_id).order_by('created_at', 'id'))
        if msg_objs:
            last_message_id = max(m.id for m in msg_objs)
        else:
            last_message_id = (
                visible_qs.order_by('-id').values_list('id', flat=True).first() or 0
            )
    else:
        msg_objs = list(visible_qs.order_by('created_at', 'id'))
        last_message_id = max((m.id for m in msg_objs), default=0)

    customer_name = format_session_customer_name(session)
    serialized = [
        serialize_desk_message_dict(
            serialize_desk_message(m, customer_name=customer_name)
        )
        for m in msg_objs
    ]

    tickets = list(session.tickets.order_by('-created_at', '-id')[:10])
    ticket = next(
        (t for t in tickets if t.status in _OPEN_TICKET_STATUSES),
        tickets[0] if tickets else None,
    )
    ticket_payload = (
        {
            'id': ticket.id,
            'status': ticket.status,
            'status_display': ticket.get_status_display(),
            'reason': ticket.reason,
            'reason_display': ticket.get_reason_display(),
        }
        if ticket is not None
        else None
    )

    return {
        'session_uuid': str(session.session_uuid),
        'status': session.status,
        'is_escalated': session.is_escalated,
        'assigned_operator_id': session.assigned_operator_id,
        'assigned_operator_name': (
            get_operator_display_name(session.assigned_operator)
            if session.assigned_operator is not None
            else None
        ),
        'is_owned_by_me': session.assigned_operator_id == getattr(current_operator, 'id', None),
        'ticket': ticket_payload,
        'last_message_id': last_message_id,
        'messages': serialized,
    }


def get_grouped_active_faqs() -> list[dict[str, Any]]:
    faqs = (
        FAQKnowledge.objects.filter(is_active=True)
        .defer('embedding')
        .order_by('category', 'id')
    )
    grouped: dict[str, list[dict[str, Any]]] = {}
    for faq in faqs:
        category_name = (faq.category or '').strip() or 'Загальні питання'
        grouped.setdefault(category_name, []).append({
            'id': faq.id,
            'question': faq.question,
            'answer': faq.answer,
        })
    return [
        {
            'category': category_name,
            'items': sorted(items, key=lambda item: item['id']),
        }
        for category_name, items in sorted(grouped.items(), key=lambda pair: pair[0])
    ]
