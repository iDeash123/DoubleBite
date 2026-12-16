import json
import logging
from typing import Any

from config.transactions import schedule_on_commit
from django.contrib import admin
from django.db import transaction
from django.db.models import QuerySet
from django.http import HttpRequest
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html

from support.audit import record_staff_audit, staff_audit_context
from support.cache import invalidate_static_ai_prefix
from support.models import (
    AITurnAuditLog,
    ChatMessage,
    ChatSession,
    ChatSessionStatus,
    FAQKnowledge,
    StaffAuditDomain,
    StaffAuditLog,
    SupportTicket,
    TicketStatus,
)
from support.realtime import publish_desk_event, publish_session_event
from support.services import _sqlite_support_guard
from support.vector_search import (
    build_faq_embedding_text,
    get_embedding,
    get_embeddings_batch,
)

logger = logging.getLogger('support')

_FAQ_EMBEDDING_SOURCE_FIELDS = frozenset({'question', 'answer', 'category'})
_FAQ_ACTION_BATCH_SIZE = 32


def refresh_faq_embedding(faq_id: int) -> bool:
    faq = FAQKnowledge.objects.filter(pk=faq_id).first()
    if faq is None:
        return False
    text = build_faq_embedding_text(faq)
    if not text:
        return False
    vec = get_embedding(text)
    if vec is None:
        logger.warning(
            'Skipping embedding refresh for FAQ %s: embedding unavailable.',
            faq_id,
        )
        return False
    FAQKnowledge.objects.filter(pk=faq_id).update(embedding=vec)
    return True


class ChatMessageInline(admin.TabularInline):
    model = ChatMessage
    extra = 0
    fields = ('role', 'content', 'created_at')
    readonly_fields = ('created_at',)
    can_delete = False


@admin.register(ChatSession)
class ChatSessionAdmin(admin.ModelAdmin):
    list_display = (
        'session_uuid',
        'user',
        'status',
        'is_escalated',
        'assigned_operator',
        'created_at',
        'desk_link',
        'ai_logs_link',
    )
    list_filter = ('status', 'is_escalated', 'created_at')
    search_fields = ('session_uuid', 'user__email', 'escalation_reason')
    list_select_related = ('user', 'assigned_operator')
    readonly_fields = ('session_uuid', 'created_at', 'updated_at', 'desk_link', 'ai_logs_link')
    exclude = ('guest_token',)
    inlines = (ChatMessageInline,)

    @admin.display(description='Пульт підтримки')
    def desk_link(self, obj: ChatSession) -> str:
        url = reverse('support:desk_session', args=[obj.session_uuid])
        return format_html('<a href="{}">Відкрити чат у пульті</a>', url)

    @admin.display(description='Логи AI')
    def ai_logs_link(self, obj: ChatSession) -> str:
        admin_url = (
            reverse('admin:support_aiturnauditlog_changelist')
            + f'?session__session_uuid={obj.session_uuid}'
        )
        return format_html('<a href="{}">Логи AI сесії</a>', admin_url)


@admin.register(ChatMessage)
class ChatMessageAdmin(admin.ModelAdmin):
    list_display = ('id', 'session', 'role', 'content_snippet', 'created_at')
    list_filter = ('role', 'created_at')
    search_fields = ('content', 'session__session_uuid')
    readonly_fields = ('created_at',)

    def content_snippet(self, obj: ChatMessage) -> str:
        return obj.content[:50] + '...' if len(obj.content) > 50 else obj.content

    content_snippet.short_description = 'Вміст'


@admin.register(SupportTicket)
class SupportTicketAdmin(admin.ModelAdmin):
    list_display = (
        'id',
        'session',
        'order',
        'customer_phone',
        'reason',
        'status',
        'assigned_operator',
        'created_at',
        'resolved_at',
        'desk_link',
    )
    list_filter = ('status', 'reason', 'created_at')
    list_select_related = ('session', 'order', 'assigned_operator')
    search_fields = (
        'details',
        'customer_phone',
        'order__order_number',
        'session__session_uuid',
    )
    readonly_fields = ('created_at',)
    actions = ('mark_in_progress', 'mark_resolved')

    @admin.display(description='Пульт підтримки')
    def desk_link(self, obj: SupportTicket) -> str:
        url = reverse('support:desk_session', args=[obj.session_id])
        return format_html('<a href="{}">Відкрити чат у пульті</a>', url)

    def save_model(
        self,
        request: HttpRequest,
        obj: SupportTicket,
        form: Any,
        change: bool,
    ) -> None:
        before_state = None
        if change and obj.pk:
            prev = SupportTicket.objects.filter(pk=obj.pk).first()
            if prev is not None:
                before_state = {
                    'status': prev.status,
                    'assigned_operator_id': prev.assigned_operator_id,
                    'reason': prev.reason,
                }
        super().save_model(request, obj, form, change)
        after_state = {
            'status': obj.status,
            'assigned_operator_id': obj.assigned_operator_id,
            'reason': obj.reason,
        }
        if before_state != after_state:
            action = (
                'TICKET_RESOLVED'
                if obj.status == TicketStatus.RESOLVED
                else 'TICKET_UPDATED'
            )
            record_staff_audit(
                domain=StaffAuditDomain.SUPPORT,
                action=action,
                target_model='support.SupportTicket',
                target_id=str(obj.pk),
                before_state=before_state,
                after_state=after_state,
                request=request,
            )

    @admin.action(description='Перевести обрані тікети в статус "В обробці"')
    def mark_in_progress(
        self,
        request: HttpRequest | None,
        queryset: QuerySet[SupportTicket],
    ) -> None:
        targets = list(queryset.values('id', 'status'))
        queryset.update(status=TicketStatus.IN_PROGRESS)
        for row in targets:
            if row['status'] != TicketStatus.IN_PROGRESS:
                record_staff_audit(
                    domain=StaffAuditDomain.SUPPORT,
                    action='TICKET_CLAIMED',
                    target_model='support.SupportTicket',
                    target_id=str(row['id']),
                    before_state={'status': row['status']},
                    after_state={'status': TicketStatus.IN_PROGRESS},
                    request=request,
                )

    @admin.action(description='Позначити обрані тікети як "Вирішено"')
    def mark_resolved(
        self,
        request: HttpRequest | None,
        queryset: QuerySet[SupportTicket],
    ) -> None:
        now = timezone.now()
        with _sqlite_support_guard(), transaction.atomic():
            ticket_rows = list(queryset.values_list('pk', 'session_id'))
            if not ticket_rows:
                return
            ticket_ids = sorted({pk for pk, _ in ticket_rows})
            session_ids = sorted({sid for _, sid in ticket_rows if sid is not None})

            if session_ids:
                list(
                    ChatSession.objects.select_for_update()
                    .filter(pk__in=session_ids)
                    .order_by('pk')
                )
                list(
                    SupportTicket.objects.select_for_update()
                    .filter(session_id__in=session_ids)
                    .order_by('pk')
                )
            else:
                list(
                    SupportTicket.objects.select_for_update()
                    .filter(pk__in=ticket_ids)
                    .order_by('pk')
                )

            open_ticket_rows = list(
                SupportTicket.objects.filter(
                    pk__in=ticket_ids,
                    status__in=[TicketStatus.OPEN, TicketStatus.IN_PROGRESS],
                ).values_list('pk', 'telegram_thread_id', 'status')
            )
            SupportTicket.objects.filter(
                pk__in=ticket_ids,
                status__in=[TicketStatus.OPEN, TicketStatus.IN_PROGRESS],
            ).update(
                status=TicketStatus.RESOLVED,
                resolved_at=now,
            )
            for closed_ticket_id, _thread_id, prev_status in open_ticket_rows:
                record_staff_audit(
                    domain=StaffAuditDomain.SUPPORT,
                    action='TICKET_RESOLVED',
                    target_model='support.SupportTicket',
                    target_id=str(closed_ticket_id),
                    before_state={'status': prev_status},
                    after_state={'status': TicketStatus.RESOLVED},
                    request=request,
                )
            from support.telegram import sync_ticket_closed_to_telegram

            for closed_ticket_id, thread_id, _prev_status in open_ticket_rows:
                if thread_id is not None:
                    schedule_on_commit(
                        sync_ticket_closed_to_telegram,
                        closed_ticket_id,
                        outcome='admin_resolved',
                    )

            if session_ids:
                open_session_ids = set(
                    SupportTicket.objects.filter(
                        session_id__in=session_ids,
                        status__in=[TicketStatus.OPEN, TicketStatus.IN_PROGRESS],
                    ).values_list('session_id', flat=True)
                )
                sessions_to_resolve = [
                    sid for sid in session_ids if sid not in open_session_ids
                ]
                if sessions_to_resolve:
                    escalated_ids = list(
                        ChatSession.objects.filter(
                            pk__in=sessions_to_resolve,
                            status=ChatSessionStatus.ESCALATED,
                        ).values_list('pk', flat=True)
                    )
                    if escalated_ids:
                        ChatSession.objects.filter(pk__in=escalated_ids).update(
                            is_escalated=False,
                            status=ChatSessionStatus.RESOLVED,
                            assigned_operator=None,
                            assigned_at=None,
                            updated_at=now,
                        )
                        for sid in escalated_ids:
                            schedule_on_commit(
                                publish_session_event,
                                sid,
                                'session_resolved',
                                {
                                    'status': ChatSessionStatus.RESOLVED,
                                    'is_escalated': False,
                                    'operator_connected': False,
                                    'assigned_operator_id': None,
                                    'assigned_operator_name': None,
                                    'reason': 'admin_resolved',
                                },
                            )
                        schedule_on_commit(
                            publish_desk_event,
                            'queue_update',
                            {
                                'reason': 'admin_resolved',
                                'status': ChatSessionStatus.RESOLVED,
                            },
                        )


@admin.register(FAQKnowledge)
class FAQKnowledgeAdmin(admin.ModelAdmin):
    list_display = ('id', 'question', 'category', 'is_active', 'has_embedding', 'updated_at')
    list_filter = ('is_active', 'category')
    search_fields = ('question', 'answer', 'category')
    exclude = ('embedding',)
    actions = ('rebuild_embeddings_action',)

    @admin.display(boolean=True, description='Ембедінг')
    def has_embedding(self, obj: FAQKnowledge) -> bool:
        return obj.embedding is not None

    def save_model(
        self,
        request: HttpRequest,
        obj: FAQKnowledge,
        form: Any,
        change: bool,
    ) -> None:
        if not change:
            should_refresh = True
        else:
            changed_data = getattr(form, 'changed_data', None)
            should_refresh = (
                changed_data is None
                or bool(_FAQ_EMBEDDING_SOURCE_FIELDS.intersection(changed_data))
            )
        with staff_audit_context(request=request):
            super().save_model(request, obj, form, change)
        if should_refresh and obj.pk:
            schedule_on_commit(refresh_faq_embedding, obj.pk)

    def delete_model(self, request: HttpRequest, obj: FAQKnowledge) -> None:
        with staff_audit_context(request=request):
            super().delete_model(request, obj)

    def delete_queryset(
        self,
        request: HttpRequest,
        queryset: QuerySet[FAQKnowledge],
    ) -> None:
        with staff_audit_context(request=request):
            super().delete_queryset(request, queryset)

    @admin.action(description='Перебудувати векторні ембедінги обраних записів FAQ')
    def rebuild_embeddings_action(
        self,
        request: HttpRequest | None,
        queryset: QuerySet[FAQKnowledge],
    ) -> None:
        faqs = list(queryset.order_by('id'))
        if not faqs:
            return

        updated_count = 0
        failed_count = 0
        for start in range(0, len(faqs), _FAQ_ACTION_BATCH_SIZE):
            batch = faqs[start : start + _FAQ_ACTION_BATCH_SIZE]
            valid_faqs: list[FAQKnowledge] = []
            texts: list[str] = []
            for faq in batch:
                text = build_faq_embedding_text(faq)
                if not text:
                    failed_count += 1
                    continue
                valid_faqs.append(faq)
                texts.append(text)

            if not texts:
                continue

            vectors = get_embeddings_batch(texts)
            to_update: list[FAQKnowledge] = []
            for idx, faq in enumerate(valid_faqs):
                vec = vectors[idx] if idx < len(vectors) else None
                if vec is None:
                    failed_count += 1
                    continue
                faq.embedding = vec
                to_update.append(faq)

            if to_update:
                FAQKnowledge.objects.bulk_update(
                    to_update, ['embedding'], batch_size=_FAQ_ACTION_BATCH_SIZE
                )
                updated_count += len(to_update)

        if updated_count:
            schedule_on_commit(invalidate_static_ai_prefix)

        if request is not None:
            if updated_count:
                self.message_user(
                    request,
                    f'Оновлено векторні ембедінги для {updated_count} записів FAQ.',
                )
            if failed_count:
                self.message_user(
                    request,
                    f'Не вдалося оновити ембедінги для {failed_count} записів FAQ.',
                    level='warning',
                )


def _format_pre_json(value: object) -> str:
    if value is None or value == [] or value == {}:
        return '—'
    rendered = json.dumps(value, ensure_ascii=False, indent=2)
    return format_html(
        '<pre style="white-space:pre-wrap;max-width:780px;max-height:360px;'
        'overflow:auto;background:#faf8f5;border:1px solid #e6e0d6;padding:8px;'
        'border-radius:8px;font-size:12px;">{}</pre>',
        rendered,
    )


def _format_pre_text(value: str) -> str:
    cleaned = (value or '').strip()
    if not cleaned:
        return '—'
    return format_html(
        '<pre style="white-space:pre-wrap;max-width:780px;max-height:360px;'
        'overflow:auto;background:#faf8f5;border:1px solid #e6e0d6;padding:8px;'
        'border-radius:8px;font-size:12px;">{}</pre>',
        cleaned,
    )


@admin.register(AITurnAuditLog)
class AITurnAuditLogAdmin(admin.ModelAdmin):
    list_display = (
        'id',
        'session',
        'model_used',
        'fallback_used',
        'rounds_used',
        'prompt_tokens',
        'cached_tokens',
        'completion_tokens',
        'latency_ms',
        'tools_count',
        'verifier_passed',
        'created_at',
        'desk_link',
    )
    list_filter = (
        'model_used',
        'fallback_used',
        'verifier_passed',
        'reasoning_effort',
        'created_at',
    )
    search_fields = (
        'session__session_uuid',
        'session__user__email',
        'model_used',
        'reasoning_trace',
    )
    list_select_related = ('session', 'session__user', 'user_message', 'assistant_message')
    actions = None
    fields = (
        'id',
        'session',
        'desk_link',
        'user_message',
        'assistant_message',
        'model_used',
        'fallback_used',
        'reasoning_effort',
        'rounds_used',
        'prompt_tokens',
        'cached_tokens',
        'completion_tokens',
        'latency_ms',
        'verifier_passed',
        'formatted_reasoning_trace',
        'formatted_execution_trace',
        'formatted_tools_invoked',
        'formatted_verifier_corrections',
        'formatted_safety_flags',
        'created_at',
    )
    readonly_fields = fields

    @admin.display(description='Інструменти')
    def tools_count(self, obj: AITurnAuditLog) -> int:
        return len(obj.tools_invoked) if isinstance(obj.tools_invoked, list) else 0

    @admin.display(description='Пульт підтримки')
    def desk_link(self, obj: AITurnAuditLog) -> str:
        url = reverse('support:desk_session', args=[obj.session_id])
        return format_html('<a href="{}">Відкрити чат у пульті ↗</a>', url)

    @admin.display(description='Лог міркувань моделі')
    def formatted_reasoning_trace(self, obj: AITurnAuditLog) -> str:
        return _format_pre_text(obj.reasoning_trace)

    @admin.display(description='Траса виконання кроків')
    def formatted_execution_trace(self, obj: AITurnAuditLog) -> str:
        return _format_pre_json(obj.execution_trace)

    @admin.display(description='Викликані інструменти')
    def formatted_tools_invoked(self, obj: AITurnAuditLog) -> str:
        return _format_pre_json(obj.tools_invoked)

    @admin.display(description='Коригування верифікатора')
    def formatted_verifier_corrections(self, obj: AITurnAuditLog) -> str:
        return _format_pre_json(obj.verifier_corrections)

    @admin.display(description='Прапорці безпеки')
    def formatted_safety_flags(self, obj: AITurnAuditLog) -> str:
        return _format_pre_json(obj.safety_flags)

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_change_permission(
        self,
        request: HttpRequest,
        obj: Any = None,
    ) -> bool:
        return False

    def has_delete_permission(
        self,
        request: HttpRequest,
        obj: Any = None,
    ) -> bool:
        return False


@admin.register(StaffAuditLog)
class StaffAuditLogAdmin(admin.ModelAdmin):
    list_display = (
        'id',
        'actor',
        'actor_role',
        'domain',
        'action',
        'target_model',
        'target_id',
        'ip_address',
        'created_at',
    )
    list_filter = ('domain', 'action', 'actor_role', 'created_at')
    search_fields = (
        'actor__email',
        'action',
        'target_model',
        'target_id',
        'ip_address',
    )
    list_select_related = ('actor',)
    actions = None
    fields = (
        'id',
        'actor',
        'actor_role',
        'domain',
        'action',
        'target_model',
        'target_id',
        'ip_address',
        'formatted_before_state',
        'formatted_after_state',
        'created_at',
    )
    readonly_fields = fields

    @admin.display(description='Стан до зміни')
    def formatted_before_state(self, obj: StaffAuditLog) -> str:
        return _format_pre_json(obj.before_state)

    @admin.display(description='Стан після зміни')
    def formatted_after_state(self, obj: StaffAuditLog) -> str:
        return _format_pre_json(obj.after_state)

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_change_permission(
        self,
        request: HttpRequest,
        obj: Any = None,
    ) -> bool:
        return False

    def has_delete_permission(
        self,
        request: HttpRequest,
        obj: Any = None,
    ) -> bool:
        return False
