import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.template.loader import render_to_string
from django.test import Client, RequestFactory, TestCase

from support.agent.prompts import SYSTEM_PROMPT


class ChatWidgetUxV2Test(TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.node_bin = shutil.which('node')
        factory = RequestFactory()
        req = factory.get('/menu/')
        req.user = AnonymousUser()
        cls.csp_nonce = 'slice3-test-nonce-98765'
        cls.rendered = render_to_string(
            'support/chat_widget.html',
            {'cart_items_count': 0, 'csp_nonce': cls.csp_nonce},
            request=req,
        )
        xdata_match = re.search(
            r'id="ai-chat-widget"\s+x-data="(\{[\s\S]*?\n {2}\})"',
            cls.rendered,
        )
        if not xdata_match:
            raise ValueError('Could not extract x-data expression from chat_widget.html')
        cls.xdata_expr = xdata_match.group(1)

        md_match = re.search(
            r'window\.__formatMarkdown\s*=\s*(function\(text\)\s*\{[\s\S]*?\n\};)',
            cls.rendered,
        )
        if not md_match:
            raise ValueError('Could not extract window.__formatMarkdown from chat_widget.html')
        cls.format_markdown_fn = md_match.group(1)

    def _run_node(self, script_body: str) -> dict[str, Any]:
        if not self.node_bin:
            self.fail('Node.js executable is required to verify chat_widget.html JS behavior.')
        harness = f"""
        const vm = require('vm');
        const timers = new Map();
        let nextTimerId = 1;
        const listeners = {{}};
        const doc = {{
          hidden: false,
          cookie: 'csrftoken=test-csrf-token',
          querySelector: () => null,
          getElementById: () => null,
          addEventListener: (ev, fn) => {{ (listeners[ev] ||= []).push(fn); }},
          removeEventListener: (ev, fn) => {{
            listeners[ev] = (listeners[ev] || []).filter(f => f !== fn);
          }},
        }};
        function makeWidget(options = {{}}) {{
          const fetchImpl = options.fetchImpl || (async () => ({{
            ok: true,
            status: 200,
            json: async () => ({{
              session_uuid: null,
              status: 'ACTIVE',
              is_escalated: false,
              operator_connected: false,
              is_working_hours: true,
              working_hours_label: '10:00–22:00',
              last_message_id: 0,
              messages: [],
            }}),
          }}));
          const sandbox = {{
            document: options.document || doc,
            window: options.window || {{ htmx: null }},
            fetch: fetchImpl,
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
            setTimeout: (fn, ms) => {{
              const id = nextTimerId++;
              timers.set(id, {{ fn, ms }});
              return id;
            }},
            clearTimeout: (id) => {{ timers.delete(id); }},
          }};
          if ('sessionStorage' in options) {{
            sandbox.sessionStorage = options.sessionStorage;
          }}
          if ('CSS' in options) {{
            sandbox.CSS = options.CSS;
          }}
          const obj = vm.runInNewContext('(' + {json.dumps(self.xdata_expr)} + ')', sandbox);
          obj.$nextTick = (cb) => cb();
          obj.$refs = options.refs || {{
            msgContainer: {{ scrollTop: 0, scrollHeight: 400, clientHeight: 400 }},
            chatInput: {{ style: {{ height: '' }}, scrollHeight: 44 }},
          }};
          return {{ widget: obj, doc, timers }};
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

    def test_ac31_zero_ai_provider_mentions_clean_header_welcome_and_prompt(self) -> None:
        lowered_widget = self.rendered.lower()
        for forbidden in ('gemini', 'mistral', 'chatgpt', 'openai'):
            self.assertNotIn(forbidden, lowered_widget)
        self.assertIsNone(re.search(r'\b(?:llm|gpt)\b', lowered_widget))

        self.assertIn('x-show="isEscalated || isResolved"', self.rendered)
        self.assertIn('Очікуємо менеджера', self.rendered)
        self.assertIn('Адміністратор', self.rendered)
        self.assertIn('Завершено', self.rendered)

        client = Client()
        response = client.get('/menu/')
        self.assertEqual(response.status_code, 200)
        page_html = response.content.decode('utf-8')
        widget_start = page_html.find('id="ai-chat-widget"')
        self.assertGreater(widget_start, -1)
        cart_drawer_start = page_html.find('id="cart-drawer"', widget_start)
        widget_slice = (
            page_html[widget_start:cart_drawer_start]
            if cart_drawer_start > widget_start
            else page_html[widget_start:]
        )
        self.assertNotIn('gemini', widget_slice.lower())
        self.assertNotIn('mistral', widget_slice.lower())

        result = self._run_node(
            """
            const { widget: wOk } = makeWidget();
            await wOk.init();

            const { widget: wErr } = makeWidget({
              fetchImpl: async () => ({ ok: false, status: 503, json: async () => ({}) }),
            });
            await wErr.loadHistory();

            process.stdout.write(JSON.stringify({
              okWelcome: wOk.messages[0]?.content || '',
              errWelcome: wErr.messages[0]?.content || '',
            }));
            """
        )
        expected_welcome = (
            'Вітаю! Я інтелектуальний помічник Double Bite. Допоможу обрати страви, '
            'врахувати алергени чи КБЖУ, оформити замовлення або перевірити його статус.'
        )
        self.assertEqual(result['okWelcome'], expected_welcome)
        self.assertEqual(result['errWelcome'], expected_welcome)
        for forbidden in ('gemini', 'mistral', 'llm', 'gpt'):
            self.assertNotIn(forbidden, result['okWelcome'].lower())
            self.assertNotIn(forbidden, SYSTEM_PROMPT.lower())

        self.assertIn('Double Bite', SYSTEM_PROMPT)
        self.assertIn('ЗАБОРОНЕНО називати клієнту зовнішніх провайдерів', SYSTEM_PROMPT)
        self.assertIn('DB-7K4M-9P2X', SYSTEM_PROMPT)

    def test_ac32_window_dimensions_mobile_sheet_and_expand_session_storage(self) -> None:
        required_layout_classes = (
            'sm:w-[420px]',
            'sm:h-[600px]',
            'sm:w-[560px]',
            'sm:h-[78svh]',
            'inset-x-2',
            'bottom-2',
            'h-[85svh]',
            'rounded-2xl',
            'sm:max-h-[calc(100svh-5.5rem)]',
            'Розгорнути',
            'Згорнути',
            'toggleExpanded()',
        )
        for token in required_layout_classes:
            self.assertIn(token, self.rendered)

        result = self._run_node(
            """
            const store = new Map();
            const fakeStorage = {
              getItem: (k) => (store.has(k) ? store.get(k) : null),
              setItem: (k, v) => { store.set(k, String(v)); },
            };

            const { widget: w1 } = makeWidget({ sessionStorage: fakeStorage });
            await w1.init();
            const initialExpanded = w1.expanded;

            w1.toggleExpanded();
            const afterExpand = w1.expanded;
            const storedAfterExpand = store.get('db_chat_expanded');

            const { widget: w2 } = makeWidget({ sessionStorage: fakeStorage });
            await w2.init();
            const restoredExpanded = w2.expanded;

            w2.toggleExpanded();
            const afterCollapse = w2.expanded;
            const storedAfterCollapse = store.get('db_chat_expanded');

            const brokenStorage = {
              getItem: () => { throw new Error('SecurityError'); },
              setItem: () => { throw new Error('SecurityError'); },
            };
            const { widget: w3 } = makeWidget({ sessionStorage: brokenStorage });
            await w3.init();
            w3.toggleExpanded();

            process.stdout.write(JSON.stringify({
              initialExpanded,
              afterExpand,
              storedAfterExpand,
              restoredExpanded,
              afterCollapse,
              storedAfterCollapse,
              brokenStorageSurvived: w3.expanded === true,
            }));
            """
        )
        self.assertFalse(result['initialExpanded'])
        self.assertTrue(result['afterExpand'])
        self.assertEqual(result['storedAfterExpand'], '1')
        self.assertTrue(result['restoredExpanded'])
        self.assertFalse(result['afterCollapse'])
        self.assertEqual(result['storedAfterCollapse'], '0')
        self.assertTrue(result['brokenStorageSurvived'])

    def test_ac33_quick_chips_single_row_and_autohide_after_first_user_message(self) -> None:
        self.assertIn('x-show="showQuickChips"', self.rendered)
        self.assertIn('flex-nowrap', self.rendered)
        self.assertIn('overflow-x-auto', self.rendered)
        self.assertIn('whitespace-nowrap', self.rendered)
        self.assertIn('no-scrollbar', self.rendered)
        for label in ('Вечеря', 'Веган', 'Доставка', 'Оператор'):
            self.assertIn(label, self.rendered)
        self.assertIn('x-show="!isEscalated && !isResolved && hasUserMessages"', self.rendered)

        result = self._run_node(
            """
            const encoder = new TextEncoder();
            const fetchImpl = async (url) => {
              if (url === '/support/chat/history/') {
                return {
                  ok: true,
                  status: 200,
                  json: async () => ({
                    session_uuid: null,
                    status: 'ACTIVE',
                    is_escalated: false,
                    operator_connected: false,
                    is_working_hours: true,
                    working_hours_label: '10:00–22:00',
                    last_message_id: 0,
                    messages: [],
                  }),
                };
              }
              if (url === '/support/chat/stream/') {
                const chunks = [
                  'data: ' + JSON.stringify({ token: 'Раджу бургер!' }) + '\\n\\n',
                  'data: ' + JSON.stringify({ done: true }) + '\\n\\n',
                ];
                let idx = 0;
                return {
                  ok: true,
                  status: 200,
                  body: {
                    getReader: () => ({
                      read: async () => {
                        if (idx >= chunks.length) return { done: true, value: undefined };
                        return { done: false, value: encoder.encode(chunks[idx++]) };
                      },
                    }),
                  },
                };
              }
              if (url === '/support/chat/reset/') {
                return {
                  ok: true,
                  status: 200,
                  json: async () => ({
                    status: 'ok',
                    session_uuid: 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa',
                  }),
                };
              }
              throw new Error('Unexpected fetch: ' + url);
            };

            const { widget } = makeWidget({ fetchImpl });
            await widget.init();
            const visibleInitially = widget.showQuickChips;

            await widget.sendQuick('Що порадиш на вечерю?');
            const visibleAfterFirstMsg = widget.showQuickChips;
            const hasUserAfterFirstMsg = widget.hasUserMessages;

            await widget.resetChat();
            const visibleAfterReset = widget.showQuickChips;

            widget.isEscalated = true;
            const visibleWhenEscalated = widget.showQuickChips;

            widget.isEscalated = false;
            widget.status = 'RESOLVED';
            const visibleWhenResolved = widget.showQuickChips;

            process.stdout.write(JSON.stringify({
              visibleInitially,
              visibleAfterFirstMsg,
              hasUserAfterFirstMsg,
              visibleAfterReset,
              visibleWhenEscalated,
              visibleWhenResolved,
            }));
            """
        )
        self.assertTrue(result['visibleInitially'])
        self.assertFalse(result['visibleAfterFirstMsg'])
        self.assertTrue(result['hasUserAfterFirstMsg'])
        self.assertTrue(result['visibleAfterReset'])
        self.assertFalse(result['visibleWhenEscalated'])
        self.assertFalse(result['visibleWhenResolved'])

    def test_ac34_autoresize_textarea_ime_safe_enter_stop_button_and_smart_scroll(self) -> None:
        form_match = re.search(r'<form\b[\s\S]*?</form>', self.rendered)
        self.assertIsNotNone(form_match)
        form_html = form_match.group(0)
        self.assertNotIn('<input', form_html)
        self.assertIn('<textarea', form_html)
        self.assertIn('id="ai-chat-input"', form_html)
        self.assertIn('for="ai-chat-input"', form_html)
        self.assertIn('rows="1"', form_html)
        self.assertIn('max-h-[112px]', form_html)
        self.assertIn('resize-none', form_html)
        self.assertIn('chat-auto-textarea', form_html)
        self.assertIn('type="submit"', form_html)
        self.assertIn('x-show="!streaming"', form_html)
        self.assertIn('x-show="streaming"', form_html)
        self.assertIn('@click="stopStreaming()"', form_html)
        self.assertIn('Стоп', form_html)
        self.assertIn('x-show="!isNearBottom"', self.rendered)
        self.assertIn('↓ Нові повідомлення', self.rendered)
        self.assertIn('@scroll.passive="handleMessagesScroll()"', self.rendered)

        result = self._run_node(
            """
            const encoder = new TextEncoder();
            let sentQueries = [];
            let streamAbortSeen = false;
            let releaseSecondChunk = null;

            const fetchImpl = (url, opts = {}) => {
              if (url === '/support/chat/stream/') {
                const payload = JSON.parse(opts.body);
                sentQueries.push(payload.message);
                if (opts.signal) {
                  opts.signal.addEventListener('abort', () => {
                    streamAbortSeen = true;
                  });
                }
                let step = 0;
                return Promise.resolve({
                  ok: true,
                  status: 200,
                  body: {
                    getReader: () => ({
                      cancel: async () => {},
                      read: () => {
                        if (step === 0) {
                          step = 1;
                          return Promise.resolve({
                            done: false,
                            value: encoder.encode(
                              'data: ' + JSON.stringify({ token: 'Перша частина ' }) + '\\n\\n'
                            ),
                          });
                        }
                        return new Promise((resolve) => {
                          releaseSecondChunk = () => resolve({
                            done: false,
                            value: encoder.encode(
                              'data: ' + JSON.stringify({ token: 'ЗАЙВИЙ_ТОКЕН' }) + '\\n\\n'
                            ),
                          });
                        });
                      },
                    }),
                  },
                });
              }
              throw new Error('Unexpected fetch: ' + url);
            };

            const chatInputRef = { style: { height: '' }, scrollHeight: 78 };
            const msgContainerRef = { scrollTop: 536, scrollHeight: 1000, clientHeight: 400 };
            const { widget } = makeWidget({
              fetchImpl,
              refs: { msgContainer: msgContainerRef, chatInput: chatInputRef },
            });

            widget.autoResizeInput();
            const heightThreeLines = chatInputRef.style.height;
            chatInputRef.scrollHeight = 320;
            widget.autoResizeInput();
            const heightClamped = chatInputRef.style.height;

            const { widget: nativeWidget } = makeWidget({
              CSS: { supports: (prop, val) => prop === 'field-sizing' && val === 'content' },
              refs: {
                msgContainer: { scrollTop: 0, scrollHeight: 400, clientHeight: 400 },
                chatInput: { style: { height: '80px' }, scrollHeight: 90 },
              },
            });
            nativeWidget.autoResizeInput();
            const nativeClearsInlineHeight = nativeWidget.$refs.chatInput.style.height === '';

            widget.input = 'Рядок 1';
            let shiftPrevented = false;
            widget.handleInputKeydown({
              key: 'Enter',
              shiftKey: true,
              isComposing: false,
              keyCode: 13,
              preventDefault: () => { shiftPrevented = true; },
            });
            const sentAfterShiftEnter = sentQueries.length;

            let imeComposingPrevented = false;
            widget.handleInputKeydown({
              key: 'Enter',
              shiftKey: false,
              isComposing: true,
              keyCode: 13,
              preventDefault: () => { imeComposingPrevented = true; },
            });
            const sentAfterImeComposing = sentQueries.length;

            let safari229Prevented = false;
            widget.handleInputKeydown({
              key: 'Enter',
              shiftKey: false,
              isComposing: false,
              keyCode: 229,
              preventDefault: () => { safari229Prevented = true; },
            });
            const sentAfterSafari229 = sentQueries.length;

            let plainEnterPrevented = false;
            let pendingStreamPromise = null;
            const origSend = widget.sendMessage.bind(widget);
            widget.sendMessage = () => {
              pendingStreamPromise = origSend();
              return pendingStreamPromise;
            };
            widget.handleInputKeydown({
              key: 'Enter',
              shiftKey: false,
              isComposing: false,
              keyCode: 13,
              preventDefault: () => { plainEnterPrevented = true; },
            });
            await new Promise(r => setImmediate(r));
            await new Promise(r => setImmediate(r));

            const inputHeightReset = chatInputRef.style.height === '';
            const streamingWhileActive = widget.streaming;
            const loadingWhileActive = widget.loading;

            msgContainerRef.scrollHeight = 1000;
            msgContainerRef.clientHeight = 400;
            msgContainerRef.scrollTop = 536;
            widget.handleMessagesScroll();
            const nearAt64 = widget.isNearBottom;

            msgContainerRef.scrollTop = 535;
            widget.handleMessagesScroll();
            const nearAt65 = widget.isNearBottom;
            widget.scrollToBottom(false);
            const scrollTopPreservedWhenReadingUp = msgContainerRef.scrollTop;
            const unreadPillShown = widget.hasUnreadBelow;

            widget.stopStreaming();
            const streamingAfterStop = widget.streaming;
            const loadingAfterStop = widget.loading;
            if (releaseSecondChunk) releaseSecondChunk();
            await pendingStreamPromise;
            const finalAssistantMsg = widget.messages.find(m => m.role === 'assistant');

            const scrollTopStillPreservedAfterFinally = msgContainerRef.scrollTop;
            widget.scrollToBottom(true);
            const scrollTopAfterJumpBtn = msgContainerRef.scrollTop;
            const nearAfterJumpBtn = widget.isNearBottom;
            const unreadClearedAfterJumpBtn = !widget.hasUnreadBelow;

            process.stdout.write(JSON.stringify({
              heightThreeLines,
              heightClamped,
              nativeClearsInlineHeight,
              shiftPrevented,
              sentAfterShiftEnter,
              imeComposingPrevented,
              sentAfterImeComposing,
              safari229Prevented,
              sentAfterSafari229,
              plainEnterPrevented,
              inputHeightReset,
              streamingWhileActive,
              loadingWhileActive,
              nearAt64,
              nearAt65,
              scrollTopPreservedWhenReadingUp,
              unreadPillShown,
              streamAbortSeen,
              streamingAfterStop,
              loadingAfterStop,
              assistantContent: finalAssistantMsg ? finalAssistantMsg.content : '',
              assistantHasError: Boolean(finalAssistantMsg && finalAssistantMsg.error),
              scrollTopStillPreservedAfterFinally,
              scrollTopAfterJumpBtn,
              nearAfterJumpBtn,
              unreadClearedAfterJumpBtn,
            }));
            """
        )

        self.assertEqual(result['heightThreeLines'], '78px')
        self.assertEqual(result['heightClamped'], '112px')
        self.assertTrue(result['nativeClearsInlineHeight'])
        self.assertFalse(result['shiftPrevented'])
        self.assertEqual(result['sentAfterShiftEnter'], 0)
        self.assertTrue(result['imeComposingPrevented'])
        self.assertEqual(result['sentAfterImeComposing'], 0)
        self.assertTrue(result['safari229Prevented'])
        self.assertEqual(result['sentAfterSafari229'], 0)
        self.assertTrue(result['plainEnterPrevented'])
        self.assertTrue(result['inputHeightReset'])
        self.assertTrue(result['streamingWhileActive'])
        self.assertTrue(result['loadingWhileActive'])
        self.assertTrue(result['nearAt64'])
        self.assertFalse(result['nearAt65'])
        self.assertEqual(result['scrollTopPreservedWhenReadingUp'], 535)
        self.assertTrue(result['unreadPillShown'])
        self.assertTrue(result['streamAbortSeen'])
        self.assertFalse(result['streamingAfterStop'])
        self.assertFalse(result['loadingAfterStop'])
        self.assertEqual(result['assistantContent'], 'Перша частина ')
        self.assertFalse(result['assistantHasError'])
        self.assertEqual(result['scrollTopStillPreservedAfterFinally'], 535)
        self.assertEqual(result['scrollTopAfterJumpBtn'], 1000)
        self.assertTrue(result['nearAfterJumpBtn'])
        self.assertTrue(result['unreadClearedAfterJumpBtn'])

    def test_ac34_stop_before_first_token_removes_empty_assistant_placeholder(self) -> None:
        result = self._run_node(
            """
            let releaseRead = null;
            const fetchImpl = (url) => {
              if (url === '/support/chat/stream/') {
                return Promise.resolve({
                  ok: true,
                  status: 200,
                  body: {
                    getReader: () => ({
                      cancel: async () => {},
                      read: () => new Promise((resolve) => {
                        releaseRead = () => resolve({ done: true, value: undefined });
                      }),
                    }),
                  },
                });
              }
              throw new Error('Unexpected fetch: ' + url);
            };
            const { widget } = makeWidget({ fetchImpl });
            widget.input = 'Привіт';
            const sendPromise = widget.sendMessage();
            await new Promise(r => setImmediate(r));
            const countBeforeStop = widget.messages.length;
            widget.stopStreaming();
            if (releaseRead) releaseRead();
            await sendPromise;
            process.stdout.write(JSON.stringify({
              countBeforeStop,
              countAfterStop: widget.messages.length,
              rolesAfterStop: widget.messages.map(m => m.role),
            }));
            """
        )
        self.assertEqual(result['countBeforeStop'], 2)
        self.assertEqual(result['countAfterStop'], 1)
        self.assertEqual(result['rolesAfterStop'], ['user'])

    def test_ac34_smart_scroll_respects_reading_history_on_incoming_sse_and_poll(self) -> None:
        result = self._run_node(
            """
            const fetchImpl = async (url) => {
              if (url.startsWith('/support/chat/history/?after_id=')) {
                return {
                  ok: true,
                  status: 200,
                  json: async () => ({
                    session_uuid: '99999999-9999-9999-9999-999999999999',
                    status: 'ESCALATED',
                    is_escalated: true,
                    operator_connected: true,
                    is_working_hours: true,
                    working_hours_label: '10:00–22:00',
                    last_message_id: 42,
                    messages: [
                      {
                        id: 42,
                        role: 'operator',
                        sender: 'operator',
                        content: 'Нове повідомлення оператора',
                        created_at: '19:01',
                      },
                    ],
                  }),
                };
              }
              throw new Error('Unexpected fetch: ' + url);
            };
            const msgContainer = { scrollTop: 120, scrollHeight: 1200, clientHeight: 400 };
            const { widget } = makeWidget({
              fetchImpl,
              refs: { msgContainer, chatInput: { style: { height: '' }, scrollHeight: 44 } },
            });
            widget.open = true;
            widget.sessionUuid = '99999999-9999-9999-9999-999999999999';
            widget.status = 'ESCALATED';
            widget.isEscalated = true;
            widget.lastMessageId = 41;
            widget.handleMessagesScroll();
            await widget.pollHistory();
            const scrollTopWhileReadingHistory = msgContainer.scrollTop;
            const unreadFlagAfterPoll = widget.hasUnreadBelow;

            msgContainer.scrollTop = 760;
            widget.handleMessagesScroll();
            const clearedWhenScrolledBackNearBottom = !widget.hasUnreadBelow && widget.isNearBottom;

            process.stdout.write(JSON.stringify({
              scrollTopWhileReadingHistory,
              unreadFlagAfterPoll,
              clearedWhenScrolledBackNearBottom,
              mergedCount: widget.messages.length,
            }));
            """
        )
        self.assertEqual(result['scrollTopWhileReadingHistory'], 120)
        self.assertTrue(result['unreadFlagAfterPoll'])
        self.assertTrue(result['clearedWhenScrolledBackNearBottom'])
        self.assertEqual(result['mergedCount'], 1)

    def test_ac34_focus_handoff_resize_scroll_sync_abort_resilience_and_wcag_contracts(self) -> None:
        self.assertIn('aria-label="Стоп — зупинити генерацію відповіді"', self.rendered)
        self.assertIn("Нові повідомлення — прокрутити донизу", self.rendered)
        self.assertIn("Донизу — прокрутити чат", self.rendered)
        self.assertIn('aria-label="Новий діалог"', self.rendered)
        self.assertIn('select-text', self.rendered)
        self.assertIn('focus-visible:outline-2', self.rendered)
        self.assertIn('focus-visible:outline-db-crust-dark', self.rendered)
        self.assertIn('@transitionend="handleDialogTransitionEnd($event)"', self.rendered)

        result = self._run_node(
            """
            const focusLog = [];
            const toggleBtn = { focus: () => { focusLog.push('toggle'); } };
            const desktopDoc = {
              hidden: false,
              cookie: 'csrftoken=test-csrf-token',
              querySelector: () => null,
              getElementById: (id) => (id === 'ai-chat-toggle-btn' ? toggleBtn : null),
              addEventListener: () => {},
              removeEventListener: () => {},
            };
            const chatInputRef = {
              style: { height: '' },
              scrollHeight: 60,
              offsetHeight: 44,
              clientHeight: 42,
              disabled: false,
              focus: () => { focusLog.push('input'); },
            };
            const chatDialogRef = {
              focus: () => { focusLog.push('dialog'); },
            };
            const msgContainerRef = { scrollTop: 0, scrollHeight: 616, clientHeight: 464 };

            let rejectReadAsTypeError = null;
            let readerCancelCount = 0;
            const fetchImpl = (url) => {
              if (url === '/support/chat/stream/') {
                return Promise.resolve({
                  ok: true,
                  status: 200,
                  body: {
                    getReader: () => ({
                      cancel: async () => { readerCancelCount += 1; },
                      read: () => new Promise((_resolve, reject) => {
                        rejectReadAsTypeError = () => reject(new TypeError('stream cancelled'));
                      }),
                    }),
                  },
                });
              }
              if (url === '/support/chat/reset/') {
                return Promise.resolve({
                  ok: true,
                  status: 200,
                  json: async () => ({ status: 'ok', session_uuid: '33333333-3333-3333-3333-333333333333' }),
                });
              }
              throw new Error('Unexpected fetch: ' + url);
            };

            const { widget: wDesktop, timers: desktopTimers } = makeWidget({
              fetchImpl,
              document: desktopDoc,
              window: {
                htmx: null,
                matchMedia: (q) => ({ matches: q === '(min-width: 640px)' }),
              },
              refs: {
                msgContainer: msgContainerRef,
                chatInput: chatInputRef,
                chatDialog: chatDialogRef,
              },
            });

            wDesktop.autoResizeInput();
            const borderBoxHeightTwoLines = chatInputRef.style.height;

            wDesktop.openChat();
            const focusedOnDesktopOpen = focusLog[focusLog.length - 1];

            wDesktop.closeChat(false);
            const focusedOnModalClose = focusLog[focusLog.length - 1];

            wDesktop.closeChat(true);
            const focusedOnExplicitClose = focusLog[focusLog.length - 1];

            const { widget: wMobile } = makeWidget({
              document: desktopDoc,
              window: {
                htmx: null,
                matchMedia: () => ({ matches: false }),
              },
              refs: {
                msgContainer: { scrollTop: 0, scrollHeight: 400, clientHeight: 400 },
                chatInput: {
                  style: { height: '' },
                  scrollHeight: 44,
                  disabled: false,
                  focus: () => { focusLog.push('mobile-input'); },
                },
                chatDialog: { focus: () => { focusLog.push('mobile-dialog'); } },
              },
            });
            wMobile.openChat();
            const focusedOnMobileOpen = focusLog[focusLog.length - 1];

            wDesktop.open = true;
            wDesktop.input = 'Тест переривання';
            const streamPromise = wDesktop.sendMessage();
            await new Promise(r => setImmediate(r));
            msgContainerRef.scrollTop = 0;
            wDesktop.handleMessagesScroll();
            wDesktop.hasUnreadBelow = false;
            wDesktop.stopStreaming();
            const focusedAfterStop = focusLog[focusLog.length - 1];
            if (rejectReadAsTypeError) rejectReadAsTypeError();
            await streamPromise;
            const errorBubbleAfterTypeErrorAbort = wDesktop.messages.some(m => Boolean(m.error));
            const unreadFalselySetOnAbort = wDesktop.hasUnreadBelow;

            wDesktop.isNearBottom = false;
            wDesktop.hasUnreadBelow = true;
            msgContainerRef.clientHeight = 566;
            msgContainerRef.scrollTop = 0;
            wDesktop.toggleExpanded();
            const nearAfterExpandResize = wDesktop.isNearBottom;
            const unreadAfterExpandResize = wDesktop.hasUnreadBelow;
            wDesktop.handleDialogTransitionEnd({
              target: chatDialogRef,
              propertyName: 'height',
            });
            const resizeTimersRemainingAfterTransition = desktopTimers.size;

            msgContainerRef.scrollHeight = 900;
            msgContainerRef.clientHeight = 420;
            msgContainerRef.scrollTop = 480;
            wDesktop.isNearBottom = true;
            wDesktop.toggleExpanded();
            const anchoredBottomAfterCollapse = msgContainerRef.scrollTop === 900;

            wDesktop.input = 'Незавершена чернетка\\nРядок 2';
            await wDesktop.resetChat();
            const draftClearedAfterReset = wDesktop.input === '';

            const encoder = new TextEncoder();
            const { widget: wDoneOnly } = makeWidget({
              fetchImpl: async (url) => {
                if (url === '/support/chat/stream/') {
                  const chunks = [
                    'data: ' + JSON.stringify({ token: 'Привіт' }) + '\\n\\n',
                    'data: ' + JSON.stringify({ done: true }) + '\\n\\n',
                  ];
                  let idx = 0;
                  return {
                    ok: true,
                    status: 200,
                    body: {
                      getReader: () => ({
                        read: async () => {
                          if (idx === 1) {
                            wDoneOnly.isNearBottom = false;
                            wDoneOnly.hasUnreadBelow = false;
                          }
                          if (idx >= chunks.length) return { done: true, value: undefined };
                          return { done: false, value: encoder.encode(chunks[idx++]) };
                        },
                      }),
                    },
                  };
                }
                throw new Error('Unexpected fetch: ' + url);
              },
            });
            wDoneOnly.input = 'Привіт';
            await wDoneOnly.sendMessage();
            const doneOnlyDidNotTriggerUnread = !wDoneOnly.hasUnreadBelow;

            process.stdout.write(JSON.stringify({
              borderBoxHeightTwoLines,
              focusedOnDesktopOpen,
              focusedOnModalClose,
              focusedOnExplicitClose,
              focusedOnMobileOpen,
              focusedAfterStop,
              readerCancelCount,
              errorBubbleAfterTypeErrorAbort,
              unreadFalselySetOnAbort,
              nearAfterExpandResize,
              unreadAfterExpandResize,
              resizeTimersRemainingAfterTransition,
              anchoredBottomAfterCollapse,
              draftClearedAfterReset,
              doneOnlyDidNotTriggerUnread,
            }));
            """
        )

        self.assertEqual(result['borderBoxHeightTwoLines'], '62px')
        self.assertEqual(result['focusedOnDesktopOpen'], 'input')
        self.assertEqual(result['focusedOnModalClose'], 'input')
        self.assertEqual(result['focusedOnExplicitClose'], 'toggle')
        self.assertEqual(result['focusedOnMobileOpen'], 'mobile-dialog')
        self.assertEqual(result['focusedAfterStop'], 'input')
        self.assertGreaterEqual(result['readerCancelCount'], 1)
        self.assertFalse(result['errorBubbleAfterTypeErrorAbort'])
        self.assertFalse(result['unreadFalselySetOnAbort'])
        self.assertTrue(result['nearAfterExpandResize'])
        self.assertFalse(result['unreadAfterExpandResize'])
        self.assertEqual(result['resizeTimersRemainingAfterTransition'], 0)
        self.assertTrue(result['anchoredBottomAfterCollapse'])
        self.assertTrue(result['draftClearedAfterReset'])
        self.assertTrue(result['doneOnlyDidNotTriggerUnread'])

    def test_ac35_local_tailwind_css_rebuilt_csp_nonce_and_markdown_xss_preserved(self) -> None:
        tailwind_css = (
            Path(settings.BASE_DIR) / 'static' / 'css' / 'tailwind.css'
        ).read_text(encoding='utf-8')

        required_utilities = (
            'chat-auto-textarea',
            'field-sizing:content',
            r'sm\:w-\[420px\]',
            r'sm\:h-\[600px\]',
            r'sm\:w-\[560px\]',
            r'sm\:h-\[78svh\]',
            r'h-\[85svh\]',
            r'max-h-\[112px\]',
            'inset-x-2',
            'bottom-2',
            'flex-nowrap',
            'resize-none',
            'select-text',
            r'sm\:min-h-\[34px\]',
            r'sm\:hidden',
            r'focus-visible\:outline-2',
            r'focus-visible\:outline-db-crust-dark',
        )
        for utility in required_utilities:
            self.assertIn(utility, tailwind_css, f'Missing compiled CSS utility: {utility}')

        for forbidden_cdn in (
            'cdn.tailwindcss.com',
            'unpkg.com',
            'cdnjs.cloudflare.com',
            'cdn.jsdelivr.net',
            'fonts.googleapis.com',
            'fonts.gstatic.com',
        ):
            self.assertNotIn(forbidden_cdn, tailwind_css)
            self.assertNotIn(forbidden_cdn, self.rendered)

        script_tags = re.findall(r'<script\b([^>]*)>', self.rendered, re.IGNORECASE)
        self.assertGreaterEqual(len(script_tags), 1)
        for attrs in script_tags:
            self.assertIn(f'nonce="{self.csp_nonce}"', attrs)

        response = Client().get('/menu/')
        self.assertEqual(response.status_code, 200)
        csp_header = response.headers.get('Content-Security-Policy', '')
        nonce_match = re.search(r"'nonce-([^']+)'", csp_header)
        self.assertIsNotNone(nonce_match)
        header_nonce = nonce_match.group(1)
        page_html = response.content.decode('utf-8')
        inline_scripts = re.findall(
            r'<script\b(?![^>]*\bsrc=)([^>]*)>',
            page_html,
            re.IGNORECASE,
        )
        self.assertGreaterEqual(len(inline_scripts), 1)
        for attrs in inline_scripts:
            self.assertIn(f'nonce="{header_nonce}"', attrs)

        xss_probe = subprocess.run(  # noqa: S603
            [
                self.node_bin,
                '-e',
                f"""
                const fn = {self.format_markdown_fn};
                process.stdout.write(JSON.stringify({{
                  script: fn('<script>alert(1)</script>'),
                  jsLink: fn('[click](javascript:alert(1))'),
                  boldAndLink: fn('**Бургер** [Меню](/menu/)'),
                }}));
                """,
            ],
            capture_output=True,
            text=True,
            encoding='utf-8',
            check=True,
        )
        xss_out = json.loads(xss_probe.stdout)
        self.assertNotIn('<script>', xss_out['script'])
        self.assertNotIn('<a', xss_out['jsLink'])
        self.assertIn('<strong>Бургер</strong>', xss_out['boldAndLink'])
        self.assertIn('href="/menu/"', xss_out['boldAndLink'])
