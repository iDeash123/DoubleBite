import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from config.transactions import schedule_on_commit
from django.db import IntegrityError, transaction
from django.http import HttpRequest
from django.utils import timezone
from orders.middleware import get_guest_token
from orders.models import Order

from support.media import ValidatedImage, create_chat_attachment
from support.models import (
    ChatAttachment,
    ChatMessage,
    ChatSession,
    ChatSessionStatus,
    MessageRole,
    MessageSource,
    SupportTicket,
    TicketReason,
    TicketStatus,
)
from support.realtime import (
    build_message_event_data,
    build_status_event_data,
    sanitize_structured_payload,
)
from support.streaming import close_non_atomic_connections

from .exceptions import InvalidSessionStateError
from .working_hours import (
    _ACTIVE_SESSION_STATUSES,
    _OPEN_TICKET_STATUSES,
    _get_authenticated_user,
    _get_candidate_guest_tokens,
    _get_publish_desk_event,
    _get_publish_session_event,
    _lock_session,
    _merge_candidate_guest_memories,
    _resolve_customer_phone,
    _sqlite_support_guard,
    _sync_session_attrs,
    format_off_hours_notice,
    get_working_hours_label,
    is_within_working_hours,
)


def _resolve_sessions_and_tickets(
    locked_sessions: list[ChatSession],
    now: datetime,
) -> list[SupportTicket]:
    if not locked_sessions:
        return []
    session_pks = [s.pk for s in locked_sessions]
    open_tickets = list(
        SupportTicket.objects.select_for_update()
        .filter(
            session_id__in=session_pks,
            status__in=_OPEN_TICKET_STATUSES,
        )
        .order_by('pk')
    )
    if open_tickets:
        SupportTicket.objects.filter(
            pk__in=[t.pk for t in open_tickets]
        ).update(
            status=TicketStatus.RESOLVED,
            resolved_at=now,
        )
    ChatSession.objects.filter(pk__in=session_pks).update(
        status=ChatSessionStatus.RESOLVED,
        is_escalated=False,
        assigned_operator=None,
        assigned_at=None,
        updated_at=now,
    )
    return open_tickets


class ChatSessionService:
    @staticmethod
    def get_active_session(request: HttpRequest) -> ChatSession | None:
        user = _get_authenticated_user(request)
        if user is not None:
            active = (
                ChatSession.objects.filter(
                    user=user,
                    status__in=_ACTIVE_SESSION_STATUSES,
                )
                .order_by('-updated_at', '-created_at')
                .first()
            )
            if active is not None:
                return active

            for token in _get_candidate_guest_tokens(request):
                guest_session = (
                    ChatSession.objects.filter(
                        guest_token=token,
                        user__isnull=True,
                        status__in=_ACTIVE_SESSION_STATUSES,
                    )
                    .order_by('-updated_at', '-created_at')
                    .first()
                )
                if guest_session is not None:
                    return guest_session
            return None

        guest_token = get_guest_token(request, create=False)
        if not guest_token:
            return None
        return (
            ChatSession.objects.filter(
                guest_token=guest_token,
                user__isnull=True,
                status__in=_ACTIVE_SESSION_STATUSES,
            )
            .order_by('-updated_at', '-created_at')
            .first()
        )

    @staticmethod
    def get_latest_session(request: HttpRequest) -> ChatSession | None:
        active = ChatSessionService.get_active_session(request)
        if active is not None:
            return active

        user = _get_authenticated_user(request)
        if user is not None:
            candidates: list[ChatSession] = []
            resolved = (
                ChatSession.objects.filter(
                    user=user,
                    status=ChatSessionStatus.RESOLVED,
                )
                .order_by('-updated_at', '-created_at')
                .first()
            )
            if resolved is not None:
                candidates.append(resolved)

            candidate_tokens = _get_candidate_guest_tokens(request)
            if candidate_tokens:
                guest_resolved = (
                    ChatSession.objects.filter(
                        guest_token__in=candidate_tokens,
                        user__isnull=True,
                        status=ChatSessionStatus.RESOLVED,
                    )
                    .order_by('-updated_at', '-created_at')
                    .first()
                )
                if guest_resolved is not None:
                    candidates.append(guest_resolved)

            if not candidates:
                return None
            return max(candidates, key=lambda s: (s.updated_at, s.created_at))

        guest_token = get_guest_token(request, create=False)
        if not guest_token:
            return None
        return (
            ChatSession.objects.filter(
                guest_token=guest_token,
                user__isnull=True,
                status=ChatSessionStatus.RESOLVED,
            )
            .order_by('-updated_at', '-created_at')
            .first()
        )

    @staticmethod
    def attach_guest_session_to_user(
        request: HttpRequest,
        session: ChatSession,
    ) -> ChatSession:
        user = _get_authenticated_user(request)
        if user is None or session.user_id is not None:
            return session

        candidate_tokens = _get_candidate_guest_tokens(request)
        if not session.guest_token or session.guest_token not in candidate_tokens:
            return session

        resolved_session: ChatSession = session
        with _sqlite_support_guard(), transaction.atomic():
            active_user_session = (
                ChatSession.objects.select_for_update()
                .filter(user=user, status__in=_ACTIVE_SESSION_STATUSES)
                .first()
            )
            if active_user_session is not None:
                resolved_session = active_user_session
            else:
                locked_guest = (
                    ChatSession.objects.select_for_update()
                    .filter(pk=session.pk)
                    .first()
                )
                if locked_guest is None:
                    resolved_session = session
                elif (
                    locked_guest.user_id is not None
                    or locked_guest.status not in _ACTIVE_SESSION_STATUSES
                ):
                    _sync_session_attrs(session, locked_guest)
                    resolved_session = locked_guest
                else:
                    try:
                        with transaction.atomic():
                            locked_guest.user = user
                            locked_guest.guest_token = ''
                            locked_guest.save(
                                update_fields=['user', 'guest_token', 'updated_at']
                            )
                            _sync_session_attrs(session, locked_guest)
                            resolved_session = locked_guest
                    except IntegrityError:
                        existing = (
                            ChatSession.objects.select_for_update()
                            .filter(user=user, status__in=_ACTIVE_SESSION_STATUSES)
                            .first()
                        )
                        if existing is not None:
                            resolved_session = existing
                        else:
                            raise
        _merge_candidate_guest_memories(user, candidate_tokens)
        return resolved_session

    @staticmethod
    def get_or_create_active_session(request: HttpRequest) -> ChatSession:
        user = _get_authenticated_user(request)
        if user is not None:
            candidate_tokens = _get_candidate_guest_tokens(request)
            resolved_session: ChatSession | None = None
            with _sqlite_support_guard(), transaction.atomic():
                active_session = (
                    ChatSession.objects.select_for_update()
                    .filter(user=user, status__in=_ACTIVE_SESSION_STATUSES)
                    .first()
                )
                if active_session is not None:
                    resolved_session = active_session
                else:
                    for token in candidate_tokens:
                        guest_session = (
                            ChatSession.objects.select_for_update()
                            .filter(
                                guest_token=token,
                                user__isnull=True,
                                status__in=_ACTIVE_SESSION_STATUSES,
                            )
                            .first()
                        )
                        if guest_session is not None:
                            try:
                                with transaction.atomic():
                                    guest_session.user = user
                                    guest_session.guest_token = ''
                                    guest_session.save(
                                        update_fields=['user', 'guest_token', 'updated_at']
                                    )
                                    resolved_session = guest_session
                                    break
                            except IntegrityError:
                                existing = (
                                    ChatSession.objects.select_for_update()
                                    .filter(user=user, status__in=_ACTIVE_SESSION_STATUSES)
                                    .first()
                                )
                                if existing is not None:
                                    resolved_session = existing
                                    break
                                raise

                    if resolved_session is None:
                        try:
                            with transaction.atomic():
                                created_session = ChatSession.objects.create(
                                    user=user,
                                    status=ChatSessionStatus.ACTIVE,
                                )
                            schedule_on_commit(
                                _get_publish_desk_event(),
                                'queue_update',
                                {
                                    'reason': 'session_created',
                                    'session_uuid': str(created_session.session_uuid),
                                    'status': ChatSessionStatus.ACTIVE,
                                },
                                session_uuid=created_session.session_uuid,
                            )
                            resolved_session = created_session
                        except IntegrityError:
                            existing = (
                                ChatSession.objects.select_for_update()
                                .filter(user=user, status__in=_ACTIVE_SESSION_STATUSES)
                                .first()
                            )
                            if existing is not None:
                                resolved_session = existing
                            else:
                                raise
            if candidate_tokens:
                _merge_candidate_guest_memories(user, candidate_tokens)
            return resolved_session

        guest_token = get_guest_token(request, create=True)
        with _sqlite_support_guard(), transaction.atomic():
            if not guest_token:
                created_session = ChatSession.objects.create(
                    guest_token='',
                    status=ChatSessionStatus.ACTIVE,
                )
                schedule_on_commit(
                    _get_publish_desk_event(),
                    'queue_update',
                    {
                        'reason': 'session_created',
                        'session_uuid': str(created_session.session_uuid),
                        'status': ChatSessionStatus.ACTIVE,
                    },
                    session_uuid=created_session.session_uuid,
                )
                return created_session

            active_session = (
                ChatSession.objects.select_for_update()
                .filter(
                    guest_token=guest_token,
                    user__isnull=True,
                    status__in=_ACTIVE_SESSION_STATUSES,
                )
                .first()
            )
            if active_session is not None:
                return active_session

            try:
                with transaction.atomic():
                    created_session = ChatSession.objects.create(
                        guest_token=guest_token,
                        status=ChatSessionStatus.ACTIVE,
                    )
                schedule_on_commit(
                    _get_publish_desk_event(),
                    'queue_update',
                    {
                        'reason': 'session_created',
                        'session_uuid': str(created_session.session_uuid),
                        'status': ChatSessionStatus.ACTIVE,
                    },
                    session_uuid=created_session.session_uuid,
                )
                return created_session
            except IntegrityError:
                existing = (
                    ChatSession.objects.select_for_update()
                    .filter(
                        guest_token=guest_token,
                        user__isnull=True,
                        status__in=_ACTIVE_SESSION_STATUSES,
                    )
                    .first()
                )
                if existing is not None:
                    return existing
                raise

    @staticmethod
    def get_session_for_request(
        request: HttpRequest,
        session_uuid: str | uuid.UUID,
    ) -> ChatSession | None:
        try:
            if isinstance(session_uuid, str):
                session_uuid = uuid.UUID(session_uuid)
            elif not isinstance(session_uuid, uuid.UUID):
                return None
        except (ValueError, TypeError, AttributeError):
            return None

        user = _get_authenticated_user(request)
        if user is not None:
            return ChatSession.objects.filter(
                session_uuid=session_uuid,
                user=user,
            ).first()

        guest_token = get_guest_token(request, create=False)
        if not guest_token:
            return None

        return ChatSession.objects.filter(
            session_uuid=session_uuid,
            user__isnull=True,
            guest_token=guest_token,
        ).first()

    @staticmethod
    def reset_active_session(request: HttpRequest) -> ChatSession:
        user = _get_authenticated_user(request)

        if user is not None:
            candidate_tokens = _get_candidate_guest_tokens(request)
            resolved_new_session: ChatSession | None = None
            with _sqlite_support_guard(), transaction.atomic():
                locked_sessions = list(
                    ChatSession.objects.select_for_update()
                    .filter(
                        user=user,
                        status__in=_ACTIVE_SESSION_STATUSES,
                    )
                    .order_by('pk')
                )
                if candidate_tokens:
                    locked_guest_sessions = list(
                        ChatSession.objects.select_for_update()
                        .filter(
                            user__isnull=True,
                            guest_token__in=candidate_tokens,
                            status__in=_ACTIVE_SESSION_STATUSES,
                        )
                        .order_by('pk')
                    )
                    locked_sessions.extend(locked_guest_sessions)
                closed_tickets = _resolve_sessions_and_tickets(locked_sessions, timezone.now())
                from support.telegram import sync_ticket_closed_to_telegram

                for closed_ticket in closed_tickets:
                    if closed_ticket.telegram_thread_id is not None:
                        schedule_on_commit(
                            sync_ticket_closed_to_telegram,
                            closed_ticket.id,
                            outcome='client_reset',
                        )
                from support.memory import update_customer_memory_from_session

                for old_session in locked_sessions:
                    schedule_on_commit(
                        update_customer_memory_from_session,
                        old_session.session_uuid,
                    )
                    schedule_on_commit(
                        _get_publish_session_event(),
                        old_session.session_uuid,
                        'session_resolved',
                        {
                            'status': ChatSessionStatus.RESOLVED,
                            'is_escalated': False,
                            'operator_connected': False,
                            'assigned_operator_id': None,
                            'assigned_operator_name': None,
                            'reason': 'reset',
                        },
                    )
                if candidate_tokens:
                    schedule_on_commit(
                        _merge_candidate_guest_memories,
                        user,
                        tuple(candidate_tokens),
                    )
                try:
                    with transaction.atomic():
                        new_session = ChatSession.objects.create(
                            user=user,
                            status=ChatSessionStatus.ACTIVE,
                        )
                    schedule_on_commit(
                        _get_publish_desk_event(),
                        'queue_update',
                        {
                            'reason': 'reset',
                            'session_uuid': str(new_session.session_uuid),
                            'status': ChatSessionStatus.ACTIVE,
                        },
                        session_uuid=new_session.session_uuid,
                    )
                    resolved_new_session = new_session
                except IntegrityError:
                    existing = (
                        ChatSession.objects.select_for_update()
                        .filter(user=user, status__in=_ACTIVE_SESSION_STATUSES)
                        .first()
                    )
                    if existing is not None:
                        resolved_new_session = existing
                    else:
                        raise
            if candidate_tokens:
                _merge_candidate_guest_memories(user, candidate_tokens)
            return resolved_new_session

        guest_token = get_guest_token(request, create=True)
        with _sqlite_support_guard(), transaction.atomic():
            if not guest_token:
                new_session = ChatSession.objects.create(
                    guest_token='',
                    status=ChatSessionStatus.ACTIVE,
                )
                schedule_on_commit(
                    _get_publish_desk_event(),
                    'queue_update',
                    {
                        'reason': 'reset',
                        'session_uuid': str(new_session.session_uuid),
                        'status': ChatSessionStatus.ACTIVE,
                    },
                    session_uuid=new_session.session_uuid,
                )
                return new_session

            locked_sessions = list(
                ChatSession.objects.select_for_update()
                .filter(
                    guest_token=guest_token,
                    user__isnull=True,
                    status__in=_ACTIVE_SESSION_STATUSES,
                )
                .order_by('pk')
            )
            closed_tickets = _resolve_sessions_and_tickets(locked_sessions, timezone.now())
            from support.telegram import sync_ticket_closed_to_telegram

            for closed_ticket in closed_tickets:
                if closed_ticket.telegram_thread_id is not None:
                    schedule_on_commit(
                        sync_ticket_closed_to_telegram,
                        closed_ticket.id,
                        outcome='client_reset',
                    )
            from support.memory import update_customer_memory_from_session

            for old_session in locked_sessions:
                schedule_on_commit(
                    update_customer_memory_from_session,
                    old_session.session_uuid,
                )
                schedule_on_commit(
                    _get_publish_session_event(),
                    old_session.session_uuid,
                    'session_resolved',
                    {
                        'status': ChatSessionStatus.RESOLVED,
                        'is_escalated': False,
                        'operator_connected': False,
                        'assigned_operator_id': None,
                        'assigned_operator_name': None,
                        'reason': 'reset',
                    },
                )
            try:
                with transaction.atomic():
                    new_session = ChatSession.objects.create(
                        guest_token=guest_token,
                        status=ChatSessionStatus.ACTIVE,
                    )
                schedule_on_commit(
                    _get_publish_desk_event(),
                    'queue_update',
                    {
                        'reason': 'reset',
                        'session_uuid': str(new_session.session_uuid),
                        'status': ChatSessionStatus.ACTIVE,
                    },
                    session_uuid=new_session.session_uuid,
                )
                return new_session
            except IntegrityError:
                existing = (
                    ChatSession.objects.select_for_update()
                    .filter(
                        guest_token=guest_token,
                        user__isnull=True,
                        status__in=_ACTIVE_SESSION_STATUSES,
                    )
                    .first()
                )
                if existing is not None:
                    return existing
                raise

    @staticmethod
    def escalate_session(
        session: ChatSession | uuid.UUID | str,
        reason: str,
        details: str,
        order: Order | None = None,
        customer_phone: str = '',
        *,
        now: datetime | None = None,
    ) -> SupportTicket:
        valid_reasons = {choice[0] for choice in TicketReason.choices}
        normalized_reason = reason if reason in valid_reasons else TicketReason.HUMAN_REQUESTED
        cleaned_details = str(details or '')[:1000]

        with _sqlite_support_guard(), transaction.atomic():
            locked_session = _lock_session(session)
            if locked_session.status == ChatSessionStatus.RESOLVED:
                raise InvalidSessionStateError(
                    'Неможливо ескалювати завершену сесію чату.'
                )

            existing_ticket = (
                SupportTicket.objects.select_for_update()
                .filter(
                    session=locked_session,
                    status__in=_OPEN_TICKET_STATUSES,
                )
                .order_by('-created_at', '-id')
                .first()
            )
            if existing_ticket is not None:
                if existing_ticket.order_id is None and order is not None:
                    existing_ticket.order = order
                    existing_ticket.save(update_fields=['order'])
                    if existing_ticket.telegram_thread_id is not None:
                        from support.telegram import sync_ticket_card_updated_to_telegram

                        schedule_on_commit(
                            sync_ticket_card_updated_to_telegram,
                            existing_ticket.id,
                        )
                if (
                    locked_session.status != ChatSessionStatus.ESCALATED
                    or not locked_session.is_escalated
                ):
                    locked_session.status = ChatSessionStatus.ESCALATED
                    locked_session.is_escalated = True
                    locked_session.save(
                        update_fields=['status', 'is_escalated', 'updated_at']
                    )
                _sync_session_attrs(session, locked_session)
                return existing_ticket

            phone = _resolve_customer_phone(
                locked_session,
                order=order,
                customer_phone=customer_phone,
            )

            try:
                with transaction.atomic():
                    ticket = SupportTicket.objects.create(
                        session=locked_session,
                        order=order,
                        customer_phone=phone,
                        reason=normalized_reason,
                        details=cleaned_details,
                        status=TicketStatus.OPEN,
                    )
            except IntegrityError:
                existing_ticket = (
                    SupportTicket.objects.filter(
                        session=locked_session,
                        status__in=_OPEN_TICKET_STATUSES,
                    )
                    .order_by('-created_at', '-id')
                    .first()
                )
                if existing_ticket is not None:
                    if (
                        locked_session.status != ChatSessionStatus.ESCALATED
                        or not locked_session.is_escalated
                    ):
                        locked_session.status = ChatSessionStatus.ESCALATED
                        locked_session.is_escalated = True
                        locked_session.save(
                            update_fields=['status', 'is_escalated', 'updated_at']
                        )
                    _sync_session_attrs(session, locked_session)
                    return existing_ticket
                raise

            system_text = (
                f'Звернення #{ticket.id} передано адміністратору. '
                'Ви можете дописати деталі прямо тут.'
            )
            working_hours_now = is_within_working_hours(now=now)
            working_hours_info = {
                'is_working_hours': working_hours_now,
                'working_hours_label': get_working_hours_label(),
                'off_hours_notice': format_off_hours_notice(),
            }
            if not working_hours_now:
                system_text = f"{system_text}\n{working_hours_info['off_hours_notice']}"

            sys_msg = ChatMessage.objects.create(
                session=locked_session,
                role=MessageRole.SYSTEM,
                source=MessageSource.SYSTEM,
                content=system_text,
            )
            locked_session.is_escalated = True
            locked_session.status = ChatSessionStatus.ESCALATED
            locked_session.escalation_reason = cleaned_details
            locked_session.assigned_operator = None
            locked_session.assigned_at = None
            locked_session.last_message_at = sys_msg.created_at
            locked_session.updated_at = sys_msg.created_at
            locked_session.save(
                update_fields=[
                    'is_escalated',
                    'status',
                    'escalation_reason',
                    'assigned_operator',
                    'assigned_at',
                    'last_message_at',
                    'updated_at',
                ]
            )
            _sync_session_attrs(session, locked_session)

            from support.emails import send_ticket_escalated_email
            from support.telegram import sync_ticket_escalated_to_telegram

            schedule_on_commit(send_ticket_escalated_email, ticket)
            schedule_on_commit(sync_ticket_escalated_to_telegram, ticket.id)
            schedule_on_commit(
                _get_publish_session_event(),
                locked_session.session_uuid,
                'message',
                build_message_event_data(sys_msg, session=locked_session),
                event_id=sys_msg.id,
            )
            schedule_on_commit(
                _get_publish_session_event(),
                locked_session.session_uuid,
                'status_changed',
                build_status_event_data(
                    locked_session,
                    ticket=ticket,
                    operator_connected=False,
                    reason='escalated',
                    working_hours=working_hours_info,
                ),
            )
            schedule_on_commit(
                _get_publish_desk_event(),
                'queue_update',
                {
                    'reason': 'escalated',
                    'session_uuid': str(locked_session.session_uuid),
                    'ticket_id': ticket.id,
                    'status': ChatSessionStatus.ESCALATED,
                },
                session_uuid=locked_session.session_uuid,
            )
            return ticket

    @staticmethod
    def save_chat_message(
        session_uuid: Any,
        role: str,
        content: str,
        source: str | None = None,
        attachments: Sequence[ValidatedImage] | None = None,
        structured_payload: dict[str, Any] | None = None,
        *,
        skip_if_operator_taken: bool = False,
    ) -> ChatMessage | None:
        close_non_atomic_connections()
        validated_images = list(attachments or ())
        clean_payload = sanitize_structured_payload(structured_payload)
        with _sqlite_support_guard(), transaction.atomic():
            session = (
                ChatSession.objects.select_for_update(of=('self',))
                .select_related('user')
                .get(session_uuid=session_uuid)
            )
            if skip_if_operator_taken and role == MessageRole.ASSISTANT:
                if (
                    session.status == ChatSessionStatus.RESOLVED
                    or session.assigned_operator_id is not None
                    or session.tickets.filter(status=TicketStatus.IN_PROGRESS).exists()
                ):
                    return None
            resolved_source = source
            if resolved_source is None:
                if role == MessageRole.ASSISTANT:
                    resolved_source = MessageSource.AI
                elif role in (MessageRole.SYSTEM, MessageRole.TOOL):
                    resolved_source = MessageSource.SYSTEM
                else:
                    resolved_source = MessageSource.WEB
            msg = ChatMessage.objects.create(
                session=session,
                role=role,
                source=resolved_source,
                content=content,
                structured_payload=clean_payload,
            )
            created_attachments: list[ChatAttachment] = [
                create_chat_attachment(
                    session,
                    validated_img,
                    message=msg,
                    uploader_user=session.user if role == MessageRole.USER else None,
                    guest_token=session.guest_token if role == MessageRole.USER else '',
                )
                for validated_img in validated_images
            ]
            ChatSession.objects.filter(pk=session.pk).update(
                last_message_at=msg.created_at,
                updated_at=msg.created_at,
            )
            if role != MessageRole.TOOL:
                schedule_on_commit(
                    _get_publish_session_event(),
                    session.session_uuid,
                    'message',
                    build_message_event_data(
                        msg,
                        session=session,
                        attachments=created_attachments,
                    ),
                    event_id=msg.id,
                )
                schedule_on_commit(
                    _get_publish_desk_event(),
                    'queue_update',
                    {
                        'reason': 'ai_chat_message',
                        'session_uuid': str(session.session_uuid),
                        'message_id': msg.id,
                        'status': session.status,
                    },
                    session_uuid=session.session_uuid,
                )
            return msg

    @staticmethod
    def get_session_conflict_state(session_pk: Any) -> tuple[bool, str]:
        current = ChatSession.objects.filter(pk=session_pk).only('is_escalated', 'status').first()
        if current is None:
            return False, ChatSessionStatus.RESOLVED
        return bool(current.is_escalated), current.status


save_chat_message = ChatSessionService.save_chat_message
