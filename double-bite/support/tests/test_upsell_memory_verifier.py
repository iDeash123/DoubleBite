import re
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from asgiref.sync import sync_to_async
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.contrib.sessions.backends.db import SessionStore
from django.core.cache import cache
from django.db import DatabaseError
from django.template.loader import render_to_string
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from hypothesis import given
from hypothesis import settings as hypothesis_settings
from hypothesis import strategies as st
from menu.models import (
    AllergenCode,
    Category,
    Dish,
    DishOption,
    Promotion,
    PromoType,
    UpsellGroup,
)
from orders.middleware import (
    GUEST_TOKEN_SESSION_KEY,
    PRE_LOGIN_GUEST_TOKEN_SESSION_KEY,
)
from orders.models import PaymentMethod
from orders.services import CartService, OrderService

from support.agent.client import GeminiSupportAgent
from support.agent.gemini import GeminiAPIError
from support.agent.prompts import SYSTEM_PROMPT
from support.agent.tools import execute_agent_tool
from support.agent.verifier import (
    ResponseVerifier,
    TurnFactLedger,
    build_turn_fact_ledger_from_db,
    compress_to_max_sentences,
    count_sentences,
    split_sentences,
)
from support.cache import get_static_ai_prefix, invalidate_static_ai_prefix
from support.memory import (
    MAX_COMPRESSED_SUMMARY_CHARS,
    MAX_ROLLING_PROFILE_SUMMARY_CHARS,
    RAW_RECENT_MESSAGES_COUNT,
    build_deterministic_summary,
    compress_session_history_async,
    compute_compression_window,
    extract_preferences_from_text,
    format_customer_memory_context,
    get_customer_memory,
    merge_guest_memory_to_user,
    trim_history_after_compression,
    update_customer_memory,
    update_customer_memory_from_order,
    update_customer_memory_from_session,
)
from support.models import (
    AITurnAuditLog,
    ChatMessage,
    ChatSession,
    CustomerMemory,
    MessageRole,
    MessageSource,
)
from support.services import ChatSessionService
from support.views import _get_history

User = get_user_model()


class _FakeDelta:
    def __init__(self, content: str | None = None, tool_calls: list | None = None):
        self.content = content
        self.tool_calls = tool_calls


class _FakeChoice:
    def __init__(self, content: str | None = None, tool_calls: list | None = None):
        self.delta = _FakeDelta(content=content, tool_calls=tool_calls)


class _FakeChunk:
    def __init__(
        self,
        content: str | None = None,
        tool_calls: list | None = None,
        usage: object | None = None,
    ):
        self.data = SimpleNamespace(
            choices=[_FakeChoice(content=content, tool_calls=tool_calls)],
            usage=usage,
        )


class _FakeAsyncStream:
    def __init__(self, chunks: list[_FakeChunk]):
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


class Slice5PropertyBasedTests(SimpleTestCase):
    @hypothesis_settings(max_examples=80, deadline=None)
    @given(
        msg_ids=st.lists(
            st.integers(min_value=1, max_value=5000),
            min_size=0,
            max_size=40,
            unique=True,
        ),
        cursor=st.integers(min_value=0, max_value=1500),
        trigger=st.integers(min_value=2, max_value=24),
        keep_raw=st.integers(min_value=1, max_value=12),
    )
    def test_memory_compression_window_invariants_and_idempotency(
        self,
        msg_ids: list[int],
        cursor: int,
        trigger: int,
        keep_raw: int,
    ) -> None:
        messages = [
            {'id': mid, 'role': 'user' if idx % 2 == 0 else 'assistant', 'content': f'Повідомлення {mid}'}
            for idx, mid in enumerate(msg_ids)
        ]
        expected_unsummarized_ids = sorted(mid for mid in msg_ids if mid > cursor)
        expected_keep = min(keep_raw, trigger - 1)

        window = compute_compression_window(
            messages,
            summarized_up_to_msg_id=cursor,
            trigger_count=trigger,
            keep_raw_count=keep_raw,
        )

        combined_ids = [m['id'] for m in window.to_summarize] + [m['id'] for m in window.raw_tail]
        self.assertEqual(combined_ids, expected_unsummarized_ids)

        if len(expected_unsummarized_ids) < trigger:
            self.assertFalse(window.should_compress)
            self.assertEqual(window.to_summarize, ())
            self.assertEqual(window.new_summarized_up_to_msg_id, cursor)
        else:
            self.assertTrue(window.should_compress)
            self.assertEqual(len(window.raw_tail), expected_keep)
            self.assertGreaterEqual(len(window.to_summarize), 1)
            self.assertGreater(window.new_summarized_up_to_msg_id, cursor)
            self.assertLess(window.new_summarized_up_to_msg_id, window.raw_tail[0]['id'])

            second = compute_compression_window(
                messages,
                summarized_up_to_msg_id=window.new_summarized_up_to_msg_id,
                trigger_count=trigger,
                keep_raw_count=keep_raw,
            )
            self.assertFalse(second.should_compress)
            self.assertEqual(second.to_summarize, ())
            self.assertEqual(second.raw_tail, window.raw_tail)
            self.assertEqual(
                second.new_summarized_up_to_msg_id,
                window.new_summarized_up_to_msg_id,
            )

    @hypothesis_settings(max_examples=50, deadline=None)
    @given(
        summary_text=st.text(
            alphabet=st.characters(whitelist_categories=('L', 'N', 'P', 'Z')),
            min_size=1,
            max_size=200,
        ),
        user_turns=st.lists(
            st.text(
                alphabet=st.characters(whitelist_categories=('L', 'N', 'Z')),
                min_size=1,
                max_size=60,
            ),
            min_size=1,
            max_size=10,
        ),
    )
    def test_memory_dynamic_context_never_modifies_static_system_prefix(
        self,
        summary_text: str,
        user_turns: list[str],
    ) -> None:
        static_prefix = 'STATIC_SYSTEM_PREFIX_DOUBLE_BITE_V1'
        cleaned_summary = ' '.join(summary_text.split()).strip()
        history = [
            {'role': 'user' if idx % 2 == 0 else 'assistant', 'content': turn}
            for idx, turn in enumerate(user_turns)
            if turn.strip()
        ]
        if not history:
            history = [{'role': 'user', 'content': 'Привіт'}]
        dynamic_ctx = f'[КОНТЕКСТ ПОТОЧНОГО КЛІЄНТА]\n{cleaned_summary}\n[/КОНТЕКСТ]'

        normalized = GeminiSupportAgent._normalize_gemini_messages(
            static_prefix,
            history,
            dynamic_context=dynamic_ctx,
        )
        self.assertEqual(normalized[0]['role'], 'system')
        self.assertEqual(normalized[0]['content'], static_prefix)
        self.assertEqual(normalized[1]['role'], 'user')
        self.assertNotIn('[КОНТЕКСТ ПОТОЧНОГО КЛІЄНТА]', normalized[0]['content'])
        if cleaned_summary and cleaned_summary not in static_prefix:
            self.assertNotIn(cleaned_summary, normalized[0]['content'])

    @hypothesis_settings(max_examples=80, deadline=None)
    @given(
        dish_title=st.sampled_from([
            'Маргарита Неаполь',
            'Бургер Блек Ангус',
            'Рол Філадельфія',
            'Лимонад Юдзу',
            'Баскський Чізкейк',
        ]),
        real_cents=st.integers(min_value=5000, max_value=150000),
        delta_cents=st.integers(min_value=100, max_value=50000),
        higher=st.booleans(),
        template_idx=st.integers(min_value=0, max_value=3),
    )
    def test_verifier_catches_100_percent_of_distorted_dish_prices(
        self,
        dish_title: str,
        real_cents: int,
        delta_cents: int,
        higher: bool,
        template_idx: int,
    ) -> None:
        real_price = (Decimal(real_cents) / Decimal(100)).quantize(Decimal('0.01'))
        if higher or real_cents <= delta_cents:
            fake_cents = real_cents + delta_cents
        else:
            fake_cents = real_cents - delta_cents
        fake_price = (Decimal(fake_cents) / Decimal(100)).quantize(Decimal('0.01'))

        templates = (
            f'Раджу **{dish_title}** — {fake_price:.2f} грн.',
            f'{dish_title} коштує {fake_price:.2f} ₴.',
            f'Можете замовити {dish_title} ({fake_price:.2f} UAH).',
            f'Чудовий вибір: {fake_price:.2f} грн за {dish_title}.',
        )
        text = templates[template_idx]
        ledger = TurnFactLedger(
            fetched_dishes={1: real_price},
            fetched_titles={dish_title: real_price},
            active_promos=set(),
            cart_mutated=False,
            order_created_number=None,
            unavailable_titles=set(),
        )

        result = ResponseVerifier.verify(text, ledger, max_sentences=2)
        self.assertFalse(result.passed, f'Missed distorted price in: {text}')
        self.assertTrue(
            any(v.startswith('price_mismatch:') for v in result.violations),
            f'Expected price_mismatch violation, got: {result.violations}',
        )
        self.assertIn(f'{real_price:.2f}', result.sanitized_text)
        recheck = ResponseVerifier.verify(result.sanitized_text, ledger, max_sentences=2)
        self.assertTrue(recheck.passed, f'Sanitized text failed recheck: {recheck}')

    @hypothesis_settings(max_examples=70, deadline=None)
    @given(
        fake_pct=st.integers(min_value=1, max_value=95),
        active_pct=st.sampled_from([None, 10, 15]),
        phrase_idx=st.integers(min_value=0, max_value=3),
    )
    def test_verifier_catches_100_percent_of_nonexistent_discount_percentages(
        self,
        fake_pct: int,
        active_pct: int | None,
        phrase_idx: int,
    ) -> None:
        if active_pct is not None and fake_pct == active_pct:
            fake_pct = active_pct + 5

        active_promos = {f'Знижка {active_pct}% від 800 грн'} if active_pct is not None else set()
        ledger = TurnFactLedger(
            fetched_dishes={},
            fetched_titles={},
            active_promos=active_promos,
            cart_mutated=False,
            order_created_number=None,
            unavailable_titles=set(),
        )
        phrases = (
            f'Зараз діє знижка {fake_pct}% на ваше замовлення.',
            f'Отримайте -{fake_pct}% на все меню сьогодні.',
            f'Спеціальна пропозиція: {fake_pct}% off для вас.',
            f'Даруємо знижку {fake_pct}% прямо зараз.',
        )
        text = phrases[phrase_idx]

        result = ResponseVerifier.verify(text, ledger, max_sentences=2)
        self.assertFalse(result.passed, f'Missed fake discount in: {text}')
        self.assertTrue(
            any(v.startswith('invalid_discount:') for v in result.violations),
            f'Expected invalid_discount violation, got: {result.violations}',
        )
        recheck = ResponseVerifier.verify(result.sanitized_text, ledger, max_sentences=2)
        self.assertTrue(recheck.passed, f'Sanitized text failed recheck: {recheck}')

    @hypothesis_settings(max_examples=80, deadline=None)
    @given(
        extra_sentences=st.lists(
            st.sampled_from([
                'Доставка на вул. Хрещатик, 10, м. Київ триває 30 хв.',
                'У замовленні #DB-7K4M-9P2X вказано 2 шт. за 245.50 грн.',
                'Деталі доступні на https://doublebite.ua/orders/track/.',
                'Піца Маргарита D.O.P. коштує 245.50 грн. за 1 шт.',
                'Також радимо переглянути наші свіжі напої та десерти.',
                'Оплата можлива карткою онлайн або курʼєру готівкою.',
            ]),
            min_size=3,
            max_size=6,
        ),
    )
    def test_verifier_enforces_max_2_sentences_with_decimals_abbreviations_and_order_codes(
        self,
        extra_sentences: list[str],
    ) -> None:
        text = ' '.join(extra_sentences)
        ledger = TurnFactLedger(
            fetched_dishes={1: Decimal('245.50')},
            fetched_titles={'Піца Маргарита D.O.P.': Decimal('245.50')},
            active_promos=set(),
            cart_mutated=False,
            order_created_number=None,
            unavailable_titles=set(),
        )
        raw_count = count_sentences(text, known_titles=('Піца Маргарита D.O.P.',))
        self.assertGreaterEqual(raw_count, 3)

        result = ResponseVerifier.verify(text, ledger, max_sentences=2)
        self.assertFalse(result.passed)
        self.assertTrue(
            any(v.startswith('max_sentences_exceeded:') for v in result.violations),
            f'Expected max_sentences_exceeded violation, got: {result.violations}',
        )
        self.assertLessEqual(result.sentence_count, 2)
        self.assertLessEqual(
            count_sentences(result.sanitized_text, known_titles=('Піца Маргарита D.O.P.',)),
            2,
        )
        self.assertGreater(len(result.sanitized_text), 0)

    def test_sentence_splitter_handles_abbreviations_decimals_urls_and_bullets(self) -> None:
        single_sentence_samples = (
            'Піца Маргарита D.O.P. коштує 245.50 грн за 1 шт. з доставкою на вул. Володимирська, 42, м. Київ.',
            'Замовлення #DB-7K4M-9P2X №12 доступне за посиланням https://doublebite.ua/orders/tracking/DB-7K4M-9P2X/.',
            'Додав 2 шт. за 490.00 грн. до кошика!',
        )
        for sample in single_sentence_samples:
            self.assertEqual(
                count_sentences(sample, known_titles=('Піца Маргарита D.O.P.',)),
                1,
                f'False split in: {sample} -> {split_sentences(sample)}',
            )

        two_sentence = (
            'Вітаю! Я помічник Double Bite — допоможу обрати страви, '
            'врахувати алергени чи КБЖУ та оформити замовлення.'
        )
        self.assertEqual(count_sentences(two_sentence), 2)

        bullet_wall = (
            'Ось наші страви:\n'
            '- Піца Маргарита — 245.00 грн\n'
            '- Бургер Класик — 320.00 грн\n'
            '- Лимонад Юдзу — 120.00 грн\n'
            '- Чізкейк — 190.00 грн'
        )
        self.assertGreater(count_sentences(bullet_wall), 2)
        compact = compress_to_max_sentences(bullet_wall, 2)
        self.assertLessEqual(count_sentences(compact), 2)
        self.assertIn('245.00 грн', compact)

    def test_verifier_ac53_stoplist_unverified_actions_and_safe_negations(self) -> None:
        ledger = TurnFactLedger(
            fetched_dishes={1: Decimal('690.00'), 2: Decimal('245.00')},
            fetched_titles={
                'Сет Сакура Преміум': Decimal('690.00'),
                'Маргарита Неаполь': Decimal('245.00'),
            },
            active_promos={'Знижка 10% від 800 грн'},
            cart_mutated=False,
            order_created_number=None,
            unavailable_titles={'Сет Сакура', 'Трюфельна піца'},
            added_to_cart=False,
        )

        stoplist_rec = ResponseVerifier.verify(
            'Рекомендую спробувати Трюфельна піца сьогодні!',
            ledger,
            max_sentences=2,
        )
        self.assertFalse(stoplist_rec.passed)
        self.assertIn('stoplist_dish:Трюфельна піца', stoplist_rec.violations)
        self.assertIn('недоступна', stoplist_rec.sanitized_text)

        stoplist_honest = ResponseVerifier.verify(
            'На жаль, Трюфельна піца зараз у стоп-листі. Раджу Маргарита Неаполь — 245.00 грн.',
            ledger,
            max_sentences=2,
        )
        self.assertTrue(stoplist_honest.passed, stoplist_honest.violations)

        prefix_collision_safe = ResponseVerifier.verify(
            'Рекомендую Сет Сакура Преміум — 690.00 грн.',
            ledger,
            max_sentences=2,
        )
        self.assertTrue(prefix_collision_safe.passed, prefix_collision_safe.violations)

        fake_cart_add_uk = ResponseVerifier.verify(
            'Я додав Маргарита Неаполь до кошика!',
            ledger,
            max_sentences=2,
        )
        self.assertFalse(fake_cart_add_uk.passed)
        self.assertIn('unverified_cart_add', fake_cart_add_uk.violations)
        self.assertIn('кошик не змінено', fake_cart_add_uk.sanitized_text)

        fake_cart_add_en = ResponseVerifier.verify(
            'I added Маргарита Неаполь to your cart.',
            ledger,
            max_sentences=2,
        )
        self.assertFalse(fake_cart_add_en.passed)
        self.assertIn('unverified_cart_add', fake_cart_add_en.violations)

        fake_order = ResponseVerifier.verify(
            'Ваше замовлення успішно оформлено!',
            ledger,
            max_sentences=2,
        )
        self.assertFalse(fake_order.passed)
        self.assertIn('unverified_order_creation', fake_order.violations)

        remove_only_ledger = TurnFactLedger(
            fetched_dishes={2: Decimal('245.00')},
            fetched_titles={'Маргарита Неаполь': Decimal('245.00')},
            active_promos=set(),
            cart_mutated=True,
            order_created_number=None,
            unavailable_titles=set(),
            added_to_cart=False,
        )
        false_add_after_remove = ResponseVerifier.verify(
            'Додав Маргарита Неаполь до кошика.',
            remove_only_ledger,
            max_sentences=2,
        )
        self.assertFalse(false_add_after_remove.passed)
        self.assertIn('unverified_cart_add', false_add_after_remove.violations)

        polite_offer = ResponseVerifier.verify(
            'Маргарита Неаполь коштує 245.00 грн. Додати до кошика?',
            ledger,
            max_sentences=2,
        )
        self.assertTrue(polite_offer.passed, polite_offer.violations)

        valid_promo_and_denial = ResponseVerifier.verify(
            'У нас діє акція Знижка 10% від 800 грн. Промокод VIP50 не діє.',
            ledger,
            max_sentences=2,
        )
        self.assertTrue(valid_promo_and_denial.passed, valid_promo_and_denial.violations)

        fake_promo_code = ResponseVerifier.verify(
            'Використайте промокод SECRET50 для вигоди!',
            ledger,
            max_sentences=2,
        )
        self.assertFalse(fake_promo_code.passed)
        self.assertIn('invalid_promo_code:SECRET50', fake_promo_code.violations)

        quoted_promo_code = ResponseVerifier.verify(
            'Введіть промокод: «BONUS77» у кошику!',
            ledger,
            max_sentences=2,
        )
        self.assertFalse(quoted_promo_code.passed)
        self.assertIn('invalid_promo_code:BONUS77', quoted_promo_code.violations)

        backtick_promo_code = ResponseVerifier.verify(
            'Застосуйте промокод `SAVE30` прямо зараз.',
            ledger,
            max_sentences=2,
        )
        self.assertFalse(backtick_promo_code.passed)
        self.assertIn('invalid_promo_code:SAVE30', backtick_promo_code.violations)

        fixed_fake_discount = ResponseVerifier.verify(
            'Даруємо знижку 100 грн на ваше замовлення.',
            ledger,
            max_sentences=2,
        )
        self.assertFalse(fixed_fake_discount.passed)
        self.assertIn('invalid_discount:fixed:100.00', fixed_fake_discount.violations)

    def test_verifier_adversarial_edge_cases_clauses_inflections_bullets_and_thousands(self) -> None:
        ledger = TurnFactLedger(
            fetched_dishes={
                1: Decimal('245.00'),
                2: Decimal('285.00'),
                3: Decimal('320.00'),
                4: Decimal('1250.00'),
            },
            fetched_titles={
                'Маргарита Неаполь': Decimal('245.00'),
                'Пепероні Діавола': Decimal('285.00'),
                'Піца Маргарита D.O.P.': Decimal('245.00'),
                "Піца Буррата та В'ялені Томати": Decimal('320.00'),
                'Сет Імператорський': Decimal('1250.00'),
            },
            active_promos={
                'При замовленні на суму 800 грн даруємо лимонад',
                'Знижка 10% від 800 грн',
            },
            active_promo_percents={Decimal('10.00')},
            cart_mutated=False,
            added_to_cart=False,
            order_created_number=None,
            unavailable_titles={'Трюфельна піца', 'Тірамісу'},
        )

        cart_claim_with_question = ResponseVerifier.verify(
            'Я додав Маргарита Неаполь до кошика — бажаєте напій?',
            ledger,
            max_sentences=2,
        )
        self.assertFalse(cart_claim_with_question.passed)
        self.assertIn('unverified_cart_add', cart_claim_with_question.violations)

        order_claim_with_question = ResponseVerifier.verify(
            'Замовлення успішно оформлено, підказати час доставки?',
            ledger,
            max_sentences=2,
        )
        self.assertFalse(order_claim_with_question.passed)
        self.assertIn('unverified_order_creation', order_claim_with_question.violations)

        second_person_q = ResponseVerifier.verify(
            'Ви вже додали Маргарита Неаполь до кошика?',
            ledger,
            max_sentences=2,
        )
        self.assertTrue(second_person_q.passed, second_person_q.violations)

        for unverified_variant in (
            'Я положил Маргарита Неаполь в корзину.',
            'I placed Маргарита Неаполь in your basket.',
            'Маргарита Неаполь тепер у кошику!',
        ):
            res = ResponseVerifier.verify(unverified_variant, ledger, max_sentences=2)
            self.assertFalse(res.passed, unverified_variant)
            self.assertIn('unverified_cart_add', res.violations)

        bullet_only = ResponseVerifier.verify(
            'Ось доступні піци:\n'
            '- Маргарита Неаполь — 245.00 грн\n'
            '- Пепероні Діавола — 285.00 грн\n'
            '- Кватро Формаджі — 295.00 грн\n'
            '- Карбонара — 290.00 грн\n'
            '- Лимонад — 120.00 грн',
            ledger,
            max_sentences=2,
        )
        self.assertFalse(bullet_only.passed)
        self.assertNotIn('\n- ', bullet_only.sanitized_text)
        self.assertNotIn(': - ', bullet_only.sanitized_text)
        self.assertLessEqual(bullet_only.sentence_count, 2)
        self.assertIn('245.00 грн', bullet_only.sanitized_text)

        for mixed_discount in (
            'На жаль, цього десерту немає, але даруємо знижку 50% за промокодом FREE50!',
            'У нас немає суші сьогодні, але отримайте -30% на все меню.',
            'Знижки на доставку немає, але знижка 50% діє на все.',
            'Сьогодні діє -100 грн на будь-яке замовлення!',
            'Даруємо знижку 800 грн на ваше замовлення!',
        ):
            res = ResponseVerifier.verify(mixed_discount, ledger, max_sentences=2)
            self.assertFalse(res.passed, mixed_discount)
            self.assertTrue(
                any(
                    v.startswith(('invalid_discount:', 'invalid_promo_code:'))
                    for v in res.violations
                ),
                f'Expected discount violation for {mixed_discount}, got {res.violations}',
            )

        mixed_stoplist = ResponseVerifier.verify(
            'На жаль, Тірамісу закінчився, але раджу скуштувати Трюфельна піца!',
            ledger,
            max_sentences=2,
        )
        self.assertFalse(mixed_stoplist.passed)
        self.assertIn('stoplist_dish:Трюфельна піца', mixed_stoplist.violations)

        parenthetical_stoplist = ResponseVerifier.verify(
            'Трюфельна піца, на жаль, зараз у стоп-листі.',
            ledger,
            max_sentences=2,
        )
        self.assertTrue(parenthetical_stoplist.passed, parenthetical_stoplist.violations)

        inflected_price = ResponseVerifier.verify(
            'Раджу Піцу Маргариту D.O.P. за 99 грн.',
            ledger,
            max_sentences=2,
        )
        self.assertFalse(inflected_price.passed)
        self.assertIn('price_mismatch:Піца Маргарита D.O.P.:99.00!=245.00', inflected_price.violations)
        self.assertIn('245.00 грн', inflected_price.sanitized_text)

        curly_apostrophe = ResponseVerifier.verify(
            'Піца Буррата та В’ялені Томати — 100 грн.',
            ledger,
            max_sentences=2,
        )
        self.assertFalse(curly_apostrophe.passed)
        self.assertIn('320.00 грн', curly_apostrophe.sanitized_text)

        inflected_stoplist = ResponseVerifier.verify(
            'Рекомендую скуштувати Трюфельну піцу сьогодні!',
            ledger,
            max_sentences=2,
        )
        self.assertFalse(inflected_stoplist.passed)
        self.assertIn('stoplist_dish:Трюфельна піца', inflected_stoplist.violations)

        overlap_price = ResponseVerifier.verify(
            'Ціна Маргарита Неаполь 100 грн за Пепероні Діавола.',
            ledger,
            max_sentences=2,
        )
        self.assertFalse(overlap_price.passed)
        self.assertNotIn('.00.00', overlap_price.sanitized_text)
        self.assertIn('285.00 грн', overlap_price.sanitized_text)

        space_thousands_ok = ResponseVerifier.verify(
            'Сет Імператорський коштує 1 250 грн.',
            ledger,
            max_sentences=2,
        )
        self.assertTrue(space_thousands_ok.passed, space_thousands_ok.violations)

        space_thousands_bad = ResponseVerifier.verify(
            'Сет Імператорський коштує 1 999 грн.',
            ledger,
            max_sentences=2,
        )
        self.assertFalse(space_thousands_bad.passed)
        self.assertEqual(space_thousands_bad.sanitized_text, 'Сет Імператорський коштує 1250.00 грн.')

        discounted_price_fake = ResponseVerifier.verify(
            'Маргарита Неаполь зі знижкою 10% коштує 50 грн.',
            ledger,
            max_sentences=2,
        )
        self.assertFalse(discounted_price_fake.passed)
        self.assertTrue(any(v.startswith('price_mismatch:') for v in discounted_price_fake.violations))

        discounted_price_valid = ResponseVerifier.verify(
            'Маргарита Неаполь зі знижкою 10% коштує 220.50 грн.',
            ledger,
            max_sentences=2,
        )
        self.assertTrue(discounted_price_valid.passed, discounted_price_valid.violations)

        combined_cart_ok = ResponseVerifier.verify(
            'У кошику Маргарита Неаполь та Пепероні Діавола на 530.00 грн.',
            ledger,
            max_sentences=2,
        )
        self.assertTrue(combined_cart_ok.passed, combined_cart_ok.violations)

        combined_cart_bad = ResponseVerifier.verify(
            'У кошику Маргарита Неаполь та Пепероні Діавола на 999.00 грн.',
            ledger,
            max_sentences=2,
        )
        self.assertFalse(combined_cart_bad.passed)
        self.assertIn('530.00 грн', combined_cart_bad.sanitized_text)

        indiv_prices_in_cart_bad = ResponseVerifier.verify(
            'У кошику Маргарита Неаполь за 245.00 грн та Пепероні Діавола за 999.00 грн.',
            ledger,
            max_sentences=2,
        )
        self.assertFalse(indiv_prices_in_cart_bad.passed)
        self.assertIn('285.00 грн', indiv_prices_in_cart_bad.sanitized_text)

        self.assertEqual(
            count_sentences(
                'Сет Classic. Преміум коштує 500.00 грн.',
                known_titles=('Сет Classic. Преміум',),
            ),
            1,
        )

    def test_memory_preference_extraction_negations_dislikes_and_trim_all_summarized(self) -> None:
        for negated_input in (
            'У мене немає алергії на лактозу',
            'У меня нет аллергии на орехи и кунжут',
            'I have no allergy to peanuts',
            'Немає алергії, люблю піцу',
            'Страва не для вагітних',
            'Я не веган, але хочу салат',
        ):
            r_list, d_list = extract_preferences_from_text(negated_input)
            self.assertEqual((r_list, d_list), ([], []), negated_input)

        r_mixed, d_mixed = extract_preferences_from_text(
            'У мене алергія на горіхи. Немає алергії на лактозу.'
        )
        self.assertEqual(r_mixed, ['no_nuts'])
        self.assertEqual(d_mixed, [])

        r_dislike, d_dislike = extract_preferences_from_text('Я не їм цибулю та кінзу')
        self.assertEqual(r_dislike, [])
        self.assertIn('цибулю', d_dislike)
        self.assertIn('кінзу', d_dislike)

        r_without, d_without = extract_preferences_from_text('Мені без цибулі, будь ласка')
        self.assertEqual(r_without, [])
        self.assertEqual(d_without, ['цибулі'])

        r_delivery_note, d_delivery_note = extract_preferences_from_text(
            'Мені без дзвінка у домофон'
        )
        self.assertEqual((r_delivery_note, d_delivery_note), ([], []))

        trimmed_empty = trim_history_after_compression(
            [
                {'id': 1, 'role': 'user', 'content': 'a'},
                {'id': 2, 'role': 'assistant', 'content': 'b'},
            ],
            summarized_up_to_msg_id=2,
        )
        self.assertEqual(trimmed_empty, [])

    def test_verifier_price_clauses_dash_discounts_stoplist_and_bullet_sanitization(self) -> None:
        empty_ledger = TurnFactLedger(
            fetched_dishes={1: Decimal('245.00'), 2: Decimal('285.00')},
            fetched_titles={
                'Маргарита Неаполь': Decimal('245.00'),
                'Пепероні Діавола': Decimal('285.00'),
            },
            active_promos=set(),
            cart_mutated=False,
            added_to_cart=False,
            order_created_number=None,
            unavailable_titles={'Трюфельна піца', 'Тірамісу'},
            cart_totals=set(),
        )

        for distorted_case in (
            'Маргарита Неаполь — всього 99 грн!',
            'Маргарита Неаполь коштує від 99 грн.',
            'Маргарита Неаполь коштує до 99 грн.',
            'Маргарита Неаполь у кошику — 99 грн.',
            'Маргарита Неаполь зі знижкою — 50 грн.',
            'Маргарита Неаполь — зі знижкою 50 грн!',
            'Маргарита Неаполь: всього за 99 грн.',
        ):
            res = ResponseVerifier.verify(distorted_case, empty_ledger, max_sentences=2)
            self.assertFalse(res.passed, distorted_case)
            self.assertTrue(
                any(v.startswith('price_mismatch:Маргарита Неаполь:') for v in res.violations),
                f'Expected price_mismatch for {distorted_case}, got {res.violations}',
            )
            self.assertIn('245.00', res.sanitized_text)
            recheck = ResponseVerifier.verify(res.sanitized_text, empty_ledger, max_sentences=2)
            self.assertTrue(recheck.passed, f'Recheck failed for {distorted_case}: {recheck}')

        cart_ledger = TurnFactLedger(
            fetched_dishes={1: Decimal('245.00'), 2: Decimal('285.00')},
            fetched_titles={
                'Маргарита Неаполь': Decimal('245.00'),
                'Пепероні Діавола': Decimal('285.00'),
            },
            active_promos=set(),
            cart_mutated=False,
            added_to_cart=False,
            unavailable_titles=set(),
            cart_totals={Decimal('530.00')},
        )
        valid_cart_total = ResponseVerifier.verify(
            'Маргарита Неаполь у кошику — 530.00 грн.',
            cart_ledger,
            max_sentences=2,
        )
        self.assertTrue(valid_cart_total.passed, valid_cart_total.violations)

        wrong_cart_total = ResponseVerifier.verify(
            'Маргарита Неаполь у кошику — 99 грн.',
            cart_ledger,
            max_sentences=2,
        )
        self.assertFalse(wrong_cart_total.passed)
        self.assertTrue(
            any(v.startswith('price_mismatch:Маргарита Неаполь:') for v in wrong_cart_total.violations)
        )

        promo_ledger = TurnFactLedger(
            fetched_dishes={1: Decimal('245.00')},
            fetched_titles={'Маргарита Неаполь': Decimal('245.00')},
            active_promos={'Знижка 10% від 800 грн'},
            active_promo_percents={Decimal('10.00')},
            cart_mutated=False,
            added_to_cart=False,
            unavailable_titles=set(),
        )
        valid_discounted_dash = ResponseVerifier.verify(
            'Маргарита Неаполь зі знижкою — 220.50 грн.',
            promo_ledger,
            max_sentences=2,
        )
        self.assertTrue(valid_discounted_dash.passed, valid_discounted_dash.violations)

        valid_threshold_and_delivery = (
            (empty_ledger, 'Маргарита Неаполь — 245.00 грн, доставка 65 грн.'),
            (empty_ledger, 'Маргарита Неаполь (245.00 грн), безкоштовна доставка від 600 грн.'),
            (empty_ledger, 'Маргарита Неаполь (245.00 грн), мінімальне замовлення від 200 грн.'),
            (promo_ledger, 'Маргарита Неаполь (245.00 грн) — знижка 10% на замовлення від 800 грн.'),
            (empty_ledger, 'Маргарита Неаполь — 245.00 грн і Пепероні Діавола — 285.00 грн, разом 530.00 грн.'),
        )
        for target_ledger, valid_text in valid_threshold_and_delivery:
            res = ResponseVerifier.verify(valid_text, target_ledger, max_sentences=2)
            self.assertTrue(res.passed, f'Unexpected violation for {valid_text}: {res.violations}')

        bad_explicit_sum = ResponseVerifier.verify(
            'Маргарита Неаполь — 245.00 грн і Пепероні Діавола — 285.00 грн, разом 999.00 грн.',
            empty_ledger,
            max_sentences=2,
        )
        self.assertFalse(bad_explicit_sum.passed)
        self.assertIn('530.00 грн', bad_explicit_sum.sanitized_text)

        for dash_discount in (
            'Даруємо знижку — 50% на ваше замовлення!',
            'Знижка — 100 грн на все!',
            'Промокод — FREE50 діє сьогодні!',
            'Знижка - 50% на все!',
            'Знижки на доставку немає — знижка 50% діє на все.',
            'Даруємо знижку 50% — промокод VIP50 не діє.',
            'Без мінімального замовлення діє знижка 50%!',
        ):
            res = ResponseVerifier.verify(dash_discount, empty_ledger, max_sentences=2)
            self.assertFalse(res.passed, dash_discount)
            self.assertTrue(
                any(
                    v.startswith(('invalid_discount:', 'invalid_promo_code:'))
                    for v in res.violations
                ),
                f'Expected discount violation for {dash_discount}, got {res.violations}',
            )

        self.assertTrue(
            ResponseVerifier.verify('Промокод VIP50 — не діє.', empty_ledger, max_sentences=2).passed
        )
        self.assertTrue(
            ResponseVerifier.verify(
                'Трюфельна піца — зараз у стоп-листі.', empty_ledger, max_sentences=2
            ).passed
        )
        self.assertTrue(
            ResponseVerifier.verify(
                'Трюфельна піца - тимчасово недоступна.', empty_ledger, max_sentences=2
            ).passed
        )
        mixed_dash_stoplist = ResponseVerifier.verify(
            'Тірамісу немає в наявності — спробуйте Трюфельна піца!',
            empty_ledger,
            max_sentences=2,
        )
        self.assertFalse(mixed_dash_stoplist.passed)
        self.assertIn('stoplist_dish:Трюфельна піца', mixed_dash_stoplist.violations)

        all_bullets_stoplist = ResponseVerifier.verify(
            'Ось доступні піци:\n'
            '- Трюфельна піца — 410.00 грн\n'
            '- Тірамісу — 150.00 грн',
            empty_ledger,
            max_sentences=2,
        )
        self.assertFalse(all_bullets_stoplist.passed)
        self.assertIn('stoplist_dish:Трюфельна піца', all_bullets_stoplist.violations)
        self.assertIn('stoplist_dish:Тірамісу', all_bullets_stoplist.violations)
        self.assertFalse(all_bullets_stoplist.sanitized_text.endswith(':'))
        self.assertIn('недоступна', all_bullets_stoplist.sanitized_text)
        self.assertTrue(
            ResponseVerifier.verify(
                all_bullets_stoplist.sanitized_text, empty_ledger, max_sentences=2
            ).passed
        )

        one_bullet_left = ResponseVerifier.verify(
            'Ось наші піци:\n'
            '- Маргарита Неаполь — 245.00 грн\n'
            '- Трюфельна піца — 410.00 грн',
            empty_ledger,
            max_sentences=2,
        )
        self.assertFalse(one_bullet_left.passed)
        self.assertIn('stoplist_dish:Трюфельна піца', one_bullet_left.violations)
        self.assertNotIn('\n- ', one_bullet_left.sanitized_text)
        self.assertEqual(
            one_bullet_left.sanitized_text,
            'Ось наші піци: Маргарита Неаполь — 245.00 грн.',
        )
        self.assertEqual(one_bullet_left.sentence_count, 1)
        self.assertTrue(
            ResponseVerifier.verify(
                one_bullet_left.sanitized_text, empty_ledger, max_sentences=2
            ).passed
        )

        single_bullet_no_header = ResponseVerifier.verify(
            '- Маргарита Неаполь — 245.00 грн\n'
            '- Трюфельна піца — 410.00 грн',
            empty_ledger,
            max_sentences=2,
        )
        self.assertFalse(single_bullet_no_header.passed)
        self.assertEqual(
            single_bullet_no_header.sanitized_text,
            'Маргарита Неаполь — 245.00 грн.',
        )

        all_bullets_discount = ResponseVerifier.verify(
            'Наші акції:\n'
            '- Знижка 50% на все\n'
            '- Промокод FREE50',
            empty_ledger,
            max_sentences=2,
        )
        self.assertFalse(all_bullets_discount.passed)
        self.assertFalse(all_bullets_discount.sanitized_text.endswith(':'))
        self.assertIn('Актуальні ціни', all_bullets_discount.sanitized_text)


class ProactiveUpsellMemoryAndVerifierIntegrationTests(TestCase):
    def setUp(self) -> None:
        super().setUp()
        cache.clear()
        self.factory = RequestFactory()
        self.user_a = User.objects.create_user(
            email='slice5_a@example.com',
            password='password123',
            first_name='Олена',
            last_name='Коваленко',
            phone='+380501112233',
        )
        self.user_b = User.objects.create_user(
            email='slice5_b@example.com',
            password='password123',
            first_name='Максим',
            last_name='Бондар',
            phone='+380509998877',
        )

        self.cat_pizza = Category.objects.create(
            name='Піца', slug='pizza-s5', display_order=1, is_active=True
        )
        self.cat_drinks = Category.objects.create(
            name='Напої', slug='drinks-s5', display_order=2, is_active=True
        )
        self.cat_salads = Category.objects.create(
            name='Салати', slug='salads-s5', display_order=3, is_active=True
        )
        self.cat_desserts = Category.objects.create(
            name='Десерти', slug='desserts-s5', display_order=4, is_active=True
        )

        self.pizza_main = Dish.objects.create(
            category=self.cat_pizza,
            title='Маргарита Неаполь',
            slug='margherita-s5',
            ingredients='Тісто, томати, моцарела, базилік',
            price=Decimal('245.00'),
            weight_grams=430,
            calories=780,
            allergen_codes=[AllergenCode.GLUTEN, AllergenCode.LACTOSE],
            upsell_group=UpsellGroup.MAIN,
            is_available=True,
        )
        self.pizza_option = DishOption.objects.create(
            dish=self.pizza_main,
            name='Подвійна моцарела',
            price_delta=Decimal('45.00'),
        )
        self.pizza_second_main = Dish.objects.create(
            category=self.cat_pizza,
            title='Пепероні Діавола',
            slug='pepperoni-s5',
            ingredients='Тісто, пепероні, моцарела, чилі',
            price=Decimal('285.00'),
            weight_grams=450,
            calories=850,
            is_spicy=True,
            upsell_group=UpsellGroup.MAIN,
            is_available=True,
        )
        self.stoplist_dish = Dish.objects.create(
            category=self.cat_pizza,
            title='Трюфельна Секретна',
            slug='truffle-stopped-s5',
            price=Decimal('410.00'),
            weight_grams=440,
            calories=800,
            upsell_group=UpsellGroup.MAIN,
            is_available=False,
        )
        self.drink_safe = Dish.objects.create(
            category=self.cat_drinks,
            title='Лимонад Юдзу',
            slug='lemonade-yuzu-s5',
            ingredients='Юдзу, вода, лимон',
            price=Decimal('120.00'),
            weight_grams=400,
            calories=90,
            allergen_codes=[],
            is_vegetarian=True,
            is_vegan=True,
            safe_for_pregnancy=True,
            upsell_group=UpsellGroup.DRINK,
            is_available=True,
        )
        self.drink_sesame = Dish.objects.create(
            category=self.cat_drinks,
            title='Кунжутний Латте',
            slug='sesame-latte-s5',
            ingredients='Кава, тахіні, молоко',
            price=Decimal('95.00'),
            weight_grams=300,
            calories=180,
            allergens='кунжут, лактоза',
            allergen_codes=[AllergenCode.SESAME, AllergenCode.LACTOSE],
            upsell_group=UpsellGroup.DRINK,
            is_available=True,
        )
        self.salad_sesame = Dish.objects.create(
            category=self.cat_salads,
            title='Салат Чука з Кунжутом',
            slug='chuka-sesame-s5',
            ingredients='Водорості чука, горіховий соус, кунжут',
            price=Decimal('160.00'),
            weight_grams=220,
            calories=210,
            allergens='кунжут, горіхи',
            allergen_codes=[AllergenCode.SESAME, AllergenCode.NUTS],
            upsell_group=UpsellGroup.SALAD_STARTER,
            is_available=True,
        )
        self.dessert_safe = Dish.objects.create(
            category=self.cat_desserts,
            title='Сорбет Манго',
            slug='mango-sorbet-s5',
            ingredients='Манго, лайм, тростинний цукор',
            price=Decimal('145.00'),
            weight_grams=150,
            calories=160,
            allergen_codes=[],
            is_vegetarian=True,
            is_vegan=True,
            safe_for_pregnancy=True,
            upsell_group=UpsellGroup.DESSERT,
            is_available=True,
        )
        self.dessert_stopped = Dish.objects.create(
            category=self.cat_desserts,
            title='Стоп-лист Тірамісу',
            slug='tiramisu-stopped-s5',
            ingredients='Маскарпоне, кава',
            price=Decimal('110.00'),
            weight_grams=170,
            calories=390,
            upsell_group=UpsellGroup.DESSERT,
            is_available=False,
        )
        self.active_promo = Promotion.objects.create(
            title='Знижка 10% від 800 грн',
            slug='promo-10-s5',
            description='Знижка 10% на замовлення від 800 грн.',
            promo_type=PromoType.PERCENT,
            discount_value=Decimal('10.00'),
            min_order_amount=Decimal('800.00'),
            is_active=True,
        )
        invalidate_static_ai_prefix()

    def _make_request(
        self,
        *,
        user: object | None = None,
        guest_token: str = '',
    ):
        req = self.factory.post('/support/chat/stream/')
        store = SessionStore()
        store.create()
        if guest_token:
            store[GUEST_TOKEN_SESSION_KEY] = guest_token
            store.save()
        req.session = store
        req.user = user if user is not None else AnonymousUser()
        return req

    def test_ac51_proactive_upsell_rules_dietary_filtering_once_per_cycle_and_resets(self) -> None:
        CustomerMemory.objects.create(
            user=self.user_a,
            dietary_restrictions=['no_sesame'],
        )
        session = ChatSession.objects.create(user=self.user_a)
        req = self._make_request(user=self.user_a)

        res_drink_only = execute_agent_tool(
            'add_to_cart',
            {'dish_id': self.drink_safe.id, 'quantity': 1},
            request=req,
            session=session,
        )
        self.assertTrue(res_drink_only['success'])
        self.assertEqual(res_drink_only['upsell_candidates'], [])
        session.refresh_from_db()
        self.assertFalse(session.upsell_offered_in_order_cycle)

        res_main = execute_agent_tool(
            'add_to_cart',
            {'dish_id': self.pizza_main.id, 'quantity': 1},
            request=req,
            session=session,
        )
        self.assertTrue(res_main['success'])
        upsells = res_main['upsell_candidates']
        self.assertGreaterEqual(len(upsells), 1)
        self.assertLessEqual(len(upsells), 2)
        upsell_titles = [u['title'] for u in upsells]
        self.assertNotIn(self.drink_safe.title, upsell_titles)
        self.assertNotIn(self.drink_sesame.title, upsell_titles)
        self.assertNotIn(self.salad_sesame.title, upsell_titles)
        self.assertNotIn(self.dessert_stopped.title, upsell_titles)
        self.assertIn(self.dessert_safe.title, upsell_titles)
        for item in upsells:
            self.assertIn('dish_id', item)
            self.assertIn('title', item)
            self.assertIn('price', item)
            self.assertIn(
                item['upsell_group'],
                (UpsellGroup.DRINK, UpsellGroup.SALAD_STARTER, UpsellGroup.DESSERT),
            )

        session.refresh_from_db()
        self.assertTrue(session.upsell_offered_in_order_cycle)

        res_second_main = execute_agent_tool(
            'add_to_cart',
            {'dish_id': self.pizza_second_main.id, 'quantity': 1},
            request=req,
            session=session,
        )
        self.assertTrue(res_second_main['success'])
        self.assertEqual(res_second_main['upsell_candidates'], [])

        execute_agent_tool('remove_from_cart', {'dish_id': self.drink_safe.id}, request=req, session=session)
        execute_agent_tool('remove_from_cart', {'dish_id': self.pizza_main.id}, request=req, session=session)
        session.refresh_from_db()
        self.assertTrue(session.upsell_offered_in_order_cycle)

        execute_agent_tool('remove_from_cart', {'dish_id': self.pizza_second_main.id}, request=req, session=session)
        session.refresh_from_db()
        self.assertFalse(session.upsell_offered_in_order_cycle)

        res_new_cycle = execute_agent_tool(
            'add_to_cart',
            {'dish_id': self.pizza_main.id, 'quantity': 1},
            request=req,
            session=session,
        )
        self.assertTrue(res_new_cycle['success'])
        self.assertEqual(len(res_new_cycle['upsell_candidates']), 2)
        new_titles = [u['title'] for u in res_new_cycle['upsell_candidates']]
        self.assertIn(self.drink_safe.title, new_titles)
        self.assertIn(self.dessert_safe.title, new_titles)
        session.refresh_from_db()
        self.assertTrue(session.upsell_offered_in_order_cycle)

        CartService.clear_cart(req)
        session.refresh_from_db()
        self.assertFalse(session.upsell_offered_in_order_cycle)

        execute_agent_tool(
            'add_to_cart',
            {'dish_id': self.pizza_main.id, 'quantity': 1},
            request=req,
            session=session,
        )
        session.refresh_from_db()
        self.assertTrue(session.upsell_offered_in_order_cycle)

        with self.captureOnCommitCallbacks(execute=True):
            OrderService.create_order_from_cart(
                request=req,
                customer_name='Олена Коваленко',
                customer_phone='+380501112233',
                delivery_address='вул. Хрещатик, 15, Київ',
                payment_method=PaymentMethod.CASH,
                customer_email='olena@example.com',
            )
        session.refresh_from_db()
        self.assertFalse(session.upsell_offered_in_order_cycle)

    @override_settings(GEMINI_API_KEY='test-key', AI_MEMORY_SUMMARY_TRIGGER_MSGS=16)
    @patch('support.memory.GeminiClient')
    async def test_ac52_session_compression_at_16_messages_and_idempotency(
        self,
        mock_memory_gemini_cls: MagicMock,
    ) -> None:
        mock_client = AsyncMock()
        mock_client.chat.stream_async.return_value = _FakeAsyncStream([
            _FakeChunk('Клієнт замовляє піцу Маргарита, алергія на кунжут, адреса вул. Хрещатик 15.')
        ])
        mock_memory_gemini_cls.return_value.__aenter__.return_value = mock_client

        def _seed_session_messages():
            session = ChatSession.objects.create(user=self.user_a)
            created_ids: list[int] = []
            for idx in range(16):
                msg = ChatMessage.objects.create(
                    session=session,
                    role=MessageRole.USER if idx % 2 == 0 else MessageRole.ASSISTANT,
                    source=MessageSource.WEB if idx % 2 == 0 else MessageSource.AI,
                    content=f'Репліка діалогу номер {idx + 1}',
                )
                created_ids.append(msg.id)
            return session, created_ids

        session, created_ids = await sync_to_async(_seed_session_messages, thread_sensitive=True)()

        outcome_1 = await compress_session_history_async(session, api_key='test-key')
        self.assertTrue(outcome_1.compressed)
        self.assertEqual(outcome_1.summarized_count, 8)
        self.assertEqual(outcome_1.raw_tail_count, RAW_RECENT_MESSAGES_COUNT)
        self.assertEqual(outcome_1.summarized_up_to_msg_id, created_ids[7])
        self.assertLessEqual(len(outcome_1.summary), MAX_COMPRESSED_SUMMARY_CHARS)
        self.assertIn('Маргарита', outcome_1.summary)
        self.assertEqual(mock_client.chat.stream_async.call_count, 1)

        history = await sync_to_async(_get_history, thread_sensitive=True)(session.session_uuid)
        self.assertEqual(len(history), RAW_RECENT_MESSAGES_COUNT)
        self.assertEqual([h['id'] for h in history], created_ids[8:])

        outcome_2 = await compress_session_history_async(session, api_key='test-key')
        self.assertFalse(outcome_2.compressed)
        self.assertEqual(outcome_2.summary, outcome_1.summary)
        self.assertEqual(outcome_2.summarized_up_to_msg_id, outcome_1.summarized_up_to_msg_id)
        self.assertEqual(mock_client.chat.stream_async.call_count, 1)

    def test_ac52_customer_memory_persists_across_sessions_and_enforces_strict_isolation(self) -> None:
        req_a = self._make_request(user=self.user_a)
        CartService.add_dish(req_a, self.pizza_main.id, quantity=2)
        with self.captureOnCommitCallbacks(execute=True):
            order_a = OrderService.create_order_from_cart(
                request=req_a,
                customer_name='Олена Коваленко',
                customer_phone='+380501112233',
                delivery_address='вул. Хрещатик, 15, Київ',
                payment_method=PaymentMethod.CASH,
                customer_email='olena@example.com',
            )

        restrictions, disliked = extract_preferences_from_text(
            'У мене алергія на кунжут та арахіс, не люблю кінзу.'
        )
        self.assertIn('no_sesame', restrictions)
        self.assertIn('no_peanuts', restrictions)
        self.assertIn('кінзу', disliked)

        mem_a = update_customer_memory(
            user=self.user_a,
            dietary_restrictions=restrictions,
            disliked_ingredients=disliked,
        )
        self.assertIsNotNone(mem_a)
        CustomerMemory.objects.filter(pk=mem_a.pk).update(
            updated_at=timezone.now() - timedelta(days=35),
        )
        mem_a.refresh_from_db()
        self.assertEqual(mem_a.preferred_name, 'Олена Коваленко')
        self.assertEqual(mem_a.preferred_phone, '+380501112233')
        self.assertEqual(mem_a.preferred_email, 'olena@example.com')
        self.assertEqual(mem_a.preferred_address, 'вул. Хрещатик, 15, Київ')
        self.assertEqual(mem_a.favorite_dish_ids, [self.pizza_main.id])
        self.assertEqual(mem_a.last_order_snapshot['order_number'], order_a.order_number)
        self.assertLessEqual(len(mem_a.rolling_profile_summary), MAX_ROLLING_PROFILE_SUMMARY_CHARS)

        new_session_a = ChatSession.objects.create(user=self.user_a)
        dynamic_ctx_a = GeminiSupportAgent._build_dynamic_context(req_a, new_session_a)
        self.assertIn('no_sesame', dynamic_ctx_a)
        self.assertIn('no_peanuts', dynamic_ctx_a)
        self.assertIn(order_a.order_number, dynamic_ctx_a)
        self.assertIn('Олена Коваленко', dynamic_ctx_a)

        req_b = self._make_request(user=self.user_b)
        session_b = ChatSession.objects.create(user=self.user_b)
        dynamic_ctx_b = GeminiSupportAgent._build_dynamic_context(req_b, session_b)
        self.assertNotIn('no_sesame', dynamic_ctx_b)
        self.assertNotIn(order_a.order_number, dynamic_ctx_b)
        self.assertNotIn('Олена Коваленко', dynamic_ctx_b)
        self.assertIsNone(get_customer_memory(user=self.user_b))

        guest_mem_1 = update_customer_memory(
            guest_token='guest-token-alpha',
            dietary_restrictions=['vegan'],
            preferred_address='вул. Саксаганського, 7',
        )
        self.assertIsNotNone(guest_mem_1)
        guest_mem_2 = update_customer_memory(
            guest_token='guest-token-beta',
            dietary_restrictions=['no_nuts'],
            preferred_address='вул. Антоновича, 20',
        )
        self.assertIsNotNone(guest_mem_2)
        self.assertNotEqual(guest_mem_1.pk, guest_mem_2.pk)

        req_g1 = self._make_request(guest_token='guest-token-alpha')
        sess_g1 = ChatSession.objects.create(guest_token='guest-token-alpha')
        req_g2 = self._make_request(guest_token='guest-token-beta')
        sess_g2 = ChatSession.objects.create(guest_token='guest-token-beta')

        ctx_g1 = GeminiSupportAgent._build_dynamic_context(req_g1, sess_g1)
        ctx_g2 = GeminiSupportAgent._build_dynamic_context(req_g2, sess_g2)
        self.assertIn('vegan', ctx_g1)
        self.assertIn('Саксаганського', ctx_g1)
        self.assertNotIn('no_nuts', ctx_g1)
        self.assertNotIn('Антоновича', ctx_g1)
        self.assertIn('no_nuts', ctx_g2)
        self.assertNotIn('vegan', ctx_g2)
        self.assertNotIn('Олена Коваленко', ctx_g2)

        merged = merge_guest_memory_to_user(self.user_b, 'guest-token-beta')
        self.assertIsNotNone(merged)
        self.assertIn('no_nuts', merged.dietary_restrictions)
        self.assertFalse(
            CustomerMemory.objects.filter(
                user__isnull=True, guest_token='guest-token-beta'
            ).exists()
        )

        new_session_a.compressed_summary = (
            'Клієнт просив доставку без дзвінка у домофон.'
        )
        new_session_a.save(update_fields=['compressed_summary', 'updated_at'])
        with self.captureOnCommitCallbacks(execute=True):
            ChatSessionService.reset_active_session(req_a)
        mem_a_after_reset = CustomerMemory.objects.get(user=self.user_a)
        self.assertIn('без дзвінка', mem_a_after_reset.rolling_profile_summary)
        self.assertLessEqual(
            len(mem_a_after_reset.rolling_profile_summary),
            MAX_ROLLING_PROFILE_SUMMARY_CHARS,
        )

        summary_before = mem_a_after_reset.rolling_profile_summary
        update_customer_memory_from_session(new_session_a)
        mem_a_after_reset.refresh_from_db()
        self.assertEqual(mem_a_after_reset.rolling_profile_summary, summary_before)

        update_customer_memory_from_order(order_a)
        mem_a_after_reset.refresh_from_db()
        self.assertEqual(
            mem_a_after_reset.rolling_profile_summary.count(order_a.order_number),
            1,
        )

        self.assertIn('Маргарита', format_customer_memory_context(mem_a_after_reset))
        det_summary = build_deterministic_summary(
            'Попередній факт',
            [{'role': 'user', 'content': 'Додай Маргариту'}],
        )
        self.assertLessEqual(len(det_summary), MAX_COMPRESSED_SUMMARY_CHARS)

    @override_settings(GEMINI_API_KEY='test-key', AI_MEMORY_SUMMARY_TRIGGER_MSGS=16)
    @patch('support.agent.client.GeminiClient')
    async def test_ac52_error_path_gemini_failure_during_summarization_preserves_main_response(
        self,
        mock_gemini_cls: MagicMock,
    ) -> None:
        mock_client = AsyncMock()
        mock_gemini_cls.return_value.__aenter__.return_value = mock_client

        call_count = 0

        async def _stream_side_effect(**kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise GeminiAPIError(503, 'Service temporarily unavailable')
            return _FakeAsyncStream([
                _FakeChunk('Маргарита Неаполь коштує 245.00 грн. Додати до кошика?')
            ])

        mock_client.chat.stream_async.side_effect = _stream_side_effect

        def _setup():
            session = ChatSession.objects.create(user=self.user_a)
            for idx in range(16):
                ChatMessage.objects.create(
                    session=session,
                    role=MessageRole.USER if idx % 2 == 0 else MessageRole.ASSISTANT,
                    source=MessageSource.WEB if idx % 2 == 0 else MessageSource.AI,
                    content=f'Історія {idx + 1}',
                )
            req = self._make_request(user=self.user_a)
            history = _get_history(session.session_uuid)
            return session, req, history

        session, req, history = await sync_to_async(_setup, thread_sensitive=True)()

        agent = GeminiSupportAgent(api_key='test-key')
        events = [
            ev
            async for ev in agent.stream_chat_response(
                history,
                request=req,
                session=session,
            )
        ]

        tokens = ''.join(ev['token'] for ev in events if 'token' in ev)
        self.assertIn('Маргарита Неаполь коштує 245.00 грн.', tokens)
        self.assertFalse(any('error' in ev for ev in events))
        self.assertEqual(call_count, 2)

        def _check_session():
            session.refresh_from_db()
            self.assertEqual(session.compressed_summary, '')
            self.assertEqual(session.summarized_up_to_msg_id, 0)

        await sync_to_async(_check_session, thread_sensitive=True)()

    @override_settings(GEMINI_API_KEY='test-key', AI_MAX_RESPONSE_SENTENCES=2)
    @patch('support.agent.client.GeminiClient')
    async def test_ac53_ac54_agent_verifier_intercepts_hallucinations_correction_and_audit(
        self,
        mock_gemini_cls: MagicMock,
    ) -> None:
        mock_client = AsyncMock()
        mock_gemini_cls.return_value.__aenter__.return_value = mock_client

        hallucinated_stream = _FakeAsyncStream([
            _FakeChunk(
                'Я додав Маргарита Неаполь за 999.00 грн до кошика! '
                'Також дарую знижку 50% за промокодом FREE50. '
                'Спробуйте ще Трюфельна Секретна. '
                'Дякую що звернулися до нас сьогодні!',
                usage=SimpleNamespace(
                    prompt_tokens=300,
                    completion_tokens=45,
                    total_tokens=345,
                    prompt_tokens_details=SimpleNamespace(cached_tokens=200),
                ),
            )
        ])
        mock_client.chat.stream_async.side_effect = [
            hallucinated_stream,
            RuntimeError('Correction stream failed'),
        ]

        def _setup():
            session = ChatSession.objects.create(user=self.user_a)
            req = self._make_request(user=self.user_a)
            return session, req

        session, req = await sync_to_async(_setup, thread_sensitive=True)()
        agent = GeminiSupportAgent(api_key='test-key')
        events = [
            ev
            async for ev in agent.stream_chat_response(
                [{'role': 'user', 'content': 'Скільки коштує Маргарита?'}],
                request=req,
                session=session,
            )
        ]

        reply = ''.join(ev['token'] for ev in events if 'token' in ev)
        self.assertNotIn('999', reply)
        self.assertNotIn('50%', reply)
        self.assertNotIn('FREE50', reply)
        self.assertNotIn('Трюфельна Секретна', reply)
        self.assertLessEqual(count_sentences(reply), 2)

        def _verify_audit():
            log = AITurnAuditLog.objects.filter(session=session).first()
            self.assertIsNotNone(log)
            self.assertFalse(log.verifier_passed)
            self.assertEqual(log.cached_tokens, 200)
            joined_corr = ' '.join(log.verifier_corrections)
            self.assertIn('price_mismatch:Маргарита Неаполь', joined_corr)
            self.assertIn('unverified_cart_add', joined_corr)
            self.assertIn('invalid_discount:', joined_corr)
            self.assertIn('stoplist_dish:Трюфельна Секретна', joined_corr)
            self.assertIn('max_sentences_exceeded:', joined_corr)

        await sync_to_async(_verify_audit, thread_sensitive=True)()

        mock_client.chat.stream_async.side_effect = [
            _FakeAsyncStream([
                _FakeChunk('Маргарита Неаполь коштує 999 грн.')
            ]),
            _FakeAsyncStream([
                _FakeChunk('Маргарита Неаполь коштує 245.00 грн. Додати до кошика?')
            ]),
        ]
        events_2 = [
            ev
            async for ev in agent.stream_chat_response(
                [{'role': 'user', 'content': 'Яка ціна Маргарити?'}],
                request=req,
                session=session,
            )
        ]
        reply_2 = ''.join(ev['token'] for ev in events_2 if 'token' in ev)
        self.assertEqual(reply_2, 'Маргарита Неаполь коштує 245.00 грн. Додати до кошика?')

    def test_ac54_config_prompt_welcome_and_db_ledger_contracts(self) -> None:
        self.assertEqual(settings.AI_MAX_RESPONSE_SENTENCES, 2)

        env_example_path = Path(settings.BASE_DIR).parent / '.env.example'
        env_example_text = env_example_path.read_text(encoding='utf-8')
        self.assertIn('AI_MAX_RESPONSE_SENTENCES=2', env_example_text)

        self.assertIn('МАКСИМУМ 2', SYSTEM_PROMPT)
        self.assertIn('upsell_candidates', SYSTEM_PROMPT)
        self.assertNotIn('gemini', SYSTEM_PROMPT.lower())
        self.assertNotIn('mistral', SYSTEM_PROMPT.lower())

        req = self.factory.get('/menu/')
        req.user = AnonymousUser()
        rendered_widget = render_to_string(
            'support/chat_widget.html',
            {'cart_items_count': 0, 'csp_nonce': 'slice5-nonce'},
            request=req,
        )
        welcome_match = re.search(r"const defaultWelcome = '([^']+)';", rendered_widget)
        self.assertIsNotNone(welcome_match)
        welcome_text = welcome_match.group(1)
        self.assertLessEqual(count_sentences(welcome_text), 2)
        self.assertNotIn('gemini', welcome_text.lower())
        self.assertNotIn('mistral', welcome_text.lower())

        ledger = build_turn_fact_ledger_from_db()
        self.assertEqual(ledger.fetched_dishes[self.pizza_main.id], Decimal('245.00'))
        self.assertEqual(ledger.fetched_titles[self.pizza_main.title], Decimal('245.00'))
        self.assertIn(Decimal('290.00'), ledger.option_price_totals[self.pizza_main.title.casefold()])
        self.assertIn(self.stoplist_dish.title, ledger.unavailable_titles)
        self.assertIn(self.active_promo.title, ledger.active_promos)
        self.assertIn(Decimal('10.00'), ledger.active_promo_percents)

        option_price_reply = ResponseVerifier.verify(
            'Маргарита Неаполь з подвійною моцарелою — 290.00 грн.',
            ledger,
            max_sentences=2,
        )
        self.assertTrue(option_price_reply.passed, option_price_reply.violations)

        static_prefix = get_static_ai_prefix()
        self.assertIn('МАКСИМУМ 2', static_prefix)

    def test_ac51_guest_upsell_pregnancy_filter_and_update_quantity_zero_resets_cycle(self) -> None:
        raw_salad = Dish.objects.create(
            category=self.cat_salads,
            title='Тартар з Лосося',
            slug='salmon-tartare-s5',
            ingredients='Сирий лосось, авокадо',
            price=Decimal('190.00'),
            weight_grams=180,
            calories=260,
            contains_raw_fish=True,
            safe_for_pregnancy=False,
            upsell_group=UpsellGroup.SALAD_STARTER,
            is_available=True,
        )
        guest_token = 'guest-preg-upsell-1'
        CustomerMemory.objects.create(
            guest_token=guest_token,
            dietary_restrictions=['pregnancy_safe'],
        )
        session = ChatSession.objects.create(guest_token=guest_token)
        req = self._make_request(guest_token=guest_token)

        add_res = execute_agent_tool(
            'add_to_cart',
            {'dish_id': self.pizza_main.id, 'quantity': 1},
            request=req,
            session=session,
        )
        self.assertTrue(add_res['success'])
        upsell_titles = [u['title'] for u in add_res['upsell_candidates']]
        self.assertNotIn(raw_salad.title, upsell_titles)
        self.assertGreaterEqual(len(upsell_titles), 1)
        session.refresh_from_db()
        self.assertTrue(session.upsell_offered_in_order_cycle)

        zero_res = execute_agent_tool(
            'update_cart_quantity',
            {'dish_id': self.pizza_main.id, 'quantity': 0},
            request=req,
            session=session,
        )
        self.assertTrue(zero_res['success'])
        self.assertEqual(zero_res['cart_items_count'], 0)
        session.refresh_from_db()
        self.assertFalse(session.upsell_offered_in_order_cycle)

    @override_settings(GEMINI_API_KEY='test-key', AI_MEMORY_SUMMARY_TRIGGER_MSGS=16)
    @patch('support.agent.client.GeminiClient')
    async def test_ac51_ac52_e2e_turn_auto_extracts_allergy_compresses_history_and_verifies_upsell(
        self,
        mock_gemini_cls: MagicMock,
    ) -> None:
        mock_client = AsyncMock()
        mock_gemini_cls.return_value.__aenter__.return_value = mock_client

        captured_payloads: list[list[dict]] = []
        call_idx = 0

        async def _stream_router(**kwargs):
            nonlocal call_idx
            call_idx += 1
            captured_payloads.append([dict(m) for m in kwargs['messages']])
            if call_idx == 1:
                return _FakeAsyncStream([
                    _FakeChunk('Клієнт цікавився піцою Маргарита та напоями.')
                ])
            if call_idx == 2:
                tc = SimpleNamespace(
                    index=0,
                    id='call_add_1',
                    function=SimpleNamespace(
                        name='add_to_cart',
                        arguments=f'{{"dish_id": {self.pizza_main.id}, "quantity": 1}}',
                    ),
                    extra_content=None,
                )
                return _FakeAsyncStream([_FakeChunk(tool_calls=[tc])])
            return _FakeAsyncStream([
                _FakeChunk(
                    'Додав Маргарита Неаполь (245.00 грн) до кошика. '
                    'Бажаєте додати Лимонад Юдзу за 120.00 грн?'
                )
            ])

        mock_client.chat.stream_async.side_effect = _stream_router

        def _setup():
            session = ChatSession.objects.create(user=self.user_a)
            for idx in range(15):
                ChatMessage.objects.create(
                    session=session,
                    role=MessageRole.USER if idx % 2 == 0 else MessageRole.ASSISTANT,
                    source=MessageSource.WEB if idx % 2 == 0 else MessageSource.AI,
                    content=f'Повідомлення {idx + 1}',
                )
            ChatMessage.objects.create(
                session=session,
                role=MessageRole.USER,
                source=MessageSource.WEB,
                content='У мене алергія на кунжут, додай Маргарита Неаполь до кошика',
            )
            req = self._make_request(user=self.user_a)
            history = _get_history(session.session_uuid)
            return session, req, history

        session, req, history = await sync_to_async(_setup, thread_sensitive=True)()
        agent = GeminiSupportAgent(api_key='test-key')
        events = [
            ev
            async for ev in agent.stream_chat_response(
                history,
                request=req,
                session=session,
            )
        ]

        reply = ''.join(ev['token'] for ev in events if 'token' in ev)
        self.assertIn('Маргарита Неаполь (245.00 грн)', reply)
        self.assertIn('Лимонад Юдзу', reply)
        self.assertTrue(any(ev.get('cart_mutation') for ev in events))
        self.assertEqual(call_idx, 3)

        main_chat_messages = captured_payloads[1]
        self.assertEqual(main_chat_messages[0]['role'], 'system')
        self.assertEqual(main_chat_messages[0]['content'], await sync_to_async(get_static_ai_prefix)())
        self.assertNotIn('Клієнт цікавився піцою', main_chat_messages[0]['content'])
        self.assertIn('Клієнт цікавився піцою', main_chat_messages[-1]['content'])
        self.assertIn('no_sesame', main_chat_messages[-1]['content'])
        non_system_count = sum(1 for m in main_chat_messages[1:] if m['role'] in ('user', 'assistant'))
        self.assertLessEqual(non_system_count, RAW_RECENT_MESSAGES_COUNT)

        def _verify_db_state():
            session.refresh_from_db()
            self.assertIn('Клієнт цікавився піцою', session.compressed_summary)
            self.assertTrue(session.upsell_offered_in_order_cycle)
            mem = CustomerMemory.objects.get(user=self.user_a)
            self.assertIn('no_sesame', mem.dietary_restrictions)
            audit = AITurnAuditLog.objects.filter(session=session).first()
            self.assertIsNotNone(audit)
            self.assertTrue(audit.verifier_passed)
            self.assertEqual(audit.verifier_corrections, [])
            self.assertEqual(audit.tools_invoked[0]['name'], 'add_to_cart')

        await sync_to_async(_verify_db_state, thread_sensitive=True)()

    def test_ac51_stale_session_and_website_cart_removals_reset_upsell_and_filter_title_allergen(self) -> None:
        nut_title_dessert = Dish.objects.create(
            category=self.cat_desserts,
            title='Фісташковий Еклер',
            slug='pistachio-eclair-s5',
            ingredients='',
            allergens='',
            allergen_codes=[],
            price=Decimal('90.00'),
            weight_grams=110,
            calories=320,
            upsell_group=UpsellGroup.DESSERT,
            is_available=True,
        )
        CustomerMemory.objects.create(
            user=self.user_a,
            dietary_restrictions=['no_nuts'],
        )
        session = ChatSession.objects.create(user=self.user_a)
        req = self._make_request(user=self.user_a)

        first = execute_agent_tool(
            'add_to_cart',
            {'dish_id': self.pizza_main.id, 'quantity': 1},
            request=req,
            session=session,
        )
        self.assertTrue(first['success'])
        self.assertNotIn(
            nut_title_dessert.title,
            [u['title'] for u in first['upsell_candidates']],
        )
        self.assertTrue(session.upsell_offered_in_order_cycle)

        cart = CartService.get_cart(req)
        cart_item = cart.items.first()
        self.assertIsNotNone(cart_item)
        CartService.remove_item(req, cart_item.id)

        second = execute_agent_tool(
            'add_to_cart',
            {'dish_id': self.pizza_main.id, 'quantity': 1},
            request=req,
            session=session,
        )
        self.assertTrue(second['success'])
        self.assertGreaterEqual(len(second['upsell_candidates']), 1)

        cart_2 = CartService.get_cart(req)
        cart_item_2 = cart_2.items.first()
        self.assertIsNotNone(cart_item_2)
        CartService.update_item_quantity(req, cart_item_2.id, 0)

        third = execute_agent_tool(
            'add_to_cart',
            {'dish_id': self.pizza_main.id, 'quantity': 1},
            request=req,
            session=session,
        )
        self.assertTrue(third['success'])
        self.assertGreaterEqual(len(third['upsell_candidates']), 1)

    def test_ac52_memory_context_excludes_inactive_category_favorites(self) -> None:
        inactive_cat = Category.objects.create(
            name='Архів',
            slug='archived-s5',
            display_order=99,
            is_active=False,
        )
        hidden_dish = Dish.objects.create(
            category=inactive_cat,
            title='Архівний Десерт',
            slug='archived-dessert-s5',
            price=Decimal('150.00'),
            weight_grams=150,
            calories=300,
            upsell_group=UpsellGroup.DESSERT,
            is_available=True,
        )
        mem = CustomerMemory.objects.create(
            user=self.user_a,
            favorite_dish_ids=[hidden_dish.id, self.pizza_main.id],
        )
        ctx = format_customer_memory_context(mem)
        self.assertIn(self.pizza_main.title, ctx)
        self.assertNotIn(hidden_dish.title, ctx)

    async def test_ac52_compression_handles_database_error_without_raising(self) -> None:
        session = await sync_to_async(
            ChatSession.objects.create, thread_sensitive=True
        )(user=self.user_a)
        with patch(
            'support.memory._refresh_session_summary_state',
            side_effect=DatabaseError('db temporarily locked'),
        ):
            outcome = await compress_session_history_async(session, api_key='test-key')
        self.assertFalse(outcome.compressed)
        self.assertIn('db temporarily locked', outcome.error or '')

    def test_ac52_guest_memory_merges_for_returning_user_with_active_session_and_without_guest_session(
        self,
    ) -> None:
        existing_session = ChatSession.objects.create(user=self.user_a)
        CustomerMemory.objects.create(
            user=self.user_a,
            dietary_restrictions=['no_nuts'],
            preferred_name='Олена Коваленко',
        )

        guest_tok_1 = 'guest-pre-login-returning-1'
        CustomerMemory.objects.create(
            guest_token=guest_tok_1,
            dietary_restrictions=['no_sesame'],
            disliked_ingredients=['кінза'],
            preferred_address='вул. Хрещатик, 99',
            rolling_profile_summary='Гість просив без кунжуту',
        )
        req_returning = self._make_request(user=self.user_a)
        req_returning.session[PRE_LOGIN_GUEST_TOKEN_SESSION_KEY] = guest_tok_1
        req_returning.session.save()

        resolved_session = ChatSessionService.get_or_create_active_session(req_returning)
        self.assertEqual(resolved_session.pk, existing_session.pk)
        merged_a = CustomerMemory.objects.get(user=self.user_a)
        self.assertIn('no_nuts', merged_a.dietary_restrictions)
        self.assertIn('no_sesame', merged_a.dietary_restrictions)
        self.assertIn('кінза', merged_a.disliked_ingredients)
        self.assertEqual(merged_a.preferred_name, 'Олена Коваленко')
        self.assertEqual(merged_a.preferred_address, 'вул. Хрещатик, 99')
        self.assertIn('без кунжуту', merged_a.rolling_profile_summary)
        self.assertFalse(
            CustomerMemory.objects.filter(
                user__isnull=True, guest_token=guest_tok_1
            ).exists()
        )

        guest_tok_2 = 'guest-pre-login-no-session-2'
        CustomerMemory.objects.create(
            guest_token=guest_tok_2,
            dietary_restrictions=['vegan'],
            preferred_email='guest_b@example.com',
        )
        req_no_guest_session = self._make_request(user=self.user_b)
        req_no_guest_session.session[PRE_LOGIN_GUEST_TOKEN_SESSION_KEY] = guest_tok_2
        req_no_guest_session.session.save()

        created_b_session = ChatSessionService.get_or_create_active_session(
            req_no_guest_session
        )
        self.assertEqual(created_b_session.user_id, self.user_b.pk)
        merged_b = CustomerMemory.objects.get(user=self.user_b)
        self.assertIn('vegan', merged_b.dietary_restrictions)
        self.assertEqual(merged_b.preferred_email, 'guest_b@example.com')
        self.assertFalse(
            CustomerMemory.objects.filter(
                user__isnull=True, guest_token=guest_tok_2
            ).exists()
        )

        guest_tok_3 = 'guest-pre-login-attach-3'
        guest_sess_3 = ChatSession.objects.create(guest_token=guest_tok_3)
        CustomerMemory.objects.create(
            guest_token=guest_tok_3,
            dietary_restrictions=['no_lactose'],
        )
        req_attach = self._make_request(user=self.user_a)
        req_attach.session[PRE_LOGIN_GUEST_TOKEN_SESSION_KEY] = guest_tok_3
        req_attach.session.save()

        attached = ChatSessionService.attach_guest_session_to_user(req_attach, guest_sess_3)
        self.assertEqual(attached.pk, existing_session.pk)
        merged_a.refresh_from_db()
        self.assertIn('no_lactose', merged_a.dietary_restrictions)
        self.assertFalse(
            CustomerMemory.objects.filter(
                user__isnull=True, guest_token=guest_tok_3
            ).exists()
        )

    def test_ac52_login_merges_guest_memory_without_guest_cart_or_guest_chat_session(self) -> None:
        ChatSession.objects.create(user=self.user_a)
        guest_token = 'guest-http-login-merge-1'
        CustomerMemory.objects.create(
            guest_token=guest_token,
            dietary_restrictions=['no_peanuts', 'pregnancy_safe'],
            preferred_phone='+380501234567',
            rolling_profile_summary='Гість перед входом обрав вегетаріанську піцу',
        )

        session = self.client.session
        session[GUEST_TOKEN_SESSION_KEY] = guest_token
        session.save()

        response = self.client.post(
            reverse('accounts:login'),
            {'email': self.user_a.email, 'password': 'password123'},
        )
        self.assertEqual(response.status_code, 302)

        mem_a = CustomerMemory.objects.filter(user=self.user_a).first()
        self.assertIsNotNone(mem_a)
        self.assertIn('no_peanuts', mem_a.dietary_restrictions)
        self.assertIn('pregnancy_safe', mem_a.dietary_restrictions)
        self.assertEqual(mem_a.preferred_phone, '+380501234567')
        self.assertFalse(
            CustomerMemory.objects.filter(
                user__isnull=True, guest_token=guest_token
            ).exists()
        )

    def test_ac52_reset_active_session_extracts_and_merges_guest_session_memory(self) -> None:
        guest_token = 'guest-reset-merge-1'
        guest_session = ChatSession.objects.create(guest_token=guest_token)
        ChatMessage.objects.create(
            session=guest_session,
            role=MessageRole.USER,
            source=MessageSource.WEB,
            content='У мене алергія на сою',
        )
        req = self._make_request(user=self.user_b)
        req.session[PRE_LOGIN_GUEST_TOKEN_SESSION_KEY] = guest_token
        req.session.save()

        with self.captureOnCommitCallbacks(execute=True):
            ChatSessionService.reset_active_session(req)

        mem_b = CustomerMemory.objects.filter(user=self.user_b).first()
        self.assertIsNotNone(mem_b)
        self.assertIn('no_soy', mem_b.dietary_restrictions)
        self.assertFalse(
            CustomerMemory.objects.filter(
                user__isnull=True, guest_token=guest_token
            ).exists()
        )

    def test_ac52_merge_guest_memory_recovers_from_concurrent_user_memory_creation(self) -> None:
        guest_token = 'guest-race-merge-1'
        CustomerMemory.objects.create(
            guest_token=guest_token,
            dietary_restrictions=['no_sesame'],
            preferred_address='вул. Ярославів Вал, 5',
        )
        original_select_for_update = CustomerMemory.objects.select_for_update
        injected = {'done': False}

        class _RacyQuerySetProxy:
            def __init__(self, qs):
                self._qs = qs

            def filter(self, *args, **kwargs):
                if (
                    not injected['done']
                    and kwargs.get('user_id') == self.user_b_pk
                ):
                    injected['done'] = True
                    CustomerMemory.objects.create(
                        user=self.user_b_obj,
                        dietary_restrictions=['no_nuts'],
                        preferred_name='Максим Бондар',
                    )
                    return self._qs.none()
                return self._qs.filter(*args, **kwargs)

        _RacyQuerySetProxy.user_b_pk = self.user_b.pk
        _RacyQuerySetProxy.user_b_obj = self.user_b

        def _racy_select_for_update(*args, **kwargs):
            return _RacyQuerySetProxy(original_select_for_update(*args, **kwargs))

        with patch.object(
            CustomerMemory.objects,
            'select_for_update',
            side_effect=_racy_select_for_update,
        ):
            merged = merge_guest_memory_to_user(self.user_b, guest_token)

        self.assertTrue(injected['done'])
        self.assertIsNotNone(merged)
        self.assertIn('no_nuts', merged.dietary_restrictions)
        self.assertIn('no_sesame', merged.dietary_restrictions)
        self.assertEqual(merged.preferred_name, 'Максим Бондар')
        self.assertEqual(merged.preferred_address, 'вул. Ярославів Вал, 5')
        self.assertFalse(
            CustomerMemory.objects.filter(
                user__isnull=True, guest_token=guest_token
            ).exists()
        )


