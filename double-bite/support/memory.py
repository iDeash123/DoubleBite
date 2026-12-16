import inspect
import logging
import re
import threading
import uuid
from collections.abc import Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Any

import httpx
from asgiref.sync import sync_to_async
from config.constants import (
    DEFAULT_AI_MEMORY_SUMMARY_TRIGGER_MSGS,
    DEFAULT_GEMINI_FALLBACK_MODEL,
    DEFAULT_GEMINI_MODEL,
    DEFAULT_GEMINI_TIMEOUT_MS,
)
from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist, SynchronousOnlyOperation
from django.db import DatabaseError, IntegrityError, transaction
from django.db.models import Max, Sum
from django.http import HttpRequest
from menu.models import Dish
from menu.selectors import (
    extract_query_safety_constraints,
    resolve_allergen_code,
)
from orders.middleware import get_guest_token
from orders.models import Order, OrderItem, OrderStatus

from support.agent.gemini import GeminiAPIError, GeminiClient
from support.models import (
    ChatSession,
    ChatSessionStatus,
    CustomerMemory,
    MessageRole,
)

logger = logging.getLogger('support')

RAW_RECENT_MESSAGES_COUNT = 8
MAX_COMPRESSED_SUMMARY_CHARS = 1200
MAX_ROLLING_PROFILE_SUMMARY_CHARS = 1000
MAX_FAVORITE_DISH_IDS = 5
MAX_STORED_RESTRICTIONS = 25
MAX_STORED_DISLIKED = 20
SUMMARY_MAX_TOKENS = 380
SUMMARY_TEMPERATURE = 0.1

_SQLITE_MEMORY_LOCK = threading.RLock()
_DIALOGUE_ROLES = (
    MessageRole.USER,
    MessageRole.ASSISTANT,
    MessageRole.OPERATOR,
)
_ACTIVE_SESSION_STATUSES = (
    ChatSessionStatus.ACTIVE,
    ChatSessionStatus.ESCALATED,
)
_SUMMARY_ERRORS = (
    GeminiAPIError,
    httpx.HTTPError,
    TimeoutError,
    OSError,
    RuntimeError,
    ValueError,
    TypeError,
    AttributeError,
    KeyError,
    StopIteration,
)

SUMMARY_SYSTEM_PROMPT = (
    'Стисни попередню частину діалогу клієнта ресторану Double Bite у коротке '
    'фактичне резюме українською мовою до 900 символів (суворо не більше 1200). '
    'Обовʼязково збережи лише реальні факти з діалогу: алергії, дієтичні '
    'обмеження, вподобання, обрані страви та модифікатори, номери замовлень '
    'DB-XXXX-XXXX, контакти та адресу доставки, суть відкритих запитань чи '
    'скарг. Нічого не вигадуй і не додавай вітань.'
)

_ALLERGY_DECLARATION_RE = re.compile(
    r'(?:алергі\w*|аллерги\w*|непереносим\w*|allergic\s+to|allergy\s+to|intoleran\w*\s+to)'
    r'(?:\s+(?:на|до|к))?\s+([^.!?\n;]+)',
    re.IGNORECASE,
)
_EXPLICIT_NEG_RESTRICTION_RE = re.compile(
    r'(?:я\s+(?:не\s+їм|не\s+ем|не\s+вживаю)|мені\s+без|мне\s+без|'
    r'i\s+(?:don[\'’ʼ]?t|do\s+not)\s+eat|avoid(?:ing)?)\s+([^.!?\n;]+)',
    re.IGNORECASE,
)
_DISLIKE_DECLARATION_RE = re.compile(
    r'(?:не\s+люблю|ненавиджу|не\s+переношу|без\s+додавання|dislike|hate)\s+([^.!?\n;]+)',
    re.IGNORECASE,
)
_PREGNANCY_SELF_RE = re.compile(
    r'\b(?:я\s+вагітн\w*|я\s+беремен\w*|для\s+вагітн\w*|для\s+беремен\w*|'
    r'i[\'’ʼ]?m\s+pregnant|i\s+am\s+pregnant|pregnancy[\s-]safe)\b',
    re.IGNORECASE,
)
_VEGAN_SELF_RE = re.compile(
    r'\b(?:я\s+веган\w*|i[\'’ʼ]?m\s+vegan|i\s+am\s+vegan)\b',
    re.IGNORECASE,
)
_VEGETARIAN_SELF_RE = re.compile(
    r'\b(?:я\s+вегетаріан\w*|я\s+вегетариан\w*|i[\'’ʼ]?m\s+vegetarian|i\s+am\s+vegetarian)\b',
    re.IGNORECASE,
)
_NO_SPICY_RE = re.compile(
    r'\b(?:не\s+люблю\s+гостр\w*|не\s+їм\s+гостр\w*|без\s+гостр\w*|'
    r'не\s+люблю\s+остр\w*|не\s+ем\s+остр\w*|без\s+остр\w*|'
    r'no\s+spicy|not\s+spicy|don[\'’ʼ]?t\s+like\s+spicy)\b',
    re.IGNORECASE,
)
_NO_RAW_FISH_RE = re.compile(
    r'\b(?:без\s+сиро[їй]\s+риб\w*|не\s+їм\s+сир\w*\s+риб\w*|'
    r'без\s+сырой\s+рыб\w*|не\s+ем\s+сыр\w*\s+рыб\w*|no\s+raw\s+fish)\b',
    re.IGNORECASE,
)
_PREF_CLAUSE_SPLIT_RE = re.compile(
    r'(?:[.!?\n;—–]+|\b(?:але|проте|однак|зате|но|однако|but|however)\b)',
    re.IGNORECASE,
)
_PREF_NEGATION_BEFORE_RE = re.compile(
    r'(?:^|[\s,(])\s*(?:немає|нема|нет|не|без|відсутн\w*|жодн\w*|ніяк\w*|'
    r'no|not|without|never|don[\'’ʼ]?t\s+have|do\s+not\s+have)\s*$',
    re.IGNORECASE,
)
_PREF_NEGATION_IN_PREFIX_RE = re.compile(
    r'\b(?:немає|нема|нет|відсутн\w*|жодної|ніякої|без\s+алергі\w*|'
    r'no\s+(?:allergy|allergies|intolerance)|not\s+allergic|'
    r'(?:don[\'’ʼ]?t|do\s+not)\s+have\s+(?:any\s+|an?\s+)?(?:allergy|allergies|intolerance))\b',
    re.IGNORECASE,
)
_LIST_ITEM_SPLIT_RE = re.compile(r'\s*(?:,|;|/|\s+(?:та|і|й|и|або|или|and|or)\s+)\s*', re.IGNORECASE)
_CLAUSE_BREAK_RE = re.compile(
    r'\b(?:але|проте|однак|додай|покажи|порадь|хочу|замовлю|візьму|будь\s+ласка|but|please)\b',
    re.IGNORECASE,
)
_CLEAN_TERM_STRIP = ' .,!?:;()[]{}"\'«»—–-'
_NON_FOOD_DISLIKE_PREFIXES: tuple[str, ...] = (
    'дзвінк',
    'звонк',
    'домофон',
    'прибор',
    'сервет',
    'салфет',
    'здач',
    'сдач',
    'пакет',
    'курʼєр',
    "кур'єр",
    'кур’єр',
    'курьер',
    'доставк',
    'оплат',
    'алергі',
    'аллерги',
)
_DISLIKE_STOPWORDS = frozenset({
    'це',
    'то',
    'її',
    'його',
    'їх',
    'таке',
    'такі',
    'гостре',
    'гостру',
    'гострі',
    'острое',
    'острую',
    'spicy',
    'сиру',
    'рибу',
    'сиру рибу',
    'raw fish',
    'їсти',
    'пити',
    'брати',
    'дзвінка',
    'дзвінків',
    'домофон',
    'домофона',
    'приборів',
    'серветок',
    'здачі',
    'проблем',
    'питань',
    'алергії',
    'алергій',
    'різниці',
    'нічого',
})


@dataclass(frozen=True)
class CompressionWindow:
    should_compress: bool
    to_summarize: tuple[dict[str, Any], ...]
    raw_tail: tuple[dict[str, Any], ...]
    new_summarized_up_to_msg_id: int


@dataclass(frozen=True)
class CompressionOutcome:
    compressed: bool
    summary: str
    summarized_up_to_msg_id: int
    summarized_count: int
    raw_tail_count: int
    error: str | None = None


@dataclass(frozen=True)
class CustomerDietaryProfile:
    exclude_allergens: tuple[str, ...] = ()
    disliked_ingredients: tuple[str, ...] = ()
    safe_for_pregnancy: bool = False
    is_vegan: bool = False
    is_vegetarian: bool = False
    exclude_spicy: bool = False
    exclude_raw_fish: bool = False


def _sqlite_memory_guard() -> Any:
    db_conn = transaction.get_connection()
    if db_conn.vendor == 'sqlite' and not db_conn.in_atomic_block:
        return _SQLITE_MEMORY_LOCK
    return nullcontext()


def get_summary_trigger_count() -> int:
    raw = getattr(
        settings,
        'AI_MEMORY_SUMMARY_TRIGGER_MSGS',
        DEFAULT_AI_MEMORY_SUMMARY_TRIGGER_MSGS,
    )
    try:
        parsed = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_AI_MEMORY_SUMMARY_TRIGGER_MSGS
    return parsed if parsed >= 2 else DEFAULT_AI_MEMORY_SUMMARY_TRIGGER_MSGS


def truncate_summary_text(text: str, max_chars: int) -> str:
    if max_chars <= 0:
        return ''
    normalized = ' '.join(str(text or '').split()).strip()
    if len(normalized) <= max_chars:
        return normalized
    if max_chars <= 3:
        return normalized[:max_chars]
    budget = max_chars - 1
    clipped = normalized[:budget]
    last_space = clipped.rfind(' ')
    if last_space >= max(1, int(budget * 0.6)):
        clipped = clipped[:last_space].rstrip(' ,;:-')
    else:
        clipped = clipped.rstrip(' ,;:-')
    if not clipped:
        clipped = normalized[:budget]
    return f'{clipped}…'


def _extract_msg_id(entry: Any) -> int | None:
    raw = entry.get('id') if isinstance(entry, dict) else getattr(entry, 'id', None)
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int) and raw > 0:
        return raw
    return None


def _normalize_msg_dict(entry: Any) -> dict[str, Any] | None:
    msg_id = _extract_msg_id(entry)
    if msg_id is None:
        return None
    if isinstance(entry, dict):
        role = str(entry.get('role') or 'user').strip()
        content = str(entry.get('content') or '').strip()
    else:
        role = str(getattr(entry, 'role', 'user') or 'user').strip()
        content = str(getattr(entry, 'content', '') or '').strip()
    return {
        'id': msg_id,
        'role': role,
        'content': content,
    }


def compute_compression_window(
    messages: Sequence[Any],
    *,
    summarized_up_to_msg_id: int = 0,
    trigger_count: int | None = None,
    keep_raw_count: int = RAW_RECENT_MESSAGES_COUNT,
) -> CompressionWindow:
    cursor = max(0, int(summarized_up_to_msg_id or 0))
    effective_trigger = max(
        2,
        int(
            trigger_count
            if trigger_count is not None
            else get_summary_trigger_count()
        ),
    )
    effective_keep = min(max(1, int(keep_raw_count)), effective_trigger - 1)

    dedup_by_id: dict[int, dict[str, Any]] = {}
    for entry in messages:
        normalized = _normalize_msg_dict(entry)
        if normalized is None:
            continue
        msg_id = normalized['id']
        if msg_id > cursor:
            dedup_by_id[msg_id] = normalized

    unsummarized = [dedup_by_id[mid] for mid in sorted(dedup_by_id)]
    if len(unsummarized) < effective_trigger:
        return CompressionWindow(
            should_compress=False,
            to_summarize=(),
            raw_tail=tuple(unsummarized),
            new_summarized_up_to_msg_id=cursor,
        )

    to_summarize = tuple(unsummarized[:-effective_keep])
    raw_tail = tuple(unsummarized[-effective_keep:])
    new_cursor = int(to_summarize[-1]['id'])
    return CompressionWindow(
        should_compress=True,
        to_summarize=to_summarize,
        raw_tail=raw_tail,
        new_summarized_up_to_msg_id=new_cursor,
    )


def trim_history_after_compression(
    chat_history: Sequence[dict[str, Any]],
    *,
    summarized_up_to_msg_id: int,
    keep_raw_count: int = RAW_RECENT_MESSAGES_COUNT,
) -> list[dict[str, Any]]:
    items = list(chat_history)
    if summarized_up_to_msg_id <= 0 or not items:
        return items
    has_ids = any(_extract_msg_id(m) is not None for m in items)
    if has_ids:
        return [
            m
            for m in items
            if (_extract_msg_id(m) is None or int(_extract_msg_id(m) or 0) > summarized_up_to_msg_id)
        ]
    effective_keep = max(1, int(keep_raw_count))
    return items[-effective_keep:]


def build_deterministic_summary(
    existing_summary: str,
    messages: Sequence[dict[str, Any]],
    *,
    max_chars: int = MAX_COMPRESSED_SUMMARY_CHARS,
) -> str:
    parts: list[str] = []
    seen_cf: set[str] = set()

    def _add_segment(raw_seg: str) -> None:
        cleaned = ' '.join(str(raw_seg or '').split()).strip()
        if not cleaned:
            return
        key = cleaned.casefold()
        if key in seen_cf:
            return
        seen_cf.add(key)
        parts.append(cleaned)

    if existing_summary and existing_summary.strip():
        for seg in existing_summary.split(' | '):
            _add_segment(seg)

    role_labels = {
        MessageRole.USER: 'Клієнт',
        MessageRole.ASSISTANT: 'Асистент',
        MessageRole.OPERATOR: 'Оператор',
    }
    for msg in messages:
        content = ' '.join(str(msg.get('content') or '').split()).strip()
        if not content:
            continue
        role = str(msg.get('role') or MessageRole.USER)
        label = role_labels.get(role, 'Учасник')
        snippet = truncate_summary_text(content, 160)
        _add_segment(f'{label}: {snippet}')

    joined = ' | '.join(parts)
    if len(joined) <= max_chars:
        return joined

    trimmed_parts = list(parts)
    while len(trimmed_parts) > 1 and len(' | '.join(trimmed_parts)) > max_chars:
        trimmed_parts.pop(0)
    return truncate_summary_text(' | '.join(trimmed_parts), max_chars)


def normalize_dietary_restriction_token(raw: str) -> str:
    cleaned = str(raw or '').strip().lower()
    if not cleaned:
        return ''
    if cleaned in ('pregnancy_safe', 'pregnant', 'safe_for_pregnancy', 'вагітність', 'вагітна'):
        return 'pregnancy_safe'
    if cleaned in ('vegan', 'веган', 'веганська'):
        return 'vegan'
    if cleaned in ('vegetarian', 'вегетаріанець', 'вегетаріанська'):
        return 'vegetarian'
    if cleaned in ('no_spicy', 'not_spicy', 'без гострого', 'не гостре'):
        return 'no_spicy'
    if cleaned in ('no_raw_fish', 'без сирої риби'):
        return 'no_raw_fish'
    if cleaned.startswith('no_'):
        allergen_code = resolve_allergen_code(cleaned[3:])
        return f'no_{allergen_code}' if allergen_code else cleaned
    allergen_code = resolve_allergen_code(cleaned)
    if allergen_code:
        return f'no_{allergen_code}'
    return cleaned


def parse_customer_dietary_profile(
    memory: CustomerMemory | None,
) -> CustomerDietaryProfile:
    if memory is None:
        return CustomerDietaryProfile()

    exclude_allergens: list[str] = []
    disliked_ingredients: list[str] = []
    safe_for_pregnancy = False
    is_vegan = False
    is_vegetarian = False
    exclude_spicy = False
    exclude_raw_fish = False

    if isinstance(memory.dietary_restrictions, list):
        for raw in memory.dietary_restrictions:
            restriction = normalize_dietary_restriction_token(str(raw or ''))
            if not restriction:
                continue
            if restriction == 'pregnancy_safe':
                safe_for_pregnancy = True
            elif restriction == 'vegan':
                is_vegan = True
            elif restriction == 'vegetarian':
                is_vegetarian = True
            elif restriction == 'no_spicy':
                exclude_spicy = True
            elif restriction == 'no_raw_fish':
                exclude_raw_fish = True
            elif restriction.startswith('no_'):
                code = restriction[3:]
                if code and code not in exclude_allergens:
                    exclude_allergens.append(code)
            elif restriction not in exclude_allergens:
                exclude_allergens.append(restriction)

    if isinstance(memory.disliked_ingredients, list):
        for raw_ing in memory.disliked_ingredients:
            cleaned_ing = str(raw_ing or '').strip().casefold()
            if cleaned_ing and cleaned_ing not in disliked_ingredients:
                disliked_ingredients.append(cleaned_ing)

    return CustomerDietaryProfile(
        exclude_allergens=tuple(exclude_allergens),
        disliked_ingredients=tuple(disliked_ingredients),
        safe_for_pregnancy=safe_for_pregnancy,
        is_vegan=is_vegan,
        is_vegetarian=is_vegetarian,
        exclude_spicy=exclude_spicy,
        exclude_raw_fish=exclude_raw_fish,
    )


def _split_preference_clause(raw_clause: str) -> list[str]:
    clipped = _CLAUSE_BREAK_RE.split(raw_clause, maxsplit=1)[0]
    items: list[str] = []
    for part in _LIST_ITEM_SPLIT_RE.split(clipped):
        cleaned = part.strip(_CLEAN_TERM_STRIP)
        if cleaned and len(cleaned) >= 2:
            items.append(cleaned)
    return items


def _is_negated_preference_match(clause: str, match_start: int) -> bool:
    prefix = clause[:match_start]
    if _PREF_NEGATION_BEFORE_RE.search(prefix):
        return True
    return bool(_PREF_NEGATION_IN_PREFIX_RE.search(prefix))


def extract_preferences_from_text(text: str) -> tuple[list[str], list[str]]:
    raw = str(text or '').strip()
    if not raw:
        return [], []

    restrictions: list[str] = []
    disliked: list[str] = []

    def _add_restriction(token: str) -> None:
        normalized = normalize_dietary_restriction_token(token)
        if normalized and normalized not in restrictions:
            restrictions.append(normalized)

    def _add_disliked(term: str) -> None:
        cleaned = ' '.join(term.strip(_CLEAN_TERM_STRIP).casefold().split())
        if (
            not cleaned
            or len(cleaned) < 3
            or len(cleaned) > 40
            or cleaned in _DISLIKE_STOPWORDS
            or any(
                token.startswith(prefix)
                for token in cleaned.split()
                for prefix in _NON_FOOD_DISLIKE_PREFIXES
            )
        ):
            return
        if cleaned not in disliked:
            disliked.append(cleaned)

    clauses = [part.strip() for part in _PREF_CLAUSE_SPLIT_RE.split(raw) if part.strip()]

    for clause in clauses:
        preg_match = _PREGNANCY_SELF_RE.search(clause)
        if preg_match is not None and not _is_negated_preference_match(clause, preg_match.start()):
            _add_restriction('pregnancy_safe')

        vegan_match = _VEGAN_SELF_RE.search(clause)
        if vegan_match is not None and not _is_negated_preference_match(clause, vegan_match.start()):
            _add_restriction('vegan')

        veg_match = _VEGETARIAN_SELF_RE.search(clause)
        if veg_match is not None and not _is_negated_preference_match(clause, veg_match.start()):
            _add_restriction('vegetarian')

        if _NO_SPICY_RE.search(clause):
            _add_restriction('no_spicy')
        if _NO_RAW_FISH_RE.search(clause):
            _add_restriction('no_raw_fish')

        has_positive_allergy = False
        has_explicit_neg_restriction = False

        for match in _ALLERGY_DECLARATION_RE.finditer(clause):
            if _is_negated_preference_match(clause, match.start()):
                continue
            has_positive_allergy = True
            for item in _split_preference_clause(match.group(1)):
                lowered = item.casefold()
                if any(lowered.startswith(p) for p in ('морепродукт', 'seafood')):
                    _add_restriction('no_crustaceans')
                    continue
                code = resolve_allergen_code(item)
                if code is not None:
                    _add_restriction(f'no_{code}')
                else:
                    _add_disliked(item)

        for match in _EXPLICIT_NEG_RESTRICTION_RE.finditer(clause):
            has_explicit_neg_restriction = True
            for item in _split_preference_clause(match.group(1)):
                lowered = item.casefold()
                if any(lowered.startswith(p) for p in ('морепродукт', 'seafood')):
                    _add_restriction('no_crustaceans')
                    continue
                if any(lowered.startswith(p) for p in ('гостр', 'остр', 'spicy')):
                    _add_restriction('no_spicy')
                    continue
                code = resolve_allergen_code(item)
                if code is not None:
                    _add_restriction(f'no_{code}')
                else:
                    _add_disliked(item)

        for match in _DISLIKE_DECLARATION_RE.finditer(clause):
            for item in _split_preference_clause(match.group(1)):
                lowered = item.casefold()
                if any(lowered.startswith(p) for p in ('гостр', 'остр', 'spicy')):
                    _add_restriction('no_spicy')
                    continue
                code = resolve_allergen_code(item)
                if code is not None:
                    _add_restriction(f'no_{code}')
                else:
                    _add_disliked(item)

        parsed_safety = extract_query_safety_constraints(clause)
        if parsed_safety.exclude_raw_fish and has_explicit_neg_restriction:
            _add_restriction('no_raw_fish')
        for code in parsed_safety.exclude_allergens:
            if (
                has_positive_allergy
                or has_explicit_neg_restriction
                or re.search(
                    r'\b(?:безглютен|безлактоз|gluten[\s-]free|lactose[\s-]free)\b',
                    clause,
                    re.IGNORECASE,
                )
            ):
                _add_restriction(f'no_{code}')

    return restrictions, disliked


def merge_unique_str_list(
    existing: Sequence[Any] | None,
    incoming: Sequence[Any] | None,
    *,
    normalizer: Any = None,
    max_items: int = 30,
) -> list[str]:
    result: list[str] = []
    seen_cf: set[str] = set()
    for source in (existing or (), incoming or ()):
        for raw in source:
            val = str(raw or '').strip()
            if normalizer is not None:
                val = normalizer(val)
            if not val:
                continue
            key = val.casefold()
            if key in seen_cf:
                continue
            seen_cf.add(key)
            result.append(val)
            if len(result) >= max_items:
                return result
    return result


def merge_profile_summary(
    existing: str,
    additions: Sequence[str],
    *,
    max_chars: int = MAX_ROLLING_PROFILE_SUMMARY_CHARS,
) -> str:
    segments: list[str] = []
    seen_cf: set[str] = set()

    def _append(raw_seg: str) -> None:
        cleaned = ' '.join(str(raw_seg or '').split()).strip()
        if not cleaned:
            return
        key = cleaned.casefold()
        if key in seen_cf:
            return
        seen_cf.add(key)
        segments.append(cleaned)

    if existing and existing.strip():
        for seg in existing.split(' | '):
            _append(seg)
    for add in additions:
        for seg in str(add or '').split(' | '):
            _append(seg)

    if not segments:
        return ''

    joined = ' | '.join(segments)
    if len(joined) <= max_chars:
        return joined

    trimmed = list(segments)
    while len(trimmed) > 1 and len(' | '.join(trimmed)) > max_chars:
        trimmed.pop(0)
    return truncate_summary_text(' | '.join(trimmed), max_chars)


def _is_authenticated_user(user: Any) -> bool:
    return (
        user is not None
        and bool(getattr(user, 'is_authenticated', False))
        and getattr(user, 'pk', None) is not None
    )


def _resolve_memory_owner(
    *,
    user: Any = None,
    guest_token: str = '',
    session: ChatSession | None = None,
    request: HttpRequest | None = None,
) -> tuple[Any | None, str]:
    if session is not None:
        if session.user_id is not None:
            return session.user_id, ''
        cleaned_session_token = str(session.guest_token or '').strip()
        if cleaned_session_token:
            return None, cleaned_session_token

    if _is_authenticated_user(user):
        return user, ''

    if request is not None:
        req_user = getattr(request, 'user', None)
        if _is_authenticated_user(req_user):
            return req_user, ''

    cleaned_token = str(guest_token or '').strip()
    if cleaned_token:
        return None, cleaned_token

    if request is not None:
        req_token = str(get_guest_token(request, create=False) or '').strip()
        if req_token:
            return None, req_token

    return None, ''


def get_customer_memory(
    *,
    user: Any = None,
    guest_token: str = '',
    session: ChatSession | None = None,
    request: HttpRequest | None = None,
) -> CustomerMemory | None:
    owner_user, owner_guest_token = _resolve_memory_owner(
        user=user,
        guest_token=guest_token,
        session=session,
        request=request,
    )
    if owner_user is not None:
        user_id = owner_user if isinstance(owner_user, int) else owner_user.pk
        return CustomerMemory.objects.filter(user_id=user_id).first()
    if owner_guest_token:
        return CustomerMemory.objects.filter(
            user__isnull=True,
            guest_token=owner_guest_token,
        ).first()
    return None


def get_or_create_customer_memory(
    *,
    user: Any = None,
    guest_token: str = '',
    session: ChatSession | None = None,
    request: HttpRequest | None = None,
) -> CustomerMemory | None:
    owner_user, owner_guest_token = _resolve_memory_owner(
        user=user,
        guest_token=guest_token,
        session=session,
        request=request,
    )
    if owner_user is None and not owner_guest_token:
        return None

    with _sqlite_memory_guard(), transaction.atomic():
        if owner_user is not None:
            user_id = owner_user if isinstance(owner_user, int) else owner_user.pk
            existing = (
                CustomerMemory.objects.select_for_update()
                .filter(user_id=user_id)
                .first()
            )
            if existing is not None:
                return existing
            try:
                with transaction.atomic():
                    return CustomerMemory.objects.create(
                        user_id=user_id,
                        guest_token='',
                    )
            except IntegrityError:
                return CustomerMemory.objects.filter(user_id=user_id).first()

        existing = (
            CustomerMemory.objects.select_for_update()
            .filter(user__isnull=True, guest_token=owner_guest_token)
            .first()
        )
        if existing is not None:
            return existing
        try:
            with transaction.atomic():
                return CustomerMemory.objects.create(
                    user=None,
                    guest_token=owner_guest_token,
                )
        except IntegrityError:
            return CustomerMemory.objects.filter(
                user__isnull=True,
                guest_token=owner_guest_token,
            ).first()


def update_customer_memory(
    *,
    user: Any = None,
    guest_token: str = '',
    session: ChatSession | None = None,
    request: HttpRequest | None = None,
    dietary_restrictions: Sequence[str] | None = None,
    disliked_ingredients: Sequence[str] | None = None,
    favorite_dish_ids: Sequence[int] | None = None,
    preferred_name: str | None = None,
    preferred_phone: str | None = None,
    preferred_email: str | None = None,
    preferred_address: str | None = None,
    rolling_profile_summary: str | None = None,
    summary_additions: Sequence[str] | None = None,
    last_order_snapshot: dict[str, Any] | None = None,
) -> CustomerMemory | None:
    memory = get_or_create_customer_memory(
        user=user,
        guest_token=guest_token,
        session=session,
        request=request,
    )
    if memory is None:
        return None

    with _sqlite_memory_guard(), transaction.atomic():
        locked = CustomerMemory.objects.select_for_update().get(pk=memory.pk)
        changed_fields: list[str] = []

        if dietary_restrictions:
            merged_restrictions = merge_unique_str_list(
                locked.dietary_restrictions if isinstance(locked.dietary_restrictions, list) else [],
                dietary_restrictions,
                normalizer=normalize_dietary_restriction_token,
                max_items=MAX_STORED_RESTRICTIONS,
            )
            if merged_restrictions != locked.dietary_restrictions:
                locked.dietary_restrictions = merged_restrictions
                changed_fields.append('dietary_restrictions')

        if disliked_ingredients:
            merged_disliked = merge_unique_str_list(
                locked.disliked_ingredients if isinstance(locked.disliked_ingredients, list) else [],
                disliked_ingredients,
                normalizer=lambda v: ' '.join(v.strip(_CLEAN_TERM_STRIP).casefold().split()),
                max_items=MAX_STORED_DISLIKED,
            )
            if merged_disliked != locked.disliked_ingredients:
                locked.disliked_ingredients = merged_disliked
                changed_fields.append('disliked_ingredients')

        if favorite_dish_ids is not None:
            cleaned_ids: list[int] = []
            for raw_id in favorite_dish_ids:
                if isinstance(raw_id, int) and not isinstance(raw_id, bool) and raw_id > 0:
                    if raw_id not in cleaned_ids:
                        cleaned_ids.append(raw_id)
                if len(cleaned_ids) >= MAX_FAVORITE_DISH_IDS:
                    break
            if cleaned_ids != locked.favorite_dish_ids:
                locked.favorite_dish_ids = cleaned_ids
                changed_fields.append('favorite_dish_ids')

        if preferred_name and preferred_name.strip():
            cleaned_name = preferred_name.strip()[:100]
            if cleaned_name != locked.preferred_name:
                locked.preferred_name = cleaned_name
                changed_fields.append('preferred_name')

        if preferred_phone and preferred_phone.strip():
            cleaned_phone = preferred_phone.strip()[:20]
            if cleaned_phone != locked.preferred_phone:
                locked.preferred_phone = cleaned_phone
                changed_fields.append('preferred_phone')

        if preferred_email and preferred_email.strip():
            cleaned_email = preferred_email.strip()[:254]
            if cleaned_email != locked.preferred_email:
                locked.preferred_email = cleaned_email
                changed_fields.append('preferred_email')

        if preferred_address and preferred_address.strip():
            cleaned_address = preferred_address.strip()[:500]
            if cleaned_address != locked.preferred_address:
                locked.preferred_address = cleaned_address
                changed_fields.append('preferred_address')

        if rolling_profile_summary is not None:
            clamped = truncate_summary_text(
                rolling_profile_summary,
                MAX_ROLLING_PROFILE_SUMMARY_CHARS,
            )
            if clamped != locked.rolling_profile_summary:
                locked.rolling_profile_summary = clamped
                changed_fields.append('rolling_profile_summary')
        elif summary_additions:
            merged_summary = merge_profile_summary(
                locked.rolling_profile_summary,
                summary_additions,
                max_chars=MAX_ROLLING_PROFILE_SUMMARY_CHARS,
            )
            if merged_summary != locked.rolling_profile_summary:
                locked.rolling_profile_summary = merged_summary
                changed_fields.append('rolling_profile_summary')

        if last_order_snapshot is not None and last_order_snapshot != locked.last_order_snapshot:
            locked.last_order_snapshot = last_order_snapshot
            changed_fields.append('last_order_snapshot')

        if changed_fields:
            changed_fields.append('updated_at')
            locked.save(update_fields=changed_fields)
        return locked


def extract_and_persist_customer_preferences(
    session: ChatSession | None,
    user_text: str,
    *,
    request: HttpRequest | None = None,
) -> CustomerMemory | None:
    restrictions, disliked = extract_preferences_from_text(user_text)
    if not restrictions and not disliked:
        return None
    try:
        return update_customer_memory(
            session=session,
            request=request,
            dietary_restrictions=restrictions,
            disliked_ingredients=disliked,
        )
    except (DatabaseError, SynchronousOnlyOperation, ObjectDoesNotExist) as exc:
        logger.warning('Failed to persist extracted customer preferences: %s', exc)
        return None


def _compute_favorite_dish_ids(
    *,
    user_id: int | None = None,
    guest_token: str = '',
) -> list[int]:
    if user_id is not None:
        item_qs = OrderItem.objects.filter(
            order__user_id=user_id,
            dish_id__isnull=False,
        ).exclude(order__status=OrderStatus.CANCELLED)
    elif guest_token:
        item_qs = OrderItem.objects.filter(
            order__user__isnull=True,
            order__guest_token=guest_token,
            dish_id__isnull=False,
        ).exclude(order__status=OrderStatus.CANCELLED)
    else:
        return []

    rows = (
        item_qs.values('dish_id')
        .annotate(
            total_qty=Sum('quantity'),
            latest_at=Max('order__created_at'),
        )
        .order_by('-total_qty', '-latest_at', 'dish_id')[:MAX_FAVORITE_DISH_IDS]
    )
    return [int(row['dish_id']) for row in rows if row.get('dish_id')]


def update_customer_memory_from_order(order_or_id: Order | int) -> CustomerMemory | None:
    try:
        if isinstance(order_or_id, Order):
            order = (
                Order.objects.select_related('user')
                .prefetch_related('items')
                .filter(pk=order_or_id.pk)
                .first()
            )
        else:
            order = (
                Order.objects.select_related('user')
                .prefetch_related('items')
                .filter(pk=order_or_id)
                .first()
            )
        if order is None:
            return None

        owner_user = order.user if order.user_id is not None else None
        owner_guest_token = '' if owner_user is not None else str(order.guest_token or '').strip()
        if owner_user is None and not owner_guest_token:
            return None

        items_payload = [
            {
                'dish_id': item.dish_id,
                'title': item.dish_title,
                'quantity': item.quantity,
                'price': f'{item.price:.2f}',
            }
            for item in order.items.all()
        ]
        snapshot = {
            'order_number': order.order_number,
            'created_at': order.created_at.isoformat() if order.created_at else '',
            'items': items_payload,
            'total_amount': f'{order.total_amount:.2f}',
        }
        favorite_ids = _compute_favorite_dish_ids(
            user_id=order.user_id,
            guest_token=owner_guest_token,
        )
        items_brief = ', '.join(
            f"{it['title']} x{it['quantity']}" for it in items_payload[:4]
        )
        summary_entry = (
            f'Замовлення {order.order_number} ({order.total_amount:.2f} грн): {items_brief}'
            if items_brief
            else f'Замовлення {order.order_number} ({order.total_amount:.2f} грн)'
        )
        return update_customer_memory(
            user=owner_user,
            guest_token=owner_guest_token,
            favorite_dish_ids=favorite_ids,
            preferred_name=order.customer_name,
            preferred_phone=order.customer_phone,
            preferred_email=order.customer_email,
            preferred_address=order.delivery_address,
            summary_additions=[summary_entry],
            last_order_snapshot=snapshot,
        )
    except (DatabaseError, SynchronousOnlyOperation, ObjectDoesNotExist) as exc:
        logger.warning('Failed to update customer memory from order: %s', exc)
        return None


def update_customer_memory_from_session(
    session_or_uuid: ChatSession | uuid.UUID | str,
) -> CustomerMemory | None:
    try:
        if isinstance(session_or_uuid, ChatSession):
            session = (
                ChatSession.objects.select_related('user')
                .filter(pk=session_or_uuid.pk)
                .first()
            )
        else:
            session = (
                ChatSession.objects.select_related('user')
                .filter(session_uuid=session_or_uuid)
                .first()
            )
        if session is None:
            return None
        if session.user_id is None and not session.guest_token:
            return None

        user_messages = list(
            session.messages.filter(role=MessageRole.USER)
            .order_by('id')
            .values_list('content', flat=True)
        )
        collected_restrictions: list[str] = []
        collected_disliked: list[str] = []
        for text in user_messages:
            r_list, d_list = extract_preferences_from_text(text)
            for r in r_list:
                if r not in collected_restrictions:
                    collected_restrictions.append(r)
            for d in d_list:
                if d not in collected_disliked:
                    collected_disliked.append(d)

        additions: list[str] = []
        if session.compressed_summary and session.compressed_summary.strip():
            additions.append(session.compressed_summary.strip())

        if not collected_restrictions and not collected_disliked and not additions:
            return get_customer_memory(session=session)

        return update_customer_memory(
            session=session,
            dietary_restrictions=collected_restrictions or None,
            disliked_ingredients=collected_disliked or None,
            summary_additions=additions or None,
        )
    except (DatabaseError, SynchronousOnlyOperation, ObjectDoesNotExist, ValueError) as exc:
        logger.warning('Failed to update customer memory from session: %s', exc)
        return None


def merge_guest_memory_to_user(user: Any, guest_token: str) -> CustomerMemory | None:
    cleaned_token = str(guest_token or '').strip()
    if not _is_authenticated_user(user) or not cleaned_token:
        return None

    try:
        with _sqlite_memory_guard(), transaction.atomic():
            guest_mem = (
                CustomerMemory.objects.select_for_update()
                .filter(user__isnull=True, guest_token=cleaned_token)
                .first()
            )
            if guest_mem is None:
                return CustomerMemory.objects.filter(user_id=user.pk).first()

            user_mem = (
                CustomerMemory.objects.select_for_update()
                .filter(user_id=user.pk)
                .first()
            )
            if user_mem is None:
                try:
                    with transaction.atomic():
                        guest_mem.user = user
                        guest_mem.guest_token = ''
                        guest_mem.save(update_fields=['user', 'guest_token', 'updated_at'])
                        return guest_mem
                except IntegrityError:
                    guest_mem.user = None
                    guest_mem.guest_token = cleaned_token
                    user_mem = (
                        CustomerMemory.objects.select_for_update()
                        .filter(user_id=user.pk)
                        .first()
                    )
                    if user_mem is None:
                        raise

            user_mem.dietary_restrictions = merge_unique_str_list(
                user_mem.dietary_restrictions,
                guest_mem.dietary_restrictions,
                normalizer=normalize_dietary_restriction_token,
                max_items=MAX_STORED_RESTRICTIONS,
            )
            user_mem.disliked_ingredients = merge_unique_str_list(
                user_mem.disliked_ingredients,
                guest_mem.disliked_ingredients,
                max_items=MAX_STORED_DISLIKED,
            )
            merged_favs: list[int] = []
            for raw_id in (
                *(user_mem.favorite_dish_ids or ()),
                *(guest_mem.favorite_dish_ids or ()),
            ):
                if (
                    isinstance(raw_id, int)
                    and not isinstance(raw_id, bool)
                    and raw_id > 0
                    and raw_id not in merged_favs
                ):
                    merged_favs.append(raw_id)
                if len(merged_favs) >= MAX_FAVORITE_DISH_IDS:
                    break
            user_mem.favorite_dish_ids = merged_favs
            if not user_mem.preferred_name and guest_mem.preferred_name:
                user_mem.preferred_name = guest_mem.preferred_name
            if not user_mem.preferred_phone and guest_mem.preferred_phone:
                user_mem.preferred_phone = guest_mem.preferred_phone
            if not user_mem.preferred_email and guest_mem.preferred_email:
                user_mem.preferred_email = guest_mem.preferred_email
            if not user_mem.preferred_address and guest_mem.preferred_address:
                user_mem.preferred_address = guest_mem.preferred_address
            if not user_mem.last_order_snapshot and guest_mem.last_order_snapshot:
                user_mem.last_order_snapshot = guest_mem.last_order_snapshot
            if guest_mem.rolling_profile_summary:
                user_mem.rolling_profile_summary = merge_profile_summary(
                    user_mem.rolling_profile_summary,
                    [guest_mem.rolling_profile_summary],
                    max_chars=MAX_ROLLING_PROFILE_SUMMARY_CHARS,
                )
            user_mem.save()
            guest_mem.delete()
            return user_mem
    except (DatabaseError, SynchronousOnlyOperation, ObjectDoesNotExist) as exc:
        logger.warning('Failed to merge guest customer memory into user: %s', exc)
        return None


def reset_upsell_cycle_for_session(session: ChatSession | None) -> bool:
    if session is None or session.pk is None:
        return False
    try:
        with transaction.atomic():
            updated = ChatSession.objects.filter(
                pk=session.pk,
                upsell_offered_in_order_cycle=True,
            ).update(upsell_offered_in_order_cycle=False)
        session.upsell_offered_in_order_cycle = False
        return updated > 0
    except (DatabaseError, SynchronousOnlyOperation) as exc:
        logger.warning('Failed to reset upsell cycle for session: %s', exc)
        return False


def reset_upsell_cycle_for_owner(
    *,
    user_id: int | None = None,
    guest_token: str = '',
) -> bool:
    try:
        if user_id is not None:
            with transaction.atomic():
                updated = ChatSession.objects.filter(
                    user_id=user_id,
                    status__in=_ACTIVE_SESSION_STATUSES,
                    upsell_offered_in_order_cycle=True,
                ).update(upsell_offered_in_order_cycle=False)
            return updated > 0
        cleaned_token = str(guest_token or '').strip()
        if not cleaned_token:
            return False
        with transaction.atomic():
            updated = ChatSession.objects.filter(
                user__isnull=True,
                guest_token=cleaned_token,
                status__in=_ACTIVE_SESSION_STATUSES,
                upsell_offered_in_order_cycle=True,
            ).update(upsell_offered_in_order_cycle=False)
        return updated > 0
    except (DatabaseError, SynchronousOnlyOperation) as exc:
        logger.warning('Failed to reset upsell cycle for owner: %s', exc)
        return False


def reset_upsell_cycle_for_request(request: HttpRequest | None) -> bool:
    if request is None:
        return False
    req_user = getattr(request, 'user', None)
    if _is_authenticated_user(req_user):
        return reset_upsell_cycle_for_owner(user_id=req_user.pk)
    token = str(get_guest_token(request, create=False) or '').strip()
    return reset_upsell_cycle_for_owner(guest_token=token)


_INVISIBLE_UNICODE_RE = re.compile(
    r'[\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff\u00ad]'
)
_PROMPT_DELIMITER_RE = re.compile(
    r'(?:\[\s*/?\s*(?:КОНТЕКСТ(?:\s+ПОТОЧНОГО\s+КЛІЄНТА)?|SYSTEM|INST|ASSISTANT|USER)\s*\]'
    r'|<\s*/?\s*(?:thought|system|instruction)\s*>|<<<|>>>)',
    re.IGNORECASE,
)


def sanitize_prompt_context_value(value: Any) -> str:
    cleaned = _INVISIBLE_UNICODE_RE.sub('', str(value or ''))
    cleaned = _PROMPT_DELIMITER_RE.sub(' ', cleaned)
    return ' '.join(cleaned.split()).strip()


def format_customer_memory_context(memory: CustomerMemory | None) -> str:
    if memory is None:
        return ''
    lines: list[str] = []
    if memory.dietary_restrictions:
        restrictions_str = ', '.join(
            cleaned
            for item in memory.dietary_restrictions
            if (cleaned := sanitize_prompt_context_value(item))
        )
        if restrictions_str:
            lines.append(f'Дієтичні обмеження та алергени: {restrictions_str}')
    if memory.disliked_ingredients:
        disliked_str = ', '.join(
            cleaned
            for item in memory.disliked_ingredients
            if (cleaned := sanitize_prompt_context_value(item))
        )
        if disliked_str:
            lines.append(f'Небажані інгредієнти: {disliked_str}')

    contacts: list[str] = []
    if memory.preferred_name:
        safe_name = sanitize_prompt_context_value(memory.preferred_name)
        if safe_name:
            contacts.append(f"ім'я: {safe_name}")
    if memory.preferred_phone:
        safe_phone = sanitize_prompt_context_value(memory.preferred_phone)
        if safe_phone:
            contacts.append(f'тел.: {safe_phone}')
    if memory.preferred_email:
        safe_email = sanitize_prompt_context_value(memory.preferred_email)
        if safe_email:
            contacts.append(f'email: {safe_email}')
    if memory.preferred_address:
        safe_address = sanitize_prompt_context_value(memory.preferred_address)
        if safe_address:
            contacts.append(f'адреса: {safe_address}')
    if contacts:
        lines.append('Збережені контакти: ' + '; '.join(contacts))

    if memory.favorite_dish_ids:
        fav_ids = [
            int(d_id)
            for d_id in memory.favorite_dish_ids[:MAX_FAVORITE_DISH_IDS]
            if isinstance(d_id, int) and d_id > 0
        ]
        if fav_ids:
            titles_by_id = dict(
                Dish.objects.filter(
                    id__in=fav_ids,
                    is_available=True,
                    category__is_active=True,
                ).values_list('id', 'title')
            )
            fav_titles = [
                sanitize_prompt_context_value(titles_by_id[d_id])
                for d_id in fav_ids
                if d_id in titles_by_id and sanitize_prompt_context_value(titles_by_id[d_id])
            ]
            if fav_titles:
                lines.append('Улюблені страви: ' + ', '.join(fav_titles))

    if isinstance(memory.last_order_snapshot, dict) and memory.last_order_snapshot:
        order_num = sanitize_prompt_context_value(memory.last_order_snapshot.get('order_number'))
        total_amt = sanitize_prompt_context_value(memory.last_order_snapshot.get('total_amount'))
        items = memory.last_order_snapshot.get('items')
        item_parts: list[str] = []
        if isinstance(items, list):
            for it in items[:4]:
                if isinstance(it, dict) and it.get('title'):
                    safe_title = sanitize_prompt_context_value(it['title'])
                    qty = it.get('quantity') or 1
                    if safe_title:
                        item_parts.append(f'{safe_title} x{qty}')
        if order_num:
            items_txt = f" ({', '.join(item_parts)})" if item_parts else ''
            total_txt = f' — {total_amt} грн' if total_amt else ''
            lines.append(f'Останнє замовлення: {order_num}{total_txt}{items_txt}')

    if memory.rolling_profile_summary and memory.rolling_profile_summary.strip():
        clamped_profile = truncate_summary_text(
            sanitize_prompt_context_value(memory.rolling_profile_summary),
            MAX_ROLLING_PROFILE_SUMMARY_CHARS,
        )
        if clamped_profile:
            lines.append(f'Історія звернень: {clamped_profile}')

    if not lines:
        return ''
    return 'ПРОФІЛЬ ТА ПАМʼЯТЬ КЛІЄНТА:\n' + '\n'.join(f'- {line}' for line in lines)


def format_session_summary_context(session: ChatSession | None) -> str:
    if session is None:
        return ''
    summary = sanitize_prompt_context_value(session.compressed_summary)
    if not summary:
        return ''
    clamped = truncate_summary_text(summary, MAX_COMPRESSED_SUMMARY_CHARS)
    return f'СТИСЛЕ РЕЗЮМЕ ПОПЕРЕДНЬОЇ ЧАСТИНИ ДІАЛОГУ:\n{clamped}'


def load_unsummarized_session_messages(session: ChatSession) -> list[dict[str, Any]]:
    cursor = int(session.summarized_up_to_msg_id or 0)
    rows = (
        session.messages.filter(
            id__gt=cursor,
            role__in=_DIALOGUE_ROLES,
        )
        .order_by('id')
        .values('id', 'role', 'content')
    )
    return [
        {
            'id': int(row['id']),
            'role': str(row['role']),
            'content': str(row['content'] or ''),
        }
        for row in rows
    ]


def apply_session_compression(
    session: ChatSession,
    *,
    summary_text: str,
    new_summarized_up_to_msg_id: int,
) -> bool:
    clamped_summary = truncate_summary_text(summary_text, MAX_COMPRESSED_SUMMARY_CHARS)
    if not clamped_summary or new_summarized_up_to_msg_id <= 0:
        return False

    with _sqlite_memory_guard(), transaction.atomic():
        locked = (
            ChatSession.objects.select_for_update()
            .filter(pk=session.pk)
            .first()
        )
        if locked is None:
            return False
        if locked.summarized_up_to_msg_id >= new_summarized_up_to_msg_id:
            session.compressed_summary = locked.compressed_summary
            session.summarized_up_to_msg_id = locked.summarized_up_to_msg_id
            return False

        locked.compressed_summary = clamped_summary
        locked.summarized_up_to_msg_id = new_summarized_up_to_msg_id
        locked.save(
            update_fields=[
                'compressed_summary',
                'summarized_up_to_msg_id',
                'updated_at',
            ]
        )
        session.compressed_summary = locked.compressed_summary
        session.summarized_up_to_msg_id = locked.summarized_up_to_msg_id
        return True


def _extract_stream_chunk_text(chunk: Any) -> str:
    data = getattr(chunk, 'data', None)
    if data is None:
        return ''
    choices = getattr(data, 'choices', None)
    if not choices:
        return ''
    delta = getattr(choices[0], 'delta', None)
    if delta is None:
        return ''
    content = getattr(delta, 'content', None)
    if not content:
        return ''
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict) and part.get('type', 'text') == 'text':
                txt = part.get('text')
                if isinstance(txt, str):
                    parts.append(txt)
            else:
                part_type = getattr(part, 'type', None)
                if part_type in (None, 'text'):
                    txt = getattr(part, 'text', None)
                    if isinstance(txt, str):
                        parts.append(txt)
        return ''.join(parts)
    return ''


async def _close_stream_safely(stream: Any) -> None:
    close_fn = getattr(stream, 'close', None)
    if callable(close_fn) and inspect.iscoroutinefunction(close_fn):
        await close_fn()


async def summarize_messages_with_gemini(
    existing_summary: str,
    messages: Sequence[dict[str, Any]],
    *,
    client: Any = None,
    api_key: str = '',
    model: str = '',
    timeout_ms: int | None = None,
) -> str:
    resolved_model = (
        str(model or '').strip()
        or str(getattr(settings, 'GEMINI_FALLBACK_MODEL', DEFAULT_GEMINI_FALLBACK_MODEL) or '').strip()
        or str(getattr(settings, 'GEMINI_MODEL', DEFAULT_GEMINI_MODEL) or '').strip()
        or DEFAULT_GEMINI_MODEL
    )
    resolved_timeout = (
        int(timeout_ms)
        if timeout_ms is not None and int(timeout_ms) > 0
        else int(getattr(settings, 'GEMINI_TIMEOUT_MS', DEFAULT_GEMINI_TIMEOUT_MS))
    )
    resolved_key = (
        str(api_key or '').strip()
        or str(getattr(settings, 'GEMINI_API_KEY', '') or '').strip()
    )

    transcript_lines: list[str] = []
    if existing_summary and existing_summary.strip():
        transcript_lines.append(f'Попереднє резюме: {existing_summary.strip()}')
    transcript_lines.append('Нові репліки для стиснення:')
    for msg in messages:
        role = str(msg.get('role') or MessageRole.USER)
        content = ' '.join(str(msg.get('content') or '').split()).strip()
        if content:
            transcript_lines.append(f'[{role}] {content}')

    prompt_messages = [
        {'role': 'system', 'content': SUMMARY_SYSTEM_PROMPT},
        {'role': 'user', 'content': '\n'.join(transcript_lines)},
    ]

    async def _run_with_client(active_client: Any) -> str:
        stream = await active_client.chat.stream_async(
            model=resolved_model,
            messages=prompt_messages,
            temperature=SUMMARY_TEMPERATURE,
            max_tokens=SUMMARY_MAX_TOKENS,
            timeout_ms=resolved_timeout,
        )
        chunks: list[str] = []
        try:
            async for chunk in stream:
                txt = _extract_stream_chunk_text(chunk)
                if txt:
                    chunks.append(txt)
        finally:
            await _close_stream_safely(stream)
        summary = truncate_summary_text(''.join(chunks), MAX_COMPRESSED_SUMMARY_CHARS)
        if not summary:
            raise ValueError('Gemini returned an empty conversation summary.')
        return summary

    if client is not None:
        return await _run_with_client(client)

    if not resolved_key:
        raise ValueError('GEMINI_API_KEY is not configured for memory summarization.')

    async with GeminiClient(api_key=resolved_key, timeout_ms=resolved_timeout) as own_client:
        return await _run_with_client(own_client)


def _refresh_session_summary_state(session: ChatSession) -> tuple[str, int, list[dict[str, Any]]]:
    db_session = (
        ChatSession.objects.filter(pk=session.pk)
        .only('compressed_summary', 'summarized_up_to_msg_id')
        .first()
    )
    if db_session is None:
        return session.compressed_summary, int(session.summarized_up_to_msg_id or 0), []
    session.compressed_summary = db_session.compressed_summary
    session.summarized_up_to_msg_id = db_session.summarized_up_to_msg_id
    unsummarized = load_unsummarized_session_messages(session)
    return session.compressed_summary, int(session.summarized_up_to_msg_id or 0), unsummarized


async def compress_session_history_async(
    session: ChatSession | None,
    *,
    client: Any = None,
    api_key: str = '',
    model: str = '',
    timeout_ms: int | None = None,
    trigger_count: int | None = None,
    keep_raw_count: int = RAW_RECENT_MESSAGES_COUNT,
) -> CompressionOutcome:
    if session is None or session.pk is None:
        return CompressionOutcome(
            compressed=False,
            summary='',
            summarized_up_to_msg_id=0,
            summarized_count=0,
            raw_tail_count=0,
        )

    try:
        existing_summary, current_cursor, unsummarized = await sync_to_async(
            _refresh_session_summary_state,
            thread_sensitive=True,
        )(session)
    except (DatabaseError, SynchronousOnlyOperation, ObjectDoesNotExist) as exc:
        logger.warning(
            'Failed to load session history for compression (%s): %s',
            session.session_uuid,
            exc,
        )
        return CompressionOutcome(
            compressed=False,
            summary=str(session.compressed_summary or ''),
            summarized_up_to_msg_id=int(session.summarized_up_to_msg_id or 0),
            summarized_count=0,
            raw_tail_count=0,
            error=str(exc),
        )

    window = compute_compression_window(
        unsummarized,
        summarized_up_to_msg_id=current_cursor,
        trigger_count=trigger_count,
        keep_raw_count=keep_raw_count,
    )
    if not window.should_compress:
        return CompressionOutcome(
            compressed=False,
            summary=existing_summary,
            summarized_up_to_msg_id=current_cursor,
            summarized_count=0,
            raw_tail_count=len(window.raw_tail),
        )

    try:
        summary_text = await summarize_messages_with_gemini(
            existing_summary,
            window.to_summarize,
            client=client,
            api_key=api_key,
            model=model,
            timeout_ms=timeout_ms,
        )
    except _SUMMARY_ERRORS as exc:
        logger.warning(
            'Gemini memory summarization failed for session %s: %s',
            session.session_uuid,
            exc,
        )
        return CompressionOutcome(
            compressed=False,
            summary=existing_summary,
            summarized_up_to_msg_id=current_cursor,
            summarized_count=0,
            raw_tail_count=len(window.raw_tail),
            error=str(exc),
        )

    try:
        applied = await sync_to_async(
            apply_session_compression,
            thread_sensitive=True,
        )(
            session,
            summary_text=summary_text,
            new_summarized_up_to_msg_id=window.new_summarized_up_to_msg_id,
        )
    except (DatabaseError, SynchronousOnlyOperation, ObjectDoesNotExist) as exc:
        logger.warning(
            'Failed to persist compressed session summary (%s): %s',
            session.session_uuid,
            exc,
        )
        return CompressionOutcome(
            compressed=False,
            summary=existing_summary,
            summarized_up_to_msg_id=current_cursor,
            summarized_count=0,
            raw_tail_count=len(window.raw_tail),
            error=str(exc),
        )
    return CompressionOutcome(
        compressed=applied,
        summary=session.compressed_summary,
        summarized_up_to_msg_id=int(session.summarized_up_to_msg_id or 0),
        summarized_count=len(window.to_summarize) if applied else 0,
        raw_tail_count=len(window.raw_tail),
    )
