import functools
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

_NUM_PATTERN = r'(?:\d{1,3}(?:[ \u00a0]\d{3})+|\d+)(?:[.,]\d{1,2})?'

_PRICE_AFTER_RE = re.compile(
    rf'(?:(?<![\d.,])(?P<num>{_NUM_PATTERN})\s*(?P<curr>грн\.?|грив\w*|₴|uah)(?![A-Za-zА-Яа-яІіЇїЄєҐґ0-9])|'
    rf'₴\s*(?P<num_sym>{_NUM_PATTERN})(?![\d.,]))',
    re.IGNORECASE,
)
_PRICE_BEFORE_DISH_RE = re.compile(
    rf'(?<![\d.,])(?P<num>{_NUM_PATTERN})\s*(?:грн\.?|грив\w*|₴|uah)\s+(?:за|for)\s+[«"\'*(\s]*$',
    re.IGNORECASE,
)
_QTY_MULTIPLIER_RE = re.compile(
    r'(?:(?P<qty1>\d{1,2})\s*(?:шт\.?|порц\w*|pcs\.?)|[x×х]\s*(?P<qty2>\d{1,2})\b)',
    re.IGNORECASE,
)
_NON_DISH_PRICE_TAIL_RE = re.compile(
    r'(?:'
    r'(?:доставк\w*|delivery|поріг|порог\w*|threshold|бюджет\w*|budget|'
    r'мінімальн\w*\s+(?:сума|суми|суму|замовленн\w*|заказ\w*|поріг|порог\w*)|'
    r'minimum\s+(?:order|amount))'
    r'(?:\s+(?:замовленн\w*|заказ\w*|сума|суми|суму|коштує|складає|становить|'
    r'у\s+розмірі|на\s+суму|на|до|від|от|понад|близько|є|залишил\w*|бракує|is|of|from|up\s+to|over))*'
    r'|'
    r'(?:замовленн\w*|заказ\w*|orders?)\s+'
    r'(?:[*«"\']*\s*#?DB-[A-Z0-9-]+\s*[*»"\']*\s+)?'
    r'(?:на\s+суму|від|от|понад|до|from|over|above)'
    r'|'
    r'(?<!зі\s)(?<!із\s)(?<!з\s)(?<!со\s)'
    r'(?:акці(?:я|ї|ю)|знижк(?:а|и|у)|скидк(?:а|и|у)|promo\w*|discount)[^\n,;]{0,30}'
    r'(?:від|от|понад|from|over|above)'
    r'|'
    r'(?:мінус|минус|minus|економ\w*|saving\w*|'
    r'(?<!зі\s)(?<!із\s)(?<!з\s)(?<!со\s)(?<!with\s)(?<!with\sa\s)'
    r'(?:знижк(?:а|у|и|і)|скидк(?:а|у|и|е)|discount))'
    r'(?:\s+(?:у\s+розмірі|на\s+суму|на|складає|становить|є|is|of))?'
    r'|'
    r'(?:залишил\w*|бракує|не\s+вистачає|остал\w*|remaining)'
    r'(?:\s+(?:до|на|ще|близько|only))?'
    r'|'
    r'(?:подарун\w*|у\s+подарунок|в\s+подарунок|бонус\w*|gift)'
    r'(?:\s+(?:до\s+вечер\w*|при\s+замовленн\w*|від|от|понад|from|over|above))*'
    r'|'
    r'(?:при\s+замовленн\w*\s+(?:на\s+суму\s+)?(?:від|от|понад|from|over|above))'
    r')'
    r'[\s:—–\-*«"\']*$',
    re.IGNORECASE,
)
_GIFT_PREFIX_RE = re.compile(
    r'(?:подарун\w*|у\s+подарунок|в\s+подарунок|даруємо|бонус\w*|gift)\s*[«"\'*\s]*$',
    re.IGNORECASE,
)
_EXPLICIT_TOTAL_BETWEEN_RE = re.compile(
    r'(?:\b(?:разом|загалом|загальн\w*\s+сума|сума|всього|до\s+сплати|складе|вийде|обійдеться|total|subtotal)\b|=)',
    re.IGNORECASE,
)
_DISCOUNT_MENTION_IN_BETWEEN_RE = re.compile(
    r'(?:знижк\w*|скидк\w*|акці\w*|discount|off|%)',
    re.IGNORECASE,
)
_CART_OR_TOTAL_PREFIX_RE = re.compile(
    r'\b(?:кошик\w*|корзин\w*|cart|basket|разом|загалом|сума|всього|до\s+сплати|total|subtotal)\b',
    re.IGNORECASE,
)
_PROMO_PERCENT_RE = re.compile(r'(?P<pct>\d+(?:[.,]\d{1,2})?)\s*%')
_PROMO_CODE_TOKEN_RE = re.compile(r'\b[A-Z][A-Z0-9_-]{2,19}\b')

_DISCOUNT_PERCENT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r'(?:знижк\w*|скидк\w*|discount|акці\w*)\s*(?:у\s+розмірі\s+|на\s+|до\s+)?[-–—:]?\s*'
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
        rf'(?<!зі\s)(?<!із\s)(?<!з\s)(?<!со\s)(?<!with\s)(?<!with\sa\s)'
        rf'(?:знижк(?:а|у|и|і)|скидк(?:а|у|и|е)|discount)'
        rf'\s*(?:у\s+розмірі\s+|на\s+суму\s+|на\s+|of\s+)?[-–—:]?\s*'
        rf'(?P<amt>{_NUM_PATTERN})\s*(?:грн\.?|грив\w*|₴|uah)(?![A-Za-zА-Яа-яІіЇїЄєҐґ0-9])',
        re.IGNORECASE,
    ),
    re.compile(
        rf'(?:мінус|минус|minus)\s+(?P<amt>{_NUM_PATTERN})\s*'
        r'(?:грн\.?|грив\w*|₴|uah)(?![A-Za-zА-Яа-яІіЇїЄєҐґ0-9])',
        re.IGNORECASE,
    ),
    re.compile(
        rf'(?:^|[\s(,;—–])-(?P<amt>{_NUM_PATTERN})\s*'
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
_CONTRAST_CLAUSE_SPLIT_RE = re.compile(
    r'(?:;+|\b(?:але|проте|однак|зате|натомість|но|однако|but|however|instead)\b)',
    re.IGNORECASE,
)
_DASH_CLAUSE_SPLIT_RE = re.compile(r'(?:[—–]+|\s+-\s+)')
_LOCAL_BOUNDARY_RE = re.compile(r'(?:[,;—–]|\s-\s)')
_LEADING_DASH_RE = re.compile(r'^\s*(?:[—–]+|-(?=\s))\s*')
_LOCAL_DISCOUNT_NEG_PREFIX_RE = re.compile(
    r'\b(?:немає|нема|нет|відсутн\w*|без|не\s+діє|не\s+діють|не\s+застосову\w*|'
    r'no|not|without|(?:don[\'’ʼ]?t|do\s+not)\s+have)'
    r'(?:\s+(?:у\s+нас|зараз|наразі|жодн\w*|ніяк\w*|додатков\w*|активн\w*|діюч\w*|any|an?))*\s*$',
    re.IGNORECASE,
)
_LOCAL_DISCOUNT_NEG_SUFFIX_RE = re.compile(
    r'\b(?:немає|нема|нет|не\s+діє|не\s+діють|не\s+активн\w*|неактивн\w*|'
    r'недійсн\w*|не\s+дійсн\w*|не\s+існу\w*|не\s+працю\w*|'
    r'неможливо\s+застосуват\w*|не\s+можна\s+застосуват\w*|'
    r'не\s+підтриму\w*|не\s+застосову\w*|не\s+передбачен\w*|відсутн\w*|'
    r'не\s+действу\w*|не\s+применя\w*|not\s+(?:available|active|valid)|'
    r'doesn[\'’ʼ]?t\s+apply|expired)\b',
    re.IGNORECASE,
)
_PROMO_MODIFIER_BRIDGE_RE = re.compile(
    r'^\s*(?:на\s+\d+(?:[.,]\d+)?\s*%\s*)?(?:знижк\w*|скидк\w*|discount)?\s*$',
    re.IGNORECASE,
)
_PROMO_NOUN_RE = re.compile(
    r'\b(?:зниж\w*|скид\w*|акці\w*|промо[\s-]?код\w*|купон\w*|promo\s*code|discount|coupon)\b',
    re.IGNORECASE,
)
_STRONG_CLAUSE_SPLIT_RE = re.compile(
    r'(?:[;—–]+|\s+-\s+|\b(?:але|проте|однак|зате|натомість|но|однако|but|however|instead)\b)',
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
        r'добавил|добавила|добавили|добавлено|положил|положила|положили|'
        r'added|placed|put)\b[^\n]{0,120}'
        r'\b(?:кошик\w*|корзин\w*|cart|basket|ящик\w*)',
        re.IGNORECASE,
    ),
    re.compile(
        r'\b(?:до\s+кошика|у\s+кошик|в\s+кошик|в\s+корзину|'
        r'(?:to|in)\s+(?:your\s+|the\s+)?(?:cart|basket))\b'
        r'[^\n]{0,80}\b(?:додав|додала|додали|додано|поклав|поклала|покладено|'
        r'добавил|добавила|добавили|добавлено|положил|положила|положили|'
        r'added|placed)\b',
        re.IGNORECASE,
    ),
    re.compile(
        r'\b(?:тепер\s+(?:у|в)\s+кошику|теперь\s+в\s+корзине|'
        r'(?:is|are)\s+now\s+in\s+(?:your\s+|the\s+)?(?:cart|basket))\b',
        re.IGNORECASE,
    ),
)
_CART_OTHER_MUTATION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r'\b(?:оновив|оновила|оновлено|видалив|видалила|видалено|прибрав|прибрала|'
        r'змінив|змінила|обновил|обновила|удалил|удалила|убрал|updated|removed)\b'
        r'[^\n]{0,100}\b(?:кошик\w*|корзин\w*|cart|basket|ящик\w*)',
        re.IGNORECASE,
    ),
)
_ORDER_CREATION_CLAIM_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r'\b(?:оформив|оформила|оформлено|оформлений|оформлена|оформлене|'
        r'створив|створила|створено|створений|створена|створене|'
        r'оформил|оформила|оформлен(?:о|а|ы)?|создал|создала|создан(?:о|а|ы)?|'
        r'placed|created)\b'
        r'[^\n]{0,80}\b(?:замовленн\w*|заказ\w*|order)\b',
        re.IGNORECASE,
    ),
    re.compile(
        r'\b(?:замовленн\w*|заказ\w*|order)\b[^\n]{0,80}\b(?:успішно\s+)?'
        r'(?:оформлено|оформлений|оформлена|оформлене|'
        r'створено|створений|створена|створене|'
        r'оформлен(?:о|а|ы)?|создан(?:о|а|ы)?|'
        r'has\s+been\s+placed|was\s+placed|is\s+confirmed)\b',
        re.IGNORECASE,
    ),
)
_TRUNCATED_DANGLING_WORD_RE = re.compile(
    r'(?:^|\s)(?:з|із|зі|у|в|та|і|й|або|на|для|до|від|без|про|чи|що|який|яка|які)\s*$',
    re.IGNORECASE,
)
_ACTION_NEGATION_RE = re.compile(
    r'\b(?:не\s+(?:додав|додала|додано|поклав|поклала|оновив|видалив|оформив|створив|змінено|оформлено|створено)|'
    r'ще\s+не|не\s+вдалос\w*|не\s+зміг|не\s+змогла|не\s+було|'
    r'не\s+(?:добавил|положил|обновил|удалил|оформил|создал)|'
    r'not\s+(?:added|placed|updated|removed|created)|'
    r'failed\s+to|could\s+not|couldn[\'’ʼ]?t|didn[\'’ʼ]?t|haven[\'’ʼ]?t|hasn[\'’ʼ]?t)\b',
    re.IGNORECASE,
)
_INTERROGATIVE_OFFER_RE = re.compile(
    r'^\s*(?:чи\s+|хочете\b|бажаєте\b|можу\b|можна\b|додати\b|оформити\b|'
    r'хотите\b|могу\b|добавить\b|оформить\b|'
    r'would\s+you\b|shall\s+i\b|want\s+me\s+to\b|can\s+i\b|did\s+you\b|have\s+you\b)',
    re.IGNORECASE,
)
_SECOND_PERSON_QUESTION_RE = re.compile(
    r'^\s*(?:ви|ти|вы|ты)\s+(?:вже\s+|уже\s+)?',
    re.IGNORECASE,
)
_ORDER_CODE_RE = re.compile(r'#?DB-[0-9A-Z]{4,}(?:-[0-9A-Z]{4})?', re.IGNORECASE)
_FACT_SIGNAL_RE = re.compile(
    rf'(?:{_NUM_PATTERN}\s*(?:грн\.?|₴|uah)|#?DB-[0-9A-Z-]+|\+380)',
    re.IGNORECASE,
)
_CYRILLIC_WORD_RE = re.compile(r'^[А-Яа-яІіЇїЄєҐґЁёʼ\'’]+$')
_CYRILLIC_2CHAR_ENDINGS = (
    'ий',
    'ій',
    'ої',
    'им',
    'их',
    'ем',
    'ом',
    'ою',
    'ею',
    'ая',
    'яя',
    'ое',
    'ее',
    'ую',
    'юю',
    'ам',
    'ям',
    'ах',
    'ях',
)
_CYRILLIC_1CHAR_VOWELS = frozenset('аяоеуюиіїє')
_TITLE_TOKEN_RE = re.compile(r'\s+|[A-Za-zА-Яа-яІіЇїЄєҐґЁё0-9ʼ\'’]+|[^\sA-Za-zА-Яа-яІіЇїЄєҐґЁё0-9ʼ\'’]+')
_APOSTROPHE_CHARS_RE = re.compile(r"['’ʼ`]")


def _to_decimal(raw: Any) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        if isinstance(raw, Decimal):
            dec = raw
        else:
            cleaned = (
                str(raw)
                .replace('\u00a0', '')
                .replace(' ', '')
                .replace(',', '.')
                .strip()
            )
            dec = Decimal(cleaned)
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
            for key in (
                'total_amount',
                'subtotal_amount',
                'estimated_order_total',
                'delivery_fee_amount',
                'free_delivery_remaining',
            ):
                amt_dec = _to_decimal(result.get(key))
                if amt_dec is not None:
                    self.cart_totals.add(amt_dec)
            promo_title = str(result.get('applied_promotion_title') or '').strip()
            disc_dec = _to_decimal(result.get('discount_amount'))
            if promo_title:
                self.active_promos.add(promo_title)
            if disc_dec is not None and disc_dec > Decimal('0.00'):
                self.active_promo_fixed_amounts.add(disc_dec)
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
                for key in ('total_amount', 'subtotal_amount', 'delivery_fee_amount'):
                    amt_dec = _to_decimal(result.get(key))
                    if amt_dec is not None:
                        self.cart_totals.add(amt_dec)
                promo_title = str(result.get('applied_promotion_title') or '').strip()
                disc_dec = _to_decimal(result.get('discount_amount'))
                if promo_title:
                    self.active_promos.add(promo_title)
                if disc_dec is not None and disc_dec > Decimal('0.00'):
                    self.active_promo_fixed_amounts.add(disc_dec)
            return

        if tool_name in (
            'check_order_status',
            'submit_complaint_or_escalate',
            'escalate_to_operator',
        ):
            total_dec = _to_decimal(result.get('total_amount'))
            if total_dec is not None:
                self.cart_totals.add(total_dec)


@dataclass(frozen=True)
class VerificationResult:
    passed: bool
    violations: tuple[str, ...]
    sanitized_text: str
    sentence_count: int


def build_turn_fact_ledger_from_db(request: Any = None) -> TurnFactLedger:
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

        if request is not None:
            from orders.services import CartService

            cart = CartService.get_cart(request)
            if cart is not None:
                cart_total = _to_decimal(cart.total_amount)
                if cart_total is not None and cart_total > Decimal('0.00'):
                    ledger.cart_totals.add(cart_total)
    except (DatabaseError, SynchronousOnlyOperation, ImportError) as exc:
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


def _build_protected_dot_mask(
    text: str,
    *,
    known_titles: Sequence[str] = (),
) -> list[bool]:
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

    for raw_title in known_titles:
        title = ' '.join(str(raw_title or '').split()).strip()
        if not title or '.' not in title:
            continue
        title_re = re.compile(re.escape(title), re.IGNORECASE)
        for match in title_re.finditer(text):
            start_i, end_i = match.start(), match.end()
            for pos in range(start_i, end_i):
                if text[pos] != '.':
                    continue
                if pos < end_i - 1:
                    mask[pos] = True
                else:
                    nxt = _next_non_space_index(text, end_i)
                    if nxt < length and (
                        text[nxt].islower()
                        or text[nxt].isdigit()
                        or text[nxt] in ',;:—–-(/«"\''
                    ):
                        mask[pos] = True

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


def _split_segment_sentences(
    segment: str,
    *,
    known_titles: Sequence[str] = (),
) -> list[str]:
    text = segment.strip()
    if not text:
        return []
    protected = _build_protected_dot_mask(text, known_titles=known_titles)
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
        sentences.extend(_split_segment_sentences(seg, known_titles=known_titles))
    return sentences


def count_sentences(
    text: str,
    *,
    known_titles: Sequence[str] = (),
) -> int:
    return len(split_sentences(text, known_titles=known_titles))


def _collapse_bullet_list_text(
    text: str,
    *,
    known_titles: Sequence[str] = (),
) -> str:
    raw_lines = [line.strip() for line in text.replace('\r\n', '\n').split('\n') if line.strip()]
    if not raw_lines:
        return text
    bullet_indices = [
        idx for idx, line in enumerate(raw_lines) if _BULLET_LINE_RE.match(line)
    ]
    if not bullet_indices:
        return text

    bullet_lines: list[str] = []
    for idx in bullet_indices:
        match = _BULLET_LINE_RE.match(raw_lines[idx])
        if match is not None:
            bullet_lines.append(match.group(1).strip())

    compact_items: list[str] = []
    for item in bullet_lines[:3]:
        item_parts = _split_segment_sentences(item, known_titles=known_titles)
        flattened = ', '.join(part.rstrip('.!?;, ') for part in item_parts if part.rstrip('.!?;, '))
        if flattened:
            compact_items.append(flattened)
    if not compact_items:
        return text
    items_joined = '; '.join(compact_items)

    first_bullet_idx = bullet_indices[0]
    before_bullets = [
        raw_lines[i] for i in range(first_bullet_idx) if i not in bullet_indices
    ]
    after_bullets = [
        raw_lines[i] for i in range(first_bullet_idx + 1, len(raw_lines)) if i not in bullet_indices
    ]

    if before_bullets and before_bullets[-1].endswith(':'):
        lead = before_bullets[-1]
        prefix_parts = before_bullets[:-1]
        list_sentence = f'{lead} {items_joined}.'
        parts = [*prefix_parts, list_sentence]
        if after_bullets:
            parts.append(after_bullets[-1])
        return ' '.join(parts)

    summary_sentence = f'{items_joined}.'
    parts = [*before_bullets, summary_sentence]
    if after_bullets:
        parts.append(after_bullets[-1])
    return ' '.join(parts)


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

    collapsed = _collapse_bullet_list_text(cleaned, known_titles=important_titles)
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


_SHORT_INFLECTABLE_NOUNS = frozenset({'сет', 'рол', 'суп', 'чай', 'сир'})


def _escape_with_apostrophes(text: str) -> str:
    parts = _APOSTROPHE_CHARS_RE.split(text)
    return r"['’ʼ]".join(re.escape(part) for part in parts)


def _cyrillic_word_pattern(word: str) -> str:
    lowered = word.lower()
    if lowered in _SHORT_INFLECTABLE_NOUNS:
        return rf'{_escape_with_apostrophes(word)}[А-Яа-яІіЇїЄєҐґЁё]{{0,2}}'
    if len(word) < 4:
        return _escape_with_apostrophes(word)
    stem = word
    min_suffix = 0
    if len(word) >= 5 and any(lowered.endswith(end) for end in _CYRILLIC_2CHAR_ENDINGS):
        stem = word[:-2]
        min_suffix = 1
    elif lowered[-1] in _CYRILLIC_1CHAR_VOWELS:
        stem = word[:-1]
        min_suffix = 1
    escaped_stem = _escape_with_apostrophes(stem)
    return rf'{escaped_stem}[А-Яа-яІіЇїЄєҐґЁё]{{{min_suffix},3}}'


@functools.lru_cache(maxsize=512)
def _build_flexible_title_pattern(canonical_title: str) -> re.Pattern[str]:
    pieces: list[str] = []
    for token in _TITLE_TOKEN_RE.findall(canonical_title):
        if token.isspace():
            pieces.append(r'\s+')
        elif _CYRILLIC_WORD_RE.fullmatch(token):
            pieces.append(_cyrillic_word_pattern(token))
        else:
            pieces.append(_escape_with_apostrophes(token))
    body = ''.join(pieces)
    return re.compile(
        rf'(?<![A-Za-zА-Яа-яІіЇїЄєҐґ0-9]){body}(?![A-Za-zА-Яа-яІіЇїЄєҐґ0-9])',
        re.IGNORECASE,
    )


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
        pattern = _build_flexible_title_pattern(canonical_title)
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
        for pattern in _DISCOUNT_FIXED_PATTERNS:
            for m in pattern.finditer(text):
                dec = _to_decimal(m.group('amt'))
                if dec is not None and dec > Decimal('0.00'):
                    allowed_fixed.add(dec)
        for m in _PROMO_CODE_TOKEN_RE.finditer(text):
            allowed_codes.add(m.group(0).upper())

    return allowed_percents, allowed_fixed, allowed_codes


def _format_corrected_price(expected_price: Decimal) -> str:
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


def _find_sentence_start_before(
    text: str,
    pos: int,
    protected_dots: Sequence[bool],
) -> int:
    for idx in range(min(pos, len(text)) - 1, -1, -1):
        ch = text[idx]
        if ch == '\n':
            return idx + 1
        if ch in '.!?…' and not protected_dots[idx]:
            return idx + 1
    return 0


def _ranges_overlap(start_a: int, end_a: int, ranges: Sequence[tuple[int, int]]) -> bool:
    return any(start_a < end_b and start_b < end_a for start_b, end_b in ranges)


def _check_and_fix_prices(
    text: str,
    spans: list[_TitleSpan],
    ledger: TurnFactLedger,
    *,
    allowed_percents: set[Decimal] = frozenset(),
    allowed_fixed: set[Decimal] = frozenset(),
    known_titles: Sequence[str] = (),
) -> tuple[str, list[str]]:
    if not spans:
        return text, []

    protected_dots = _build_protected_dot_mask(text, known_titles=known_titles)
    violations: list[str] = []
    replacements: list[tuple[int, int, str]] = []
    claimed_price_ranges: list[tuple[int, int]] = []
    sentence_had_individual_price: set[tuple[int, int]] = set()

    span_sentence_bounds: list[tuple[int, int]] = [
        (
            _find_sentence_start_before(text, sp.start, protected_dots),
            _find_sentence_end_after(text, sp.end, protected_dots),
        )
        for sp in spans
    ]

    for idx, span in enumerate(spans):
        if not span.is_available or span.expected_price is None:
            continue
        expected_price = span.expected_price
        title_cf = span.canonical_title.casefold()
        valid_unit_prices: set[Decimal] = {expected_price}
        valid_unit_prices.update(ledger.option_price_totals.get(title_cf, set()))

        prefix_start = max(span_sentence_bounds[idx][0], span.start - 36)
        prefix_window = text[prefix_start : span.start]
        left_match = _PRICE_BEFORE_DISH_RE.search(prefix_window)
        if left_match is not None:
            raw_num = left_match.group('num')
            abs_start = prefix_start + left_match.start('num')
            abs_end = prefix_start + left_match.end('num')
            claimed_price_ranges.append((abs_start, abs_end))
            mentioned_dec = _to_decimal(raw_num)
            if mentioned_dec is not None and mentioned_dec not in valid_unit_prices:
                violations.append(
                    f'price_mismatch:{span.canonical_title}:{mentioned_dec:.2f}!={expected_price:.2f}'
                )
                replacements.append(
                    (abs_start, abs_end, _format_corrected_price(expected_price))
                )

    for idx, span in enumerate(spans):
        if not span.is_available or span.expected_price is None:
            continue
        expected_price = span.expected_price
        title_cf = span.canonical_title.casefold()
        valid_unit_prices = {expected_price}
        valid_unit_prices.update(ledger.option_price_totals.get(title_cf, set()))

        sent_start, sentence_end = span_sentence_bounds[idx]
        prefix_start = max(sent_start, span.start - 36)
        prefix_window = text[prefix_start : span.start]
        next_dish_start = spans[idx + 1].start if idx + 1 < len(spans) else len(text)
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

        sent_available_spans = [
            sp
            for sp_idx, sp in enumerate(spans)
            if span_sentence_bounds[sp_idx] == (sent_start, sentence_end)
            and sp.is_available
            and sp.expected_price is not None
        ]
        is_last_available_in_sentence = bool(
            sent_available_spans and sent_available_spans[-1] == span
        )
        span_pos_in_sentence = (
            sent_available_spans.index(span) if span in sent_available_spans else -1
        )
        all_dishes_sum: Decimal | None = None
        if len(sent_available_spans) >= 2 and is_last_available_in_sentence:
            all_dishes_sum = sum(
                (sp.expected_price for sp in sent_available_spans if sp.expected_price is not None),
                Decimal('0.00'),
            ).quantize(_CENT, rounding=ROUND_HALF_UP)

        contiguous_combo_sums: set[Decimal] = set()
        if span_pos_in_sentence >= 1:
            for group_len in (2, 3):
                start_group = span_pos_in_sentence - group_len + 1
                if start_group >= 0:
                    group_slice = sent_available_spans[start_group : span_pos_in_sentence + 1]
                    group_sum = sum(
                        (sp.expected_price for sp in group_slice if sp.expected_price is not None),
                        Decimal('0.00'),
                    ).quantize(_CENT, rounding=ROUND_HALF_UP)
                    contiguous_combo_sums.add(group_sum)

        for pm in _PRICE_AFTER_RE.finditer(right_window):
            num_group = 'num' if pm.group('num') is not None else 'num_sym'
            abs_start = span.end + pm.start(num_group)
            abs_end = span.end + pm.end(num_group)
            if _ranges_overlap(abs_start, abs_end, claimed_price_ranges):
                continue

            between = right_window[: pm.start()]
            if _NON_DISH_PRICE_TAIL_RE.search(between):
                continue
            if _GIFT_PREFIX_RE.search(prefix_window) and re.search(
                r'(?:від|от|понад|from|over|above)\s*$',
                between,
                re.IGNORECASE,
            ):
                continue

            raw_num = pm.group(num_group)
            mentioned_dec = _to_decimal(raw_num)
            if mentioned_dec is None:
                continue

            effective_valid = set(valid_prices)
            if _DISCOUNT_MENTION_IN_BETWEEN_RE.search(between):
                for unit_p in valid_prices:
                    for pct in allowed_percents:
                        discounted = (
                            unit_p * (Decimal('100') - pct) / Decimal('100')
                        ).quantize(_CENT, rounding=ROUND_HALF_UP)
                        effective_valid.add(discounted)
                    for fixed_amt in allowed_fixed:
                        discounted = max(
                            Decimal('0.00'),
                            (unit_p - fixed_amt).quantize(_CENT, rounding=ROUND_HALF_UP),
                        )
                        effective_valid.add(discounted)

            if mentioned_dec in effective_valid:
                claimed_price_ranges.append((abs_start, abs_end))
                if not is_last_available_in_sentence:
                    sentence_had_individual_price.add((sent_start, sentence_end))
                continue

            is_explicit_total_between = bool(_EXPLICIT_TOTAL_BETWEEN_RE.search(between))
            if mentioned_dec in contiguous_combo_sums and (
                is_explicit_total_between
                or (sent_start, sentence_end) in sentence_had_individual_price
            ):
                claimed_price_ranges.append((abs_start, abs_end))
                continue
            can_be_sentence_sum = all_dishes_sum is not None and (
                (sent_start, sentence_end) not in sentence_had_individual_price
                or is_explicit_total_between
            )
            if can_be_sentence_sum and all_dishes_sum is not None:
                allowed_sums = {all_dishes_sum}
                if _DISCOUNT_MENTION_IN_BETWEEN_RE.search(between):
                    for pct in allowed_percents:
                        allowed_sums.add(
                            (all_dishes_sum * (Decimal('100') - pct) / Decimal('100')).quantize(
                                _CENT, rounding=ROUND_HALF_UP
                            )
                        )
                    for fixed_amt in allowed_fixed:
                        allowed_sums.add(
                            max(
                                Decimal('0.00'),
                                (all_dishes_sum - fixed_amt).quantize(
                                    _CENT, rounding=ROUND_HALF_UP
                                ),
                            )
                        )
                if mentioned_dec in allowed_sums:
                    claimed_price_ranges.append((abs_start, abs_end))
                    continue

            sentence_prefix = text[sent_start:abs_start]
            if mentioned_dec in ledger.cart_totals and _CART_OR_TOTAL_PREFIX_RE.search(
                sentence_prefix
            ):
                claimed_price_ranges.append((abs_start, abs_end))
                continue

            claimed_price_ranges.append((abs_start, abs_end))
            if not is_last_available_in_sentence:
                sentence_had_individual_price.add((sent_start, sentence_end))
            replacement_target = (
                all_dishes_sum
                if can_be_sentence_sum
                and all_dishes_sum is not None
                and _CART_OR_TOTAL_PREFIX_RE.search(sentence_prefix)
                else expected_price
            )
            violations.append(
                f'price_mismatch:{span.canonical_title}:{mentioned_dec:.2f}!={replacement_target:.2f}'
            )
            replacements.append(
                (abs_start, abs_end, _format_corrected_price(replacement_target))
            )

    if not replacements:
        return text, violations

    updated = text
    for rep_start, rep_end, rep_val in sorted(replacements, key=lambda r: r[0], reverse=True):
        updated = updated[:rep_start] + rep_val + updated[rep_end:]
    return updated, violations


def _split_strong_clauses(sentence: str) -> list[str]:
    return [part.strip() for part in _STRONG_CLAUSE_SPLIT_RE.split(sentence) if part.strip()]


def _split_contrast_clauses(sentence: str) -> list[str]:
    return [part.strip() for part in _CONTRAST_CLAUSE_SPLIT_RE.split(sentence) if part.strip()]


def _is_discount_match_negated(clause: str, start: int, end: int) -> bool:
    before_raw = clause[:start]
    last_boundary_end = 0
    for b_match in _LOCAL_BOUNDARY_RE.finditer(before_raw):
        last_boundary_end = b_match.end()
    local_before = before_raw[last_boundary_end:][-60:]
    if _LOCAL_DISCOUNT_NEG_PREFIX_RE.search(local_before):
        return True

    after_raw = clause[end : end + 70]
    after_trimmed = _LEADING_DASH_RE.sub('', after_raw, count=1)
    cut_match = _LOCAL_BOUNDARY_RE.search(after_trimmed)
    local_after = (
        after_trimmed[: cut_match.start()] if cut_match is not None else after_trimmed
    )
    neg_match = _LOCAL_DISCOUNT_NEG_SUFFIX_RE.search(local_after)
    if neg_match is not None:
        between_match_and_neg = local_after[: neg_match.start()]
        if not _PROMO_NOUN_RE.search(between_match_and_neg) or _PROMO_MODIFIER_BRIDGE_RE.match(
            between_match_and_neg
        ):
            return True

    return False


def _check_sentence_discounts(
    sentence: str,
    allowed_percents: set[Decimal],
    allowed_fixed: set[Decimal],
    allowed_codes: set[str],
    active_promos: set[str],
) -> list[str]:
    found: list[str] = []
    active_promos_joined_cf = ' '.join(active_promos).casefold()

    for clause in _split_contrast_clauses(sentence):
        clause_found: list[str] = []
        for pattern in _DISCOUNT_PERCENT_PATTERNS:
            for match in pattern.finditer(clause):
                if _is_discount_match_negated(clause, match.start(), match.end()):
                    continue
                pct_dec = _to_decimal(match.group('pct'))
                if pct_dec is not None and pct_dec > Decimal('0.00') and pct_dec not in allowed_percents:
                    pct_label = format(pct_dec, 'f').rstrip('0').rstrip('.')
                    tag = f'invalid_discount:percent:{pct_label}'
                    if tag not in clause_found:
                        clause_found.append(tag)

        for pattern in _DISCOUNT_FIXED_PATTERNS:
            for match in pattern.finditer(clause):
                if _is_discount_match_negated(clause, match.start(), match.end()):
                    continue
                amt_dec = _to_decimal(match.group('amt'))
                if amt_dec is not None and amt_dec > Decimal('0.00') and amt_dec not in allowed_fixed:
                    tag = f'invalid_discount:fixed:{amt_dec:.2f}'
                    if tag not in clause_found:
                        clause_found.append(tag)

        for match in _PROMO_CODE_MENTION_RE.finditer(clause):
            if _is_discount_match_negated(clause, match.start(), match.end()):
                continue
            code = match.group('code').strip('.,!?:;»"\'()')
            if not code or code.casefold() in _PROMO_CODE_STOPWORDS:
                continue
            if code.upper() not in allowed_codes and code.casefold() not in active_promos_joined_cf:
                tag = f'invalid_promo_code:{code}'
                if tag not in clause_found:
                    clause_found.append(tag)

        if (
            not clause_found
            and not active_promos
            and not allowed_percents
            and not allowed_fixed
        ):
            for match in _BLANKET_DISCOUNT_CLAIM_RE.finditer(clause):
                if not _is_discount_match_negated(clause, match.start(), match.end()):
                    clause_found.append('invalid_discount:no_active_promos')
                    break

        for tag in clause_found:
            if tag not in found:
                found.append(tag)

    return found


def _split_stoplist_subclauses(
    clause: str,
    ledger: TurnFactLedger,
) -> list[str]:
    parts = [part.strip() for part in _DASH_CLAUSE_SPLIT_RE.split(clause) if part.strip()]
    if len(parts) <= 1:
        return [clause]

    merged: list[str] = [parts[0]]
    for part in parts[1:]:
        prev = merged[-1]
        prev_has_unavail = bool(_UNAVAILABLE_STATEMENT_RE.search(prev))
        part_has_dish = bool(
            _find_dish_title_spans(
                part,
                ledger.fetched_titles,
                ledger.unavailable_titles,
            )
        )
        if prev_has_unavail or part_has_dish:
            merged.append(part)
        else:
            merged[-1] = f'{prev} — {part}'
    return merged


def _check_sentence_stoplist(
    sentence: str,
    ledger: TurnFactLedger,
) -> list[str]:
    bad_titles: list[str] = []
    for contrast_clause in _split_contrast_clauses(sentence):
        for clause in _split_stoplist_subclauses(contrast_clause, ledger):
            if _UNAVAILABLE_STATEMENT_RE.search(clause):
                continue
            clause_spans = _find_dish_title_spans(
                clause,
                ledger.fetched_titles,
                ledger.unavailable_titles,
            )
            for sp in clause_spans:
                if not sp.is_available and sp.canonical_title not in bad_titles:
                    bad_titles.append(sp.canonical_title)
    return bad_titles


def _drop_dangling_headers(
    kept_entries: list[tuple[int, str]],
    total_sentences: int,
) -> list[str]:
    if not kept_entries or len(kept_entries) == total_sentences:
        return [sent for _, sent in kept_entries]

    filtered: list[tuple[int, str]] = []
    for pos, (orig_idx, sent) in enumerate(kept_entries):
        if sent.rstrip().endswith(':'):
            next_orig_idx = (
                kept_entries[pos + 1][0] if pos + 1 < len(kept_entries) else total_sentences
            )
            next_sent = kept_entries[pos + 1][1] if pos + 1 < len(kept_entries) else ''
            had_dropped_after = next_orig_idx > orig_idx + 1
            next_is_bullet = bool(next_sent and _BULLET_LINE_RE.match(next_sent))
            if had_dropped_after and not next_is_bullet:
                continue
        filtered.append((orig_idx, sent))
    return [sent for _, sent in filtered]


def _check_sentence_action_claims(
    sentence: str,
    ledger: TurnFactLedger,
) -> list[str]:
    stripped = sentence.strip()
    if not stripped:
        return []

    found: list[str] = []
    for clause in _split_strong_clauses(stripped):
        if _INTERROGATIVE_OFFER_RE.search(clause):
            continue
        if clause.endswith('?') and _SECOND_PERSON_QUESTION_RE.search(clause):
            continue
        if _ACTION_NEGATION_RE.search(clause):
            continue

        if not ledger.has_add_to_cart and 'unverified_cart_add' not in found:
            for pattern in _CART_ADD_CLAIM_PATTERNS:
                if pattern.search(clause):
                    found.append('unverified_cart_add')
                    break

        if (
            not ledger.cart_mutated
            and 'unverified_cart_add' not in found
            and 'unverified_cart_mutation' not in found
        ):
            for pattern in _CART_OTHER_MUTATION_PATTERNS:
                if pattern.search(clause):
                    found.append('unverified_cart_mutation')
                    break

        if not ledger.order_created_number and 'unverified_order_creation' not in found:
            for pattern in _ORDER_CREATION_CLAIM_PATTERNS:
                if pattern.search(clause):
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
        allowed_percents, allowed_fixed, allowed_codes = _extract_allowed_promo_facts(ledger)

        spans = _find_dish_title_spans(
            raw,
            ledger.fetched_titles,
            ledger.unavailable_titles,
        )
        working_text, price_violations = _check_and_fix_prices(
            raw,
            spans,
            ledger,
            allowed_percents=allowed_percents,
            allowed_fixed=allowed_fixed,
            known_titles=known_titles,
        )
        all_violations.extend(price_violations)

        raw_sentences = split_sentences(raw, known_titles=known_titles)
        working_sentences = split_sentences(working_text, known_titles=known_titles)

        kept_entries: list[tuple[int, str]] = []
        removed_stoplist_titles: list[str] = []
        had_discount_violation = False
        had_cart_violation = False
        had_order_violation = False

        for idx, sentence in enumerate(working_sentences):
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

            stoplist_hits = _check_sentence_stoplist(sentence, ledger)
            if stoplist_hits:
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
                kept_entries.append((idx, sentence))

        if len(raw_sentences) > effective_max:
            all_violations.append(
                f'max_sentences_exceeded:{len(raw_sentences)}>{effective_max}'
            )

        if raw.count('**') % 2 == 1 or _TRUNCATED_DANGLING_WORD_RE.search(raw):
            all_violations.append('truncated_response')

        deduped_violations = tuple(dict.fromkeys(all_violations))
        if not deduped_violations:
            return VerificationResult(
                passed=True,
                violations=(),
                sanitized_text=raw,
                sentence_count=len(raw_sentences),
            )

        safe_sentences = _drop_dangling_headers(kept_entries, len(working_sentences))

        if len(kept_entries) == len(working_sentences):
            rebuilt = working_text
        elif safe_sentences:
            has_bullets = any(_BULLET_LINE_RE.match(s) for s in safe_sentences)
            rebuilt = ('\n' if has_bullets else ' ').join(safe_sentences).strip()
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

        if any(_BULLET_LINE_RE.match(line.strip()) for line in rebuilt.splitlines() if line.strip()):
            rebuilt = _collapse_bullet_list_text(rebuilt, known_titles=known_titles)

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
            f'Збережи мову клієнта. Перепиши відповідь суворо не більше ніж у {effective_max} '
            'короткі речення без маркованих списків, використовуючи виключно точні ціни та '
            'активні акції з БД, без пропозицій страв зі стоп-листа і без вигаданих дій із '
            'кошиком чи замовленням.'
        )
