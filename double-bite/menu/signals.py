from typing import Any

from config.transactions import schedule_on_commit
from django.db.models.signals import m2m_changed, post_delete, post_save, pre_save
from support.audit import build_model_snapshot, record_staff_audit
from support.cache import invalidate_static_ai_prefix
from support.models import FAQKnowledge, StaffAuditDomain

from menu.context_processors import invalidate_navigation_cache
from menu.models import Category, Dish, DishOption, Promotion

_M2M_INVALIDATION_ACTIONS = frozenset({'post_add', 'post_remove', 'post_clear'})

_DISH_AUDIT_FIELDS: tuple[str, ...] = (
    'title',
    'price',
    'is_available',
    'allergens',
    'allergen_codes',
    'ingredients',
    'safe_for_pregnancy',
    'contains_raw_fish',
    'upsell_group',
)
_PROMO_AUDIT_FIELDS: tuple[str, ...] = (
    'title',
    'promo_type',
    'discount_value',
    'min_order_amount',
    'is_active',
    'starts_at',
    'ends_at',
)
_FAQ_AUDIT_FIELDS: tuple[str, ...] = (
    'question',
    'answer',
    'category',
    'is_active',
)


def _schedule_static_prefix_invalidation(**_kwargs: Any) -> None:
    schedule_on_commit(invalidate_static_ai_prefix)


def _schedule_static_prefix_invalidation_m2m(
    *,
    action: str = '',
    **_kwargs: Any,
) -> None:
    if action in _M2M_INVALIDATION_ACTIONS:
        schedule_on_commit(invalidate_static_ai_prefix)


def _schedule_nav_cache_invalidation(**_kwargs: Any) -> None:
    schedule_on_commit(invalidate_navigation_cache)


def _schedule_nav_cache_invalidation_m2m(
    *,
    action: str = '',
    **_kwargs: Any,
) -> None:
    if action in _M2M_INVALIDATION_ACTIONS:
        schedule_on_commit(invalidate_navigation_cache)


def _capture_before_state(
    sender: type[Any],
    instance: Any,
    fields: tuple[str, ...],
    *,
    raw: bool = False,
    update_fields: Any = None,
) -> None:
    if raw:
        return
    if update_fields is not None and not set(fields).intersection(update_fields):
        instance._staff_audit_skip = True
        return
    instance._staff_audit_skip = False
    if instance.pk is None:
        instance._staff_audit_before_state = None
        return
    existing = sender.objects.filter(pk=instance.pk).first()
    instance._staff_audit_before_state = (
        build_model_snapshot(existing, fields) if existing is not None else None
    )


def _dish_pre_save(sender: type[Dish], instance: Dish, **kwargs: Any) -> None:
    _capture_before_state(
        sender,
        instance,
        _DISH_AUDIT_FIELDS,
        raw=bool(kwargs.get('raw')),
        update_fields=kwargs.get('update_fields'),
    )


def _dish_post_save(
    sender: type[Dish],
    instance: Dish,
    created: bool = False,
    **kwargs: Any,
) -> None:
    if kwargs.get('raw') or getattr(instance, '_staff_audit_skip', False):
        return
    before_state = getattr(instance, '_staff_audit_before_state', None)
    after_state = build_model_snapshot(instance, _DISH_AUDIT_FIELDS)
    if not created and before_state is not None and before_state == after_state:
        return
    if created or before_state is None:
        action = 'DISH_CREATED'
    elif before_state.get('is_available') != after_state.get('is_available'):
        action = 'STOPLIST_TOGGLED'
    elif before_state.get('price') != after_state.get('price'):
        action = 'PRICE_CHANGED'
    elif (
        before_state.get('allergen_codes') != after_state.get('allergen_codes')
        or before_state.get('allergens') != after_state.get('allergens')
    ):
        action = 'ALLERGEN_UPDATED'
    else:
        action = 'DISH_UPDATED'

    record_staff_audit(
        domain=StaffAuditDomain.MENU,
        action=action,
        target_model='menu.Dish',
        target_id=str(instance.pk),
        before_state=before_state,
        after_state=after_state,
    )


def _dish_post_delete(sender: type[Dish], instance: Dish, **_kwargs: Any) -> None:
    record_staff_audit(
        domain=StaffAuditDomain.MENU,
        action='DISH_DELETED',
        target_model='menu.Dish',
        target_id=str(instance.pk or ''),
        before_state=build_model_snapshot(instance, _DISH_AUDIT_FIELDS),
        after_state=None,
    )


def _promo_pre_save(
    sender: type[Promotion],
    instance: Promotion,
    **kwargs: Any,
) -> None:
    _capture_before_state(
        sender,
        instance,
        _PROMO_AUDIT_FIELDS,
        raw=bool(kwargs.get('raw')),
        update_fields=kwargs.get('update_fields'),
    )


def _promo_post_save(
    sender: type[Promotion],
    instance: Promotion,
    created: bool = False,
    **kwargs: Any,
) -> None:
    if kwargs.get('raw') or getattr(instance, '_staff_audit_skip', False):
        return
    before_state = getattr(instance, '_staff_audit_before_state', None)
    after_state = build_model_snapshot(instance, _PROMO_AUDIT_FIELDS)
    if not created and before_state is not None and before_state == after_state:
        return
    record_staff_audit(
        domain=StaffAuditDomain.PROMO,
        action='PROMO_SAVED',
        target_model='menu.Promotion',
        target_id=str(instance.pk),
        before_state=before_state,
        after_state=after_state,
    )


def _promo_post_delete(
    sender: type[Promotion],
    instance: Promotion,
    **_kwargs: Any,
) -> None:
    record_staff_audit(
        domain=StaffAuditDomain.PROMO,
        action='PROMO_DELETED',
        target_model='menu.Promotion',
        target_id=str(instance.pk or ''),
        before_state=build_model_snapshot(instance, _PROMO_AUDIT_FIELDS),
        after_state=None,
    )


def _faq_pre_save(
    sender: type[FAQKnowledge],
    instance: FAQKnowledge,
    **kwargs: Any,
) -> None:
    _capture_before_state(
        sender,
        instance,
        _FAQ_AUDIT_FIELDS,
        raw=bool(kwargs.get('raw')),
        update_fields=kwargs.get('update_fields'),
    )


def _faq_post_save(
    sender: type[FAQKnowledge],
    instance: FAQKnowledge,
    created: bool = False,
    **kwargs: Any,
) -> None:
    if kwargs.get('raw') or getattr(instance, '_staff_audit_skip', False):
        return
    before_state = getattr(instance, '_staff_audit_before_state', None)
    after_state = build_model_snapshot(instance, _FAQ_AUDIT_FIELDS)
    if not created and before_state is not None and before_state == after_state:
        return
    record_staff_audit(
        domain=StaffAuditDomain.FAQ,
        action='FAQ_SAVED',
        target_model='support.FAQKnowledge',
        target_id=str(instance.pk),
        before_state=before_state,
        after_state=after_state,
    )


def _faq_post_delete(
    sender: type[FAQKnowledge],
    instance: FAQKnowledge,
    **_kwargs: Any,
) -> None:
    record_staff_audit(
        domain=StaffAuditDomain.FAQ,
        action='FAQ_DELETED',
        target_model='support.FAQKnowledge',
        target_id=str(instance.pk or ''),
        before_state=build_model_snapshot(instance, _FAQ_AUDIT_FIELDS),
        after_state=None,
    )


def connect_menu_signals() -> None:
    for model_cls, uid_prefix in (
        (Dish, 'menu_dish'),
        (Category, 'menu_category'),
        (DishOption, 'menu_dish_option'),
        (Promotion, 'menu_promotion'),
        (FAQKnowledge, 'support_faq_knowledge'),
    ):
        post_save.connect(
            _schedule_static_prefix_invalidation,
            sender=model_cls,
            dispatch_uid=f'{uid_prefix}_static_prefix_post_save',
        )
        post_delete.connect(
            _schedule_static_prefix_invalidation,
            sender=model_cls,
            dispatch_uid=f'{uid_prefix}_static_prefix_post_delete',
        )

    pre_save.connect(
        _dish_pre_save,
        sender=Dish,
        dispatch_uid='menu_dish_staff_audit_pre_save',
    )
    post_save.connect(
        _dish_post_save,
        sender=Dish,
        dispatch_uid='menu_dish_staff_audit_post_save',
    )
    post_delete.connect(
        _dish_post_delete,
        sender=Dish,
        dispatch_uid='menu_dish_staff_audit_post_delete',
    )

    pre_save.connect(
        _promo_pre_save,
        sender=Promotion,
        dispatch_uid='menu_promotion_staff_audit_pre_save',
    )
    post_save.connect(
        _promo_post_save,
        sender=Promotion,
        dispatch_uid='menu_promotion_staff_audit_post_save',
    )
    post_delete.connect(
        _promo_post_delete,
        sender=Promotion,
        dispatch_uid='menu_promotion_staff_audit_post_delete',
    )

    pre_save.connect(
        _faq_pre_save,
        sender=FAQKnowledge,
        dispatch_uid='support_faq_staff_audit_pre_save',
    )
    post_save.connect(
        _faq_post_save,
        sender=FAQKnowledge,
        dispatch_uid='support_faq_staff_audit_post_save',
    )
    post_delete.connect(
        _faq_post_delete,
        sender=FAQKnowledge,
        dispatch_uid='support_faq_staff_audit_post_delete',
    )

    m2m_changed.connect(
        _schedule_static_prefix_invalidation_m2m,
        sender=Promotion.applicable_categories.through,
        dispatch_uid='menu_promotion_categories_static_prefix_m2m',
    )
    m2m_changed.connect(
        _schedule_static_prefix_invalidation_m2m,
        sender=Promotion.applicable_dishes.through,
        dispatch_uid='menu_promotion_dishes_static_prefix_m2m',
    )

    for model_cls, uid_prefix in (
        (Category, 'menu_category'),
        (Dish, 'menu_dish'),
        (Promotion, 'menu_promotion'),
    ):
        post_save.connect(
            _schedule_nav_cache_invalidation,
            sender=model_cls,
            dispatch_uid=f'{uid_prefix}_nav_cache_post_save',
        )
        post_delete.connect(
            _schedule_nav_cache_invalidation,
            sender=model_cls,
            dispatch_uid=f'{uid_prefix}_nav_cache_post_delete',
        )

    m2m_changed.connect(
        _schedule_nav_cache_invalidation_m2m,
        sender=Promotion.applicable_categories.through,
        dispatch_uid='menu_promotion_categories_nav_cache_m2m',
    )
    m2m_changed.connect(
        _schedule_nav_cache_invalidation_m2m,
        sender=Promotion.applicable_dishes.through,
        dispatch_uid='menu_promotion_dishes_nav_cache_m2m',
    )
