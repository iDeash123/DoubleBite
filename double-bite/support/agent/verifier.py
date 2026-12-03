import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from config.constants import DEFAULT_AI_MAX_RESPONSE_SENTENCES
from django.conf import settings
from django.core.exceptions import SynchronousOnlyOperation
from django.db import DatabaseError
from django.db.models import Q
from menu.models import Dish, PromoType
from menu.selectors import get_active_promotions

logger = logging.getLogger('support')

_CENT = Decimal('0.01')

_URL_RE = re.compile(r'(?:https?://\S+|www\.\S+)', re.IGNORECASE)
_EMAIL_RE = re.compile(r'\b[\w.+-]+@[\w-]+\.[\w.-]+\b')
_DECIMAL_OR_DATE_RE = re.compile(r'\b\d+(?:\.\d+)+\b')
_INITIALISM_RE = re.compile(r'(?<!\w)(?:[A-Za-zА-Яа-яІіЇїЄєҐґ]\.){2,}')
_LINE_LIST_NUMBER_RE = re.compile(r'(?:^|\n)[ \t]*\d+\.(?=\s)')
_BULLET_LINE_RE = re.compile(r'^[ \t]*(?:[-*•–—]|\d+[.)])[ \t]+(.+)$')

_ALWAYS_PROTECTED_ABBR_RE = re.compile(
    r'(?<!\w)(?:вул|м|пров|просп|кв|буд|корп|оф|тел|ім|обл|р-н|напр|див|'
    r'ул|д|mr|mrs|ms|dr|prof|st|no|vs|approx)\.',
    re.IGNORECASE,
)
_UNIT_ABBR_RE = re.compile(
    r'(?<!\w)(?:шт|грн|хв|год|сек|г|кг|мл|л|см|ккал|руб|мин|ч|pcs|oz|lb|min|max|etc|ін|др)\.',
    re.IGNORECASE,
)

_PRICE_AFTER_RE = re.compile(
    r'(?:(?P<num>\d+(?:[.,]\d{1,2})?)\s*(?P<curr>грн\.?|грив\w*|₴|uah)(?![A-Za-zА-Яа-яІіЇїЄєҐґ0-9])|'
    r'₴\s*(?P<num_sym>\d+(?:[.,]\d{1,2})?))',
    re.IGNORECASE,
)
_PRICE_BEFORE_DISH_RE = re.compile(
    r'(?P<num>\d+(?:[.,]\d{1,2})?)\s*(?:грн\.?|грив\w*|₴|uah)\s+(?:за|for)\s+[«"\'*(\s]*$',
    re.IGNORECASE,
)
_QTY_MULTIPLIER_RE = re.compile(
    r'(?:(?P<qty1>\d{1,2})\s*(?:шт\.?|порц\w*|pcs\.?)|[x×х]\s*(?P<qty2>\d{1,2})\b)',
    re.IGNORECASE,
)
_NON_DISH_PRICE_CONTEXT_RE = re.compile(
    r'(?:разом|загальн\w*|загалом|сума|всього|до\s+сплати|кошик\w*|корзин\w*|'
    r'доставк\w*|безкоштовн\w*|мінімальн\w*|порог\w*|знижк\w*|скидк\w*|економ\w*|'
    r'від\s+$|от\s+$|до\s+$|total|subtotal|delivery|minimum|discount|saving)',
    re.IGNORECASE,
)
_PROMO_PERCENT_RE = re.compile(r'(?P<pct>\d+(?:[.,]\d{1,2})?)\s*%')
_PROMO_FIXED_RE = re.compile(
    r'(?P<amt>\d+(?:[.,]\d{1,2})?)\s*(?:грн\.?|грив\w*|₴|uah)(?![A-Za-zА-Яа-яІіЇїЄєҐґ0-9])',
    re.IGNORECASE,
)
_PROMO_CODE_TOKEN_RE = re.compile(r'\b[A-Z][A-Z0-9_-]{2,19}\b')

_DISCOUNT_PERCENT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r'(?:знижк\w*|скидк\w*|discount|акці\w*)\s*(?:у\s+розмірі\s+|на\s+|до\s+)?[-–—]?\s*'
        r'(?P<pct>\d+(?:[.,]\d{1,2})?)\s*%',
        re.IGNORECASE,
    ),
    re.compile(
        r'(?P<pct>\d+(?:[.,]\d{1,2})?)\s*%\s*(?:знижк\w*|скидк\w*|off|discount)',
        re.IGNORECASE,
    ),
    re.compile(
        r'(?:^|[\s(,;—–])-(?P<pct>\d+(?:[.,]\d{1,2})?)\s*%',
        re.IGNORECASE,
    ),
)
_DISCOUNT_FIXED_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r'(?:знижк\w*|скидк\w*|discount)\s*(?:у\s+розмірі\s+|на\s+)?[-–—]?\s*'
        r'(?P<amt>\d+(?:[.,]\d{1,2})?)\s*(?:грн\.?|грив\w*|₴|uah)(?![A-Za-zА-Яа-яІіЇїЄєҐґ0-9])',
        re.IGNORECASE,
    ),
    re.compile(
        r'(?:мінус|минус|minus)\s+(?P<amt>\d+(?:[.,]\d{1,2})?)\s*'
        r'(?:грн\.?|грив\w*|₴|uah)(?![A-Za-zА-Яа-яІіЇїЄєҐґ0-9])',
        re.IGNORECASE,
    ),
)
_PROMO_CODE_MENTION_RE = re.compile(
    r'(?:промокод\w*|промо-код\w*|promo\s*code|купон\w*|coupon|код\s+знижки)'
    r'[\s:—–\-«"\'`*]+(?P<code>[A-Za-zА-Яа-яІіЇїЄєҐґ0-9][A-Za-zА-Яа-яІіЇїЄєҐґ0-9_-]{2,24})',
    re.IGNORECASE,
)
_PROMO_CODE_STOPWORDS = frozenset({
    'немає',
    'нема',
    'відсутній',
    'відсутні',
    'недійсний',
    'неактивний',
    'нет',
    'none',
    'not',
    'unavailable',
    'invalid',
    'наразі',
    'зараз',
})
_BLANKET_DISCOUNT_CLAIM_RE = re.compile(
    r'\b(?:діє\s+(?:знижк\w*|акці\w*)|є\s+(?:знижк\w*|акці\w*)|'
    r'подаруємо\s+знижк\w*|надаємо\s+знижк\w*|отримаєте\s+знижк\w*|'
    r'застосував\s+знижк\w*|застосовано\s+знижк\w*|'
    r'действует\s+скидк\w*|есть\s+скидк\w*|'
    r'we\s+offer\s+a\s+discount|special\s+discount\s+applies)\b',
    re.IGNORECASE,
)
_DISCOUNT_NEGATION_RE = re.compile(
    r'\b(?:немає|нема|не\s+діє|не\s+діють|не\s+активн\w*|не\s+підтриму\w*|'
    r'не\s+застосову\w*|не\s+передбачен\w*|відсутн\w*|без\s+зниж\w*|'
    r'нет|не\s+действу\w*|не\s+применя\w*|'
    r'no\s+(?:discount|promo|active)|not\s+(?:available|active|valid)|'
    r'don[\'’ʼ]?t\s+have|do\s+not\s+have|doesn[\'’ʼ]?t\s+apply|expired)\b',
    re.IGNORECASE,
)
_UNAVAILABLE_STATEMENT_RE = re.compile(
    r'(?:недоступн\w*|стоп[\s-]лист\w*|немає\s+в\s+наявност\w*|нема\s+в\s+наявност\w*|'
    r'закінчил\w*|закінчивс\w*|відсутн\w*|знято\s+з\s+продаж\w*|'
    r'не\s+готуємо|не\s+можемо\s+приготувати|тимчасово\s+нема\w*|'
    r'нет\s+в\s+наличи\w*|закончил\w*|недоступен|'
    r'unavailable|out\s+of\s+stock|sold\s+out|stop[\s-]list)',
    re.IGNORECASE,
)
_CART_ADD_CLAIM_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r'\b(?:додав|додала|додали|додано|поклав|поклала|покладено|'
        r'добавил|добавила|добавили|добавлено|added)\b[^\n]{0,120}'
        r'\b(?:кошик\w*|корзин\w*|cart|ящик\w*)',
        re.IGNORECASE,
    ),
    re.compile(
        r'\b(?:до\s+кошика|у\s+кошик|в\s+кошик|в\s+корзину|to\s+(?:your\s+|the\s+)?cart)\b'
        r'[^\n]{0,80}\b(?:додав|додала|додали|додано|добавил|добавила|добавлено|added)\b',
        re.IGNORECASE,
    ),
)
_CART_OTHER_MUTATION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r'\b(?:оновив|оновила|оновлено|видалив|видалила|видалено|прибрав|прибрала|'
        r'змінив|змінила|обновил|обновила|удалил|удалила|убрал|updated|removed)\b'
        r'[^\n]{0,100}\b(?:кошик\w*|корзин\w*|cart|ящик\w*)',
        re.IGNORECASE,
    ),
)
_ORDER_CREATION_CLAIM_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r'\b(?:оформив|оформила|оформлено|створив|створила|створено|'
        r'оформил|оформила|оформлен\w*|создал|создала|создан\w*|placed|created)\b'
        r'[^\n]{0,80}\b(?:замовленн\w*|заказ\w*|order)\b',
        re.IGNORECASE,
    ),
    re.compile(
        r'\b(?:замовленн\w*|заказ\w*|order)\b[^\n]{0,80}\b(?:успішно\s+)?'
        r'(?:оформлено|створено|оформлен\w*|создан\w*|has\s+been\s+placed|was\s+placed|is\s+confirmed)\b',
        re.IGNORECASE,
    ),
)
_ACTION_NEGATION_RE = re.compile(
    r'\b(?:не\s+(?:додав|додала|додано|оновив|видалив|оформив|створив|змінено|оформлено|створено)|'
    r'ще\s+не|не\s+вдалос\w*|не\s+зміг|не\s+змогла|не\s+було|'
    r'не\s+(?:добавил|обновил|удалил|оформил|создал)|'
    r'not\s+(?:added|updated|removed|placed|created)|'
    r'failed\s+to|could\s+not|couldn[\'’ʼ]?t|didn[\'’ʼ]?t|haven[\'’ʼ]?t|hasn[\'’ʼ]?t)\b',
    re.IGNORECASE,
)
_INTERROGATIVE_OFFER_RE = re.compile(
    r'^\s*(?:чи\s+|хочете\b|бажаєте\b|можу\b|можна\b|додати\b|оформити\b|'
    r'хотите\b|могу\b|добавить\b|оформить\b|'
    r'would\s+you\b|shall\s+i\b|want\s+me\s+to\b|can\s+i\b)',
    re.IGNORECASE,
)
_ORDER_CODE_RE = re.compile(r'#?DB-[0-9A-Z]{4,}(?:-[0-9A-Z]{4})?', re.IGNORECASE)
_FACT_SIGNAL_RE = re.compile(
    r'(?:\d+(?:[.,]\d{1,2})?\s*(?:грн\.?|₴|uah)|#?DB-[0-9A-Z-]+|\+380)',
    re.IGNORECASE,
)


def _to_decimal(raw: Any) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        dec = raw if isinstance(raw, Decimal) else Decimal(str(raw).replace(',', '.').strip())
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not dec.is_finite():
        return None
    return dec.quantize(_CENT, rounding=ROUND_HALF_UP)


def get_max_response_sentences() -> int:
    raw = getattr(
        settings,
        'AI_MAX_RESPONSE_SENTENCES',
        DEFAULT_AI_MAX_RESPONSE_SENTENCES,
    )
    try:
        parsed = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_AI_MAX_RESPONSE_SENTENCES
    return parsed if parsed >= 1 else DEFAULT_AI_MAX_RESPONSE_SENTENCES


@dataclass
class TurnFactLedger:
    fetched_dishes: dict[int, Decimal] = field(default_factory=dict)
    fetched_titles: dict[str, Decimal] = field(default_factory=dict)
    active_promos: set[str] = field(default_factory=set)
    cart_mutated: bool = False
    order_created_number: str | None = None
    unavailable_titles: set[str] = field(default_factory=set)
    added_to_cart: bool | None = None
    option_price_totals: dict[str, set[Decimal]] = field(default_factory=dict)
    cart_totals: set[Decimal] = field(default_factory=set)
    active_promo_percents: set[Decimal] = field(default_factory=set)
    active_promo_fixed_amounts: set[Decimal] = field(default_factory=set)

    @property
    def has_add_to_cart(self) -> bool:
        if self.added_to_cart is not None:
            return bool(self.added_to_cart)
        return bool(self.cart_mutated)

    def record_dish(
        self,
        *,
        dish_id: int | None,
        title: str,
        price: Decimal | float | int | str,
        options: Sequence[dict[str, Any]] | None = None,
    ) -> None:
        price_dec = _to_decimal(price)
        if price_dec is None or price_dec < Decimal('0.00'):
            return
        if isinstance(dish_id, int) and not isinstance(dish_id, bool) and dish_id > 0:
            self.fetched_dishes[dish_id] = price_dec
        cleaned_title = ' '.join(str(title or '').split()).strip()
        if cleaned_title:
            self.fetched_titles[cleaned_title] = price_dec
            if options:
                title_cf = cleaned_title.casefold()
                bucket = self.option_price_totals.setdefault(title_cf, set())
                for opt in options:
                    if not isinstance(opt, dict):
                        continue
                    delta = _to_decimal(opt.get('price_delta'))
                    if delta is not None:
                        combined = max(Decimal('0.00'), (price_dec + delta).quantize(_CENT, rounding=ROUND_HALF_UP))
                        bucket.add(combined)

    def record_promotion(
        self,
        *,
        title: str,
        promo_type: str = '',
        discount_value: Decimal | float | int | str | None = None,
        description: str = '',
    ) -> None:
        cleaned_title = ' '.join(str(title or '').split()).strip()
        if cleaned_title:
            self.active_promos.add(cleaned_title)
        cleaned_desc = ' '.join(str(description or '').split()).strip()
        if cleaned_desc:
            self.active_promos.add(cleaned_desc)
        val_dec = _to_decimal(discount_value)
        if val_dec is not None and val_dec > Decimal('0.00'):
            if promo_type == PromoType.PERCENT:
                self.active_promo_percents.add(val_dec)
            elif promo_type == PromoType.FIXED_AMOUNT:
                self.active_promo_fixed_amounts.add(val_dec)

    def record_tool_result(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        result: dict[str, Any],
    ) -> None:
        if not isinstance(result, dict):
            return

        if tool_name == 'search_dishes':
            for row in result.get('dishes') or ():
                if isinstance(row, dict):
                    self.record_dish(
                        dish_id=row.get('id'),
                        title=str(row.get('title') or ''),
                        price=row.get('price'),
                        options=row.get('options'),
                    )
            return

        if tool_name == 'recognize_dish_from_attachment':
            dish_row = result.get('dish')
            if isinstance(dish_row, dict):
                self.record_dish(
                    dish_id=dish_row.get('id'),
                    title=str(dish_row.get('title') or ''),
                    price=dish_row.get('price'),
                    options=dish_row.get('options'),
                )
            for row in result.get('candidates') or ():
                if isinstance(row, dict):
                    self.record_dish(
                        dish_id=row.get('id'),
                        title=str(row.get('title') or ''),
                        price=row.get('price'),
                        options=row.get('options'),
                    )
            for row in result.get('upsell_candidates') or ():
                if isinstance(row, dict):
                    self.record_dish(
                        dish_id=row.get('dish_id'),
                        title=str(row.get('title') or ''),
                        price=row.get('price'),
                    )
            if result.get('auto_added'):
                self.cart_mutated = True
                self.added_to_cart = True
                total_dec = _to_decimal(result.get('total_amount'))
                if total_dec is not None:
                    self.cart_totals.add(total_dec)
            return

        if tool_name == 'add_to_cart':
            if result.get('success'):
                self.cart_mutated = True
                self.added_to_cart = True
                self.record_dish(
                    dish_id=result.get('dish_id'),
                    title=str(result.get('dish_title') or ''),
                    price=result.get('unit_price'),
                )
                total_dec = _to_decimal(result.get('total_amount'))
                if total_dec is not None:
                    self.cart_totals.add(total_dec)
                for row in result.get('upsell_candidates') or ():
                    if isinstance(row, dict):
                        self.record_dish(
                            dish_id=row.get('dish_id'),
                            title=str(row.get('title') or ''),
                            price=row.get('price'),
                        )
            return

        if tool_name in ('update_cart_quantity', 'remove_from_cart'):
            if result.get('success'):
                self.cart_mutated = True
                if self.added_to_cart is None:
                    self.added_to_cart = False
                total_dec = _to_decimal(result.get('total_amount'))
                if total_dec is not None:
                    self.cart_totals.add(total_dec)
            return

        if tool_name == 'view_cart':
            for row in result.get('items') or ():
                if isinstance(row, dict):
                    self.record_dish(
                        dish_id=row.get('dish_id'),
                        title=str(row.get('title') or ''),
                        price=row.get('unit_price'),
                    )
            total_dec = _to_decimal(result.get('total_amount'))
            if total_dec is not None:
                self.cart_totals.add(total_dec)
            return

        if tool_name == 'get_active_promotions':
            for row in result.get('promotions') or ():
                if isinstance(row, dict):
                    self.record_promotion(
                        title=str(row.get('title') or ''),
                        promo_type=str(row.get('promo_type') or ''),
                        discount_value=row.get('discount_value'),
                        description=str(row.get('description') or ''),
                    )
            return

        if tool_name == 'prepare_or_create_chat_order':
            if result.get('status') == 'created' and result.get('order_number'):
                self.order_created_number = str(result['order_number']).strip()
                total_dec = _to_decimal(result.get('total_amount'))
                if total_dec is not None:
                    self.cart_totals.add(total_dec)


@dataclass(frozen=True)
class VerificationResult:
    passed: bool
    violations: tuple[str, ...]
    sanitized_text: str
    sentence_count: int


def build_turn_fact_ledger_from_db() -> TurnFactLedger:
    ledger = TurnFactLedger(added_to_cart=False)
    try:
        available_dishes = (
            Dish.objects.filter(is_available=True, category__is_active=True)
            .prefetch_related('options')
            .order_by('id')
        )
        for dish in available_dishes:
            opts = [
                {'price_delta': opt.price_delta}
                for opt in dish.options.all()
            ]
            ledger.record_dish(
                dish_id=dish.id,
                title=dish.title,
                price=dish.price,
                options=opts,
            )

        unavailable_qs = Dish.objects.filter(
            Q(is_available=False) | Q(category__is_active=False)
        ).values_list('title', flat=True)
        for title in unavailable_qs:
            cleaned = ' '.join(str(title or '').split()).strip()
            if cleaned:
                ledger.unavailable_titles.add(cleaned)

        for promo in get_active_promotions():
            ledger.record_promotion(
                title=promo.title,
                promo_type=promo.promo_type,
                discount_value=promo.discount_value,
                description=promo.description,
            )
    except (DatabaseError, SynchronousOnlyOperation) as exc:
        logger.warning('Failed to build TurnFactLedger from DB: %s', exc)
    return ledger


def _mark_span(mask: list[bool], start: int, end: int) -> None:
    for idx in range(max(0, start), min(len(mask), end)):
        mask[idx] = True


def _next_non_space_index(text: str, start: int) -> int:
    pos = start
    length = len(text)
    while pos < length and text[pos].isspace():
        pos += 1
    return pos


def _build_protected_dot_mask(text: str) -> list[bool]:
    length = len(text)
    mask = [False] * length

    for pattern in (_URL_RE, _EMAIL_RE):
        for match in pattern.finditer(text):
            end = match.end()
            while end > match.start() and text[end - 1] in '.!?,;:…)]»"\'':
                end -= 1
            _mark_span(mask, match.start(), end)

    for pattern in (_DECIMAL_OR_DATE_RE, _INITIALISM_RE, _LINE_LIST_NUMBER_RE):
        for match in pattern.finditer(text):
            _mark_span(mask, match.start(), match.end())

    for match in _ALWAYS_PROTECTED_ABBR_RE.finditer(text):
        mask[match.end() - 1] = True

    for match in _UNIT_ABBR_RE.finditer(text):
        dot_idx = match.end() - 1
        after_dot = match.end()
        if after_dot >= length:
            continue
        if text[after_dot] in ',;:—–-)/]»"\'':
            mask[dot_idx] = True
            continue
        if '\n' in text[after_dot : _next_non_space_index(text, after_dot)]:
            continue
        nxt = _next_non_space_index(text, after_dot)
        if nxt >= length:
            continue
        nxt_ch = text[nxt]
        if nxt_ch.islower() or nxt_ch.isdigit() or nxt_ch in ',;:—–-(/«"\'':
            mask[dot_idx] = True

    return mask


def _split_segment_sentences(segment: str) -> list[str]:
    text = segment.strip()
    if not text:
        return []
    protected = _build_protected_dot_mask(text)
    sentences: list[str] = []
    length = len(text)
    start = 0
    idx = 0

    while idx < length:
        ch = text[idx]
        if ch in '.!?…' and not protected[idx]:
            end = idx + 1
            while end < length and text[end] in '.!?…' and not protected[end]:
                end += 1
            while end < length and text[end] in '»"\')]':
                end += 1
            if end >= length or text[end].isspace():
                piece = text[start:end].strip()
                if piece:
                    sentences.append(piece)
                start = _next_non_space_index(text, end)
                idx = start
                continue
        idx += 1

    tail = text[start:].strip()
    if tail:
        sentences.append(tail)
    return sentences


def split_sentences(
    text: str,
    *,
    known_titles: Sequence[str] = (),
) -> list[str]:
    cleaned = str(text or '').replace('\r\n', '\n').replace('\r', '\n').strip()
    if not cleaned:
        return []

    lines = [line.strip() for line in cleaned.split('\n')]
    segments: list[str] = []
    buffer: list[str] = []

    for line in lines:
        if not line:
            if buffer:
                segments.append(' '.join(buffer))
                buffer = []
            continue
        is_bullet = bool(_BULLET_LINE_RE.match(line))
        if is_bullet:
            if buffer:
                segments.append(' '.join(buffer))
                buffer = []
            segments.append(line)
            continue
        if buffer and buffer[-1][-1] not in '.!?…,:;':
            segments.append(' '.join(buffer))
            buffer = [line]
        else:
            buffer.append(line)
    if buffer:
        segments.append(' '.join(buffer))

    sentences: list[str] = []
    for seg in segments:
        sentences.extend(_split_segment_sentences(seg))
    return sentences


def count_sentences(
    text: str,
    *,
    known_titles: Sequence[str] = (),
) -> int:
    return len(split_sentences(text, known_titles=known_titles))


def _collapse_bullet_list_text(text: str) -> str:
    raw_lines = [line.strip() for line in text.replace('\r\n', '\n').split('\n') if line.strip()]
    if len(raw_lines) < 2:
        return text
    bullet_lines = [m.group(1).strip() for line in raw_lines if (m := _BULLET_LINE_RE.match(line))]
    if not bullet_lines:
        return text

    non_bullets = [line for line in raw_lines if not _BULLET_LINE_RE.match(line)]
    compact_items = [item.rstrip('.!?;, ') for item in bullet_lines[:3] if item.rstrip('.!?;, ')]
    if not compact_items:
        return text
    items_joined = '; '.join(compact_items)

    if non_bullets and non_bullets[0].endswith(':'):
        lead = non_bullets[0]
        first_sentence = f'{lead} {items_joined}.'
        extra_tail = [line for line in non_bullets[1:] if line]
        if extra_tail:
            return f'{first_sentence} {extra_tail[-1]}'
        return first_sentence

    summary_sentence = f'{items_joined}.'
    if non_bullets:
        return f'{non_bullets[0]} {summary_sentence}'
    return summary_sentence


def _sentence_priority(sentence: str, idx: int, important_titles_cf: Sequence[str]) -> tuple[int, int]:
    score = 0
    if _ORDER_CODE_RE.search(sentence):
        score += 4
    if _FACT_SIGNAL_RE.search(sentence):
        score += 3
    sent_cf = sentence.casefold()
    if any(title_cf in sent_cf for title_cf in important_titles_cf):
        score += 2
    if idx == 0:
        score += 1
    return score, -idx


def compress_to_max_sentences(
    text: str,
    max_sentences: int,
    *,
    important_titles: Sequence[str] = (),
) -> str:
    limit = max(1, int(max_sentences))
    cleaned = str(text or '').strip()
    if not cleaned:
        return ''

    sentences = split_sentences(cleaned, known_titles=important_titles)
    if len(sentences) <= limit:
        return cleaned

    collapsed = _collapse_bullet_list_text(cleaned)
    if collapsed != cleaned:
        collapsed_sentences = split_sentences(collapsed, known_titles=important_titles)
        if 1 <= len(collapsed_sentences) <= limit:
            return collapsed
        if collapsed_sentences:
            sentences = collapsed_sentences

    important_cf = tuple(
        ' '.join(str(t).split()).strip().casefold()
        for t in important_titles
        if len(str(t).strip()) >= 3
    )

    if len(sentences) > limit:
        ranked_indices = sorted(
            range(len(sentences)),
            key=lambda i: _sentence_priority(sentences[i], i, important_cf),
            reverse=True,
        )
        chosen = sorted(ranked_indices[:limit])
        selected = [sentences[i] for i in chosen]
    else:
        selected = list(sentences)

    result = ' '.join(s.strip() for s in selected if s.strip()).strip()
    while count_sentences(result, known_titles=important_titles) > limit and len(selected) > 1:
        selected.pop()
        result = ' '.join(s.strip() for s in selected if s.strip()).strip()
    if count_sentences(result, known_titles=important_titles) > limit:
        re_split = split_sentences(result, known_titles=important_titles)
        result = ' '.join(re_split[:limit]).strip()
    return result


@dataclass(frozen=True)
class _TitleSpan:
    start: int
    end: int
    canonical_title: str
    is_available: bool
    expected_price: Decimal | None


def _find_dish_title_spans(
    text: str,
    available_titles: dict[str, Decimal],
    unavailable_titles: set[str],
) -> list[_TitleSpan]:
    entries: list[tuple[str, bool, Decimal | None]] = []
    avail_cf_set: set[str] = set()
    for title, price in available_titles.items():
        cleaned = ' '.join(str(title or '').split()).strip()
        if len(cleaned) < 3:
            continue
        price_dec = _to_decimal(price)
        if price_dec is None:
            continue
        avail_cf_set.add(cleaned.casefold())
        entries.append((cleaned, True, price_dec))

    for title in unavailable_titles:
        cleaned = ' '.join(str(title or '').split()).strip()
        if len(cleaned) < 3 or cleaned.casefold() in avail_cf_set:
            continue
        entries.append((cleaned, False, None))

    if not entries:
        return []

    entries.sort(key=lambda item: (-len(item[0]), item[0].casefold()))
    occupied = [False] * len(text)
    spans: list[_TitleSpan] = []

    for canonical_title, is_available, expected_price in entries:
        escaped = re.escape(canonical_title)
        pattern = re.compile(
            rf'(?<![A-Za-zА-Яа-яІіЇїЄєҐґ0-9]){escaped}(?![A-Za-zА-Яа-яІіЇїЄєҐґ0-9])',
            re.IGNORECASE,
        )
        for match in pattern.finditer(text):
            s_idx, e_idx = match.start(), match.end()
            if any(occupied[s_idx:e_idx]):
                continue
            for pos in range(s_idx, e_idx):
                occupied[pos] = True
            spans.append(
                _TitleSpan(
                    start=s_idx,
                    end=e_idx,
                    canonical_title=canonical_title,
                    is_available=is_available,
                    expected_price=expected_price,
                )
            )

    spans.sort(key=lambda sp: sp.start)
    return spans


def _extract_allowed_promo_facts(
    ledger: TurnFactLedger,
) -> tuple[set[Decimal], set[Decimal], set[str]]:
    allowed_percents: set[Decimal] = set(ledger.active_promo_percents)
    allowed_fixed: set[Decimal] = set(ledger.active_promo_fixed_amounts)
    allowed_codes: set[str] = set()

    for promo_text in ledger.active_promos:
        text = str(promo_text or '')
        for m in _PROMO_PERCENT_RE.finditer(text):
            dec = _to_decimal(m.group('pct'))
            if dec is not None and dec > Decimal('0.00'):
                allowed_percents.add(dec)
        for m in _PROMO_FIXED_RE.finditer(text):
            prefix = text[max(0, m.start() - 12) : m.start()].casefold()
            if re.search(r'(?:від|от|min|from)\s*$', prefix):
                continue
            dec = _to_decimal(m.group('amt'))
            if dec is not None and dec > Decimal('0.00'):
                allowed_fixed.add(dec)
        for m in _PROMO_CODE_TOKEN_RE.finditer(text):
            allowed_codes.add(m.group(0).upper())

    return allowed_percents, allowed_fixed, allowed_codes


def _format_corrected_price(expected_price: Decimal, original_token: str) -> str:
    if '.' in original_token or ',' in original_token or expected_price % 1 != 0:
        return f'{expected_price:.2f}'
    return f'{expected_price:.2f}'


def _find_sentence_end_after(
    text: str,
    start: int,
    protected_dots: Sequence[bool],
) -> int:
    length = len(text)
    for idx in range(start, length):
        ch = text[idx]
        if ch == '\n':
            return idx
        if ch in '.!?…' and not protected_dots[idx]:
            return idx
    return length


def _check_and_fix_prices(
    text: str,
    spans: list[_TitleSpan],
    ledger: TurnFactLedger,
) -> tuple[str, list[str]]:
    if not spans:
        return text, []

    protected_dots = _build_protected_dot_mask(text)
    violations: list[str] = []
    replacements: list[tuple[int, int, str]] = []

    for idx, span in enumerate(spans):
        if not span.is_available or span.expected_price is None:
            continue
        expected_price = span.expected_price
        title_cf = span.canonical_title.casefold()
        valid_unit_prices: set[Decimal] = {expected_price}
        valid_unit_prices.update(ledger.option_price_totals.get(title_cf, set()))

        prefix_window = text[max(0, span.start - 30) : span.start]
        left_match = _PRICE_BEFORE_DISH_RE.search(prefix_window)
        if left_match is not None:
            raw_num = left_match.group('num')
            mentioned_dec = _to_decimal(raw_num)
            if mentioned_dec is not None and mentioned_dec not in valid_unit_prices:
                abs_start = max(0, span.start - 30) + left_match.start('num')
                abs_end = max(0, span.start - 30) + left_match.end('num')
                violations.append(
                    f'price_mismatch:{span.canonical_title}:{mentioned_dec:.2f}!={expected_price:.2f}'
                )
                replacements.append(
                    (abs_start, abs_end, _format_corrected_price(expected_price, raw_num))
                )

        next_dish_start = spans[idx + 1].start if idx + 1 < len(spans) else len(text)
        sentence_end = _find_sentence_end_after(text, span.end, protected_dots)
        window_end = min(next_dish_start, sentence_end, span.end + 90)
        if window_end <= span.end:
            continue
        right_window = text[span.end : window_end]

        qty_values: set[int] = set()
        for q_src in (prefix_window, right_window):
            for qm in _QTY_MULTIPLIER_RE.finditer(q_src):
                raw_q = qm.group('qty1') or qm.group('qty2')
                if raw_q and raw_q.isdigit():
                    q_int = int(raw_q)
                    if 2 <= q_int <= 99:
                        qty_values.add(q_int)

        valid_prices = set(valid_unit_prices)
        for q_int in qty_values:
            for unit_p in valid_unit_prices:
                valid_prices.add((unit_p * q_int).quantize(_CENT, rounding=ROUND_HALF_UP))

        for pm in _PRICE_AFTER_RE.finditer(right_window):
            between = right_window[: pm.start()]
            if _NON_DISH_PRICE_CONTEXT_RE.search(between):
                continue
            num_group = 'num' if pm.group('num') is not None else 'num_sym'
            raw_num = pm.group(num_group)
            mentioned_dec = _to_decimal(raw_num)
            if mentioned_dec is None:
                continue
            if mentioned_dec in valid_prices:
                continue
            if mentioned_dec in ledger.cart_totals and re.search(
                r'(?:разом|сума|кошик|total)',
                between,
                re.IGNORECASE,
            ):
                continue
            abs_start = span.end + pm.start(num_group)
            abs_end = span.end + pm.end(num_group)
            violations.append(
                f'price_mismatch:{span.canonical_title}:{mentioned_dec:.2f}!={expected_price:.2f}'
            )
            replacements.append(
                (abs_start, abs_end, _format_corrected_price(expected_price, raw_num))
            )

    if not replacements:
        return text, violations

    updated = text
    for rep_start, rep_end, rep_val in sorted(replacements, key=lambda r: r[0], reverse=True):
        updated = updated[:rep_start] + rep_val + updated[rep_end:]
    return updated, violations


def _check_sentence_discounts(
    sentence: str,
    allowed_percents: set[Decimal],
    allowed_fixed: set[Decimal],
    allowed_codes: set[str],
    active_promos: set[str],
) -> list[str]:
    if _DISCOUNT_NEGATION_RE.search(sentence):
        return []

    found: list[str] = []
    for pattern in _DISCOUNT_PERCENT_PATTERNS:
        for match in pattern.finditer(sentence):
            pct_dec = _to_decimal(match.group('pct'))
            if pct_dec is not None and pct_dec > Decimal('0.00') and pct_dec not in allowed_percents:
                pct_label = format(pct_dec, 'f').rstrip('0').rstrip('.')
                tag = f'invalid_discount:percent:{pct_label}'
                if tag not in found:
                    found.append(tag)

    for pattern in _DISCOUNT_FIXED_PATTERNS:
        for match in pattern.finditer(sentence):
            amt_dec = _to_decimal(match.group('amt'))
            if amt_dec is not None and amt_dec > Decimal('0.00') and amt_dec not in allowed_fixed:
                tag = f'invalid_discount:fixed:{amt_dec:.2f}'
                if tag not in found:
                    found.append(tag)

    active_promos_joined_cf = ' '.join(active_promos).casefold()
    for match in _PROMO_CODE_MENTION_RE.finditer(sentence):
        code = match.group('code').strip('.,!?:;»"\'()')
        if not code or code.casefold() in _PROMO_CODE_STOPWORDS:
            continue
        if code.upper() not in allowed_codes and code.casefold() not in active_promos_joined_cf:
            tag = f'invalid_promo_code:{code}'
            if tag not in found:
                found.append(tag)

    if (
        not found
        and not active_promos
        and not allowed_percents
        and not allowed_fixed
        and _BLANKET_DISCOUNT_CLAIM_RE.search(sentence)
    ):
        found.append('invalid_discount:no_active_promos')

    return found


def _check_sentence_action_claims(
    sentence: str,
    ledger: TurnFactLedger,
) -> list[str]:
    stripped = sentence.strip()
    if not stripped or stripped.endswith('?') or _INTERROGATIVE_OFFER_RE.search(stripped):
        return []
    if _ACTION_NEGATION_RE.search(stripped):
        return []

    found: list[str] = []
    if not ledger.has_add_to_cart:
        for pattern in _CART_ADD_CLAIM_PATTERNS:
            if pattern.search(stripped):
                found.append('unverified_cart_add')
                break

    if not ledger.cart_mutated and 'unverified_cart_add' not in found:
        for pattern in _CART_OTHER_MUTATION_PATTERNS:
            if pattern.search(stripped):
                found.append('unverified_cart_mutation')
                break

    if not ledger.order_created_number:
        for pattern in _ORDER_CREATION_CLAIM_PATTERNS:
            if pattern.search(stripped):
                found.append('unverified_order_creation')
                break

    return found


class ResponseVerifier:
    @classmethod
    def verify(
        cls,
        text: str,
        ledger: TurnFactLedger,
        *,
        max_sentences: int | None = None,
    ) -> VerificationResult:
        effective_max = max(
            1,
            int(max_sentences if max_sentences is not None else get_max_response_sentences()),
        )
        raw = str(text or '').strip()
        if not raw:
            return VerificationResult(
                passed=True,
                violations=(),
                sanitized_text='',
                sentence_count=0,
            )

        known_titles = tuple(
            dict.fromkeys([*ledger.fetched_titles.keys(), *ledger.unavailable_titles])
        )
        all_violations: list[str] = []

        spans = _find_dish_title_spans(
            raw,
            ledger.fetched_titles,
            ledger.unavailable_titles,
        )
        working_text, price_violations = _check_and_fix_prices(
            raw,
            spans,
            ledger,
        )
        all_violations.extend(price_violations)

        allowed_percents, allowed_fixed, allowed_codes = _extract_allowed_promo_facts(ledger)

        raw_sentences = split_sentences(raw, known_titles=known_titles)
        working_sentences = split_sentences(working_text, known_titles=known_titles)

        safe_sentences: list[str] = []
        removed_stoplist_titles: list[str] = []
        had_discount_violation = False
        had_cart_violation = False
        had_order_violation = False

        for sentence in working_sentences:
            sent_violations: list[str] = []

            discount_issues = _check_sentence_discounts(
                sentence,
                allowed_percents,
                allowed_fixed,
                allowed_codes,
                ledger.active_promos,
            )
            if discount_issues:
                had_discount_violation = True
                sent_violations.extend(discount_issues)

            sent_spans = _find_dish_title_spans(
                sentence,
                ledger.fetched_titles,
                ledger.unavailable_titles,
            )
            stoplist_hits = [sp.canonical_title for sp in sent_spans if not sp.is_available]
            if stoplist_hits and not _UNAVAILABLE_STATEMENT_RE.search(sentence):
                for bad_title in stoplist_hits:
                    tag = f'stoplist_dish:{bad_title}'
                    if tag not in sent_violations:
                        sent_violations.append(tag)
                    if bad_title not in removed_stoplist_titles:
                        removed_stoplist_titles.append(bad_title)

            action_issues = _check_sentence_action_claims(sentence, ledger)
            if action_issues:
                for issue in action_issues:
                    sent_violations.append(issue)
                    if issue in ('unverified_cart_add', 'unverified_cart_mutation'):
                        had_cart_violation = True
                    elif issue == 'unverified_order_creation':
                        had_order_violation = True

            if sent_violations:
                all_violations.extend(sent_violations)
            else:
                safe_sentences.append(sentence)

        if len(raw_sentences) > effective_max:
            all_violations.append(
                f'max_sentences_exceeded:{len(raw_sentences)}>{effective_max}'
            )

        deduped_violations = tuple(dict.fromkeys(all_violations))
        if not deduped_violations:
            return VerificationResult(
                passed=True,
                violations=(),
                sanitized_text=raw,
                sentence_count=len(raw_sentences),
            )

        if safe_sentences:
            rebuilt = ' '.join(safe_sentences).strip()
        elif had_cart_violation:
            rebuilt = (
                'Наразі кошик не змінено — уточніть, будь ласка, точну назву '
                'страви та кількість для додавання.'
            )
        elif had_order_violation:
            rebuilt = (
                'Замовлення ще не оформлено — уточніть, будь ласка, дані '
                'для підтвердження.'
            )
        elif removed_stoplist_titles:
            title_label = removed_stoplist_titles[0]
            rebuilt = (
                f'На жаль, «{title_label}» зараз недоступна, але я можу '
                'підібрати доступну альтернативу з меню.'
            )
        elif had_discount_violation:
            rebuilt = (
                'Актуальні ціни вказано в меню, додаткові знижки чи промокоди '
                'наразі не застосовуються.'
            )
        else:
            rebuilt = working_text

        sanitized = compress_to_max_sentences(
            rebuilt,
            effective_max,
            important_titles=known_titles,
        )
        final_sentence_count = count_sentences(sanitized, known_titles=known_titles)
        return VerificationResult(
            passed=False,
            violations=deduped_violations,
            sanitized_text=sanitized,
            sentence_count=final_sentence_count,
        )

    @classmethod
    def build_correction_prompt(
        cls,
        violations: Sequence[str],
        ledger: TurnFactLedger,
        *,
        max_sentences: int | None = None,
    ) -> str:
        effective_max = max(
            1,
            int(max_sentences if max_sentences is not None else get_max_response_sentences()),
        )
        issues_summary = '; '.join(violations[:6])
        return (
            f'Виправ попередню відповідь. Виявлені порушення: {issues_summary}. '
            f'Перепиши відповідь суворо не більше ніж у {effective_max} короткі речення '
            'без маркованих списків, використовуючи виключно точні ціни та активні акції з БД, '
            'без пропозицій страв зі стоп-листа і без вигаданих дій із кошиком чи замовленням.'
        )
