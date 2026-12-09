import math
import re
from decimal import Decimal, InvalidOperation
from typing import Any

from config.constants import DEFAULT_RESTAURANT_HOTLINE
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.http import Http404, HttpRequest
from menu.models import Dish, DishOption, UpsellGroup
from menu.selectors import (
    filter_dishes,
    get_active_promotions_for_agent,
    resolve_allergen_exclusion_filters,
    search_dishes_for_agent,
    serialize_dish_for_agent,
)
from orders.codes import normalize_order_code
from orders.exceptions import (
    CartEmptyError,
    CartForbiddenError,
    DishNotFoundError,
    DishUnavailableError,
    InvalidOptionError,
    OrderMinimumAmountError,
    StripeCheckoutError,
)
from orders.models import PaymentMethod, PaymentStatus
from orders.services import CartService, OrderService

from support.media import user_can_access_attachment
from support.memory import (
    get_customer_memory,
    parse_customer_dietary_profile,
    reset_upsell_cycle_for_session,
)
from support.models import (
    ChatAttachment,
    ChatSession,
    MessageRole,
    TicketReason,
)
from support.services import (
    ChatSessionService,
    SupportDeskError,
    check_order_status_for_request,
    format_order_delivery_info,
    get_faq_answers,
    get_latest_order_for_request,
)

_STRICT_INT_RE = re.compile(r'-?[0-9]+')
_INT32_MAX = 2**31 - 1
_MAX_INT_STR_LEN = 12
_DISH_STOP_WORDS = frozenset({
    'піца',
    'рол',
    'бургер',
    'салат',
    'боул',
    'сет',
    'десерт',
    'та',
    'і',
    'з',
    'в',
    'для',
    'на',
})
_PUNCT_STRIP = '.,!?:;"\'«»()[]{}'
VISION_AUTO_ADD_CONFIDENCE_THRESHOLD = 0.85
_CONFLICTING_SIZE_RE = re.compile(
    r'\b\d+(?:[.,]\d+)?\s*(?:см|cm|мл|ml|л|l)\b',
    re.IGNORECASE,
)
_CONFLICTING_VARIANT_RE = re.compile(
    r'\b(?:маленьк\w*|середн\w*|велик\w*|стандарт\w*|на\s+вибір|small|medium|large)\b',
    re.IGNORECASE,
)


def _parse_strict_int(
    raw: Any,
    *,
    min_value: int = 1,
    max_value: int = _INT32_MAX,
) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        val = raw
    elif isinstance(raw, str):
        text = raw.strip()
        if not text or len(text) > _MAX_INT_STR_LEN or not _STRICT_INT_RE.fullmatch(text):
            return None
        val = int(text)
    else:
        return None
    if min_value <= val <= max_value:
        return val
    return None


def _extract_meaningful_keywords(text_cf: str) -> list[str]:
    words = [w.strip(_PUNCT_STRIP) for w in text_cf.split()]
    return [w for w in words if len(w) > 2 and w not in _DISH_STOP_WORDS]


def _get_hotline() -> str:
    hotline = getattr(settings, 'RESTAURANT_HOTLINE', DEFAULT_RESTAURANT_HOTLINE)
    return str(hotline or DEFAULT_RESTAURANT_HOTLINE)


def _find_dish(dish_id: int | None = None, dish_name: str | None = None) -> Dish | None:
    available_qs = Dish.objects.filter(
        is_available=True,
        category__is_active=True,
    ).select_related('category')

    parsed_id = _parse_strict_int(dish_id, min_value=1)
    if parsed_id is not None:
        dish = available_qs.filter(id=parsed_id).first()
        if dish is not None:
            return dish

    if dish_name and isinstance(dish_name, str):
        name = ' '.join(dish_name.strip().split())
        if not name:
            return None
        target_cf = name.casefold()
        dishes = list(available_qs.order_by('id'))

        for dish in dishes:
            if dish.title.strip().casefold() == target_cf:
                return dish

        substring_matches = [
            dish for dish in dishes if target_cf in dish.title.casefold()
        ]
        if substring_matches:
            substring_matches.sort(key=lambda d: (len(d.title), d.id))
            return substring_matches[0]

        keywords = _extract_meaningful_keywords(target_cf)
        if keywords:
            keyword_matches = [
                dish
                for dish in dishes
                if all(kw in dish.title.casefold() for kw in keywords)
            ]
            if keyword_matches:
                keyword_matches.sort(key=lambda d: (len(d.title), d.id))
                return keyword_matches[0]

    return None


def _item_matches_option_id(item: Any, option_id: int) -> bool:
    opts = item.selected_options if isinstance(item.selected_options, list) else []
    for opt in opts:
        if not isinstance(opt, dict):
            continue
        raw_id = opt.get('option_id') if opt.get('option_id') is not None else opt.get('id')
        if _parse_strict_int(raw_id, min_value=1) == option_id:
            return True
    return False


def _item_matches_option_name(item: Any, option_cf: str, *, exact: bool) -> bool:
    opts = item.selected_options if isinstance(item.selected_options, list) else []
    for opt in opts:
        if not isinstance(opt, dict):
            continue
        name = str(opt.get('name') or '').strip().casefold()
        if not name:
            continue
        if exact and name == option_cf:
            return True
        if not exact and option_cf in name:
            return True
    return False


def _resolve_cart_item(
    cart: Any,
    arguments: dict[str, Any],
) -> tuple[Any | None, dict[str, Any] | None]:
    raw_item_id = arguments.get('cart_item_id')
    if raw_item_id in (None, ''):
        raw_item_id = arguments.get('item_id')
    raw_dish_id = arguments.get('dish_id')
    dish_name = arguments.get('dish_name')
    raw_option_id = arguments.get('option_id')
    option_name = arguments.get('option_name')

    item_id: int | None = None
    if raw_item_id not in (None, ''):
        item_id = _parse_strict_int(raw_item_id, min_value=1)
        if item_id is None:
            msg = 'Некоректний ідентифікатор позиції кошика.'
            return None, {'success': False, 'error': msg, 'message': msg}

    dish_id: int | None = None
    if raw_dish_id not in (None, ''):
        dish_id = _parse_strict_int(raw_dish_id, min_value=1)

    option_id: int | None = None
    if raw_option_id not in (None, ''):
        option_id = _parse_strict_int(raw_option_id, min_value=1)
        if option_id is None:
            msg = 'Некоректний ідентифікатор опції.'
            return None, {'success': False, 'error': msg, 'message': msg}

    cart_items = list(cart.items.select_related('dish').all())

    if item_id is not None:
        matched_by_id = [it for it in cart_items if it.id == item_id]
        if matched_by_id:
            return matched_by_id[0], None
        msg = f'Позицію «{item_id}» не знайдено у вашому кошику.'
        return None, {'success': False, 'error': msg, 'message': msg}

    candidates: list[Any] = []
    if dish_id is not None:
        candidates = [it for it in cart_items if it.dish_id == dish_id]

    if not candidates and dish_name and isinstance(dish_name, str):
        name = ' '.join(dish_name.strip().split())
        if name:
            target_cf = name.casefold()
            candidates = [
                it
                for it in cart_items
                if it.dish and it.dish.title.strip().casefold() == target_cf
            ]
            if not candidates:
                candidates = [
                    it
                    for it in cart_items
                    if it.dish and target_cf in it.dish.title.casefold()
                ]
            if not candidates:
                keywords = _extract_meaningful_keywords(target_cf)
                if keywords:
                    candidates = [
                        it
                        for it in cart_items
                        if it.dish
                        and all(kw in it.dish.title.casefold() for kw in keywords)
                    ]

    if option_id is not None and candidates:
        candidates = [it for it in candidates if _item_matches_option_id(it, option_id)]

    if option_name and isinstance(option_name, str) and candidates:
        opt_cf = option_name.strip().casefold()
        if opt_cf:
            exact_opts = [
                it for it in candidates if _item_matches_option_name(it, opt_cf, exact=True)
            ]
            candidates = exact_opts or [
                it for it in candidates if _item_matches_option_name(it, opt_cf, exact=False)
            ]

    if not candidates:
        identifier = dish_name or raw_dish_id or raw_item_id or 'вказану страву'
        msg = f'Позицію «{identifier}» не знайдено у вашому кошику.'
        return None, {'success': False, 'error': msg, 'message': msg}

    if len(candidates) == 1:
        return candidates[0], None

    candidates_payload = [
        {
            'cart_item_id': it.id,
            'item_id': it.id,
            'dish_id': it.dish_id,
            'title': it.dish.title if it.dish else 'Страва',
            'quantity': it.quantity,
            'selected_options': it.selected_options or [],
        }
        for it in candidates
    ]
    ambiguous_msg = (
        'У кошику знайдено кілька позицій цієї страви з різними опціями. '
        'Уточніть cart_item_id, option_id або option_name.'
    )
    return None, {
        'success': False,
        'error': ambiguous_msg,
        'message': ambiguous_msg,
        'ambiguous': True,
        'candidates': candidates_payload,
    }


SUPPORT_AGENT_TOOLS: list[dict[str, Any]] = [
    {
        'type': 'function',
        'function': {
            'name': 'check_order_status',
            'description': (
                'Отримати актуальний статус доставки замовлення, орієнтовний час '
                'прибуття (ETA) та адресу за номером замовлення.'
            ),
            'parameters': {
                'type': 'object',
                'properties': {
                    'order_id': {
                        'type': 'string',
                        'description': (
                            'Номер замовлення у форматі DB-0001 або числовий ID '
                            "(наприклад: 'DB-0001' або '1042')"
                        ),
                    }
                },
                'required': ['order_id'],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'search_dishes',
            'description': (
                'Гібридний пошук і підбір доступних страв та напоїв у меню з '
                'точним складом, КБЖУ, алергенами та обмеженнями '
                "(категорії: 'drinks', 'pizza', 'sushi', 'burgers', 'desserts', "
                "'bowls-salads', 'sets'). Фільтри алергенів, вагітності, "
                'веганства, ціни та калорійності виконуються строго в SQL. '
                'Якщо у знайденої страви порожній склад (ingredients) при '
                'запиті про тяжку алергію — порадь уточнити у оператора. '
                'Обов’язково викликай цей інструмент при підборі страв!'
            ),
            'parameters': {
                'type': 'object',
                'properties': {
                    'query': {
                        'type': 'string',
                        'description': (
                            "Ключове слово або опис пошуку (наприклад: 'піца', "
                            "'рол', 'бургер', 'салат', 'лимонад')"
                        ),
                    },
                    'category_slug': {
                        'type': 'string',
                        'description': (
                            "Слаг категорії: 'drinks' (для напоїв, фрешів, "
                            "чаю, кави), 'pizza', 'sushi', 'burgers', "
                            "'desserts', 'bowls-salads', 'sets'"
                        ),
                    },
                    'max_price': {
                        'type': 'number',
                        'description': 'Максимальна ціна страви у гривнях',
                    },
                    'is_vegetarian': {
                        'type': 'boolean',
                        'description': 'Фільтр лише вегетаріанських страв',
                    },
                    'is_vegan': {
                        'type': 'boolean',
                        'description': 'Фільтр лише веганських страв',
                    },
                    'is_spicy': {
                        'type': 'boolean',
                        'description': 'Фільтр гострих або негострих страв',
                    },
                    'max_calories': {
                        'type': 'integer',
                        'description': 'Максимальна калорійність (ккал)',
                    },
                    'exclude_allergens': {
                        'type': 'array',
                        'items': {'type': 'string'},
                        'description': (
                            'Список кодів або назв алергенів для виключення '
                            "(наприклад: ['sesame', 'nuts', 'lactose', 'gluten', "
                            "'peanuts', 'fish', 'crustaceans', 'soy', 'eggs', "
                            "'mustard', 'celery'])"
                        ),
                    },
                    'safe_for_pregnancy': {
                        'type': 'boolean',
                        'description': (
                            'Якщо true — повертає лише страви, безпечні для '
                            'вагітних та без сирої риби'
                        ),
                    },
                    'limit': {
                        'type': 'integer',
                        'minimum': 1,
                        'maximum': 20,
                        'description': 'Максимальна кількість результатів (1–20, за замовчуванням 10)',
                    },
                },
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'recognize_dish_from_attachment',
            'description': (
                'Зіставити розпізнану на фото/скріншоті клієнта страву з доступним '
                'меню Double Bite. Якщо клієнт явно хоче замовити '
                '(user_wants_to_order=true), впевненість confidence >= 0.85 і '
                'знайдено рівно одну доступну страву без конфліктуючих опцій — '
                'одразу додає її в кошик і повертає upsell_candidates; якщо '
                'фото без тексту, питання «Що це?», confidence < 0.85 або '
                'знайдено 2+ кандидати — повертає точні позиції з цінами з БД '
                'для підтвердження клієнтом.'
            ),
            'parameters': {
                'type': 'object',
                'properties': {
                    'attachment_id': {
                        'type': 'integer',
                        'description': 'ID прикріпленого фото з поточного повідомлення клієнта',
                    },
                    'detected_dish_name': {
                        'type': 'string',
                        'description': 'Розпізнана назва страви або сету із зображення',
                    },
                    'detected_keywords': {
                        'type': 'array',
                        'items': {'type': 'string'},
                        'description': 'Ключові слова та інгредієнти, видимі на фото',
                    },
                    'confidence': {
                        'type': 'number',
                        'minimum': 0,
                        'maximum': 1,
                        'description': 'Рівень впевненості розпізнавання від 0.0 до 1.0',
                    },
                    'user_wants_to_order': {
                        'type': 'boolean',
                        'description': (
                            'true, якщо клієнт явно просить додати чи замовити цю '
                            'страву («Хочу цей сет», «Додай», «Замовлю це»); false, '
                            'якщо прислано просто фото без тексту або питання «Що це?»'
                        ),
                    },
                },
                'required': [
                    'attachment_id',
                    'detected_dish_name',
                    'confidence',
                    'user_wants_to_order',
                ],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'get_active_promotions',
            'description': (
                'Отримати актуальні активні акції та знижки Double Bite з бази '
                'даних із перевіркою доступності (eligible_now) відносно '
                'поточної суми кошика клієнта.'
            ),
            'parameters': {
                'type': 'object',
                'properties': {
                    'cart_total': {
                        'type': 'number',
                        'description': (
                            'Поточна сума кошика у гривнях '
                            "(необов'язково: якщо не передано, береться з "
                            'поточного кошика клієнта)'
                        ),
                    },
                },
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'get_faq_answer',
            'description': (
                'Гібридний пошук у базі знань Double Bite: умови доставки, '
                'мінімальна сума замовлення, години роботи, способи оплати, '
                'повернення.'
            ),
            'parameters': {
                'type': 'object',
                'properties': {
                    'query': {
                        'type': 'string',
                        'description': (
                            "Запитання або тема (наприклад: 'вартість доставки', "
                            "'графік роботи')"
                        ),
                    }
                },
                'required': ['query'],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'add_to_cart',
            'description': (
                'Автономно додати страву та обраний модифікатор до кошика клієнта. '
                'Обов’язково викликай цей інструмент, коли клієнт просить додати '
                'будь-яку страву! Можна вказувати dish_id АБО назву страви dish_name. '
                'При додаванні основної страви (upsell_group=main) може повернути '
                '1–2 доступні кандидати допродажу в upsell_candidates (максимум '
                'один раз за цикл замовлення).'
            ),
            'parameters': {
                'type': 'object',
                'properties': {
                    'dish_id': {
                        'type': 'integer',
                        'description': 'Числовий ID страви (якщо відомий)',
                    },
                    'dish_name': {
                        'type': 'string',
                        'description': (
                            'Назва або частина назви страви для додавання '
                            "(наприклад: 'Піца Буррата', 'Пепероні')"
                        ),
                    },
                    'quantity': {
                        'type': 'integer',
                        'description': 'Кількість порцій (за замовчуванням 1)',
                    },
                    'option_id': {
                        'type': 'integer',
                        'description': "ID опції чи розміру страви (необов'язково)",
                    },
                },
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'update_cart_quantity',
            'description': (
                'Змінити кількість порцій існуючої страви у кошику клієнта '
                '(наприклад, зменшити до 2 або збільшити). Обов’язково викликай '
                'цей інструмент, коли клієнт просить змінити/зменшити кількість! '
                'Якщо quantity=0, страва видаляється.'
            ),
            'parameters': {
                'type': 'object',
                'properties': {
                    'quantity': {
                        'type': 'integer',
                        'description': (
                            'Нова підсумкова кількість порцій '
                            '(якщо 0 — страва видаляється)'
                        ),
                    },
                    'dish_id': {
                        'type': 'integer',
                        'description': 'ID страви у кошику',
                    },
                    'dish_name': {
                        'type': 'string',
                        'description': (
                            'Назва страви у кошику '
                            "(наприклад: 'Піца Веганська з Артишоками')"
                        ),
                    },
                    'item_id': {
                        'type': 'integer',
                        'description': 'ID позиції у кошику (якщо відомий)',
                    },
                    'cart_item_id': {
                        'type': 'integer',
                        'description': (
                            'ID позиції CartItem у кошику (аліас для item_id)'
                        ),
                    },
                    'option_id': {
                        'type': 'integer',
                        'description': (
                            "ID опції страви для точного вибору позиції (необов'язково)"
                        ),
                    },
                    'option_name': {
                        'type': 'string',
                        'description': (
                            'Назва опції страви для точного вибору позиції '
                            "(необов'язково)"
                        ),
                    },
                },
                'required': ['quantity'],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'remove_from_cart',
            'description': (
                'Видалити позицію або страву з кошика клієнта за назвою '
                'dish_name, dish_id, item_id/cart_item_id або опцією.'
            ),
            'parameters': {
                'type': 'object',
                'properties': {
                    'dish_name': {
                        'type': 'string',
                        'description': (
                            'Назва страви для видалення з кошика '
                            "(наприклад: 'Піца Веганська')"
                        ),
                    },
                    'dish_id': {
                        'type': 'integer',
                        'description': 'ID страви для видалення, якщо відомий',
                    },
                    'item_id': {
                        'type': 'integer',
                        'description': 'ID позиції CartItem у кошику',
                    },
                    'cart_item_id': {
                        'type': 'integer',
                        'description': (
                            'ID позиції CartItem у кошику (аліас для item_id)'
                        ),
                    },
                    'option_id': {
                        'type': 'integer',
                        'description': (
                            "ID опції страви для точного вибору позиції (необов'язково)"
                        ),
                    },
                    'option_name': {
                        'type': 'string',
                        'description': (
                            'Назва опції страви для точного вибору позиції '
                            "(необов'язково)"
                        ),
                    },
                },
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'view_cart',
            'description': (
                'Отримати поточний склад кошика клієнта (список страв, порції, '
                'опції, знижку за акцією, доставку та підсумкову суму).'
            ),
            'parameters': {
                'type': 'object',
                'properties': {},
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'prepare_or_create_chat_order',
            'description': (
                'Оформити замовлення прямо у чаті з поточного кошика клієнта. '
                'Автоматично підставляє відомі імʼя, телефон, email і адресу '
                'з профілю або памʼяті клієнта; якщо бракує обовʼязкових даних — '
                'повертає missing_fields (запитай у клієнта лише їх). '
                'Застосовує найкращу активну акцію, створює замовлення DB-XXXX-XXXX '
                'і для ONLINE повертає платіжну картку Stripe Checkout.'
            ),
            'parameters': {
                'type': 'object',
                'properties': {
                    'customer_name': {
                        'type': 'string',
                        'description': "Ім'я отримувача замовлення",
                    },
                    'customer_phone': {
                        'type': 'string',
                        'description': 'Контактний номер телефону (+380...)',
                    },
                    'customer_email': {
                        'type': 'string',
                        'description': 'Email клієнта для надсилання PDF-чека',
                    },
                    'delivery_address': {
                        'type': 'string',
                        'description': 'Повна адреса доставки (місто, вулиця, будинок, кв.)',
                    },
                    'payment_method': {
                        'type': 'string',
                        'enum': ['ONLINE', 'CASH', 'CARD'],
                        'description': (
                            "Спосіб оплати: 'ONLINE' (картка/Apple Pay/Google Pay через Stripe), "
                            "'CASH' (готівкою курʼєру) або 'CARD' (терміналом курʼєру)"
                        ),
                    },
                    'notes': {
                        'type': 'string',
                        'description': "Коментар до замовлення (необов'язково)",
                    },
                    'confirm_saved_profile': {
                        'type': 'boolean',
                        'description': 'Підтвердження використання збережених реквізитів профілю',
                    },
                },
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'submit_complaint_or_escalate',
            'description': (
                'Оформити скаргу або викликати чергового адміністратора ресторану. '
                'Автоматично підтягує вказаний order_id або останнє замовлення клієнта '
                '(номер, статус, точний час доставки delivered_at_kyiv, адресу, склад, '
                'суму), одразу створює тікет, переводить сесію в ESCALATED і передає '
                'всю інформацію та фото у пульт і Telegram Forum Topic.'
            ),
            'parameters': {
                'type': 'object',
                'properties': {
                    'reason': {
                        'type': 'string',
                        'enum': [
                            'COMPLAINT',
                            'ORDER_ISSUE',
                            'HUMAN_REQUESTED',
                            'BOT_CONFUSED',
                        ],
                        'description': (
                            "Причина звернення: 'COMPLAINT', 'ORDER_ISSUE', "
                            "'HUMAN_REQUESTED', 'BOT_CONFUSED'"
                        ),
                    },
                    'details': {
                        'type': 'string',
                        'description': (
                            'Опис проблеми або суті скарги клієнта (якщо вже відомі)'
                        ),
                    },
                    'order_id': {
                        'type': 'string',
                        'description': (
                            'Номер замовлення (#DB-XXXX-XXXX або числовий ID), якщо '
                            "клієнт його назвав (необов'язково — сервер підтягне останнє)"
                        ),
                    },
                    'customer_declined_photo': {
                        'type': 'boolean',
                        'description': (
                            'true, якщо клієнт явно повідомив, що не може або не хоче '
                            'надсилати фото'
                        ),
                    },
                    'customer_phone': {
                        'type': 'string',
                        'description': (
                            'Контактний телефон клієнта (якщо відомий або наданий)'
                        ),
                    },
                },
                'required': ['reason'],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'escalate_to_operator',
            'description': (
                'Аліас submit_complaint_or_escalate для виклику чергового '
                'адміністратора/оператора ресторану.'
            ),
            'parameters': {
                'type': 'object',
                'properties': {
                    'reason': {
                        'type': 'string',
                        'description': (
                            "Причина ескалації: 'COMPLAINT', 'ORDER_ISSUE', "
                            "'HUMAN_REQUESTED', 'BOT_CONFUSED'"
                        ),
                    },
                    'details': {
                        'type': 'string',
                        'description': (
                            'Стислий опис проблеми та суті звернення для персоналу'
                        ),
                    },
                    'order_id': {
                        'type': 'string',
                        'description': (
                            'Номер замовлення (наприклад: DB-0001 або 1042), '
                            'якщо відомий або згаданий клієнтом'
                        ),
                    },
                    'customer_declined_photo': {
                        'type': 'boolean',
                        'description': 'Чи відмовився клієнт надсилати фото',
                    },
                    'customer_phone': {
                        'type': 'string',
                        'description': (
                            'Контактний телефон клієнта (якщо відомий або наданий)'
                        ),
                    },
                },
                'required': ['reason', 'details'],
            },
        },
    },
]


def _handle_check_order_status(
    arguments: dict[str, Any],
    request: HttpRequest | None,
) -> dict[str, Any]:
    order_id = arguments.get('order_id')
    if (
        order_id is None
        or isinstance(order_id, bool)
        or (isinstance(order_id, str) and not order_id.strip())
        or order_id == 0
    ):
        return {'error': 'Будь ласка, вкажіть номер замовлення.'}
    if request is None:
        return {'error': 'Запит не надано для перевірки прав доступу.'}
    return check_order_status_for_request(request, order_id)


def _parse_optional_bool(raw: Any, field_name: str) -> tuple[bool | None, str | None]:
    if raw is None or raw == '':
        return None, None
    if isinstance(raw, bool):
        return raw, None
    if isinstance(raw, str):
        cleaned = raw.strip().lower()
        if cleaned in ('true', '1'):
            return True, None
        if cleaned in ('false', '0'):
            return False, None
    return None, f'Некоректне значення {field_name}.'


def _parse_exclude_allergens(raw: Any) -> tuple[list[str] | None, str | None]:
    if raw is None or raw == '':
        return None, None
    if isinstance(raw, str):
        parts = [part.strip() for part in re.split(r'[,;]', raw) if part.strip()]
        return parts or None, None
    if isinstance(raw, (list, tuple, set)):
        items: list[str] = []
        for entry in raw:
            if not isinstance(entry, str):
                return None, 'Некоректне значення exclude_allergens.'
            for part in re.split(r'[,;]', entry):
                cleaned = part.strip()
                if cleaned:
                    items.append(cleaned)
        return items or None, None
    return None, 'Некоректне значення exclude_allergens.'


def _handle_search_dishes(arguments: dict[str, Any]) -> dict[str, Any]:
    query = str(arguments.get('query') or '')
    category_slug = arguments.get('category_slug')
    if category_slug is not None and not isinstance(category_slug, str):
        category_slug = str(category_slug)

    raw_max_price = arguments.get('max_price')
    max_price: Decimal | None = None
    if raw_max_price not in (None, ''):
        if isinstance(raw_max_price, bool):
            return {'error': 'Некоректне значення max_price.'}
        try:
            dec = (
                raw_max_price
                if isinstance(raw_max_price, Decimal)
                else Decimal(str(raw_max_price))
            )
            if not dec.is_finite() or dec < Decimal('0.00'):
                return {'error': 'Некоректне значення max_price.'}
            max_price = dec
        except (InvalidOperation, ValueError, TypeError):
            return {'error': 'Некоректне значення max_price.'}

    is_vegetarian, err = _parse_optional_bool(arguments.get('is_vegetarian'), 'is_vegetarian')
    if err:
        return {'error': err}

    is_vegan, err = _parse_optional_bool(arguments.get('is_vegan'), 'is_vegan')
    if err:
        return {'error': err}

    is_spicy, err = _parse_optional_bool(arguments.get('is_spicy'), 'is_spicy')
    if err:
        return {'error': err}

    safe_for_pregnancy, err = _parse_optional_bool(
        arguments.get('safe_for_pregnancy'),
        'safe_for_pregnancy',
    )
    if err:
        return {'error': err}

    exclude_allergens, err = _parse_exclude_allergens(arguments.get('exclude_allergens'))
    if err:
        return {'error': err}

    raw_max_cal = arguments.get('max_calories')
    max_calories: int | None = None
    if raw_max_cal not in (None, ''):
        max_calories = _parse_strict_int(raw_max_cal, min_value=0, max_value=_INT32_MAX)
        if max_calories is None:
            return {'error': 'Некоректне значення max_calories.'}

    raw_limit = arguments.get('limit')
    limit = 10
    if raw_limit not in (None, ''):
        parsed_limit = _parse_strict_int(raw_limit, min_value=1, max_value=_INT32_MAX)
        if parsed_limit is None:
            return {'error': 'Некоректне значення limit.'}
        limit = min(parsed_limit, 20)

    dishes = search_dishes_for_agent(
        query=query,
        category_slug=category_slug,
        max_price=max_price,
        is_vegetarian=is_vegetarian,
        is_vegan=is_vegan,
        is_spicy=is_spicy,
        safe_for_pregnancy=safe_for_pregnancy,
        max_calories=max_calories,
        exclude_allergens=exclude_allergens,
        limit=limit,
    )
    return {
        'count': len(dishes),
        'dishes': dishes,
    }


def _has_conflicting_options(options: list[DishOption]) -> bool:
    if len(options) < 2:
        return False
    zero_delta_count = sum(
        1 for opt in options if opt.price_delta == Decimal('0.00')
    )
    if zero_delta_count >= 2:
        return True
    size_matches = sum(
        1 for opt in options if _CONFLICTING_SIZE_RE.search(opt.name or '')
    )
    if size_matches >= 2:
        return True
    variant_matches = sum(
        1 for opt in options if _CONFLICTING_VARIANT_RE.search(opt.name or '')
    )
    return variant_matches >= 2


def _dish_contains_disliked_term(dish: Dish, disliked_terms: tuple[str, ...] | list[str]) -> bool:
    if not disliked_terms:
        return False
    haystack = ' '.join(
        filter(
            None,
            (
                dish.title.casefold(),
                dish.ingredients.casefold(),
                dish.description.casefold(),
                dish.allergens.casefold(),
            ),
        )
    )
    return any(term in haystack for term in disliked_terms)


def _resolve_active_session(
    request: HttpRequest | None,
    session: ChatSession | None,
) -> ChatSession | None:
    if session is not None:
        return session
    if request is not None:
        return ChatSessionService.get_active_session(request)
    return None


def _get_upsell_candidates(
    request: HttpRequest | None,
    session: ChatSession | None,
    *,
    added_dish: Dish,
    limit: int = 2,
) -> list[dict[str, Any]]:
    if added_dish.upsell_group != UpsellGroup.MAIN:
        return []

    effective_session = _resolve_active_session(request, session)
    if effective_session is not None:
        db_offered = (
            ChatSession.objects.filter(pk=effective_session.pk)
            .values_list('upsell_offered_in_order_cycle', flat=True)
            .first()
        )
        already_offered = (
            bool(db_offered)
            if db_offered is not None
            else bool(effective_session.upsell_offered_in_order_cycle)
        )
        effective_session.upsell_offered_in_order_cycle = already_offered
        if session is not None and session is not effective_session:
            session.upsell_offered_in_order_cycle = already_offered
        if already_offered:
            return []

    cart_dish_ids: set[int] = {added_dish.id}
    cart_upsell_groups: set[str] = {added_dish.upsell_group}
    if request is not None:
        cart = CartService.get_cart(request)
        if cart is not None:
            for cart_item in cart.items.select_related('dish').all():
                if cart_item.dish_id:
                    cart_dish_ids.add(cart_item.dish_id)
                if cart_item.dish is not None:
                    cart_upsell_groups.add(cart_item.dish.upsell_group)

    preferred_groups = [
        group
        for group in (
            UpsellGroup.DRINK,
            UpsellGroup.SALAD_STARTER,
            UpsellGroup.DESSERT,
        )
        if group not in cart_upsell_groups
    ]
    if not preferred_groups:
        return []

    memory = get_customer_memory(session=effective_session, request=request)
    profile = parse_customer_dietary_profile(memory)
    qs = filter_dishes(
        exclude_allergens=list(profile.exclude_allergens) or None,
        safe_for_pregnancy=True if profile.safe_for_pregnancy else None,
        is_vegan=True if profile.is_vegan else None,
        is_vegetarian=True if profile.is_vegetarian else None,
        is_spicy=False if profile.exclude_spicy else None,
        only_available=True,
    ).filter(upsell_group__in=preferred_groups).exclude(id__in=cart_dish_ids)
    if profile.exclude_raw_fish:
        qs = qs.filter(contains_raw_fish=False)

    _excluded_codes, allergen_text_terms = resolve_allergen_exclusion_filters(
        profile.exclude_allergens
    )
    candidates_by_group: dict[str, list[Dish]] = {g: [] for g in preferred_groups}
    for dish in qs.order_by('price', 'id'):
        if _dish_contains_disliked_term(dish, profile.disliked_ingredients):
            continue
        if allergen_text_terms:
            allergen_haystack = ' '.join(
                filter(
                    None,
                    (
                        dish.title.casefold(),
                        dish.ingredients.casefold(),
                        dish.description.casefold(),
                        dish.allergens.casefold(),
                    ),
                )
            )
            if any(
                term in allergen_haystack and f'без {term}' not in allergen_haystack
                for term in allergen_text_terms
            ):
                continue
        if dish.upsell_group in candidates_by_group:
            candidates_by_group[dish.upsell_group].append(dish)

    picked: list[Dish] = []
    for group in preferred_groups:
        if candidates_by_group[group] and len(picked) < limit:
            picked.append(candidates_by_group[group][0])
    if len(picked) < limit:
        picked_ids = {d.id for d in picked}
        for group in preferred_groups:
            for dish in candidates_by_group[group]:
                if dish.id not in picked_ids and len(picked) < limit:
                    picked.append(dish)
                    picked_ids.add(dish.id)

    if effective_session is not None and picked:
        updated = ChatSession.objects.filter(
            pk=effective_session.pk,
            upsell_offered_in_order_cycle=False,
        ).update(upsell_offered_in_order_cycle=True)
        effective_session.upsell_offered_in_order_cycle = True
        if session is not None and session is not effective_session:
            session.upsell_offered_in_order_cycle = True
        if updated == 0:
            return []

    return [
        {
            'dish_id': dish.id,
            'title': dish.title,
            'price': float(dish.price),
            'upsell_group': dish.upsell_group,
        }
        for dish in picked[:limit]
    ]


def _match_dishes_for_vision(
    detected_dish_name: str,
    detected_keywords: list[str],
) -> tuple[Dish | None, list[Dish], bool, bool]:
    available_dishes = list(
        Dish.objects.filter(is_available=True, category__is_active=True)
        .select_related('category')
        .prefetch_related('options')
        .order_by('id')
    )
    if not available_dishes:
        return None, [], False, False

    cleaned_name = ' '.join(detected_dish_name.strip().split())
    target_cf = cleaned_name.casefold()
    name_keywords = _extract_meaningful_keywords(target_cf) if target_cf else []

    if target_cf:
        exact_matches = [
            dish for dish in available_dishes if dish.title.strip().casefold() == target_cf
        ]
        if len(exact_matches) == 1:
            return exact_matches[0], exact_matches, False, False
        if len(exact_matches) > 1:
            return None, exact_matches[:5], True, False

        unavailable_titles = (
            Dish.objects.filter(Q(is_available=False) | Q(category__is_active=False))
            .values_list('title', flat=True)
        )
        has_unavailable_exact = any(
            str(title or '').strip().casefold() == target_cf
            for title in unavailable_titles
        )
        if has_unavailable_exact:
            alternatives = [
                dish
                for dish in available_dishes
                if target_cf in dish.title.casefold()
                or (
                    name_keywords
                    and all(kw in dish.title.casefold() for kw in name_keywords)
                )
            ]
            alternatives.sort(key=lambda d: (len(d.title), d.id))
            return None, alternatives[:5], False, True

        substring_matches = [
            dish
            for dish in available_dishes
            if target_cf in dish.title.casefold()
            or (len(dish.title.strip()) >= 4 and dish.title.strip().casefold() in target_cf)
        ]
        if len(substring_matches) == 1:
            if name_keywords:
                return substring_matches[0], substring_matches, False, False
            return None, substring_matches, True, False
        if len(substring_matches) > 1:
            substring_matches.sort(key=lambda d: (len(d.title), d.id))
            return None, substring_matches[:5], True, False

    extra_keywords: list[str] = []
    for raw_kw in detected_keywords:
        for token in _extract_meaningful_keywords(raw_kw.casefold()):
            if token not in name_keywords and token not in extra_keywords:
                extra_keywords.append(token)
    all_keywords = [*name_keywords, *extra_keywords]

    if all_keywords:
        scored: list[tuple[int, bool, int, Dish]] = []
        for dish in available_dishes:
            title_cf = dish.title.casefold()
            body_cf = ' '.join(
                filter(
                    None,
                    (
                        dish.description.casefold(),
                        dish.ingredients.casefold(),
                        dish.category.name.casefold(),
                    ),
                )
            )
            score = 0
            all_name_in_title = bool(name_keywords) and all(
                kw in title_cf for kw in name_keywords
            )
            if all_name_in_title:
                score += 10
            for kw in name_keywords:
                if kw in title_cf:
                    score += 4
                elif kw in body_cf:
                    score += 1
            for kw in extra_keywords:
                if kw in title_cf:
                    score += 3
                elif kw in body_cf:
                    score += 1
            if score > 0:
                scored.append((score, all_name_in_title, len(dish.title), dish))

        if scored:
            scored.sort(key=lambda item: (-item[0], not item[1], item[2], item[3].id))
            top_score, top_all_title, _, top_dish = scored[0]
            if len(scored) == 1:
                return top_dish, [top_dish], False, False
            second_score = scored[1][0]
            if top_all_title and top_score >= second_score + 4:
                return top_dish, [top_dish], False, False
            return None, [item[3] for item in scored[:5]], True, False

    fallback_query = ' '.join(filter(None, [cleaned_name, *detected_keywords])).strip()
    if fallback_query:
        agent_results = search_dishes_for_agent(query=fallback_query, limit=5)
        if agent_results:
            by_id = {dish.id: dish for dish in available_dishes}
            ordered = [by_id[row['id']] for row in agent_results if row.get('id') in by_id]
            if len(ordered) == 1:
                return ordered[0], ordered, False, False
            if len(ordered) > 1:
                return None, ordered[:5], True, False

    return None, [], False, False


def _handle_recognize_dish_from_attachment(
    arguments: dict[str, Any],
    request: HttpRequest | None,
    session: ChatSession | None,
) -> dict[str, Any]:
    attachment_id = _parse_strict_int(arguments.get('attachment_id'), min_value=1)
    if attachment_id is None:
        return {
            'matched': False,
            'auto_added': False,
            'ambiguous': False,
            'confidence': 0.0,
            'candidates': [],
            'upsell_candidates': [],
            'error': 'Некоректний ідентифікатор вкладення.',
        }

    attachment = (
        ChatAttachment.objects.select_related('session', 'session__user')
        .filter(pk=attachment_id)
        .first()
    )
    if attachment is None:
        return {
            'matched': False,
            'auto_added': False,
            'ambiguous': False,
            'confidence': 0.0,
            'candidates': [],
            'upsell_candidates': [],
            'error': 'Вкладення не знайдено.',
        }

    if session is not None and attachment.session_id != session.session_uuid:
        return {
            'matched': False,
            'auto_added': False,
            'ambiguous': False,
            'confidence': 0.0,
            'candidates': [],
            'upsell_candidates': [],
            'error': 'Доступ до вкладення заборонено.',
        }
    if session is None and request is not None and not user_can_access_attachment(request, attachment):
        return {
            'matched': False,
            'auto_added': False,
            'ambiguous': False,
            'confidence': 0.0,
            'candidates': [],
            'upsell_candidates': [],
            'error': 'Доступ до вкладення заборонено.',
        }

    raw_confidence = arguments.get('confidence')
    if raw_confidence is None or isinstance(raw_confidence, bool):
        return {
            'matched': False,
            'auto_added': False,
            'ambiguous': False,
            'confidence': 0.0,
            'candidates': [],
            'upsell_candidates': [],
            'error': 'Некоректне значення confidence.',
        }
    try:
        confidence = float(raw_confidence)
    except (TypeError, ValueError):
        return {
            'matched': False,
            'auto_added': False,
            'ambiguous': False,
            'confidence': 0.0,
            'candidates': [],
            'upsell_candidates': [],
            'error': 'Некоректне значення confidence.',
        }
    if not math.isfinite(confidence) or not (0.0 <= confidence <= 1.0):
        return {
            'matched': False,
            'auto_added': False,
            'ambiguous': False,
            'confidence': 0.0,
            'candidates': [],
            'upsell_candidates': [],
            'error': 'Некоректне значення confidence.',
        }

    user_wants_to_order, wants_err = _parse_optional_bool(
        arguments.get('user_wants_to_order'),
        'user_wants_to_order',
    )
    if wants_err or user_wants_to_order is None:
        return {
            'matched': False,
            'auto_added': False,
            'ambiguous': False,
            'confidence': confidence,
            'candidates': [],
            'upsell_candidates': [],
            'error': wants_err or 'Некоректне значення user_wants_to_order.',
        }

    detected_dish_name = str(arguments.get('detected_dish_name') or '').strip()
    raw_keywords = arguments.get('detected_keywords')
    detected_keywords: list[str] = []
    if isinstance(raw_keywords, (list, tuple)):
        detected_keywords = [
            str(item).strip()
            for item in raw_keywords
            if isinstance(item, str) and item.strip()
        ]
    elif isinstance(raw_keywords, str) and raw_keywords.strip():
        detected_keywords = [
            part.strip() for part in re.split(r'[,;]', raw_keywords) if part.strip()
        ]

    if not detected_dish_name:
        cached_analysis: dict[str, Any] | None = (
            attachment.vision_analysis
            if isinstance(attachment.vision_analysis, dict)
            else None
        )
        if cached_analysis is None and attachment.sha256_hash:
            cached_att = (
                ChatAttachment.objects.filter(
                    sha256_hash=attachment.sha256_hash,
                    vision_analysis__isnull=False,
                )
                .exclude(pk=attachment.pk)
                .order_by('-created_at', '-id')
                .first()
            )
            if cached_att is not None and isinstance(cached_att.vision_analysis, dict):
                cached_analysis = cached_att.vision_analysis
        if cached_analysis is not None:
            cached_name = str(
                cached_analysis.get('detected_dish_name') or ''
            ).strip()
            if cached_name:
                detected_dish_name = cached_name
            if not detected_keywords and isinstance(
                cached_analysis.get('detected_keywords'), list
            ):
                detected_keywords = [
                    str(k).strip()
                    for k in cached_analysis['detected_keywords']
                    if isinstance(k, str) and k.strip()
                ]

    matched_dish, candidate_dishes, ambiguous, unavailable_exact = _match_dishes_for_vision(
        detected_dish_name,
        detected_keywords,
    )
    serialized_candidates = [serialize_dish_for_agent(d) for d in candidate_dishes]
    serialized_dish = (
        serialize_dish_for_agent(matched_dish)
        if matched_dish is not None and not ambiguous and not unavailable_exact
        else None
    )

    has_conflicting_options = (
        _has_conflicting_options(list(matched_dish.options.all()))
        if matched_dish is not None
        else False
    )

    can_auto_add = bool(
        matched_dish is not None
        and not ambiguous
        and not unavailable_exact
        and confidence >= VISION_AUTO_ADD_CONFIDENCE_THRESHOLD
        and user_wants_to_order
        and not has_conflicting_options
        and request is not None
    )

    if can_auto_add and matched_dish is not None and request is not None:
        try:
            cart_item = CartService.add_dish(
                request=request,
                dish_id=matched_dish.id,
                quantity=1,
            )
            if hasattr(request, 'session'):
                request.session.save()
            cart = CartService.get_cart(request)
            total_amount = float(cart.total_amount) if cart else 0.0
            items_count = CartService.get_items_count(request)
            upsell_candidates = _get_upsell_candidates(
                request,
                session or attachment.session,
                added_dish=matched_dish,
            )
            attachment.vision_analysis = {
                'detected_dish_name': detected_dish_name,
                'detected_keywords': detected_keywords,
                'confidence': confidence,
                'matched_dish_id': matched_dish.id,
                'matched_dish_title': matched_dish.title,
                'auto_added': True,
            }
            attachment.save(update_fields=['vision_analysis'])
            return {
                'matched': True,
                'auto_added': True,
                'ambiguous': False,
                'confidence': confidence,
                'dish': serialized_dish,
                'candidates': [serialized_dish] if serialized_dish else [],
                'upsell_candidates': upsell_candidates,
                'action': 'add_to_cart',
                'dish_id': matched_dish.id,
                'dish_title': cart_item.dish.title,
                'unit_price': float(cart_item.unit_price),
                'total_amount': total_amount,
                'cart_items_count': items_count,
                'message': (
                    f'Страву «{cart_item.dish.title}» '
                    f'({float(cart_item.unit_price):.2f} грн) розпізнано та '
                    'додано до кошика.'
                ),
            }
        except (
            Http404,
            CartEmptyError,
            CartForbiddenError,
            DishNotFoundError,
            DishUnavailableError,
            InvalidOptionError,
        ) as exc:
            return {
                'matched': True,
                'auto_added': False,
                'ambiguous': False,
                'confidence': confidence,
                'dish': serialized_dish,
                'candidates': serialized_candidates,
                'upsell_candidates': [],
                'error': str(exc),
            }

    attachment.vision_analysis = {
        'detected_dish_name': detected_dish_name,
        'detected_keywords': detected_keywords,
        'confidence': confidence,
        'matched_dish_id': matched_dish.id if matched_dish is not None else None,
        'ambiguous': ambiguous,
        'auto_added': False,
    }
    attachment.save(update_fields=['vision_analysis'])

    if unavailable_exact:
        return {
            'matched': False,
            'auto_added': False,
            'ambiguous': False,
            'confidence': confidence,
            'dish': None,
            'candidates': serialized_candidates,
            'upsell_candidates': [],
            'message': (
                'На жаль, ця страва зараз у стоп-листі (недоступна). '
                'Запропонуйте клієнту доступні альтернативи та запитайте підтвердження.'
                if serialized_candidates
                else 'На жаль, ця страва зараз недоступна (у стоп-листі).'
            ),
        }

    if not candidate_dishes:
        return {
            'matched': False,
            'auto_added': False,
            'ambiguous': False,
            'confidence': confidence,
            'dish': None,
            'candidates': [],
            'upsell_candidates': [],
            'message': 'На жаль, точної відповідності у доступному меню не знайдено.',
        }

    return {
        'matched': True,
        'auto_added': False,
        'ambiguous': ambiguous,
        'confidence': confidence,
        'dish': serialized_dish,
        'candidates': serialized_candidates,
        'upsell_candidates': [],
        'requires_option_choice': has_conflicting_options,
        'message': (
            'Знайдено кілька схожих позицій — уточніть у клієнта точний вибір.'
            if ambiguous
            else (
                'Страва має кілька обовʼязкових варіантів опцій — уточніть вибір.'
                if has_conflicting_options
                else 'Страву знайдено в меню — назвіть точну назву, ціну та запитайте підтвердження.'
            )
        ),
    }


def _handle_get_active_promotions(
    arguments: dict[str, Any],
    request: HttpRequest | None,
) -> dict[str, Any]:
    raw_cart_total = arguments.get('cart_total')
    cart_total: Decimal | None = None
    cart_dish_ids: set[int] | None = None
    cart_category_ids: set[int] | None = None
    if raw_cart_total not in (None, ''):
        if isinstance(raw_cart_total, bool):
            return {'error': 'Некоректне значення cart_total.'}
        try:
            dec = (
                raw_cart_total
                if isinstance(raw_cart_total, Decimal)
                else Decimal(str(raw_cart_total))
            )
            if not dec.is_finite() or dec < Decimal('0.00'):
                return {'error': 'Некоректне значення cart_total.'}
            cart_total = dec
        except (InvalidOperation, ValueError, TypeError):
            return {'error': 'Некоректне значення cart_total.'}
    elif request is not None:
        cart = CartService.get_cart(request)
        if cart is not None:
            available_items = [
                item
                for item in cart.items.select_related('dish', 'dish__category').all()
                if item.is_available
            ]
            cart_total = sum(
                (item.total_price for item in available_items),
                Decimal('0.00'),
            )
            cart_dish_ids = {item.dish_id for item in available_items}
            cart_category_ids = {
                item.dish.category_id for item in available_items if item.dish_id
            }
        else:
            cart_total = Decimal('0.00')
            cart_dish_ids = set()
            cart_category_ids = set()
    else:
        cart_total = Decimal('0.00')

    promotions = get_active_promotions_for_agent(
        cart_total=cart_total,
        cart_dish_ids=cart_dish_ids,
        cart_category_ids=cart_category_ids,
    )
    return {
        'count': len(promotions),
        'promotions': promotions,
    }


def _handle_get_faq_answer(arguments: dict[str, Any]) -> dict[str, Any]:
    query = str(arguments.get('query') or '')
    answers = get_faq_answers(query, limit=5)
    if not answers:
        return {
            'count': 0,
            'faqs': [],
            'message': 'За вашим запитом інформації в базі знань не знайдено.',
        }
    return {
        'count': len(answers),
        'faqs': answers,
    }


def _handle_submit_complaint_or_escalate(
    arguments: dict[str, Any],
    request: HttpRequest | None,
    session: ChatSession | None,
    *,
    legacy_alias: bool = False,
) -> dict[str, Any]:
    raw_reason = str(arguments.get('reason') or TicketReason.HUMAN_REQUESTED).strip().upper()
    valid_reasons = {choice[0] for choice in TicketReason.choices}
    reason = raw_reason if raw_reason in valid_reasons else TicketReason.HUMAN_REQUESTED

    raw_details = str(arguments.get('details') or '').strip()
    effective_details = (
        raw_details[:1000]
        if raw_details
        else 'Клієнт звернувся за допомогою оператора.'
    )

    order_id_raw = arguments.get('order_id')
    if order_id_raw is None or isinstance(order_id_raw, bool):
        order_ref = ''
    else:
        order_ref = str(order_id_raw).strip()

    declined_photo, _ = _parse_optional_bool(
        arguments.get('customer_declined_photo'),
        'customer_declined_photo',
    )
    customer_declined_photo = bool(declined_photo)
    customer_phone = str(arguments.get('customer_phone') or '')

    if session is None and request is not None:
        session = ChatSessionService.get_or_create_active_session(request)

    order = None
    if order_ref:
        if request is not None:
            order_data = check_order_status_for_request(request, order_ref)
            if 'error' not in order_data and order_data.get('order_id'):
                from orders.models import Order

                order = (
                    Order.objects.prefetch_related('items')
                    .filter(id=order_data['order_id'])
                    .first()
                )
        elif session is not None:
            from orders.models import Order

            scoped_qs = Order.objects.prefetch_related('items')
            if session.user_id is not None:
                scoped_qs = scoped_qs.filter(user_id=session.user_id)
            elif session.guest_token:
                scoped_qs = scoped_qs.filter(
                    user__isnull=True,
                    guest_token=session.guest_token.strip(),
                )
            else:
                scoped_qs = scoped_qs.none()

            normalized_ref = normalize_order_code(order_ref)
            if normalized_ref:
                order = scoped_qs.filter(order_number__iexact=normalized_ref).first()
            if order is None:
                parsed_pk = _parse_strict_int(order_ref.lstrip('#'), min_value=1)
                if parsed_pk is not None:
                    order = scoped_qs.filter(id=parsed_pk).first()
    else:
        order = get_latest_order_for_request(request, session)

    has_attached_photos = False
    if session is not None and session.pk is not None:
        complaint_att_qs = (
            ChatAttachment.objects.filter(
                session=session,
                vision_analysis__isnull=True,
            )
            .filter(Q(message__role=MessageRole.USER) | Q(message__isnull=True))
        )
        if order is not None and order.source_chat_session_id == session.pk:
            complaint_att_qs = complaint_att_qs.filter(
                created_at__gte=order.created_at
            )
        has_attached_photos = complaint_att_qs.exists()

    is_complaint_reason = reason in (TicketReason.COMPLAINT, TicketReason.ORDER_ISSUE)
    missing_for_reply: list[str] = []
    if is_complaint_reason:
        if not raw_details:
            missing_for_reply.append('what_happened')
        if not has_attached_photos and not customer_declined_photo:
            missing_for_reply.append('photo')

    if session is not None:
        try:
            ticket = ChatSessionService.escalate_session(
                session=session,
                reason=reason,
                details=effective_details,
                order=order,
                customer_phone=customer_phone,
            )
        except SupportDeskError as exc:
            return {'error': str(exc)}
        if missing_for_reply and not session.complaint_details_requested:
            ChatSession.objects.filter(pk=session.pk).update(
                complaint_details_requested=True
            )
            session.complaint_details_requested = True
        ticket_id = ticket.id
        ticket_status = ticket.status
    else:
        ticket_id = None
        ticket_status = 'PENDING'

    order_found = order is not None
    order_number = order.order_number if order is not None else ''
    order_status_display = order.get_status_display() if order is not None else ''
    delivered_at_kyiv, delivery_info = (
        format_order_delivery_info(order) if order is not None else (None, '')
    )
    delivery_address = order.delivery_address if order is not None else ''
    items_summary = (
        [f'{item.dish_title} × {item.quantity}' for item in order.items.all()]
        if order is not None
        else []
    )
    total_amount = f'{order.total_amount:.2f}' if order is not None else ''

    return {
        'ticket_id': ticket_id,
        'status': ticket_status if legacy_alias else 'ESCALATED',
        'ticket_status': ticket_status,
        'order_found': order_found,
        'order_number': order_number,
        'order_status_display': order_status_display,
        'delivered_at_kyiv': delivered_at_kyiv,
        'delivery_info': delivery_info,
        'delivery_address': delivery_address,
        'items_summary': items_summary,
        'total_amount': total_amount,
        'has_attached_photos': has_attached_photos,
        'missing_for_reply': missing_for_reply,
        'assigned_role': 'RESTAURANT_ADMIN',
        'support_phone': _get_hotline(),
        'message': (
            'Звернення зареєстровано та передано черговому адміністратору ресторану.'
        ),
    }


def _handle_escalate_to_operator(
    arguments: dict[str, Any],
    request: HttpRequest | None,
    session: ChatSession | None,
) -> dict[str, Any]:
    return _handle_submit_complaint_or_escalate(
        arguments,
        request,
        session,
        legacy_alias=True,
    )


def _handle_add_to_cart(
    arguments: dict[str, Any],
    request: HttpRequest | None,
    session: ChatSession | None = None,
) -> dict[str, Any]:
    if request is None:
        return {'error': 'Неможливо оновити кошик: сесія не знайдена.'}

    dish_id_raw = arguments.get('dish_id')
    dish_id = (
        _parse_strict_int(dish_id_raw, min_value=1)
        if dish_id_raw not in (None, '')
        else None
    )
    dish_name = arguments.get('dish_name')

    qty_raw = arguments.get('quantity')
    if qty_raw in (None, ''):
        quantity = 1
    else:
        parsed_qty = _parse_strict_int(
            qty_raw, min_value=-_INT32_MAX, max_value=_INT32_MAX
        )
        if parsed_qty is None:
            return {'error': 'Некоректна кількість порцій.'}
        quantity = 1 if parsed_qty <= 0 else min(parsed_qty, 99)

    option_id_raw = arguments.get('option_id')
    option_id: int | None = None
    if option_id_raw not in (None, ''):
        option_id = _parse_strict_int(option_id_raw, min_value=1)
        if option_id is None:
            return {'error': 'Некоректний ідентифікатор опції.'}

    dish = _find_dish(dish_id=dish_id, dish_name=dish_name)
    if not dish:
        identifier = dish_name or dish_id_raw or 'невідома страва'
        return {
            'error': (
                f'Страву «{identifier}» не знайдено в меню. '
                'Будь ласка, перевірте назву або скористайтеся пошуком.'
            )
        }

    try:
        item = CartService.add_dish(
            request=request,
            dish_id=dish.id,
            quantity=quantity,
            option_id=option_id,
        )
        if hasattr(request, 'session'):
            request.session.save()

        cart = CartService.get_cart(request)
        total_amount = float(cart.total_amount) if cart else 0.0
        items_count = CartService.get_items_count(request)
        upsell_candidates = _get_upsell_candidates(
            request,
            session,
            added_dish=dish,
        )

        return {
            'success': True,
            'action': 'add_to_cart',
            'dish_id': dish.id,
            'dish_title': item.dish.title,
            'quantity': item.quantity,
            'added_quantity': quantity,
            'unit_price': float(item.unit_price),
            'total_amount': total_amount,
            'cart_items_count': items_count,
            'upsell_candidates': upsell_candidates,
            'message': (
                f'Страву «{item.dish.title}» ({quantity} шт.) '
                'успішно додано до кошика.'
            ),
        }
    except (
        Http404,
        CartEmptyError,
        CartForbiddenError,
        DishNotFoundError,
        DishUnavailableError,
        InvalidOptionError,
    ) as exc:
        return {'error': str(exc)}
    except (ValueError, KeyError, TypeError) as exc:
        return {'error': f'Помилка при додаванні до кошика: {exc!s}'}


def _handle_update_cart_quantity(
    arguments: dict[str, Any],
    request: HttpRequest | None,
    session: ChatSession | None = None,
) -> dict[str, Any]:
    if request is None:
        return {
            'success': False,
            'error': 'Неможливо оновити кошик: сесія не знайдена.',
        }

    quantity = _parse_strict_int(
        arguments.get('quantity'),
        min_value=0,
        max_value=_INT32_MAX,
    )
    if quantity is None:
        return {
            'success': False,
            'error': 'Некоректна кількість порцій. Вкажіть ціле число від 0.',
        }

    cart = CartService.get_cart(request)
    if not cart or cart.items.count() == 0:
        return {
            'success': False,
            'error': 'Ваш кошик наразі порожній, немає страв для зміни кількості.',
        }

    target_item, resolve_error = _resolve_cart_item(cart, arguments)
    if resolve_error is not None or target_item is None:
        return resolve_error or {
            'success': False,
            'error': 'Позицію не знайдено у вашому кошику.',
        }

    dish_title = target_item.dish.title
    dish_id_val = target_item.dish_id
    target_item_id = target_item.id

    if quantity <= 0:
        CartService.remove_item(request, target_item_id)
        actual_quantity = 0
        action_desc = f'Позицію «{dish_title}» видалено з кошика.'
    else:
        updated_item = CartService.update_item_quantity(
            request, target_item_id, quantity
        )
        if updated_item is None:
            return {
                'success': False,
                'error': f'Позицію «{dish_title}» не знайдено у вашому кошику.',
            }
        actual_quantity = updated_item.quantity
        action_desc = (
            f'Кількість страви «{dish_title}» успішно оновлено '
            f'до {actual_quantity} шт.'
        )

    if hasattr(request, 'session'):
        request.session.save()

    cart = CartService.get_cart(request)
    total_amount = float(cart.total_amount) if cart else 0.0
    items_count = CartService.get_items_count(request)
    if items_count == 0:
        effective_session = _resolve_active_session(request, session)
        reset_upsell_cycle_for_session(effective_session)
        if session is not None:
            session.upsell_offered_in_order_cycle = False

    return {
        'success': True,
        'action': 'update_cart_quantity',
        'cart_item_id': target_item_id,
        'dish_id': dish_id_val,
        'dish_title': dish_title,
        'quantity': actual_quantity,
        'total_amount': total_amount,
        'cart_items_count': items_count,
        'message': action_desc,
    }


def _handle_remove_from_cart(
    arguments: dict[str, Any],
    request: HttpRequest | None,
    session: ChatSession | None = None,
) -> dict[str, Any]:
    if request is None:
        return {
            'success': False,
            'error': 'Неможливо оновити кошик: сесія не знайдена.',
        }

    cart = CartService.get_cart(request)
    if not cart or cart.items.count() == 0:
        return {
            'success': False,
            'error': 'Кошик порожній.',
            'message': 'Кошик порожній.',
        }

    target_item, resolve_error = _resolve_cart_item(cart, arguments)
    if resolve_error is not None or target_item is None:
        return resolve_error or {
            'success': False,
            'error': 'Позицію не знайдено у вашому кошику.',
            'message': 'Позицію не знайдено у вашому кошику.',
        }

    dish_title = target_item.dish.title
    dish_id_val = target_item.dish_id
    target_item_id = target_item.id
    CartService.remove_item(request, target_item_id)
    if hasattr(request, 'session'):
        request.session.save()

    cart = CartService.get_cart(request)
    total_amount = float(cart.total_amount) if cart else 0.0
    items_count = CartService.get_items_count(request)
    if items_count == 0:
        effective_session = _resolve_active_session(request, session)
        reset_upsell_cycle_for_session(effective_session)
        if session is not None:
            session.upsell_offered_in_order_cycle = False

    return {
        'success': True,
        'action': 'remove_from_cart',
        'cart_item_id': target_item_id,
        'dish_id': dish_id_val,
        'dish_title': dish_title,
        'total_amount': total_amount,
        'cart_items_count': items_count,
        'message': f'Позицію «{dish_title}» успішно видалено з кошика.',
    }


def _normalize_payment_method(raw: Any) -> str:
    if raw is None or isinstance(raw, bool):
        return ''
    text = str(raw).strip()
    if not text:
        return ''
    upper = text.upper()
    if upper in PaymentMethod.values:
        return upper
    lower = text.casefold()
    if any(tok in lower for tok in ('stripe', 'онлайн', 'online', 'apple pay', 'google pay', 'сайт')):
        return PaymentMethod.ONLINE
    if any(tok in lower for tok in ('готівк', 'налич', 'cash')):
        return PaymentMethod.CASH
    if any(tok in lower for tok in ('термінал', 'терминал', 'курʼєр', "кур'єр", 'курьер', 'card')):
        return PaymentMethod.CARD
    return ''


def _extract_validation_error_message(exc: ValidationError) -> str:
    if hasattr(exc, 'message_dict') and isinstance(exc.message_dict, dict):
        parts: list[str] = []
        for msgs in exc.message_dict.values():
            if isinstance(msgs, (list, tuple)):
                parts.extend(str(m) for m in msgs if m)
            elif msgs:
                parts.append(str(msgs))
        if parts:
            return ' '.join(parts)
    if getattr(exc, 'messages', None):
        return ' '.join(str(m) for m in exc.messages if m)
    return str(exc)


def _prefill_checkout_profile(
    request: HttpRequest,
    session: ChatSession | None,
    arguments: dict[str, Any],
) -> dict[str, str]:
    memory = get_customer_memory(session=session, request=request)
    user = getattr(request, 'user', None)
    is_auth = bool(user is not None and getattr(user, 'is_authenticated', False))

    user_name = ''
    user_phone = ''
    user_email = ''
    user_address = ''
    if is_auth and user is not None:
        first_name = str(getattr(user, 'first_name', '') or '').strip()
        last_name = str(getattr(user, 'last_name', '') or '').strip()
        user_name = f'{first_name} {last_name}'.strip()
        user_phone = str(getattr(user, 'phone', '') or '').strip()
        user_email = str(getattr(user, 'email', '') or '').strip()
        addresses_mgr = getattr(user, 'addresses', None)
        if addresses_mgr is not None:
            saved_addrs = list(addresses_mgr.all())
            default_addr = next((a for a in saved_addrs if getattr(a, 'is_default', False)), None)
            picked_addr = default_addr or (saved_addrs[0] if saved_addrs else None)
            if picked_addr is not None and hasattr(picked_addr, 'format_full_address'):
                user_address = str(picked_addr.format_full_address() or '').strip()

    mem_name = str(getattr(memory, 'preferred_name', '') or '').strip() if memory else ''
    mem_phone = str(getattr(memory, 'preferred_phone', '') or '').strip() if memory else ''
    mem_email = str(getattr(memory, 'preferred_email', '') or '').strip() if memory else ''
    mem_address = str(getattr(memory, 'preferred_address', '') or '').strip() if memory else ''

    arg_name = str(arguments.get('customer_name') or '').strip()
    arg_phone = str(arguments.get('customer_phone') or '').strip()
    arg_email = str(arguments.get('customer_email') or '').strip()
    arg_address = str(arguments.get('delivery_address') or '').strip()
    arg_method = _normalize_payment_method(arguments.get('payment_method'))

    return {
        'customer_name': arg_name or user_name or mem_name,
        'customer_phone': arg_phone or user_phone or mem_phone,
        'customer_email': arg_email or user_email or mem_email,
        'delivery_address': arg_address or user_address or mem_address,
        'payment_method': arg_method,
    }


def _handle_prepare_or_create_chat_order(
    arguments: dict[str, Any],
    request: HttpRequest | None,
    session: ChatSession | None = None,
) -> dict[str, Any]:
    if request is None:
        return {
            'status': 'error',
            'error': 'Неможливо оформити замовлення: сесія не знайдена.',
        }

    effective_session = _resolve_active_session(request, session)
    if effective_session is None:
        effective_session = ChatSessionService.get_or_create_active_session(request)

    resolved = _prefill_checkout_profile(request, effective_session, arguments)
    prefilled = {k: v for k, v in resolved.items() if v}

    missing: list[str] = []
    for required_field in (
        'customer_name',
        'customer_phone',
        'delivery_address',
        'payment_method',
    ):
        if not resolved.get(required_field):
            missing.append(required_field)

    if missing and not resolved.get('customer_email'):
        missing.append('customer_email')

    if missing:
        cart = CartService.get_cart(request)
        has_cart_items = bool(
            cart is not None
            and any(
                item.is_available
                for item in cart.items.select_related('dish', 'dish__category').all()
            )
        )
        if not has_cart_items:
            return {
                'status': 'error',
                'error': 'Кошик порожній. Спочатку додайте страви для оформлення замовлення.',
            }
        return {
            'status': 'missing_fields',
            'missing': missing,
            'prefilled': prefilled,
            'message': 'Для оформлення замовлення уточніть, будь ласка, відсутні реквізити.',
        }

    notes = str(arguments.get('notes') or '').strip()
    try:
        result = OrderService.create_order_from_chat(
            request=request,
            session=effective_session,
            customer_name=resolved['customer_name'],
            customer_phone=resolved['customer_phone'],
            delivery_address=resolved['delivery_address'],
            payment_method=resolved['payment_method'],
            customer_email=resolved['customer_email'],
            notes=notes,
        )
    except ValidationError as exc:
        return {
            'status': 'error',
            'error': _extract_validation_error_message(exc),
        }
    except (
        CartEmptyError,
        CartForbiddenError,
        DishUnavailableError,
        InvalidOptionError,
        OrderMinimumAmountError,
        StripeCheckoutError,
    ) as exc:
        return {
            'status': 'error',
            'error': str(exc),
        }

    if hasattr(request, 'session') and hasattr(request.session, 'save'):
        request.session.save()

    order = result.order
    promo_title = (
        str(order.applied_promotion.title)
        if order.applied_promotion_id and order.applied_promotion is not None
        else ''
    )
    payload: dict[str, Any] = {
        'status': 'created',
        'order_number': order.order_number,
        'payment_method': order.payment_method,
        'subtotal_amount': f'{order.subtotal_amount:.2f}',
        'discount_amount': f'{order.discount_amount:.2f}',
        'applied_promotion_title': promo_title,
        'delivery_fee_amount': f'{order.delivery_fee_amount:.2f}',
        'total_amount': f'{order.total_amount:.2f}',
        'tracking_url': result.tracking_url,
        'cart_items_count': 0,
        'action': 'create_order',
    }
    if result.payment_url:
        payload['payment_url'] = result.payment_url
        payload['payment_card'] = {
            'kind': 'payment_card',
            'order_number': order.order_number,
            'payment_method': order.payment_method,
            'total_amount': f'{order.total_amount:.2f}',
            'currency': 'грн',
            'payment_url': result.payment_url,
            'tracking_url': result.tracking_url,
            'subtitle': 'Картка, Apple Pay, Google Pay',
        }
    if result.receipt_url:
        payload['receipt_url'] = result.receipt_url

    has_order_email = bool(
        (order.customer_email or '').strip()
        or (order.user_id and order.user and (order.user.email or '').strip())
    )
    if order.is_online_payment and result.payment_url:
        payload['message'] = (
            f'Замовлення #{order.order_number} на суму {order.total_amount:.2f} грн '
            'створено. Натисніть кнопку «Оплатити» нижче для завершення оплати.'
        )
    elif order.is_online_payment and order.payment_status == PaymentStatus.PAID:
        payload['message'] = (
            f'Замовлення #{order.order_number} на суму {order.total_amount:.2f} грн '
            'вже оплачено та передано на кухню.'
        )
    elif order.is_online_payment:
        payload['message'] = (
            f'Замовлення #{order.order_number} на суму {order.total_amount:.2f} грн '
            'створено.'
        )
    elif has_order_email:
        payload['message'] = (
            f'Замовлення #{order.order_number} на суму {order.total_amount:.2f} грн '
            'передано на кухню, а товарний PDF-чек надіслано на вашу пошту.'
        )
    else:
        payload['message'] = (
            f'Замовлення #{order.order_number} на суму {order.total_amount:.2f} грн '
            'передано на кухню. Товарний PDF-чек доступний за посиланням замовлення.'
        )
    return payload


def _handle_view_cart(request: HttpRequest | None) -> dict[str, Any]:
    if request is None:
        return {'error': 'Неможливо отримати кошик: сесія не знайдена.'}

    cart = CartService.get_cart(request)
    pricing = OrderService.calculate_cart_pricing(cart)
    if not cart or cart.items.count() == 0:
        return {
            'items': [],
            'subtotal_amount': 0.0,
            'discount_amount': 0.0,
            'applied_promotion_title': '',
            'delivery_fee_amount': 0.0,
            'total_amount': 0.0,
            'estimated_order_total': 0.0,
            'free_delivery_remaining': float(pricing.free_delivery_remaining),
            'meets_min_amount': False,
            'cart_items_count': 0,
            'message': 'Ваш кошик наразі порожній.',
        }

    items_list = [
        {
            'item_id': item.id,
            'cart_item_id': item.id,
            'dish_id': item.dish_id,
            'title': item.dish.title if item.dish else 'Страва',
            'quantity': item.quantity,
            'unit_price': float(item.unit_price),
            'total_price': float(item.total_price),
            'selected_options': item.selected_options or [],
            'is_available': item.is_available,
        }
        for item in cart.items.select_related('dish').all()
    ]
    items_after_discount = max(
        Decimal('0.00'),
        pricing.subtotal_amount - pricing.discount_amount,
    )
    return {
        'items': items_list,
        'subtotal_amount': float(pricing.subtotal_amount),
        'discount_amount': float(pricing.discount_amount),
        'applied_promotion_title': pricing.applied_promotion_title,
        'delivery_fee_amount': float(pricing.delivery_fee_amount),
        'total_amount': float(items_after_discount),
        'estimated_order_total': float(pricing.total_amount),
        'free_delivery_remaining': float(pricing.free_delivery_remaining),
        'meets_min_amount': pricing.meets_min_amount,
        'cart_items_count': CartService.get_items_count(request),
    }


def execute_agent_tool(
    tool_name: str,
    arguments: dict[str, Any],
    request: HttpRequest | None = None,
    session: ChatSession | None = None,
) -> dict[str, Any]:
    if not isinstance(arguments, dict):
        return {'error': 'Некоректні аргументи інструменту.'}

    if tool_name == 'check_order_status':
        return _handle_check_order_status(arguments, request)
    if tool_name == 'search_dishes':
        return _handle_search_dishes(arguments)
    if tool_name == 'recognize_dish_from_attachment':
        return _handle_recognize_dish_from_attachment(arguments, request, session)
    if tool_name == 'get_active_promotions':
        return _handle_get_active_promotions(arguments, request)
    if tool_name == 'get_faq_answer':
        return _handle_get_faq_answer(arguments)
    if tool_name == 'submit_complaint_or_escalate':
        return _handle_submit_complaint_or_escalate(
            arguments,
            request,
            session,
            legacy_alias=False,
        )
    if tool_name == 'escalate_to_operator':
        return _handle_escalate_to_operator(arguments, request, session)
    if tool_name == 'add_to_cart':
        return _handle_add_to_cart(arguments, request, session)
    if tool_name == 'update_cart_quantity':
        return _handle_update_cart_quantity(arguments, request, session)
    if tool_name == 'remove_from_cart':
        return _handle_remove_from_cart(arguments, request, session)
    if tool_name == 'view_cart':
        return _handle_view_cart(request)
    if tool_name == 'prepare_or_create_chat_order':
        return _handle_prepare_or_create_chat_order(arguments, request, session)
    return {'error': f'Невідомий інструмент: {tool_name}'}
