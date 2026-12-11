import base64
import hashlib
import io
import logging
import secrets
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from config.constants import (
    DEFAULT_AI_CHAT_MAX_ATTACHMENT_MB,
    DEFAULT_AI_CHAT_MAX_ATTACHMENTS,
)
from django.conf import settings
from django.core.exceptions import SynchronousOnlyOperation
from django.core.files.base import ContentFile
from django.http import HttpRequest
from django.urls import reverse
from orders.middleware import get_guest_token, get_pre_login_guest_token
from PIL import Image, ImageOps, UnidentifiedImageError

from support.models import ChatAttachment, ChatMessage, ChatSession
from support.permissions import is_support_operator

logger = logging.getLogger('support')

MAX_IMAGE_SIDE = 1600
WEBP_QUALITY = 85
WEBP_FALLBACK_QUALITY = 70
TELEGRAM_JPEG_QUALITY = 88

ALLOWED_IMAGE_MIMES = frozenset({
    'image/jpeg',
    'image/png',
    'image/webp',
})

ALLOWED_PILLOW_FORMATS: dict[str, str] = {
    'JPEG': 'image/jpeg',
    'PNG': 'image/png',
    'WEBP': 'image/webp',
}

AUDIO_EXTENSIONS = frozenset({
    '.ogg',
    '.oga',
    '.opus',
    '.mp3',
    '.wav',
    '.m4a',
    '.aac',
    '.flac',
    '.wma',
    '.amr',
    '.webm',
})

AUDIO_MIMES = frozenset({
    'application/ogg',
    'video/webm',
})

AUDIO_MP3_AAC_SYNC_PREFIXES = (
    b'\xff\xfb',
    b'\xff\xf3',
    b'\xff\xf2',
    b'\xff\xfa',
    b'\xff\xf1',
    b'\xff\xf9',
)

AUDIO_NOT_SUPPORTED_MESSAGE = (
    'Голосові повідомлення не підтримуються — будь ласка, напишіть текстом.'
)
UNSUPPORTED_MEDIA_MESSAGE = (
    'Підтримуються лише зображення у форматах JPEG, PNG або WebP.'
)


@dataclass(frozen=True)
class ValidatedImage:
    webp_bytes: bytes
    width: int
    height: int
    size_bytes: int
    sha256_hash: str
    original_mime: str


class MediaValidationError(ValueError):
    def __init__(self, message: str, *, error_code: str) -> None:
        super().__init__(message)
        self.error_code = error_code


def get_max_attachments() -> int:
    raw = getattr(settings, 'AI_CHAT_MAX_ATTACHMENTS', DEFAULT_AI_CHAT_MAX_ATTACHMENTS)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_AI_CHAT_MAX_ATTACHMENTS
    return max(1, value)


def get_max_attachment_mb() -> int:
    raw = getattr(
        settings,
        'AI_CHAT_MAX_ATTACHMENT_MB',
        DEFAULT_AI_CHAT_MAX_ATTACHMENT_MB,
    )
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_AI_CHAT_MAX_ATTACHMENT_MB
    return max(1, value)


def get_max_attachment_bytes() -> int:
    return get_max_attachment_mb() * 1024 * 1024


def _normalize_mime(raw_mime: str | None) -> str:
    cleaned = str(raw_mime or '').split(';', 1)[0].strip().lower()
    if cleaned == 'image/jpg':
        return 'image/jpeg'
    return cleaned


def _is_audio_metadata(filename: str, content_type: str) -> bool:
    mime = _normalize_mime(content_type)
    if mime.startswith('audio/') or mime in AUDIO_MIMES:
        return True
    suffix = Path(str(filename or '')).suffix.lower()
    return suffix in AUDIO_EXTENSIONS


def _is_audio_magic_bytes(raw_bytes: bytes) -> bool:
    if not raw_bytes:
        return False
    if raw_bytes.startswith((b'OggS', b'ID3', b'fLaC', b'#!AMR', b'\x1a\x45\xdf\xa3')):
        return True
    if len(raw_bytes) >= 12 and raw_bytes[:4] == b'RIFF' and raw_bytes[8:12] == b'WAVE':
        return True
    if (
        len(raw_bytes) >= 12
        and raw_bytes[4:8] == b'ftyp'
        and raw_bytes[8:12] in (b'M4A ', b'M4B ', b'M4P ')
    ):
        return True
    return len(raw_bytes) >= 2 and raw_bytes[:2] in AUDIO_MP3_AAC_SYNC_PREFIXES


def _encode_clean_webp(image: Image.Image, *, quality: int) -> bytes:
    clean = Image.frombytes(image.mode, image.size, image.tobytes())
    buf = io.BytesIO()
    clean.save(buf, format='WEBP', quality=quality, method=4)
    return buf.getvalue()


def validate_and_convert_image(
    raw_bytes: bytes,
    *,
    filename: str = '',
    content_type: str = '',
) -> ValidatedImage:
    if _is_audio_metadata(filename, content_type):
        raise MediaValidationError(
            AUDIO_NOT_SUPPORTED_MESSAGE,
            error_code='AUDIO_NOT_SUPPORTED',
        )

    if not isinstance(raw_bytes, (bytes, bytearray, memoryview)):
        raise MediaValidationError(
            UNSUPPORTED_MEDIA_MESSAGE,
            error_code='UNSUPPORTED_MEDIA_TYPE',
        )

    payload = bytes(raw_bytes)
    if _is_audio_magic_bytes(payload):
        raise MediaValidationError(
            AUDIO_NOT_SUPPORTED_MESSAGE,
            error_code='AUDIO_NOT_SUPPORTED',
        )

    max_mb = get_max_attachment_mb()
    max_bytes = max_mb * 1024 * 1024
    if len(payload) > max_bytes:
        raise MediaValidationError(
            f'Розмір файлу перевищує {max_mb} МБ.',
            error_code='FILE_TOO_LARGE',
        )

    if not payload:
        raise MediaValidationError(
            'Файл порожній або пошкоджений.',
            error_code='UNSUPPORTED_MEDIA_TYPE',
        )

    try:
        with Image.open(io.BytesIO(payload)) as probe:
            detected_format = str(probe.format or '').upper()
            probe.verify()
    except (
        UnidentifiedImageError,
        Image.DecompressionBombError,
        OSError,
        SyntaxError,
        ValueError,
    ) as exc:
        raise MediaValidationError(
            UNSUPPORTED_MEDIA_MESSAGE,
            error_code='UNSUPPORTED_MEDIA_TYPE',
        ) from exc

    if detected_format not in ALLOWED_PILLOW_FORMATS:
        raise MediaValidationError(
            UNSUPPORTED_MEDIA_MESSAGE,
            error_code='UNSUPPORTED_MEDIA_TYPE',
        )

    try:
        with Image.open(io.BytesIO(payload)) as opened:
            opened.load()
            transposed = ImageOps.exif_transpose(opened)
            has_alpha = 'A' in transposed.getbands() or (
                transposed.mode == 'P' and 'transparency' in transposed.info
            )
            target_mode = 'RGBA' if has_alpha else 'RGB'
            converted = transposed.convert(target_mode)
            if max(converted.width, converted.height) > MAX_IMAGE_SIDE:
                converted.thumbnail(
                    (MAX_IMAGE_SIDE, MAX_IMAGE_SIDE),
                    Image.Resampling.LANCZOS,
                )
            width, height = converted.size
            webp_bytes = _encode_clean_webp(converted, quality=WEBP_QUALITY)
            if len(webp_bytes) > max_bytes:
                webp_bytes = _encode_clean_webp(converted, quality=WEBP_FALLBACK_QUALITY)
    except (
        UnidentifiedImageError,
        Image.DecompressionBombError,
        OSError,
        SyntaxError,
        ValueError,
    ) as exc:
        raise MediaValidationError(
            UNSUPPORTED_MEDIA_MESSAGE,
            error_code='UNSUPPORTED_MEDIA_TYPE',
        ) from exc

    if len(webp_bytes) > max_bytes:
        raise MediaValidationError(
            f'Розмір файлу перевищує {max_mb} МБ.',
            error_code='FILE_TOO_LARGE',
        )

    return ValidatedImage(
        webp_bytes=webp_bytes,
        width=width,
        height=height,
        size_bytes=len(webp_bytes),
        sha256_hash=hashlib.sha256(webp_bytes).hexdigest(),
        original_mime=ALLOWED_PILLOW_FORMATS[detected_format],
    )


def extract_uploaded_files(request: HttpRequest) -> list[Any]:
    if not getattr(request, 'FILES', None):
        return []
    files = list(request.FILES.getlist('attachments[]'))
    files.extend(request.FILES.getlist('attachments'))
    return files


def validate_uploaded_images(uploaded_files: Sequence[Any]) -> list[ValidatedImage]:
    items = list(uploaded_files)
    if not items:
        return []

    max_count = get_max_attachments()
    if len(items) > max_count:
        raise MediaValidationError(
            f'Можна прикріпити не більше {max_count} зображень за одне повідомлення.',
            error_code='TOO_MANY_FILES',
        )

    max_mb = get_max_attachment_mb()
    max_bytes = max_mb * 1024 * 1024
    validated: list[ValidatedImage] = []

    for uploaded in items:
        filename = str(getattr(uploaded, 'name', '') or '')
        content_type = str(getattr(uploaded, 'content_type', '') or '')
        if _is_audio_metadata(filename, content_type):
            raise MediaValidationError(
                AUDIO_NOT_SUPPORTED_MESSAGE,
                error_code='AUDIO_NOT_SUPPORTED',
            )

        declared_size = getattr(uploaded, 'size', None)
        if isinstance(declared_size, int) and declared_size > max_bytes:
            raise MediaValidationError(
                f'Розмір файлу перевищує {max_mb} МБ.',
                error_code='FILE_TOO_LARGE',
            )

        seek_fn = getattr(uploaded, 'seek', None)
        if callable(seek_fn):
            try:
                seek_fn(0)
            except (OSError, ValueError):
                pass
        raw_chunk = uploaded.read(max_bytes + 1)
        validated.append(
            validate_and_convert_image(
                raw_chunk,
                filename=filename,
                content_type=content_type,
            )
        )

    return validated


def create_chat_attachment(
    session: ChatSession,
    validated: ValidatedImage,
    *,
    message: ChatMessage | None = None,
    uploader_user: Any = None,
    guest_token: str = '',
    telegram_file_unique_id: str = '',
    synced_to_telegram_at: Any = None,
) -> ChatAttachment:
    filename = f'{uuid.uuid4().hex}.webp'
    content = ContentFile(validated.webp_bytes, name=filename)
    return ChatAttachment.objects.create(
        session=session,
        message=message,
        uploader_user=uploader_user,
        guest_token=str(guest_token or '')[:64],
        file=content,
        original_mime=validated.original_mime,
        width=validated.width,
        height=validated.height,
        size_bytes=validated.size_bytes,
        sha256_hash=validated.sha256_hash,
        telegram_file_unique_id=str(telegram_file_unique_id or '')[:128],
        synced_to_telegram_at=synced_to_telegram_at,
    )


def serialize_attachment(attachment: ChatAttachment) -> dict[str, Any]:
    return {
        'id': attachment.id,
        'url': reverse(
            'support:chat_attachment',
            kwargs={'attachment_id': attachment.id},
        ),
        'width': attachment.width,
        'height': attachment.height,
    }


def serialize_message_attachments(
    msg: ChatMessage,
    *,
    attachments: Sequence[ChatAttachment] | None = None,
) -> list[dict[str, Any]]:
    if attachments is not None:
        items = list(attachments)
    else:
        prefetched = getattr(msg, '_prefetched_objects_cache', None)
        if isinstance(prefetched, dict) and 'attachments' in prefetched:
            items = sorted(
                list(prefetched['attachments']),
                key=lambda att: (att.created_at, att.id or 0),
            )
        elif msg.pk is not None:
            try:
                items = list(msg.attachments.order_by('created_at', 'id'))
            except SynchronousOnlyOperation:
                items = []
        else:
            items = []
    return [serialize_attachment(att) for att in items]


def attachment_to_data_url(attachment: ChatAttachment) -> str | None:
    if not attachment.file or not attachment.file.name:
        return None
    try:
        with attachment.file.open('rb') as fp:
            raw = fp.read()
    except (OSError, ValueError) as exc:
        logger.warning('Failed to read attachment #%s for vision: %s', attachment.id, exc)
        return None
    if not raw:
        return None
    encoded = base64.b64encode(raw).decode('ascii')
    return f'data:image/webp;base64,{encoded}'


def attachment_to_telegram_jpeg_bytes(attachment: ChatAttachment) -> bytes | None:
    if not attachment.file or not attachment.file.name:
        return None
    try:
        with attachment.file.open('rb') as fp:
            raw = fp.read()
    except (OSError, ValueError) as exc:
        logger.warning('Failed to read attachment #%s for Telegram: %s', attachment.id, exc)
        return None
    if not raw:
        return None
    try:
        with Image.open(io.BytesIO(raw)) as img:
            img.load()
            if 'A' in img.getbands() or img.mode in ('RGBA', 'LA', 'PA'):
                rgba = img.convert('RGBA')
                bg = Image.new('RGB', rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.getchannel('A'))
                rgb = bg
            else:
                rgb = img.convert('RGB')
            out = io.BytesIO()
            rgb.save(out, format='JPEG', quality=TELEGRAM_JPEG_QUALITY, optimize=True)
            return out.getvalue()
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        logger.warning(
            'Failed to convert attachment #%s to JPEG for Telegram: %s',
            attachment.id,
            exc,
        )
        return None


def user_can_access_attachment(
    request: HttpRequest,
    attachment: ChatAttachment,
) -> bool:
    user = getattr(request, 'user', None)
    if is_support_operator(user):
        return True

    session = attachment.session
    if user is not None and getattr(user, 'is_authenticated', False):
        if session.user_id is not None:
            return session.user_id == user.id
        if session.guest_token:
            for candidate in (
                get_guest_token(request, create=False),
                get_pre_login_guest_token(request),
            ):
                if candidate and secrets.compare_digest(
                    str(session.guest_token),
                    str(candidate),
                ):
                    return True
        return False

    if session.user_id is not None or not session.guest_token:
        return False
    guest_token = get_guest_token(request, create=False)
    if not guest_token:
        return False
    return secrets.compare_digest(str(session.guest_token), str(guest_token))


def read_attachment_bytes(attachment: ChatAttachment) -> bytes | None:
    if not attachment.file or not attachment.file.name:
        return None
    try:
        with attachment.file.open('rb') as fp:
            return fp.read()
    except (OSError, ValueError):
        return None
