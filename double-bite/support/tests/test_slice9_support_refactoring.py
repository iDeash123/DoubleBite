import tempfile

from accounts.models import Role
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext

from support.models import (
    AITurnAuditLog,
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
from support.selectors import (
    _get_past_sessions_for_session,
    get_desk_queue,
    get_desk_session_context,
    get_logs_page_data,
    is_operator_connected,
)
from support.services import (
    ChatSessionService,
    SupportDeskService,
    save_chat_message,
)

User = get_user_model()


class Slice9SupportRefactoringTest(TestCase):
    def setUp(self) -> None:
        self.customer = User.objects.create_user(
            email='slice9_sup_cust@example.com',
            password='StrongPassword123!',
            role=Role.CUSTOMER,
        )
        self.operator = User.objects.create_user(
            email='slice9_sup_op@example.com',
            password='StrongPassword123!',
            role=Role.RESTAURANT_ADMIN,
        )

    def test_p0_4_save_chat_message_skips_ai_after_operator_takeover_or_resolve(self) -> None:
        session = ChatSession.objects.create(
            user=self.customer,
            status=ChatSessionStatus.ACTIVE,
        )
        SupportDeskService.proactive_takeover(session, self.operator)
        skipped = save_chat_message(
            session.session_uuid,
            MessageRole.ASSISTANT,
            'Запізніла відповідь AI',
            skip_if_operator_taken=True,
        )
        self.assertIsNone(skipped)
        self.assertFalse(
            session.messages.filter(role=MessageRole.ASSISTANT).exists()
        )

        tg_session = ChatSession.objects.create(
            guest_token='slice9-tg-guest',
            status=ChatSessionStatus.ESCALATED,
            is_escalated=True,
            assigned_operator=None,
        )
        SupportTicket.objects.create(
            session=tg_session,
            reason=TicketReason.HUMAN_REQUESTED,
            details='tg claim',
            status=TicketStatus.IN_PROGRESS,
        )
        skipped_tg = save_chat_message(
            tg_session.session_uuid,
            MessageRole.ASSISTANT,
            'AI не має перебивати TG оператора',
            skip_if_operator_taken=True,
        )
        self.assertIsNone(skipped_tg)

        resolved_session = ChatSession.objects.create(
            user=self.customer,
            status=ChatSessionStatus.RESOLVED,
        )
        skipped_resolved = save_chat_message(
            resolved_session.session_uuid,
            MessageRole.ASSISTANT,
            'AI не має писати у закриту сесію',
            skip_if_operator_taken=True,
        )
        self.assertIsNone(skipped_resolved)

    def test_p0_4_preserves_inv19_ai_reply_when_ai_self_escalates(self) -> None:
        session = ChatSession.objects.create(
            user=self.customer,
            status=ChatSessionStatus.ACTIVE,
        )
        ticket = ChatSessionService.escalate_session(
            session=session,
            reason=TicketReason.COMPLAINT,
            details='Холодна піца',
        )
        self.assertEqual(ticket.status, TicketStatus.OPEN)
        self.assertIsNone(session.assigned_operator_id)

        saved = save_chat_message(
            session.session_uuid,
            MessageRole.ASSISTANT,
            'Передав вашу скаргу оператору, надішліть будь ласка фото.',
            skip_if_operator_taken=True,
        )
        self.assertIsNotNone(saved)
        self.assertEqual(saved.role, MessageRole.ASSISTANT)

    def test_p1_1_selector_query_optimizations(self) -> None:
        session = ChatSession.objects.create(
            user=self.customer,
            status=ChatSessionStatus.ESCALATED,
            is_escalated=True,
        )
        ticket = SupportTicket.objects.create(
            session=session,
            reason=TicketReason.HUMAN_REQUESTED,
            details='Тест',
            status=TicketStatus.OPEN,
        )
        AITurnAuditLog.objects.create(
            session=session,
            model_used='gemini-2.5-flash',
            rounds_used=1,
            verifier_passed=True,
        )

        with self.assertNumQueries(0):
            self.assertFalse(is_operator_connected(session, ticket=ticket))
            ticket.status = TicketStatus.IN_PROGRESS
            self.assertTrue(is_operator_connected(session, ticket=ticket))

        with CaptureQueriesContext(connection) as ctx_queue:
            get_desk_queue(tab='waiting', current_operator=self.operator)
        ticket_order_joins = [
            q['sql']
            for q in ctx_queue.captured_queries
            if 'support_supportticket' in q['sql'].lower()
            and 'orders_order' in q['sql'].lower()
        ]
        self.assertEqual(ticket_order_joins, [])

        with CaptureQueriesContext(connection) as ctx_ctx:
            desk_ctx = get_desk_session_context(session, current_operator=self.operator)
        self.assertEqual(desk_ctx['audit_logs']['total_count'], 1)
        audit_count_queries = [
            q['sql']
            for q in ctx_ctx.captured_queries
            if 'support_aiturnauditlog' in q['sql'].lower()
            and 'count(' in q['sql'].lower()
        ]
        self.assertEqual(audit_count_queries, [])

        with CaptureQueriesContext(connection) as ctx_logs:
            staff_logs = get_logs_page_data({'tab': 'staff'})
        self.assertEqual(staff_logs['available_models'], [])
        distinct_model_queries = [
            q['sql']
            for q in ctx_logs.captured_queries
            if 'distinct' in q['sql'].lower() and 'model_used' in q['sql'].lower()
        ]
        self.assertEqual(distinct_model_queries, [])

    def test_p1_4_past_session_preview_shows_photo_for_attachment_only_message(self) -> None:
        past_session = ChatSession.objects.create(
            user=self.customer,
            status=ChatSessionStatus.RESOLVED,
        )
        current_session = ChatSession.objects.create(
            user=self.customer,
            status=ChatSessionStatus.ACTIVE,
        )
        msg = ChatMessage.objects.create(
            session=past_session,
            role=MessageRole.USER,
            source=MessageSource.WEB,
            content='',
        )
        with tempfile.TemporaryDirectory() as tmp_media, override_settings(MEDIA_ROOT=tmp_media):
            att = ChatAttachment(
                session=past_session,
                message=msg,
                uploader_user=self.customer,
                original_mime='image/webp',
                size_bytes=16,
                width=100,
                height=100,
                sha256_hash='a' * 64,
            )
            att.file.save('slice9_past.webp', ContentFile(b'RIFF0000WEBPVP8 '), save=True)

            summaries = _get_past_sessions_for_session(current_session)
            self.assertEqual(len(summaries), 1)
            self.assertEqual(summaries[0].preview, 'Фото')
