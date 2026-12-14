import asyncio
import hashlib
import io
import json
import re
import shutil
import subprocess
import tempfile
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from accounts.models import Role
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.contrib.sessions.backends.db import SessionStore
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.template.loader import render_to_string
from django.test import Client, RequestFactory, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from menu.models import Category, Dish, DishOption, UpsellGroup
from orders.models import Order
from orders.services import CartService
from PIL import Image

from support import realtime
from support import telegram as tg
from support.agent.client import GeminiSupportAgent
from support.agent.gemini import (
    DEFAULT_IMAGE_ONLY_PROMPT,
    GeminiClient,
    resolve_gemini_model,
)
from support.agent.tools import execute_agent_tool
from support.cache import get_static_ai_prefix
from support.media import (
    AUDIO_NOT_SUPPORTED_MESSAGE,
    MediaValidationError,
    create_chat_attachment,
    validate_and_convert_image,
    validate_uploaded_images,
)
from support.models import (
    ChatAttachment,
    ChatMessage,
    ChatSession,
    ChatSessionStatus,
    CustomerMemory,
    MessageRole,
    MessageSource,
    SupportTicket,
    TicketReason,
    TicketStatus,
)
from support.services import ChatSessionService, SupportDeskService

User = get_user_model()

TEST_TELEGRAM_SETTINGS = {
    'TELEGRAM_BOT_ENABLED': True,
    'TELEGRAM_BOT_TOKEN': '123456:TEST-TOKEN-SECRET',
    'TELEGRAM_SUPPORT_CHAT_ID': '-1001999888777',
    'TELEGRAM_WEBHOOK_SECRET': 'super-secret-webhook-token',
    'SITE_DOMAIN': 'doublebite.ua',
    'SITE_PROTOCOL': 'https',
}


def _make_image_bytes(
    fmt: str = 'JPEG',
    size: tuple[int, int] = (200, 100),
    color: tuple[int, ...] = (210, 90, 40),
    mode: str = 'RGB',
    with_exif: bool = False,
    orientation: int | None = None,
) -> bytes:
    img = Image.new(mode, size, color)
    buf = io.BytesIO()
    save_kwargs: dict[str, Any] = {'format': fmt}
    if with_exif and fmt.upper() == 'JPEG':
        exif = img.getexif()
        exif[0x013B] = 'Double Bite Photographer'
        exif[0x010E] = 'Sensitive GPS Description'
        if orientation is not None:
            exif[0x0112] = orientation
        save_kwargs['exif'] = exif.tobytes()
    img.save(buf, **save_kwargs)
    return buf.getvalue()


def _make_uploaded_image(
    name: str = 'dish.jpg',
    fmt: str = 'JPEG',
    content_type: str = 'image/jpeg',
    size: tuple[int, int] = (200, 120),
    color: tuple[int, ...] = (180, 120, 60),
    mode: str = 'RGB',
    with_exif: bool = False,
) -> SimpleUploadedFile:
    raw = _make_image_bytes(
        fmt=fmt,
        size=size,
        color=color,
        mode=mode,
        with_exif=with_exif,
    )
    return SimpleUploadedFile(name, raw, content_type=content_type)


def _fake_tg_response(result: Any, *, status_code: int = 200, ok: bool = True) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = {'ok': ok, 'result': result}
    return resp


class _MockDelta:
    def __init__(self, content: str | None = None, tool_calls: list[Any] | None = None):
        self.content = content
        self.tool_calls = tool_calls


class _MockChoice:
    def __init__(self, content: str | None = None, tool_calls: list[Any] | None = None):
        self.delta = _MockDelta(content=content, tool_calls=tool_calls)


class _MockChunk:
    def __init__(self, content: str | None = None, tool_calls: list[Any] | None = None):
        self.data = MagicMock()
        self.data.choices = [_MockChoice(content=content, tool_calls=tool_calls)]
        self.data.usage = None


class _MockAsyncStream:
    def __init__(self, chunks: list[_MockChunk]):
        self._chunks = chunks
        self.closed = False

    def __aiter__(self):
        self._iter = iter(self._chunks)
        return self

    async def __anext__(self):
        try:
            return next(self._iter)
        except StopIteration:
            raise StopAsyncIteration from None

    async def close(self) -> None:
        self.closed = True


class MediaValidationAndConversionTest(TestCase):
    def test_valid_jpeg_png_webp_converted_to_clean_webp_and_exif_stripped(self) -> None:
        jpeg_with_exif = _make_image_bytes(
            fmt='JPEG',
            size=(200, 100),
            with_exif=True,
            orientation=6,
        )
        validated_jpeg = validate_and_convert_image(
            jpeg_with_exif,
            filename='camera.jpg',
            content_type='image/jpeg',
        )
        self.assertEqual(validated_jpeg.original_mime, 'image/jpeg')
        self.assertEqual(validated_jpeg.width, 100)
        self.assertEqual(validated_jpeg.height, 200)
        self.assertEqual(
            validated_jpeg.sha256_hash,
            hashlib.sha256(validated_jpeg.webp_bytes).hexdigest(),
        )
        with Image.open(io.BytesIO(validated_jpeg.webp_bytes)) as parsed:
            self.assertEqual(parsed.format, 'WEBP')
            self.assertEqual(parsed.size, (100, 200))
            self.assertEqual(len(parsed.getexif()), 0)
            self.assertNotIn('exif', parsed.info)

        png_rgba = _make_image_bytes(
            fmt='PNG',
            size=(120, 90),
            color=(20, 150, 200, 128),
            mode='RGBA',
        )
        validated_png = validate_and_convert_image(
            png_rgba,
            filename='transparent.png',
            content_type='image/png',
        )
        self.assertEqual(validated_png.original_mime, 'image/png')
        with Image.open(io.BytesIO(validated_png.webp_bytes)) as parsed_png:
            self.assertEqual(parsed_png.format, 'WEBP')
            self.assertIn('A', parsed_png.getbands())

        webp_raw = _make_image_bytes(fmt='WEBP', size=(160, 160))
        validated_webp = validate_and_convert_image(
            webp_raw,
            filename='shot.webp',
            content_type='image/webp',
        )
        self.assertEqual(validated_webp.original_mime, 'image/webp')
        self.assertEqual(validated_webp.width, 160)
        self.assertEqual(validated_webp.height, 160)

    def test_large_image_is_downscaled_proportionally_to_max_1600px(self) -> None:
        large_jpeg = _make_image_bytes(fmt='JPEG', size=(2400, 1200))
        validated = validate_and_convert_image(
            large_jpeg,
            filename='huge.jpg',
            content_type='image/jpeg',
        )
        self.assertEqual(validated.width, 1600)
        self.assertEqual(validated.height, 800)
        with Image.open(io.BytesIO(validated.webp_bytes)) as parsed:
            self.assertEqual(parsed.size, (1600, 800))

    def test_corrupted_and_unsupported_files_rejected_with_error_code(self) -> None:
        gif_bytes = _make_image_bytes(fmt='GIF', size=(50, 50), color=1, mode='P')
        svg_bytes = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
        truncated_jpeg = _make_image_bytes(fmt='JPEG', size=(100, 100))[:24]

        for label, raw, mime in (
            ('broken.jpg', b'not-an-image-at-all', 'image/jpeg'),
            ('empty.png', b'', 'image/png'),
            ('truncated.jpg', truncated_jpeg, 'image/jpeg'),
            ('anim.gif', gif_bytes, 'image/gif'),
            ('xss.svg', svg_bytes, 'image/svg+xml'),
        ):
            with self.assertRaises(MediaValidationError) as ctx:
                validate_and_convert_image(raw, filename=label, content_type=mime)
            self.assertEqual(ctx.exception.error_code, 'UNSUPPORTED_MEDIA_TYPE')

    def test_audio_files_and_spoofed_audio_bytes_return_audio_not_supported(self) -> None:
        samples = (
            ('voice.ogg', b'OggS\x00\x02\x00\x00', 'audio/ogg'),
            ('note.mp3', b'ID3\x03\x00\x00\x00\x00\x00\x00', 'audio/mpeg'),
            ('clip.wav', b'RIFF\x24\x00\x00\x00WAVEfmt ', 'audio/wav'),
            ('memo.m4a', b'\x00\x00\x00\x18ftypM4A ', 'audio/mp4'),
            ('voice.webm', b'\x1a\x45\xdf\xa3\x9f\x42\x86\x81', 'audio/webm'),
            ('spoofed_ogg.jpg', b'OggS\x00\x02fake-audio', 'image/jpeg'),
            ('spoofed_mp3.png', b'ID3\x04\x00fake-audio', 'image/png'),
            ('spoofed_wav.webp', b'RIFF\x24\x00\x00\x00WAVEfmt ', 'image/webp'),
        )
        for filename, raw, mime in samples:
            with self.assertRaises(MediaValidationError) as ctx:
                validate_and_convert_image(raw, filename=filename, content_type=mime)
            self.assertEqual(ctx.exception.error_code, 'AUDIO_NOT_SUPPORTED')
            self.assertEqual(str(ctx.exception), AUDIO_NOT_SUPPORTED_MESSAGE)

    def test_file_over_5mb_and_more_than_3_files_rejected(self) -> None:
        oversized = b'\xff\xd8\xff\xe0' + (b'\x00' * (5 * 1024 * 1024 + 64))
        with self.assertRaises(MediaValidationError) as size_ctx:
            validate_and_convert_image(
                oversized,
                filename='oversized.jpg',
                content_type='image/jpeg',
            )
        self.assertEqual(size_ctx.exception.error_code, 'FILE_TOO_LARGE')

        four_files = [_make_uploaded_image(name=f'img_{idx}.jpg') for idx in range(4)]
        with self.assertRaises(MediaValidationError) as count_ctx:
            validate_uploaded_images(four_files)
        self.assertEqual(count_ctx.exception.error_code, 'TOO_MANY_FILES')


class MultimodalEndpointsAndIdorTest(TestCase):
    def setUp(self) -> None:
        super().setUp()
        cache.clear()
        self._media_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._media_dir.cleanup)
        self._media_override = override_settings(MEDIA_ROOT=self._media_dir.name)
        self._media_override.enable()
        self.addCleanup(self._media_override.disable)

        self.customer_a = User.objects.create_user(
            email='photo-a@example.com',
            password='Password123!',
            first_name='Анна',
            last_name='Коваленко',
            role=Role.CUSTOMER,
        )
        self.customer_b = User.objects.create_user(
            email='photo-b@example.com',
            password='Password123!',
            first_name='Олег',
            last_name='Бондар',
            role=Role.CUSTOMER,
        )
        self.operator = User.objects.create_user(
            email='photo-op@example.com',
            password='Password123!',
            first_name='Ірина',
            last_name='Мельник',
            role=Role.RESTAURANT_ADMIN,
        )
        self.superuser = User.objects.create_superuser(
            email='photo-super@example.com',
            password='Password123!',
        )
        self.courier = User.objects.create_user(
            email='photo-courier@example.com',
            password='Password123!',
            role=Role.COURIER,
        )

    def test_chat_stream_accepts_up_to_3_images_with_text_and_photo_only(self) -> None:
        client = Client()
        client.force_login(self.customer_a)
        captured_histories: list[list[dict[str, Any]]] = []

        async def fake_stream(self_agent, history, request=None, session=None):
            captured_histories.append(history)
            yield {'token': 'Бачу фото вашої страви.'}

        with patch.object(GeminiSupportAgent, 'stream_chat_response', fake_stream):
            res_multi = client.post(
                reverse('support:chat_stream'),
                {
                    'message': 'Що це за сети?',
                    'attachments[]': [
                        _make_uploaded_image('a.jpg', fmt='JPEG', color=(10, 20, 30), with_exif=True),
                        _make_uploaded_image('b.png', fmt='PNG', content_type='image/png', color=(40, 50, 60)),
                        _make_uploaded_image('c.webp', fmt='WEBP', content_type='image/webp', color=(70, 80, 90)),
                    ],
                },
            )
            self.assertEqual(res_multi.status_code, 200)
            body_multi = b''.join(res_multi.streaming_content).decode('utf-8')
            self.assertIn('Бачу фото вашої страви.', body_multi)

            res_photo_only = client.post(
                reverse('support:chat_stream'),
                {
                    'message': '',
                    'attachments[]': [_make_uploaded_image('only.jpg')],
                },
            )
            self.assertEqual(res_photo_only.status_code, 200)
            b''.join(res_photo_only.streaming_content)

        self.assertEqual(len(captured_histories), 2)
        first_user_turn = captured_histories[0][-1]
        self.assertEqual(first_user_turn['role'], MessageRole.USER)
        self.assertEqual(len(first_user_turn['attachments']), 3)
        for att_info in first_user_turn['attachments']:
            self.assertTrue(att_info['data_url'].startswith('data:image/webp;base64,'))

        second_user_turn = captured_histories[1][-1]
        self.assertEqual(second_user_turn['content'], '')
        self.assertEqual(len(second_user_turn['attachments']), 1)

        attachments = list(ChatAttachment.objects.order_by('id'))
        self.assertEqual(len(attachments), 4)
        for att in attachments:
            self.assertTrue(att.file.name.endswith('.webp'))
            self.assertEqual(att.uploader_user_id, self.customer_a.id)
            self.assertTrue(att.sha256_hash)

    def test_chat_stream_rejects_audio_4_files_corrupted_oversized_and_empty(self) -> None:
        client = Client()
        client.force_login(self.customer_a)
        url = reverse('support:chat_stream')

        ogg_file = SimpleUploadedFile('voice.ogg', b'OggS\x00\x02audio', content_type='audio/ogg')
        res_ogg = client.post(url, {'message': '', 'attachments[]': [ogg_file]})
        self.assertEqual(res_ogg.status_code, 400)
        data_ogg = res_ogg.json()
        self.assertEqual(data_ogg['error_code'], 'AUDIO_NOT_SUPPORTED')
        self.assertEqual(data_ogg['error'], AUDIO_NOT_SUPPORTED_MESSAGE)

        mp3_file = SimpleUploadedFile('note.mp3', b'ID3\x03\x00audio', content_type='audio/mpeg')
        res_mp3 = client.post(url, {'message': 'Ось голос', 'attachments[]': [mp3_file]})
        self.assertEqual(res_mp3.status_code, 400)
        self.assertEqual(res_mp3.json()['error_code'], 'AUDIO_NOT_SUPPORTED')

        four_files = [_make_uploaded_image(f'f{idx}.jpg') for idx in range(4)]
        res_four = client.post(url, {'message': 'Забагато', 'attachments[]': four_files})
        self.assertEqual(res_four.status_code, 400)
        self.assertEqual(res_four.json()['error_code'], 'TOO_MANY_FILES')

        bad_file = SimpleUploadedFile('corrupt.jpg', b'corrupted-bytes', content_type='image/jpeg')
        res_bad = client.post(url, {'message': 'Битий', 'attachments[]': [bad_file]})
        self.assertEqual(res_bad.status_code, 400)
        self.assertEqual(res_bad.json()['error_code'], 'UNSUPPORTED_MEDIA_TYPE')

        big_bytes = b'\xff\xd8\xff\xe0' + (b'\x00' * (5 * 1024 * 1024 + 128))
        big_file = SimpleUploadedFile('huge.jpg', big_bytes, content_type='image/jpeg')
        res_big = client.post(url, {'message': 'Великий', 'attachments[]': [big_file]})
        self.assertEqual(res_big.status_code, 400)
        self.assertEqual(res_big.json()['error_code'], 'FILE_TOO_LARGE')

        res_empty = client.post(url, {'message': '   '})
        self.assertEqual(res_empty.status_code, 400)
        self.assertEqual(res_empty.json()['error_code'], 'EMPTY_MESSAGE')

    def test_chat_message_escalated_and_desk_reply_accept_photos_and_reject_audio(self) -> None:
        session = ChatSession.objects.create(
            user=self.customer_a,
            status=ChatSessionStatus.ESCALATED,
            is_escalated=True,
            assigned_operator=self.operator,
        )
        SupportTicket.objects.create(
            session=session,
            reason=TicketReason.ORDER_ISSUE,
            status=TicketStatus.IN_PROGRESS,
            assigned_operator=self.operator,
        )

        cust_client = Client()
        cust_client.force_login(self.customer_a)
        res_cust = cust_client.post(
            reverse('support:chat_message'),
            {
                'message': '',
                'attachments[]': [
                    _make_uploaded_image('order1.jpg', color=(200, 40, 40)),
                    _make_uploaded_image('order2.png', fmt='PNG', content_type='image/png', color=(40, 200, 40)),
                ],
            },
        )
        self.assertEqual(res_cust.status_code, 201)
        cust_payload = res_cust.json()
        self.assertEqual(len(cust_payload['message']['attachments']), 2)
        for att in cust_payload['message']['attachments']:
            self.assertTrue(att['url'].startswith('/support/chat/attachments/'))
            self.assertGreater(att['width'], 0)
            self.assertGreater(att['height'], 0)

        res_cust_audio = cust_client.post(
            reverse('support:chat_message'),
            {
                'message': '',
                'attachments[]': [
                    SimpleUploadedFile('voice.ogg', b'OggS\x00\x02', content_type='audio/ogg'),
                ],
            },
        )
        self.assertEqual(res_cust_audio.status_code, 400)
        self.assertEqual(res_cust_audio.json()['error_code'], 'AUDIO_NOT_SUPPORTED')

        history_res = cust_client.get(reverse('support:chat_history'))
        self.assertEqual(history_res.status_code, 200)
        history_msgs = history_res.json()['messages']
        self.assertEqual(len(history_msgs[-1]['attachments']), 2)

        op_client = Client()
        op_client.force_login(self.operator)
        desk_reply_url = reverse('support:desk_reply', kwargs={'session_uuid': session.session_uuid})
        res_op = op_client.post(
            desk_reply_url,
            {
                'message': 'Надсилаємо фото заміни',
                'attachments[]': [_make_uploaded_image('replacement.webp', fmt='WEBP', content_type='image/webp')],
            },
        )
        self.assertEqual(res_op.status_code, 201)
        op_payload = res_op.json()
        self.assertEqual(op_payload['message']['content'], 'Надсилаємо фото заміни')
        self.assertEqual(len(op_payload['message']['attachments']), 1)

        res_op_photo_only = op_client.post(
            desk_reply_url,
            {
                'message': '',
                'attachments[]': [_make_uploaded_image('only_op.jpg')],
            },
        )
        self.assertEqual(res_op_photo_only.status_code, 201)
        self.assertEqual(op_payload['message']['content'], 'Надсилаємо фото заміни')
        self.assertEqual(res_op_photo_only.json()['message']['content'], '')
        self.assertEqual(len(res_op_photo_only.json()['message']['attachments']), 1)

        res_op_audio = op_client.post(
            desk_reply_url,
            {
                'message': '',
                'attachments[]': [
                    SimpleUploadedFile('op.mp3', b'ID3\x03\x00', content_type='audio/mpeg'),
                ],
            },
        )
        self.assertEqual(res_op_audio.status_code, 400)
        self.assertEqual(res_op_audio.json()['error_code'], 'AUDIO_NOT_SUPPORTED')

        res_op_four = op_client.post(
            desk_reply_url,
            {
                'message': '',
                'attachments[]': [_make_uploaded_image(f'op_{idx}.jpg') for idx in range(4)],
            },
        )
        self.assertEqual(res_op_four.status_code, 400)
        self.assertEqual(res_op_four.json()['error_code'], 'TOO_MANY_FILES')

        desk_msgs_res = op_client.get(
            reverse('support:desk_messages_api', kwargs={'session_uuid': session.session_uuid})
        )
        self.assertEqual(desk_msgs_res.status_code, 200)
        desk_msgs = desk_msgs_res.json()['messages']
        self.assertEqual(len(desk_msgs[0]['attachments']), 2)
        self.assertEqual(len(desk_msgs[1]['attachments']), 1)
        self.assertEqual(len(desk_msgs[2]['attachments']), 1)

    def test_attachment_endpoint_idor_protection_all_roles_and_headers(self) -> None:
        validated = validate_and_convert_image(
            _make_image_bytes(fmt='JPEG', size=(180, 120)),
            filename='private.jpg',
            content_type='image/jpeg',
        )

        user_session = ChatSession.objects.create(user=self.customer_a)
        user_msg = ChatMessage.objects.create(
            session=user_session,
            role=MessageRole.USER,
            source=MessageSource.WEB,
            content='Моє фото',
        )
        user_att = create_chat_attachment(
            user_session,
            validated,
            message=user_msg,
            uploader_user=self.customer_a,
        )
        att_url = reverse('support:chat_attachment', kwargs={'attachment_id': user_att.id})

        owner_client = Client()
        owner_client.force_login(self.customer_a)
        res_owner = owner_client.get(att_url)
        self.assertEqual(res_owner.status_code, 200)
        self.assertEqual(res_owner['Content-Type'], 'image/webp')
        self.assertEqual(res_owner['Cache-Control'], 'private, max-age=3600')
        self.assertEqual(res_owner['X-Content-Type-Options'], 'nosniff')
        with Image.open(io.BytesIO(res_owner.content)) as opened:
            self.assertEqual(opened.format, 'WEBP')

        op_client = Client()
        op_client.force_login(self.operator)
        self.assertEqual(op_client.get(att_url).status_code, 200)

        su_client = Client()
        su_client.force_login(self.superuser)
        self.assertEqual(su_client.get(att_url).status_code, 200)

        foreign_client = Client()
        foreign_client.force_login(self.customer_b)
        res_foreign = foreign_client.get(att_url)
        self.assertEqual(res_foreign.status_code, 403)
        self.assertEqual(res_foreign.json()['error_code'], 'FORBIDDEN')
        self.assertEqual(res_foreign['Cache-Control'], 'no-store')

        courier_client = Client()
        courier_client.force_login(self.courier)
        self.assertEqual(courier_client.get(att_url).status_code, 403)

        anon_client = Client()
        self.assertEqual(anon_client.get(att_url).status_code, 403)

        guest_session = ChatSession.objects.create(guest_token='guest-secret-token-a')
        guest_msg = ChatMessage.objects.create(
            session=guest_session,
            role=MessageRole.USER,
            source=MessageSource.WEB,
            content='Фото гостя',
        )
        guest_att = create_chat_attachment(
            guest_session,
            validated,
            message=guest_msg,
            guest_token='guest-secret-token-a',
        )
        guest_url = reverse('support:chat_attachment', kwargs={'attachment_id': guest_att.id})

        guest_owner = Client()
        owner_session = guest_owner.session
        owner_session['guest_token'] = 'guest-secret-token-a'
        owner_session.save()
        self.assertEqual(guest_owner.get(guest_url).status_code, 200)

        guest_other = Client()
        other_session = guest_other.session
        other_session['guest_token'] = 'guest-secret-token-b'
        other_session.save()
        self.assertEqual(guest_other.get(guest_url).status_code, 403)

        self.assertEqual(foreign_client.get(guest_url).status_code, 403)
        self.assertEqual(op_client.get(guest_url).status_code, 200)

        missing_url = reverse('support:chat_attachment', kwargs={'attachment_id': 999999})
        res_missing = owner_client.get(missing_url)
        self.assertEqual(res_missing.status_code, 404)
        self.assertEqual(res_missing.json()['error_code'], 'NOT_FOUND')

    def test_rate_limit_blocks_before_pillow_decoding_on_stream_and_message(self) -> None:
        client = Client()
        client.force_login(self.customer_a)
        with (
            patch('support.views.consume_rate_limit', return_value=(True, 30)),
            patch('support.views.validate_uploaded_images') as mock_validate,
        ):
            res_stream = client.post(
                reverse('support:chat_stream'),
                {
                    'message': 'Фото',
                    'attachments[]': [_make_uploaded_image('rl1.jpg')],
                },
            )
            self.assertEqual(res_stream.status_code, 429)
            mock_validate.assert_not_called()

            res_msg = client.post(
                reverse('support:chat_message'),
                {
                    'message': 'Фото',
                    'attachments[]': [_make_uploaded_image('rl2.jpg')],
                },
            )
            self.assertEqual(res_msg.status_code, 429)
            mock_validate.assert_not_called()


class GeminiVisionContractAndRecognizeDishTest(TransactionTestCase):
    def setUp(self) -> None:
        super().setUp()
        cache.clear()
        self._media_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._media_dir.cleanup)
        self._media_override = override_settings(MEDIA_ROOT=self._media_dir.name)
        self._media_override.enable()
        self.addCleanup(self._media_override.disable)

        self.factory = RequestFactory()
        self.user = User.objects.create_user(
            email='vision-user@example.com',
            password='Password123!',
            first_name='Максим',
            role=Role.CUSTOMER,
        )
        self.other_user = User.objects.create_user(
            email='vision-other@example.com',
            password='Password123!',
            role=Role.CUSTOMER,
        )

        self.cat_sets = Category.objects.create(name='Сети', slug='sets-vision', display_order=1)
        self.cat_drinks = Category.objects.create(name='Напої', slug='drinks-vision', display_order=2)
        self.cat_pizza = Category.objects.create(name='Піца', slug='pizza-vision', display_order=3)

        self.dish_set = Dish.objects.create(
            category=self.cat_sets,
            title='Сет Сакура Преміум',
            slug='set-sakura-premium',
            ingredients='Лосось, крем-сир, рис, норі',
            price=Decimal('690.00'),
            weight_grams=750,
            is_available=True,
            upsell_group=UpsellGroup.MAIN,
        )
        DishOption.objects.create(
            dish=self.dish_set,
            name='Додатковий імбир',
            price_delta=Decimal('25.00'),
        )

        self.dish_phila_classic = Dish.objects.create(
            category=self.cat_sets,
            title='Філадельфія Класик',
            slug='phila-classic-vision',
            ingredients='Лосось, крем-сир, огірок',
            price=Decimal('320.00'),
            weight_grams=280,
            is_available=True,
            upsell_group=UpsellGroup.MAIN,
        )
        self.dish_phila_eel = Dish.objects.create(
            category=self.cat_sets,
            title='Філадельфія Вугор',
            slug='phila-eel-vision',
            ingredients='Вугор, крем-сир, унагі',
            price=Decimal('365.00'),
            weight_grams=290,
            is_available=True,
            upsell_group=UpsellGroup.MAIN,
        )
        self.dish_stopped = Dish.objects.create(
            category=self.cat_sets,
            title='Рол Секретний Стоп',
            slug='secret-stop-roll',
            ingredients='Трюфель, краб',
            price=Decimal('490.00'),
            weight_grams=260,
            is_available=False,
            upsell_group=UpsellGroup.MAIN,
        )
        self.dish_sized_pizza = Dish.objects.create(
            category=self.cat_pizza,
            title='Піца Діавола',
            slug='pizza-diavola-vision',
            ingredients='Салямі, томати, моцарела',
            price=Decimal('290.00'),
            weight_grams=480,
            is_available=True,
            upsell_group=UpsellGroup.MAIN,
        )
        DishOption.objects.create(
            dish=self.dish_sized_pizza,
            name='Розмір 30 см',
            price_delta=Decimal('0.00'),
        )
        DishOption.objects.create(
            dish=self.dish_sized_pizza,
            name='Розмір 40 см',
            price_delta=Decimal('0.00'),
        )

        self.drink_safe = Dish.objects.create(
            category=self.cat_drinks,
            title='Лимонад Юзу',
            slug='yuzu-lemonade-vision',
            ingredients='Юзу, мʼята, газована вода',
            price=Decimal('95.00'),
            weight_grams=350,
            is_available=True,
            upsell_group=UpsellGroup.DRINK,
            allergen_codes=[],
        )
        self.drink_allergen = Dish.objects.create(
            category=self.cat_drinks,
            title='Арахісовий Шейк',
            slug='peanut-shake-vision',
            ingredients='Арахісова паста, молоко',
            price=Decimal('115.00'),
            weight_grams=350,
            is_available=True,
            upsell_group=UpsellGroup.DRINK,
            allergen_codes=['peanuts'],
        )

    def _make_request(self, user: Any) -> Any:
        req = self.factory.post('/support/chat/stream/')
        req.user = user
        session = SessionStore()
        session.create()
        req.session = session
        return req

    def test_gemini_client_sends_openai_compat_image_url_and_routes_vision_model(self) -> None:
        captured_payloads: list[dict[str, Any]] = []

        class _FakeResponse:
            status_code = 200

            async def aiter_lines(self):
                chunk = {
                    'choices': [{'delta': {'content': 'Це Сет Сакура.'}}],
                }
                yield f'data: {json.dumps(chunk)}'
                yield 'data: [DONE]'

            async def aread(self):
                return b''

            async def aclose(self):
                return None

        class _FakeAsyncClient:
            def __init__(self, *args, **kwargs):
                pass

            def build_request(
                self,
                method: str,
                url: str,
                headers: dict | None = None,
                json: dict | None = None,
                timeout: float | None = None,
            ):
                captured_payloads.append(dict(json or {}))
                return MagicMock(method=method, url=url, headers=headers)

            async def send(self, request: Any, stream: bool = False):
                return _FakeResponse()

            async def aclose(self):
                return None

        async def run_calls() -> None:
            client = GeminiClient(api_key='test-key')
            data_url = 'data:image/webp;base64,UklGRh4AAABXRUJQVlA4TBEAAAAvAAAAAAfQ//73v/+BiOh/AAA='
            stream_vision = await client.chat.stream_async(
                model='gemini-2.5-flash',
                vision_model='gemini-2.5-vision-custom',
                messages=[
                    {'role': 'system', 'content': 'STATIC PREFIX'},
                    {
                        'role': 'user',
                        'content': [
                            {'type': 'text', 'text': 'Що на фото?'},
                            {'type': 'image_url', 'image_url': {'url': data_url}},
                        ],
                    },
                ],
            )
            chunks_v = [c async for c in stream_vision]
            await stream_vision.close()
            self.assertTrue(chunks_v)

            stream_text = await client.chat.stream_async(
                model='gemini-2.5-flash',
                vision_model='gemini-2.5-vision-custom',
                messages=[
                    {'role': 'system', 'content': 'STATIC PREFIX'},
                    {'role': 'user', 'content': 'Привіт'},
                ],
            )
            chunks_t = [c async for c in stream_text]
            await stream_text.close()
            self.assertTrue(chunks_t)

            stream_fb = await client.chat.stream_async(
                model='gemini-2.5-flash',
                vision_model='',
                messages=[
                    {'role': 'system', 'content': 'STATIC PREFIX'},
                    {
                        'role': 'user',
                        'content': [
                            {'type': 'text', 'text': 'Фото'},
                            {'type': 'image_url', 'image_url': {'url': data_url}},
                        ],
                    },
                ],
            )
            _ = [c async for c in stream_fb]
            await stream_fb.close()
            await client._http.aclose()

        with patch('support.agent.gemini.httpx.AsyncClient', _FakeAsyncClient):
            asyncio.run(run_calls())

        self.assertEqual(len(captured_payloads), 3)
        self.assertEqual(captured_payloads[0]['model'], 'gemini-2.5-vision-custom')
        user_content = captured_payloads[0]['messages'][1]['content']
        self.assertIsInstance(user_content, list)
        self.assertEqual(user_content[0], {'type': 'text', 'text': 'Що на фото?'})
        self.assertEqual(user_content[1]['type'], 'image_url')
        self.assertTrue(
            user_content[1]['image_url']['url'].startswith('data:image/webp;base64,')
        )

        self.assertEqual(captured_payloads[1]['model'], 'gemini-2.5-flash')
        self.assertEqual(captured_payloads[2]['model'], 'gemini-2.5-flash')

    @override_settings(
        GEMINI_API_KEY='test-key',
        GEMINI_MODEL='gemini-2.5-flash',
        GEMINI_VISION_MODEL='gemini-2.5-vision-pro',
    )
    def test_gemini_support_agent_preserves_static_prefix_and_handles_photo_only_turn(self) -> None:
        session = ChatSession.objects.create(user=self.user)
        req = self._make_request(self.user)
        data_url = 'data:image/webp;base64,UklGRh4AAABXRUJQVlA4TBEAAAAvAAAAAAfQ//73v/+BiOh/AAA='
        captured_calls: list[dict[str, Any]] = []

        async def fake_stream_async(**kwargs):
            captured_calls.append(kwargs)
            return _MockAsyncStream([_MockChunk(content='Бачу ваше фото!')])

        fake_client = MagicMock()
        fake_client.__aenter__ = AsyncMock(return_value=fake_client)
        fake_client.__aexit__ = AsyncMock(return_value=False)
        fake_client.chat.stream_async = AsyncMock(side_effect=fake_stream_async)

        agent = GeminiSupportAgent()

        async def collect() -> list[dict[str, Any]]:
            events: list[dict[str, Any]] = []
            async for evt in agent.stream_chat_response(
                [
                    {
                        'role': 'user',
                        'content': '',
                        'attachments': [{'id': 77, 'data_url': data_url}],
                    }
                ],
                request=req,
                session=session,
            ):
                events.append(evt)
            return events

        with patch('support.agent.client.GeminiClient', return_value=fake_client):
            events = asyncio.run(collect())
        self.assertTrue(any(e.get('token') == 'Бачу ваше фото!' for e in events))
        self.assertEqual(len(captured_calls), 1)
        call_kwargs = captured_calls[0]
        self.assertEqual(call_kwargs['model'], 'gemini-2.5-vision-pro')
        sent_messages = call_kwargs['messages']
        self.assertEqual(sent_messages[0]['role'], 'system')
        self.assertEqual(sent_messages[0]['content'], get_static_ai_prefix())
        user_parts = sent_messages[1]['content']
        self.assertIsInstance(user_parts, list)
        text_parts = [p['text'] for p in user_parts if p.get('type') == 'text']
        image_parts = [p['image_url']['url'] for p in user_parts if p.get('type') == 'image_url']
        combined_text = '\n'.join(text_parts)
        self.assertIn(DEFAULT_IMAGE_ONLY_PROMPT, combined_text)
        self.assertIn('attachment_id=77', combined_text)
        self.assertEqual(image_parts, [data_url])

    @override_settings(
        GEMINI_API_KEY='test-key',
        GEMINI_MODEL='gemini-2.5-flash',
        GEMINI_VISION_MODEL='gemini-2.5-vision-pro',
    )
    def test_recognize_dish_inv15_auto_add_upsell_and_cart_mutation_event(self) -> None:
        session = ChatSession.objects.create(user=self.user)
        CustomerMemory.objects.create(
            user=self.user,
            dietary_restrictions=['peanuts'],
        )
        validated = validate_and_convert_image(
            _make_image_bytes(fmt='JPEG', color=(90, 140, 200)),
            filename='sakura.jpg',
            content_type='image/jpeg',
        )
        msg = ChatMessage.objects.create(
            session=session,
            role=MessageRole.USER,
            source=MessageSource.WEB,
            content='Хочу цей сет',
        )
        att = create_chat_attachment(session, validated, message=msg, uploader_user=self.user)
        req = self._make_request(self.user)

        result = execute_agent_tool(
            'recognize_dish_from_attachment',
            {
                'attachment_id': att.id,
                'detected_dish_name': 'Сет Сакура Преміум',
                'detected_keywords': ['лосось', 'крем-сир'],
                'confidence': 0.92,
                'user_wants_to_order': True,
            },
            request=req,
            session=session,
        )
        self.assertTrue(result['matched'])
        self.assertTrue(result['auto_added'])
        self.assertEqual(result['dish_title'], 'Сет Сакура Преміум')
        self.assertEqual(result['unit_price'], 690.0)
        self.assertEqual(result['cart_items_count'], 1)
        upsell_titles = [u['title'] for u in result['upsell_candidates']]
        self.assertIn('Лимонад Юзу', upsell_titles)
        self.assertNotIn('Арахісовий Шейк', upsell_titles)

        session.refresh_from_db()
        self.assertTrue(session.upsell_offered_in_order_cycle)
        self.assertEqual(CartService.get_items_count(req), 1)

        second_result = execute_agent_tool(
            'recognize_dish_from_attachment',
            {
                'attachment_id': att.id,
                'detected_dish_name': 'Сет Сакура Преміум',
                'confidence': 0.95,
                'user_wants_to_order': True,
            },
            request=req,
            session=session,
        )
        self.assertTrue(second_result['auto_added'])
        self.assertEqual(second_result['upsell_candidates'], [])

        req_agent = self._make_request(self.other_user)
        session_agent = ChatSession.objects.create(user=self.other_user)
        att_agent = create_chat_attachment(
            session_agent,
            validated,
            uploader_user=self.other_user,
        )
        tool_call_delta = SimpleNamespace(
            index=0,
            id='call_vision_1',
            function=SimpleNamespace(
                name='recognize_dish_from_attachment',
                arguments=json.dumps({
                    'attachment_id': att_agent.id,
                    'detected_dish_name': 'Сет Сакура Преміум',
                    'confidence': 0.91,
                    'user_wants_to_order': True,
                }),
            ),
            extra_content=None,
        )

        responses = iter([
            _MockAsyncStream([_MockChunk(tool_calls=[tool_call_delta])]),
            _MockAsyncStream([_MockChunk(content='Додав Сет Сакура Преміум (690 грн) до кошика.')]),
        ])
        fake_client = MagicMock()
        fake_client.__aenter__ = AsyncMock(return_value=fake_client)
        fake_client.__aexit__ = AsyncMock(return_value=False)
        fake_client.chat.stream_async = AsyncMock(side_effect=lambda **kw: next(responses))
        agent = GeminiSupportAgent()

        sample_data_url = (
            'data:image/webp;base64,'
            'UklGRh4AAABXRUJQVlA4TBEAAAAvAAAAAAfQ//73v/+BiOh/AAA='
        )

        async def collect_agent() -> list[dict[str, Any]]:
            out: list[dict[str, Any]] = []
            async for evt in agent.stream_chat_response(
                [
                    {
                        'role': 'user',
                        'content': 'Хочу цей сет',
                        'attachments': [
                            {
                                'id': att_agent.id,
                                'data_url': sample_data_url,
                            }
                        ],
                    }
                ],
                request=req_agent,
                session=session_agent,
            ):
                out.append(evt)
            return out

        with patch('support.agent.client.GeminiClient', return_value=fake_client):
            agent_events = asyncio.run(collect_agent())
        cart_mutation_events = [e for e in agent_events if e.get('cart_mutation')]
        self.assertEqual(len(cart_mutation_events), 1)
        self.assertTrue(cart_mutation_events[0]['cart_mutation'])
        self.assertEqual(cart_mutation_events[0]['cart_items_count'], 1)
        self.assertEqual(CartService.get_items_count(req_agent), 1)

    def test_recognize_dish_inv15_confirm_low_confidence_ambiguous_stopped_options_and_idor(self) -> None:
        session = ChatSession.objects.create(user=self.user)
        other_session = ChatSession.objects.create(user=self.other_user)
        validated = validate_and_convert_image(
            _make_image_bytes(fmt='JPEG', color=(40, 80, 120)),
            filename='menu.jpg',
            content_type='image/jpeg',
        )
        att = create_chat_attachment(session, validated, uploader_user=self.user)
        foreign_att = create_chat_attachment(other_session, validated, uploader_user=self.other_user)

        req = self._make_request(self.user)

        res_no_intent = execute_agent_tool(
            'recognize_dish_from_attachment',
            {
                'attachment_id': att.id,
                'detected_dish_name': 'Сет Сакура Преміум',
                'confidence': 0.96,
                'user_wants_to_order': False,
            },
            request=req,
            session=session,
        )
        self.assertTrue(res_no_intent['matched'])
        self.assertFalse(res_no_intent['auto_added'])
        self.assertFalse(res_no_intent['ambiguous'])
        self.assertEqual(len(res_no_intent['candidates']), 1)
        self.assertEqual(res_no_intent['candidates'][0]['price'], 690.0)
        self.assertEqual(CartService.get_items_count(req), 0)

        res_low_conf = execute_agent_tool(
            'recognize_dish_from_attachment',
            {
                'attachment_id': att.id,
                'detected_dish_name': 'Сет Сакура Преміум',
                'confidence': 0.72,
                'user_wants_to_order': True,
            },
            request=req,
            session=session,
        )
        self.assertTrue(res_low_conf['matched'])
        self.assertFalse(res_low_conf['auto_added'])
        self.assertEqual(CartService.get_items_count(req), 0)

        res_ambiguous = execute_agent_tool(
            'recognize_dish_from_attachment',
            {
                'attachment_id': att.id,
                'detected_dish_name': 'Філадельфія',
                'confidence': 0.94,
                'user_wants_to_order': True,
            },
            request=req,
            session=session,
        )
        self.assertTrue(res_ambiguous['matched'])
        self.assertFalse(res_ambiguous['auto_added'])
        self.assertTrue(res_ambiguous['ambiguous'])
        titles = {c['title'] for c in res_ambiguous['candidates']}
        self.assertEqual(titles, {'Філадельфія Класик', 'Філадельфія Вугор'})
        self.assertEqual(CartService.get_items_count(req), 0)

        res_stopped = execute_agent_tool(
            'recognize_dish_from_attachment',
            {
                'attachment_id': att.id,
                'detected_dish_name': 'Рол Секретний Стоп',
                'confidence': 0.98,
                'user_wants_to_order': True,
            },
            request=req,
            session=session,
        )
        self.assertFalse(res_stopped['matched'])
        self.assertFalse(res_stopped['auto_added'])
        self.assertEqual(res_stopped['candidates'], [])
        self.assertEqual(CartService.get_items_count(req), 0)

        res_options = execute_agent_tool(
            'recognize_dish_from_attachment',
            {
                'attachment_id': att.id,
                'detected_dish_name': 'Піца Діавола',
                'confidence': 0.95,
                'user_wants_to_order': True,
            },
            request=req,
            session=session,
        )
        self.assertTrue(res_options['matched'])
        self.assertFalse(res_options['auto_added'])
        self.assertTrue(res_options['requires_option_choice'])
        self.assertEqual(CartService.get_items_count(req), 0)

        res_idor = execute_agent_tool(
            'recognize_dish_from_attachment',
            {
                'attachment_id': foreign_att.id,
                'detected_dish_name': 'Сет Сакура Преміум',
                'confidence': 0.99,
                'user_wants_to_order': True,
            },
            request=req,
            session=session,
        )
        self.assertIn('error', res_idor)

        res_for_cache = execute_agent_tool(
            'recognize_dish_from_attachment',
            {
                'attachment_id': att.id,
                'detected_dish_name': 'Сет Сакура Преміум',
                'confidence': 0.9,
                'user_wants_to_order': False,
            },
            request=req,
            session=session,
        )
        self.assertTrue(res_for_cache['matched'])
        att.refresh_from_db()
        self.assertEqual(att.vision_analysis.get('detected_dish_name'), 'Сет Сакура Преміум')

        att_same_hash = create_chat_attachment(session, validated, uploader_user=self.user)
        res_cached = execute_agent_tool(
            'recognize_dish_from_attachment',
            {
                'attachment_id': att_same_hash.id,
                'detected_dish_name': '',
                'confidence': 0.9,
                'user_wants_to_order': False,
            },
            request=req,
            session=session,
        )
        self.assertTrue(res_cached['matched'])
        self.assertEqual(res_cached['dish']['title'], 'Сет Сакура Преміум')

        res_same_att_cached = execute_agent_tool(
            'recognize_dish_from_attachment',
            {
                'attachment_id': att.id,
                'detected_dish_name': '',
                'confidence': 0.9,
                'user_wants_to_order': False,
            },
            request=req,
            session=session,
        )
        self.assertTrue(res_same_att_cached['matched'])
        self.assertEqual(res_same_att_cached['dish']['title'], 'Сет Сакура Преміум')

    def test_recognize_dish_stoplist_exact_match_never_auto_adds_variant_and_respects_disliked_ingredients(
        self,
    ) -> None:
        Dish.objects.create(
            category=self.cat_sets,
            title='Сет Сакура',
            slug='set-sakura-stopped-exact',
            ingredients='Лосось, рис',
            price=Decimal('420.00'),
            weight_grams=500,
            calories=720,
            is_available=False,
        )
        cat_bowls = Category.objects.create(name='Боули', slug='bowls-vision', display_order=9)
        Dish.objects.create(
            category=cat_bowls,
            title='Боул Лосось',
            slug='bowl-salmon-vision',
            ingredients='Лосось, рис',
            price=Decimal('320.00'),
            weight_grams=350,
            calories=490,
            is_available=True,
        )
        CustomerMemory.objects.update_or_create(
            user=self.user,
            defaults={
                'dietary_restrictions': [],
                'disliked_ingredients': ['імбир'],
            },
        )
        Dish.objects.create(
            category=self.cat_drinks,
            title='Лимонад Імбирний',
            slug='lemonade-ginger-vision',
            ingredients='Вода, імбир, лимон',
            price=Decimal('55.00'),
            weight_grams=300,
            calories=80,
            upsell_group=UpsellGroup.DRINK,
            is_available=True,
        )

        session = ChatSession.objects.create(user=self.user)
        validated = validate_and_convert_image(
            _make_image_bytes(fmt='JPEG', color=(90, 140, 200)),
            filename='stop.jpg',
            content_type='image/jpeg',
        )
        att = create_chat_attachment(session, validated, uploader_user=self.user)
        req = self._make_request(self.user)

        res_stopped_exact = execute_agent_tool(
            'recognize_dish_from_attachment',
            {
                'attachment_id': att.id,
                'detected_dish_name': 'Сет Сакура',
                'confidence': 0.96,
                'user_wants_to_order': True,
            },
            request=req,
            session=session,
        )
        self.assertFalse(res_stopped_exact['matched'])
        self.assertFalse(res_stopped_exact['auto_added'])
        self.assertIsNone(res_stopped_exact['dish'])
        self.assertEqual(CartService.get_items_count(req), 0)
        self.assertEqual(
            [c['title'] for c in res_stopped_exact['candidates']],
            ['Сет Сакура Преміум'],
        )

        res_generic_stopword = execute_agent_tool(
            'recognize_dish_from_attachment',
            {
                'attachment_id': att.id,
                'detected_dish_name': 'Боул',
                'confidence': 0.95,
                'user_wants_to_order': True,
            },
            request=req,
            session=session,
        )
        self.assertTrue(res_generic_stopword['matched'])
        self.assertFalse(res_generic_stopword['auto_added'])
        self.assertTrue(res_generic_stopword['ambiguous'])
        self.assertEqual(CartService.get_items_count(req), 0)

        stale_session = ChatSession.objects.get(pk=session.pk)
        res_first_add = execute_agent_tool(
            'recognize_dish_from_attachment',
            {
                'attachment_id': att.id,
                'detected_dish_name': 'Сет Сакура Преміум',
                'confidence': 0.95,
                'user_wants_to_order': True,
            },
            request=req,
            session=session,
        )
        self.assertTrue(res_first_add['auto_added'])
        upsell_titles = [u['title'] for u in res_first_add['upsell_candidates']]
        self.assertNotIn('Лимонад Імбирний', upsell_titles)
        self.assertTrue(len(upsell_titles) >= 1)

        res_second_add_stale = execute_agent_tool(
            'recognize_dish_from_attachment',
            {
                'attachment_id': att.id,
                'detected_dish_name': 'Сет Сакура Преміум',
                'confidence': 0.95,
                'user_wants_to_order': True,
            },
            request=req,
            session=stale_session,
        )
        self.assertTrue(res_second_add_stale['auto_added'])
        self.assertEqual(res_second_add_stale['upsell_candidates'], [])

    def test_resolve_gemini_model_ignores_metadata_only_attachments(self) -> None:
        metadata_only_messages = [
            {
                'role': 'user',
                'content': 'Попереднє повідомлення',
                'attachments': [{'id': 7, 'width': 400, 'height': 300}],
            },
            {'role': 'assistant', 'content': 'Відповідь'},
            {'role': 'user', 'content': 'Додай до кошика'},
        ]
        self.assertEqual(
            resolve_gemini_model(
                'gemini-2.5-flash',
                vision_model='gemini-2.5-pro-vision',
                messages=metadata_only_messages,
            ),
            'gemini-2.5-flash',
        )
        with_data_url = [
            {
                'role': 'user',
                'content': 'Що це?',
                'attachments': [{'id': 8, 'data_url': 'data:image/webp;base64,QUFB'}],
            }
        ]
        self.assertEqual(
            resolve_gemini_model(
                'gemini-2.5-flash',
                vision_model='gemini-2.5-pro-vision',
                messages=with_data_url,
            ),
            'gemini-2.5-pro-vision',
        )


class TelegramBidirectionalPhotoSyncTest(TransactionTestCase):
    def setUp(self) -> None:
        super().setUp()
        cache.clear()
        self._media_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._media_dir.cleanup)
        self._media_override = override_settings(MEDIA_ROOT=self._media_dir.name)
        self._media_override.enable()
        self.addCleanup(self._media_override.disable)

        self.customer = User.objects.create_user(
            email='tg-photo-cust@example.com',
            password='Password123!',
            first_name='Олена',
            last_name='Сидоренко',
            phone='+380671112233',
            role=Role.CUSTOMER,
        )
        self.operator = User.objects.create_user(
            email='tg-photo-op@example.com',
            password='Password123!',
            first_name='Марія',
            last_name='Коваль',
            role=Role.RESTAURANT_ADMIN,
            telegram_id=777001,
        )

    @override_settings(**TEST_TELEGRAM_SETTINGS)
    def test_customer_single_photo_syncs_via_multipart_send_photo_jpeg_and_html_caption(self) -> None:
        session = ChatSession.objects.create(
            user=self.customer,
            status=ChatSessionStatus.ESCALATED,
            is_escalated=True,
            assigned_operator=self.operator,
        )
        SupportTicket.objects.create(
            session=session,
            reason=TicketReason.COMPLAINT,
            status=TicketStatus.IN_PROGRESS,
            assigned_operator=self.operator,
            telegram_thread_id=5001,
        )
        validated = validate_and_convert_image(
            _make_image_bytes(fmt='PNG', size=(160, 120), color=(30, 160, 90, 200), mode='RGBA'),
            filename='issue.png',
            content_type='image/png',
        )

        calls: list[dict[str, Any]] = []

        def fake_post(url, json=None, data=None, files=None, timeout=None):
            method = url.rsplit('/', 1)[-1]
            calls.append({
                'method': method,
                'json': json,
                'data': data,
                'files': files,
                'timeout': timeout,
            })
            return _fake_tg_response({'message_id': 8801})

        with patch('support.telegram.httpx.post', side_effect=fake_post):
            msg = SupportDeskService.send_customer_message(
                session.session_uuid,
                'Піца пошкоджена <script>&test',
                attachments=[validated],
            )

        self.assertEqual(len(calls), 1)
        call = calls[0]
        self.assertEqual(call['method'], 'sendPhoto')
        self.assertEqual(call['data']['chat_id'], '-1001999888777')
        self.assertEqual(call['data']['message_thread_id'], '5001')
        self.assertEqual(call['data']['parse_mode'], 'HTML')
        self.assertIn('&lt;script&gt;&amp;test', call['data']['caption'])
        self.assertNotIn('<script>', call['data']['caption'])
        self.assertIn('Олена Сидоренко', call['data']['caption'])

        file_tuple = call['files']['photo']
        self.assertEqual(file_tuple[2], 'image/jpeg')
        with Image.open(io.BytesIO(file_tuple[1])) as parsed:
            self.assertEqual(parsed.format, 'JPEG')
            self.assertEqual(parsed.mode, 'RGB')

        att = msg.attachments.get()
        self.assertIsNotNone(att.synced_to_telegram_at)

    @override_settings(**TEST_TELEGRAM_SETTINGS)
    def test_multi_photo_syncs_via_send_media_group_with_fallback_and_caption_overflow(self) -> None:
        session = ChatSession.objects.create(
            user=self.customer,
            status=ChatSessionStatus.ESCALATED,
            is_escalated=True,
            assigned_operator=self.operator,
        )
        SupportTicket.objects.create(
            session=session,
            reason=TicketReason.ORDER_ISSUE,
            status=TicketStatus.IN_PROGRESS,
            assigned_operator=self.operator,
            telegram_thread_id=5002,
        )
        imgs = [
            validate_and_convert_image(
                _make_image_bytes(fmt='JPEG', color=(50 * idx, 80, 120)),
                filename=f'p{idx}.jpg',
                content_type='image/jpeg',
            )
            for idx in range(1, 4)
        ]

        calls: list[dict[str, Any]] = []
        seq = [9100]

        def fake_post(url, json=None, data=None, files=None, timeout=None):
            method = url.rsplit('/', 1)[-1]
            calls.append({'method': method, 'json': json, 'data': data, 'files': files})
            if method == 'sendMediaGroup':
                count = len(files or {})
                items = []
                for _ in range(max(count, 1)):
                    seq[0] += 1
                    items.append({'message_id': seq[0]})
                return _fake_tg_response(items)
            seq[0] += 1
            return _fake_tg_response({'message_id': seq[0]})

        long_text = 'Деталі проблеми: ' + ('дуже довгий опис замовлення ' * 60)
        with patch('support.telegram.httpx.post', side_effect=fake_post):
            msg = SupportDeskService.send_customer_message(
                session.session_uuid,
                long_text,
                attachments=imgs,
            )

        self.assertEqual([c['method'] for c in calls], ['sendMediaGroup', 'sendMessage'])
        mg_call = calls[0]
        media_spec = json.loads(mg_call['data']['media'])
        self.assertEqual(len(media_spec), 3)
        self.assertEqual(media_spec[0]['media'], 'attach://photo_0')
        self.assertEqual(media_spec[1]['media'], 'attach://photo_1')
        self.assertEqual(media_spec[2]['media'], 'attach://photo_2')
        self.assertEqual(media_spec[0]['parse_mode'], 'HTML')
        self.assertLessEqual(len(media_spec[0]['caption']), 1024)
        self.assertNotIn('caption', media_spec[1])

        for idx in range(3):
            photo_tuple = mg_call['files'][f'photo_{idx}']
            with Image.open(io.BytesIO(photo_tuple[1])) as parsed:
                self.assertEqual(parsed.format, 'JPEG')

        overflow_call = calls[1]
        self.assertEqual(overflow_call['json']['message_thread_id'], 5002)
        self.assertEqual(overflow_call['json']['parse_mode'], 'HTML')
        self.assertIn('Деталі проблеми:', overflow_call['json']['text'])
        self.assertEqual(
            msg.attachments.filter(synced_to_telegram_at__isnull=False).count(),
            3,
        )

        calls.clear()
        with patch('support.telegram.httpx.post', side_effect=fake_post):
            op_msg = SupportDeskService.send_operator_message(
                session.session_uuid,
                self.operator,
                '',
                source=MessageSource.WEB,
                attachments=imgs[:2],
            )

        self.assertEqual([c['method'] for c in calls], ['sendMediaGroup'])
        op_media = json.loads(calls[0]['data']['media'])
        self.assertEqual(len(op_media), 2)
        self.assertIn('Марія Коваль', op_media[0]['caption'])
        self.assertIn('надіслав(ла) фото (2 шт.)', op_media[0]['caption'])
        self.assertEqual(
            op_msg.attachments.filter(synced_to_telegram_at__isnull=False).count(),
            2,
        )

    @override_settings(**TEST_TELEGRAM_SETTINGS)
    def test_escalation_forwards_previously_uploaded_photos_with_order_and_is_idempotent(self) -> None:
        order = Order.objects.create(
            user=self.customer,
            order_number='DB-7K4M-9P2X',
            customer_name='Олена Сидоренко',
            customer_phone='+380671112233',
            customer_email=self.customer.email,
            delivery_address='Київ, Хрещатик 1',
            total_amount=Decimal('450.00'),
        )
        session = ChatSession.objects.create(user=self.customer)
        user_msg = ChatMessage.objects.create(
            session=session,
            role=MessageRole.USER,
            source=MessageSource.WEB,
            content='Коробка приїхала зімʼята',
        )
        img1 = validate_and_convert_image(
            _make_image_bytes(fmt='JPEG', color=(190, 60, 60)),
            filename='box1.jpg',
            content_type='image/jpeg',
        )
        img2 = validate_and_convert_image(
            _make_image_bytes(fmt='JPEG', color=(60, 60, 190)),
            filename='box2.jpg',
            content_type='image/jpeg',
        )
        att1 = create_chat_attachment(session, img1, message=user_msg, uploader_user=self.customer)
        att2 = create_chat_attachment(session, img2, message=user_msg, uploader_user=self.customer)
        self.assertIsNone(att1.synced_to_telegram_at)
        self.assertIsNone(att2.synced_to_telegram_at)

        calls: list[dict[str, Any]] = []

        def fake_post(url, json=None, data=None, files=None, timeout=None):
            method = url.rsplit('/', 1)[-1]
            calls.append({'method': method, 'json': json, 'data': data, 'files': files})
            if method == 'createForumTopic':
                return _fake_tg_response({'message_thread_id': 6200})
            if method == 'sendMessage':
                return _fake_tg_response({'message_id': 9200})
            if method == 'pinChatMessage':
                return _fake_tg_response(True)
            if method == 'sendMediaGroup':
                return _fake_tg_response([{'message_id': 9201}, {'message_id': 9202}])
            return _fake_tg_response(True)

        with patch('support.telegram.httpx.post', side_effect=fake_post):
            ticket = ChatSessionService.escalate_session(
                session,
                TicketReason.COMPLAINT,
                'Зімʼята коробка',
                order=order,
            )

        methods = [c['method'] for c in calls]
        self.assertEqual(
            methods,
            ['createForumTopic', 'sendMessage', 'pinChatMessage', 'sendMediaGroup'],
        )
        mg_media = json.loads(calls[3]['data']['media'])
        self.assertEqual(len(mg_media), 2)
        self.assertIn('DB-7K4M-9P2X', mg_media[0]['caption'])
        self.assertIn('Коробка приїхала зімʼята', mg_media[0]['caption'])

        att1.refresh_from_db()
        att2.refresh_from_db()
        self.assertIsNotNone(att1.synced_to_telegram_at)
        self.assertIsNotNone(att2.synced_to_telegram_at)

        calls.clear()
        ticket.refresh_from_db()
        with patch('support.telegram.httpx.post', side_effect=fake_post):
            tg.sync_ticket_escalated_to_telegram(ticket.id)
            tg.sync_unsynced_session_attachments_to_telegram(
                ticket,
                chat_id=-1001999888777,
            )

        photo_methods = [c['method'] for c in calls if c['method'] in ('sendPhoto', 'sendMediaGroup')]
        self.assertEqual(photo_methods, [])

    @override_settings(**TEST_TELEGRAM_SETTINGS)
    def test_incoming_telegram_photo_webhook_downloads_deduplicates_and_publishes_sse(self) -> None:
        session = ChatSession.objects.create(
            user=self.customer,
            status=ChatSessionStatus.ESCALATED,
            is_escalated=True,
            assigned_operator=self.operator,
        )
        SupportTicket.objects.create(
            session=session,
            reason=TicketReason.ORDER_ISSUE,
            status=TicketStatus.IN_PROGRESS,
            assigned_operator=self.operator,
            telegram_thread_id=7100,
        )

        incoming_jpeg = _make_image_bytes(
            fmt='JPEG',
            size=(320, 240),
            color=(100, 180, 220),
            with_exif=True,
        )
        get_file_calls: list[dict[str, Any]] = []
        download_urls: list[str] = []
        published_events: list[tuple[Any, str, dict[str, Any]]] = []

        def fake_post(url, json=None, data=None, files=None, timeout=None):
            method = url.rsplit('/', 1)[-1]
            if method == 'getFile':
                get_file_calls.append(dict(json or {}))
                return _fake_tg_response({
                    'file_id': (json or {}).get('file_id'),
                    'file_path': 'photos/file_42.jpg',
                    'file_size': len(incoming_jpeg),
                })
            return _fake_tg_response(True)

        def fake_stream(method, url, timeout=None):
            download_urls.append(url)
            resp = MagicMock()
            resp.status_code = 200
            resp.headers = {'content-length': str(len(incoming_jpeg))}
            resp.iter_bytes.return_value = iter([incoming_jpeg])
            cm = MagicMock()
            cm.__enter__.return_value = resp
            cm.__exit__.return_value = False
            return cm

        def capture_publish(session_uuid, event_type, data, **kwargs):
            published_events.append((session_uuid, event_type, data))
            return True

        webhook_payload = {
            'update_id': 90001,
            'message': {
                'message_id': 55001,
                'message_thread_id': 7100,
                'chat': {'id': -1001999888777, 'type': 'supergroup'},
                'from': {
                    'id': 777001,
                    'is_bot': False,
                    'first_name': 'Марія',
                    'last_name': 'Коваль',
                },
                'caption': 'Ось фото нового набору',
                'photo': [
                    {
                        'file_id': 'small_file_id',
                        'file_unique_id': 'uniq_small',
                        'width': 90,
                        'height': 67,
                        'file_size': 2048,
                    },
                    {
                        'file_id': 'best_file_id',
                        'file_unique_id': 'uniq_best_photo_42',
                        'width': 320,
                        'height': 240,
                        'file_size': 45000,
                    },
                    {
                        'file_id': 'oversized_file_id',
                        'file_unique_id': 'uniq_oversized',
                        'width': 4000,
                        'height': 3000,
                        'file_size': 7 * 1024 * 1024,
                    },
                ],
            },
        }

        client = Client()
        headers = {'HTTP_X_TELEGRAM_BOT_API_SECRET_TOKEN': 'super-secret-webhook-token'}
        with (
            patch('support.telegram.httpx.post', side_effect=fake_post),
            patch('support.telegram.httpx.stream', side_effect=fake_stream),
            patch('support.services.publish_session_event', side_effect=capture_publish),
        ):
            res = client.post(
                reverse('support:telegram_webhook'),
                data=json.dumps(webhook_payload),
                content_type='application/json',
                **headers,
            )

            self.assertEqual(res.status_code, 200)
            body = res.json()
            self.assertTrue(body['ok'])
            self.assertEqual(body['attachments_count'], 1)
            self.assertEqual(get_file_calls, [{'file_id': 'best_file_id'}])
            self.assertEqual(
                download_urls,
                ['https://api.telegram.org/file/bot123456:TEST-TOKEN-SECRET/photos/file_42.jpg'],
            )

            saved_msg = ChatMessage.objects.get(pk=body['message_id'])
            self.assertEqual(saved_msg.role, MessageRole.OPERATOR)
            self.assertEqual(saved_msg.source, MessageSource.TELEGRAM)
            self.assertEqual(saved_msg.content, 'Ось фото нового набору')
            self.assertEqual(saved_msg.telegram_message_id, 55001)

            saved_att = saved_msg.attachments.get()
            self.assertEqual(saved_att.telegram_file_unique_id, 'uniq_best_photo_42')
            self.assertIsNotNone(saved_att.synced_to_telegram_at)
            with saved_att.file.open('rb') as fp, Image.open(io.BytesIO(fp.read())) as parsed:
                self.assertEqual(parsed.format, 'WEBP')
                self.assertEqual(len(parsed.getexif()), 0)

            msg_events = [evt for evt in published_events if evt[1] == 'message']
            self.assertEqual(len(msg_events), 1)
            raw_event_data = msg_events[0][2]
            self.assertEqual(len(raw_event_data['attachments']), 1)
            self.assertEqual(
                raw_event_data['attachments'][0]['url'],
                reverse('support:chat_attachment', kwargs={'attachment_id': saved_att.id}),
            )
            client_safe = realtime.sanitize_event_for_client({
                'type': 'message',
                'session_uuid': str(session.session_uuid),
                'event_id': saved_msg.id,
                'data': raw_event_data,
            })
            self.assertEqual(len(client_safe['data']['attachments']), 1)
            self.assertNotIn('operator_name', client_safe['data'])

            dup_by_msg_id = client.post(
                reverse('support:telegram_webhook'),
                data=json.dumps(webhook_payload),
                content_type='application/json',
                **headers,
            )
            self.assertEqual(dup_by_msg_id.status_code, 200)
            self.assertTrue(dup_by_msg_id.json().get('duplicate'))

            dup_by_unique_id_payload = json.loads(json.dumps(webhook_payload))
            dup_by_unique_id_payload['update_id'] = 90002
            dup_by_unique_id_payload['message']['message_id'] = 55002
            dup_by_unique_id = client.post(
                reverse('support:telegram_webhook'),
                data=json.dumps(dup_by_unique_id_payload),
                content_type='application/json',
                **headers,
            )
            self.assertEqual(dup_by_unique_id.status_code, 200)
            self.assertTrue(dup_by_unique_id.json().get('duplicate'))
            self.assertEqual(ChatMessage.objects.filter(session=session).count(), 1)
            self.assertEqual(ChatAttachment.objects.filter(session=session).count(), 1)

            photo_only_payload = {
                'update_id': 90003,
                'message': {
                    'message_id': 55003,
                    'message_thread_id': 7100,
                    'chat': {'id': -1001999888777, 'type': 'supergroup'},
                    'from': {'id': 777001, 'is_bot': False, 'first_name': 'Марія'},
                    'photo': [
                        {
                            'file_id': 'photo_only_id',
                            'file_unique_id': 'uniq_photo_only_99',
                            'width': 320,
                            'height': 240,
                            'file_size': 30000,
                        }
                    ],
                },
            }
            res_photo_only = client.post(
                reverse('support:telegram_webhook'),
                data=json.dumps(photo_only_payload),
                content_type='application/json',
                **headers,
            )
            self.assertEqual(res_photo_only.status_code, 200)
            self.assertEqual(res_photo_only.json()['attachments_count'], 1)
            self.assertEqual(ChatAttachment.objects.filter(session=session).count(), 2)

    @override_settings(**TEST_TELEGRAM_SETTINGS)
    def test_telegram_api_failure_500_and_timeout_are_fail_silent(self) -> None:
        session = ChatSession.objects.create(
            user=self.customer,
            status=ChatSessionStatus.ESCALATED,
            is_escalated=True,
            assigned_operator=self.operator,
        )
        SupportTicket.objects.create(
            session=session,
            reason=TicketReason.COMPLAINT,
            status=TicketStatus.IN_PROGRESS,
            assigned_operator=self.operator,
            telegram_thread_id=7200,
        )
        validated = validate_and_convert_image(
            _make_image_bytes(fmt='JPEG', color=(150, 50, 50)),
            filename='fail500.jpg',
            content_type='image/jpeg',
        )

        with patch(
            'support.telegram.httpx.post',
            return_value=_fake_tg_response(None, status_code=500, ok=False),
        ):
            saved_msg = SupportDeskService.send_customer_message(
                session.session_uuid,
                'Тест 500 Telegram',
                attachments=[validated],
            )
        att_500 = saved_msg.attachments.get()
        self.assertIsNone(att_500.synced_to_telegram_at)

        op_client = Client()
        op_client.force_login(self.operator)
        with patch(
            'support.telegram.httpx.post',
            side_effect=httpx.ConnectTimeout('Telegram unreachable'),
        ):
            res_timeout = op_client.post(
                reverse('support:desk_reply', kwargs={'session_uuid': session.session_uuid}),
                {
                    'content': 'Відповідь при таймауті',
                    'attachments[]': [
                        _make_uploaded_image('t1.jpg'),
                        _make_uploaded_image('t2.jpg'),
                    ],
                },
            )
        self.assertEqual(res_timeout.status_code, 201)
        reply_msg = ChatMessage.objects.get(pk=res_timeout.json()['message']['id'])
        self.assertEqual(reply_msg.attachments.count(), 2)
        self.assertEqual(
            reply_msg.attachments.filter(synced_to_telegram_at__isnull=True).count(),
            2,
        )

        failed_webhook = {
            'update_id': 91001,
            'message': {
                'message_id': 56001,
                'message_thread_id': 7200,
                'chat': {'id': -1001999888777, 'type': 'supergroup'},
                'from': {'id': 777001, 'is_bot': False, 'first_name': 'Марія'},
                'photo': [
                    {
                        'file_id': 'broken_download',
                        'file_unique_id': 'uniq_broken_dl',
                        'width': 200,
                        'height': 200,
                        'file_size': 12000,
                    }
                ],
            },
        }
        client = Client()
        with patch(
            'support.telegram.httpx.post',
            return_value=_fake_tg_response(None, status_code=500, ok=False),
        ):
            res_wh = client.post(
                reverse('support:telegram_webhook'),
                data=json.dumps(failed_webhook),
                content_type='application/json',
                HTTP_X_TELEGRAM_BOT_API_SECRET_TOKEN='super-secret-webhook-token',
            )
        self.assertEqual(res_wh.status_code, 200)
        self.assertEqual(res_wh.json().get('ignored'), 'photo_download_failed')

    @override_settings(**TEST_TELEGRAM_SETTINGS)
    def test_telegram_caption_entity_boundary_album_and_sse_attachment_sanitization(self) -> None:
        prefix = '👤 <b>Олена Сидоренко:</b>\n'
        entity_heavy = 'A&B<C>D ' * 220
        caption_html, overflow_html = tg._split_telegram_caption(
            prefix,
            entity_heavy,
            empty_fallback_html='📷 Фото',
        )
        self.assertLessEqual(len(caption_html), tg.TELEGRAM_CAPTION_LIMIT)
        self.assertIsNotNone(overflow_html)
        self.assertLessEqual(len(overflow_html or ''), tg.TELEGRAM_MESSAGE_LIMIT)
        self.assertTrue(caption_html.startswith(prefix))
        self.assertNotRegex(caption_html, r'&(?:amp|lt|gt)?…$')
        self.assertEqual(caption_html.count('<b>'), caption_html.count('</b>'))
        self.assertNotRegex(overflow_html or '', r'&(?:amp|lt|gt)?…$')

        long_fallback = '📷 <b>' + ('Опис & <тег> ' * 120) + '</b>'
        safe_fallback, no_overflow = tg._split_telegram_caption(
            prefix,
            '',
            empty_fallback_html=long_fallback,
        )
        self.assertIsNone(no_overflow)
        self.assertLessEqual(len(safe_fallback), tg.TELEGRAM_CAPTION_LIMIT)
        self.assertNotIn('<b>', safe_fallback)
        self.assertNotRegex(safe_fallback, r'&(?:amp|lt|gt)?…$')

        session = ChatSession.objects.create(
            user=self.customer,
            status=ChatSessionStatus.ESCALATED,
            is_escalated=True,
            assigned_operator=self.operator,
        )
        SupportTicket.objects.create(
            session=session,
            reason=TicketReason.ORDER_ISSUE,
            status=TicketStatus.IN_PROGRESS,
            assigned_operator=self.operator,
            telegram_thread_id=5099,
        )

        album_img_1 = _make_image_bytes(fmt='JPEG', size=(300, 200), color=(180, 70, 50))
        album_img_2 = _make_image_bytes(fmt='JPEG', size=(240, 240), color=(50, 140, 200))

        def fake_post(url, json=None, data=None, files=None, timeout=None):
            file_id = (json or {}).get('file_id', '')
            if file_id == 'album_file_1':
                return _fake_tg_response({
                    'file_id': file_id,
                    'file_path': 'photos/a1.jpg',
                    'file_size': len(album_img_1),
                })
            return _fake_tg_response({
                'file_id': file_id,
                'file_path': 'photos/a2.jpg',
                'file_size': len(album_img_2),
            })

        def fake_stream(method, url, timeout=None):
            payload_bytes = album_img_1 if url.endswith('a1.jpg') else album_img_2
            resp = MagicMock()
            resp.status_code = 200
            resp.headers = {'content-length': str(len(payload_bytes))}
            resp.iter_bytes.return_value = iter([payload_bytes])
            cm = MagicMock()
            cm.__enter__.return_value = resp
            cm.__exit__.return_value = False
            return cm

        published: list[dict[str, Any]] = []

        def capture_event(session_uuid, event_type, data, *, event_id=None):
            published.append({'type': event_type, 'data': data, 'event_id': event_id})

        update_1 = {
            'update_id': 88001,
            'message': {
                'message_id': 99101,
                'media_group_id': 'mg-album-1',
                'message_thread_id': 5099,
                'chat': {'id': -1001999888777, 'type': 'supergroup'},
                'from': {'id': 777001, 'is_bot': False, 'first_name': 'Марія'},
                'caption': 'Надсилаю два фото кухні',
                'photo': [
                    {
                        'file_id': 'album_file_1',
                        'file_unique_id': 'uniq-album-1',
                        'width': 300,
                        'height': 200,
                        'file_size': len(album_img_1),
                    },
                ],
            },
        }
        update_2 = {
            'update_id': 88002,
            'message': {
                'message_id': 99102,
                'media_group_id': 'mg-album-1',
                'message_thread_id': 5099,
                'chat': {'id': -1001999888777, 'type': 'supergroup'},
                'from': {'id': 777001, 'is_bot': False, 'first_name': 'Марія'},
                'photo': [
                    {
                        'file_id': 'album_file_2',
                        'file_unique_id': 'uniq-album-2',
                        'width': 240,
                        'height': 240,
                        'file_size': len(album_img_2),
                    },
                ],
            },
        }

        client = Client()
        with (
            patch('support.telegram.httpx.post', side_effect=fake_post),
            patch('support.telegram.httpx.stream', side_effect=fake_stream),
            patch('support.services.publish_session_event', side_effect=capture_event),
        ):
            r1 = client.post(
                reverse('support:telegram_webhook'),
                data=json.dumps(update_1),
                content_type='application/json',
                HTTP_X_TELEGRAM_BOT_API_SECRET_TOKEN='super-secret-webhook-token',
            )
            r2 = client.post(
                reverse('support:telegram_webhook'),
                data=json.dumps(update_2),
                content_type='application/json',
                HTTP_X_TELEGRAM_BOT_API_SECRET_TOKEN='super-secret-webhook-token',
            )

        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(ChatAttachment.objects.filter(session=session).count(), 2)
        msg_events = [e for e in published if e['type'] == 'message']
        self.assertEqual(len(msg_events), 2)
        self.assertEqual(msg_events[0]['data']['content'], 'Надсилаю два фото кухні')
        self.assertEqual(len(msg_events[0]['data']['attachments']), 1)
        self.assertEqual(msg_events[1]['data']['content'], '')
        self.assertEqual(len(msg_events[1]['data']['attachments']), 1)

        unsafe_payload = {
            'type': 'message',
            'session_uuid': str(session.session_uuid),
            'event_id': 1,
            'data': {
                'id': 1,
                'role': MessageRole.OPERATOR,
                'sender': 'operator',
                'content': 'ok',
                'attachments': [
                    {'id': 1, 'url': '/support/chat/attachments/1/', 'width': 100, 'height': 100},
                    {'id': 2, 'url': 'javascript:alert(1)', 'width': 100, 'height': 100},
                    {'id': 3, 'url': 'https://evil.example/pixel.png', 'width': 100, 'height': 100},
                ],
                'created_at': '12:00',
            },
        }
        sanitized_client = realtime.sanitize_event_for_client(unsafe_payload)
        self.assertEqual(
            [a['url'] for a in sanitized_client['data']['attachments']],
            ['/support/chat/attachments/1/'],
        )
        sanitized_desk = realtime.format_event_for_desk(unsafe_payload)
        self.assertEqual(
            [a['url'] for a in sanitized_desk['data']['attachments']],
            ['/support/chat/attachments/1/'],
        )


class MultimodalWidgetAndDeskUiContractTest(TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.node_bin = shutil.which('node')
        factory = RequestFactory()
        req = factory.get('/menu/')
        req.user = AnonymousUser()
        cls.rendered_widget = render_to_string(
            'support/chat_widget.html',
            {'cart_items_count': 0, 'csp_nonce': 'slice4-nonce-123'},
            request=req,
        )
        xdata_match = re.search(
            r'id="ai-chat-widget"\s+x-data="(\{[\s\S]*?\n {2}\})"',
            cls.rendered_widget,
        )
        if not xdata_match:
            raise ValueError('Could not extract x-data from chat_widget.html')
        cls.xdata_expr = xdata_match.group(1)

    def _run_node(self, script_body: str) -> dict[str, Any]:
        if not self.node_bin:
            self.fail('Node.js executable is required for widget JS contract tests.')
        harness = f"""
        const vm = require('vm');
        class FakeFormData {{
          constructor() {{ this.entries = []; }}
          append(k, v) {{ this.entries.push([k, v]); }}
        }}
        class FakeFileReader {{
          readAsDataURL(file) {{
            this.result = 'data:' + (file.type || 'image/png') + ';base64,QUFB';
            if (typeof this.onload === 'function') this.onload();
          }}
        }}
        function makeWidget(options = {{}}) {{
          const fetchCalls = [];
          const fetchImpl = options.fetchImpl || (async (url, opts) => {{
            fetchCalls.push({{ url, opts }});
            return {{
              ok: true,
              status: 200,
              body: {{
                getReader: () => {{
                  let doneOnce = false;
                  return {{
                    read: async () => {{
                      if (doneOnce) return {{ done: true, value: undefined }};
                      doneOnce = true;
                      const payload = 'data: ' + JSON.stringify({{ token: 'Отримав фото' }}) + '\\n\\n' +
                        'data: ' + JSON.stringify({{ done: true }}) + '\\n\\n';
                      return {{ done: false, value: new TextEncoder().encode(payload) }};
                    }},
                  }};
                }},
              }},
              json: async () => ({{
                message: {{
                  id: 101,
                  role: 'USER',
                  sender: 'user',
                  content: '',
                  attachments: [{{ id: 1, url: '/support/chat/attachments/1/', width: 100, height: 100 }}],
                  created_at: '12:00',
                }},
              }}),
            }};
          }});
          const dialogEl = {{
            open: false,
            showModal() {{ this.open = true; }},
            close() {{ this.open = false; }},
            getBoundingClientRect() {{ return {{ left: 100, right: 600, top: 100, bottom: 500 }}; }},
          }};
          const doc = {{
            hidden: false,
            cookie: 'csrftoken=test-csrf',
            querySelector: () => null,
            getElementById: () => null,
            addEventListener: () => {{}},
            removeEventListener: () => {{}},
          }};
          const sandbox = {{
            document: doc,
            window: {{ htmx: null }},
            fetch: fetchImpl,
            FormData: FakeFormData,
            FileReader: FakeFileReader,
            AbortController,
            TextDecoder,
            encodeURIComponent,
            decodeURIComponent,
            JSON,
            Math,
            Array,
            Boolean,
            String,
            Number,
            Date,
            setTimeout: () => 1,
            clearTimeout: () => {{}},
          }};
          const obj = vm.runInNewContext('(' + {json.dumps(self.xdata_expr)} + ')', sandbox);
          obj.$nextTick = (cb) => cb();
          obj.$refs = {{
            msgContainer: {{ scrollTop: 0, scrollHeight: 400, clientHeight: 400 }},
            chatInput: {{ style: {{ height: '' }}, scrollHeight: 44 }},
            fileInput: {{ value: '', click() {{}} }},
            imagePreviewDialog: dialogEl,
          }};
          return {{ widget: obj, fetchCalls, dialogEl }};
        }}
        (async () => {{
          {script_body}
        }})().catch(err => {{
          console.error(err);
          process.exit(1);
        }});
        """
        proc = subprocess.run(  # noqa: S603
            [self.node_bin, '-'],
            input=harness,
            capture_output=True,
            text=True,
            encoding='utf-8',
            check=True,
        )
        return json.loads(proc.stdout)

    def test_chat_widget_multimodal_controls_preview_dialog_and_js_behavior(self) -> None:
        html = self.rendered_widget
        lowered = html.lower()
        for forbidden in ('gemini', 'mistral', 'chatgpt', 'openai'):
            self.assertNotIn(forbidden, lowered)
        self.assertIsNone(re.search(r'\b(?:llm|gpt)\b', lowered))

        form_match = re.search(r'<form\b[\s\S]*?</form>', html)
        self.assertIsNotNone(form_match)
        self.assertNotIn('<input', form_match.group(0))

        for marker in (
            'x-ref="fileInput"',
            'accept="image/jpeg,image/png,image/webp"',
            'Прикріпити фото',
            '@paste="handleInputPaste($event)"',
            '@dragover.prevent="handleDragOver($event)"',
            '@drop.prevent="handleDrop($event)"',
            'w-[56px] h-[56px]',
            'max-w-[160px] max-h-[120px]',
            'w-[80px] h-[80px]',
            'x-ref="imagePreviewDialog"',
            'closedby="any"',
            'max-w-[520px] w-[calc(100%-2rem)] max-h-[70vh]',
        ):
            self.assertIn(marker, html)

        result = self._run_node(
            """
            const { widget, fetchCalls, dialogEl } = makeWidget();
            widget.open = true;

            widget.addPendingFiles([{ name: 'voice.ogg', type: 'audio/ogg', size: 1200 }]);
            const audioErr = widget.attachmentError;

            widget.addPendingFiles([{ name: 'huge.jpg', type: 'image/jpeg', size: 6 * 1024 * 1024 }]);
            const sizeErr = widget.attachmentError;

            widget.addPendingFiles([
              { name: 'a.jpg', type: 'image/jpeg', size: 1000 },
              { name: 'b.png', type: 'image/png', size: 1000 },
              { name: 'c.webp', type: 'image/webp', size: 1000 },
              { name: 'd.jpg', type: 'image/jpeg', size: 1000 },
            ]);
            const countErr = widget.attachmentError;
            const acceptedCount = widget.pendingAttachments.length;
            const firstPreview = widget.pendingAttachments[0]?.previewUrl || '';

            await widget.sendMessage();
            const streamUsedFormData = fetchCalls[0]?.opts?.body?.constructor?.name === 'FakeFormData';
            const streamEntryKeys = (fetchCalls[0]?.opts?.body?.entries || []).map(e => e[0]);

            widget.handleInputPaste({
              clipboardData: {
                items: [{
                  kind: 'file',
                  type: 'image/png',
                  getAsFile: () => ({ name: 'paste.png', type: 'image/png', size: 500 }),
                }],
              },
              preventDefault() {},
            });
            const pastedCount = widget.pendingAttachments.length;

            widget.openImagePreview('/support/chat/attachments/42/');
            const openBeforeEsc = {
              dialogOpen: dialogEl.open,
              previewOpen: widget.previewImageOpen,
              widgetOpen: widget.open,
            };
            if (widget.previewImageOpen) {
              widget.closeImagePreview();
            } else if (widget.open) {
              widget.closeChat(true);
            }
            const afterEsc = {
              dialogOpen: dialogEl.open,
              previewOpen: widget.previewImageOpen,
              widgetOpen: widget.open,
            };

            widget.openImagePreview('/support/chat/attachments/42/');
            widget.handleImagePreviewPointerDown({ target: dialogEl, clientX: 250, clientY: 250 });
            widget.handleImagePreviewPointerUp({ target: dialogEl, clientX: 10, clientY: 10 });
            const afterInsideDrag = { dialogOpen: dialogEl.open, previewOpen: widget.previewImageOpen };

            widget.handleImagePreviewPointerDown({ target: dialogEl, clientX: 10, clientY: 10 });
            widget.handleImagePreviewPointerUp({ target: dialogEl, clientX: 10, clientY: 10 });
            const afterBackdrop = { dialogOpen: dialogEl.open, previewOpen: widget.previewImageOpen };

            process.stdout.write(JSON.stringify({
              audioErr,
              sizeErr,
              countErr,
              acceptedCount,
              firstPreview,
              streamUsedFormData,
              streamEntryKeys,
              pastedCount,
              openBeforeEsc,
              afterEsc,
              afterInsideDrag,
              afterBackdrop,
            }));
            """
        )

        self.assertEqual(result['audioErr'], AUDIO_NOT_SUPPORTED_MESSAGE)
        self.assertIn('5 МБ', result['sizeErr'])
        self.assertIn('3 зображень', result['countErr'])
        self.assertEqual(result['acceptedCount'], 3)
        self.assertTrue(result['firstPreview'].startswith('data:image/jpeg;base64,'))
        self.assertTrue(result['streamUsedFormData'])
        self.assertEqual(
            result['streamEntryKeys'],
            ['message', 'attachments[]', 'attachments[]', 'attachments[]'],
        )
        self.assertEqual(result['pastedCount'], 1)
        self.assertTrue(result['openBeforeEsc']['dialogOpen'])
        self.assertTrue(result['openBeforeEsc']['previewOpen'])
        self.assertFalse(result['afterEsc']['dialogOpen'])
        self.assertFalse(result['afterEsc']['previewOpen'])
        self.assertTrue(result['afterEsc']['widgetOpen'])
        self.assertTrue(result['afterInsideDrag']['dialogOpen'])
        self.assertTrue(result['afterInsideDrag']['previewOpen'])
        self.assertFalse(result['afterBackdrop']['dialogOpen'])
        self.assertFalse(result['afterBackdrop']['previewOpen'])

    def test_desk_thread_and_index_multimodal_markup_and_dialog_contract(self) -> None:
        with tempfile.TemporaryDirectory() as media_dir:
            with override_settings(MEDIA_ROOT=media_dir):
                operator = User.objects.create_user(
                    email='desk-ui-op@example.com',
                    password='Password123!',
                    role=Role.RESTAURANT_ADMIN,
                )
                customer = User.objects.create_user(
                    email='desk-ui-cust@example.com',
                    password='Password123!',
                    role=Role.CUSTOMER,
                )
                session = ChatSession.objects.create(
                    user=customer,
                    status=ChatSessionStatus.ESCALATED,
                    is_escalated=True,
                    assigned_operator=operator,
                )
                SupportTicket.objects.create(
                    session=session,
                    reason=TicketReason.ORDER_ISSUE,
                    status=TicketStatus.IN_PROGRESS,
                    assigned_operator=operator,
                )
                img = validate_and_convert_image(
                    _make_image_bytes(fmt='JPEG', color=(110, 120, 130)),
                    filename='desk.jpg',
                    content_type='image/jpeg',
                )
                msg_single = ChatMessage.objects.create(
                    session=session,
                    role=MessageRole.USER,
                    source=MessageSource.WEB,
                    content='Одне фото',
                )
                att_single = create_chat_attachment(session, img, message=msg_single, uploader_user=customer)

                msg_multi = ChatMessage.objects.create(
                    session=session,
                    role=MessageRole.OPERATOR,
                    source=MessageSource.WEB,
                    sender_user=operator,
                    content='Два фото',
                )
                att_m1 = create_chat_attachment(session, img, message=msg_multi, uploader_user=operator)
                att_m2 = create_chat_attachment(session, img, message=msg_multi, uploader_user=operator)

                client = Client()
                client.force_login(operator)
                res = client.get(reverse('support:desk_session', kwargs={'session_uuid': session.session_uuid}))
                self.assertEqual(res.status_code, 200)
                html = res.content.decode('utf-8')

                for expected in (
                    'tailwind.css?v=',
                    'id="desk-image-preview-dialog"',
                    'closedby="any"',
                    '@cancel.prevent="closeImagePreview()"',
                    'max-w-[520px] w-[calc(100%-2rem)] max-h-[70vh]',
                    'max-w-[160px] max-h-[120px] w-auto h-auto',
                    'w-[80px] h-[80px] max-w-[80px] max-h-[80px]',
                    'w-[56px] h-[56px] max-w-[56px] max-h-[56px]',
                    'w-12 h-12 min-h-[48px] min-w-[48px]',
                    'id="desk-reply-input"',
                    'chat-auto-textarea',
                    'lg:max-w-[320px]',
                    'xl:max-w-[360px]',
                    'overflow-x-hidden',
                    'id="desk-reply-file-input"',
                    'handleReplyPaste',
                    'handleReplyDragEnter',
                    'handleReplyDrop',
                    reverse('support:chat_attachment', kwargs={'attachment_id': att_single.id}),
                    reverse('support:chat_attachment', kwargs={'attachment_id': att_m1.id}),
                    reverse('support:chat_attachment', kwargs={'attachment_id': att_m2.id}),
                ):
                    self.assertIn(expected, html)

                past_session = ChatSession.objects.create(
                    user=customer,
                    status=ChatSessionStatus.RESOLVED,
                    is_escalated=False,
                )
                past_msg_1 = ChatMessage.objects.create(
                    session=past_session,
                    role=MessageRole.USER,
                    source=MessageSource.WEB,
                    content='',
                )
                past_att_1 = create_chat_attachment(past_session, img, message=past_msg_1, uploader_user=customer)
                past_msg_2 = ChatMessage.objects.create(
                    session=past_session,
                    role=MessageRole.USER,
                    source=MessageSource.WEB,
                    content='Два фото з минулого чату',
                )
                past_att_2 = create_chat_attachment(past_session, img, message=past_msg_2, uploader_user=customer)
                past_att_3 = create_chat_attachment(past_session, img, message=past_msg_2, uploader_user=customer)

                past_res = client.get(
                    reverse(
                        'support:desk_past_history_partial',
                        kwargs={'past_session_uuid': past_session.session_uuid},
                    ),
                    {'session_uuid': str(session.session_uuid)},
                )
                self.assertEqual(past_res.status_code, 200)
                past_html = past_res.content.decode('utf-8')
                self.assertIn('overflow-x-hidden', past_html)
                self.assertIn('max-w-[160px] max-h-[120px] w-auto h-auto', past_html)
                self.assertIn('w-[80px] h-[80px] max-w-[80px] max-h-[80px]', past_html)
                self.assertIn(
                    reverse('support:chat_attachment', kwargs={'attachment_id': past_att_1.id}),
                    past_html,
                )
                self.assertIn(
                    reverse('support:chat_attachment', kwargs={'attachment_id': past_att_2.id}),
                    past_html,
                )
                self.assertIn(
                    reverse('support:chat_attachment', kwargs={'attachment_id': past_att_3.id}),
                    past_html,
                )

    def test_chat_widget_instant_blob_preview_drag_filter_409_handoff_and_error_recovery(self) -> None:
        result = self._run_node(
            """
            const createdBlobs = [];
            const revokedBlobs = [];
            let blobSeq = 0;
            const fakeURL = {
              createObjectURL(file) {
                const u = 'blob:fake/' + (++blobSeq) + '/' + (file.name || 'f');
                createdBlobs.push(u);
                return u;
              },
              revokeObjectURL(u) {
                revokedBlobs.push(u);
              },
            };

            const calls = [];
            let streamMode = '409_escalated';
            const customFetch = async (url, opts) => {
              calls.push({ url, opts });
              if (url === '/support/chat/stream/') {
                if (streamMode === '409_escalated') {
                  return {
                    ok: false,
                    status: 409,
                    json: async () => ({
                      error: 'Запит передано оператору.',
                      error_code: 'SESSION_ESCALATED',
                      is_escalated: true,
                      status: 'ESCALATED',
                    }),
                  };
                }
                if (streamMode === '400_bad') {
                  return {
                    ok: false,
                    status: 400,
                    json: async () => ({
                      error: 'Пошкоджений файл.',
                      error_code: 'UNSUPPORTED_MEDIA_TYPE',
                    }),
                  };
                }
                if (streamMode === '429_limit') {
                  return {
                    ok: false,
                    status: 429,
                    json: async () => ({ error: 'Забагато запитів.' }),
                  };
                }
                throw new Error('Network failure');
              }
              if (url === '/support/chat/message/') {
                return {
                  ok: true,
                  status: 201,
                  json: async () => ({
                    message: {
                      id: 301,
                      role: 'user',
                      sender: 'user',
                      content: 'Терміново фото',
                      attachments: [{ id: 77, url: '/support/chat/attachments/77/', width: 200, height: 150 }],
                      created_at: '14:10',
                    },
                  }),
                };
              }
              if (url === '/support/chat/history/') {
                return {
                  ok: true,
                  status: 200,
                  json: async () => ({
                    session_uuid: 'sess-409',
                    status: 'ESCALATED',
                    is_escalated: true,
                    operator_connected: false,
                    last_message_id: 301,
                    messages: [{
                      id: 301,
                      role: 'user',
                      sender: 'user',
                      content: 'Терміново фото',
                      attachments: [{ id: 77, url: '/support/chat/attachments/77/', width: 200, height: 150 }],
                      created_at: '14:10',
                    }],
                  }),
                };
              }
              return { ok: true, status: 200, json: async () => ({}) };
            };

            const sandbox = {
              document: {
                hidden: false,
                cookie: 'csrftoken=test-csrf',
                activeElement: null,
                querySelector: () => null,
                getElementById: () => null,
                addEventListener: () => {},
                removeEventListener: () => {},
              },
              window: { htmx: null },
              URL: fakeURL,
              fetch: customFetch,
              FormData: FakeFormData,
              AbortController,
              TextDecoder,
              encodeURIComponent,
              decodeURIComponent,
              JSON,
              Math,
              Array,
              Boolean,
              String,
              Number,
              Date,
              setTimeout: () => 1,
              clearTimeout: () => {},
            };
            const dialogEl = {
              open: false,
              showModal() { this.open = true; },
              close() { this.open = false; },
              getBoundingClientRect() { return { left: 100, right: 600, top: 100, bottom: 500 }; },
            };
            let triggerFocused = false;
            const thumbTrigger = { isConnected: true, focus() { triggerFocused = true; } };
            sandbox.document.activeElement = thumbTrigger;

            const w = vm.runInNewContext('(' + """ + json.dumps(self.xdata_expr) + """ + ')', sandbox);
            w.$nextTick = (cb) => cb();
            w.$refs = {
              msgContainer: { scrollTop: 0, scrollHeight: 400, clientHeight: 400 },
              chatInput: { style: { height: '' }, scrollHeight: 44 },
              fileInput: { value: '', click() {} },
              imagePreviewDialog: dialogEl,
              chatDialog: { focus() {} },
            };
            w.open = true;

            w.handleDragEnter({ dataTransfer: { types: ['text/plain'] } });
            const textDragIgnored = !w.isDragOver && w.dragDepth === 0;
            w.handleDragEnter({ dataTransfer: { types: ['Files'] } });
            const fileDragActive = w.isDragOver && w.dragDepth === 1;
            w.handleDragLeave();
            const fileDragCleared = !w.isDragOver && w.dragDepth === 0;

            w.addPendingFiles([{ name: 'instant.png', type: 'image/png', size: 1234 }]);
            const instantBlobUrl = w.pendingAttachments[0]?.previewUrl || '';
            w.input = 'Терміново фото';
            await w.sendMessage();

            const handoffUrls = calls.map(c => c.url);
            const messageCall = calls.find(c => c.url === '/support/chat/message/');
            const handoffUsedFormData = messageCall?.opts?.body?.constructor?.name === 'FakeFormData';
            const handoffEntries = (messageCall?.opts?.body?.entries || []).map(e => e[0]);
            const handoffRevokedBlob = revokedBlobs.includes(instantBlobUrl);

            w.isEscalated = false;
            w.status = 'ACTIVE';
            w.messages = [];
            streamMode = '400_bad';
            w.addPendingFiles([{ name: 'corrupt.jpg', type: 'image/jpeg', size: 500 }]);
            const badBlob = w.pendingAttachments[0].previewUrl;
            w.input = 'Мій текст 400';
            await w.sendMessage();
            const after400 = {
              inputRestored: w.input,
              pendingCount: w.pendingAttachments.length,
              userMsgRemoved: !w.messages.some(m => m.role === 'user'),
              badBlobRevoked: revokedBlobs.includes(badBlob),
            };

            w.messages = [];
            streamMode = '429_limit';
            w.addPendingFiles([{ name: 'retry.jpg', type: 'image/jpeg', size: 500 }]);
            w.input = 'Мій текст 429';
            await w.sendMessage();
            const after429 = {
              inputRestored: w.input,
              pendingCount: w.pendingAttachments.length,
              userMsgRemoved: !w.messages.some(m => m.role === 'user'),
            };

            w.clearPendingAttachments(true);
            w.messages = [];
            streamMode = 'network';
            w.addPendingFiles([{ name: 'net.jpg', type: 'image/jpeg', size: 500 }]);
            w.input = 'Мій текст мережа';
            await w.sendMessage();
            const afterNetwork = {
              inputRestored: w.input,
              pendingCount: w.pendingAttachments.length,
              userMsgRemoved: !w.messages.some(m => m.role === 'user'),
            };

            w.openImagePreview('/support/chat/attachments/77/');
            w.handleImagePreviewClose();
            const guardActiveAfterCancel = (Date.now() - w.previewClosedAt) < 80;
            const focusRestoredToTrigger = triggerFocused;

            process.stdout.write(JSON.stringify({
              textDragIgnored,
              fileDragActive,
              fileDragCleared,
              instantBlobUrl,
              handoffUrls,
              handoffUsedFormData,
              handoffEntries,
              handoffRevokedBlob,
              after400,
              after429,
              afterNetwork,
              guardActiveAfterCancel,
              focusRestoredToTrigger,
            }));
            """
        )

        self.assertTrue(result['textDragIgnored'])
        self.assertTrue(result['fileDragActive'])
        self.assertTrue(result['fileDragCleared'])
        self.assertTrue(result['instantBlobUrl'].startswith('blob:fake/'))
        self.assertEqual(
            result['handoffUrls'],
            ['/support/chat/stream/', '/support/chat/message/', '/support/chat/history/'],
        )
        self.assertTrue(result['handoffUsedFormData'])
        self.assertEqual(result['handoffEntries'], ['message', 'attachments[]'])
        self.assertTrue(result['handoffRevokedBlob'])
        self.assertEqual(result['after400']['inputRestored'], 'Мій текст 400')
        self.assertEqual(result['after400']['pendingCount'], 0)
        self.assertTrue(result['after400']['userMsgRemoved'])
        self.assertTrue(result['after400']['badBlobRevoked'])
        self.assertEqual(result['after429']['inputRestored'], 'Мій текст 429')
        self.assertEqual(result['after429']['pendingCount'], 1)
        self.assertTrue(result['after429']['userMsgRemoved'])
        self.assertEqual(result['afterNetwork']['inputRestored'], 'Мій текст мережа')
        self.assertEqual(result['afterNetwork']['pendingCount'], 1)
        self.assertTrue(result['afterNetwork']['userMsgRemoved'])
        self.assertTrue(result['guardActiveAfterCancel'])
        self.assertTrue(result['focusRestoredToTrigger'])

    def test_desk_controller_runtime_append_messages_multipart_reply_and_escape_precedence(self) -> None:
        if not self.node_bin:
            self.fail('Node.js executable is required for desk JS runtime contract tests.')
        operator = User.objects.create_user(
            email='desk-vm-op@example.com',
            password='Password123!',
            role=Role.RESTAURANT_ADMIN,
        )
        client = Client()
        client.force_login(operator)
        res = client.get(reverse('support:desk_index'))
        self.assertEqual(res.status_code, 200)
        desk_html = res.content.decode('utf-8')
        fn_match = re.search(
            r'<script\b[^>]*>\s*(function supportDeskController\([\s\S]*?)\s*</script>',
            desk_html,
        )
        self.assertIsNotNone(fn_match)
        controller_src = fn_match.group(1)

        harness = f"""
        const vm = require('vm');
        class FakeFormData {{
          constructor() {{ this.entries = []; }}
          append(k, v) {{ this.entries.push([k, v]); }}
        }}
        class FakeElement {{
          constructor(tag) {{
            this.tagName = String(tag).toUpperCase();
            this.attrs = {{}};
            this.children = [];
            this.className = '';
            this.textContent = '';
            this.src = '';
            this.alt = '';
            this.loading = '';
            this.type = '';
            this.listeners = {{}};
            this.dataset = {{}};
            this.scrollTop = 0;
            this.scrollHeight = 200;
            this.open = false;
          }}
          setAttribute(k, v) {{ this.attrs[k] = String(v); }}
          getAttribute(k) {{ return k in this.attrs ? this.attrs[k] : null; }}
          appendChild(child) {{ this.children.push(child); return child; }}
          insertBefore(child, ref) {{
            const idx = this.children.indexOf(ref);
            if (idx === -1) this.children.push(child);
            else this.children.splice(idx, 0, child);
            return child;
          }}
          addEventListener(evt, fn) {{
            if (!this.listeners[evt]) this.listeners[evt] = [];
            this.listeners[evt].push(fn);
          }}
          removeEventListener() {{}}
          click() {{
            for (const fn of (this.listeners.click || [])) fn();
          }}
          showModal() {{ this.open = true; }}
          close() {{ this.open = false; }}
          getBoundingClientRect() {{ return {{ left: 50, right: 550, top: 50, bottom: 450 }}; }}
          findAll(pred, acc = []) {{
            for (const c of this.children) {{
              if (pred(c)) acc.push(c);
              if (typeof c.findAll === 'function') c.findAll(pred, acc);
            }}
            return acc;
          }}
          querySelector(sel) {{
            const m = /^\\[data-message-id="(\\d+)"\\]$/.exec(sel);
            if (m) {{
              return this.findAll(el => el.getAttribute && el.getAttribute('data-message-id') === m[1])[0] || null;
            }}
            return null;
          }}
          querySelectorAll(sel) {{
            if (sel === '[data-message-id]') {{
              return this.findAll(el => el.getAttribute && el.getAttribute('data-message-id') !== null);
            }}
            return [];
          }}
        }}

        const listEl = new FakeElement('div');
        const previewDialog = new FakeElement('dialog');
        const fileInputEl = new FakeElement('input');
        const docListeners = {{}};
        const revoked = [];
        let blobSeq = 0;

        const doc = {{
          hidden: false,
          cookie: 'csrftoken=desk-csrf',
          activeElement: null,
          body: new FakeElement('body'),
          getElementById(id) {{
            if (id === 'desk-messages-list') return listEl;
            if (id === 'desk-image-preview-dialog') return previewDialog;
            if (id === 'desk-reply-file-input') return fileInputEl;
            return null;
          }},
          querySelector: () => null,
          createElement: (tag) => new FakeElement(tag),
          createElementNS: (_ns, tag) => new FakeElement(tag),
          createTextNode: (txt) => ({{ textContent: String(txt) }}),
          addEventListener(evt, fn, capture) {{
            const key = evt + ':' + (capture ? 'cap' : 'bub');
            if (!docListeners[key]) docListeners[key] = [];
            docListeners[key].push(fn);
          }},
          removeEventListener() {{}},
        }};

        const fetchCalls = [];
        let replyStatus = 201;
        const fakeFetch = async (url, opts) => {{
          fetchCalls.push({{ url, opts }});
          if (replyStatus === 400) {{
            return {{
              ok: false,
              status: 400,
              json: async () => ({{
                error: 'Голосові повідомлення не підтримуються — будь ласка, напишіть текстом.',
                error_code: 'AUDIO_NOT_SUPPORTED',
              }}),
            }};
          }}
          return {{
            ok: true,
            status: 201,
            json: async () => ({{
              status: 'ok',
              message: {{
                id: 503,
                sender: 'operator',
                source: 'WEB',
                source_badge: 'Web',
                sender_label: 'Оператор',
                content: 'Тримайте фото',
                attachments: [
                  {{ id: 10, url: '/support/chat/attachments/10/', width: 200, height: 150 }},
                ],
                created_at: '15:00',
              }},
            }}),
          }};
        }};

        const sandbox = {{
          document: doc,
          window: {{ innerWidth: 1280, htmx: null, history: null }},
          URL: {{
            createObjectURL(f) {{ return 'blob:desk/' + (++blobSeq) + '/' + f.name; }},
            revokeObjectURL(u) {{ revoked.push(u); }},
          }},
          URLSearchParams,
          FormData: FakeFormData,
          fetch: fakeFetch,
          encodeURIComponent,
          decodeURIComponent,
          JSON,
          Math,
          Array,
          Boolean,
          String,
          Number,
          Date,
          setTimeout: () => 1,
          clearTimeout: () => {{}},
        }};
        vm.runInNewContext({json.dumps(controller_src)}, sandbox);
        const ctrl = sandbox.supportDeskController({{
          activeTab: 'in_progress',
          activeSessionUuid: '11111111-1111-1111-1111-111111111111',
          lastMessageId: 0,
          sessionStatus: 'ESCALATED',
          isOwnedByMe: true,
        }});
        ctrl.$nextTick = (cb) => cb();
        ctrl.init();

        (async () => {{
          ctrl.appendMessages([
            {{
              id: 501,
              sender: 'user',
              sender_label: 'Клієнт',
              content: 'Одне фото',
              attachments: [{{ id: 1, url: '/support/chat/attachments/1/', width: 300, height: 200 }}],
              created_at: '14:58',
            }},
            {{
              id: 502,
              sender: 'user',
              sender_label: 'Клієнт',
              content: '',
              attachments: [
                {{ id: 2, url: '/support/chat/attachments/2/', width: 300, height: 200 }},
                {{ id: 3, url: '/support/chat/attachments/3/', width: 300, height: 200 }},
              ],
              created_at: '14:59',
            }},
          ]);

          const imgs = listEl.findAll(el => el.tagName === 'IMG');
          const singleImgClass = imgs[0]?.className || '';
          const multiImg1Class = imgs[1]?.className || '';
          const multiImg2Class = imgs[2]?.className || '';
          const buttons = listEl.findAll(el => el.tagName === 'BUTTON');
          buttons[0].click();
          const previewUrlAfterClick = ctrl.previewImageUrl;
          const previewOpenAfterClick = ctrl.previewImageOpen && previewDialog.open;

          ctrl.contextDrawerOpen = true;
          let escPrevented = false;
          let escStopped = false;
          for (const fn of (docListeners['keydown:cap'] || [])) {{
            fn({{
              key: 'Escape',
              preventDefault() {{ escPrevented = true; }},
              stopPropagation() {{ escStopped = true; }},
            }});
          }}
          const afterEscCapture = {{
            previewClosed: !ctrl.previewImageOpen && !previewDialog.open,
            drawerStillOpen: ctrl.contextDrawerOpen,
            escPrevented,
            escStopped,
          }};

          ctrl.handleReplyDragEnter({{ dataTransfer: {{ types: ['text/plain'] }} }});
          const textDragIgnored = !ctrl.replyDragOver;
          ctrl.handleReplyDragEnter({{ dataTransfer: {{ types: ['Files'] }} }});
          ctrl.handleReplyDragEnter({{ dataTransfer: {{ types: ['Files'] }} }});
          ctrl.handleReplyDragLeave();
          const nestedChildDragStaysActive = ctrl.replyDragOver;
          ctrl.handleReplyDragLeave();
          const dragClearedOnFinalLeave = !ctrl.replyDragOver;

          ctrl.handleReplyDrop({{
            dataTransfer: {{
              files: [{{ name: 'voice.ogg', type: 'audio/ogg', size: 100 }}],
            }},
          }});
          const audioDropErr = ctrl.errorBanner;

          ctrl.handleReplyPaste({{
            clipboardData: {{
              items: [{{
                kind: 'file',
                getAsFile: () => ({{ name: 'reply.png', type: 'image/png', size: 800 }}),
              }}],
            }},
            preventDefault() {{}},
          }});
          const pastedBlob = ctrl.pendingAttachments[0]?.previewUrl || '';
          ctrl.replyText = 'Тримайте фото';

          replyStatus = 400;
          await ctrl.sendReply();
          const afterReply400 = {{
            errorBanner: ctrl.errorBanner,
            pendingPreserved: ctrl.pendingAttachments.length,
          }};

          replyStatus = 201;
          await ctrl.sendReply();
          const replyCalls = fetchCalls.filter(c => String(c.url || '').includes('/reply/'));
          const lastFetch = replyCalls[replyCalls.length - 1];
          const afterReply201 = {{
            usedFormData: lastFetch?.opts?.body?.constructor?.name === 'FakeFormData',
            entryKeys: (lastFetch?.opts?.body?.entries || []).map(e => e[0]),
            pendingCleared: ctrl.pendingAttachments.length === 0,
            blobRevoked: revoked.includes(pastedBlob),
            appendedReplyMsg: Boolean(listEl.querySelector('[data-message-id="503"]')),
          }};

          process.stdout.write(JSON.stringify({{
            singleImgClass,
            multiImg1Class,
            multiImg2Class,
            previewUrlAfterClick,
            previewOpenAfterClick,
            afterEscCapture,
            textDragIgnored,
            nestedChildDragStaysActive,
            dragClearedOnFinalLeave,
            audioDropErr,
            pastedBlob,
            afterReply400,
            afterReply201,
          }}));
        }})().catch(err => {{
          console.error(err);
          process.exit(1);
        }});
        """
        proc = subprocess.run(  # noqa: S603
            [self.node_bin, '-'],
            input=harness,
            capture_output=True,
            text=True,
            encoding='utf-8',
            check=True,
        )
        out = json.loads(proc.stdout)
        self.assertIn('max-w-[160px] max-h-[120px]', out['singleImgClass'])
        self.assertIn('w-[80px] h-[80px]', out['multiImg1Class'])
        self.assertIn('w-[80px] h-[80px]', out['multiImg2Class'])
        self.assertEqual(out['previewUrlAfterClick'], '/support/chat/attachments/1/')
        self.assertTrue(out['previewOpenAfterClick'])
        self.assertTrue(out['afterEscCapture']['previewClosed'])
        self.assertTrue(out['afterEscCapture']['drawerStillOpen'])
        self.assertTrue(out['afterEscCapture']['escPrevented'])
        self.assertTrue(out['afterEscCapture']['escStopped'])
        self.assertTrue(out['textDragIgnored'])
        self.assertTrue(out['nestedChildDragStaysActive'])
        self.assertTrue(out['dragClearedOnFinalLeave'])
        self.assertEqual(out['audioDropErr'], AUDIO_NOT_SUPPORTED_MESSAGE)
        self.assertTrue(out['pastedBlob'].startswith('blob:desk/'))
        self.assertEqual(out['afterReply400']['errorBanner'], AUDIO_NOT_SUPPORTED_MESSAGE)
        self.assertEqual(out['afterReply400']['pendingPreserved'], 1)
        self.assertTrue(out['afterReply201']['usedFormData'])
        self.assertEqual(out['afterReply201']['entryKeys'], ['message', 'attachments[]'])
        self.assertTrue(out['afterReply201']['pendingCleared'])
        self.assertTrue(out['afterReply201']['blobRevoked'])
        self.assertTrue(out['afterReply201']['appendedReplyMsg'])
