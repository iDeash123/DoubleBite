from typing import Any

from django.contrib import admin
from django.db.models import Q, QuerySet, Value
from django.db.models.functions import Replace
from django.http import HttpRequest
from django.urls import reverse
from django.utils.html import format_html
from support.audit import record_staff_audit
from support.models import StaffAuditDomain

from .codes import normalize_order_code, strip_order_code_separators
from .exceptions import InvalidStatusTransitionError
from .models import (
    Cart,
    CartItem,
    Order,
    OrderItem,
    OrderStatus,
    ProcessedStripeEvent,
)
from .receipts import ReceiptService
from .services import OrderService


class OrderItemInline(admin.TabularInline):
    model = OrderItem
    extra = 0
    readonly_fields = ('dish_title', 'price', 'quantity', 'total_price', 'selected_options')
    can_delete = False

    def has_add_permission(self, request: HttpRequest, obj: Any = None) -> bool:
        return False


@admin.register(Order)
class OrderAdmin(admin.ModelAdmin):
    list_display = (
        'order_number',
        'receipt_number',
        'customer_name',
        'customer_phone',
        'status',
        'payment_method',
        'payment_status',
        'requires_manual_refund',
        'total_amount',
        'receipt_pdf_link',
        'created_at',
    )
    list_filter = ('status', 'payment_method', 'payment_status', 'requires_manual_refund', 'created_at')
    search_fields = (
        'order_number',
        'receipt_number',
        'customer_name',
        'customer_phone',
        'customer_email',
        'delivery_address',
        'stripe_session_id',
        'stripe_payment_intent_id',
    )
    exclude = ('guest_token', 'access_token')
    readonly_fields = (
        'order_number',
        'status',
        'payment_status',
        'stripe_session_id',
        'stripe_payment_intent_id',
        'subtotal_amount',
        'discount_amount',
        'delivery_fee_amount',
        'applied_promotion',
        'source_chat_session',
        'total_amount',
        'receipt_number',
        'receipt_issued_at',
        'receipt_fiscal_code',
        'receipt_sent_at',
        'receipt_pdf_link',
        'delivered_at',
        'created_at',
        'updated_at',
    )
    actions = [
        'action_mark_paid',
        'action_mark_preparing',
        'action_mark_on_way',
        'action_mark_delivered',
        'action_mark_cancelled',
    ]
    inlines = (OrderItemInline,)

    @admin.display(description='PDF-чек')
    def receipt_pdf_link(self, obj: Order) -> str:
        if not obj or not obj.order_number or not ReceiptService.is_receipt_available(obj):
            return '—'
        url = reverse('orders:order_receipt_pdf', kwargs={'order_number': obj.order_number})
        return format_html(
            '<a href="{}" target="_blank" rel="noopener noreferrer">Завантажити чек (PDF)</a>',
            url,
        )

    def get_search_results(
        self,
        request: HttpRequest,
        queryset: QuerySet[Order],
        search_term: str,
    ) -> tuple[QuerySet[Order], bool]:
        base_qs, may_have_duplicates = super().get_search_results(
            request,
            queryset,
            search_term,
        )
        cleaned = (search_term or '').strip()
        if not cleaned:
            return base_qs, may_have_duplicates

        normalized = normalize_order_code(cleaned)
        compact = strip_order_code_separators(cleaned)
        code_q = Q()
        if normalized:
            code_q |= Q(order_number__icontains=normalized)
        if compact:
            code_q |= Q(_compact_order_number__icontains=compact)

        if not code_q:
            return base_qs, may_have_duplicates

        code_matches = (
            queryset.annotate(
                _compact_order_number=Replace('order_number', Value('-'), Value(''))
            )
            .filter(code_q)
            .values('pk')
        )
        combined = queryset.filter(
            Q(pk__in=base_qs.values('pk')) | Q(pk__in=code_matches)
        )
        return combined, may_have_duplicates

    def _apply_transition(
        self,
        request: HttpRequest | None,
        queryset: QuerySet[Order],
        target_status: str,
    ) -> None:
        success_count = 0
        error_count = 0
        for order in queryset:
            before_state = {
                'status': order.status,
                'payment_status': order.payment_status,
                'delivered_at': order.delivered_at,
            }
            try:
                order.transition_to(target_status)
                success_count += 1
                record_staff_audit(
                    domain=StaffAuditDomain.ORDER,
                    action='ORDER_STATUS_CHANGED',
                    target_model='orders.Order',
                    target_id=order.order_number or str(order.pk),
                    before_state=before_state,
                    after_state={
                        'status': order.status,
                        'payment_status': order.payment_status,
                        'delivered_at': order.delivered_at,
                    },
                    request=request,
                )
            except InvalidStatusTransitionError:
                error_count += 1
        if request:
            if success_count:
                self.message_user(
                    request,
                    f"Успішно змінено статус {success_count} замовлень на {target_status}.",
                )
            if error_count:
                self.message_user(
                    request,
                    f"Не вдалося змінити статус для {error_count} замовлень через неприпустимий перехід.",
                    level='warning',
                )

    @admin.action(description='Перевести у статус: Оплачено')
    def action_mark_paid(
        self,
        request: HttpRequest | None,
        queryset: QuerySet[Order],
    ) -> None:
        self._apply_transition(request, queryset, OrderStatus.PAID)

    @admin.action(description='Перевести у статус: Готується')
    def action_mark_preparing(
        self,
        request: HttpRequest | None,
        queryset: QuerySet[Order],
    ) -> None:
        self._apply_transition(request, queryset, OrderStatus.PREPARING)

    @admin.action(description='Перевести у статус: В дорозі')
    def action_mark_on_way(
        self,
        request: HttpRequest | None,
        queryset: QuerySet[Order],
    ) -> None:
        self._apply_transition(request, queryset, OrderStatus.ON_WAY)

    @admin.action(description='Перевести у статус: Доставлено')
    def action_mark_delivered(
        self,
        request: HttpRequest | None,
        queryset: QuerySet[Order],
    ) -> None:
        self._apply_transition(request, queryset, OrderStatus.DELIVERED)

    @admin.action(description='Перевести у статус: Скасовано')
    def action_mark_cancelled(
        self,
        request: HttpRequest | None,
        queryset: QuerySet[Order],
    ) -> None:
        success_count = 0
        error_count = 0
        manual_refund_orders = []
        for order in queryset:
            before_state = {
                'status': order.status,
                'payment_status': order.payment_status,
                'requires_manual_refund': order.requires_manual_refund,
            }
            try:
                OrderService.cancel_order(order)
                success_count += 1
                record_staff_audit(
                    domain=StaffAuditDomain.ORDER,
                    action='ORDER_CANCELLED',
                    target_model='orders.Order',
                    target_id=order.order_number or str(order.pk),
                    before_state=before_state,
                    after_state={
                        'status': order.status,
                        'payment_status': order.payment_status,
                        'requires_manual_refund': order.requires_manual_refund,
                    },
                    request=request,
                )
                if order.requires_manual_refund:
                    manual_refund_orders.append(order.order_number or f'#{order.pk}')
            except InvalidStatusTransitionError:
                error_count += 1
        if request:
            if success_count:
                self.message_user(
                    request,
                    f"Успішно скасовано {success_count} замовлень.",
                )
            if error_count:
                self.message_user(
                    request,
                    f"Не вдалося скасувати {error_count} замовлень через неприпустимий перехід.",
                    level='warning',
                )
            if manual_refund_orders:
                orders_str = ', '.join(manual_refund_orders)
                self.message_user(
                    request,
                    f"Потрібне ручне повернення коштів через Stripe для: {orders_str}.",
                    level='warning',
                )


@admin.register(ProcessedStripeEvent)
class ProcessedStripeEventAdmin(admin.ModelAdmin):
    list_display = ('event_id', 'event_type', 'created_at')
    search_fields = ('event_id', 'event_type')
    readonly_fields = ('event_id', 'event_type', 'created_at')


class CartItemInline(admin.TabularInline):
    model = CartItem
    extra = 0
    readonly_fields = ('unit_price', 'total_price')


@admin.register(Cart)
class CartAdmin(admin.ModelAdmin):
    list_display = ('id', 'user', 'total_quantity', 'total_amount', 'updated_at')
    search_fields = ('user__email',)
    exclude = ('guest_token',)
    readonly_fields = ('created_at', 'updated_at')
    inlines = (CartItemInline,)

    def get_queryset(self, request: HttpRequest) -> QuerySet[Cart]:
        return (
            super()
            .get_queryset(request)
            .select_related('user')
            .prefetch_related('items__dish__category')
        )
