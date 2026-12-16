import logging
from datetime import UTC, datetime
from typing import Any

from config.transactions import schedule_on_commit
from django.contrib import admin
from django.db.models import QuerySet
from django.http import HttpRequest
from django.utils import timezone
from support.audit import record_staff_audit, staff_audit_context
from support.cache import invalidate_static_ai_prefix
from support.models import StaffAuditDomain
from support.vector_search import (
    build_dish_embedding_text,
    get_embedding,
    get_embeddings_batch,
)

from .models import Category, Dish, DishOption, Promotion

logger = logging.getLogger('menu')

_EMBEDDING_SOURCE_FIELDS = frozenset({
    'title',
    'category',
    'description',
    'ingredients',
    'allergens',
    'allergen_codes',
})
_ACTION_BATCH_SIZE = 32


def refresh_dish_embedding(dish_id: int) -> bool:
    dish = Dish.objects.select_related('category').filter(pk=dish_id).first()
    if dish is None:
        return False
    text = build_dish_embedding_text(dish)
    if not text:
        return False
    vec = get_embedding(text)
    if vec is None:
        logger.warning(
            'Skipping embedding refresh for dish %s: embedding unavailable.',
            dish_id,
        )
        return False
    Dish.objects.filter(pk=dish_id).update(embedding=vec)
    return True


class DishOptionInline(admin.TabularInline):
    model = DishOption
    extra = 1


@admin.register(Category)
class CategoryAdmin(admin.ModelAdmin):
    list_display = ('name', 'slug', 'display_order', 'is_active')
    list_editable = ('display_order', 'is_active')
    search_fields = ('name', 'slug')
    prepopulated_fields = {'slug': ('name',)}


@admin.register(Dish)
class DishAdmin(admin.ModelAdmin):
    list_display = (
        'title',
        'category',
        'price',
        'weight_grams',
        'calories',
        'upsell_group',
        'is_vegetarian',
        'is_vegan',
        'is_spicy',
        'contains_raw_fish',
        'safe_for_pregnancy',
        'is_available',
    )
    list_filter = (
        'category',
        'is_available',
        'upsell_group',
        'is_vegetarian',
        'is_vegan',
        'is_spicy',
        'contains_raw_fish',
        'safe_for_pregnancy',
    )
    search_fields = ('title', 'description', 'ingredients', 'allergens')
    list_select_related = ('category',)
    prepopulated_fields = {'slug': ('title',)}
    exclude = ('embedding',)
    fieldsets = (
        (
            'Основна інформація',
            {'fields': ('category', 'title', 'slug', 'description', 'price', 'image')},
        ),
        (
            'Склад та КБЖУ',
            {
                'fields': (
                    'ingredients',
                    'weight_grams',
                    'calories',
                    'proteins_grams',
                    'fats_grams',
                    'carbs_grams',
                )
            },
        ),
        (
            'Алергени та дієтичні обмеження',
            {
                'fields': (
                    'allergens',
                    'allergen_codes',
                    'is_vegetarian',
                    'is_vegan',
                    'is_spicy',
                    'contains_raw_fish',
                    'safe_for_pregnancy',
                )
            },
        ),
        (
            'Наявність та допродаж',
            {'fields': ('upsell_group', 'is_available')},
        ),
    )
    actions = (
        'rebuild_embeddings_action',
        'mark_available_action',
        'mark_unavailable_action',
    )
    inlines = [DishOptionInline]

    def save_model(
        self,
        request: HttpRequest,
        obj: Dish,
        form: Any,
        change: bool,
    ) -> None:
        if not change:
            should_refresh = True
        else:
            changed_data = getattr(form, 'changed_data', None)
            should_refresh = (
                changed_data is None
                or bool(_EMBEDDING_SOURCE_FIELDS.intersection(changed_data))
            )
        with staff_audit_context(request=request):
            super().save_model(request, obj, form, change)
        if should_refresh and obj.pk:
            schedule_on_commit(refresh_dish_embedding, obj.pk)

    def delete_model(self, request: HttpRequest, obj: Dish) -> None:
        with staff_audit_context(request=request):
            super().delete_model(request, obj)

    def delete_queryset(
        self,
        request: HttpRequest,
        queryset: QuerySet[Dish],
    ) -> None:
        with staff_audit_context(request=request):
            super().delete_queryset(request, queryset)

    @admin.action(description='Перебудувати векторні ембедінги обраних страв')
    def rebuild_embeddings_action(
        self,
        request: HttpRequest | None,
        queryset: QuerySet[Dish],
    ) -> None:
        dishes = list(queryset.select_related('category').order_by('id'))
        if not dishes:
            return

        updated_count = 0
        failed_count = 0
        for start in range(0, len(dishes), _ACTION_BATCH_SIZE):
            batch = dishes[start : start + _ACTION_BATCH_SIZE]
            valid_dishes: list[Dish] = []
            texts: list[str] = []
            for dish in batch:
                text = build_dish_embedding_text(dish)
                if not text:
                    failed_count += 1
                    continue
                valid_dishes.append(dish)
                texts.append(text)

            if not texts:
                continue

            vectors = get_embeddings_batch(texts)
            to_update: list[Dish] = []
            for idx, dish in enumerate(valid_dishes):
                vec = vectors[idx] if idx < len(vectors) else None
                if vec is None:
                    failed_count += 1
                    continue
                dish.embedding = vec
                to_update.append(dish)

            if to_update:
                Dish.objects.bulk_update(
                    to_update, ['embedding'], batch_size=_ACTION_BATCH_SIZE
                )
                updated_count += len(to_update)

        if updated_count:
            schedule_on_commit(invalidate_static_ai_prefix)

        if request is not None:
            if updated_count:
                self.message_user(
                    request,
                    f'Оновлено векторні ембедінги для {updated_count} страв.',
                )
            if failed_count:
                self.message_user(
                    request,
                    f'Не вдалося оновити ембедінги для {failed_count} страв.',
                    level='warning',
                )

    @admin.action(description='Повернути обрані страви в наявність')
    def mark_available_action(
        self,
        request: HttpRequest | None,
        queryset: QuerySet[Dish],
    ) -> None:
        targets = list(queryset.values('id', 'title', 'is_available'))
        updated = queryset.update(is_available=True)
        if updated:
            schedule_on_commit(invalidate_static_ai_prefix)
            for row in targets:
                if not row['is_available']:
                    record_staff_audit(
                        domain=StaffAuditDomain.MENU,
                        action='STOPLIST_TOGGLED',
                        target_model='menu.Dish',
                        target_id=str(row['id']),
                        before_state={'title': row['title'], 'is_available': False},
                        after_state={'title': row['title'], 'is_available': True},
                        request=request,
                    )
        if request is not None:
            self.message_user(request, f'Повернуто в наявність {updated} страв.')

    @admin.action(description='Додати обрані страви до стоп-листа')
    def mark_unavailable_action(
        self,
        request: HttpRequest | None,
        queryset: QuerySet[Dish],
    ) -> None:
        targets = list(queryset.values('id', 'title', 'is_available'))
        updated = queryset.update(is_available=False)
        if updated:
            schedule_on_commit(invalidate_static_ai_prefix)
            for row in targets:
                if row['is_available']:
                    record_staff_audit(
                        domain=StaffAuditDomain.MENU,
                        action='STOPLIST_TOGGLED',
                        target_model='menu.Dish',
                        target_id=str(row['id']),
                        before_state={'title': row['title'], 'is_available': True},
                        after_state={'title': row['title'], 'is_available': False},
                        request=request,
                    )
        if request is not None:
            self.message_user(request, f'Переведено в стоп-лист {updated} страв.')


@admin.register(DishOption)
class DishOptionAdmin(admin.ModelAdmin):
    list_display = ('name', 'dish', 'price_delta')
    list_filter = ('dish__category',)
    search_fields = ('name', 'dish__title')
    list_select_related = ('dish',)


@admin.register(Promotion)
class PromotionAdmin(admin.ModelAdmin):
    list_display = (
        'title',
        'promo_type',
        'discount_value',
        'min_order_amount',
        'is_active',
        'is_currently_active',
        'starts_at',
        'ends_at',
    )
    list_filter = ('promo_type', 'is_active')
    search_fields = ('title', 'slug', 'description')
    prepopulated_fields = {'slug': ('title',)}
    filter_horizontal = ('applicable_categories', 'applicable_dishes')
    actions = ('activate_promotions_action', 'deactivate_promotions_action')

    @staticmethod
    def _to_utc(dt: datetime) -> datetime:
        if timezone.is_naive(dt):
            return timezone.make_aware(dt, UTC)
        return dt.astimezone(UTC)

    @admin.display(boolean=True, description='Активна зараз (UTC)')
    def is_currently_active(self, obj: Promotion) -> bool:
        if not obj.is_active:
            return False
        now = timezone.now().astimezone(UTC)
        if obj.starts_at is not None and self._to_utc(obj.starts_at) > now:
            return False
        if obj.ends_at is not None and self._to_utc(obj.ends_at) <= now:
            return False
        return True

    def save_model(
        self,
        request: HttpRequest,
        obj: Promotion,
        form: Any,
        change: bool,
    ) -> None:
        with staff_audit_context(request=request):
            super().save_model(request, obj, form, change)

    def delete_model(self, request: HttpRequest, obj: Promotion) -> None:
        with staff_audit_context(request=request):
            super().delete_model(request, obj)

    def delete_queryset(
        self,
        request: HttpRequest,
        queryset: QuerySet[Promotion],
    ) -> None:
        with staff_audit_context(request=request):
            super().delete_queryset(request, queryset)

    @admin.action(description='Активувати обрані акції')
    def activate_promotions_action(
        self,
        request: HttpRequest | None,
        queryset: QuerySet[Promotion],
    ) -> None:
        targets = list(queryset.values('id', 'title', 'is_active'))
        updated = queryset.update(is_active=True)
        if updated:
            schedule_on_commit(invalidate_static_ai_prefix)
            for row in targets:
                if not row['is_active']:
                    record_staff_audit(
                        domain=StaffAuditDomain.PROMO,
                        action='PROMO_SAVED',
                        target_model='menu.Promotion',
                        target_id=str(row['id']),
                        before_state={'title': row['title'], 'is_active': False},
                        after_state={'title': row['title'], 'is_active': True},
                        request=request,
                    )
        if request is not None:
            self.message_user(request, f'Активовано {updated} акцій.')

    @admin.action(description='Деактивувати обрані акції')
    def deactivate_promotions_action(
        self,
        request: HttpRequest | None,
        queryset: QuerySet[Promotion],
    ) -> None:
        targets = list(queryset.values('id', 'title', 'is_active'))
        updated = queryset.update(is_active=False)
        if updated:
            schedule_on_commit(invalidate_static_ai_prefix)
            for row in targets:
                if row['is_active']:
                    record_staff_audit(
                        domain=StaffAuditDomain.PROMO,
                        action='PROMO_SAVED',
                        target_model='menu.Promotion',
                        target_id=str(row['id']),
                        before_state={'title': row['title'], 'is_active': True},
                        after_state={'title': row['title'], 'is_active': False},
                        request=request,
                    )
        if request is not None:
            self.message_user(request, f'Деактивовано {updated} акцій.')
