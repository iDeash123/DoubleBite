import re
from collections.abc import Sequence
from dataclasses import dataclass

from django.db import connection
from django.db.models import Q

from menu.models import VALID_ALLERGEN_CODES, AllergenCode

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
    (
        AllergenCode.SOY,
        ('соєв', 'соев', 'соя', 'сою', 'сої', 'сои', 'соєю', 'соей', 'тофу', 'едамаме'),
    ),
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
