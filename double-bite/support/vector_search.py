import hashlib
import logging
import math
import os
import re
from collections.abc import Sequence
from decimal import Decimal
from typing import Any

import httpx
from config.constants import DEFAULT_GEMINI_EMBEDDING_MODEL
from django.conf import settings
from django.db import DatabaseError, connection
from django.db.models import Q, QuerySet
from menu.models import Dish

from support.models import FAQKnowledge

GEMINI_EMBEDDING_MODEL = DEFAULT_GEMINI_EMBEDDING_MODEL
GEMINI_API_BASE_URL = 'https://generativelanguage.googleapis.com/v1beta'

logger = logging.getLogger('support')

EMBEDDING_DIM = 1024
DEFAULT_EMBEDDING_TIMEOUT_MS = 15000
DEFAULT_MAX_COSINE_DISTANCE = 0.65
RRF_K = 60
_MAX_EMBED_BATCH_SIZE = 64

_EMBEDDING_EXCEPTIONS = (
    httpx.HTTPError,
    TimeoutError,
    OSError,
    ValueError,
    TypeError,
    AttributeError,
    RuntimeError,
)

_APOSTROPHES_RE = re.compile(r'[’ʼ`]')
_WORD_RE = re.compile(r"[0-9a-zа-яіїєґёъыэ']+")

_SEARCH_STOPWORDS = frozenset({
    'яка', 'які', 'який', 'яке', 'що', 'як', 'чи', 'де', 'коли', 'скільки',
    'хто', 'чому', 'куди', 'звідки', 'ви', 'вас', 'вам', 'ваші', 'ваша', 'ваше',
    'ваш', 'на', 'у', 'в', 'з', 'із', 'зі', 'до', 'від', 'за', 'по', 'про',
    'для', 'при', 'під', 'над', 'без', 'та', 'і', 'й', 'або', 'але', 'не',
    'це', 'є', 'буде', 'можна', 'треба', 'потрібно', 'скажіть', 'підкажіть',
    'хочу', 'дайте', 'порадь', 'порадьте', 'порекомендуй', 'порекомендуйте',
    'подбери', 'подберите', 'посоветуй', 'посоветуйте', 'мне', 'мені', 'якийсь',
    'какой', 'какая', 'какие', 'что', 'есть', 'или', 'можно', 'ли', 'сколько',
    'как', 'где', 'когда', 'with', 'for', 'the', 'and', 'can', 'how',
})

_UKRAINIAN_SUFFIXES = (
    'енням', 'енню', 'ення', 'анням', 'анню', 'ання',
    'ості', 'істю', 'ість',
    'ами', 'ями', 'ою', 'ею', 'єю',
    'ої', 'ій', 'ий', 'их', 'им', 'ый', 'ая', 'ое', 'ые', 'ых', 'ым',
    'ом', 'ем', 'єм', 'ов',
    'ів', 'їв', 'ей', 'ень', 'ань',
    'ах', 'ях', 'ам', 'ям',
    'єте', 'ємо', 'ють', 'уть', 'ати', 'яти', 'ити', 'іти', 'ать', 'ить',
    'а', 'я', 'у', 'ю', 'и', 'і', 'ї', 'о', 'е', 'є', 'ы',
)

_DISH_EQUIVALENCE_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ('рол', ('рол', 'ролл', 'roll')),
    ('суш', ('суші', 'суши', 'sushi')),
    ('піц', ('піц', 'пицц', 'pizza')),
    ('бургер', ('бургер', 'burger')),
    ('лосос', ('лосос', 'salmon')),
    ('тунц', ('тунец', 'тунц', 'tuna')),
    ('кревет', ('кревет', 'shrimp', 'prawn')),
    ('вугр', ('вугор', 'вугр', 'угор', 'угр', 'eel')),
    ('кур', ('курк', 'куряч', 'куриц', 'курин', 'chicken')),
    ('ялович', ('ялович', 'говядин', 'beef', 'wagyu')),
    ('салат', ('салат', 'salad')),
    ('боул', ('боул', 'bowl')),
    ('десерт', ('десерт', 'dessert')),
    ('нап', ('напо', 'напі', 'напит', 'drink')),
    ('лимонад', ('лимонад', 'lemonade')),
    ('гостр', ('гостр', 'остр', 'spicy')),
    ('веган', ('веган', 'vegan')),
    ('вегетаріан', ('вегетаріан', 'вегетариан', 'vegetarian')),
    ('запечен', ('запечен', 'запечён', 'baked')),
    ('темпур', ('темпур', 'tempura')),
    ('авокад', ('авокад', 'avocado')),
    ('гребін', ('гребін', 'гребеш', 'scallop')),
    ('краб', ('краб', 'crab')),
    ('паст', ('паст', 'pasta')),
)

_DISH_EXACT_OR_CHEESE_PREFIXES: tuple[str, ...] = (
    'сирн',
    'сырн',
    'cheese',
)
_DISH_EXACT_CHEESE_WORDS = frozenset({
    'сир',
    'сиру',
    'сиром',
    'сирі',
    'сыр',
    'сыра',
    'сыром',
})
_DISH_STEM_TO_SQL_PREFIXES: dict[str, tuple[str, ...]] = {
    canonical: prefixes for canonical, prefixes in _DISH_EQUIVALENCE_GROUPS
}
_DISH_STEM_TO_SQL_PREFIXES['сир'] = ('сир', 'сыр', 'cheese')

_FAQ_SYNONYM_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ('оплат', ('оплат', 'pay', 'payment')),
    ('способ', ('способ', 'метод', 'method')),
    ('доставк', ('доставк', 'доставл', 'deliver')),
    ('робот', ('робот', 'работ', 'work')),
    ('годин', ('годин', 'врем', 'hour')),
    ('графік', ('графік', 'график', 'schedul')),
    ('мінімал', ('мінімал', 'минимал', 'minim')),
    ('сум', ('сум', 'сумм', 'amount', 'total')),
    ('замовл', ('замовл', 'заказ', 'order')),
    ('скасув', ('скасув', 'отмен', 'cancel')),
    ('поверн', ('поверн', 'возврат', 'refund')),
    ('змін', ('змін', 'измен', 'change')),
    ('статус', ('статус', 'status')),
    ('трекінг', ('трекінг', 'отслеж', 'track')),
    ('карт', ('карт', 'card')),
    ('готівк', ('готівк', 'наличн', 'cash')),
    ("кур'єр", ("кур'єр", 'курьер', 'courier')),
    ('безкоштовн', ('безкоштовн', 'бесплатн', 'free')),
    ('вартіст', ('вартіст', 'стоимост', 'стоит', 'цін', 'цен', 'cost', 'price')),
    ('чек', ('чек', 'квитанц', 'receipt')),
)


def _is_testing_env() -> bool:
    if hasattr(settings, 'is_testing'):
        return bool(settings.is_testing)
    if hasattr(settings, 'IS_TESTING'):
        return bool(settings.IS_TESTING)
    try:
        from config import settings as config_settings
    except ImportError:
        return False
    return bool(getattr(config_settings, 'is_testing', False))


def _should_use_mock_embedding() -> bool:
    raw = os.getenv('TEST_USE_MOCK_EMBEDDING')
    if raw is not None:
        cleaned = raw.strip().lower()
        if cleaned:
            return cleaned in ('1', 'true', 'yes', 'on')
    return _is_testing_env()


def get_gemini_embedding_model() -> str:
    raw = (
        (os.getenv('GEMINI_EMBEDDING_MODEL') or '').strip()
        or str(
            getattr(settings, 'GEMINI_EMBEDDING_MODEL', DEFAULT_GEMINI_EMBEDDING_MODEL)
            or ''
        ).strip()
        or DEFAULT_GEMINI_EMBEDDING_MODEL
    )
    if raw.startswith('models/'):
        raw = raw[len('models/') :].strip()
    return raw or DEFAULT_GEMINI_EMBEDDING_MODEL


def _resolve_embedding_timeout_ms(timeout_ms: int | None) -> int:
    if timeout_ms is not None:
        parsed = int(timeout_ms)
        return parsed if parsed > 0 else DEFAULT_EMBEDDING_TIMEOUT_MS
    raw = os.getenv('GEMINI_EMBEDDING_TIMEOUT_MS', '').strip()
    if raw:
        try:
            parsed = int(raw)
            if parsed > 0:
                return parsed
        except ValueError:
            logger.warning('Invalid GEMINI_EMBEDDING_TIMEOUT_MS value: %r', raw)
    return DEFAULT_EMBEDDING_TIMEOUT_MS


def _resolve_max_cosine_distance(max_distance: float | None) -> float:
    if max_distance is not None:
        val = float(max_distance)
        if math.isfinite(val) and 0.0 <= val <= 2.0:
            return val
    raw = getattr(settings, 'RAG_MAX_COSINE_DISTANCE', None)
    if raw is None:
        raw = os.getenv('RAG_MAX_COSINE_DISTANCE', '').strip() or None
    if raw is not None:
        try:
            val = float(raw)
            if math.isfinite(val) and 0.0 <= val <= 2.0:
                return val
        except (ValueError, TypeError):
            logger.warning('Invalid RAG_MAX_COSINE_DISTANCE value: %r', raw)
    return DEFAULT_MAX_COSINE_DISTANCE


def _get_gemini_api_key() -> str:
    return (
        os.getenv('GEMINI_API_KEY')
        or getattr(settings, 'GEMINI_API_KEY', '')
        or ''
    ).strip()


def _normalize(vec: list[float]) -> list[float] | None:
    if not vec or not all(math.isfinite(x) for x in vec):
        return None
    norm = math.sqrt(sum(x * x for x in vec))
    if norm <= 0.0 or not math.isfinite(norm):
        return None
    return [x / norm for x in vec]


def _is_valid_vector(vec: Any, dim: int = EMBEDDING_DIM) -> bool:
    if vec is None:
        return False
    try:
        values = [float(x) for x in vec]
    except (TypeError, ValueError):
        return False
    if len(values) != dim or not all(math.isfinite(x) for x in values):
        return False
    norm = math.sqrt(sum(x * x for x in values))
    return norm > 0.0 and math.isfinite(norm)


def _gemini_embed_request(
    texts: list[str], dim: int, api_key: str, timeout_ms: int
) -> list[list[float] | None]:
    model_name = get_gemini_embedding_model()
    model_path = f'models/{model_name}'
    body = {
        'requests': [
            {
                'model': model_path,
                'content': {'parts': [{'text': t}]},
                'outputDimensionality': dim,
            }
            for t in texts
        ]
    }
    response = httpx.post(
        f'{GEMINI_API_BASE_URL}/{model_path}:batchEmbedContents',
        json=body,
        headers={'x-goog-api-key': api_key},
        timeout=timeout_ms / 1000,
    )
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        return [None] * len(texts)
    items = payload.get('embeddings')
    if not isinstance(items, list):
        return [None] * len(texts)
    out: list[list[float] | None] = [None] * len(texts)
    for pos, item in enumerate(items[: len(texts)]):
        values = item.get('values') if isinstance(item, dict) else None
        if not isinstance(values, list) or len(values) != dim:
            logger.warning(
                'Ignoring Gemini embedding with invalid shape (expected %d, got %s).',
                dim,
                len(values) if isinstance(values, list) else type(values).__name__,
            )
            continue
        out[pos] = _normalize([float(x) for x in values])
    return out


def build_dish_embedding_text(dish: Dish) -> str:
    parts: list[str] = []
    if getattr(dish, 'title', None):
        parts.append(str(dish.title).strip())
    category = getattr(dish, 'category', None)
    if category is not None and getattr(category, 'name', None):
        parts.append(str(category.name).strip())
    description = str(getattr(dish, 'description', '') or '').strip()
    if description:
        parts.append(description)
    ingredients = str(getattr(dish, 'ingredients', '') or '').strip()
    if ingredients and ingredients != description:
        parts.append(ingredients)
    if getattr(dish, 'allergens', None):
        parts.append(str(dish.allergens).strip())
    allergen_codes = getattr(dish, 'allergen_codes', None)
    if isinstance(allergen_codes, (list, tuple)) and allergen_codes:
        joined_codes = ' '.join(
            str(code).strip().lower() for code in allergen_codes if str(code).strip()
        )
        if joined_codes:
            parts.append(joined_codes)
    return ' '.join(part for part in parts if part)


def build_faq_embedding_text(faq: FAQKnowledge) -> str:
    parts: list[str] = []
    if getattr(faq, 'question', None):
        parts.append(str(faq.question).strip())
    if getattr(faq, 'answer', None):
        parts.append(str(faq.answer).strip())
    if getattr(faq, 'category', None):
        parts.append(str(faq.category).strip())
    return ' '.join(part for part in parts if part)


def generate_mock_embedding(text: str, dim: int = EMBEDDING_DIM) -> list[float]:
    cleaned = text.strip().lower()
    if not cleaned:
        return [0.0] * dim

    vec = [0.0] * dim
    for word in cleaned.split():
        h = int(hashlib.sha256(word.encode('utf-8')).hexdigest(), 16)
        for j in range(dim):
            bit = (h >> (j % 64)) & 1
            val = 1.0 if bit else -1.0
            vec[j] += val / (1.0 + (j % 10))

    norm = math.sqrt(sum(x * x for x in vec))
    if norm > 0:
        vec = [x / norm for x in vec]
    return vec


def get_embedding(
    text: str,
    dim: int = EMBEDDING_DIM,
    timeout_ms: int | None = None,
) -> list[float] | None:
    if _should_use_mock_embedding():
        return generate_mock_embedding(text, dim=dim)

    if not text or not text.strip():
        return None

    api_key = _get_gemini_api_key()
    if not api_key:
        logger.warning('GEMINI_API_KEY is not configured; cannot generate embedding.')
        return None

    resolved_timeout = _resolve_embedding_timeout_ms(timeout_ms)
    try:
        return _gemini_embed_request([text], dim, api_key, resolved_timeout)[0]
    except _EMBEDDING_EXCEPTIONS as exc:
        logger.warning('Gemini embedding request failed: %s', exc)
        return None


def get_embeddings_batch(
    texts: Sequence[str],
    dim: int = EMBEDDING_DIM,
    timeout_ms: int | None = None,
) -> list[list[float] | None]:
    texts_list = list(texts)
    if not texts_list:
        return []

    if _should_use_mock_embedding():
        return [generate_mock_embedding(t, dim=dim) for t in texts_list]

    api_key = _get_gemini_api_key()
    if not api_key:
        logger.warning(
            'GEMINI_API_KEY is not configured; cannot generate batch embeddings.'
        )
        return [None] * len(texts_list)

    resolved_timeout = _resolve_embedding_timeout_ms(timeout_ms)
    results: list[list[float] | None] = [None] * len(texts_list)

    for start in range(0, len(texts_list), _MAX_EMBED_BATCH_SIZE):
        indices = [
            i
            for i in range(start, min(start + _MAX_EMBED_BATCH_SIZE, len(texts_list)))
            if texts_list[i] and texts_list[i].strip()
        ]
        if not indices:
            continue
        try:
            vecs = _gemini_embed_request(
                [texts_list[i] for i in indices], dim, api_key, resolved_timeout
            )
        except _EMBEDDING_EXCEPTIONS as exc:
            logger.warning('Gemini batch embedding request failed: %s', exc)
            continue
        for idx, vec in zip(indices, vecs, strict=True):
            results[idx] = vec

    return results


def cosine_similarity(v1: Sequence[float], v2: Sequence[float]) -> float:
    dot = sum(a * b for a, b in zip(v1, v2, strict=False))
    norm1 = math.sqrt(sum(a * a for a in v1))
    norm2 = math.sqrt(sum(b * b for b in v2))
    if norm1 == 0 or norm2 == 0:
        return 0.0
    return float(dot / (norm1 * norm2))


def compute_rrf_scores(
    ranked_id_lists: Sequence[Sequence[int]],
    *,
    k: int = RRF_K,
) -> dict[int, float]:
    scores: dict[int, float] = {}
    safe_k = max(1, int(k))
    for ranked_ids in ranked_id_lists:
        seen: set[int] = set()
        rank = 0
        for item_id in ranked_ids:
            if item_id in seen:
                continue
            seen.add(item_id)
            rank += 1
            scores[item_id] = scores.get(item_id, 0.0) + (1.0 / (safe_k + rank))
    return scores


def rank_ids_by_rrf(
    ranked_id_lists: Sequence[Sequence[int]],
    *,
    k: int = RRF_K,
    limit: int | None = None,
) -> list[int]:
    scores = compute_rrf_scores(ranked_id_lists, k=k)
    ordered = sorted(scores.keys(), key=lambda item_id: (-scores[item_id], item_id))
    if limit is not None:
        return ordered[: max(0, limit)]
    return ordered


def _normalize_search_text(text: str) -> str:
    return _APOSTROPHES_RE.sub("'", str(text or '').casefold())


def _stem_suffix(word: str) -> str:
    if len(word) < 4:
        return word
    for suffix in _UKRAINIAN_SUFFIXES:
        if word.endswith(suffix):
            stem = word[: -len(suffix)]
            min_stem_len = 4 if len(suffix) == 1 and len(word) >= 5 else 3
            if len(stem) >= min_stem_len:
                return stem
    return word


def _stem_token(word: str) -> str:
    if word in _DISH_EXACT_CHEESE_WORDS or any(
        word.startswith(prefix) for prefix in _DISH_EXACT_OR_CHEESE_PREFIXES
    ):
        return 'сир'
    for canonical, prefixes in _DISH_EQUIVALENCE_GROUPS:
        for prefix in prefixes:
            if word.startswith(prefix):
                return canonical
    return _stem_suffix(word)


def stem_faq_token(word: str) -> str:
    for canonical, prefixes in _FAQ_SYNONYM_GROUPS:
        for prefix in prefixes:
            if word.startswith(prefix):
                return canonical
    return _stem_suffix(word)


def _tokenize_with_stems(text: str) -> tuple[set[str], set[str]]:
    tokens = set(_WORD_RE.findall(_normalize_search_text(text)))
    stems = {_stem_token(tok) for tok in tokens}
    return tokens, stems


def _tokenize_faq_with_stems(text: str) -> tuple[set[str], set[str]]:
    tokens = set(_WORD_RE.findall(_normalize_search_text(text)))
    stems = {stem_faq_token(tok) for tok in tokens}
    return tokens, stems


def _extract_tokens(query: str) -> list[str]:
    normalized = _normalize_search_text(query)
    raw_tokens = _WORD_RE.findall(normalized)
    if not raw_tokens:
        return []
    seen: set[str] = set()
    filtered: list[str] = []
    for tok in raw_tokens:
        if tok in seen:
            continue
        if len(tok) >= 3 and tok not in _SEARCH_STOPWORDS:
            seen.add(tok)
            filtered.append(tok)
    if not filtered:
        for tok in raw_tokens:
            if tok not in seen and tok not in _SEARCH_STOPWORDS:
                seen.add(tok)
                filtered.append(tok)
    if not filtered:
        for tok in raw_tokens:
            if tok not in seen:
                seen.add(tok)
                filtered.append(tok)
    return filtered


def _extract_search_terms(query: str) -> list[tuple[str, str]]:
    return [(tok, _stem_token(tok)) for tok in _extract_tokens(query)]


def extract_faq_terms(query: str) -> list[tuple[str, str]]:
    return [(tok, stem_faq_token(tok)) for tok in _extract_tokens(query)]


def _build_dish_text_search_q(term: str) -> Q:
    if connection.vendor == 'sqlite' and not term.isascii():
        variants = {
            term,
            term.lower(),
            term.capitalize(),
            term.upper(),
        }
        q_filter = Q()
        for variant in variants:
            q_filter |= (
                Q(title__icontains=variant)
                | Q(description__icontains=variant)
                | Q(ingredients__icontains=variant)
                | Q(category__name__icontains=variant)
            )
        return q_filter
    return (
        Q(title__icontains=term)
        | Q(description__icontains=term)
        | Q(ingredients__icontains=term)
        | Q(category__name__icontains=term)
    )


def _score_dish_lexical(
    dish: Dish,
    query_cf: str,
    terms: list[tuple[str, str]],
) -> int:
    title_cf = _normalize_search_text(dish.title)
    cat_cf = _normalize_search_text(dish.category.name if dish.category_id else '')
    ing_cf = _normalize_search_text(dish.ingredients)
    desc_cf = _normalize_search_text(dish.description)

    title_tokens, title_stems = _tokenize_with_stems(dish.title)
    cat_tokens, cat_stems = _tokenize_with_stems(cat_cf)
    ing_tokens, ing_stems = _tokenize_with_stems(dish.ingredients)
    desc_tokens, desc_stems = _tokenize_with_stems(dish.description)

    score = 0
    if len(query_cf) >= 3:
        if query_cf in title_cf:
            score += 20
        if query_cf in cat_cf:
            score += 12
        if query_cf in ing_cf:
            score += 10
        if query_cf in desc_cf:
            score += 8

    matched_terms = 0
    for kw, kw_stem in terms:
        term_matched = False

        if kw in title_tokens or (len(kw) >= 4 and kw in title_cf):
            score += 8
            term_matched = True
        elif kw_stem in title_stems or (
            len(kw_stem) >= 3 and any(t.startswith(kw_stem) for t in title_tokens)
        ):
            score += 6
            term_matched = True

        if kw in cat_tokens or (len(kw) >= 4 and kw in cat_cf):
            score += 6
            term_matched = True
        elif kw_stem in cat_stems or (
            len(kw_stem) >= 3 and any(t.startswith(kw_stem) for t in cat_tokens)
        ):
            score += 4
            term_matched = True

        if kw in ing_tokens or (len(kw) >= 4 and kw in ing_cf):
            score += 5
            term_matched = True
        elif kw_stem in ing_stems or (
            len(kw_stem) >= 3 and any(t.startswith(kw_stem) for t in ing_tokens)
        ):
            score += 3
            term_matched = True

        if kw in desc_tokens or (len(kw) >= 4 and kw in desc_cf):
            score += 4
            term_matched = True
        elif kw_stem in desc_stems or (
            len(kw_stem) >= 3 and any(t.startswith(kw_stem) for t in desc_tokens)
        ):
            score += 2
            term_matched = True

        if term_matched:
            matched_terms += 1

    if matched_terms > 0:
        score += matched_terms * 4
        if len(terms) > 1 and matched_terms == len(terms):
            score += 6

    return score


def _rank_dishes_lexical(
    base_qs: QuerySet[Dish],
    query: str,
    *,
    limit: int,
) -> tuple[list[int], dict[int, Dish]]:
    query_cf = _normalize_search_text(query).strip()
    if not query_cf or limit <= 0:
        return [], {}

    terms = _extract_search_terms(query_cf)
    search_tokens: set[str] = {query_cf}
    for kw, kw_stem in terms:
        if len(kw) >= 3:
            search_tokens.add(kw)
        if len(kw_stem) >= 3:
            search_tokens.add(kw_stem)
        for prefix in _DISH_STEM_TO_SQL_PREFIXES.get(kw_stem, ()):
            if len(prefix) >= 3:
                search_tokens.add(prefix)

    q_filter = Q()
    for token in sorted(search_tokens):
        q_filter |= _build_dish_text_search_q(token)

    candidates = list(
        base_qs.filter(q_filter)
        .select_related('category')
        .prefetch_related('options')
        .distinct()
    )
    scored: list[tuple[int, Dish]] = []
    for dish in candidates:
        lex_score = _score_dish_lexical(dish, query_cf, terms)
        if lex_score > 0:
            scored.append((lex_score, dish))

    scored.sort(key=lambda item: (-item[0], item[1].id))
    top_dishes = [dish for _, dish in scored[:limit]]
    return [dish.id for dish in top_dishes], {dish.id: dish for dish in top_dishes}


def _rank_dishes_vector(
    base_qs: QuerySet[Dish],
    query_vec: list[float],
    *,
    limit: int,
    max_distance: float,
) -> tuple[list[int], dict[int, Dish]]:
    if limit <= 0 or not _is_valid_vector(query_vec, dim=EMBEDDING_DIM):
        return [], {}

    embedded_qs = base_qs.filter(embedding__isnull=False)
    if connection.vendor == 'postgresql':
        try:
            from pgvector.django import CosineDistance

            vector_matches = list(
                embedded_qs.select_related('category')
                .prefetch_related('options')
                .annotate(distance=CosineDistance('embedding', query_vec))
                .filter(distance__lte=max_distance)
                .order_by('distance', 'id')[:limit]
            )
            return (
                [dish.id for dish in vector_matches],
                {dish.id: dish for dish in vector_matches},
            )
        except (
            ImportError,
            DatabaseError,
            ValueError,
            TypeError,
            RuntimeError,
        ) as exc:
            logger.warning('PostgreSQL pgvector dish search failed: %s', exc)
            return [], {}

    dishes_with_vec = list(
        embedded_qs.select_related('category').prefetch_related('options')
    )
    if not dishes_with_vec:
        return [], {}

    scored: list[tuple[float, int, Dish]] = []
    for dish in dishes_with_vec:
        if not _is_valid_vector(dish.embedding, dim=EMBEDDING_DIM):
            continue
        sim = cosine_similarity(query_vec, list(dish.embedding))
        dist = 1.0 - sim
        if math.isfinite(dist) and dist <= max_distance:
            scored.append((dist, dish.id, dish))
    scored.sort(key=lambda item: (item[0], item[1]))
    top_dishes = [item[2] for item in scored[:limit]]
    return [dish.id for dish in top_dishes], {dish.id: dish for dish in top_dishes}


def _safe_get_query_embedding(query: str) -> list[float] | None:
    try:
        return get_embedding(query)
    except _EMBEDDING_EXCEPTIONS as exc:
        logger.warning('Embedding generation failed, falling back to lexical search: %s', exc)
        return None


def search_dishes_hybrid(
    query: str,
    *,
    base_qs: QuerySet[Dish] | None = None,
    limit: int = 10,
    category_slug: str | None = None,
    only_available: bool = True,
    max_price: Decimal | float | int | None = None,
    is_vegetarian: bool | None = None,
    is_vegan: bool | None = None,
    is_spicy: bool | None = None,
    safe_for_pregnancy: bool | None = None,
    max_calories: int | None = None,
    exclude_allergens: Sequence[str] | None = None,
    max_distance: float | None = None,
) -> list[Dish]:
    cleaned = str(query or '').strip()
    if not cleaned or limit <= 0:
        return []

    if base_qs is None:
        from menu.selectors import filter_dishes

        base_qs = filter_dishes(
            category_slug=category_slug,
            query=None,
            max_price=max_price,
            is_vegetarian=is_vegetarian,
            is_vegan=is_vegan,
            is_spicy=is_spicy,
            safe_for_pregnancy=safe_for_pregnancy,
            max_calories=max_calories,
            exclude_allergens=exclude_allergens,
            only_available=only_available,
            prefetch_options=True,
        )

    pool_limit = max(limit * 3, 30)
    resolved_max_distance = _resolve_max_cosine_distance(max_distance)

    lexical_ids, dish_map = _rank_dishes_lexical(base_qs, cleaned, limit=pool_limit)

    vector_ids: list[int] = []
    query_vec = _safe_get_query_embedding(cleaned)
    if query_vec is not None:
        vector_ids, vec_dish_map = _rank_dishes_vector(
            base_qs,
            query_vec,
            limit=pool_limit,
            max_distance=resolved_max_distance,
        )
        dish_map.update(vec_dish_map)

    fused_ids = rank_ids_by_rrf(
        [lexical_ids, vector_ids],
        k=RRF_K,
        limit=limit,
    )
    return [dish_map[dish_id] for dish_id in fused_ids if dish_id in dish_map]


def search_dishes_semantic(
    query: str,
    limit: int = 5,
    category_slug: str | None = None,
    only_available: bool = True,
    max_price: Decimal | float | int | None = None,
    is_vegetarian: bool | None = None,
    max_calories: int | None = None,
    max_distance: float | None = None,
    *,
    is_vegan: bool | None = None,
    is_spicy: bool | None = None,
    safe_for_pregnancy: bool | None = None,
    exclude_allergens: Sequence[str] | None = None,
) -> list[Dish]:
    return search_dishes_hybrid(
        query=query,
        limit=limit,
        category_slug=category_slug,
        only_available=only_available,
        max_price=max_price,
        is_vegetarian=is_vegetarian,
        is_vegan=is_vegan,
        is_spicy=is_spicy,
        safe_for_pregnancy=safe_for_pregnancy,
        max_calories=max_calories,
        exclude_allergens=exclude_allergens,
        max_distance=max_distance,
    )


def score_faq_lexical(
    faq: FAQKnowledge,
    query_cf: str,
    terms: list[tuple[str, str]],
) -> int:
    q_cf = _normalize_search_text(faq.question)
    a_cf = _normalize_search_text(faq.answer)
    c_cf = _normalize_search_text(faq.category)

    q_tokens, q_stems = _tokenize_faq_with_stems(faq.question)
    a_tokens, a_stems = _tokenize_faq_with_stems(faq.answer)
    c_tokens, c_stems = _tokenize_faq_with_stems(faq.category)

    score = 0
    if len(query_cf) >= 3:
        if query_cf in q_cf:
            score += 20
        if query_cf in a_cf:
            score += 10
        if query_cf in c_cf:
            score += 8

    matched = 0
    for kw, kw_stem in terms:
        kw_matched = False
        if kw in q_tokens or (len(kw) >= 4 and kw in q_cf):
            score += 6
            kw_matched = True
        elif kw_stem in q_stems or (
            len(kw_stem) >= 4 and any(t.startswith(kw_stem) for t in q_tokens)
        ):
            score += 4
            kw_matched = True

        if kw in c_tokens or (len(kw) >= 4 and kw in c_cf):
            score += 4
            kw_matched = True
        elif kw_stem in c_stems or (
            len(kw_stem) >= 4 and any(t.startswith(kw_stem) for t in c_tokens)
        ):
            score += 2
            kw_matched = True

        if kw in a_tokens or (len(kw) >= 4 and kw in a_cf):
            score += 3
            kw_matched = True
        elif kw_stem in a_stems or (
            len(kw_stem) >= 4 and any(t.startswith(kw_stem) for t in a_tokens)
        ):
            score += 2
            kw_matched = True

        if kw_matched:
            matched += 1

    if matched > 0:
        score += matched * 4
        if len(terms) > 1 and matched == len(terms):
            score += 5
    return score


def _rank_faqs_vector(
    query_vec: list[float],
    *,
    limit: int,
    max_distance: float,
) -> tuple[list[int], dict[int, FAQKnowledge]]:
    if limit <= 0 or not _is_valid_vector(query_vec, dim=EMBEDDING_DIM):
        return [], {}

    embedded_qs = FAQKnowledge.objects.filter(is_active=True, embedding__isnull=False)
    if connection.vendor == 'postgresql':
        try:
            from pgvector.django import CosineDistance

            vector_matches = list(
                embedded_qs.annotate(distance=CosineDistance('embedding', query_vec))
                .filter(distance__lte=max_distance)
                .order_by('distance', 'id')[:limit]
            )
            return (
                [faq.id for faq in vector_matches],
                {faq.id: faq for faq in vector_matches},
            )
        except (
            ImportError,
            DatabaseError,
            ValueError,
            TypeError,
            RuntimeError,
        ) as exc:
            logger.warning('PostgreSQL pgvector FAQ search failed: %s', exc)
            return [], {}

    faqs_with_vec = list(embedded_qs)
    if not faqs_with_vec:
        return [], {}

    scored: list[tuple[float, int, FAQKnowledge]] = []
    for faq in faqs_with_vec:
        if not _is_valid_vector(faq.embedding, dim=EMBEDDING_DIM):
            continue
        sim = cosine_similarity(query_vec, list(faq.embedding))
        dist = 1.0 - sim
        if math.isfinite(dist) and dist <= max_distance:
            scored.append((dist, faq.id, faq))
    scored.sort(key=lambda item: (item[0], item[1]))
    top_faqs = [item[2] for item in scored[:limit]]
    return [faq.id for faq in top_faqs], {faq.id: faq for faq in top_faqs}


def search_faq_hybrid(
    query: str,
    *,
    lexical_ranked: Sequence[FAQKnowledge] | None = None,
    limit: int = 5,
    max_distance: float | None = None,
) -> list[FAQKnowledge]:
    cleaned = str(query or '').strip()
    if not cleaned or limit <= 0:
        return []

    pool_limit = max(limit * 3, 20)
    resolved_max_distance = _resolve_max_cosine_distance(max_distance)

    if lexical_ranked is not None:
        lexical_candidates = [faq for faq in lexical_ranked if faq.is_active][:pool_limit]
    else:
        query_cf = _normalize_search_text(cleaned)
        terms = extract_faq_terms(query_cf)
        scored: list[tuple[int, FAQKnowledge]] = []
        for faq in FAQKnowledge.objects.filter(is_active=True):
            lex_score = score_faq_lexical(faq, query_cf, terms)
            if lex_score > 0:
                scored.append((lex_score, faq))
        scored.sort(key=lambda item: (-item[0], item[1].id))
        lexical_candidates = [faq for _, faq in scored[:pool_limit]]

    lexical_ids = [faq.id for faq in lexical_candidates]
    faq_map: dict[int, FAQKnowledge] = {faq.id: faq for faq in lexical_candidates}

    vector_ids: list[int] = []
    query_vec = _safe_get_query_embedding(cleaned)
    if query_vec is not None:
        vector_ids, vec_faq_map = _rank_faqs_vector(
            query_vec,
            limit=pool_limit,
            max_distance=resolved_max_distance,
        )
        faq_map.update(vec_faq_map)

    fused_ids = rank_ids_by_rrf(
        [lexical_ids, vector_ids],
        k=RRF_K,
        limit=limit,
    )
    return [faq_map[faq_id] for faq_id in fused_ids if faq_id in faq_map]
