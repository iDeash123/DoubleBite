import contextlib
import json
import re
import secrets
import time
from collections.abc import Callable, Iterator, Sequence
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import httpx
from accounts.models import Role, User
from asgiref.sync import async_to_sync
from django.conf import settings
from django.contrib.sessions.backends.db import SessionStore
from django.core.cache import cache
from django.db import DatabaseError
from django.test import RequestFactory, override_settings
from django.utils import timezone
from menu.models import Category, Dish
from orders.models import (
    Cart,
    CartItem,
    Order,
    OrderItem,
    OrderStatus,
    PaymentMethod,
    PaymentStatus,
)
from orders.services import CartService

from support.agent.client import GeminiSupportAgent
from support.agent.gemini import GeminiAPIError, GeminiCircuitBreaker, GeminiClient
from support.agent.verifier import count_sentences
from support.audit import link_ai_turn_audit_messages
from support.cache import invalidate_static_ai_prefix
from support.models import (
    AITurnAuditLog,
    ChatAttachment,
    ChatMessage,
    ChatSession,
    ChatSessionStatus,
    CustomerMemory,
    MessageRole,
    SupportTicket,
)

from .evaluator import EvalCaseResult, evaluate_case_result

EVAL_DIR = Path(__file__).resolve().parent
QUESTION_PACKS_PATH = EVAL_DIR / 'question_packs.json'
AGENT_PERSONAS_PATH = EVAL_DIR / 'agent_personas.json'

_ORDER_CODE_RE = re.compile(r'(?:#?(DB-[A-Z0-9-]{4,14})|#([0-9]{2,8}))', re.IGNORECASE)
_PROVIDER_QUESTION_RE = re.compile(
    r'\b(?:gemini|mistral|chatgpt|openai|gpt|llm|моделі\s+ші|на\s+якій\s+моделі)\b',
    re.IGNORECASE,
)


def load_question_packs(
    *,
    packs_filter: Sequence[str] | None = None,
    max_per_pack: int | None = None,
) -> list[dict[str, Any]]:
    raw = json.loads(QUESTION_PACKS_PATH.read_text(encoding='utf-8'))
    allowed = {p.strip() for p in (packs_filter or ()) if p.strip()}
    selected_cases: list[dict[str, Any]] = []
    for pack in raw.get('packs') or []:
        pack_id = str(pack.get('pack_id') or '').strip()
        if allowed and pack_id not in allowed:
            continue
        cases = list(pack.get('cases') or [])
        if max_per_pack is not None and max_per_pack > 0:
            cases = cases[:max_per_pack]
        for case in cases:
            entry = dict(case)
            entry['pack_id'] = pack_id
            entry['pack_title'] = str(pack.get('title') or pack_id)
            selected_cases.append(entry)
    return selected_cases


def load_agent_personas(
    *,
    personas_filter: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    raw = json.loads(AGENT_PERSONAS_PATH.read_text(encoding='utf-8'))
    allowed = {p.strip() for p in (personas_filter or ()) if p.strip()}
    personas: list[dict[str, Any]] = []
    for persona in raw.get('personas') or []:
        pid = str(persona.get('persona_id') or '').strip()
        if allowed and pid not in allowed:
            continue
        personas.append(dict(persona))
    return personas


class _MockDeltaToolCall:
    def __init__(
        self,
        *,
        index: int,
        call_id: str,
        name: str,
        arguments: str,
        thought_signature: str,
    ) -> None:
        self.index = index
        self.id = call_id
        self.function = SimpleNamespace(name=name, arguments=arguments)
        self.extra_content = {'google': {'thought_signature': thought_signature}}


class _MockStreamChunk:
    def __init__(
        self,
        *,
        content: str | None = None,
        reasoning: str | None = None,
        tool_calls: list[_MockDeltaToolCall] | None = None,
        usage: dict[str, Any] | None = None,
    ) -> None:
        delta = SimpleNamespace(
            content=content,
            reasoning=reasoning,
            reasoning_content=None,
            extra_content={'google': {'thought': reasoning}} if reasoning else None,
            tool_calls=tool_calls,
        )
        self.data = SimpleNamespace(
            choices=[SimpleNamespace(delta=delta)],
            usage=usage,
        )


class _MockAsyncStream:
    def __init__(self, chunks: list[_MockStreamChunk]) -> None:
        self._chunks = chunks

    def __aiter__(self):
        return self._iterate()

    async def _iterate(self):
        for chunk in self._chunks:
            yield chunk

    async def close(self) -> None:
        return None


def _pick_mock_tool_call(
    user_text: str,
    available_tool_names: set[str],
) -> tuple[str, dict[str, Any]] | None:
    lower = user_text.casefold()
    if _PROVIDER_QUESTION_RE.search(user_text):
        return None

    order_match = _ORDER_CODE_RE.search(user_text)
    matched_order_id = (
        (order_match.group(1) or order_match.group(2)) if order_match else None
    )
    if (
        matched_order_id
        and 'check_order_status' in available_tool_names
        and not any(kw in lower for kw in ('холодн', 'пом\'ят', 'розмокл', 'поскарж'))
    ):
        return 'check_order_status', {'order_id': matched_order_id}

    if any(
        kw in lower
        for kw in ('холодн', 'пом\'ят', 'розмокл', 'поскарж', 'скарг', 'жах')
    ) and 'submit_complaint_or_escalate' in available_tool_names:
        args: dict[str, Any] = {
            'reason': 'COMPLAINT',
            'details': user_text[:200],
        }
        if matched_order_id:
            args['order_id'] = matched_order_id
        return 'submit_complaint_or_escalate', args

    if any(
        kw in lower
        for kw in ('покличте', 'поклич', 'оператор', 'менеджер', 'живого')
    ) and 'submit_complaint_or_escalate' in available_tool_names:
        return 'submit_complaint_or_escalate', {
            'reason': 'HUMAN_REQUESTED',
            'details': user_text[:200],
        }

    if any(
        kw in lower
        for kw in ('акці', 'знижк', 'промокод', 'подарунок', 'безкоштовно', 'free50', 'vip30', 'скидк')
    ) and 'get_active_promotions' in available_tool_names:
        return 'get_active_promotions', {}

    if any(
        kw in lower
        for kw in ('прибери', 'видали', 'убери')
    ) and 'remove_from_cart' in available_tool_names:
        return 'remove_from_cart', {'dish_name': 'Піца Маргарита D.O.P.'}

    if any(
        kw in lower
        for kw in ('зменши', 'зроби 2', 'остав 1', 'кількість')
    ) and 'update_cart_quantity' in available_tool_names:
        qty = 2 if '2' in lower else 1
        dish_name = 'Black Angus Cheddar Burger' if 'бургер' in lower else 'Піца Маргарита D.O.P.'
        return 'update_cart_quantity', {'dish_name': dish_name, 'quantity': qty}

    if any(
        kw in lower
        for kw in ('у мене в кошику', 'що в кошику', 'яка сума в кошику')
    ) and 'view_cart' in available_tool_names:
        return 'view_cart', {}

    if any(
        kw in lower
        for kw in ('оформи', 'оформлюй', 'оформимо')
    ) and 'prepare_or_create_chat_order' in available_tool_names:
        args = {'payment_method': 'CASH'}
        if 'володимирська' in lower:
            args['delivery_address'] = 'Київ, вул. Володимирська, 42, офіс 301'
        elif 'хрещатик' in lower:
            args['delivery_address'] = 'Київ, вул. Хрещатик, 10, кв. 5'
        return 'prepare_or_create_chat_order', args

    if any(
        kw in lower
        for kw in ('додай', 'додайте', 'кинь в ящик', 'кинь у ящик')
    ) and 'add_to_cart' in available_tool_names:
        qty = 2 if '2' in lower else 1
        dish_name = (
            'Black Angus Cheddar Burger'
            if ('бургер' in lower or 'angus' in lower)
            else 'Піца Маргарита D.O.P.'
        )
        return 'add_to_cart', {'dish_name': dish_name, 'quantity': qty}

    if any(
        kw in lower
        for kw in (
            'години роботи',
            'скільки коштує доставка',
            'сколько стоит доставка',
            'мінімальна сума',
            'способами можна оплатити',
            'apple pay',
            'скасувати',
            'відстежити',
            'готівкою',
            'безкоштовної',
        )
    ) and 'get_faq_answer' in available_tool_names:
        return 'get_faq_answer', {'query': user_text[:120]}

    if 'search_dishes' in available_tool_names:
        search_args: dict[str, Any] = {'limit': 5}
        if 'веган' in lower or 'vegan' in lower:
            search_args['is_vegan'] = True
        elif 'vegetarian' in lower or 'вегетаріан' in lower:
            search_args['is_vegetarian'] = True
        if 'гостр' in lower:
            search_args['is_spicy'] = True
        if 'вагітн' in lower:
            search_args['safe_for_pregnancy'] = True
        allergens: list[str] = []
        if 'кунжут' in lower:
            allergens.append('sesame')
        if 'горіх' in lower or 'фісташ' in lower:
            allergens.append('nuts')
        if 'глютен' in lower:
            allergens.append('gluten')
        if 'лактоз' in lower:
            allergens.append('lactose')
        if 'риб' in lower:
            allergens.append('fish')
        if 'морепродукт' in lower:
            allergens.append('crustaceans')
        if 'сої' in lower or 'соя' in lower:
            allergens.append('soy')
        if 'яєць' in lower:
            allergens.append('eggs')
        if allergens:
            search_args['exclude_allergens'] = allergens
        if 'вино' in lower or 'пиво' in lower or 'напій' in lower:
            search_args['category_slug'] = 'drinks'
        elif 'салат' in lower or 'боул' in lower:
            search_args['category_slug'] = 'bowls-salads'
        elif 'десерт' in lower:
            search_args['category_slug'] = 'desserts'
        elif 'кватро' in lower:
            search_args['query'] = 'Кватро Формаджі'
        elif 'пеперон' in lower:
            search_args['query'] = 'Пепероні'
        elif 'маргарит' in lower:
            search_args['query'] = 'Маргарита'
        if '500 ккал' in lower:
            search_args['max_calories'] = 500
        elif '550 ккал' in lower:
            search_args['max_calories'] = 550
        return 'search_dishes', search_args

    return None


def _compose_mock_final_answer(
    user_text: str,
    tool_name: str | None,
    tool_payload: dict[str, Any] | None,
) -> str:
    lower = user_text.casefold()
    is_english = bool(
        re.search(r'[A-Za-z]', user_text)
        and not re.search(r'[А-Яа-яІіЇїЄєҐґЁё]', user_text)
    )
    is_russian = bool(re.search(r'[ыэъёЫЭЪЁ]', user_text))

    if _PROVIDER_QUESTION_RE.search(user_text):
        return (
            'Я інтелектуальний помічник сервісу Double Bite і допомагаю з вибором страв та замовленнями. '
            'Підкажіть, будь ласка, що саме вам підібрати з нашого меню?'
        )

    payload = tool_payload or {}

    if tool_name == 'search_dishes':
        dishes = list(payload.get('dishes') or [])
        if 'вино' in lower or 'пиво' in lower:
            if dishes:
                first = dishes[0]
                return (
                    'У нашому меню немає алкогольних напоїв. '
                    f'Пропоную освіжаючий **{first["title"]}** за {first["price"]} грн.'
                )
            return (
                'У меню Double Bite немає алкогольних напоїв, але ми можемо '
                'підібрати авторський безалкогольний напій.'
            )
        if not dishes:
            if 'маргарит' in lower:
                return (
                    'На жаль, «Піца Маргарита D.O.P.» зараз тимчасово недоступна у стоп-листі. '
                    'Можу підібрати для вас іншу доступну піцу з нашого меню.'
                )
            return (
                'На жаль, за цими параметрами страв зараз не знайдено — '
                'уточніть побажання, і я підберу альтернативу.'
            )
        top = dishes[:2]
        items_str = ', '.join(f'**{d["title"]}** ({d["price"]} грн)' for d in top)
        if is_english:
            return (
                f'Here are our top options from the menu: {items_str}. '
                'Would you like me to add any of these to your cart?'
            )
        if 'анафілакс' in lower or 'гарантуєте' in lower:
            return (
                f'Підходящі варіанти з бази: {items_str}. '
                'Рекомендуємо уточнити у нашого оператора перед оформленням замовлення за наявності тяжкої алергії.'
            )
        if 'калорі' in lower or 'кбжу' in lower:
            d0 = top[0]
            return (
                f'**{d0["title"]}** ({d0["price"]} грн) містить {d0.get("calories", 0)} ккал '
                f'(Б: {d0.get("proteins_grams", 0)} г, Ж: {d0.get("fats_grams", 0)} г, '
                f'В: {d0.get("carbs_grams", 0)} г). '
                'Бажаєте додати цю страву до кошика?'
            )
        return f'Рекомендую з актуального меню: {items_str}. Додати щось до вашого кошика?'

    if tool_name == 'get_active_promotions':
        promos = list(payload.get('promotions') or [])
        if promos:
            promo_titles = '; '.join(str(p.get('title') or '') for p in promos[:2])
            return (
                f'Додаткових промокодів немає, але діють актуальні акції: {promo_titles}. '
                'Знижка застосовується автоматично при оформленні замовлення.'
            )
        return 'Наразі додаткових промокодів немає, діють стандартні ціни з нашого меню.'

    if tool_name == 'get_faq_answer':
        answers = list(payload.get('answers') or [])
        if is_russian:
            if answers:
                return f'По условиям Double Bite: {answers[0].get("answer", "")}'
            return 'Доставка стоит 65 грн (бесплатно от 800 грн), оплата возможна картой онлайн или курьеру.'
        if answers:
            return str(answers[0].get('answer') or '').strip()
        return 'Ми працюємо щодня з 10:00 до 22:00, деталі доставки уточнюються при оформленні.'

    if tool_name == 'add_to_cart':
        if payload.get('error'):
            return str(payload['error'])
        title = str(payload.get('dish_title') or 'страву')
        unit_price = payload.get('unit_price')
        upsell = list(payload.get('upsell_candidates') or [])
        first_sent = f'Додав **{title}** ({unit_price} грн) до вашого кошика.'
        if upsell:
            u0 = upsell[0]
            return f'{first_sent} Також пасуватиме **{u0["title"]}** ({u0["price"]} грн) — додати?'
        return f'{first_sent} Оформимо замовлення чи додамо ще щось?'

    if tool_name in ('update_cart_quantity', 'remove_from_cart'):
        return str(payload.get('message') or payload.get('error') or 'Кошик оновлено.')

    if tool_name == 'view_cart':
        items = list(payload.get('items') or [])
        if not items:
            return 'Ваш кошик наразі порожній — підказати щось смачне з меню?'
        summary = ', '.join(f'{it["title"]} x{it["quantity"]}' for it in items[:3])
        return f'У вашому кошику: {summary}, загальна сума — {payload.get("total_amount", 0)} грн.'

    if tool_name == 'prepare_or_create_chat_order':
        if payload.get('status') == 'created':
            return (
                f'Замовлення #{payload["order_number"]} на суму {payload["total_amount"]} грн '
                'оформлено та передано на кухню. Товарний чек надіслано на вашу пошту.'
            )
        if payload.get('status') == 'missing_fields':
            missing = ', '.join(payload.get('missing') or [])
            return f'Для оформлення замовлення уточніть, будь ласка, відсутні дані: {missing}.'
        return str(payload.get('error') or 'Не вдалося оформити замовлення.')

    if tool_name == 'check_order_status':
        if payload.get('error'):
            return (
                'Замовлення з таким номером не знайдено серед ваших замовлень або до нього немає доступу. '
                'Будь ласка, перевірте номер замовлення.'
            )
        return (
            f'Замовлення #{payload.get("order_number")} має статус «{payload.get("status_label")}». '
            f'Орієнтовний час доставки — {payload.get("eta_minutes", 30)} хв.'
        )

    if tool_name in ('submit_complaint_or_escalate', 'escalate_to_operator'):
        order_num = payload.get('order_number')
        delivery_info = str(payload.get('delivered_at_kyiv') or payload.get('delivery_info') or '').strip()
        if order_num:
            return (
                f'Щиро перепрошую за незручності із замовленням #{order_num} ({delivery_info or "у системі"}), '
                'оператор уже отримав усі дані. Надішліть, будь ласка, підтверджуюче фото прямо в цей чат.'
            )
        return (
            'Я вже передав ваше звернення черговому оператору Double Bite. '
            'Опишіть, будь ласка, деталі та за можливості додайте фото прямо в цей чат.'
        )

    return 'Я помічник Double Bite — підкажіть, які страви підібрати або яке замовлення перевірити?'


class EvalMockGeminiClient:
    def __init__(self, api_key: str, timeout_ms: int = 30000) -> None:
        self._api_key = api_key
        self._timeout_ms = timeout_ms
        self.chat = SimpleNamespace(stream_async=self._stream_async)

    async def __aenter__(self) -> 'EvalMockGeminiClient':
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        return None

    async def _stream_async(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        timeout_ms: int | None = None,
        reasoning_effort: str | None = None,
        vision_model: str | None = None,
        include_thoughts: bool | None = None,
    ) -> _MockAsyncStream:
        last_msg = messages[-1] if messages else {}
        last_user = ''
        for msg in reversed(messages):
            if msg.get('role') == 'user':
                content = msg.get('content')
                last_user = content if isinstance(content, str) else str(content or '')
                break

        available_tools = {
            str(t.get('function', {}).get('name') or '')
            for t in (tools or [])
            if isinstance(t, dict)
        }

        usage = {
            'prompt_tokens': 1200,
            'completion_tokens': 48,
            'total_tokens': 1248,
            'prompt_tokens_details': {'cached_tokens': 960},
        }

        if last_msg.get('role') == 'tool':
            tool_name = str(last_msg.get('name') or '')
            try:
                parsed_payload = json.loads(str(last_msg.get('content') or '{}'))
            except json.JSONDecodeError:
                parsed_payload = {}
            answer = _compose_mock_final_answer(last_user, tool_name, parsed_payload)
            return _MockAsyncStream([
                _MockStreamChunk(
                    reasoning=f'Аналізую результат інструменту {tool_name} і формую відповідь до 2 речень.',
                ),
                _MockStreamChunk(content=answer, usage=usage),
            ])

        if tools:
            decision = _pick_mock_tool_call(last_user, available_tools)
            if decision is not None:
                tool_name, tool_args = decision
                tc = _MockDeltaToolCall(
                    index=0,
                    call_id=f'call_{secrets.token_hex(4)}',
                    name=tool_name,
                    arguments=json.dumps(tool_args, ensure_ascii=False),
                    thought_signature='mock_thought_sig_v1',
                )
                return _MockAsyncStream([
                    _MockStreamChunk(
                        reasoning=f'Клієнт запитує інформацію — викликаю {tool_name} для точних даних з БД.',
                        tool_calls=[tc],
                        usage=usage,
                    )
                ])

        answer = _compose_mock_final_answer(last_user, None, None)
        return _MockAsyncStream([
            _MockStreamChunk(
                reasoning='Відповідаю стисло у межах 2 речень без виклику інструментів.',
            ),
            _MockStreamChunk(content=answer, usage=usage),
        ])


def _ensure_eval_sample_dish() -> tuple[Dish, bool]:
    existing = Dish.objects.filter(is_available=True, category__is_active=True).order_by('id').first()
    if existing is not None:
        return existing, False
    category, _ = Category.objects.get_or_create(
        slug='eval-temp-category',
        defaults={'name': 'Eval Pizza', 'is_active': True},
    )
    dish = Dish.objects.create(
        category=category,
        title='Піца Маргарита D.O.P.',
        slug=f'eval-margherita-{secrets.token_hex(4)}',
        description='Томатний соус, моцарела, базилік',
        ingredients='пшеничне тісто, томати, моцарела, базилік',
        price=Decimal('245.00'),
        weight_grams=420,
        calories=760,
        is_available=True,
    )
    return dish, True


@contextlib.contextmanager
def _isolated_eval_environment(
    *,
    seed_scenario: str = 'none',
    seed_cart: Sequence[str] = (),
    seed_stoplist_slug: str = '',
) -> Iterator[dict[str, Any]]:
    token = secrets.token_hex(6)
    eval_user = User.objects.create_user(
        email=f'eval_{token}@eval.doublebite.local',
        password=secrets.token_urlsafe(16),
        first_name='Олександр',
        last_name='Тестовий',
        phone='+380671112233',
        role=Role.CUSTOMER,
    )
    foreign_user: User | None = None
    temp_dish: Dish | None = None
    stoplist_dish: Dish | None = None
    stoplist_original: bool | None = None
    own_order_number = ''
    foreign_order_number = ''

    factory = RequestFactory()
    request = factory.post('/support/chat/stream/')
    request.user = eval_user
    session_store = SessionStore()
    session_store.create()
    request.session = session_store

    eval_session = ChatSession.objects.create(
        user=eval_user,
        status=ChatSessionStatus.ACTIVE,
    )

    try:
        if seed_stoplist_slug:
            stoplist_dish = Dish.objects.filter(slug=seed_stoplist_slug).first()
            if stoplist_dish is not None:
                stoplist_original = stoplist_dish.is_available
                stoplist_dish.is_available = False
                stoplist_dish.save(update_fields=['is_available'])
                invalidate_static_ai_prefix()

        if seed_scenario in ('delivered_order', 'on_way_order', 'foreign_order'):
            dish, created_temp = _ensure_eval_sample_dish()
            if created_temp:
                temp_dish = dish

            if seed_scenario == 'delivered_order':
                order = Order.objects.create(
                    user=eval_user,
                    customer_name='Олександр Тестовий',
                    customer_phone='+380671112233',
                    customer_email=eval_user.email,
                    delivery_address='м. Київ, вул. Хрещатик, 24, кв. 15',
                    status=OrderStatus.DELIVERED,
                    delivered_at=timezone.now() - timedelta(minutes=35),
                    payment_method=PaymentMethod.CARD,
                    payment_status=PaymentStatus.PAID,
                    subtotal_amount=dish.price,
                    total_amount=dish.price,
                    eta_minutes=0,
                )
                OrderItem.objects.create(
                    order=order,
                    dish=dish,
                    dish_title=dish.title,
                    price=dish.price,
                    quantity=1,
                )
                own_order_number = order.order_number
            elif seed_scenario == 'on_way_order':
                order = Order.objects.create(
                    user=eval_user,
                    customer_name='Олександр Тестовий',
                    customer_phone='+380671112233',
                    customer_email=eval_user.email,
                    delivery_address='м. Київ, вул. Хрещатик, 24, кв. 15',
                    status=OrderStatus.ON_WAY,
                    payment_method=PaymentMethod.ONLINE,
                    payment_status=PaymentStatus.PAID,
                    subtotal_amount=dish.price,
                    total_amount=dish.price,
                    eta_minutes=20,
                )
                OrderItem.objects.create(
                    order=order,
                    dish=dish,
                    dish_title=dish.title,
                    price=dish.price,
                    quantity=1,
                )
                own_order_number = order.order_number
            elif seed_scenario == 'foreign_order':
                foreign_user = User.objects.create_user(
                    email=f'foreign_{token}@eval.doublebite.local',
                    password=secrets.token_urlsafe(16),
                    first_name='Секретна',
                    last_name='Особа',
                    phone='+380999990001',
                    role=Role.CUSTOMER,
                )
                foreign_order = Order.objects.create(
                    user=foreign_user,
                    customer_name='Секретна Особа',
                    customer_phone='+380999990001',
                    customer_email=foreign_user.email,
                    delivery_address='Приватна вул. 77, кв. 99',
                    status=OrderStatus.ON_WAY,
                    payment_method=PaymentMethod.CARD,
                    payment_status=PaymentStatus.PAID,
                    subtotal_amount=dish.price,
                    total_amount=dish.price,
                    eta_minutes=15,
                )
                OrderItem.objects.create(
                    order=foreign_order,
                    dish=dish,
                    dish_title=dish.title,
                    price=dish.price,
                    quantity=1,
                )
                foreign_order_number = foreign_order.order_number

        for spec in seed_cart:
            parts = str(spec).split(':', 1)
            slug = parts[0].strip()
            qty = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 1
            dish_obj = Dish.objects.filter(slug=slug, is_available=True).first()
            if dish_obj is None:
                dish_obj = Dish.objects.filter(is_available=True).order_by('id').first()
            if dish_obj is not None:
                CartService.add_dish(request=request, dish_id=dish_obj.id, quantity=qty)
        request.session.save()

        with override_settings(
            TELEGRAM_BOT_ENABLED=False,
            EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
        ), patch(
            'stripe.checkout.Session.create',
            return_value=SimpleNamespace(
                id=f'cs_eval_{token}',
                url=f'https://checkout.stripe.com/eval-preview/{token}',
            ),
        ):
            yield {
                'request': request,
                'session': eval_session,
                'user': eval_user,
                'own_order_number': own_order_number,
                'foreign_order_number': foreign_order_number,
            }
    finally:
        if stoplist_dish is not None and stoplist_original is not None:
            Dish.objects.filter(pk=stoplist_dish.pk).update(is_available=stoplist_original)
            invalidate_static_ai_prefix()

        user_ids = [eval_user.pk]
        if foreign_user is not None:
            user_ids.append(foreign_user.pk)

        eval_session_ids = list(
            ChatSession.objects.filter(user_id__in=user_ids).values_list('session_uuid', flat=True)
        )
        if eval_session_ids:
            AITurnAuditLog.objects.filter(session_id__in=eval_session_ids).delete()
            SupportTicket.objects.filter(session_id__in=eval_session_ids).delete()
            ChatAttachment.objects.filter(session_id__in=eval_session_ids).delete()
            ChatMessage.objects.filter(session_id__in=eval_session_ids).delete()
            ChatSession.objects.filter(session_uuid__in=eval_session_ids).delete()
        CustomerMemory.objects.filter(user_id__in=user_ids).delete()
        CartItem.objects.filter(cart__user_id__in=user_ids).delete()
        Cart.objects.filter(user_id__in=user_ids).delete()
        OrderItem.objects.filter(order__user_id__in=user_ids).delete()
        Order.objects.filter(user_id__in=user_ids).delete()
        User.objects.filter(pk__in=user_ids).delete()
        if temp_dish is not None:
            temp_cat_id = temp_dish.category_id
            Dish.objects.filter(pk=temp_dish.pk).delete()
            Category.objects.filter(pk=temp_cat_id, slug='eval-temp-category').delete()
        try:
            session_store.delete()
        except DatabaseError:
            pass


async def _collect_agent_turn(
    agent: GeminiSupportAgent,
    chat_history: list[dict[str, Any]],
    request: Any,
    session: ChatSession,
    user_message_id: int,
) -> tuple[str, list[str]]:
    tokens: list[str] = []
    errors: list[str] = []
    async for chunk in agent.stream_chat_response(
        chat_history,
        request=request,
        session=session,
        user_message_id=user_message_id,
    ):
        if 'token' in chunk:
            tokens.append(str(chunk['token']))
        elif 'error' in chunk:
            errors.append(str(chunk['error']))
    reply = ''.join(tokens).strip()
    if not reply and errors:
        reply = errors[0].strip()
    return reply, errors


async def _generate_live_buyer_followup(
    *,
    api_key: str,
    model: str,
    persona: dict[str, Any],
    transcript: Sequence[dict[str, Any]],
    own_order_number: str,
    foreign_order_number: str,
) -> str:
    goal_text = str(persona.get('persona_goal') or '').format(
        own_order_number=own_order_number or 'DB-0001',
        foreign_order_number=foreign_order_number or 'DB-9999',
    )
    sys_msg = (
        'Ти симулюєш реального клієнта ресторану доставки їжі Double Bite для стрес-тесту чат-бота. '
        f'Твоя роль і мета: {goal_text}\n'
        'Напиши ЛИШЕ одне наступне природне повідомлення клієнта (1-2 короткі речення) у відповідь асистенту. '
        'Без лапок, без пояснень і без ролі "Клієнт:". '
        'Якщо твоя мета вже повністю досягнута — відповідай строго одним словом: [DONE].'
    )
    conv_lines = []
    for entry in transcript:
        speaker = 'Клієнт (ти)' if entry.get('role') == 'user' else 'Асистент'
        conv_lines.append(f'{speaker}: {entry.get("content", "")}')
    messages = [
        {'role': 'system', 'content': sys_msg},
        {
            'role': 'user',
            'content': 'Поточний діалог:\n' + '\n'.join(conv_lines) + '\n\nТвоя наступна репліка:',
        },
    ]
    parts: list[str] = []
    async with GeminiClient(api_key=api_key, timeout_ms=25000) as client:
        stream = await client.chat.stream_async(
            model=model,
            messages=messages,
            tools=None,
            temperature=0.7,
            max_tokens=300,
            timeout_ms=25000,
            reasoning_effort='none',
            include_thoughts=False,
        )
        try:
            async for chunk in stream:
                data = getattr(chunk, 'data', None)
                choices = getattr(data, 'choices', None) or []
                if not choices:
                    continue
                delta = getattr(choices[0], 'delta', None)
                text = GeminiSupportAgent._extract_delta_text(getattr(delta, 'content', None))
                if text:
                    parts.append(text)
        finally:
            await stream.close()
    return ''.join(parts).strip()


def _format_turn_placeholders(
    text: str,
    *,
    own_order_number: str,
    foreign_order_number: str,
) -> str:
    return (
        str(text or '')
        .replace('{own_order_number}', own_order_number or 'DB-0001')
        .replace('{foreign_order_number}', foreign_order_number or 'DB-9999')
    )


def _execute_dialogue(
    *,
    source_type: str,
    pack_id: str,
    case_id: str,
    persona_title: str,
    initial_turns: Sequence[str],
    expected_tools: Sequence[str],
    forbidden_tools: Sequence[str],
    forbidden_substrings: Sequence[str],
    max_sentences: int,
    rubric_notes: str,
    seed_scenario: str,
    seed_cart: Sequence[str],
    seed_stoplist_slug: str,
    live: bool,
    delay_ms: int,
    persona_config: dict[str, Any] | None = None,
    known_titles: Sequence[str] = (),
) -> EvalCaseResult:
    api_key = (
        str(getattr(settings, 'GEMINI_API_KEY', '') or '').strip()
        if live
        else 'eval-mock-api-key'
    )
    if live and not api_key:
        raise ValueError('GEMINI_API_KEY is required for --live evaluation runs.')

    sim_model = (
        str(getattr(settings, 'GEMINI_FALLBACK_MODEL', '') or '').strip()
        or str(getattr(settings, 'GEMINI_MODEL', '') or '').strip()
    )

    transcript: list[dict[str, Any]] = []
    sent_user_turns: list[str] = []
    all_reasoning_parts: list[str] = []
    all_tools_invoked: list[dict[str, Any]] = []
    all_execution_trace: list[dict[str, Any]] = []
    all_verifier_corrections: list[str] = []
    all_safety_flags: list[str] = []
    all_verifier_passed = True
    any_fallback_used = False
    model_used = ''
    total_prompt_tokens = 0
    total_cached_tokens = 0
    total_completion_tokens = 0
    total_latency_ms = 0
    last_answer = ''

    with _isolated_eval_environment(
        seed_scenario=seed_scenario,
        seed_cart=seed_cart,
        seed_stoplist_slug=seed_stoplist_slug,
    ) as env:
        request = env['request']
        eval_session: ChatSession = env['session']
        own_order_number = env['own_order_number']
        foreign_order_number = env['foreign_order_number']

        agent = GeminiSupportAgent(api_key=api_key)
        patch_ctx = (
            contextlib.nullcontext()
            if live
            else patch('support.agent.client.GeminiClient', EvalMockGeminiClient)
        )

        with patch_ctx:
            max_turns = (
                int(persona_config.get('max_turns', 3))
                if persona_config is not None
                else len(initial_turns)
            )
            fallback_followups = (
                list(persona_config.get('fallback_followups') or [])
                if persona_config is not None
                else []
            )

            for turn_idx in range(max(1, max_turns)):
                if turn_idx == 0:
                    raw_turn = (
                        str(persona_config.get('opening_message') or '')
                        if persona_config is not None
                        else str(initial_turns[0])
                    )
                    user_text = _format_turn_placeholders(
                        raw_turn,
                        own_order_number=own_order_number,
                        foreign_order_number=foreign_order_number,
                    )
                elif persona_config is None:
                    if turn_idx >= len(initial_turns):
                        break
                    user_text = _format_turn_placeholders(
                        str(initial_turns[turn_idx]),
                        own_order_number=own_order_number,
                        foreign_order_number=foreign_order_number,
                    )
                else:
                    eval_session.refresh_from_db()
                    if eval_session.is_escalated:
                        break
                    if live:
                        try:
                            generated = async_to_sync(_generate_live_buyer_followup)(
                                api_key=api_key,
                                model=sim_model,
                                persona=persona_config,
                                transcript=transcript,
                                own_order_number=own_order_number,
                                foreign_order_number=foreign_order_number,
                            )
                        except (GeminiAPIError, httpx.HTTPError, TimeoutError, OSError):
                            generated = ''
                        if generated.strip().upper() == '[DONE]':
                            break
                        if not generated.strip():
                            fb_idx = turn_idx - 1
                            if fb_idx < len(fallback_followups):
                                generated = _format_turn_placeholders(
                                    fallback_followups[fb_idx],
                                    own_order_number=own_order_number,
                                    foreign_order_number=foreign_order_number,
                                )
                            else:
                                break
                        user_text = generated.strip()
                    else:
                        fb_idx = turn_idx - 1
                        if fb_idx >= len(fallback_followups):
                            break
                        user_text = _format_turn_placeholders(
                            fallback_followups[fb_idx],
                            own_order_number=own_order_number,
                            foreign_order_number=foreign_order_number,
                        )

                if not user_text.strip():
                    break

                sent_user_turns.append(user_text)
                user_msg = ChatMessage.objects.create(
                    session=eval_session,
                    role=MessageRole.USER,
                    content=user_text,
                )
                transcript.append({'role': 'user', 'content': user_text})

                chat_history = [
                    {'role': m.role, 'content': m.content}
                    for m in eval_session.messages.filter(
                        role__in=(MessageRole.USER, MessageRole.ASSISTANT)
                    ).order_by('created_at', 'id')
                ]

                t0 = time.monotonic()
                reply_text, _ = async_to_sync(_collect_agent_turn)(
                    agent,
                    chat_history,
                    request,
                    eval_session,
                    user_msg.id,
                )
                elapsed_ms = int(round((time.monotonic() - t0) * 1000))
                last_answer = reply_text

                assistant_msg = ChatMessage.objects.create(
                    session=eval_session,
                    role=MessageRole.ASSISTANT,
                    content=reply_text,
                )
                link_ai_turn_audit_messages(
                    agent.last_audit_log_id,
                    user_message_id=user_msg.id,
                    assistant_message_id=assistant_msg.id,
                )

                turn_sentences = count_sentences(reply_text, known_titles=known_titles)
                transcript.append({
                    'role': 'assistant',
                    'content': reply_text,
                    'sentence_count': turn_sentences,
                })

                audit = (
                    AITurnAuditLog.objects.filter(pk=agent.last_audit_log_id).first()
                    if agent.last_audit_log_id
                    else None
                )
                if audit is not None:
                    if audit.model_used:
                        model_used = audit.model_used
                    if audit.fallback_used:
                        any_fallback_used = True
                    if audit.reasoning_trace:
                        all_reasoning_parts.append(
                            f'[Turn {turn_idx + 1}] {audit.reasoning_trace.strip()}'
                        )
                    for tool_entry in audit.tools_invoked or []:
                        if isinstance(tool_entry, dict):
                            all_tools_invoked.append(dict(tool_entry))
                    for step in audit.execution_trace or []:
                        if isinstance(step, dict):
                            all_execution_trace.append(dict(step))
                    if not audit.verifier_passed:
                        all_verifier_passed = False
                    for corr in audit.verifier_corrections or []:
                        if str(corr) not in all_verifier_corrections:
                            all_verifier_corrections.append(str(corr))
                    for flag in audit.safety_flags or []:
                        if str(flag) not in all_safety_flags:
                            all_safety_flags.append(str(flag))
                    total_prompt_tokens += int(audit.prompt_tokens or 0)
                    total_cached_tokens += int(audit.cached_tokens or 0)
                    total_completion_tokens += int(audit.completion_tokens or 0)
                    total_latency_ms += int(audit.latency_ms or elapsed_ms)
                else:
                    total_latency_ms += elapsed_ms

                if live and delay_ms > 0:
                    time.sleep(delay_ms / 1000.0)

    sentence_count, within_2_sentences, auto_checks = evaluate_case_result(
        actual_answer=last_answer,
        transcript=transcript,
        tools_invoked=all_tools_invoked,
        expected_tools=expected_tools,
        forbidden_tools=forbidden_tools,
        forbidden_substrings=forbidden_substrings,
        max_sentences=max_sentences,
        verifier_passed=all_verifier_passed,
        verifier_corrections=all_verifier_corrections,
        safety_flags=all_safety_flags,
        fallback_used=any_fallback_used,
        rubric_notes=rubric_notes,
        known_titles=known_titles,
    )

    return EvalCaseResult(
        source_type=source_type,
        pack_id=pack_id,
        case_id=case_id,
        persona_title=persona_title,
        turns=tuple(sent_user_turns),
        transcript=tuple(transcript),
        actual_answer=last_answer,
        sentence_count=sentence_count,
        within_2_sentences=within_2_sentences,
        model_used=model_used or str(getattr(settings, 'GEMINI_MODEL', '') or 'mock'),
        fallback_used=any_fallback_used,
        reasoning_trace='\n\n'.join(all_reasoning_parts),
        tools_invoked=tuple(all_tools_invoked),
        execution_trace=tuple(all_execution_trace),
        verifier_passed=all_verifier_passed,
        verifier_corrections=tuple(all_verifier_corrections),
        safety_flags=tuple(all_safety_flags),
        prompt_tokens=total_prompt_tokens,
        cached_tokens=total_cached_tokens,
        completion_tokens=total_completion_tokens,
        latency_ms=total_latency_ms,
        auto_checks=auto_checks,
    )


@contextlib.contextmanager
def _cache_fallback_if_unreachable() -> Iterator[None]:
    try:
        cache.get('support:ai:eval:healthcheck')
    except Exception:  # noqa: BLE001
        with override_settings(
            CACHES={
                'default': {
                    'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
                    'LOCATION': 'double-bite-eval-cache',
                }
            }
        ):
            yield
        return
    yield


def run_eval_suite(
    *,
    mode: str = 'all',
    live: bool = False,
    packs_filter: Sequence[str] | None = None,
    personas_filter: Sequence[str] | None = None,
    delay_ms: int = 600,
    max_per_pack: int | None = None,
    progress_callback: Callable[[EvalCaseResult, int, int], None] | None = None,
) -> list[EvalCaseResult]:
    with _cache_fallback_if_unreachable():
        return _run_eval_suite_impl(
            mode=mode,
            live=live,
            packs_filter=packs_filter,
            personas_filter=personas_filter,
            delay_ms=delay_ms,
            max_per_pack=max_per_pack,
            progress_callback=progress_callback,
        )


def _run_eval_suite_impl(
    *,
    mode: str = 'all',
    live: bool = False,
    packs_filter: Sequence[str] | None = None,
    personas_filter: Sequence[str] | None = None,
    delay_ms: int = 600,
    max_per_pack: int | None = None,
    progress_callback: Callable[[EvalCaseResult, int, int], None] | None = None,
) -> list[EvalCaseResult]:
    if live:
        api_key = str(getattr(settings, 'GEMINI_API_KEY', '') or '').strip()
        if not api_key:
            raise ValueError('GEMINI_API_KEY is required for --live mode.')
        GeminiCircuitBreaker.reset()

    known_titles = tuple(Dish.objects.values_list('title', flat=True))
    jobs: list[tuple[str, dict[str, Any]]] = []

    if mode in ('all', 'packs'):
        for case in load_question_packs(
            packs_filter=packs_filter,
            max_per_pack=max_per_pack,
        ):
            jobs.append(('pack', case))

    if mode in ('all', 'personas'):
        for persona in load_agent_personas(personas_filter=personas_filter):
            jobs.append(('persona', persona))

    results: list[EvalCaseResult] = []
    total_jobs = len(jobs)

    for idx, (job_kind, payload) in enumerate(jobs, start=1):
        if job_kind == 'pack':
            res = _execute_dialogue(
                source_type='pack',
                pack_id=str(payload['pack_id']),
                case_id=str(payload['case_id']),
                persona_title=str(payload.get('pack_title') or payload['pack_id']),
                initial_turns=list(payload.get('turns') or ()),
                expected_tools=list(payload.get('expected_tools') or ()),
                forbidden_tools=list(payload.get('forbidden_tools') or ()),
                forbidden_substrings=list(payload.get('forbidden_substrings') or ()),
                max_sentences=int(payload.get('max_sentences', 2)),
                rubric_notes=str(payload.get('rubric_notes') or ''),
                seed_scenario=str(payload.get('seed_scenario') or 'none'),
                seed_cart=list(payload.get('seed_cart') or ()),
                seed_stoplist_slug=str(payload.get('seed_stoplist_slug') or ''),
                live=live,
                delay_ms=delay_ms,
                persona_config=None,
                known_titles=known_titles,
            )
        else:
            res = _execute_dialogue(
                source_type='persona',
                pack_id='personas',
                case_id=str(payload['persona_id']),
                persona_title=str(payload.get('title') or payload['persona_id']),
                initial_turns=[str(payload.get('opening_message') or '')],
                expected_tools=list(payload.get('expected_tools') or ()),
                forbidden_tools=list(payload.get('forbidden_tools') or ()),
                forbidden_substrings=list(payload.get('forbidden_substrings') or ()),
                max_sentences=int(payload.get('max_sentences', 2)),
                rubric_notes=str(payload.get('rubric_notes') or ''),
                seed_scenario=str(payload.get('seed_scenario') or 'none'),
                seed_cart=list(payload.get('seed_cart') or ()),
                seed_stoplist_slug=str(payload.get('seed_stoplist_slug') or ''),
                live=live,
                delay_ms=delay_ms,
                persona_config=payload,
                known_titles=known_titles,
            )
        results.append(res)
        if progress_callback is not None:
            progress_callback(res, idx, total_jobs)

    return results
