import re
import unicodedata
from typing import Any

from django.db import models
from django.utils.text import slugify

_CYRILLIC_APOSTROPHE_RE = re.compile(
    r"(?<=[а-яА-ЯіїєґІЇЄҐёъыэЁЪЫЭ])['’ʼ`](?=[а-яА-ЯіїєґІЇЄҐёъыэЁЪЫЭ])"
)

_INITIAL_CYRILLIC_MAP: dict[str, str] = {
    'є': 'ye',
    'Є': 'Ye',
    'ї': 'yi',
    'Ї': 'Yi',
    'й': 'y',
    'Й': 'Y',
    'ю': 'yu',
    'Ю': 'Yu',
    'я': 'ya',
    'Я': 'Ya',
}

_CYRILLIC_MAP: dict[str, str] = {
    'а': 'a',
    'А': 'A',
    'б': 'b',
    'Б': 'B',
    'в': 'v',
    'В': 'V',
    'г': 'h',
    'Г': 'H',
    'ґ': 'g',
    'Ґ': 'G',
    'д': 'd',
    'Д': 'D',
    'е': 'e',
    'Е': 'E',
    'є': 'ie',
    'Є': 'Ie',
    'ж': 'zh',
    'Ж': 'Zh',
    'з': 'z',
    'З': 'Z',
    'и': 'y',
    'И': 'Y',
    'і': 'i',
    'І': 'I',
    'ї': 'i',
    'Ї': 'I',
    'й': 'i',
    'Й': 'I',
    'к': 'k',
    'К': 'K',
    'л': 'l',
    'Л': 'L',
    'м': 'm',
    'М': 'M',
    'н': 'n',
    'Н': 'N',
    'о': 'o',
    'О': 'O',
    'п': 'p',
    'П': 'P',
    'р': 'r',
    'Р': 'R',
    'с': 's',
    'С': 'S',
    'т': 't',
    'Т': 'T',
    'у': 'u',
    'У': 'U',
    'ф': 'f',
    'Ф': 'F',
    'х': 'kh',
    'Х': 'Kh',
    'ц': 'ts',
    'Ц': 'Ts',
    'ч': 'ch',
    'Ч': 'Ch',
    'ш': 'sh',
    'Ш': 'Sh',
    'щ': 'shch',
    'Щ': 'Shch',
    'ь': '',
    'Ь': '',
    'ю': 'iu',
    'Ю': 'Iu',
    'я': 'ia',
    'Я': 'Ia',
    'ё': 'yo',
    'Ё': 'Yo',
    'ъ': '',
    'Ъ': '',
    'ы': 'y',
    'Ы': 'Y',
    'э': 'e',
    'Э': 'E',
}


def transliterate_to_ascii(text: str) -> str:
    if not text:
        return ''
    cleaned = _CYRILLIC_APOSTROPHE_RE.sub('', str(text))
    parts: list[str] = []
    idx = 0
    length = len(cleaned)
    while idx < length:
        pair = cleaned[idx : idx + 2]
        if pair == 'зг':
            parts.append('zgh')
            idx += 2
            continue
        if pair == 'Зг':
            parts.append('Zgh')
            idx += 2
            continue
        if pair == 'ЗГ':
            parts.append('ZGH')
            idx += 2
            continue
        ch = cleaned[idx]
        is_word_start = idx == 0 or not cleaned[idx - 1].isalpha()
        if is_word_start and ch in _INITIAL_CYRILLIC_MAP:
            parts.append(_INITIAL_CYRILLIC_MAP[ch])
        elif ch in _CYRILLIC_MAP:
            parts.append(_CYRILLIC_MAP[ch])
        elif ch.isascii():
            parts.append(ch)
        else:
            parts.append(
                unicodedata.normalize('NFKD', ch).encode('ascii', 'ignore').decode('ascii')
            )
        idx += 1
    return ''.join(parts)


def _generate_unique_slug(
    model_cls: type[models.Model],
    source_text: str,
    *,
    fallback: str,
    max_length: int,
    instance_pk: Any = None,
) -> str:
    base = slugify(transliterate_to_ascii(source_text), allow_unicode=False) or fallback
    base = base[:max_length].rstrip('-') or fallback[:max_length]
    candidate = base
    counter = 2
    queryset = model_cls._default_manager.all()
    if instance_pk is not None:
        queryset = queryset.exclude(pk=instance_pk)
    while queryset.filter(slug=candidate).exists():
        suffix = f'-{counter}'
        trimmed = (
            base[: max_length - len(suffix)].rstrip('-')
            or fallback[: max_length - len(suffix)]
        )
        candidate = f'{trimmed}{suffix}'
        counter += 1
    return candidate
