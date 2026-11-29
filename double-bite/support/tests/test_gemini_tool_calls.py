import copy
import json
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from asgiref.sync import sync_to_async
from django.contrib.auth import get_user_model
from django.contrib.sessions.backends.db import SessionStore
from django.test import RequestFactory, SimpleTestCase, TestCase
from menu.models import Category, Dish
from orders.models import Cart
from orders.services import CartService

from support.agent.client import GeminiSupportAgent, _has_complete_json_object
from support.models import ChatSession

User = get_user_model()


class _FakeDeltaToolCall:
    def __init__(
        self,
        *,
        index=0,
        call_id=None,
        name=None,
        arguments=None,
        extra_content=None,
        omit_index=False,
    ):
        if not omit_index:
            self.index = index
        self.id = call_id
        self.function = SimpleNamespace(name=name, arguments=arguments)
        if extra_content is not None:
            self.extra_content = extra_content


class _FakeChunk:
    def __init__(self, content=None, tool_calls=None):
        delta = SimpleNamespace(content=content, tool_calls=tool_calls)
        choice = SimpleNamespace(delta=delta)
        self.data = SimpleNamespace(choices=[choice], usage=None)


class _FakeAsyncStream:
    def __init__(self, chunks):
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

    async def close(self):
        self.closed = True


class ToolCallAccumulationUnitTest(SimpleTestCase):
    def test_has_complete_json_object(self):
        self.assertTrue(_has_complete_json_object({'arg_dict': {'a': 1}, 'arg_parts': []}))
        self.assertTrue(_has_complete_json_object({'arg_dict': {}, 'arg_parts': []}))
        self.assertTrue(
            _has_complete_json_object({'arg_dict': None, 'arg_parts': ['{"dish_name": "A"}']})
        )
        self.assertFalse(
            _has_complete_json_object({'arg_dict': None, 'arg_parts': ['{"dish_']})
        )
        self.assertFalse(_has_complete_json_object({'arg_dict': None, 'arg_parts': []}))
        self.assertFalse(_has_complete_json_object({'arg_dict': None, 'arg_parts': ['[1, 2]']}))
        self.assertFalse(_has_complete_json_object({'arg_dict': None, 'arg_parts': ['null']}))

    def test_parallel_calls_repeated_index_zero_without_id_split_into_two_calls(self):
        buckets = {}
        GeminiSupportAgent._accumulate_tool_calls(
            [
                _FakeDeltaToolCall(
                    index=0,
                    call_id=None,
                    name='remove_from_cart',
                    arguments='{"dish_name": "Піца Маргарита"}',
                )
            ],
            buckets,
            round_num=1,
        )
        GeminiSupportAgent._accumulate_tool_calls(
            [
                _FakeDeltaToolCall(
                    index=0,
                    call_id=None,
                    name='remove_from_cart',
                    arguments='{"dish_name": "Бургер Класик"}',
                )
            ],
            buckets,
            round_num=1,
        )

        self.assertEqual(sorted(buckets.keys()), [0, 1])
        self.assertEqual(buckets[0]['id'], 'call_1_0')
        self.assertEqual(buckets[1]['id'], 'call_1_1')
        self.assertEqual(
            GeminiSupportAgent._resolve_raw_tool_args(buckets[0]),
            '{"dish_name": "Піца Маргарита"}',
        )
        self.assertEqual(
            GeminiSupportAgent._resolve_raw_tool_args(buckets[1]),
            '{"dish_name": "Бургер Класик"}',
        )

    def test_fragmented_second_parallel_call_on_index_zero_merges_into_call_two(self):
        buckets = {}
        GeminiSupportAgent._accumulate_tool_calls(
            [
                _FakeDeltaToolCall(
                    index=0,
                    call_id='call_a',
                    name='remove_from_cart',
                    arguments='{"dish_name": "Піца"}',
                )
            ],
            buckets,
            round_num=1,
        )
        GeminiSupportAgent._accumulate_tool_calls(
            [
                _FakeDeltaToolCall(
                    index=0,
                    call_id='call_b',
                    name='remove_from_cart',
                    arguments='{"dish_',
                )
            ],
            buckets,
            round_num=1,
        )
        GeminiSupportAgent._accumulate_tool_calls(
            [
                _FakeDeltaToolCall(
                    index=0,
                    call_id=None,
                    name=None,
                    arguments='name": "Бургер"}',
                )
            ],
            buckets,
            round_num=1,
        )

        self.assertEqual(sorted(buckets.keys()), [0, 1])
        self.assertEqual(buckets[0]['id'], 'call_a')
        self.assertEqual(buckets[1]['id'], 'call_b')
        self.assertEqual(
            GeminiSupportAgent._resolve_raw_tool_args(buckets[0]),
            '{"dish_name": "Піца"}',
        )
        self.assertEqual(
            GeminiSupportAgent._resolve_raw_tool_args(buckets[1]),
            '{"dish_name": "Бургер"}',
        )

    def test_interleaved_multi_index_fragmented_chunks_merge_cleanly(self):
        buckets = {}
        GeminiSupportAgent._accumulate_tool_calls(
            [
                _FakeDeltaToolCall(
                    index=0,
                    call_id='call_0',
                    name='remove_from_cart',
                    arguments='{"dish_',
                )
            ],
            buckets,
            round_num=1,
        )
        GeminiSupportAgent._accumulate_tool_calls(
            [
                _FakeDeltaToolCall(
                    index=1,
                    call_id='call_1',
                    name='remove_from_cart',
                    arguments='{"dish_',
                )
            ],
            buckets,
            round_num=1,
        )
        GeminiSupportAgent._accumulate_tool_calls(
            [
                _FakeDeltaToolCall(
                    index=0,
                    call_id=None,
                    name=None,
                    arguments='name": "Піца"}',
                )
            ],
            buckets,
            round_num=1,
        )
        GeminiSupportAgent._accumulate_tool_calls(
            [
                _FakeDeltaToolCall(
                    index=1,
                    call_id=None,
                    name=None,
                    arguments='name": "Бургер"}',
                )
            ],
            buckets,
            round_num=1,
        )

        self.assertEqual(sorted(buckets.keys()), [0, 1])
        self.assertEqual(
            json.loads(GeminiSupportAgent._resolve_raw_tool_args(buckets[0])),
            {'dish_name': 'Піца'},
        )
        self.assertEqual(
            json.loads(GeminiSupportAgent._resolve_raw_tool_args(buckets[1])),
            {'dish_name': 'Бургер'},
        )

    def test_normal_single_call_streaming_fragmentation_preserved(self):
        buckets = {}
        GeminiSupportAgent._accumulate_tool_calls(
            [
                _FakeDeltaToolCall(
                    index=0,
                    call_id='c1',
                    name='search_dishes',
                    arguments='{"query": "',
                )
            ],
            buckets,
            round_num=1,
        )
        GeminiSupportAgent._accumulate_tool_calls(
            [
                _FakeDeltaToolCall(
                    index=0,
                    call_id=None,
                    name=None,
                    arguments='Кальцоне"}',
                )
            ],
            buckets,
            round_num=1,
        )

        self.assertEqual(list(buckets.keys()), [0])
        self.assertEqual(buckets[0]['id'], 'c1')
        self.assertEqual(buckets[0]['name'], 'search_dishes')
        self.assertEqual(
            json.loads(GeminiSupportAgent._resolve_raw_tool_args(buckets[0])),
            {'query': 'Кальцоне'},
        )

    def test_build_assistant_message_sanitizes_malformed_args_and_handles_extra_content(self):
        accumulated = [
            ({'id': 'c0', 'name': 'search_dishes', 'extra_content': None}, '{broken'),
            ({'id': 'c1', 'name': 'search_dishes', 'extra_content': None}, '[1]'),
            ({'id': 'c2', 'name': 'search_dishes', 'extra_content': None}, 123),
            (
                {
                    'id': 'c3',
                    'name': 'remove_from_cart',
                    'extra_content': {'google': {'thought_signature': 'sig-3'}},
                },
                {'dish_name': 'Піца'},
            ),
        ]
        msg = GeminiSupportAgent._build_assistant_tool_call_message('', accumulated)
        calls = msg['tool_calls']

        self.assertEqual(len(calls), 4)
        self.assertEqual(calls[0]['function']['arguments'], '{}')
        self.assertEqual(calls[1]['function']['arguments'], '{}')
        self.assertEqual(calls[2]['function']['arguments'], '{}')
        self.assertEqual(json.loads(calls[3]['function']['arguments']), {'dish_name': 'Піца'})

        self.assertEqual(
            calls[0]['extra_content'],
            {'google': {'thought_signature': 'skip_thought_signature_validator'}},
        )
        self.assertNotIn('extra_content', calls[1])
        self.assertNotIn('extra_content', calls[2])
        self.assertEqual(
            calls[3]['extra_content'],
            {'google': {'thought_signature': 'sig-3'}},
        )


class ParallelGeminiToolCallsIntegrationTest(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.user = User.objects.create_user(
            email='parallel_tools@example.com',
            password='password123',
            phone='+380501234567',
        )
        self.category = Category.objects.create(
            name='Основні страви',
            slug='parallel-main',
            is_active=True,
        )
        self.dish_pizza = Dish.objects.create(
            category=self.category,
            title='Піца Пепероні',
            slug='parallel-pepperoni',
            price=Decimal('280.00'),
            weight_grams=450,
            calories=720,
            is_available=True,
        )
        self.dish_burger = Dish.objects.create(
            category=self.category,
            title='Бургер Дабл',
            slug='parallel-burger',
            price=Decimal('220.00'),
            weight_grams=360,
            calories=680,
            is_available=True,
        )
        self.session = ChatSession.objects.create(user=self.user)

    def _make_request_with_two_items(self):
        request = self.factory.post('/support/chat/stream/')
        store = SessionStore()
        store.create()
        request.session = store
        request.user = self.user
        CartService.add_dish(request, self.dish_pizza.id, quantity=1)
        CartService.add_dish(request, self.dish_burger.id, quantity=1)
        return request

    def _get_cart_item_count(self):
        cart = Cart.objects.filter(user=self.user).first()
        return cart.items.count() if cart else 0

    @patch('support.agent.client.GeminiClient')
    async def test_parallel_remove_from_cart_with_repeated_index_zero_empties_cart(
        self,
        mock_gemini_cls,
    ):
        req = await sync_to_async(self._make_request_with_two_items, thread_sensitive=True)()
        self.assertEqual(
            await sync_to_async(self._get_cart_item_count, thread_sensitive=True)(),
            2,
        )

        captured_messages = []
        sig_payload = SimpleNamespace(google=SimpleNamespace(thought_signature='sig-round-1'))

        async def fake_stream_async(**kwargs):
            captured_messages.append(copy.deepcopy(kwargs['messages']))
            if len(captured_messages) == 1:
                return _FakeAsyncStream([
                    _FakeChunk(
                        tool_calls=[
                            _FakeDeltaToolCall(
                                index=0,
                                call_id='call_rm_1',
                                name='remove_from_cart',
                                arguments=json.dumps(
                                    {'dish_name': 'Піца Пепероні'},
                                    ensure_ascii=False,
                                ),
                                extra_content=sig_payload,
                            )
                        ]
                    ),
                    _FakeChunk(
                        tool_calls=[
                            _FakeDeltaToolCall(
                                index=0,
                                call_id='call_rm_2',
                                name='remove_from_cart',
                                arguments=json.dumps(
                                    {'dish_name': 'Бургер Дабл'},
                                    ensure_ascii=False,
                                ),
                            )
                        ]
                    ),
                ])
            return _FakeAsyncStream([_FakeChunk('Кошик успішно очищено!')])

        mock_client = AsyncMock()
        mock_client.chat.stream_async.side_effect = fake_stream_async
        mock_gemini_cls.return_value.__aenter__.return_value = mock_client

        agent = GeminiSupportAgent(api_key='fake-key')
        events = [
            ev
            async for ev in agent.stream_chat_response(
                [{'role': 'user', 'content': 'Очисти кошик'}],
                request=req,
                session=self.session,
            )
        ]

        self.assertEqual(len(captured_messages), 2)
        self.assertEqual(
            await sync_to_async(self._get_cart_item_count, thread_sensitive=True)(),
            0,
        )

        tokens = ''.join(e['token'] for e in events if 'token' in e)
        self.assertEqual(tokens, 'Кошик успішно очищено!')
        cart_events = [e for e in events if e.get('cart_mutation')]
        self.assertEqual(len(cart_events), 2)
        self.assertEqual(cart_events[-1]['cart_items_count'], 0)

        round2_messages = captured_messages[1]
        assistant_msg = next(m for m in round2_messages if m.get('role') == 'assistant')
        self.assertEqual(len(assistant_msg['tool_calls']), 2)
        self.assertEqual(assistant_msg['tool_calls'][0]['id'], 'call_rm_1')
        self.assertEqual(assistant_msg['tool_calls'][1]['id'], 'call_rm_2')
        self.assertEqual(
            json.loads(assistant_msg['tool_calls'][0]['function']['arguments']),
            {'dish_name': 'Піца Пепероні'},
        )
        self.assertEqual(
            json.loads(assistant_msg['tool_calls'][1]['function']['arguments']),
            {'dish_name': 'Бургер Дабл'},
        )
        self.assertEqual(
            assistant_msg['tool_calls'][0]['extra_content'],
            {'google': {'thought_signature': 'sig-round-1'}},
        )
        self.assertNotIn('extra_content', assistant_msg['tool_calls'][1])

        tool_msgs = [m for m in round2_messages if m.get('role') == 'tool']
        self.assertEqual(len(tool_msgs), 2)
        self.assertEqual([m['tool_call_id'] for m in tool_msgs], ['call_rm_1', 'call_rm_2'])
        self.assertTrue(json.loads(tool_msgs[0]['content'])['success'])
        self.assertTrue(json.loads(tool_msgs[1]['content'])['success'])

    @patch('support.agent.client.GeminiClient')
    async def test_parallel_remove_from_cart_with_omitted_index_empties_cart(
        self,
        mock_gemini_cls,
    ):
        req = await sync_to_async(self._make_request_with_two_items, thread_sensitive=True)()
        captured_messages = []
        sig_payload = {'google': {'thought_signature': 'sig-omitted'}}

        async def fake_stream_async(**kwargs):
            captured_messages.append(copy.deepcopy(kwargs['messages']))
            if len(captured_messages) == 1:
                return _FakeAsyncStream([
                    _FakeChunk(
                        tool_calls=[
                            _FakeDeltaToolCall(
                                omit_index=True,
                                call_id='call_omit_1',
                                name='remove_from_cart',
                                arguments=json.dumps(
                                    {'dish_name': 'Піца Пепероні'},
                                    ensure_ascii=False,
                                ),
                                extra_content=sig_payload,
                            )
                        ]
                    ),
                    _FakeChunk(
                        tool_calls=[
                            _FakeDeltaToolCall(
                                index=None,
                                call_id='call_omit_2',
                                name='remove_from_cart',
                                arguments=json.dumps(
                                    {'dish_name': 'Бургер Дабл'},
                                    ensure_ascii=False,
                                ),
                            )
                        ]
                    ),
                ])
            return _FakeAsyncStream([_FakeChunk('Видалив обидві позиції.')])

        mock_client = AsyncMock()
        mock_client.chat.stream_async.side_effect = fake_stream_async
        mock_gemini_cls.return_value.__aenter__.return_value = mock_client

        agent = GeminiSupportAgent(api_key='fake-key')
        events = [
            ev
            async for ev in agent.stream_chat_response(
                [{'role': 'user', 'content': 'Прибери все з кошика'}],
                request=req,
                session=self.session,
            )
        ]

        self.assertEqual(len(captured_messages), 2)
        self.assertEqual(
            await sync_to_async(self._get_cart_item_count, thread_sensitive=True)(),
            0,
        )
        self.assertEqual(
            ''.join(e['token'] for e in events if 'token' in e),
            'Видалив обидві позиції.',
        )

        round2_messages = captured_messages[1]
        assistant_msg = next(m for m in round2_messages if m.get('role') == 'assistant')
        self.assertEqual(len(assistant_msg['tool_calls']), 2)
        self.assertEqual(
            assistant_msg['tool_calls'][0]['extra_content'],
            {'google': {'thought_signature': 'sig-omitted'}},
        )
        self.assertNotIn('extra_content', assistant_msg['tool_calls'][1])
        tool_msgs = [m for m in round2_messages if m.get('role') == 'tool']
        self.assertEqual(len(tool_msgs), 2)
        self.assertTrue(json.loads(tool_msgs[0]['content'])['success'])
        self.assertTrue(json.loads(tool_msgs[1]['content'])['success'])

    @patch('support.agent.client.execute_agent_tool')
    @patch('support.agent.client.GeminiClient')
    async def test_malformed_tool_args_replayed_as_valid_empty_json_object(
        self,
        mock_gemini_cls,
        mock_exec_tool,
    ):
        captured_messages = []

        async def fake_stream_async(**kwargs):
            captured_messages.append(copy.deepcopy(kwargs['messages']))
            if len(captured_messages) == 1:
                return _FakeAsyncStream([
                    _FakeChunk(
                        tool_calls=[
                            _FakeDeltaToolCall(
                                index=0,
                                call_id='bad_0',
                                name='search_dishes',
                                arguments='{broken',
                            ),
                            _FakeDeltaToolCall(
                                index=1,
                                call_id='bad_1',
                                name='search_dishes',
                                arguments='[1]',
                            ),
                            _FakeDeltaToolCall(
                                index=2,
                                call_id='bad_2',
                                name='search_dishes',
                                arguments=123,
                            ),
                        ]
                    )
                ])
            return _FakeAsyncStream([_FakeChunk('Спробую ще раз.')])

        mock_client = AsyncMock()
        mock_client.chat.stream_async.side_effect = fake_stream_async
        mock_gemini_cls.return_value.__aenter__.return_value = mock_client

        agent = GeminiSupportAgent(api_key='fake-key')
        events = [
            ev
            async for ev in agent.stream_chat_response(
                [{'role': 'user', 'content': 'Знайди піцу'}]
            )
        ]

        mock_exec_tool.assert_not_called()
        self.assertEqual(events, [{'token': 'Спробую ще раз.'}])

        round2_messages = captured_messages[1]
        assistant_msg = next(m for m in round2_messages if m.get('role') == 'assistant')
        self.assertEqual(len(assistant_msg['tool_calls']), 3)
        for tc in assistant_msg['tool_calls']:
            self.assertEqual(tc['function']['arguments'], '{}')
            self.assertEqual(json.loads(tc['function']['arguments']), {})

        tool_msgs = [m for m in round2_messages if m.get('role') == 'tool']
        self.assertEqual(len(tool_msgs), 3)
        for tmsg in tool_msgs:
            self.assertEqual(
                json.loads(tmsg['content']),
                {'error': 'Invalid tool arguments, expected JSON object'},
            )
