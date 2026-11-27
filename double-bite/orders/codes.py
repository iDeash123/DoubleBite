import re
import secrets

ORDER_CODE_PREFIX = 'DB'
ORDER_CODE_DIGITS = '23456789'
ORDER_CODE_LETTERS = 'ABCDEFGHJKMNPQRSTUVWXYZ'
ORDER_CODE_ALPHABET = ORDER_CODE_DIGITS + ORDER_CODE_LETTERS
ORDER_CODE_BODY_LENGTH = 8
MIN_ORDER_CODE_LETTERS = 2
MIN_ORDER_CODE_DIGITS = 2

ALPHANUMERIC_ORDER_CODE_RE = re.compile(
    r'^DB-[2-9A-HJ-KM-NP-Z]{4}-[2-9A-HJ-KM-NP-Z]{4}\Z'
)
_SEPARATORS_RE = re.compile(r'[\s#№\-\u2010-\u2015\u2212]+')
_ASCII_ALNUM_BODY_RE = re.compile(r'^[A-Z0-9]{8}\Z')
_EXPLICIT_LEGACY_DB_RE = re.compile(
    r'^[\s#№]*DB[\s\-\u2010-\u2015\u2212]+([0-9]+)[\s]*\Z'
)
_LEGACY_DB_NUMBER_RE = re.compile(
    r'^DB([0-9]{1,5}|[0-9]{7,}|[0-9]*[01][0-9]*)\Z'
)
_MAX_SAMPLING_ATTEMPTS = 64


def strip_order_code_separators(raw: str | None) -> str:
    if raw is None or isinstance(raw, bool):
        return ''
    text = raw if isinstance(raw, str) else str(raw)
    return _SEPARATORS_RE.sub('', text.upper())


def is_valid_alphanumeric_order_number(value: str) -> bool:
    if not isinstance(value, str):
        return False
    if not ALPHANUMERIC_ORDER_CODE_RE.fullmatch(value):
        return False
    body = f'{value[3:7]}{value[8:12]}'
    letter_count = sum(ch in ORDER_CODE_LETTERS for ch in body)
    digit_count = sum(ch in ORDER_CODE_DIGITS for ch in body)
    return (
        letter_count >= MIN_ORDER_CODE_LETTERS
        and digit_count >= MIN_ORDER_CODE_DIGITS
    )


def generate_alphanumeric_order_number() -> str:
    for _ in range(_MAX_SAMPLING_ATTEMPTS):
        body = ''.join(
            secrets.choice(ORDER_CODE_ALPHABET)
            for _ in range(ORDER_CODE_BODY_LENGTH)
        )
        candidate = f'{ORDER_CODE_PREFIX}-{body[:4]}-{body[4:]}'
        if is_valid_alphanumeric_order_number(candidate):
            return candidate

    chars = (
        [secrets.choice(ORDER_CODE_LETTERS) for _ in range(MIN_ORDER_CODE_LETTERS)]
        + [secrets.choice(ORDER_CODE_DIGITS) for _ in range(MIN_ORDER_CODE_DIGITS)]
        + [
            secrets.choice(ORDER_CODE_ALPHABET)
            for _ in range(
                ORDER_CODE_BODY_LENGTH
                - MIN_ORDER_CODE_LETTERS
                - MIN_ORDER_CODE_DIGITS
            )
        ]
    )
    for idx in range(len(chars) - 1, 0, -1):
        swap_idx = secrets.randbelow(idx + 1)
        chars[idx], chars[swap_idx] = chars[swap_idx], chars[idx]
    body = ''.join(chars)
    return f'{ORDER_CODE_PREFIX}-{body[:4]}-{body[4:]}'


def normalize_order_code(raw: str) -> str:
    if raw is None or isinstance(raw, bool):
        return ''
    text_upper = (raw if isinstance(raw, str) else str(raw)).upper()

    explicit_legacy = _EXPLICIT_LEGACY_DB_RE.fullmatch(text_upper)
    if explicit_legacy:
        return f'{ORDER_CODE_PREFIX}-{explicit_legacy.group(1)}'

    compact = strip_order_code_separators(text_upper)
    if not compact:
        return ''

    legacy_match = _LEGACY_DB_NUMBER_RE.fullmatch(compact)
    if legacy_match:
        return f'{ORDER_CODE_PREFIX}-{legacy_match.group(1)}'

    if (
        len(compact) == 10
        and compact.startswith(ORDER_CODE_PREFIX)
        and _ASCII_ALNUM_BODY_RE.fullmatch(compact[2:])
    ):
        body = compact[2:]
        return f'{ORDER_CODE_PREFIX}-{body[:4]}-{body[4:]}'

    if len(compact) == ORDER_CODE_BODY_LENGTH and _ASCII_ALNUM_BODY_RE.fullmatch(
        compact
    ):
        has_letter = any('A' <= ch <= 'Z' for ch in compact)
        has_digit = any('0' <= ch <= '9' for ch in compact)
        if has_letter and has_digit:
            return f'{ORDER_CODE_PREFIX}-{compact[:4]}-{compact[4:]}'

    return compact
