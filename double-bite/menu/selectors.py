import json
import logging
import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

from config.constants import DEFAULT_FREE_DELIVERY_THRESHOLD
from django.conf import settings
from django.core.exceptions import SynchronousOnlyOperation
from django.db import DatabaseError, connection
from django.db.models import Prefetch, Q, QuerySet, TextField
from django.db.models.functions import Cast
from django.templatetags.static import static
from django.utils import timezone

from .models import (
    VALID_ALLERGEN_CODES,
    AllergenCode,
    Category,
    Dish,
    Promotion,
    PromoType,
)

logger = logging.getLogger('menu')

_CENT = Decimal('0.01')
PROMOTIONS_CATEGORY_SLUG = 'promotions'

_ALLERGEN_EXACT_EN_ALIASES: dict[str, str] = {
    'sesame': AllergenCode.SESAME,
    'tahini': AllergenCode.SESAME,
    'gluten': AllergenCode.GLUTEN,
    'wheat': AllergenCode.GLUTEN,
    'lactose': AllergenCode.LACTOSE,
    'milk': AllergenCode.LACTOSE,
    'dairy': AllergenCode.LACTOSE,
    'nuts': AllergenCode.NUTS,
    'nut': AllergenCode.NUTS,
    'almond': AllergenCode.NUTS,
    'almonds': AllergenCode.NUTS,
    'pistachio': AllergenCode.NUTS,
    'pistachios': AllergenCode.NUTS,
    'hazelnut': AllergenCode.NUTS,
    'hazelnuts': AllergenCode.NUTS,
    'walnut': AllergenCode.NUTS,
    'walnuts': AllergenCode.NUTS,
    'cashew': AllergenCode.NUTS,
    'cashews': AllergenCode.NUTS,
    'pecan': AllergenCode.NUTS,
    'pecans': AllergenCode.NUTS,
    'peanuts': AllergenCode.PEANUTS,
    'peanut': AllergenCode.PEANUTS,
    'fish': AllergenCode.FISH,
    'crustaceans': AllergenCode.CRUSTACEANS,
    'crustacean': AllergenCode.CRUSTACEANS,
    'shellfish': AllergenCode.CRUSTACEANS,
    'shrimp': AllergenCode.CRUSTACEANS,
    'shrimps': AllergenCode.CRUSTACEANS,
    'prawn': AllergenCode.CRUSTACEANS,
    'prawns': AllergenCode.CRUSTACEANS,
    'crab': AllergenCode.CRUSTACEANS,
    'crabs': AllergenCode.CRUSTACEANS,
    'lobster': AllergenCode.CRUSTACEANS,
    'soy': AllergenCode.SOY,
    'soya': AllergenCode.SOY,
    'tofu': AllergenCode.SOY,
    'eggs': AllergenCode.EGGS,
    'egg': AllergenCode.EGGS,
    'mustard': AllergenCode.MUSTARD,
    'celery': AllergenCode.CELERY,
}

_ALLERGEN_PREFIX_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (AllergenCode.PEANUTS, ('арахіс', 'арахис', 'peanut')),
    (AllergenCode.SESAME, ('кунжут', 'сезам', 'тахіні', 'тахини', 'sesame')),
    (AllergenCode.GLUTEN, ('глютен', 'пшениц', 'вівсянк', 'gluten')),
    (AllergenCode.LACTOSE, ('лактоз', 'молок', 'молочн', 'lactose')),
    (
        AllergenCode.NUTS,
        (
            'горіх',
            'орех',
            'фісташ',
            'фисташ',
            'мигдал',
            'миндал',
            'пекан',
            'кешʼю',
            "кеш'ю",
            'кеш’ю',
            'кешю',
            'фундук',
            'волоськ',
            'грецк',
        ),
    ),
    (AllergenCode.FISH, ('риб', 'рыб')),
    (
        AllergenCode.CRUSTACEANS,
        (
            'ракоподібн',
            'ракообразн',
            'кревет',
            'краб',
            'лобстер',
            'омар',
            'лангустин',
            'crustacean',
        ),
    ),
    (AllergenCode.SOY, ('соєв', 'соев', 'соя', 'сою', 'сої', 'сои', 'соєю', 'соей', 'тофу', 'едамаме')),
    (AllergenCode.EGGS, ('яйц', 'яєч', 'яєц', 'яиц', 'яич')),
    (AllergenCode.MUSTARD, ('гірчиц', 'горчиц', 'mustard')),
    (AllergenCode.CELERY, ('селер', 'сельдере', 'celery')),
)

_ALLERGEN_SQL_TEXT_TERMS: dict[str, tuple[str, ...]] = {
    AllergenCode.SESAME: ('кунжут', 'сезам', 'тахіні', 'тахини', 'sesame', 'tahini'),
    AllergenCode.GLUTEN: ('глютен', 'пшениц', 'вівсянк', 'gluten', 'wheat'),
    AllergenCode.LACTOSE: ('лактоз', 'молок', 'молочн', 'lactose', 'milk', 'dairy'),
    AllergenCode.NUTS: (
        'горіх',
        'орех',
        'фісташ',
        'фисташ',
        'мигдал',
        'миндал',
        'фундук',
        'пекан',
        'кешʼю',
        "кеш'ю",
        'кеш’ю',
        'кешю',
        'волоськ',
        'грецк',
        'almond',
        'pistachio',
        'hazelnut',
        'walnut',
        'cashew',
    ),
    AllergenCode.PEANUTS: ('арахіс', 'арахис', 'peanut'),
    AllergenCode.FISH: ('риб', 'рыб', 'fish'),
    AllergenCode.CRUSTACEANS: (
        'ракоподібн',
        'ракообразн',
        'кревет',
        'краб',
        'crustacean',
        'shrimp',
        'crab',
    ),
    AllergenCode.SOY: ('соя', 'соєв', 'соев', 'soy'),
    AllergenCode.EGGS: ('яйц', 'яєч', 'яєц', 'яиц', 'яич', 'egg'),
    AllergenCode.MUSTARD: ('гірчиц', 'горчиц', 'mustard'),
    AllergenCode.CELERY: ('селер', 'сельдере', 'celery'),
}

_SEAFOOD_PREFIXES: tuple[str, ...] = ('морепродукт', 'seafood')
_SEAFOOD_SQL_TEXT_TERMS: tuple[str, ...] = ('морепродукт', 'молюск', 'кревет', 'краб', 'гребін')

_LEADING_NEGATION_RE = re.compile(r'^(?:без|without|no)\s+', re.IGNORECASE)
_ALLERGEN_SPLIT_RE = re.compile(r'[,;]+')
_PREGNANCY_PHRASE_RE = re.compile(
    r'(?P<neg>(?:^|[\s,;(/])(?:не|not)\s+)?'
    r'(?:(?:^|[\s,;(/])(?:для|for)\s+)?'
    r'(?:вагітн[а-яіїєґ]*|беремен[а-яё]*|pregnan[a-z]*(?:\s+(?:women|woman|safe))?)',
    re.IGNORECASE,
)
_COMPOUND_ALLERGEN_FREE_RE = re.compile(
    r'\b(?P<word>безглютен[а-яіїєґё]*|безлактоз[а-яіїєґё]*|gluten[\s-]free|lactose[\s-]free|dairy[\s-]free|sesame[\s-]free|nut[\s-]free|peanut[\s-]free|egg[\s-]free|soy[\s-]free)\b',
    re.IGNORECASE,
)
_NEGATION_START_RE = re.compile(
    r'(?:^|(?<=[\s,;(/]))(?:без|without|no)\s+',
    re.IGNORECASE,
)
_RAW_FISH_PREFIX_RE = re.compile(
    r'^(?:(?:сиро[їй]|сырой)\s+(?:риб[а-яіїєґ]*|рыб[а-яё]*)|raw\s+fish)\b',
    re.IGNORECASE,
)
_CLAUSE_WORD_RE = re.compile(r"^[0-9a-zа-яіїєґёъыэʼ'`-]+", re.IGNORECASE)
_CLAUSE_SEP_RE = re.compile(
    r'^(?P<sep>\s*,\s*|\s+(?:та|і|и|and)\s+)(?P<neg>(?:без|without|no)\s+)?',
    re.IGNORECASE,
)
_NEGATION_STOP_WORDS = frozenset({
    'але',
    'но',
    'проте',
    'однак',
    'but',
    'з',
    'із',
    'зі',
    'с',
    'со',
    'with',
    'для',
    'for',
    'не',
    'not',
    'на',
    'у',
    'в',
    'до',
    'від',
    'от',
    'по',
    'про',
    'під',
    'под',
    'in',
    'on',
    'at',
    'under',
})


@dataclass(frozen=True)
class ParsedDishQueryConstraints:
    cleaned_query: str
    safe_for_pregnancy: bool | None
    exclude_raw_fish: bool
    exclude_allergens: tuple[str, ...]


def resolve_allergen_code(raw: str) -> str | None:
    raw_str = str(raw or '').strip()
    if not raw_str or ',' in raw_str or ';' in raw_str:
        return None
    cleaned = _LEADING_NEGATION_RE.sub('', raw_str.casefold()).strip()
    if not cleaned:
        return None
    if cleaned in VALID_ALLERGEN_CODES:
        return cleaned
    if cleaned in _ALLERGEN_EXACT_EN_ALIASES:
        return _ALLERGEN_EXACT_EN_ALIASES[cleaned]
    for code, prefixes in _ALLERGEN_PREFIX_RULES:
        for prefix in prefixes:
            if cleaned == prefix or cleaned.startswith(prefix):
                return code
    return None


def resolve_allergen_exclusion_filters(
    exclude_allergens: Sequence[str] | None,
) -> tuple[set[str], set[str]]:
    codes: set[str] = set()
    text_terms: set[str] = set()
    if not exclude_allergens:
        return codes, text_terms
    for raw in exclude_allergens:
        for segment in _ALLERGEN_SPLIT_RE.split(str(raw or '')):
            cleaned = _LEADING_NEGATION_RE.sub('', segment.strip()).strip()
            if not cleaned:
                continue
            lowered = cleaned.casefold()
            if any(lowered.startswith(prefix) for prefix in _SEAFOOD_PREFIXES):
                codes.add(AllergenCode.CRUSTACEANS)
                text_terms.update(_ALLERGEN_SQL_TEXT_TERMS.get(AllergenCode.CRUSTACEANS, ()))
                text_terms.update(_SEAFOOD_SQL_TEXT_TERMS)
                continue
            code = resolve_allergen_code(cleaned)
            if code is not None:
                codes.add(code)
                text_terms.update(_ALLERGEN_SQL_TEXT_TERMS.get(code, ()))
            else:
                text_terms.add(cleaned)
    return codes, text_terms


def _resolve_compound_free_allergen(word: str) -> str | None:
    lowered = word.casefold()
    if lowered.startswith('безглютен') or lowered.startswith('gluten'):
        return AllergenCode.GLUTEN
    if lowered.startswith('безлактоз') or lowered.startswith('lactose') or lowered.startswith('dairy'):
        return AllergenCode.LACTOSE
    if lowered.startswith('sesame'):
        return AllergenCode.SESAME
    if lowered.startswith('peanut'):
        return AllergenCode.PEANUTS
    if lowered.startswith('nut'):
        return AllergenCode.NUTS
    if lowered.startswith('egg'):
        return AllergenCode.EGGS
    if lowered.startswith('soy'):
        return AllergenCode.SOY
    return None


def _consume_negated_item(text: str, pos: int) -> tuple[str | None, int, bool]:
    raw_fish_match = _RAW_FISH_PREFIX_RE.match(text[pos:])
    if raw_fish_match:
        return raw_fish_match.group(0), pos + raw_fish_match.end(), True
    word_match = _CLAUSE_WORD_RE.match(text[pos:])
    if not word_match:
        return None, pos, False
    word = word_match.group(0)
    if word.casefold() in _NEGATION_STOP_WORDS:
        return None, pos, False
    return word, pos + word_match.end(), False


def _strip_negated_allergen_clauses(
    text: str,
) -> tuple[str, set[str], bool]:
    excluded_codes: set[str] = set()
    exclude_raw_fish = False
    out_parts: list[str] = []
    cursor = 0
    length = len(text)

    while cursor < length:
        start_match = _NEGATION_START_RE.search(text, cursor)
        if not start_match:
            out_parts.append(text[cursor:])
            break

        clause_start = start_match.start()
        pos = start_match.end()
        first_item, next_pos, is_raw_fish = _consume_negated_item(text, pos)
        if first_item is None:
            out_parts.append(text[cursor : start_match.end()])
            cursor = start_match.end()
            continue

        clause_codes: set[str] = set()
        clause_raw_fish = False
        if is_raw_fish:
            clause_raw_fish = True
        else:
            code = resolve_allergen_code(first_item)
            if code is not None:
                clause_codes.add(code)
            elif any(first_item.casefold().startswith(p) for p in _SEAFOOD_PREFIXES):
                clause_codes.add(AllergenCode.CRUSTACEANS)

        pos = next_pos
        while pos < length:
            sep_match = _CLAUSE_SEP_RE.match(text[pos:])
            if not sep_match:
                break
            after_sep = pos + sep_match.end()
            has_explicit_neg = bool(sep_match.group('neg'))
            is_comma_sep = ',' in sep_match.group('sep')
            item, item_end, item_is_raw_fish = _consume_negated_item(text, after_sep)
            if item is None:
                break
            item_code = None if item_is_raw_fish else resolve_allergen_code(item)
            item_is_seafood = (
                not item_is_raw_fish
                and item_code is None
                and any(item.casefold().startswith(p) for p in _SEAFOOD_PREFIXES)
            )
            if is_comma_sep and not (
                has_explicit_neg or item_is_raw_fish or item_code is not None or item_is_seafood
            ):
                break
            if item_is_raw_fish:
                clause_raw_fish = True
            elif item_code is not None:
                clause_codes.add(item_code)
            elif item_is_seafood:
                clause_codes.add(AllergenCode.CRUSTACEANS)
            pos = item_end

        if clause_codes or clause_raw_fish:
            excluded_codes.update(clause_codes)
            exclude_raw_fish = exclude_raw_fish or clause_raw_fish
            out_parts.append(text[cursor:clause_start])
            out_parts.append(' ')
            cursor = pos
        else:
            out_parts.append(text[cursor:pos])
            cursor = pos

    return ''.join(out_parts), excluded_codes, exclude_raw_fish


def extract_query_safety_constraints(query: str) -> ParsedDishQueryConstraints:
    text = str(query or '').strip()
    if not text:
        return ParsedDishQueryConstraints(
            cleaned_query='',
            safe_for_pregnancy=None,
            exclude_raw_fish=False,
            exclude_allergens=(),
        )

    safe_for_pregnancy: bool | None = None
    excluded_codes: set[str] = set()
    working = text

    def _replace_pregnancy(match: re.Match[str]) -> str:
        nonlocal safe_for_pregnancy
        if match.group('neg'):
            return match.group(0)
        safe_for_pregnancy = True
        return ' '

    working = _PREGNANCY_PHRASE_RE.sub(_replace_pregnancy, working)

    def _replace_compound(match: re.Match[str]) -> str:
        code = _resolve_compound_free_allergen(match.group('word'))
        if code is not None:
            excluded_codes.add(code)
            return ' '
        return match.group(0)

    working = _COMPOUND_ALLERGEN_FREE_RE.sub(_replace_compound, working)

    working, clause_codes, exclude_raw_fish = _strip_negated_allergen_clauses(working)
    excluded_codes.update(clause_codes)

    cleaned_query = re.sub(r'\s+([,;])', r'\1', working)
    cleaned_query = ' '.join(cleaned_query.strip(' ,;()/-').split())
    return ParsedDishQueryConstraints(
        cleaned_query=cleaned_query,
        safe_for_pregnancy=safe_for_pregnancy,
        exclude_raw_fish=exclude_raw_fish,
        exclude_allergens=tuple(sorted(excluded_codes)),
    )


def _sqlite_text_variants(term: str) -> set[str]:
    return {
        term,
        term.lower(),
        term.capitalize(),
        term.upper(),
    }


def _build_allergens_text_q(term: str) -> Q:
    if connection.vendor == 'sqlite' and not term.isascii():
        q_filter = Q()
        for variant in _sqlite_text_variants(term):
            q_filter |= Q(allergens__icontains=variant)
        return q_filter
    return Q(allergens__icontains=term)


def _showcase_static_url(filename: str) -> str:
    relative_path = f'images/showcase/{filename}'
    try:
        return static(relative_path)
    except ValueError:
        static_url = getattr(settings, 'STATIC_URL', '/static/') or '/static/'
        if not static_url.startswith('/'):
            static_url = f'/{static_url}'
        return f'{static_url.rstrip("/")}/{relative_path}'


DEFAULT_HERO_DISHES: list[dict[str, Any]] = [
    {
        'id': None,
        'title': 'Truffle Wagyu Burger',
        'subtitle': 'Бріош · Мармурова яловичина · Трюфельний айолі',
        'tag': '01 · HAUTE BURGER',
        'badge': 'ФЛАГМАНСЬКА СТРАВА',
        'description': (
            'Фірмовий бургер з витриманою мармуровою яловичиною сухого визрівання, '
            'соусом з чорного трюфеля, карамелізованою цибулею та вершковим чедером '
            'у свіжоспеченій булочці бріош.'
        ),
        'taste_notes': (
            'Насичений умамі, земляні ноти чорного трюфеля, соковита мармурова текстура'
        ),
        'price': '485',
        'weight_grams': 380,
        'calories': 680,
        'prep_time': '15 хв',
        'image': _showcase_static_url('photo-1568901346375-23c9450c58cd.webp'),
        'bg_watermark': 'HAUTE BURGER',
    },
    {
        'id': None,
        'title': 'Quattro Formaggi al Tartufo',
        'subtitle': 'Горгонзола · Fior di Latte · Пармезан 24 міс. · Трюфельний мед',
        'tag': '02 · NEAPOLITAN PIZZA',
        'badge': '48H FERMENTATION',
        'description': (
            'Біла неаполітанська піца на повітряному тісті 48-годинної холодної '
            'ферментації з чотирма витриманими сирами та акацієвим медом з білим трюфелем.'
        ),
        'taste_notes': (
            'Вершково-пікантний контраст, медово-трюфельний посмак, хрусткий бортик'
        ),
        'price': '420',
        'weight_grams': 460,
        'calories': 820,
        'prep_time': '12 хв',
        'image': _showcase_static_url('photo-1513104890138-7c749659a591.webp'),
        'bg_watermark': 'NEAPOLITAN PIZZA',
    },
    {
        'id': None,
        'title': 'Wild Salmon & Avocado Bowl',
        'subtitle': 'Норвезький лосось · Авокадо Hass · Кіноа · Едамаме',
        'tag': '03 · FRESH BOWL',
        'badge': 'HEALTHY FLOW',
        'description': (
            'Збалансований боул з охолодженим норвезьким лососем, стиглим кремовим '
            'авокадо Hass, органічною кіноа, бобами едамаме та цитрусово-кунжутною заправкою.'
        ),
        'taste_notes': (
            'Свіжий океанічний смак, оксамитова ніжність авокадо, хрусткі нутрієнти'
        ),
        'price': '390',
        'weight_grams': 340,
        'calories': 420,
        'prep_time': '10 хв',
        'image': _showcase_static_url('photo-1546069901-ba9599a7e63c.webp'),
        'bg_watermark': 'FRESH BOWL',
    },
    {
        'id': None,
        'title': 'Basque Burnt Cheesecake',
        'subtitle': 'Карамелізована скоринка · Ваніль Bourbon · Тануча серцевина',
        'tag': '04 · CRAFT PASTRY',
        'badge': 'CHEF SIGNATURE',
        'description': (
            'Легендарний сан-себастьянський чізкейк з випаленою до гірко-солодкого '
            'карамельного відтінку поверхнею та оксамитовою рідкою текстурою в середині.'
        ),
        'taste_notes': (
            'Карамелізована скоринка, тануча вершкова ніжність, '
            'бурбонська мадагаскарська ваніль'
        ),
        'price': '220',
        'weight_grams': 190,
        'calories': 340,
        'prep_time': '5 хв',
        'image': _showcase_static_url('photo-1533134242443-d4fd215305ad.webp'),
        'bg_watermark': 'BURNT CHEESECAKE',
    },
]

DEFAULT_COLLECTIONS_DATA: list[dict[str, Any]] = [
    {
        'index': 1,
        'tag': '01 · HAUTE BURGERS',
        'slug': 'burgers',
        'title': 'Авторські Бургери',
        'subtitle': 'Булочки бріош власної випічки · Мармурова яловичина',
        'description': (
            'Фірмова серія бургерів з добірної витриманої мармурової яловичини, '
            'авторськими трюфельними соусами та хрусткими булочками бріош із власної пекарні.'
        ),
        'dishes': [
            {
                'id': None,
                'title': 'Truffle Wagyu Burger',
                'description': (
                    'Котлета з мармурової яловичини, трюфельний крем-сир, '
                    'карамелізована цибуля у бріоші.'
                ),
                'price': '485',
                'weight_grams': 380,
                'calories': 680,
                'image': _showcase_static_url('photo-1568901346375-23c9450c58cd.webp'),
            },
            {
                'id': None,
                'title': 'Double Smoky Cheddar',
                'description': (
                    'Подвійна яловича котлета, копчений сир чедер, бекон, '
                    'соус BBQ з бурбоном.'
                ),
                'price': '440',
                'weight_grams': 410,
                'calories': 790,
                'image': _showcase_static_url('photo-1550547660-d9450f859349.webp'),
            },
            {
                'id': None,
                'title': 'Crispy Truffle Chicken',
                'description': (
                    'Хрустке куряче філе панко, трюфельний айолі, '
                    'мариновані огірки та айсберг.'
                ),
                'price': '380',
                'weight_grams': 360,
                'calories': 610,
                'image': _showcase_static_url('photo-1625813506062-0aeb1d7a094b.webp'),
            },
        ],
    },
    {
        'index': 2,
        'tag': '02 · NEAPOLITAN PIZZA',
        'slug': 'pizza',
        'title': 'Неаполітанська Піца',
        'subtitle': '48-годинна ферментація тіста · Томати San Marzano',
        'description': (
            'Традиційна піца за неаполітанським стандартом: італійське борошно Caputo, '
            'випікання за 450°C, солодкі томати пелаті та молода моцарела.'
        ),
        'dishes': [
            {
                'id': None,
                'title': 'Quattro Formaggi al Tartufo',
                'description': (
                    'Горгонзола, fior di latte, фонтіна, пармезан 24 міс., '
                    'білий трюфельний мед.'
                ),
                'price': '420',
                'weight_grams': 460,
                'calories': 820,
                'image': _showcase_static_url('photo-1513104890138-7c749659a591.webp'),
            },
            {
                'id': None,
                'title': 'Margherita D.O.P.',
                'description': (
                    'Томати San Marzano, моцарела fior di latte, свіжий зелений '
                    'базилік, оливкова олія.'
                ),
                'price': '290',
                'weight_grams': 420,
                'calories': 720,
                'image': _showcase_static_url('photo-1574071318508-1cdbab80d002.webp'),
            },
            {
                'id': None,
                'title': 'Pepperoni Hot Honey',
                'description': (
                    'Пікантна салямі піканте, плавлена моцарела, томатний соус, '
                    'пластівці чилі та гострий мед.'
                ),
                'price': '350',
                'weight_grams': 440,
                'calories': 880,
                'image': _showcase_static_url('photo-1628840042765-356cda07504e.webp'),
            },
        ],
    },
    {
        'index': 3,
        'tag': '03 · FRESH BOWLS',
        'slug': 'bowls-salads',
        'title': 'Свіжі Боули & Салати',
        'subtitle': 'Дикий лосось · Стигле авокадо Hass · Органічна кіноа',
        'description': (
            'Легкі та нутрієнтно насичені композиції зі свіжою рибою, '
            'суперфудами, бобами едамаме та авторськими цитрусовими дресингами.'
        ),
        'dishes': [
            {
                'id': None,
                'title': 'Wild Salmon & Avocado Bowl',
                'description': (
                    'Норвезький лосось, авокадо Hass, кіноа, боби едамаме, '
                    'огірок, кунжутний дресинг.'
                ),
                'price': '390',
                'weight_grams': 340,
                'calories': 420,
                'image': _showcase_static_url('photo-1546069901-ba9599a7e63c.webp'),
            },
            {
                'id': None,
                'title': 'Burrata Con Pomodorini',
                'description': (
                    'Вершкова фермерська бурата, печені чері, базиліковий песто, '
                    'хрустка фокача.'
                ),
                'price': '360',
                'weight_grams': 310,
                'calories': 380,
                'image': _showcase_static_url('photo-1592417817098-8f3d69109853.webp'),
            },
            {
                'id': None,
                'title': 'Tuna Tataki Poke Bowl',
                'description': (
                    'Опалений тунець у кунжуті, чука, маринований імбир, '
                    'соус понзу, рис Akita.'
                ),
                'price': '410',
                'weight_grams': 350,
                'calories': 440,
                'image': _showcase_static_url('photo-1579871494447-9811cf80d66c.webp'),
            },
        ],
    },
    {
        'index': 4,
        'tag': '04 · CRAFT PASTRY & DRINKS',
        'slug': 'desserts',
        'title': 'Десерти & Спешелті Напої',
        'subtitle': 'Баскський чізкейк · Церемоніальна матча з Кіото',
        'description': (
            'Витончений фінал гастрономічного досвіду: класичний сан-себастьянський '
            'чізкейк та автентична японська матча найвищого ґатунку.'
        ),
        'dishes': [
            {
                'id': None,
                'title': 'Basque Burnt Cheesecake',
                'description': (
                    'Карамелізований баскський чізкейк з ніжною танучою серцевиною '
                    'та мадагаскарською ваніллю.'
                ),
                'price': '220',
                'weight_grams': 190,
                'calories': 340,
                'image': _showcase_static_url('photo-1533134242443-d4fd215305ad.webp'),
            },
            {
                'id': None,
                'title': 'Ceremonial Matcha Latte',
                'description': (
                    'Церемоніальний японський зелений чай з Кіото на рослинному '
                    'вівсяному молоці.'
                ),
                'price': '160',
                'weight_grams': 250,
                'calories': 120,
                'image': _showcase_static_url('photo-1536256263959-770b48d82b0a.webp'),
            },
            {
                'id': None,
                'title': 'Almond Croissant & Espresso',
                'description': (
                    'Листковий круасан з мигдалевим франжипаном та подвійний шот '
                    'арабіки Ефіопія.'
                ),
                'price': '180',
                'weight_grams': 180,
                'calories': 390,
                'image': _showcase_static_url('photo-1509440159596-0249088772ff.webp'),
            },
        ],
    },
    {
        'index': 5,
        'tag': "05 · CHEF'S TASTING SETS",
        'slug': 'sets',
        'title': 'Дегустаційні Сети',
        'subtitle': 'Авторські гастро-сети для компаній та подій',
        'description': (
            'Вивірені сети страв від бренд-шефа, створені для бездоганного '
            'поєднання смаків та святкової атмосфери вдома чи в офісі.'
        ),
        'dishes': [
            {
                'id': None,
                'title': 'Double Bite Signature Duo',
                'description': (
                    'Truffle Wagyu Burger, картопляні діпи з трюфельним айолі '
                    'та крафтовий лимонад.'
                ),
                'price': '560',
                'weight_grams': 650,
                'calories': 980,
                'image': _showcase_static_url('photo-1568901346375-23c9450c58cd.webp'),
            },
            {
                'id': None,
                'title': 'Italian Evening Tasting Set',
                'description': (
                    'Піца Quattro Formaggi, бурата con pomodorini, фокача '
                    'та два десерти на вибір.'
                ),
                'price': '890',
                'weight_grams': 990,
                'calories': 1520,
                'image': _showcase_static_url('photo-1513104890138-7c749659a591.webp'),
            },
            {
                'id': None,
                'title': 'Healthy Balance Gourmet Set',
                'description': (
                    'Wild Salmon Bowl, зелений смузі суперфуд та чіа-пудинг '
                    'на мигдалевому молоці.'
                ),
                'price': '520',
                'weight_grams': 580,
                'calories': 620,
                'image': _showcase_static_url('photo-1546069901-ba9599a7e63c.webp'),
            },
        ],
    },
]


def get_active_categories() -> QuerySet[Category]:
    return Category.objects.filter(is_active=True).order_by('display_order', 'name')


def get_available_dishes() -> QuerySet[Dish]:
    return (
        Dish.objects.filter(is_available=True, category__is_active=True)
        .select_related('category')
        .prefetch_related('options')
        .order_by('category__display_order', 'title')
    )


def get_dish_by_slug(category_slug: str, dish_slug: str) -> Dish | None:
    try:
        return (
            Dish.objects.select_related('category')
            .prefetch_related('options')
            .get(category__slug=category_slug, slug=dish_slug)
        )
    except Dish.DoesNotExist:
        return None


def get_available_dish_by_slug(dish_slug: str, category_slug: str | None = None) -> Dish | None:
    try:
        qs = (
            Dish.objects.filter(is_available=True, category__is_active=True)
            .select_related('category')
            .prefetch_related('options')
        )
        if category_slug:
            qs = qs.filter(category__slug=category_slug)
        return qs.get(slug=dish_slug)
    except Dish.DoesNotExist:
        return None


def get_dish_by_id(dish_id: int) -> Dish | None:
    try:
        return (
            Dish.objects.select_related('category')
            .prefetch_related('options')
            .get(pk=dish_id)
        )
    except Dish.DoesNotExist:
        return None


SORT_OPTIONS: dict[str, list[str]] = {
    'default':       ['category__display_order', 'title'],
    'price_asc':     ['price', 'title'],
    'price_desc':    ['-price', 'title'],
    'name_asc':      ['title'],
    'name_desc':     ['-title'],
    'calories_asc':  ['calories', 'title'],
    'calories_desc': ['-calories', 'title'],
}


def _parse_decimal_bound(value: Decimal | float | int | str) -> Decimal | None:
    if isinstance(value, bool):
        return None
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not dec.is_finite():
        return None
    return dec


def _parse_int_bound(value: int | str) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None
        try:
            return int(cleaned)
        except ValueError:
            return None
    return None


def filter_dishes(
    *,
    category_slug: str | None = None,
    query: str | None = None,
    max_price: Decimal | float | int | None = None,
    is_vegetarian: bool | None = None,
    is_vegan: bool | None = None,
    is_spicy: bool | None = None,
    safe_for_pregnancy: bool | None = None,
    max_calories: int | None = None,
    exclude_allergens: Sequence[str] | None = None,
    only_available: bool = True,
    only_promoted: bool = False,
    active_promotions: Sequence[Promotion] | None = None,
    ordering: str | None = None,
    prefetch_options: bool = False,
) -> QuerySet[Dish]:
    queryset = Dish.objects.select_related('category')
    if prefetch_options:
        queryset = queryset.prefetch_related('options')

    if only_available:
        queryset = queryset.filter(is_available=True, category__is_active=True)

    if category_slug:
        cleaned_slug = str(category_slug).strip()
        if cleaned_slug:
            queryset = queryset.filter(category__slug=cleaned_slug)

    if only_promoted:
        promos = list(active_promotions) if active_promotions is not None else get_active_promotions()
        if not promos:
            return queryset.none()
        has_global_promo = False
        promo_dish_ids: set[int] = set()
        promo_cat_ids: set[int] = set()
        for promo in promos:
            raw_dishes = list(promo.applicable_dishes.all())
            raw_cats = list(promo.applicable_categories.all())
            if not raw_dishes and not raw_cats:
                has_global_promo = True
                break
            promo_dish_ids.update(d.id for d in raw_dishes)
            promo_cat_ids.update(c.id for c in raw_cats if c.is_active)
        if not has_global_promo:
            if not promo_dish_ids and not promo_cat_ids:
                return queryset.none()
            promo_q = Q()
            if promo_dish_ids:
                promo_q |= Q(id__in=promo_dish_ids)
            if promo_cat_ids:
                promo_q |= Q(category_id__in=promo_cat_ids)
            queryset = queryset.filter(promo_q).distinct()

    if query:
        cleaned_query = str(query).strip()
        if cleaned_query:
            if connection.vendor == 'sqlite' and not cleaned_query.isascii():
                q_filter = Q()
                for v in _sqlite_text_variants(cleaned_query):
                    q_filter |= (
                        Q(title__icontains=v)
                        | Q(description__icontains=v)
                        | Q(ingredients__icontains=v)
                        | Q(allergens__icontains=v)
                        | Q(category__name__icontains=v)
                    )
                queryset = queryset.filter(q_filter)
            else:
                queryset = queryset.filter(
                    Q(title__icontains=cleaned_query)
                    | Q(description__icontains=cleaned_query)
                    | Q(ingredients__icontains=cleaned_query)
                    | Q(allergens__icontains=cleaned_query)
                    | Q(category__name__icontains=cleaned_query)
                )

    if max_price is not None:
        price_dec = _parse_decimal_bound(max_price)
        if price_dec is None:
            return queryset.none()
        queryset = queryset.filter(price__lte=price_dec)

    if is_vegetarian is not None:
        queryset = queryset.filter(is_vegetarian=bool(is_vegetarian))

    if is_vegan is not None:
        queryset = queryset.filter(is_vegan=bool(is_vegan))

    if is_spicy is not None:
        queryset = queryset.filter(is_spicy=bool(is_spicy))

    if safe_for_pregnancy is True:
        queryset = queryset.filter(safe_for_pregnancy=True, contains_raw_fish=False)
    elif safe_for_pregnancy is False:
        queryset = queryset.filter(Q(safe_for_pregnancy=False) | Q(contains_raw_fish=True))

    if max_calories is not None:
        calories_int = _parse_int_bound(max_calories)
        if calories_int is None:
            return queryset.none()
        queryset = queryset.filter(calories__lte=calories_int)

    if exclude_allergens:
        excluded_codes, excluded_text_terms = resolve_allergen_exclusion_filters(
            exclude_allergens
        )
        if excluded_codes:
            if connection.vendor == 'postgresql':
                code_q = Q()
                for code in sorted(excluded_codes):
                    code_q |= Q(allergen_codes__contains=[code])
                queryset = queryset.exclude(code_q)
            else:
                queryset = queryset.alias(
                    _allergen_codes_text=Cast('allergen_codes', TextField())
                )
                code_q = Q()
                for code in sorted(excluded_codes):
                    code_q |= Q(_allergen_codes_text__icontains=f'"{code}"')
                queryset = queryset.exclude(code_q)
        if excluded_text_terms:
            text_q = Q()
            for term in sorted(excluded_text_terms):
                text_q |= _build_allergens_text_q(term)
            queryset = queryset.exclude(text_q)

    order_fields = SORT_OPTIONS.get(ordering or '', SORT_OPTIONS['default'])
    return queryset.order_by(*order_fields)


def serialize_dish_for_agent(dish: Dish) -> dict[str, Any]:
    options = [
        {
            'id': opt.id,
            'name': opt.name,
            'price_delta': float(opt.price_delta),
        }
        for opt in dish.options.all()
    ]
    return {
        'id': dish.id,
        'title': dish.title,
        'category': dish.category.name,
        'price': float(dish.price),
        'weight_grams': dish.weight_grams,
        'calories': dish.calories,
        'proteins_grams': dish.proteins_grams,
        'fats_grams': dish.fats_grams,
        'carbs_grams': dish.carbs_grams,
        'ingredients': dish.ingredients,
        'allergens': dish.allergens,
        'allergen_codes': list(dish.allergen_codes or []),
        'is_vegetarian': dish.is_vegetarian,
        'is_vegan': dish.is_vegan,
        'is_spicy': dish.is_spicy,
        'contains_raw_fish': dish.contains_raw_fish,
        'safe_for_pregnancy': dish.safe_for_pregnancy,
        'options': options,
    }


def search_dishes_for_agent(
    *,
    query: str = '',
    category_slug: str | None = None,
    max_price: Decimal | float | int | None = None,
    is_vegetarian: bool | None = None,
    is_vegan: bool | None = None,
    is_spicy: bool | None = None,
    safe_for_pregnancy: bool | None = None,
    max_calories: int | None = None,
    exclude_allergens: Sequence[str] | None = None,
    limit: int = 10,
) -> list[dict[str, Any]]:
    if limit <= 0:
        return []

    parsed = extract_query_safety_constraints(query)
    effective_query = parsed.cleaned_query
    effective_safe_for_pregnancy = (
        True
        if (safe_for_pregnancy is True or parsed.safe_for_pregnancy is True)
        else None
    )
    merged_exclude_allergens: list[str] = list(exclude_allergens or [])
    for code in parsed.exclude_allergens:
        if code not in merged_exclude_allergens:
            merged_exclude_allergens.append(code)

    base_qs = filter_dishes(
        category_slug=category_slug,
        query=None,
        max_price=max_price,
        is_vegetarian=is_vegetarian,
        is_vegan=is_vegan,
        is_spicy=is_spicy,
        safe_for_pregnancy=effective_safe_for_pregnancy,
        max_calories=max_calories,
        exclude_allergens=merged_exclude_allergens or None,
        only_available=True,
        prefetch_options=True,
    )
    if parsed.exclude_raw_fish:
        base_qs = base_qs.filter(contains_raw_fish=False)

    if not effective_query:
        if not category_slug:
            candidates = list(base_qs.order_by('category__display_order', 'category_id', 'id'))
            buckets: dict[int, list[Dish]] = {}
            for dish_obj in candidates:
                buckets.setdefault(dish_obj.category_id, []).append(dish_obj)
            dishes = []
            round_idx = 0
            while len(dishes) < limit:
                added_in_round = False
                for bucket in buckets.values():
                    if round_idx < len(bucket):
                        dishes.append(bucket[round_idx])
                        added_in_round = True
                        if len(dishes) >= limit:
                            break
                if not added_in_round:
                    break
                round_idx += 1
        else:
            dishes = list(base_qs.order_by('id')[:limit])
    else:
        direct_title_matches = list(
            base_qs.filter(title__icontains=effective_query).order_by('id')[: max(limit, 4)]
        )
        if 1 <= len(direct_title_matches) <= 3:
            dishes = direct_title_matches
        else:
            try:
                from support.vector_search import search_dishes_hybrid

                dishes = search_dishes_hybrid(
                    query=effective_query,
                    base_qs=base_qs,
                    limit=limit,
                )
            except (
                ImportError,
                DatabaseError,
                SynchronousOnlyOperation,
                ValueError,
                TypeError,
                RuntimeError,
                OSError,
            ) as exc:
                logger.warning('Hybrid dish search failed for query %r: %s', query, exc)
                fallback_qs = filter_dishes(
                    category_slug=category_slug,
                    query=effective_query,
                    max_price=max_price,
                    is_vegetarian=is_vegetarian,
                    is_vegan=is_vegan,
                    is_spicy=is_spicy,
                    safe_for_pregnancy=effective_safe_for_pregnancy,
                    max_calories=max_calories,
                    exclude_allergens=merged_exclude_allergens or None,
                    only_available=True,
                    prefetch_options=True,
                )
                if parsed.exclude_raw_fish:
                    fallback_qs = fallback_qs.filter(contains_raw_fish=False)
                dishes = list(fallback_qs.order_by('id')[:limit])

    return [serialize_dish_for_agent(dish) for dish in dishes[:limit]]


def _format_decimal_compact(value: Decimal) -> str:
    quantized = value.quantize(_CENT, rounding=ROUND_HALF_UP)
    text = f'{quantized:.2f}'
    if text.endswith('.00'):
        return text[:-3]
    if text.endswith('0'):
        return text[:-1]
    return text


def format_promotion_badge(promo: Promotion) -> str:
    val = promo.discount_value if promo.discount_value is not None else Decimal('0.00')
    if promo.promo_type == PromoType.PERCENT:
        return f'-{_format_decimal_compact(val)}%'
    if promo.promo_type == PromoType.FIXED_AMOUNT:
        return f'-{_format_decimal_compact(val)} ₴'
    if val > Decimal('0.00'):
        return f'-{_format_decimal_compact(val)} ₴'
    return 'Спецпропозиція'


def serialize_catalog_promotions(promotions: Sequence[Promotion]) -> list[dict[str, Any]]:
    cards: list[dict[str, Any]] = []
    for promo in promotions:
        cats = [c.name for c in promo.applicable_categories.all() if c.is_active]
        dishes = [
            d.title
            for d in promo.applicable_dishes.all()
            if d.is_available and d.category.is_active
        ]
        if not cats and not dishes:
            scope_label = 'На все меню'
        else:
            parts: list[str] = []
            if cats:
                parts.append(', '.join(cats[:3]))
            if dishes:
                parts.append(f'Обрані страви ({len(dishes)})')
            scope_label = ' · '.join(parts)
        cards.append({
            'id': promo.id,
            'title': promo.title,
            'description': (promo.description or '').strip(),
            'badge': format_promotion_badge(promo),
            'min_order_amount': promo.min_order_amount,
            'min_order_label': (
                f'Від {_format_decimal_compact(promo.min_order_amount)} грн'
                if promo.min_order_amount and promo.min_order_amount > Decimal('0.00')
                else ''
            ),
            'scope_label': scope_label,
            'ends_at': promo.ends_at,
        })
    return cards


def get_active_promotions(*, now: datetime | None = None) -> list[Promotion]:
    current_time = timezone.now() if now is None else now
    if timezone.is_naive(current_time):
        current_time = timezone.make_aware(current_time, UTC)
    else:
        current_time = current_time.astimezone(UTC)

    promotions = (
        Promotion.objects.filter(is_active=True)
        .filter(Q(starts_at__isnull=True) | Q(starts_at__lte=current_time))
        .filter(Q(ends_at__isnull=True) | Q(ends_at__gt=current_time))
        .prefetch_related(
            Prefetch(
                'applicable_categories',
                queryset=Category.objects.order_by('display_order', 'id'),
            ),
            Prefetch(
                'applicable_dishes',
                queryset=Dish.objects.select_related('category').order_by('id'),
            ),
        )
        .order_by('id')
    )
    active_list: list[Promotion] = []
    for promo in promotions:
        raw_cats = list(promo.applicable_categories.all())
        raw_dishes = list(promo.applicable_dishes.all())
        if raw_cats or raw_dishes:
            has_active_cat = any(cat.is_active for cat in raw_cats)
            has_avail_dish = any(
                dish.is_available and dish.category.is_active for dish in raw_dishes
            )
            if not (has_active_cat or has_avail_dish):
                continue
        active_list.append(promo)
    return active_list


def calculate_promotion_discount(
    promotion: Promotion,
    subtotal: Decimal,
) -> Decimal:
    normalized_subtotal = _parse_decimal_bound(subtotal)
    if normalized_subtotal is None:
        return Decimal('0.00')
    quantized_subtotal = normalized_subtotal.quantize(_CENT, rounding=ROUND_HALF_UP)
    if quantized_subtotal <= Decimal('0.00'):
        return Decimal('0.00')

    min_order = promotion.min_order_amount.quantize(_CENT, rounding=ROUND_HALF_UP)
    if quantized_subtotal < min_order:
        return Decimal('0.00')

    if promotion.promo_type == PromoType.PERCENT:
        raw = (
            quantized_subtotal * promotion.discount_value / Decimal('100')
        ).quantize(_CENT, rounding=ROUND_HALF_UP)
        return min(quantized_subtotal, max(Decimal('0.00'), raw))

    if promotion.promo_type == PromoType.FIXED_AMOUNT:
        raw = promotion.discount_value.quantize(_CENT, rounding=ROUND_HALF_UP)
        return min(quantized_subtotal, max(Decimal('0.00'), raw))

    return Decimal('0.00')


def _is_promotion_scope_eligible(
    promo: Promotion,
    cart_dish_ids: set[int],
    cart_category_ids: set[int],
) -> bool:
    raw_cats = list(promo.applicable_categories.all())
    raw_dishes = list(promo.applicable_dishes.all())
    if not raw_cats and not raw_dishes:
        return True
    active_cat_ids = {cat.id for cat in raw_cats if cat.is_active}
    avail_dish_ids = {
        dish.id
        for dish in raw_dishes
        if dish.is_available and dish.category.is_active
    }
    return bool(
        avail_dish_ids.intersection(cart_dish_ids)
        or active_cat_ids.intersection(cart_category_ids)
    )


def get_active_promotions_for_agent(
    *,
    cart_total: Decimal | float | int | str | None = None,
    cart_dish_ids: Collection[int] | None = None,
    cart_category_ids: Collection[int] | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    resolved_total = Decimal('0.00')
    if cart_total is not None:
        parsed_total = _parse_decimal_bound(cart_total)
        if parsed_total is not None and parsed_total > Decimal('0.00'):
            resolved_total = parsed_total

    has_cart_scope = cart_dish_ids is not None or cart_category_ids is not None
    dish_id_set = set(cart_dish_ids or ())
    category_id_set = set(cart_category_ids or ())

    active_promotions = get_active_promotions(now=now)
    results: list[dict[str, Any]] = []
    for promo in active_promotions:
        amount_ok = resolved_total >= promo.min_order_amount
        scope_ok = (
            _is_promotion_scope_eligible(promo, dish_id_set, category_id_set)
            if has_cart_scope
            else True
        )
        results.append({
            'id': promo.id,
            'title': promo.title,
            'description': promo.description,
            'promo_type': promo.promo_type,
            'discount_value': float(promo.discount_value),
            'min_order_amount': float(promo.min_order_amount),
            'eligible_now': amount_ok and scope_ok,
        })
    return results


def _match_hero_dishes(hero_dishes: list[dict[str, Any]], db_dishes: list[Dish]) -> None:
    for hero in hero_dishes:
        matched = None
        hero_title_lower = hero['title'].lower()
        for dish in db_dishes:
            dish_title_lower = dish.title.lower()
            if hero_title_lower in dish_title_lower or dish_title_lower in hero_title_lower:
                matched = dish
                break
        if not matched:
            keywords = [k for k in hero_title_lower.split() if len(k) > 4]
            for dish in db_dishes:
                dish_title_lower = dish.title.lower()
                if any(k in dish_title_lower for k in keywords):
                    matched = dish
                    break
        if matched:
            hero['id'] = matched.id
            hero['slug'] = matched.slug
            hero['price'] = str(int(matched.price) if matched.price % 1 == 0 else matched.price)
            if matched.image and matched.image.url:
                hero['image'] = matched.image.url
            if matched.weight_grams:
                hero['weight_grams'] = matched.weight_grams
            if matched.calories:
                hero['calories'] = matched.calories


def _match_collection_dishes(collections_data: list[dict[str, Any]], db_dishes: list[Dish]) -> None:
    for col in collections_data:
        col_slug = col['slug']
        matching_db_dishes = [
            d
            for d in db_dishes
            if (d.category and col_slug in d.category.slug.lower())
            or col['title'].lower() in d.title.lower()
        ]
        if not matching_db_dishes:
            continue
        for idx, item in enumerate(col['dishes']):
            if idx >= len(matching_db_dishes):
                break
            real_d = matching_db_dishes[idx]
            item['id'] = real_d.id
            item['title'] = real_d.title
            item['description'] = real_d.description or item['description']
            item['price'] = str(int(real_d.price) if real_d.price % 1 == 0 else real_d.price)
            item['weight_grams'] = real_d.weight_grams or item['weight_grams']
            item['calories'] = real_d.calories or item['calories']
            item['detail_url'] = real_d.get_absolute_url()
            if real_d.image and real_d.image.url:
                item['image'] = real_d.image.url


def get_home_page_context(total_amount: Decimal | None = None) -> dict[str, Any]:
    hero_dishes = [dict(d, id=None) for d in DEFAULT_HERO_DISHES]
    collections_data = [
        {
            'index': c['index'],
            'tag': c['tag'],
            'slug': c['slug'],
            'title': c['title'],
            'subtitle': c['subtitle'],
            'description': c['description'],
            'dishes': [dict(item, id=None, detail_url='') for item in c['dishes']],
        }
        for c in DEFAULT_COLLECTIONS_DATA
    ]
    featured_dishes: list[Dish] = []
    categories: list[Category] = []
    try:
        db_dishes = list(
            Dish.objects.filter(is_available=True, category__is_active=True).select_related('category')
        )
        if db_dishes:
            featured_dishes = db_dishes[:8]
            _match_hero_dishes(hero_dishes, db_dishes)
            _match_collection_dishes(collections_data, db_dishes)

        categories = list(Category.objects.filter(is_active=True).order_by('display_order', 'name'))
    except (SynchronousOnlyOperation, DatabaseError) as exc:
        logger.warning('Failed to load showcase data from database: %s', exc)

    free_delivery_threshold = getattr(
        settings, 'FREE_DELIVERY_THRESHOLD', DEFAULT_FREE_DELIVERY_THRESHOLD
    )
    threshold_dec = (
        free_delivery_threshold
        if isinstance(free_delivery_threshold, Decimal)
        else Decimal(str(free_delivery_threshold))
    )
    current_total = total_amount if total_amount is not None else Decimal('0.00')
    if not isinstance(current_total, Decimal):
        current_total = Decimal(str(current_total))

    if threshold_dec <= Decimal('0.00'):
        meets_free_delivery = True
        free_delivery_remaining = Decimal('0.00')
        free_delivery_percent = 100
    else:
        meets_free_delivery = current_total >= threshold_dec
        free_delivery_remaining = max(Decimal('0.00'), threshold_dec - current_total)
        if current_total >= threshold_dec:
            free_delivery_percent = 100
        elif current_total <= Decimal('0.00'):
            free_delivery_percent = 0
        else:
            free_delivery_percent = min(100, max(0, int((current_total * 100) // threshold_dec)))

    kyiv_now = timezone.localtime(timezone=ZoneInfo('Europe/Kyiv'))
    kitchen_is_open = 10 <= kyiv_now.hour < 22

    return {
        'hero_dishes': hero_dishes,
        'hero_dishes_json': json.dumps(hero_dishes, ensure_ascii=False),
        'collections_data': collections_data,
        'collections_json': json.dumps(collections_data, ensure_ascii=False),
        'featured_dishes': featured_dishes,
        'categories': categories,
        'kitchen_is_open': kitchen_is_open,
        'free_delivery_threshold': free_delivery_threshold,
        'free_delivery_remaining': free_delivery_remaining,
        'meets_free_delivery': meets_free_delivery,
        'free_delivery_percent': free_delivery_percent,
    }

