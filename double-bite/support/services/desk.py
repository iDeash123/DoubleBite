import uuid
from collections.abc import Sequence
from typing import Any

from config.transactions import schedule_on_commit
from django.db import IntegrityError, transaction
from django.utils import timezone

from support.audit import record_staff_audit
from support.media import ValidatedImage, create_chat_attachment
from support.models import (
    ChatAttachment,
    ChatMessage,
    ChatSession,
    ChatSessionStatus,
    MessageRole,
    MessageSource,
    StaffAuditDomain,
    SupportTicket,
    TicketReason,
    TicketStatus,
)
from support.realtime import build_message_event_data, build_status_event_data

from .exceptions import (
    DeskActionResult,
    InvalidSessionStateError,
    SessionOwnershipConflictError,
)
from .working_hours import (
    _ACTIVE_SESSION_STATUSES,
    _CUSTOMER_MESSAGE_SOURCES,
    _OPEN_TICKET_STATUSES,
    _OPERATOR_MESSAGE_SOURCES,
    _get_publish_desk_event,
    _get_publish_session_event,
    _lock_session,
    _require_operator,
    _resolve_customer_phone,
    _sqlite_support_guard,
    _sync_session_attrs,
    _validate_message_content,
    _validate_message_source,
    get_operator_display_name,
)


def _proactive_takeover_locked(
    locked_session: ChatSession,
    operator: Any,
    details: str = '',
    *,
    ip_address: str = '',
) -> DeskActionResult:
    now = timezone.now()
    cleaned_details = (
        str(details or '').strip()[:1000] or 'Менеджер перехопив діалог із AI.'
    )
    before_state = {
        'session_status': locked_session.status,
        'assigned_operator_id': locked_session.assigned_operator_id,
    }

    ticket = (
        SupportTicket.objects.select_for_update()
        .filter(session=locked_session, status__in=_OPEN_TICKET_STATUSES)
        .order_by('-created_at', '-id')
        .first()
    )
    if ticket is not None:
        ticket.status = TicketStatus.IN_PROGRESS
        ticket.assigned_operator = operator
        ticket.save(update_fields=['status', 'assigned_operator'])
    else:
        ticket = SupportTicket.objects.create(
            session=locked_session,
            customer_phone=_resolve_customer_phone(locked_session),
            reason=TicketReason.OPERATOR_TAKEOVER,
            details=cleaned_details,
            status=TicketStatus.IN_PROGRESS,
            assigned_operator=operator,
        )

    sys_msg = ChatMessage.objects.create(
        session=locked_session,
        role=MessageRole.SYSTEM,
        source=MessageSource.SYSTEM,
        content='До діалогу підключився адміністратор ресторану.',
    )
    locked_session.status = ChatSessionStatus.ESCALATED
    locked_session.is_escalated = True
    locked_session.escalation_reason = cleaned_details
    locked_session.assigned_operator = operator
    locked_session.assigned_at = now
    locked_session.last_message_at = sys_msg.created_at
    locked_session.updated_at = sys_msg.created_at
    locked_session.save(
        update_fields=[
            'status',
            'is_escalated',
            'escalation_reason',
            'assigned_operator',
            'assigned_at',
            'last_message_at',
            'updated_at',
        ]
    )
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
        'operator_joined',
        build_status_event_data(
            locked_session,
            operator=operator,
            ticket=ticket,
            operator_connected=True,
            reason='proactive_takeover',
        ),
    )
    schedule_on_commit(
        _get_publish_desk_event(),
        'queue_update',
        {
            'reason': 'proactive_takeover',
            'session_uuid': str(locked_session.session_uuid),
            'ticket_id': ticket.id,
            'status': ChatSessionStatus.ESCALATED,
            'assigned_operator_id': operator.id,
            'assigned_operator_name': get_operator_display_name(operator),
        },
        session_uuid=locked_session.session_uuid,
    )
    from support.telegram import (
        sync_ticket_claimed_to_telegram,
        sync_ticket_escalated_to_telegram,
    )

    if ticket.telegram_thread_id is None:
        schedule_on_commit(sync_ticket_escalated_to_telegram, ticket.id)
    else:
        schedule_on_commit(
            sync_ticket_claimed_to_telegram,
            ticket.id,
            operator_name=get_operator_display_name(operator),
            is_takeover=True,
        )
    record_staff_audit(
        domain=StaffAuditDomain.SUPPORT,
        action='TICKET_CLAIMED',
        target_model='support.SupportTicket',
        target_id=str(ticket.id),
        actor=operator,
        before_state=before_state,
        after_state={
            'session_status': locked_session.status,
            'ticket_status': ticket.status,
            'assigned_operator_id': operator.id if operator is not None else None,
        },
        ip_address=ip_address,
    )
    return DeskActionResult(
        session=locked_session,
        ticket=ticket,
        system_message=sys_msg,
    )


class SupportDeskService:
    @staticmethod
    def claim_session(
        session: ChatSession | uuid.UUID | str,
        operator: Any,
        *,
        source: str = MessageSource.WEB,
        actor_name: str = '',
        expected_ticket_id: int | None = None,
        ip_address: str = '',
    ) -> DeskActionResult:
        validated_source = _validate_message_source(
            source, allowed=_OPERATOR_MESSAGE_SOURCES
        )
        _require_operator(
            operator,
            allow_none=(validated_source == MessageSource.TELEGRAM),
        )
        resolved_actor = (
            get_operator_display_name(operator)
            if operator is not None
            else (actor_name.strip() or 'Адміністратор (Telegram)')
        )
        with _sqlite_support_guard(), transaction.atomic():
            locked_session = _lock_session(session)
            if locked_session.status != ChatSessionStatus.ESCALATED:
                raise InvalidSessionStateError(
                    'Взяти в роботу можна лише ескальовану сесію.'
                )

            if expected_ticket_id is not None:
                expected_ticket = (
                    SupportTicket.objects.select_for_update()
                    .filter(pk=expected_ticket_id, session=locked_session)
                    .first()
                )
                if (
                    expected_ticket is None
                    or expected_ticket.status not in _OPEN_TICKET_STATUSES
                ):
                    raise InvalidSessionStateError('Тікет вже закрито.')

            ticket = (
                SupportTicket.objects.select_for_update()
                .filter(session=locked_session, status__in=_OPEN_TICKET_STATUSES)
                .order_by('-created_at', '-id')
                .first()
            )

            if locked_session.assigned_operator_id is not None:
                if operator is None or locked_session.assigned_operator_id != operator.id:
                    owner = locked_session.assigned_operator
                    raise SessionOwnershipConflictError(
                        f'Діалог вже веде {get_operator_display_name(owner)}.',
                        owner=owner,
                    )
                if ticket is not None and (
                    ticket.status != TicketStatus.IN_PROGRESS
                    or ticket.assigned_operator_id != operator.id
                ):
                    ticket.status = TicketStatus.IN_PROGRESS
                    ticket.assigned_operator = operator
                    ticket.save(update_fields=['status', 'assigned_operator'])
                _sync_session_attrs(session, locked_session)
                return DeskActionResult(
                    session=locked_session,
                    ticket=ticket,
                    system_message=None,
                )

            if (
                operator is None
                and ticket is not None
                and ticket.status == TicketStatus.IN_PROGRESS
            ):
                raise SessionOwnershipConflictError(
                    'Звернення вже взято в роботу.',
                    owner=None,
                )

            now = timezone.now()
            before_state = {
                'session_status': locked_session.status,
                'assigned_operator_id': locked_session.assigned_operator_id,
                'ticket_status': ticket.status if ticket is not None else None,
            }
            already_in_progress = (
                ticket is not None and ticket.status == TicketStatus.IN_PROGRESS
            )
            sys_msg: ChatMessage | None = None
            session_update_fields = ['updated_at']
            if not already_in_progress:
                sys_msg = ChatMessage.objects.create(
                    session=locked_session,
                    role=MessageRole.SYSTEM,
                    source=MessageSource.SYSTEM,
                    content='До діалогу підключився адміністратор ресторану.',
                )
                locked_session.last_message_at = sys_msg.created_at
                locked_session.updated_at = sys_msg.created_at
                session_update_fields.append('last_message_at')
            else:
                locked_session.updated_at = now

            if operator is not None:
                locked_session.assigned_operator = operator
                locked_session.assigned_at = now
                session_update_fields.extend(['assigned_operator', 'assigned_at'])

            locked_session.save(update_fields=session_update_fields)
            if ticket is not None:
                ticket_fields: list[str] = []
                if ticket.status != TicketStatus.IN_PROGRESS:
                    ticket.status = TicketStatus.IN_PROGRESS
                    ticket_fields.append('status')
                if operator is not None and ticket.assigned_operator_id != operator.id:
                    ticket.assigned_operator = operator
                    ticket_fields.append('assigned_operator')
                if ticket_fields:
                    ticket.save(update_fields=ticket_fields)

            _sync_session_attrs(session, locked_session)
            if sys_msg is not None:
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
                'operator_joined',
                build_status_event_data(
                    locked_session,
                    operator=operator,
                    ticket=ticket,
                    operator_connected=True,
                    reason='claimed',
                ),
            )
            schedule_on_commit(
                _get_publish_desk_event(),
                'queue_update',
                {
                    'reason': 'claimed',
                    'session_uuid': str(locked_session.session_uuid),
                    'ticket_id': ticket.id if ticket is not None else None,
                    'status': ChatSessionStatus.ESCALATED,
                    'assigned_operator_id': operator.id if operator is not None else None,
                    'assigned_operator_name': resolved_actor,
                },
                session_uuid=locked_session.session_uuid,
            )
            if ticket is not None:
                from support.telegram import sync_ticket_claimed_to_telegram

                schedule_on_commit(
                    sync_ticket_claimed_to_telegram,
                    ticket.id,
                    operator_name=resolved_actor,
                    is_takeover=False,
                )
            record_staff_audit(
                domain=StaffAuditDomain.SUPPORT,
                action='TICKET_CLAIMED',
                target_model=(
                    'support.SupportTicket' if ticket is not None else 'support.ChatSession'
                ),
                target_id=(
                    str(ticket.id) if ticket is not None else str(locked_session.session_uuid)
                ),
                actor=operator,
                before_state=before_state,
                after_state={
                    'session_status': locked_session.status,
                    'assigned_operator_id': locked_session.assigned_operator_id,
                    'ticket_status': ticket.status if ticket is not None else None,
                    'source': validated_source,
                },
                ip_address=ip_address,
            )
            return DeskActionResult(
                session=locked_session,
                ticket=ticket,
                system_message=sys_msg,
            )

    @staticmethod
    def proactive_takeover(
        session: ChatSession | uuid.UUID | str,
        operator: Any,
        details: str = '',
        *,
        ip_address: str = '',
    ) -> DeskActionResult:
        _require_operator(operator)
        with _sqlite_support_guard(), transaction.atomic():
            locked_session = _lock_session(session)
            if locked_session.status != ChatSessionStatus.ACTIVE:
                raise InvalidSessionStateError(
                    'Проактивно перехопити можна лише активну AI-сесію.'
                )
            result = _proactive_takeover_locked(
                locked_session,
                operator,
                details=details,
                ip_address=ip_address,
            )
            _sync_session_attrs(session, locked_session)
            return result

    @staticmethod
    def takeover_session(
        session: ChatSession | uuid.UUID | str,
        operator: Any,
        *,
        allow_proactive: bool = False,
        details: str = '',
        ip_address: str = '',
    ) -> DeskActionResult:
        _require_operator(operator)
        with _sqlite_support_guard(), transaction.atomic():
            locked_session = _lock_session(session)
            if locked_session.status == ChatSessionStatus.ACTIVE:
                if allow_proactive:
                    result = _proactive_takeover_locked(
                        locked_session,
                        operator,
                        details=details,
                        ip_address=ip_address,
                    )
                    _sync_session_attrs(session, locked_session)
                    return result
                raise InvalidSessionStateError(
                    'Для перехоплення активної AI-сесії використайте проактивне перехоплення.'
                )
            if locked_session.status != ChatSessionStatus.ESCALATED:
                raise InvalidSessionStateError(
                    'Перехопити можна лише ескальовану сесію.'
                )

            ticket = (
                SupportTicket.objects.select_for_update()
                .filter(session=locked_session, status__in=_OPEN_TICKET_STATUSES)
                .order_by('-created_at', '-id')
                .first()
            )
            if locked_session.assigned_operator_id == operator.id:
                if ticket is not None and (
                    ticket.status != TicketStatus.IN_PROGRESS
                    or ticket.assigned_operator_id != operator.id
                ):
                    ticket.status = TicketStatus.IN_PROGRESS
                    ticket.assigned_operator = operator
                    ticket.save(update_fields=['status', 'assigned_operator'])
                _sync_session_attrs(session, locked_session)
                return DeskActionResult(
                    session=locked_session,
                    ticket=ticket,
                    system_message=None,
                )

            before_state = {
                'session_status': locked_session.status,
                'assigned_operator_id': locked_session.assigned_operator_id,
                'ticket_status': ticket.status if ticket is not None else None,
            }
            had_previous_operator = locked_session.assigned_operator_id is not None
            sys_text = (
                'Діалог продовжить інший адміністратор ресторану.'
                if had_previous_operator
                else 'До діалогу підключився адміністратор ресторану.'
            )
            now = timezone.now()
            sys_msg = ChatMessage.objects.create(
                session=locked_session,
                role=MessageRole.SYSTEM,
                source=MessageSource.SYSTEM,
                content=sys_text,
            )
            locked_session.assigned_operator = operator
            locked_session.assigned_at = now
            locked_session.last_message_at = sys_msg.created_at
            locked_session.updated_at = sys_msg.created_at
            locked_session.save(
                update_fields=[
                    'assigned_operator',
                    'assigned_at',
                    'last_message_at',
                    'updated_at',
                ]
            )
            if ticket is not None:
                ticket.status = TicketStatus.IN_PROGRESS
                ticket.assigned_operator = operator
                ticket.save(update_fields=['status', 'assigned_operator'])

            _sync_session_attrs(session, locked_session)
            takeover_reason = 'takeover' if had_previous_operator else 'claimed'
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
                'operator_joined',
                build_status_event_data(
                    locked_session,
                    operator=operator,
                    ticket=ticket,
                    operator_connected=True,
                    reason=takeover_reason,
                ),
            )
            schedule_on_commit(
                _get_publish_desk_event(),
                'queue_update',
                {
                    'reason': takeover_reason,
                    'session_uuid': str(locked_session.session_uuid),
                    'ticket_id': ticket.id if ticket is not None else None,
                    'status': ChatSessionStatus.ESCALATED,
                    'assigned_operator_id': operator.id,
                    'assigned_operator_name': get_operator_display_name(operator),
                },
                session_uuid=locked_session.session_uuid,
            )
            if ticket is not None:
                from support.telegram import sync_ticket_claimed_to_telegram

                schedule_on_commit(
                    sync_ticket_claimed_to_telegram,
                    ticket.id,
                    operator_name=get_operator_display_name(operator),
                    is_takeover=had_previous_operator,
                )
            record_staff_audit(
                domain=StaffAuditDomain.SUPPORT,
                action='TICKET_CLAIMED',
                target_model=(
                    'support.SupportTicket' if ticket is not None else 'support.ChatSession'
                ),
                target_id=(
                    str(ticket.id) if ticket is not None else str(locked_session.session_uuid)
                ),
                actor=operator,
                before_state=before_state,
                after_state={
                    'session_status': locked_session.status,
                    'assigned_operator_id': locked_session.assigned_operator_id,
                    'ticket_status': ticket.status if ticket is not None else None,
                    'takeover': had_previous_operator,
                },
                ip_address=ip_address,
            )
            return DeskActionResult(
                session=locked_session,
                ticket=ticket,
                system_message=sys_msg,
            )

    @staticmethod
    def send_customer_message(
        session: ChatSession | uuid.UUID | str,
        content: str,
        *,
        source: str = MessageSource.WEB,
        attachments: Sequence[ValidatedImage] | None = None,
    ) -> ChatMessage:
        validated_images = list(attachments or ())
        cleaned = _validate_message_content(
            content,
            allow_empty=bool(validated_images),
        )
        validated_source = _validate_message_source(
            source, allowed=_CUSTOMER_MESSAGE_SOURCES
        )
        with _sqlite_support_guard(), transaction.atomic():
            locked_session = _lock_session(session)
            if locked_session.status != ChatSessionStatus.ESCALATED:
                raise InvalidSessionStateError(
                    'Повідомлення оператору можна надсилати лише в ескальованій сесії.'
                )
            msg = ChatMessage.objects.create(
                session=locked_session,
                role=MessageRole.USER,
                source=validated_source,
                content=cleaned,
            )
            created_attachments: list[ChatAttachment] = [
                create_chat_attachment(
                    locked_session,
                    validated_img,
                    message=msg,
                    uploader_user=locked_session.user,
                    guest_token=locked_session.guest_token,
                )
                for validated_img in validated_images
            ]
            locked_session.last_message_at = msg.created_at
            locked_session.updated_at = msg.created_at
            locked_session.save(
                update_fields=['last_message_at', 'updated_at']
            )
            _sync_session_attrs(session, locked_session)
            schedule_on_commit(
                _get_publish_session_event(),
                locked_session.session_uuid,
                'message',
                build_message_event_data(
                    msg,
                    session=locked_session,
                    attachments=created_attachments,
                ),
                event_id=msg.id,
            )
            schedule_on_commit(
                _get_publish_desk_event(),
                'queue_update',
                {
                    'reason': 'customer_message',
                    'session_uuid': str(locked_session.session_uuid),
                    'message_id': msg.id,
                    'status': locked_session.status,
                },
                session_uuid=locked_session.session_uuid,
            )
            from support.telegram import sync_customer_message_to_telegram

            schedule_on_commit(sync_customer_message_to_telegram, msg.id)
            return msg

    @staticmethod
    def send_operator_message(
        session: ChatSession | uuid.UUID | str,
        operator: Any,
        content: str,
        *,
        source: str = MessageSource.WEB,
        telegram_message_id: int | None = None,
        actor_name: str = '',
        attachments: Sequence[ValidatedImage] | None = None,
        telegram_file_unique_ids: Sequence[str] | None = None,
    ) -> ChatMessage:
        validated_source = _validate_message_source(
            source, allowed=_OPERATOR_MESSAGE_SOURCES
        )
        _require_operator(
            operator,
            allow_none=(validated_source == MessageSource.TELEGRAM),
        )
        validated_images = list(attachments or ())
        cleaned = _validate_message_content(
            content,
            allow_empty=bool(validated_images),
        )
        if telegram_message_id is not None and (
            isinstance(telegram_message_id, bool)
            or not isinstance(telegram_message_id, int)
            or telegram_message_id <= 0
        ):
            raise ValueError('telegram_message_id must be a positive integer')

        unique_ids = [
            str(uid or '').strip()[:128] for uid in (telegram_file_unique_ids or ())
        ]
        non_empty_unique_ids = [uid for uid in unique_ids if uid]

        resolved_tg_actor = (
            get_operator_display_name(operator)
            if operator is not None
            else (actor_name.strip() or 'Адміністратор (Telegram)')
        )

        with _sqlite_support_guard(), transaction.atomic():
            locked_session = _lock_session(session)
            if telegram_message_id is not None:
                existing_msg = (
                    ChatMessage.objects.select_related('session', 'sender_user')
                    .filter(telegram_message_id=telegram_message_id)
                    .first()
                )
                if existing_msg is not None:
                    _sync_session_attrs(session, locked_session)
                    return existing_msg
            if non_empty_unique_ids:
                existing_att = (
                    ChatAttachment.objects.select_related(
                        'message',
                        'message__session',
                        'message__sender_user',
                    )
                    .filter(
                        session=locked_session,
                        telegram_file_unique_id__in=non_empty_unique_ids,
                        message__isnull=False,
                    )
                    .first()
                )
                if existing_att is not None and existing_att.message is not None:
                    _sync_session_attrs(session, locked_session)
                    return existing_att.message

            if locked_session.status != ChatSessionStatus.ESCALATED:
                raise InvalidSessionStateError(
                    'Відповідати можна лише в ескальованій сесії.'
                )

            session_update_fields = [
                'last_message_at',
                'operator_last_read_id',
                'updated_at',
            ]

            auto_join_sys_msg: ChatMessage | None = None
            auto_join_ticket: SupportTicket | None = None
            operator_assigned_now = False
            if validated_source == MessageSource.TELEGRAM:
                ticket = (
                    SupportTicket.objects.select_for_update()
                    .filter(session=locked_session, status__in=_OPEN_TICKET_STATUSES)
                    .order_by('-created_at', '-id')
                    .first()
                )
                auto_join_ticket = ticket
                was_already_in_progress = (
                    ticket is not None and ticket.status == TicketStatus.IN_PROGRESS
                )
                became_in_progress = False
                if ticket is not None:
                    ticket_fields: list[str] = []
                    if ticket.status == TicketStatus.OPEN:
                        ticket.status = TicketStatus.IN_PROGRESS
                        ticket_fields.append('status')
                        became_in_progress = True
                    if operator is not None and ticket.assigned_operator_id is None:
                        ticket.assigned_operator = operator
                        ticket_fields.append('assigned_operator')
                    if ticket_fields:
                        ticket.save(update_fields=ticket_fields)
                if operator is not None and locked_session.assigned_operator_id is None:
                    locked_session.assigned_operator = operator
                    locked_session.assigned_at = timezone.now()
                    session_update_fields.extend(['assigned_operator', 'assigned_at'])
                    operator_assigned_now = True
                    if not was_already_in_progress:
                        became_in_progress = True
                if became_in_progress:
                    auto_join_sys_msg = ChatMessage.objects.create(
                        session=locked_session,
                        role=MessageRole.SYSTEM,
                        source=MessageSource.SYSTEM,
                        content='До діалогу підключився адміністратор ресторану.',
                    )
            else:
                if locked_session.assigned_operator_id is None:
                    raise SessionOwnershipConflictError(
                        'Спочатку візьміть звернення в роботу.',
                        owner=None,
                    )
                if locked_session.assigned_operator_id != operator.id:
                    owner = locked_session.assigned_operator
                    raise SessionOwnershipConflictError(
                        f'Діалог веде {get_operator_display_name(owner)}.',
                        owner=owner,
                    )

            try:
                with transaction.atomic():
                    msg = ChatMessage.objects.create(
                        session=locked_session,
                        role=MessageRole.OPERATOR,
                        sender_user=operator,
                        source=validated_source,
                        telegram_message_id=telegram_message_id,
                        content=cleaned,
                    )
            except IntegrityError:
                if telegram_message_id is not None:
                    existing_msg = (
                        ChatMessage.objects.select_related('session', 'sender_user')
                        .filter(telegram_message_id=telegram_message_id)
                        .first()
                    )
                    if existing_msg is not None:
                        _sync_session_attrs(session, locked_session)
                        return existing_msg
                raise

            created_attachments: list[ChatAttachment] = []
            synced_ts = (
                timezone.now() if validated_source == MessageSource.TELEGRAM else None
            )
            for idx, validated_img in enumerate(validated_images):
                tg_uid = unique_ids[idx] if idx < len(unique_ids) else ''
                created_attachments.append(
                    create_chat_attachment(
                        locked_session,
                        validated_img,
                        message=msg,
                        uploader_user=operator,
                        guest_token='',
                        telegram_file_unique_id=tg_uid,
                        synced_to_telegram_at=synced_ts,
                    )
                )

            locked_session.last_message_at = msg.created_at
            locked_session.operator_last_read_id = max(
                locked_session.operator_last_read_id,
                msg.id,
            )
            locked_session.updated_at = msg.created_at
            locked_session.save(update_fields=session_update_fields)
            _sync_session_attrs(session, locked_session)

            if auto_join_sys_msg is not None:
                schedule_on_commit(
                    _get_publish_session_event(),
                    locked_session.session_uuid,
                    'message',
                    build_message_event_data(
                        auto_join_sys_msg, session=locked_session
                    ),
                    event_id=auto_join_sys_msg.id,
                )
            if auto_join_sys_msg is not None or operator_assigned_now:
                schedule_on_commit(
                    _get_publish_session_event(),
                    locked_session.session_uuid,
                    'operator_joined',
                    build_status_event_data(
                        locked_session,
                        operator=operator,
                        ticket=auto_join_ticket,
                        operator_connected=True,
                        reason='telegram_auto_claim',
                    ),
                )
            if (
                validated_source == MessageSource.TELEGRAM
                and auto_join_ticket is not None
                and (auto_join_sys_msg is not None or operator_assigned_now)
            ):
                from support.telegram import sync_ticket_card_updated_to_telegram

                schedule_on_commit(
                    sync_ticket_card_updated_to_telegram,
                    auto_join_ticket.id,
                    actor_name=resolved_tg_actor,
                )
            schedule_on_commit(
                _get_publish_session_event(),
                locked_session.session_uuid,
                'message',
                build_message_event_data(
                    msg,
                    session=locked_session,
                    operator_name=(
                        get_operator_display_name(operator)
                        if operator is not None
                        else (actor_name.strip() or 'Адміністратор ресторану')
                    ),
                    attachments=created_attachments,
                ),
                event_id=msg.id,
            )
            schedule_on_commit(
                _get_publish_desk_event(),
                'queue_update',
                {
                    'reason': 'operator_message',
                    'session_uuid': str(locked_session.session_uuid),
                    'message_id': msg.id,
                    'status': locked_session.status,
                },
                session_uuid=locked_session.session_uuid,
            )
            if validated_source == MessageSource.WEB:
                from support.telegram import sync_operator_message_to_telegram

                schedule_on_commit(sync_operator_message_to_telegram, msg.id)
            return msg

    @staticmethod
    def return_to_ai(
        session: ChatSession | uuid.UUID | str,
        operator: Any,
        *,
        source: str = MessageSource.WEB,
        actor_name: str = '',
        expected_ticket_id: int | None = None,
        ip_address: str = '',
    ) -> DeskActionResult:
        validated_source = _validate_message_source(
            source, allowed=_OPERATOR_MESSAGE_SOURCES
        )
        _require_operator(
            operator,
            allow_none=(validated_source == MessageSource.TELEGRAM),
        )
        resolved_actor = (
            get_operator_display_name(operator)
            if operator is not None
            else actor_name.strip()
        )
        with _sqlite_support_guard(), transaction.atomic():
            locked_session = _lock_session(session)
            if locked_session.status != ChatSessionStatus.ESCALATED:
                raise InvalidSessionStateError(
                    'Повернути AI можна лише для ескальованої сесії.'
                )

            if expected_ticket_id is not None:
                expected_ticket = (
                    SupportTicket.objects.select_for_update()
                    .filter(pk=expected_ticket_id, session=locked_session)
                    .first()
                )
                if (
                    expected_ticket is None
                    or expected_ticket.status not in _OPEN_TICKET_STATUSES
                ):
                    raise InvalidSessionStateError('Тікет вже закрито.')

            now = timezone.now()
            open_tickets = list(
                SupportTicket.objects.select_for_update()
                .filter(session=locked_session, status__in=_OPEN_TICKET_STATUSES)
                .order_by('-created_at', '-id')
            )
            ticket = open_tickets[0] if open_tickets else None
            before_state = {
                'session_status': locked_session.status,
                'assigned_operator_id': locked_session.assigned_operator_id,
                'ticket_status': ticket.status if ticket is not None else None,
            }
            if open_tickets:
                SupportTicket.objects.filter(
                    pk__in=[t.pk for t in open_tickets]
                ).update(
                    status=TicketStatus.RESOLVED,
                    resolved_at=now,
                )
                ticket.status = TicketStatus.RESOLVED
                ticket.resolved_at = now

            sys_msg = ChatMessage.objects.create(
                session=locked_session,
                role=MessageRole.SYSTEM,
                source=MessageSource.SYSTEM,
                content=(
                    'Адміністратор завершив діалог. '
                    'Далі вам допомагає AI-консьєрж Double Bite.'
                ),
            )
            locked_session.status = ChatSessionStatus.ACTIVE
            locked_session.is_escalated = False
            locked_session.assigned_operator = None
            locked_session.assigned_at = None
            locked_session.last_message_at = sys_msg.created_at
            locked_session.updated_at = sys_msg.created_at
            locked_session.save(
                update_fields=[
                    'status',
                    'is_escalated',
                    'assigned_operator',
                    'assigned_at',
                    'last_message_at',
                    'updated_at',
                ]
            )
            _sync_session_attrs(session, locked_session)
            record_staff_audit(
                domain=StaffAuditDomain.SUPPORT,
                action='RETURN_TO_AI',
                target_model=(
                    'support.SupportTicket' if ticket is not None else 'support.ChatSession'
                ),
                target_id=(
                    str(ticket.id) if ticket is not None else str(locked_session.session_uuid)
                ),
                actor=operator,
                before_state=before_state,
                after_state={
                    'session_status': locked_session.status,
                    'assigned_operator_id': None,
                    'ticket_status': ticket.status if ticket is not None else None,
                    'source': validated_source,
                },
                ip_address=ip_address,
            )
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
                    operator=None,
                    ticket=ticket,
                    operator_connected=False,
                    reason='returned_to_ai',
                ),
            )
            schedule_on_commit(
                _get_publish_desk_event(),
                'queue_update',
                {
                    'reason': 'returned_to_ai',
                    'session_uuid': str(locked_session.session_uuid),
                    'ticket_id': ticket.id if ticket is not None else None,
                    'status': ChatSessionStatus.ACTIVE,
                },
                session_uuid=locked_session.session_uuid,
            )
            if ticket is not None:
                from support.telegram import sync_ticket_closed_to_telegram

                schedule_on_commit(
                    sync_ticket_closed_to_telegram,
                    ticket.id,
                    outcome='returned_to_ai',
                    actor_name=resolved_actor,
                )
            return DeskActionResult(
                session=locked_session,
                ticket=ticket,
                system_message=sys_msg,
            )

    @staticmethod
    def resolve_session(
        session: ChatSession | uuid.UUID | str,
        operator: Any,
        *,
        source: str = MessageSource.WEB,
        actor_name: str = '',
        expected_ticket_id: int | None = None,
        ip_address: str = '',
    ) -> DeskActionResult:
        validated_source = _validate_message_source(
            source, allowed=_OPERATOR_MESSAGE_SOURCES
        )
        _require_operator(
            operator,
            allow_none=(validated_source == MessageSource.TELEGRAM),
        )
        resolved_actor = (
            get_operator_display_name(operator)
            if operator is not None
            else actor_name.strip()
        )
        with _sqlite_support_guard(), transaction.atomic():
            locked_session = _lock_session(session)
            if locked_session.status not in _ACTIVE_SESSION_STATUSES:
                raise InvalidSessionStateError('Сесію чату вже завершено.')

            if expected_ticket_id is not None:
                expected_ticket = (
                    SupportTicket.objects.select_for_update()
                    .filter(pk=expected_ticket_id, session=locked_session)
                    .first()
                )
                if (
                    expected_ticket is None
                    or expected_ticket.status not in _OPEN_TICKET_STATUSES
                ):
                    raise InvalidSessionStateError('Тікет вже закрито.')

            now = timezone.now()
            open_tickets = list(
                SupportTicket.objects.select_for_update()
                .filter(session=locked_session, status__in=_OPEN_TICKET_STATUSES)
                .order_by('-created_at', '-id')
            )
            ticket = open_tickets[0] if open_tickets else None
            before_state = {
                'session_status': locked_session.status,
                'assigned_operator_id': locked_session.assigned_operator_id,
                'ticket_status': ticket.status if ticket is not None else None,
            }
            if open_tickets:
                SupportTicket.objects.filter(
                    pk__in=[t.pk for t in open_tickets]
                ).update(
                    status=TicketStatus.RESOLVED,
                    resolved_at=now,
                )
                ticket.status = TicketStatus.RESOLVED
                ticket.resolved_at = now

            sys_msg = ChatMessage.objects.create(
                session=locked_session,
                role=MessageRole.SYSTEM,
                source=MessageSource.SYSTEM,
                content=(
                    'Звернення завершено. Якщо виникнуть нові запитання — '
                    'натисніть «Новий діалог».'
                ),
            )
            locked_session.status = ChatSessionStatus.RESOLVED
            locked_session.is_escalated = False
            locked_session.assigned_operator = None
            locked_session.assigned_at = None
            locked_session.last_message_at = sys_msg.created_at
            locked_session.updated_at = sys_msg.created_at
            locked_session.save(
                update_fields=[
                    'status',
                    'is_escalated',
                    'assigned_operator',
                    'assigned_at',
                    'last_message_at',
                    'updated_at',
                ]
            )
            _sync_session_attrs(session, locked_session)
            record_staff_audit(
                domain=StaffAuditDomain.SUPPORT,
                action='TICKET_RESOLVED',
                target_model=(
                    'support.SupportTicket' if ticket is not None else 'support.ChatSession'
                ),
                target_id=(
                    str(ticket.id) if ticket is not None else str(locked_session.session_uuid)
                ),
                actor=operator,
                before_state=before_state,
                after_state={
                    'session_status': locked_session.status,
                    'assigned_operator_id': None,
                    'ticket_status': ticket.status if ticket is not None else None,
                    'source': validated_source,
                },
                ip_address=ip_address,
            )
            from support.memory import update_customer_memory_from_session

            schedule_on_commit(
                update_customer_memory_from_session,
                locked_session.session_uuid,
            )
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
                'session_resolved',
                build_status_event_data(
                    locked_session,
                    operator=None,
                    ticket=ticket,
                    operator_connected=False,
                    reason='resolved',
                ),
            )
            schedule_on_commit(
                _get_publish_desk_event(),
                'queue_update',
                {
                    'reason': 'resolved',
                    'session_uuid': str(locked_session.session_uuid),
                    'ticket_id': ticket.id if ticket is not None else None,
                    'status': ChatSessionStatus.RESOLVED,
                },
                session_uuid=locked_session.session_uuid,
            )
            if ticket is not None:
                from support.telegram import sync_ticket_closed_to_telegram

                schedule_on_commit(
                    sync_ticket_closed_to_telegram,
                    ticket.id,
                    outcome='resolved',
                    actor_name=resolved_actor,
                )
            return DeskActionResult(
                session=locked_session,
                ticket=ticket,
                system_message=sys_msg,
            )

    @staticmethod
    def mark_session_read(
        session: ChatSession | uuid.UUID | str,
        operator: Any,
        last_message_id: int | None = None,
    ) -> int:
        _require_operator(operator)
        if last_message_id is not None and (
            isinstance(last_message_id, bool)
            or not isinstance(last_message_id, int)
            or last_message_id < 0
        ):
            raise ValueError('last_message_id must be a non-negative integer')

        with _sqlite_support_guard(), transaction.atomic():
            locked_session = _lock_session(session)
            latest_id = (
                locked_session.messages.order_by('-id')
                .values_list('id', flat=True)
                .first()
                or 0
            )
            target_id = (
                latest_id
                if last_message_id is None
                else min(last_message_id, latest_id)
            )
            new_read_id = max(locked_session.operator_last_read_id, target_id)
            if new_read_id > locked_session.operator_last_read_id:
                locked_session.operator_last_read_id = new_read_id
                locked_session.save(update_fields=['operator_last_read_id'])
                schedule_on_commit(
                    _get_publish_desk_event(),
                    'queue_update',
                    {
                        'reason': 'marked_read',
                        'session_uuid': str(locked_session.session_uuid),
                    },
                    session_uuid=locked_session.session_uuid,
                )
            _sync_session_attrs(session, locked_session)
            return locked_session.operator_last_read_id
