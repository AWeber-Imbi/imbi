import json
import types
from unittest import mock

from slackwright import forms, inflight

from apps.slackbot.tests import helpers
from imbi.common import external_mcp, models
from imbi.common.llm import resolve as llm_resolve
from imbi.common.prompts import system as prompt_system
from imbi.slackbot import identity, settings, slack_handler


class Resp(dict):
    """A Slack response that supports both ``r['x']`` and ``r.data['x']``."""

    @property
    def data(self):
        return self


class Pages:
    """A paged Slack response, iterated with ``async for`` like the SDK's."""

    def __init__(self, pages) -> None:
        self._pages = pages

    async def __aiter__(self):
        for page in self._pages:
            yield page


class FakeSlackClient:
    def __init__(self, replies=None, replies_error=False) -> None:
        self._replies = replies or []
        self._error = replies_error
        self.posts: list = []
        self.updates: list = []
        self.deletes: list = []
        self.reactions: list = []

    async def conversations_replies(self, channel, ts, limit=None):
        if self._error:
            raise RuntimeError('nope')
        return Pages([Resp(messages=list(self._replies))])

    async def users_info(self, user):
        return Resp(user={'profile': {'display_name': user}})

    async def chat_postMessage(
        self,
        channel,
        thread_ts=None,
        text=None,
        markdown_text=None,
        blocks=None,
    ):
        self.posts.append(
            {
                'text': text,
                'markdown_text': markdown_text,
                'blocks': blocks,
                'thread_ts': thread_ts,
            }
        )
        return Resp(ts=f'ts{len(self.posts)}')

    async def chat_update(self, channel, ts, text=None, **_kw):
        self.updates.append({'ts': ts, 'text': text})
        return Resp(ts=ts)

    async def chat_delete(self, channel, ts):
        self.deletes.append(ts)

    async def reactions_add(self, channel, timestamp, name):
        self.reactions.append(('add', name))

    async def reactions_remove(self, channel, timestamp, name):
        self.reactions.append(('remove', name))


class FakeManager:
    def get_tools(self) -> list:
        return [{'name': 'list'}]

    def get_tool_names(self) -> list:
        return ['list']


CREATE_TICKET = 'create_ticket_api_organizations__org_slug__tickets__post'


class FakeTaskApi(FakeManager):
    """The task create tool, with the API's idempotency behavior."""

    def __init__(self) -> None:
        self.tasks: dict[str, dict] = {}
        self.calls: list = []

    def get_tools(self) -> list:
        return [{'name': CREATE_TICKET}]

    def get_tool_names(self) -> list:
        return [CREATE_TICKET]

    async def execute_tool(self, name, tool_input, token):
        if name not in self.get_tool_names():
            raise AssertionError(f'unknown tool {name!r}')
        self.calls.append((name, tool_input, token))
        key = tool_input['idempotency_key']
        if key not in self.tasks:
            self.tasks[key] = {'short_id': f'T-{len(self.tasks) + 1}'}
        return json.dumps(self.tasks[key]), False


class FakeModel:
    """Asks for one task, then links the task that the tool returned."""

    def __init__(self) -> None:
        self.messages = self

    async def create(self, **kwargs):
        last = kwargs['messages'][-1]['content']
        if isinstance(last, list) and last[0].get('type') == 'tool_result':
            task = json.loads(last[0]['content'])
            link = f'<https://imbi/tickets/eng/{task["short_id"]}|T>'
            return types.SimpleNamespace(
                content=[types.SimpleNamespace(type='text', text=link)],
                stop_reason='end_turn',
            )
        tool_use = types.SimpleNamespace(
            type='tool_use',
            id='t1',
            name=CREATE_TICKET,
            input={
                'org_slug': 'eng',
                'agent_slug': 'mender',
                'title': 'Fix the build',
                'description': 'The thread says the build fails.',
            },
        )
        return types.SimpleNamespace(
            content=[tool_use], stop_reason='tool_use'
        )


class LoadThreadTests(helpers.TestCase):
    async def test_fallback_on_error(self) -> None:
        fallback = {'user': 'U1', 'text': 'hi'}
        client = FakeSlackClient(replies_error=True)
        result = await slack_handler._load_thread(client, 'C', '1', fallback)
        self.assertEqual([fallback], result)


class FakeApp:
    def __init__(self, token: str) -> None:
        self.token = token
        self.handlers: dict = {}
        self.client = mock.AsyncMock()
        self.client.retry_handlers = []
        self.client.auth_test = mock.AsyncMock(
            return_value={'user_id': 'BOT', 'bot_id': 'B_IMBI'}
        )

    def event(self, name: str):
        def deco(fn):
            self.handlers[name] = fn
            return fn

        return deco

    action = event
    view = event
    command = event
    options = event


class FakeHandler:
    def __init__(self, app, token: str) -> None:
        self.app = app
        self.token = token
        self.connected = False
        self.closed = False

    async def connect_async(self) -> None:
        self.connected = True

    async def close_async(self) -> None:
        self.closed = True


class InitializeTests(helpers.TestCase):
    def setUp(self) -> None:
        super().setUp()
        settings._slackbot_settings = None
        slack_handler._app = None
        slack_handler._handler = None
        slack_handler._bot_user_id = None

    async def asyncTearDown(self) -> None:
        await slack_handler.aclose()
        settings._slackbot_settings = None
        await super().asyncTearDown()

    @staticmethod
    def _patch_settings(*, enabled, bot_token, app_token):
        # A stub avoids the developer's local .env (read directly by
        # pydantic-settings) leaking real tokens into token-gating tests.
        stub = mock.Mock(
            enabled=enabled,
            slack_bot_token=bot_token,
            slack_app_token=app_token,
        )
        return mock.patch.object(
            slack_handler.settings,
            'get_slackbot_settings',
            return_value=stub,
        )

    async def test_disabled_does_not_connect(self) -> None:
        with self._patch_settings(enabled=False, bot_token='', app_token=''):
            await slack_handler.initialize()
        self.assertIsNone(slack_handler._handler)

    async def test_enabled_without_tokens(self) -> None:
        with self._patch_settings(enabled=True, bot_token='', app_token=''):
            await slack_handler.initialize()
        self.assertIsNone(slack_handler._handler)

    async def test_connects_and_dispatches(self) -> None:
        with (
            self._patch_settings(
                enabled=True, bot_token='xoxb', app_token='xapp'
            ),
            mock.patch.object(slack_handler, 'AsyncApp', FakeApp),
            mock.patch.object(
                slack_handler, 'AsyncSocketModeHandler', FakeHandler
            ),
            mock.patch.object(
                slack_handler.valkey, 'get_client', return_value=FakeValkey()
            ),
        ):
            await slack_handler.initialize()
            self.assertIn(forms.CALLBACK_ID, slack_handler._app.handlers)
            self.assertIsNotNone(slack_handler._forms)
            self.assertEqual('BOT', slack_handler._bot_user_id)
            self.assertEqual('B_IMBI', slack_handler._bot_id)
            self.assertTrue(slack_handler._handler.connected)

            app = slack_handler._app
            handlers = slack_handler.builtin_async_handlers
            self.assertIsInstance(
                app.client.retry_handlers[-1],
                handlers.AsyncRateLimitErrorRetryHandler,
            )
            client = mock.AsyncMock()
            with mock.patch.object(
                slack_handler, 'handle_event', new=mock.AsyncMock()
            ) as handle:
                await app.handlers['app_mention']({'user': 'U1'}, client)
                self.assertEqual(1, handle.await_count)

                await app.handlers['message'](
                    {'channel_type': 'channel'}, client
                )
                await app.handlers['message'](
                    {'channel_type': 'im', 'bot_id': 'B1'}, client
                )
                await app.handlers['message'](
                    {'channel_type': 'im', 'user': 'U1'}, client
                )
                # Only the clean DM dispatched (plus the mention).
                self.assertEqual(2, handle.await_count)
                # A reply in a handoff thread is a ticket comment.
                reply = {'channel_type': 'im', 'user': 'U1', 'ts': '2'}
                with mock.patch.object(
                    slack_handler.handoffs,
                    'reply',
                    new=mock.AsyncMock(return_value=True),
                ) as comment:
                    await app.handlers['message'](reply, client)
                comment.assert_awaited_once_with(client, reply)
                self.assertEqual(2, handle.await_count)
                # In a code channel a message is a reply to the ticket,
                # and a mention does not start an assistant turn.
                said = {'channel_type': 'group', 'channel': 'C1', 'user': 'U1'}
                with (
                    mock.patch.object(
                        slack_handler.code_channels,
                        'reply',
                        new=mock.AsyncMock(return_value=True),
                    ) as replied,
                    mock.patch.object(
                        slack_handler.code_channels,
                        'ticket_of',
                        new=mock.AsyncMock(return_value=('acme', 'T-1')),
                    ),
                    mock.patch.object(
                        slack_handler.code_channels,
                        'is_code_channel',
                        new=mock.AsyncMock(return_value=True),
                    ),
                ):
                    await app.handlers['message'](said, client)
                    await app.handlers['app_mention'](said, client)
                replied.assert_awaited_once_with(client, said)
                self.assertEqual(2, handle.await_count)

            handler = slack_handler._handler
            await slack_handler.aclose()
            self.assertTrue(handler.closed)
            self.assertIsNone(slack_handler._handler)
            self.assertIsNone(slack_handler._forms)

    async def test_a_thread_reply_for_the_bot_starts_a_turn(self) -> None:
        # A reply in a channel that is not a code channel goes to the
        # follow-up decision.
        with (
            self._patch_settings(
                enabled=True, bot_token='xoxb', app_token='xapp'
            ),
            mock.patch.object(slack_handler, 'AsyncApp', FakeApp),
            mock.patch.object(
                slack_handler, 'AsyncSocketModeHandler', FakeHandler
            ),
            mock.patch.object(
                slack_handler.valkey, 'get_client', return_value=FakeValkey()
            ),
        ):
            await slack_handler.initialize()
        said = {'channel_type': 'channel', 'channel': 'C1', 'user': 'U1'}
        client = mock.AsyncMock()
        for for_bot, turns in ((False, 0), (True, 1)):
            with (
                mock.patch.object(
                    slack_handler, 'handle_event', new=mock.AsyncMock()
                ) as handle,
                mock.patch.object(
                    slack_handler.code_channels,
                    'reply',
                    new=mock.AsyncMock(return_value=False),
                ),
                mock.patch.object(
                    slack_handler.followups,
                    'is_for_bot',
                    new=mock.AsyncMock(return_value=for_bot),
                ) as decided,
            ):
                await slack_handler._app.handlers['message'](said, client)
            decided.assert_awaited_once_with(client, said, 'BOT', 'B_IMBI')
            self.assertEqual(turns, handle.await_count)


class FakeValkey(mock.MagicMock):
    """A Valkey client that finds no code channel."""

    async def get(self, _key: str) -> None:
        return None


class HandleEventTests(helpers.TestCase):
    def setUp(self) -> None:
        super().setUp()
        settings._slackbot_settings = None
        inflight.reset()
        system_prompt_patch = mock.patch.object(
            slack_handler.system_prompt,
            'build_system_prompt',
            new=mock.AsyncMock(
                return_value=prompt_system.SystemPrompt(
                    text='sys', source='fallback'
                )
            ),
        )
        manager_patch = mock.patch.object(
            slack_handler.mcp, 'get_manager', return_value=FakeManager()
        )
        mint_patch = mock.patch.object(
            slack_handler.identity, 'mint_token', return_value='tok'
        )
        external_patch = mock.patch.object(
            slack_handler.external_mcp,
            'get_manager',
            mock.AsyncMock(
                return_value=external_mcp.ExternalMCPManager('org-1')
            ),
        )
        # The model client of each turn (imbi-api, #1046).
        self.model = FakeModel()
        client_patch = mock.patch.object(
            slack_handler.client, 'client_for', return_value=self.model
        )
        self.mark_active = mock.AsyncMock()
        mark_patch = mock.patch.object(
            slack_handler.followups, 'mark_active', new=self.mark_active
        )
        self.clear_active = mock.AsyncMock()
        clear_patch = mock.patch.object(
            slack_handler.followups, 'clear_active', new=self.clear_active
        )
        self._patches = [
            system_prompt_patch,
            manager_patch,
            mint_patch,
            external_patch,
            client_patch,
            mark_patch,
            clear_patch,
        ]
        for patch in self._patches:
            patch.start()

    def tearDown(self) -> None:
        for patch in self._patches:
            patch.stop()
        settings._slackbot_settings = None
        inflight.reset()
        super().tearDown()

    async def test_happy_path_renders_answer(self) -> None:
        user = identity.ImbiUser('ada@example.com', 'Ada', 'acme', 'org-1')
        event = {'channel': 'C', 'ts': '1', 'user': 'U1', 'text': '<@BOT> hi'}
        client = FakeSlackClient(replies=[])
        with (
            mock.patch.object(
                slack_handler.identity,
                'resolve',
                new=mock.AsyncMock(return_value=user),
            ),
            mock.patch.object(
                slack_handler.agent,
                'run_turn',
                new=mock.AsyncMock(return_value='the answer'),
            ),
        ):
            await slack_handler.handle_event(event, client, bot_user_id='BOT')
        # The answer is rendered through the Markdown sender (markdown_text),
        # the status reaction is added then removed, and the status message
        # is posted then deleted.
        self.assertEqual('the answer', client.posts[-1]['markdown_text'])
        self.assertEqual('1', client.posts[-1]['thread_ts'])
        self.assertEqual(
            [('add', mock.ANY), ('remove', mock.ANY)], client.reactions
        )
        self.assertEqual(1, len(client.deletes))
        # A channel thread with a turn is active for follow-ups.
        self.mark_active.assert_awaited_once_with('C', '1')

    async def test_a_direct_message_is_not_marked_active(self) -> None:
        event = {'channel': 'D', 'ts': '1', 'user': 'U1', 'channel_type': 'im'}
        with mock.patch.object(
            slack_handler.identity,
            'resolve',
            new=mock.AsyncMock(return_value=None),
        ):
            await slack_handler.handle_event(
                event, FakeSlackClient(replies=[]), bot_user_id='BOT'
            )
        self.mark_active.assert_not_awaited()

    async def test_a_failed_turn_clears_the_active_mark(self) -> None:
        event = {'channel': 'C', 'ts': '1', 'user': 'U1', 'text': '<@BOT> hi'}
        with (
            mock.patch.object(
                slack_handler.identity,
                'resolve',
                new=mock.AsyncMock(side_effect=RuntimeError('down')),
            ),
            self.assertRaises(RuntimeError),
        ):
            await slack_handler.handle_event(
                event, FakeSlackClient(replies=[]), bot_user_id='BOT'
            )
        self.mark_active.assert_awaited_once_with('C', '1')
        self.clear_active.assert_awaited_once_with('C', '1')

    async def _run_turn_in_channel(
        self, run_turn: mock.AsyncMock
    ) -> FakeSlackClient:
        user = identity.ImbiUser('ada@example.com', 'Ada', 'acme', 'org-1')
        event = {'channel': 'C', 'ts': '1', 'user': 'U1', 'text': '<@BOT> hi'}
        client = FakeSlackClient(replies=[])
        with (
            mock.patch.object(
                slack_handler.identity,
                'resolve',
                new=mock.AsyncMock(return_value=user),
            ),
            mock.patch.object(slack_handler.agent, 'run_turn', new=run_turn),
        ):
            await slack_handler.handle_event(event, client, bot_user_id='BOT')
        return client

    async def test_a_handled_turn_error_clears_the_active_mark(self) -> None:
        client = await self._run_turn_in_channel(
            mock.AsyncMock(side_effect=RuntimeError('down'))
        )
        self.assertEqual(
            slack_handler._ERROR_MESSAGE, client.posts[-1]['markdown_text']
        )
        self.clear_active.assert_awaited_once_with('C', '1')

    async def test_a_tool_posted_answer_keeps_the_active_mark(self) -> None:
        await self._run_turn_in_channel(mock.AsyncMock(return_value=''))
        self.mark_active.assert_awaited_once_with('C', '1')
        self.clear_active.assert_not_awaited()

    async def _submit_form(self, answerer: str):
        """Submit form F1, which U1 asked for, as ``answerer``."""
        user = identity.ImbiUser('ada@example.com', 'Ada', 'acme', 'org-1')
        client = FakeSlackClient(
            replies=[{'user': 'U1', 'ts': '1', 'text': '<@BOT> plan it'}]
        )
        spec = forms.FormSpec.model_validate(
            {
                'title': 'Deploy window',
                'fields': [{'type': 'text', 'id': 'day', 'label': 'Day'}],
            }
        )
        store = forms.MemoryFormStore()
        await store.put(
            forms.FormRecord(
                form_id='F1',
                spec=spec,
                channel_id='C',
                thread_ts='1',
                requester='U1',
                created_at=0.0,
            ),
            60,
        )
        submission = forms.Submission(
            form_id='F1',
            spec=spec,
            values={'day': 'Monday'},
            user_id=answerer,
            channel_id='C',
            thread_ts='1',
        )
        resolve = mock.AsyncMock(return_value=user)
        run_turn = mock.AsyncMock(return_value='Booked Monday.')
        with (
            mock.patch.object(
                slack_handler, '_app', types.SimpleNamespace(client=client)
            ),
            mock.patch.object(slack_handler, '_form_store', store),
            mock.patch.object(slack_handler, '_bot_user_id', 'BOT'),
            mock.patch.object(slack_handler.identity, 'resolve', new=resolve),
            mock.patch.object(slack_handler.agent, 'run_turn', new=run_turn),
        ):
            await slack_handler._on_submit(submission)
        return client, resolve, run_turn

    async def test_requester_answers_run_a_turn_in_the_thread(self) -> None:
        client, resolve, run_turn = await self._submit_form('U1')
        self.assertEqual('U1', resolve.await_args.args[1])
        kwargs = run_turn.await_args.kwargs
        last = json.dumps(kwargs['messages'][-1])
        self.assertIn('Deploy window', last)
        self.assertIn('Monday', last)
        self.assertEqual('slack:C:F1', kwargs['idempotency_prefix'])
        self.assertEqual('Booked Monday.', client.posts[-1]['markdown_text'])
        self.assertEqual('1', client.posts[-1]['thread_ts'])

    async def test_other_users_answers_start_no_turn(self) -> None:
        client, resolve, run_turn = await self._submit_form('U2')
        resolve.assert_not_awaited()
        run_turn.assert_not_awaited()
        self.assertIn('Only <@U1>', client.posts[-1]['text'])
        self.assertEqual('1', client.posts[-1]['thread_ts'])

    async def test_answer_cannot_broadcast(self) -> None:
        user = identity.ImbiUser('ada@example.com', 'Ada', 'acme', 'org-1')
        event = {'channel': 'C', 'ts': '1', 'user': 'U1', 'text': '<@BOT> hi'}
        client = FakeSlackClient(replies=[])
        with (
            mock.patch.object(
                slack_handler.identity,
                'resolve',
                new=mock.AsyncMock(return_value=user),
            ),
            mock.patch.object(
                slack_handler.agent,
                'run_turn',
                new=mock.AsyncMock(return_value='<!here> deploy is done'),
            ),
        ):
            await slack_handler.handle_event(event, client, bot_user_id='BOT')
        self.assertEqual(
            '<\u200b!here> deploy is done', client.posts[-1]['markdown_text']
        )

    async def test_prompt_settings_reach_run_turn(self) -> None:
        user = identity.ImbiUser('ada@example.com', 'Ada', 'acme', 'org-1')
        event = {'channel': 'C', 'ts': '1', 'user': 'U1', 'text': '<@BOT> hi'}
        prompt = prompt_system.SystemPrompt(
            text='cms text',
            source='cms',
            model_id='claude-opus-5-5',
            max_tokens=2048,
            temperature=0.3,
        )
        run_turn = mock.AsyncMock(return_value='ok')
        with (
            mock.patch.object(
                slack_handler.identity,
                'resolve',
                new=mock.AsyncMock(return_value=user),
            ),
            mock.patch.object(
                slack_handler.system_prompt,
                'build_system_prompt',
                new=mock.AsyncMock(return_value=prompt),
            ),
            mock.patch.object(slack_handler.agent, 'run_turn', new=run_turn),
        ):
            await slack_handler.handle_event(
                event, FakeSlackClient(replies=[]), bot_user_id='BOT'
            )
        kwargs = run_turn.await_args.kwargs
        self.assertEqual(kwargs['system'], 'cms text')
        self.assertEqual(kwargs['model'], 'claude-opus-5-5')
        self.assertEqual(kwargs['max_tokens'], 2048)
        self.assertEqual(kwargs['temperature'], 0.3)

    async def _model_for(
        self,
        prompt_model: str | None,
        default: object,
        configured: prompt_system.ConsumerModel | None = None,
    ) -> tuple[mock.AsyncMock, FakeSlackClient]:
        """Run a turn with ``prompt_model`` from the prompt version,
        ``default`` from :func:`prompt_system.default_model`, and
        ``configured`` from :func:`prompt_system.request_model`."""
        user = identity.ImbiUser('ada@example.com', 'Ada', 'acme', 'org-1')
        event = {'channel': 'C', 'ts': '1', 'user': 'U1', 'text': '<@BOT> hi'}
        prompt = prompt_system.SystemPrompt(
            text='cms text',
            source='cms',
            model_id=prompt_model,
            ai_model_id=None if prompt_model is None else 'aim-p',
        )
        kwargs: dict[str, object] = (
            {'side_effect': default}
            if isinstance(default, BaseException)
            else {'return_value': default}
        )
        run_turn = mock.AsyncMock(return_value='ok')
        client = FakeSlackClient(replies=[])
        with (
            mock.patch.object(
                slack_handler.identity,
                'resolve',
                new=mock.AsyncMock(return_value=user),
            ),
            mock.patch.object(
                slack_handler.system_prompt,
                'build_system_prompt',
                new=mock.AsyncMock(return_value=prompt),
            ),
            mock.patch.object(
                slack_handler.system,
                'default_model',
                new=mock.AsyncMock(**kwargs),
            ) as default_model,
            mock.patch.object(
                slack_handler.system,
                'request_model',
                new=mock.AsyncMock(return_value=configured),
            ) as request_model,
            mock.patch.object(
                slack_handler.identity,
                'get_graph',
                return_value=mock.AsyncMock(),
            ),
            mock.patch.object(slack_handler.agent, 'run_turn', new=run_turn),
        ):
            await slack_handler.handle_event(event, client, bot_user_id='BOT')
        if prompt_model is None:
            # Only the organization of the Slack workspace (#1027).
            default_model.assert_awaited_once_with(
                mock.ANY, 'ada@example.com', admin=False, org_id='org-1'
            )
        if prompt_model is None and default is None:
            # The configured model gets the checks of the catalog.
            request_model.assert_awaited_once_with(
                mock.ANY,
                'ada@example.com',
                settings.get_slackbot_settings().model,
                admin=False,
                org_id='org-1',
            )
        return run_turn, client

    async def test_model_order(self) -> None:
        # The prompt version, then the organization default, then the
        # configured model (ADR 0018).
        configured = settings.get_slackbot_settings().model
        default = prompt_system.ConsumerModel('claude-org', 'aim-org')
        cataloged = prompt_system.ConsumerModel(configured, 'aim-conf')
        for prompt_model, found, in_catalog, expected, ai_model_id in (
            ('claude-opus-5-5', default, None, 'claude-opus-5-5', 'aim-p'),
            (None, default, None, 'claude-org', 'aim-org'),
            # The configured model is absent from the catalog: the
            # environment level of imbi-api.
            (None, None, None, configured, None),
            # The configured model is in the catalog.
            (None, None, cataloged, configured, 'aim-conf'),
        ):
            with (
                self.subTest(expected=expected),
                mock.patch.object(
                    slack_handler.client, 'client_for'
                ) as client_for,
            ):
                run_turn, _ = await self._model_for(
                    prompt_model, found, in_catalog
                )
                kwargs = run_turn.await_args.kwargs
                self.assertEqual(kwargs['model'], expected)
                self.assertIs(kwargs['api_client'], client_for.return_value)
                # The call names the workspace org and the catalog row.
                client_for.assert_called_once_with(
                    'ada@example.com', 'acme', ai_model_id
                )

    async def test_unusable_default_is_an_error(self) -> None:
        error = llm_resolve.ModelUnusable(
            'spend_cap', 'opus', "AI model 'opus' reached its spend cap"
        )
        run_turn, client = await self._model_for(None, error)
        run_turn.assert_not_awaited()
        # The user gets the reason, not the generic error.
        self.assertIn(
            "AI model 'opus' reached its spend cap",
            client.posts[-1]['markdown_text'],
        )

    async def test_skills_reach_prompt_and_tools(self) -> None:
        user = identity.ImbiUser('ada@example.com', 'Ada', 'acme', 'org-1')
        event = {'channel': 'C', 'ts': '1', 'user': 'U1', 'text': '<@BOT> hi'}
        skill = models.Prompt(
            name='Triage', slug='triage', namespace='imbi-skills'
        )
        run_turn = mock.AsyncMock(return_value='ok')
        with (
            mock.patch.object(
                slack_handler.identity,
                'resolve',
                new=mock.AsyncMock(return_value=user),
            ),
            mock.patch.object(
                slack_handler.skills,
                'list_skills',
                new=mock.AsyncMock(return_value=[skill]),
            ),
            mock.patch.object(slack_handler.agent, 'run_turn', new=run_turn),
        ):
            await slack_handler.handle_event(
                event, FakeSlackClient(replies=[]), bot_user_id='BOT'
            )
        build = slack_handler.system_prompt.build_system_prompt
        names, skill_list = build.await_args.args[1:]
        self.assertEqual([skill], skill_list)
        self.assertIn('skill_invoke', names)
        tools = run_turn.await_args.kwargs['tools']
        self.assertIn('skill_invoke', [tool['name'] for tool in tools])

    async def test_run_turn_failure_posts_fallback(self) -> None:
        user = identity.ImbiUser('ada@example.com', 'Ada', 'acme', 'org-1')
        event = {'channel': 'C', 'ts': '1', 'user': 'U1', 'text': '<@BOT> hi'}
        client = FakeSlackClient(replies=[])
        with (
            mock.patch.object(
                slack_handler.identity,
                'resolve',
                new=mock.AsyncMock(return_value=user),
            ),
            mock.patch.object(
                slack_handler.agent,
                'run_turn',
                new=mock.AsyncMock(side_effect=RuntimeError('boom')),
            ),
        ):
            await slack_handler.handle_event(event, client, bot_user_id='BOT')
        self.assertIn(
            'something went wrong', client.posts[-1]['markdown_text']
        )
        # Status message is still cleaned up on failure.
        self.assertEqual(1, len(client.deletes))
        self.assertIn(('remove', mock.ANY), client.reactions)

    async def test_progress_updates_disabled(self) -> None:
        user = identity.ImbiUser('ada@example.com', 'Ada', 'acme', 'org-1')
        event = {'channel': 'C', 'ts': '1', 'user': 'U1', 'text': '<@BOT> hi'}
        client = FakeSlackClient(replies=[])
        with (
            self.override_environment(IMBI_SLACKBOT_PROGRESS_UPDATES='false'),
            mock.patch.object(
                slack_handler.identity,
                'resolve',
                new=mock.AsyncMock(return_value=user),
            ),
            mock.patch.object(
                slack_handler.agent,
                'run_turn',
                new=mock.AsyncMock(return_value='the answer'),
            ),
        ):
            settings._slackbot_settings = None
            await slack_handler.handle_event(event, client, bot_user_id='BOT')
        self.assertEqual([], client.reactions)
        self.assertEqual([], client.deletes)
        self.assertEqual('the answer', client.posts[-1]['markdown_text'])

    async def test_unknown_user(self) -> None:
        event = {'channel': 'C', 'ts': '1', 'user': 'U1', 'text': 'hi'}
        client = FakeSlackClient(replies=[])
        with mock.patch.object(
            slack_handler.identity,
            'resolve',
            new=mock.AsyncMock(return_value=None),
        ):
            await slack_handler.handle_event(event, client, bot_user_id='BOT')
        self.assertIn('match your Slack account', client.posts[-1]['text'])

    async def test_empty_messages(self) -> None:
        user = identity.ImbiUser('ada@example.com', 'Ada', 'acme', 'org-1')
        event = {'channel': 'C', 'ts': '1', 'user': 'U1', 'text': '<@BOT>'}
        # Thread holds only a bot message -> drops to empty history. It
        # has the event's ts, so the event is not added again.
        client = FakeSlackClient(
            replies=[{'user': 'BOT', 'text': 'hello', 'ts': '1'}]
        )
        with mock.patch.object(
            slack_handler.identity,
            'resolve',
            new=mock.AsyncMock(return_value=user),
        ):
            await slack_handler.handle_event(event, client, bot_user_id='BOT')
        self.assertIn('Ask me anything', client.posts[-1]['text'])

    async def test_missing_fields_ignored(self) -> None:
        client = FakeSlackClient(replies=[])
        await slack_handler.handle_event({}, client, bot_user_id='BOT')
        self.assertEqual([], client.posts)

    async def test_mention_creates_one_task_per_delivery(self) -> None:
        user = identity.ImbiUser('ada@example.com', 'Ada', 'acme', 'org-1')
        event = {
            'channel': 'C1',
            'ts': '1.5',
            'user': 'U1',
            'text': '<@BOT> make a task for mender',
        }
        api = FakeTaskApi()
        with (
            mock.patch.object(
                slack_handler.identity,
                'resolve',
                new=mock.AsyncMock(return_value=user),
            ),
            mock.patch.object(
                slack_handler.mcp, 'get_manager', return_value=api
            ),
        ):
            first = FakeSlackClient(replies=[])
            await slack_handler.handle_event(event, first, bot_user_id='BOT')
            # Slack delivers the same event again.
            again = FakeSlackClient(replies=[])
            await slack_handler.handle_event(event, again, bot_user_id='BOT')
        self.assertEqual(['slack:C1:1.5:mender:1'], list(api.tasks))
        self.assertEqual(2, len(api.calls))
        self.assertEqual('tok', api.calls[0][2])
        for client in (first, again):
            self.assertIn(
                'https://imbi/tickets/eng/T-1',
                client.posts[-1]['markdown_text'],
            )
            self.assertEqual('1.5', client.posts[-1]['thread_ts'])

    async def test_own_bot_events_are_ignored(self) -> None:
        resolve = mock.AsyncMock()
        events = [
            {'channel': 'C', 'ts': '1', 'user': 'BOT', 'text': '<@BOT>'},
            {
                'channel': 'C',
                'ts': '2',
                'user': 'U9',
                'bot_id': 'B_IMBI',
                'text': '<@BOT>',
            },
        ]
        client = FakeSlackClient(replies=[])
        with mock.patch.object(slack_handler.identity, 'resolve', new=resolve):
            for event in events:
                await slack_handler.handle_event(
                    event, client, bot_user_id='BOT', bot_id='B_IMBI'
                )
        resolve.assert_not_awaited()
        self.assertEqual([], client.posts)
        self.assertEqual([], client.reactions)

    async def test_other_bot_gets_unmapped_reply(self) -> None:
        event = {
            'channel': 'C',
            'ts': '1',
            'user': 'U_WORKFLOW',
            'bot_id': 'B_WORKFLOW',
            'text': '<@BOT> make a task',
        }
        client = FakeSlackClient(replies=[])
        run_turn = mock.AsyncMock()
        with (
            mock.patch.object(
                slack_handler.identity,
                'resolve',
                new=mock.AsyncMock(return_value=None),
            ),
            mock.patch.object(slack_handler.agent, 'run_turn', new=run_turn),
        ):
            await slack_handler.handle_event(
                event, client, bot_user_id='BOT', bot_id='B_IMBI'
            )
        run_turn.assert_not_awaited()
        self.assertIn('match your Slack account', client.posts[-1]['text'])
