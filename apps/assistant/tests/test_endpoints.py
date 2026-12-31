"""Tests for assistant endpoints module."""

import asyncio
import collections.abc
import datetime
import json
import typing
import unittest
from unittest import mock

import anthropic
import fastapi

from imbi.assistant import (
    auth,
    client,
    client_tools,
    endpoints,
    mcp,
    models,
    settings,
)
from imbi.common import external_mcp
from imbi.common.llm import resolve as llm_resolve
from imbi.common.prompts import resolve
from imbi.common.prompts import system as prompt_system


def _make_user() -> auth.User:
    """Create a test User model."""
    return auth.User(
        email='test@example.com',
        display_name='Test User',
        is_admin=False,
    )


def _consumer_model(model_id: str) -> prompt_system.ConsumerModel:
    """A catalog model whose AIModel id is ``aim-<model_id>``."""
    return prompt_system.ConsumerModel(model_id, f'aim-{model_id}')


def _make_auth_context(
    is_admin: bool = False,
    perms: set[str] | None = None,
) -> auth.AuthContext:
    """Create a test AuthContext."""
    user = _make_user()
    user.is_admin = is_admin
    return auth.AuthContext(
        user=user,
        auth_method='jwt',
        permissions=perms or {'project:read'},
    )


def _make_conversation(
    conv_id: str = 'conv-123',
) -> models.Conversation:
    """Create a test Conversation model."""
    now = datetime.datetime.now(datetime.UTC)
    return models.Conversation(
        id=conv_id,
        user_email='test@example.com',
        org_id='org-1',
        title='Test Conversation',
        created_at=now,
        updated_at=now,
        model='claude-sonnet-4-20250514',
    )


class RequireAssistantTestCase(unittest.TestCase):
    """Test cases for _require_assistant."""

    def setUp(self) -> None:
        self._original = client._clients

    def tearDown(self) -> None:
        client._clients = self._original

    def test_raises_503_when_unavailable(self) -> None:
        client._clients = None
        with self.assertRaises(
            fastapi.HTTPException,
        ) as ctx:
            endpoints._require_assistant()
        self.assertEqual(ctx.exception.status_code, 503)

    def test_no_error_when_available(self) -> None:
        client._clients = mock.MagicMock()
        endpoints._require_assistant()


class SSEEventTestCase(unittest.TestCase):
    """Test cases for _sse_event."""

    def test_format_text_event(self) -> None:
        result = endpoints._sse_event('text', {'text': 'hello'})
        self.assertTrue(result.startswith('event: text\n'))
        self.assertIn('"text": "hello"', result)
        self.assertTrue(result.endswith('\n\n'))

    def test_format_done_event(self) -> None:
        result = endpoints._sse_event(
            'done', {'message_id': 'msg-1', 'usage': {}}
        )
        self.assertIn('event: done', result)
        self.assertIn('msg-1', result)


class GenerateTitleTestCase(
    unittest.IsolatedAsyncioTestCase,
):
    """Test cases for _generate_title."""

    async def test_generate_title_success(self) -> None:
        mock_client = mock.AsyncMock()
        mock_response = mock.MagicMock()
        thinking = mock.MagicMock(type='thinking')
        mock_block = mock.MagicMock(type='text')
        mock_block.text = 'Short Title'
        mock_response.content = [thinking, mock_block]
        mock_client.messages.create.return_value = mock_response
        title = await endpoints._generate_title(
            mock_client,
            'What projects exist?',
            'Here are the projects...',
            'claude-sonnet-4-20250514',
        )
        self.assertEqual(title, 'Short Title')

    async def test_generate_title_truncates(
        self,
    ) -> None:
        mock_client = mock.AsyncMock()
        mock_response = mock.MagicMock()
        mock_block = mock.MagicMock(type='text')
        mock_block.text = 'A' * 150
        mock_response.content = [mock_block]
        mock_client.messages.create.return_value = mock_response
        title = await endpoints._generate_title(
            mock_client, 'msg', 'resp', 'model'
        )
        self.assertEqual(len(title), 100)

    async def test_generate_title_error_fallback(
        self,
    ) -> None:
        mock_client = mock.AsyncMock()
        mock_client.messages.create.side_effect = RuntimeError('API error')
        title = await endpoints._generate_title(
            mock_client, 'msg', 'resp', 'model'
        )
        self.assertEqual(title, 'New conversation')


class BuildApiMessageTestCase(unittest.TestCase):
    """Test cases for _build_api_message."""

    def test_plain_user_message(self) -> None:
        now = datetime.datetime.now(datetime.UTC)
        msg = models.Message(
            conversation_id='c1',
            role='user',
            content='Hello',
            created_at=now,
            sequence=0,
        )
        result = endpoints._build_api_message(msg)
        self.assertEqual(result['role'], 'user')
        self.assertEqual(result['content'], 'Hello')

    def test_assistant_with_tool_use(self) -> None:
        now = datetime.datetime.now(datetime.UTC)
        msg = models.Message(
            conversation_id='c1',
            role='assistant',
            content='Let me check.',
            tool_use=[
                {
                    'id': 't1',
                    'name': 'list_projects',
                    'input': {},
                }
            ],
            created_at=now,
            sequence=1,
        )
        result = endpoints._build_api_message(msg)
        self.assertEqual(result['role'], 'assistant')
        self.assertIsInstance(result['content'], list)
        self.assertEqual(len(result['content']), 2)
        self.assertEqual(result['content'][0]['type'], 'text')
        self.assertEqual(result['content'][1]['type'], 'tool_use')

    def test_assistant_with_server_tool_blocks(self) -> None:
        search = {
            'type': 'server_tool_use',
            'id': 'srv1',
            'name': 'tool_search_tool_bm25',
            'input': {'query': 'list projects'},
        }
        found = {
            'type': 'tool_search_tool_result',
            'tool_use_id': 'srv1',
            'content': {
                'type': 'tool_search_tool_search_result',
                'tool_references': [
                    {'type': 'tool_reference', 'tool_name': 'list_projects'}
                ],
            },
        }
        msg = models.Message(
            conversation_id='c1',
            role='assistant',
            content='Let me check.',
            tool_use=[{'id': 't1', 'name': 'list_projects', 'input': {}}],
            server_tool_blocks=[search, found],
            created_at=datetime.datetime.now(datetime.UTC),
            sequence=1,
        )
        result = endpoints._build_api_message(msg)
        self.assertEqual(
            ['text', 'server_tool_use', 'tool_search_tool_result', 'tool_use'],
            [block['type'] for block in result['content']],
        )
        self.assertEqual(found, result['content'][2])

    def test_assistant_with_only_server_tool_blocks(self) -> None:
        search = {
            'type': 'server_tool_use',
            'id': 'srv1',
            'name': 'tool_search_tool_bm25',
            'input': {'query': 'x'},
        }
        msg = models.Message(
            conversation_id='c1',
            role='assistant',
            content='',
            server_tool_blocks=[search],
            created_at=datetime.datetime.now(datetime.UTC),
            sequence=1,
        )
        result = endpoints._build_api_message(msg)
        self.assertEqual([search], result['content'])

    def test_prune_tool_search(self) -> None:
        use = {'type': 'server_tool_use', 'id': 's1', 'name': 'x'}
        found = {
            'type': 'tool_search_tool_result',
            'tool_use_id': 's1',
            'content': {
                'type': 'tool_search_tool_search_result',
                'tool_references': [
                    {'type': 'tool_reference', 'tool_name': 'kept'},
                    {'type': 'tool_reference', 'tool_name': 'removed'},
                ],
            },
        }
        messages: list[dict[str, typing.Any]] = [
            {'role': 'user', 'content': 'Hi'},
            {'role': 'assistant', 'content': [use, found]},
        ]
        result = endpoints._prune_tool_search(
            messages, [mcp.TOOL_SEARCH, {'name': 'kept'}]
        )
        self.assertEqual(
            ['kept'],
            [
                r['tool_name']
                for r in result[1]['content'][1]['content']['tool_references']
            ],
        )
        # The input is not changed.
        self.assertEqual(2, len(found['content']['tool_references']))
        # Without the search tool, the emptied message goes too.
        self.assertEqual(
            messages[:1],
            endpoints._prune_tool_search(messages, [{'name': 'kept'}]),
        )

    def test_prune_unanswered_server_tool_use(self) -> None:
        use = {'type': 'server_tool_use', 'id': 's1', 'name': 'x'}
        paused: list[dict[str, typing.Any]] = [
            {'role': 'user', 'content': 'Hi'},
            {'role': 'assistant', 'content': [use]},
        ]
        tools = [mcp.TOOL_SEARCH]
        # The turn still runs: the call stays, to resume it.
        self.assertEqual(paused, endpoints._prune_tool_search(paused, tools))
        later = {'role': 'user', 'content': 'continue'}
        self.assertEqual(
            [paused[0], later],
            endpoints._prune_tool_search([*paused, later], tools),
        )

    def test_user_with_tool_results(self) -> None:
        now = datetime.datetime.now(datetime.UTC)
        tool_results = [
            {
                'type': 'tool_result',
                'tool_use_id': 't1',
                'content': 'ok',
            }
        ]
        msg = models.Message(
            conversation_id='c1',
            role='user',
            content='',
            tool_results=tool_results,
            created_at=now,
            sequence=2,
        )
        result = endpoints._build_api_message(msg)
        self.assertEqual(result['role'], 'user')
        self.assertEqual(result['content'], tool_results)


class ProcessStreamEventsTestCase(
    unittest.IsolatedAsyncioTestCase,
):
    """Test cases for _process_stream_events."""

    async def test_text_delta(self) -> None:
        event = mock.MagicMock()
        event.type = 'content_block_delta'
        event.delta.type = 'text_delta'
        event.delta.text = 'Hello'

        async def fake_stream():
            yield event

        state = {
            'text': '',
            'stop_reason': None,
            'usage': {},
        }
        tool_blocks: list[dict] = []
        chunks = []
        async for chunk in endpoints._process_stream_events(
            fake_stream(), tool_blocks, state
        ):
            chunks.append(chunk)
        self.assertEqual(state['text'], 'Hello')
        self.assertEqual(len(chunks), 1)
        self.assertIn('event: text', chunks[0])

    async def test_tool_use_flow(self) -> None:
        start_event = mock.MagicMock()
        start_event.type = 'content_block_start'
        start_event.content_block.type = 'tool_use'
        start_event.content_block.id = 'tool-1'
        start_event.content_block.name = 'list_projects'

        input_event = mock.MagicMock()
        input_event.type = 'content_block_delta'
        input_event.delta.type = 'input_json_delta'
        input_event.delta.partial_json = '{"limit": 10}'

        stop_event = mock.MagicMock()
        stop_event.type = 'content_block_stop'

        async def fake_stream():
            yield start_event
            yield input_event
            yield stop_event

        state = {
            'text': '',
            'stop_reason': None,
            'usage': {},
        }
        tool_blocks: list[dict] = []
        chunks = []
        async for chunk in endpoints._process_stream_events(
            fake_stream(), tool_blocks, state
        ):
            chunks.append(chunk)
        self.assertEqual(len(tool_blocks), 1)
        self.assertEqual(tool_blocks[0]['name'], 'list_projects')
        self.assertEqual(tool_blocks[0]['input'], {'limit': 10})

    async def test_tool_search_blocks_are_kept(self) -> None:
        search = mock.MagicMock()
        search.type = 'content_block_start'
        search.content_block = anthropic.types.ServerToolUseBlock(
            type='server_tool_use',
            id='srv1',
            name='tool_search_tool_bm25',
            input={},
        )

        query = mock.MagicMock()
        query.type = 'content_block_delta'
        query.delta.type = 'input_json_delta'
        query.delta.partial_json = '{"query": "list projects"}'

        stop = mock.MagicMock()
        stop.type = 'content_block_stop'

        found = mock.MagicMock()
        found.type = 'content_block_start'
        found.content_block = (
            anthropic.types.ToolSearchToolResultBlock.model_validate(
                {
                    'type': 'tool_search_tool_result',
                    'tool_use_id': 'srv1',
                    'content': {
                        'type': 'tool_search_tool_search_result',
                        'tool_references': [
                            {
                                'type': 'tool_reference',
                                'tool_name': 'list_projects',
                            }
                        ],
                    },
                }
            )
        )

        async def fake_stream() -> collections.abc.AsyncIterator[
            mock.MagicMock
        ]:
            for event in (search, query, stop, found, stop):
                yield event

        state: dict[str, typing.Any] = {
            'text': '',
            'stop_reason': None,
            'usage': {},
            'server_blocks': [],
        }
        tool_blocks: list[dict[str, typing.Any]] = []
        chunks = [
            chunk
            async for chunk in endpoints._process_stream_events(
                fake_stream(), tool_blocks, state
            )
        ]
        self.assertEqual([], tool_blocks)
        self.assertEqual(
            {
                'type': 'server_tool_use',
                'id': 'srv1',
                'name': 'tool_search_tool_bm25',
                'input': {'query': 'list projects'},
            },
            state['server_blocks'][0],
        )
        self.assertEqual(
            'list_projects',
            state['server_blocks'][1]['content']['tool_references'][0][
                'tool_name'
            ],
        )
        # The search is not a tool call of the UI.
        self.assertFalse(
            any('tool_use_start' in c or 'tool_input' in c for c in chunks)
        )

    async def test_message_delta_with_stop_reason(
        self,
    ) -> None:
        event = mock.MagicMock()
        event.type = 'message_delta'
        event.delta.stop_reason = 'end_turn'
        event.usage = mock.MagicMock()
        event.usage.input_tokens = 100
        event.usage.output_tokens = 50

        async def fake_stream():
            yield event

        state = {
            'text': '',
            'stop_reason': None,
            'usage': {},
        }
        tool_blocks: list[dict] = []
        async for _ in endpoints._process_stream_events(
            fake_stream(), tool_blocks, state
        ):
            pass
        self.assertEqual(state['stop_reason'], 'end_turn')
        self.assertEqual(state['usage']['input_tokens'], 100)

    async def test_content_block_start_non_tool(
        self,
    ) -> None:
        event = mock.MagicMock()
        event.type = 'content_block_start'
        event.content_block.type = 'text'

        async def fake_stream():
            yield event

        state = {
            'text': '',
            'stop_reason': None,
            'usage': {},
        }
        tool_blocks: list[dict] = []
        chunks = []
        async for chunk in endpoints._process_stream_events(
            fake_stream(), tool_blocks, state
        ):
            chunks.append(chunk)
        self.assertEqual(len(tool_blocks), 0)

    async def test_content_block_stop_without_tool(
        self,
    ) -> None:
        event = mock.MagicMock()
        event.type = 'content_block_stop'

        async def fake_stream():
            yield event

        state = {
            'text': '',
            'stop_reason': None,
            'usage': {},
        }
        tool_blocks: list[dict] = []
        chunks = []
        async for chunk in endpoints._process_stream_events(
            fake_stream(), tool_blocks, state
        ):
            chunks.append(chunk)
        self.assertEqual(len(tool_blocks), 0)
        self.assertEqual(len(chunks), 1)

    async def test_tool_use_invalid_json(self) -> None:
        start_event = mock.MagicMock()
        start_event.type = 'content_block_start'
        start_event.content_block.type = 'tool_use'
        start_event.content_block.id = 'tool-1'
        start_event.content_block.name = 'test_tool'

        input_event = mock.MagicMock()
        input_event.type = 'content_block_delta'
        input_event.delta.type = 'input_json_delta'
        input_event.delta.partial_json = '{invalid'

        stop_event = mock.MagicMock()
        stop_event.type = 'content_block_stop'

        async def fake_stream():
            yield start_event
            yield input_event
            yield stop_event

        state = {
            'text': '',
            'stop_reason': None,
            'usage': {},
        }
        tool_blocks: list[dict] = []
        async for _ in endpoints._process_stream_events(
            fake_stream(), tool_blocks, state
        ):
            pass
        self.assertEqual(len(tool_blocks), 1)
        self.assertEqual(tool_blocks[0]['input'], {})

    async def test_message_delta_without_usage(
        self,
    ) -> None:
        event = mock.MagicMock()
        event.type = 'message_delta'
        event.delta.stop_reason = 'end_turn'
        event.usage = None

        async def fake_stream():
            yield event

        state = {
            'text': '',
            'stop_reason': None,
            'usage': {},
        }
        tool_blocks: list[dict] = []
        async for _ in endpoints._process_stream_events(
            fake_stream(), tool_blocks, state
        ):
            pass
        self.assertEqual(state['stop_reason'], 'end_turn')
        self.assertEqual(state['usage'], {})


class CreateConversationEndpointTestCase(
    unittest.IsolatedAsyncioTestCase,
):
    def setUp(self) -> None:
        self._original_client = client._clients
        settings._assistant_settings = None

    def tearDown(self) -> None:
        client._clients = self._original_client
        settings._assistant_settings = None

    @mock.patch(
        'imbi.assistant.age_ops.create_conversation',
    )
    async def test_create_conversation(
        self,
        mock_create: mock.AsyncMock,
    ) -> None:
        client._clients = mock.MagicMock()
        auth_ctx = _make_auth_context()
        conv = _make_conversation()
        mock_create.return_value = conv
        db = mock.AsyncMock()
        with (
            mock.patch.dict('os.environ', {}, clear=True),
            mock.patch.object(
                prompt_system,
                'load_model',
                mock.AsyncMock(return_value=None),
            ),
            mock.patch.object(
                prompt_system,
                'default_model',
                mock.AsyncMock(return_value=None),
            ),
            mock.patch.object(
                prompt_system,
                'request_model',
                mock.AsyncMock(return_value=None),
            ) as request_model,
        ):
            result = await endpoints.create_conversation(
                org_id='org-1', db=db, auth_ctx=auth_ctx, body=None
            )
        self.assertEqual(result.id, 'conv-123')
        # The configured model gets the checks of the catalog too.
        request_model.assert_awaited_once_with(
            mock.ANY,
            'test@example.com',
            'claude-sonnet-5-6',
            admin=False,
            org_id='org-1',
        )
        mock_create.assert_called_once_with(
            mock.ANY,
            user_email='test@example.com',
            org_id='org-1',
            model='claude-sonnet-5-6',
            ai_model_id=None,
        )

    @mock.patch(
        'imbi.assistant.age_ops.create_conversation',
    )
    async def test_create_conversation_uses_the_prompt_model(
        self,
        mock_create: mock.AsyncMock,
    ) -> None:
        client._clients = mock.MagicMock()
        mock_create.return_value = _make_conversation()
        with (
            mock.patch.dict('os.environ', {}, clear=True),
            mock.patch.object(
                prompt_system,
                'load_model',
                mock.AsyncMock(
                    return_value=_consumer_model('claude-opus-5-5')
                ),
            ) as load,
        ):
            await endpoints.create_conversation(
                org_id='org-1',
                db=mock.AsyncMock(),
                auth_ctx=_make_auth_context(is_admin=True),
                body=None,
            )
        # Only the AI models of the organization of the conversation.
        load.assert_awaited_once_with(
            mock.ANY,
            'imbi-assistant/system@stable',
            'test@example.com',
            admin=True,
            org_id='org-1',
        )
        mock_create.assert_called_once_with(
            mock.ANY,
            user_email='test@example.com',
            org_id='org-1',
            model='claude-opus-5-5',
            # The catalog row of each turn (#1063).
            ai_model_id='aim-claude-opus-5-5',
        )

    @mock.patch(
        'imbi.assistant.age_ops.create_conversation',
    )
    async def test_create_conversation_model_order(
        self,
        mock_create: mock.AsyncMock,
    ) -> None:
        # The prompt version, then the organization default, then the
        # configured model (ADR 0018).
        client._clients = mock.MagicMock()
        mock_create.return_value = _make_conversation()
        prompt, default_ = (
            _consumer_model('claude-opus-5-5'),
            _consumer_model('claude-org'),
        )
        for prompt_model, default, expected in (
            (prompt, default_, 'claude-opus-5-5'),
            (None, default_, 'claude-org'),
            (None, None, 'claude-sonnet-5-6'),
        ):
            mock_create.reset_mock()
            with (
                self.subTest(expected=expected),
                mock.patch.dict('os.environ', {}, clear=True),
                mock.patch.object(
                    prompt_system,
                    'load_model',
                    mock.AsyncMock(return_value=prompt_model),
                ),
                mock.patch.object(
                    prompt_system,
                    'default_model',
                    mock.AsyncMock(return_value=default),
                ),
                mock.patch.object(
                    prompt_system,
                    'request_model',
                    mock.AsyncMock(return_value=None),
                ),
            ):
                await endpoints.create_conversation(
                    org_id='org-1',
                    db=mock.AsyncMock(),
                    auth_ctx=_make_auth_context(is_admin=True),
                    body=None,
                )
            self.assertEqual(mock_create.call_args.kwargs['model'], expected)

    @mock.patch(
        'imbi.assistant.age_ops.create_conversation',
    )
    async def test_create_conversation_override_skips_the_prompt_model(
        self,
        mock_create: mock.AsyncMock,
    ) -> None:
        # An override replaces the CMS prompt and its model, so an
        # unusable CMS model does not stop the conversation.
        client._clients = mock.MagicMock()
        mock_create.return_value = _make_conversation()
        error = llm_resolve.ModelUnusable('disabled', 'opus', 'no')
        with (
            mock.patch.dict(
                'os.environ',
                {'IMBI_ASSISTANT_SYSTEM_PROMPT': 'Be brief.'},
                clear=True,
            ),
            mock.patch.object(
                prompt_system,
                'load_model',
                mock.AsyncMock(side_effect=error),
            ) as load,
            mock.patch.object(
                prompt_system,
                'default_model',
                mock.AsyncMock(return_value=_consumer_model('claude-org')),
            ),
        ):
            await endpoints.create_conversation(
                org_id='org-1',
                db=mock.AsyncMock(),
                auth_ctx=_make_auth_context(),
                body=None,
            )
        load.assert_not_awaited()
        self.assertEqual(mock_create.call_args.kwargs['model'], 'claude-org')

    @mock.patch(
        'imbi.assistant.age_ops.create_conversation',
    )
    async def test_create_conversation_refuses_an_unusable_prompt_model(
        self,
        mock_create: mock.AsyncMock,
    ) -> None:
        # No other model is used in its place (ADR 0018).
        client._clients = mock.MagicMock()
        for reason, status in (
            ('disabled', 422),
            ('spend_cap', 422),
            ('not_allowed', 403),
        ):
            error = llm_resolve.ModelUnusable(reason, 'opus', 'no')
            with (
                self.subTest(reason=reason),
                mock.patch.dict('os.environ', {}, clear=True),
                mock.patch.object(
                    prompt_system,
                    'load_model',
                    mock.AsyncMock(side_effect=error),
                ),
                self.assertRaises(fastapi.HTTPException) as raised,
            ):
                await endpoints.create_conversation(
                    org_id='org-1',
                    db=mock.AsyncMock(),
                    auth_ctx=_make_auth_context(is_admin=True),
                    body=None,
                )
            self.assertEqual(raised.exception.status_code, status)
        mock_create.assert_not_called()

    @mock.patch(
        'imbi.assistant.age_ops.create_conversation',
    )
    async def test_create_conversation_custom_model(
        self,
        mock_create: mock.AsyncMock,
    ) -> None:
        # A request model is a vendor model id. The conversation stores
        # the catalog row with that id.
        client._clients = mock.MagicMock()
        mock_create.return_value = _make_conversation()
        body = models.CreateConversationRequest(model='claude-opus-4-20250514')
        with (
            mock.patch.dict('os.environ', {}, clear=True),
            mock.patch.object(
                prompt_system,
                'request_model',
                mock.AsyncMock(
                    return_value=_consumer_model('claude-opus-4-20250514')
                ),
            ) as request_model,
        ):
            await endpoints.create_conversation(
                org_id='org-1',
                db=mock.AsyncMock(),
                auth_ctx=_make_auth_context(is_admin=True),
                body=body,
            )
        request_model.assert_awaited_once_with(
            mock.ANY,
            'test@example.com',
            'claude-opus-4-20250514',
            admin=True,
            org_id='org-1',
        )
        mock_create.assert_called_once_with(
            mock.ANY,
            user_email='test@example.com',
            org_id='org-1',
            model='claude-opus-4-20250514',
            ai_model_id='aim-claude-opus-4-20250514',
        )

    @mock.patch('imbi.assistant.age_ops.create_conversation')
    async def test_create_conversation_request_model_not_in_catalog(
        self,
        mock_create: mock.AsyncMock,
    ) -> None:
        # Only the configured model can be outside the catalog.
        client._clients = mock.MagicMock()
        mock_create.return_value = _make_conversation()
        for requested, refused in (
            ('claude-unknown', True),
            ('claude-sonnet-5-6', False),
        ):
            mock_create.reset_mock()
            with (
                self.subTest(requested=requested),
                mock.patch.dict('os.environ', {}, clear=True),
                mock.patch.object(
                    prompt_system,
                    'request_model',
                    mock.AsyncMock(return_value=None),
                ),
            ):
                call = endpoints.create_conversation(
                    org_id='org-1',
                    db=mock.AsyncMock(),
                    auth_ctx=_make_auth_context(is_admin=True),
                    body=models.CreateConversationRequest(model=requested),
                )
                if refused:
                    with self.assertRaises(fastapi.HTTPException) as ctx:
                        await call
                    self.assertEqual(ctx.exception.status_code, 403)
                    mock_create.assert_not_called()
                else:
                    await call
                    self.assertEqual(
                        mock_create.call_args.kwargs['model'], requested
                    )

    @mock.patch('imbi.assistant.age_ops.create_conversation')
    async def test_create_conversation_request_model_over_its_cap(
        self,
        mock_create: mock.AsyncMock,
    ) -> None:
        # The resolver refuses a model at its spend cap (P2); the request
        # model gets the same refusal, and no other model is used.
        client._clients = mock.MagicMock()
        error = llm_resolve.ModelUnusable(
            typing.cast('llm_resolve.Reason', 'spend_cap'), 'opus', 'cap'
        )
        with (
            mock.patch.dict('os.environ', {}, clear=True),
            mock.patch.object(
                endpoints.llm_resolve,
                'resolve_model',
                mock.AsyncMock(side_effect=error),
            ),
            mock.patch.object(
                prompt_system.resolve,
                'member_org_ids',
                mock.AsyncMock(return_value=['org-1']),
            ),
            self.assertRaises(fastapi.HTTPException) as ctx,
        ):
            await endpoints.create_conversation(
                org_id='org-1',
                db=mock.AsyncMock(),
                auth_ctx=_make_auth_context(),
                body=models.CreateConversationRequest(model='claude-opus'),
            )
        self.assertEqual(ctx.exception.status_code, 422)
        mock_create.assert_not_called()


class ListConversationsEndpointTestCase(
    unittest.IsolatedAsyncioTestCase,
):
    @mock.patch(
        'imbi.assistant.age_ops.list_conversations',
    )
    async def test_list_conversations(
        self,
        mock_list: mock.AsyncMock,
    ) -> None:
        auth_ctx = _make_auth_context()
        mock_list.return_value = [_make_conversation()]
        db = mock.AsyncMock()
        result = await endpoints.list_conversations(
            org_id='org-1', db=db, auth_ctx=auth_ctx
        )
        self.assertEqual(len(result), 1)

    @mock.patch(
        'imbi.assistant.age_ops.list_conversations',
    )
    async def test_list_conversations_limit_capped(
        self,
        mock_list: mock.AsyncMock,
    ) -> None:
        auth_ctx = _make_auth_context()
        mock_list.return_value = []
        db = mock.AsyncMock()
        await endpoints.list_conversations(
            org_id='org-1', db=db, auth_ctx=auth_ctx, limit=500
        )
        mock_list.assert_called_once_with(
            mock.ANY,
            user_email='test@example.com',
            org_id='org-1',
            limit=100,
            offset=0,
            include_archived=False,
        )

    @mock.patch(
        'imbi.assistant.age_ops.list_conversations',
    )
    async def test_list_conversations_negative_values(
        self,
        mock_list: mock.AsyncMock,
    ) -> None:
        auth_ctx = _make_auth_context()
        mock_list.return_value = []
        db = mock.AsyncMock()
        await endpoints.list_conversations(
            org_id='org-1',
            db=db,
            auth_ctx=auth_ctx,
            limit=-5,
            offset=-10,
        )
        mock_list.assert_called_once_with(
            mock.ANY,
            user_email='test@example.com',
            org_id='org-1',
            limit=1,
            offset=0,
            include_archived=False,
        )


class GetConversationEndpointTestCase(
    unittest.IsolatedAsyncioTestCase,
):
    @mock.patch(
        'imbi.assistant.age_ops.get_messages',
    )
    @mock.patch(
        'imbi.assistant.age_ops.get_conversation',
    )
    async def test_get_conversation(
        self,
        mock_get: mock.AsyncMock,
        mock_msgs: mock.AsyncMock,
    ) -> None:
        auth_ctx = _make_auth_context()
        mock_get.return_value = _make_conversation()
        mock_msgs.return_value = []
        db = mock.AsyncMock()
        result = await endpoints.get_conversation(
            org_id='org-1',
            conversation_id='conv-123',
            db=db,
            auth_ctx=auth_ctx,
        )
        self.assertEqual(result.id, 'conv-123')
        self.assertEqual(result.messages, [])

    @mock.patch(
        'imbi.assistant.age_ops.get_conversation',
    )
    async def test_get_conversation_not_found(
        self,
        mock_get: mock.AsyncMock,
    ) -> None:
        auth_ctx = _make_auth_context()
        mock_get.return_value = None
        db = mock.AsyncMock()
        with self.assertRaises(
            fastapi.HTTPException,
        ) as ctx:
            await endpoints.get_conversation(
                org_id='org-1',
                conversation_id='missing',
                db=db,
                auth_ctx=auth_ctx,
            )
        self.assertEqual(ctx.exception.status_code, 404)


@mock.patch('imbi.assistant.age_ops.set_current_conversation')
@mock.patch('imbi.assistant.age_ops.get_conversation')
class CurrentConversationEndpointTestCase(
    unittest.IsolatedAsyncioTestCase,
):
    async def test_get_returns_none_without_a_current(
        self, _get: mock.AsyncMock, _set: mock.AsyncMock
    ) -> None:
        with mock.patch(
            'imbi.assistant.age_ops.get_current_conversation',
            mock.AsyncMock(return_value=None),
        ):
            result = await endpoints.get_current_conversation(
                org_id='org-1',
                db=mock.AsyncMock(),
                auth_ctx=_make_auth_context(),
            )
        self.assertIsNone(result)

    async def test_set_unknown_conversation_is_404(
        self, mock_get: mock.AsyncMock, mock_set: mock.AsyncMock
    ) -> None:
        mock_get.return_value = None
        with self.assertRaises(fastapi.HTTPException) as ctx:
            await endpoints.set_current_conversation(
                org_id='org-1',
                body=models.SetCurrentConversationRequest(
                    conversation_id='other-users'
                ),
                db=mock.AsyncMock(),
                auth_ctx=_make_auth_context(),
            )
        self.assertEqual(ctx.exception.status_code, 404)
        mock_set.assert_not_awaited()

    async def test_set_none_clears_without_lookup(
        self, mock_get: mock.AsyncMock, mock_set: mock.AsyncMock
    ) -> None:
        await endpoints.set_current_conversation(
            org_id='org-1',
            body=models.SetCurrentConversationRequest(),
            db=mock.AsyncMock(),
            auth_ctx=_make_auth_context(),
        )
        mock_get.assert_not_awaited()
        mock_set.assert_awaited_once_with(
            mock.ANY, 'test@example.com', 'org-1', None
        )


class DeleteConversationEndpointTestCase(
    unittest.IsolatedAsyncioTestCase,
):
    @mock.patch(
        'imbi.assistant.age_ops.delete_conversation',
    )
    async def test_delete_conversation(
        self,
        mock_delete: mock.AsyncMock,
    ) -> None:
        auth_ctx = _make_auth_context()
        mock_delete.return_value = True
        db = mock.AsyncMock()
        await endpoints.delete_conversation(
            org_id='org-1',
            conversation_id='conv-123',
            db=db,
            auth_ctx=auth_ctx,
        )
        mock_delete.assert_called_once_with(
            mock.ANY, 'conv-123', 'test@example.com', 'org-1'
        )

    @mock.patch(
        'imbi.assistant.age_ops.delete_conversation',
    )
    async def test_delete_conversation_not_found(
        self,
        mock_delete: mock.AsyncMock,
    ) -> None:
        auth_ctx = _make_auth_context()
        mock_delete.return_value = False
        db = mock.AsyncMock()
        with self.assertRaises(
            fastapi.HTTPException,
        ) as ctx:
            await endpoints.delete_conversation(
                org_id='org-1',
                conversation_id='missing',
                db=db,
                auth_ctx=auth_ctx,
            )
        self.assertEqual(ctx.exception.status_code, 404)


class UpdateConversationEndpointTestCase(
    unittest.IsolatedAsyncioTestCase,
):
    @mock.patch(
        'imbi.assistant.age_ops.get_conversation',
    )
    @mock.patch(
        'imbi.assistant.age_ops.update_conversation_title',
    )
    async def test_update_title(
        self,
        mock_update: mock.AsyncMock,
        mock_get: mock.AsyncMock,
    ) -> None:
        auth_ctx = _make_auth_context()
        mock_update.return_value = True
        conv = _make_conversation()
        conv.title = 'Updated Title'
        mock_get.return_value = conv
        body = models.UpdateConversationRequest(title='Updated Title')
        db = mock.AsyncMock()
        result = await endpoints.update_conversation(
            org_id='org-1',
            conversation_id='conv-123',
            body=body,
            db=db,
            auth_ctx=auth_ctx,
        )
        self.assertEqual(result.title, 'Updated Title')
        mock_update.assert_called_once()

    @mock.patch(
        'imbi.assistant.age_ops.get_conversation',
    )
    @mock.patch(
        'imbi.assistant.age_ops.archive_conversation',
    )
    async def test_archive(
        self,
        mock_archive: mock.AsyncMock,
        mock_get: mock.AsyncMock,
    ) -> None:
        auth_ctx = _make_auth_context()
        mock_archive.return_value = True
        mock_get.return_value = _make_conversation()
        body = models.UpdateConversationRequest(
            is_archived=True,
        )
        db = mock.AsyncMock()
        await endpoints.update_conversation(
            org_id='org-1',
            conversation_id='conv-123',
            body=body,
            db=db,
            auth_ctx=auth_ctx,
        )
        mock_archive.assert_called_once()

    @mock.patch(
        'imbi.assistant.age_ops.get_conversation',
    )
    @mock.patch(
        'imbi.assistant.age_ops.update_conversation_title',
    )
    async def test_update_not_found(
        self,
        mock_update: mock.AsyncMock,
        mock_get: mock.AsyncMock,
    ) -> None:
        auth_ctx = _make_auth_context()
        mock_get.return_value = None
        mock_update.return_value = False
        body = models.UpdateConversationRequest(
            title='New Title',
        )
        db = mock.AsyncMock()
        with self.assertRaises(
            fastapi.HTTPException,
        ) as ctx:
            await endpoints.update_conversation(
                org_id='org-1',
                conversation_id='missing',
                body=body,
                db=db,
                auth_ctx=auth_ctx,
            )
        self.assertEqual(ctx.exception.status_code, 404)


def _make_mock_mcp_manager() -> mock.MagicMock:
    """Create a mock MCPManager."""
    manager = mock.MagicMock(spec=mcp.MCPManager)
    manager.get_tools.return_value = []
    manager.get_tool_names.return_value = []
    manager.execute_tool = mock.AsyncMock(return_value=('{}', False))
    manager.is_initialized = False
    return manager


def _make_mock_external_manager() -> mock.MagicMock:
    """Create a mock ExternalMCPManager."""
    manager = mock.MagicMock(spec=external_mcp.ExternalMCPManager)
    manager.get_tools.return_value = []
    manager.get_tool_names.return_value = []
    manager.has_tool.return_value = False
    manager.execute_tool = mock.AsyncMock(return_value=('{}', False))
    manager.is_initialized = False
    return manager


class SendMessageEndpointTestCase(
    unittest.IsolatedAsyncioTestCase,
):
    def setUp(self) -> None:
        self._original_client = client._clients
        self._original_manager = mcp._manager
        mcp._manager = _make_mock_mcp_manager()
        external_mcp._managers['org-1'] = _make_mock_external_manager()
        settings._assistant_settings = None

    def tearDown(self) -> None:
        client._clients = self._original_client
        mcp._manager = self._original_manager
        external_mcp._managers.clear()
        settings._assistant_settings = None

    async def test_send_message_assistant_unavailable(
        self,
    ) -> None:
        client._clients = None
        auth_ctx = _make_auth_context()
        body = models.SendMessageRequest(content='Hello')
        db = mock.AsyncMock()
        with self.assertRaises(
            fastapi.HTTPException,
        ) as ctx:
            await endpoints.send_message(
                org_slug='acme',
                org_id='org-1',
                conversation_id='conv-123',
                body=body,
                db=db,
                auth_ctx=auth_ctx,
            )
        self.assertEqual(ctx.exception.status_code, 503)

    @mock.patch(
        'imbi.assistant.age_ops.get_conversation',
    )
    async def test_send_message_conversation_not_found(
        self,
        mock_get: mock.AsyncMock,
    ) -> None:
        client._clients = mock.MagicMock()
        auth_ctx = _make_auth_context()
        mock_get.return_value = None
        body = models.SendMessageRequest(content='Hello')
        db = mock.AsyncMock()
        with self.assertRaises(
            fastapi.HTTPException,
        ) as ctx:
            await endpoints.send_message(
                org_slug='acme',
                org_id='org-1',
                conversation_id='missing',
                body=body,
                db=db,
                auth_ctx=auth_ctx,
            )
        self.assertEqual(ctx.exception.status_code, 404)

    @mock.patch.dict('os.environ', {}, clear=True)
    @mock.patch(
        'imbi.assistant.age_ops.count_messages',
    )
    @mock.patch(
        'imbi.assistant.age_ops.get_conversation',
    )
    async def test_send_message_turn_limit_reached(
        self,
        mock_get: mock.AsyncMock,
        mock_count: mock.AsyncMock,
    ) -> None:
        client._clients = mock.MagicMock()
        auth_ctx = _make_auth_context()
        mock_get.return_value = _make_conversation()
        mock_count.return_value = 100
        body = models.SendMessageRequest(content='Hello')
        db = mock.AsyncMock()
        with self.assertRaises(
            fastapi.HTTPException,
        ) as ctx:
            await endpoints.send_message(
                org_slug='acme',
                org_id='org-1',
                conversation_id='conv-123',
                body=body,
                db=db,
                auth_ctx=auth_ctx,
            )
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn('maximum', str(ctx.exception.detail))

    @mock.patch.dict('os.environ', {}, clear=True)
    @mock.patch(
        'imbi.assistant.age_ops.get_messages',
    )
    @mock.patch(
        'imbi.assistant.age_ops.add_message',
    )
    @mock.patch(
        'imbi.assistant.age_ops.count_messages',
    )
    @mock.patch(
        'imbi.assistant.age_ops.get_conversation',
    )
    async def test_send_message_returns_streaming_response(
        self,
        mock_get_conv: mock.AsyncMock,
        mock_count: mock.AsyncMock,
        mock_add: mock.AsyncMock,
        mock_get_msgs: mock.AsyncMock,
    ) -> None:
        client._clients = mock.MagicMock()
        # An admin skips the model check (see the test below).
        auth_ctx = _make_auth_context(is_admin=True)
        mock_get_conv.return_value = _make_conversation()
        mock_count.return_value = 0
        now = datetime.datetime.now(datetime.UTC)
        mock_add.return_value = models.Message(
            id='msg-1',
            conversation_id='conv-123',
            role='user',
            content='Hello',
            created_at=now,
            sequence=0,
        )
        mock_get_msgs.return_value = [
            models.Message(
                id='msg-1',
                conversation_id='conv-123',
                role='user',
                content='Hello',
                created_at=now,
                sequence=0,
            ),
        ]
        body = models.SendMessageRequest(content='Hello')
        from fastapi import responses

        db = mock.AsyncMock()
        with (
            mock.patch.object(
                endpoints,
                '_catalog_model',
                mock.AsyncMock(return_value=None),
            ),
            mock.patch.object(client, 'client_for'),
        ):
            result = await endpoints.send_message(
                org_slug='acme',
                org_id='org-1',
                conversation_id='conv-123',
                body=body,
                db=db,
                auth_ctx=auth_ctx,
                credentials=None,
            )
        self.assertIsInstance(result, responses.StreamingResponse)
        self.assertEqual(result.media_type, 'text/event-stream')

    async def _send(
        self,
        found: object,
        conversation: models.Conversation | None = None,
        vendor_id: str | None = 'claude-sonnet-4-20250514',
    ) -> tuple[mock.AsyncMock, mock.Mock, typing.Any]:
        """Send a message whose conversation model is checked by the
        resolver of the vendor id with the result ``found``. With no
        ``vendor_id``, that resolver is not called."""
        client._clients = mock.MagicMock()
        kwargs: dict[str, typing.Any] = (
            {'side_effect': found}
            if isinstance(found, BaseException)
            else {'return_value': found}
        )
        with (
            mock.patch.dict('os.environ', {}, clear=True),
            mock.patch.object(
                endpoints.age_ops,
                'get_conversation',
                mock.AsyncMock(
                    return_value=conversation or _make_conversation()
                ),
            ),
            mock.patch.object(
                endpoints.age_ops,
                'count_messages',
                mock.AsyncMock(return_value=0),
            ),
            mock.patch.object(endpoints.age_ops, 'add_message') as add,
            mock.patch.object(
                prompt_system, 'request_model', mock.AsyncMock(**kwargs)
            ) as request_model,
            mock.patch.object(client, 'client_for') as provider_client,
        ):
            try:
                result: typing.Any = await endpoints.send_message(
                    org_slug='acme',
                    org_id='org-1',
                    conversation_id='conv-123',
                    body=models.SendMessageRequest(content='Hello'),
                    db=mock.AsyncMock(),
                    auth_ctx=_make_auth_context(),
                    credentials=None,
                )
            except fastapi.HTTPException as e:
                result = e
        if vendor_id is None:
            request_model.assert_not_awaited()
        else:
            request_model.assert_awaited_once_with(
                mock.ANY,
                'test@example.com',
                vendor_id,
                admin=False,
                org_id='org-1',
            )
        return add, provider_client, result

    async def test_send_message_checks_the_model_on_each_turn(
        self,
    ) -> None:
        # The resolver refuses the model of the conversation after it
        # started: the user left the allowed team, or the model reached
        # its spend cap. No other model is used.
        cases: list[tuple[llm_resolve.Reason, int]] = [
            ('not_allowed', 403),
            ('spend_cap', 422),
        ]
        for reason, status in cases:
            with self.subTest(reason=reason):
                add, client_for, result = await self._send(
                    llm_resolve.ModelUnusable(reason, 'x', 'no')
                )
                self.assertIsInstance(result, fastapi.HTTPException)
                self.assertEqual(result.status_code, status)
                add.assert_not_called()
                client_for.assert_not_called()

    async def test_send_message_legacy_conversation_uses_the_vendor_id(
        self,
    ) -> None:
        # A conversation from before #1063 has no catalog row: the turn
        # finds the row by the vendor id, and sends that row to imbi-api.
        found = _consumer_model('claude-sonnet-4-20250514')
        with (
            mock.patch.object(
                endpoints, '_build_tools_and_system', mock.AsyncMock()
            ) as build,
            mock.patch.object(
                endpoints.age_ops,
                'get_messages',
                mock.AsyncMock(return_value=[]),
            ),
        ):
            build.return_value = (None, prompt_system.SystemPrompt('x', 'cms'))
            _add, client_for, result = await self._send(found)
        client_for.assert_called_once_with(
            'test@example.com', 'acme', 'aim-claude-sonnet-4-20250514'
        )
        self.assertNotIsInstance(result, fastapi.HTTPException)

    async def test_send_message_configured_model_outside_the_catalog(
        self,
    ) -> None:
        # The configured model, not in the catalog: the environment level
        # of imbi-api (no AIModel id).
        conv = _make_conversation()
        conv.model = 'claude-sonnet-5-6'
        with (
            mock.patch.object(
                endpoints, '_build_tools_and_system', mock.AsyncMock()
            ) as build,
            mock.patch.object(
                endpoints.age_ops,
                'get_messages',
                mock.AsyncMock(return_value=[]),
            ),
        ):
            build.return_value = (None, prompt_system.SystemPrompt('x', 'cms'))
            _add, client_for, result = await self._send(
                None, conversation=conv, vendor_id='claude-sonnet-5-6'
            )
        client_for.assert_called_once_with('test@example.com', 'acme', None)
        self.assertNotIsInstance(result, fastapi.HTTPException)

    async def test_send_message_refuses_an_id_outside_the_catalog(
        self,
    ) -> None:
        # The conversation model is not in the catalog and is not the
        # configured model.
        add, client_for, result = await self._send(None)
        self.assertIsInstance(result, fastapi.HTTPException)
        self.assertEqual(result.status_code, 403)
        client_for.assert_not_called()
        add.assert_not_called()

    async def _send_stored(
        self, found: object
    ) -> tuple[mock.AsyncMock, mock.Mock, mock.Mock, typing.Any]:
        """Send a message in a conversation that stores its catalog row
        ``aim-1``; the resolver of that row gives ``found``."""
        conv = _make_conversation()
        conv.ai_model_id = 'aim-1'
        kwargs: dict[str, typing.Any] = (
            {'side_effect': found}
            if isinstance(found, BaseException)
            else {'return_value': found}
        )
        with (
            mock.patch.object(
                prompt_system, 'catalog_model', mock.AsyncMock(**kwargs)
            ) as catalog_model,
            mock.patch.object(
                endpoints, '_build_tools_and_system', mock.AsyncMock()
            ) as build,
            mock.patch.object(
                endpoints.age_ops,
                'get_messages',
                mock.AsyncMock(return_value=[]),
            ),
        ):
            build.return_value = (None, prompt_system.SystemPrompt('x', 'cms'))
            add, client_for, result = await self._send(
                None, conversation=conv, vendor_id=None
            )
        return catalog_model, add, client_for, result

    async def test_send_message_uses_the_stored_catalog_row(self) -> None:
        # The row chosen at creation, not another row with the same
        # vendor id (#1063).
        catalog_model, _add, client_for, result = await self._send_stored(
            prompt_system.ConsumerModel('claude-sonnet-4-20250514', 'aim-1')
        )
        self.assertNotIsInstance(result, fastapi.HTTPException)
        catalog_model.assert_awaited_once_with(
            mock.ANY,
            'test@example.com',
            'aim-1',
            admin=False,
            org_id='org-1',
        )
        client_for.assert_called_once_with('test@example.com', 'acme', 'aim-1')

    async def test_send_message_uses_the_current_vendor_id(self) -> None:
        # The catalog row changed its vendor id after the conversation
        # started: the turn uses the new id, not the stored one.
        with (
            mock.patch.object(
                endpoints, '_prompt_params', return_value=(10, None)
            ) as params,
            mock.patch.object(
                endpoints, '_stream_response', mock.Mock()
            ) as stream,
        ):
            _, _add, _client_for, result = await self._send_stored(
                prompt_system.ConsumerModel('claude-new', 'aim-1')
            )
        self.assertNotIsInstance(result, fastapi.HTTPException)
        self.assertEqual(params.call_args.args[1], 'claude-new')
        self.assertEqual(stream.call_args.kwargs['model'], 'claude-new')

    async def test_send_message_refuses_an_unusable_stored_row(self) -> None:
        # The stored row reached its spend cap, or was deleted: no other
        # row is used in its place.
        for reason, status in (('spend_cap', 422), ('not_found', 422)):
            with self.subTest(reason=reason):
                reason = typing.cast('llm_resolve.Reason', reason)
                _, add, client_for, result = await self._send_stored(
                    llm_resolve.ModelUnusable(reason, 'aim-1', 'no')
                )
                self.assertIsInstance(result, fastapi.HTTPException)
                self.assertEqual(result.status_code, status)
                add.assert_not_called()
                client_for.assert_not_called()


class PromptParamsTestCase(unittest.TestCase):
    """_prompt_params applies version settings only to their model."""

    def _prompt(self, model_id: str | None) -> prompt_system.SystemPrompt:
        return prompt_system.SystemPrompt(
            text='x',
            source='cms',
            model_id=model_id,
            max_tokens=512,
            temperature=0.2,
        )

    def test_matching_model_uses_version_settings(self) -> None:
        self.assertEqual(
            endpoints._prompt_params(self._prompt('m1'), 'm1', 4096),
            (512, 0.2),
        )

    def test_version_without_model_uses_version_settings(self) -> None:
        self.assertEqual(
            endpoints._prompt_params(self._prompt(None), 'm1', 4096),
            (512, 0.2),
        )

    def test_other_model_drops_version_settings(self) -> None:
        self.assertEqual(
            endpoints._prompt_params(self._prompt('m2'), 'm1', 4096),
            (4096, None),
        )


class StreamResponseTestCase(
    unittest.IsolatedAsyncioTestCase,
):
    def setUp(self) -> None:
        self._original_client = client._clients
        self._original_manager = mcp._manager
        mcp._manager = _make_mock_mcp_manager()
        external_mcp._managers['org-1'] = _make_mock_external_manager()
        settings._assistant_settings = None

    def tearDown(self) -> None:
        client._clients = self._original_client
        mcp._manager = self._original_manager
        external_mcp._managers.clear()
        settings._assistant_settings = None

    @staticmethod
    def _make_stream_ctx(
        events: list,
    ) -> mock.MagicMock:
        mock_stream = mock.MagicMock()

        async def aiter_events():
            for event in events:
                yield event

        mock_stream.__aiter__ = lambda self: aiter_events()
        mock_stream.__aenter__ = mock.AsyncMock(
            return_value=mock_stream,
        )
        mock_stream.__aexit__ = mock.AsyncMock(
            return_value=None,
        )
        return mock_stream

    async def test_stream_basic_text(self) -> None:
        now = datetime.datetime.now(datetime.UTC)
        mock_api_client = mock.MagicMock()

        text_event = mock.MagicMock()
        text_event.type = 'content_block_delta'
        text_event.delta.type = 'text_delta'
        text_event.delta.text = 'Hello world'

        done_event = mock.MagicMock()
        done_event.type = 'message_delta'
        done_event.delta.stop_reason = 'end_turn'
        done_event.usage = mock.MagicMock()
        done_event.usage.input_tokens = 10
        done_event.usage.output_tokens = 5

        stream_ctx = self._make_stream_ctx([text_event, done_event])
        mock_api_client.messages.stream.return_value = stream_ctx

        auth_ctx = _make_auth_context()
        msg = models.Message(
            id='msg-resp',
            conversation_id='conv-123',
            role='assistant',
            content='Hello world',
            created_at=now,
            sequence=1,
        )
        db = mock.AsyncMock()
        with mock.patch(
            'imbi.assistant.age_ops.add_message',
            return_value=msg,
        ):
            chunks = []
            async for chunk in endpoints._stream_response(
                org_id='org-1',
                api_client=mock_api_client,
                trace_id='turn',
                db=db,
                conversation_id='conv-123',
                auth_ctx=auth_ctx,
                api_messages=[
                    {'role': 'user', 'content': 'Hi'},
                ],
                system='System prompt',
                model='claude-sonnet-4-20250514',
                max_tokens=4096,
                is_first_exchange=False,
                user_message_content='Hi',
            ):
                chunks.append(chunk)

        self.assertTrue(any('event: text' in c for c in chunks))
        self.assertTrue(any('event: done' in c for c in chunks))

    async def test_stream_pause_turn_resumes(self) -> None:
        """A paused turn is stored and sent back to resume it."""

        def text_round(text: str, stop_reason: str) -> mock.MagicMock:
            delta = mock.MagicMock()
            delta.type = 'content_block_delta'
            delta.delta.type = 'text_delta'
            delta.delta.text = text
            done = mock.MagicMock()
            done.type = 'message_delta'
            done.delta.stop_reason = stop_reason
            done.usage = None
            return self._make_stream_ctx([delta, done])

        sent: list[dict[str, typing.Any]] = []
        rounds = [
            text_round('searching', 'pause_turn'),
            text_round('done', 'end_turn'),
        ]

        def stream(**kwargs: typing.Any) -> mock.MagicMock:
            sent.append({**kwargs, 'messages': list(kwargs['messages'])})
            return rounds.pop(0)

        mock_api_client = mock.MagicMock()
        mock_api_client.messages.stream.side_effect = stream
        msg = models.Message(
            id='msg-resp',
            conversation_id='conv-123',
            role='assistant',
            content='',
            created_at=datetime.datetime.now(datetime.UTC),
            sequence=1,
        )
        with mock.patch(
            'imbi.assistant.age_ops.add_message', return_value=msg
        ) as add:
            async for _ in endpoints._stream_response(
                org_id='org-1',
                api_client=mock_api_client,
                trace_id='turn',
                db=mock.AsyncMock(),
                conversation_id='conv-123',
                auth_ctx=_make_auth_context(),
                api_messages=[{'role': 'user', 'content': 'Hi'}],
                system='System prompt',
                model='claude-sonnet-4-20250514',
                max_tokens=4096,
                is_first_exchange=False,
                user_message_content='Hi',
            ):
                pass
        self.assertEqual(2, len(sent))
        self.assertEqual(
            {
                'role': 'assistant',
                'content': [{'type': 'text', 'text': 'searching'}],
            },
            sent[1]['messages'][-1],
        )
        # Each round resends the turn so far, so it is cached.
        self.assertEqual({'type': 'ephemeral'}, sent[1]['cache_control'])
        self.assertEqual(
            ['searching', 'done'],
            [c.kwargs['content'] for c in add.call_args_list],
        )

    async def test_final_reply_stores_server_blocks(self) -> None:
        """The last reply keeps the blocks of its tool search."""
        start = mock.MagicMock()
        start.type = 'content_block_start'
        start.content_block = anthropic.types.ServerToolUseBlock(
            type='server_tool_use',
            id='srv1',
            name='tool_search_tool_bm25',
            input={},
        )
        mock_api_client = mock.MagicMock()
        mock_api_client.messages.stream.return_value = self._make_stream_ctx(
            [start]
        )
        msg = models.Message(
            id='msg-resp',
            conversation_id='conv-123',
            role='assistant',
            content='',
            created_at=datetime.datetime.now(datetime.UTC),
            sequence=1,
        )
        with mock.patch(
            'imbi.assistant.age_ops.add_message', return_value=msg
        ) as add:
            async for _ in endpoints._stream_response(
                org_id='org-1',
                api_client=mock_api_client,
                trace_id='turn',
                db=mock.AsyncMock(),
                conversation_id='conv-123',
                auth_ctx=_make_auth_context(),
                api_messages=[{'role': 'user', 'content': 'Hi'}],
                system='System prompt',
                model='claude-sonnet-4-5',
                max_tokens=4096,
                is_first_exchange=False,
                user_message_content='Hi',
            ):
                pass
        self.assertEqual(
            ['srv1'],
            [b['id'] for b in add.call_args.kwargs['server_tool_blocks']],
        )

    async def test_stream_with_first_exchange_title(
        self,
    ) -> None:
        now = datetime.datetime.now(datetime.UTC)
        mock_api_client = mock.MagicMock()

        text_event = mock.MagicMock()
        text_event.type = 'content_block_delta'
        text_event.delta.type = 'text_delta'
        text_event.delta.text = 'Response text'

        done_event = mock.MagicMock()
        done_event.type = 'message_delta'
        done_event.delta.stop_reason = 'end_turn'
        done_event.usage = None

        stream_ctx = self._make_stream_ctx([text_event, done_event])
        mock_api_client.messages.stream.return_value = stream_ctx

        auth_ctx = _make_auth_context()
        msg = models.Message(
            id='msg-resp',
            conversation_id='conv-123',
            role='assistant',
            content='Response text',
            created_at=now,
            sequence=1,
        )
        db = mock.AsyncMock()
        with (
            mock.patch(
                'imbi.assistant.age_ops.add_message',
                return_value=msg,
            ),
            mock.patch(
                'imbi.assistant.endpoints._generate_title',
                return_value='Generated Title',
            ) as mock_gen,
            mock.patch(
                'imbi.assistant.age_ops.update_conversation_title',
            ) as mock_update,
        ):
            chunks = []
            async for chunk in endpoints._stream_response(
                org_id='org-1',
                api_client=mock_api_client,
                trace_id='turn',
                db=db,
                conversation_id='conv-123',
                auth_ctx=auth_ctx,
                api_messages=[
                    {
                        'role': 'user',
                        'content': 'Hello',
                    },
                ],
                system='System prompt',
                model='claude-sonnet-4-20250514',
                max_tokens=4096,
                is_first_exchange=True,
                user_message_content='Hello',
            ):
                chunks.append(chunk)

        mock_gen.assert_called_once()
        mock_update.assert_called_once()
        self.assertTrue(any('title_updated' in c for c in chunks))

    async def test_stream_tool_rounds_exhausted(self) -> None:
        """Running out of tool rounds tells the user and does not
        store the last round's tool_use blocks a second time."""
        settings._assistant_settings = settings.Assistant(max_tool_rounds=2)

        def tool_round(*_args: object, **_kwargs: object) -> mock.MagicMock:
            start = mock.MagicMock()
            start.type = 'content_block_start'
            start.content_block.type = 'tool_use'
            start.content_block.id = 'tu-1'
            start.content_block.name = 'list_projects'
            stop = mock.MagicMock()
            stop.type = 'content_block_stop'
            done = mock.MagicMock()
            done.type = 'message_delta'
            done.delta.stop_reason = 'tool_use'
            done.usage = None
            return self._make_stream_ctx([start, stop, done])

        mock_api_client = mock.MagicMock()
        mock_api_client.messages.stream.side_effect = tool_round

        async def no_dispatch(*_args: object, **_kwargs: object):
            return
            yield

        msg = models.Message(
            id='msg-resp',
            conversation_id='conv-123',
            role='assistant',
            content='',
            created_at=datetime.datetime.now(datetime.UTC),
            sequence=1,
        )
        with (
            mock.patch(
                'imbi.assistant.age_ops.add_message', return_value=msg
            ) as add,
            mock.patch.object(endpoints, '_dispatch_tool_uses', no_dispatch),
            mock.patch.object(endpoints, '_persist_tool_round'),
        ):
            chunks = [
                c
                async for c in endpoints._stream_response(
                    org_id='org-1',
                    api_client=mock_api_client,
                    trace_id='turn',
                    db=mock.AsyncMock(),
                    conversation_id='conv-123',
                    auth_ctx=_make_auth_context(),
                    api_messages=[{'role': 'user', 'content': 'Hi'}],
                    system='System prompt',
                    model='claude-sonnet-4-20250514',
                    max_tokens=4096,
                    is_first_exchange=False,
                    user_message_content='Hi',
                )
            ]

        self.assertEqual(mock_api_client.messages.stream.call_count, 2)
        self.assertTrue(
            any('Stopped after 2 tool rounds' in c for c in chunks)
        )
        final = add.call_args.kwargs
        self.assertNotIn('tool_use', final)
        self.assertIn('Stopped after 2 tool rounds', final['content'])

    async def test_stream_max_tokens_drops_tool_use(self) -> None:
        """A turn cut off at max_tokens does not store its tool_use
        blocks (they did not run) and tells the user."""
        start = mock.MagicMock()
        start.type = 'content_block_start'
        start.content_block.type = 'tool_use'
        start.content_block.id = 'tu-1'
        start.content_block.name = 'patch_blueprint'
        partial = mock.MagicMock()
        partial.type = 'content_block_delta'
        partial.delta.type = 'input_json_delta'
        partial.delta.partial_json = '{"json_schema": {"type'
        stop = mock.MagicMock()
        stop.type = 'content_block_stop'
        done = mock.MagicMock()
        done.type = 'message_delta'
        done.delta.stop_reason = 'max_tokens'
        done.usage = None

        mock_api_client = mock.MagicMock()
        mock_api_client.messages.stream.return_value = self._make_stream_ctx(
            [start, partial, stop, done]
        )
        msg = models.Message(
            id='msg-resp',
            conversation_id='conv-123',
            role='assistant',
            content='',
            created_at=datetime.datetime.now(datetime.UTC),
            sequence=1,
        )
        with (
            mock.patch(
                'imbi.assistant.age_ops.add_message', return_value=msg
            ) as add,
            mock.patch.object(endpoints, '_dispatch_tool_uses') as dispatch,
        ):
            chunks = [
                c
                async for c in endpoints._stream_response(
                    org_id='org-1',
                    api_client=mock_api_client,
                    trace_id='turn',
                    db=mock.AsyncMock(),
                    conversation_id='conv-123',
                    auth_ctx=_make_auth_context(),
                    api_messages=[{'role': 'user', 'content': 'Hi'}],
                    system='System prompt',
                    model='claude-sonnet-4-20250514',
                    max_tokens=4096,
                    is_first_exchange=False,
                    user_message_content='Hi',
                )
            ]

        dispatch.assert_not_called()
        add.assert_called_once()
        final = add.call_args.kwargs
        self.assertNotIn('tool_use', final)
        self.assertIn('4096-token output limit', final['content'])
        self.assertTrue(any('4096-token output limit' in c for c in chunks))

    async def test_persist_tool_round_writes_pair_in_order(self) -> None:
        """``_persist_tool_round`` writes the assistant tool_use
        message and its matching tool_result user message in order,
        without any awaitable between them that could be cancelled.
        """
        db = mock.AsyncMock()
        calls: list[dict[str, typing.Any]] = []

        async def fake_add_message(
            _db: typing.Any, **kwargs: typing.Any
        ) -> None:
            calls.append(kwargs)

        with mock.patch(
            'imbi.assistant.age_ops.add_message',
            side_effect=fake_add_message,
        ):
            await endpoints._persist_tool_round(
                db,
                'conv-abc',
                {'text': 'thinking...', 'usage': None, 'server_blocks': []},
                [{'id': 't1', 'name': 'list', 'input': {}}],
                [
                    {
                        'type': 'tool_result',
                        'tool_use_id': 't1',
                        'content': '{}',
                    }
                ],
            )
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]['role'], 'assistant')
        self.assertEqual(
            calls[0]['tool_use'], [{'id': 't1', 'name': 'list', 'input': {}}]
        )
        self.assertEqual(calls[1]['role'], 'user')
        self.assertEqual(
            calls[1]['tool_results'],
            [{'type': 'tool_result', 'tool_use_id': 't1', 'content': '{}'}],
        )

    async def test_persist_tool_round_completes_after_cancellation(
        self,
    ) -> None:
        """Cancellation of the awaiter must not tear the two writes
        apart — the inner persist coroutine completes both writes
        after its awaiter is cancelled, matching the production
        ``asyncio.shield`` contract in ``_stream_response``.
        """
        db = mock.AsyncMock()
        first_started = asyncio.Event()
        completed: list[str] = []

        async def fake_add_message(
            _db: typing.Any, **kwargs: typing.Any
        ) -> None:
            role = kwargs['role']
            if role == 'assistant':
                first_started.set()
                # Yield to the event loop so the canceller fires
                # between the two writes.
                await asyncio.sleep(0)
            completed.append(role)

        with mock.patch(
            'imbi.assistant.age_ops.add_message',
            side_effect=fake_add_message,
        ):
            inner = asyncio.create_task(
                endpoints._persist_tool_round(
                    db,
                    'conv-xyz',
                    {'text': '', 'usage': None, 'server_blocks': []},
                    [{'id': 't1', 'name': 'list', 'input': {}}],
                    [
                        {
                            'type': 'tool_result',
                            'tool_use_id': 't1',
                            'content': '{}',
                        }
                    ],
                )
            )

            async def awaiter() -> None:
                await asyncio.shield(inner)

            waiter = asyncio.create_task(awaiter())
            await first_started.wait()
            # Simulate the SSE client disconnecting — the awaiter is
            # cancelled but ``asyncio.shield`` keeps ``inner`` alive.
            waiter.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await waiter
            await inner

        # Both writes ran to completion despite the cancellation.
        self.assertEqual(completed, ['assistant', 'user'])

    async def test_stream_api_error(self) -> None:
        import anthropic

        mock_api_client = mock.MagicMock()
        mock_stream_ctx = mock.MagicMock()
        mock_stream_ctx.__aenter__ = mock.AsyncMock(
            side_effect=anthropic.APIError(
                message='Rate limited',
                request=mock.MagicMock(),
                body=None,
            ),
        )
        mock_stream_ctx.__aexit__ = mock.AsyncMock(
            return_value=None,
        )
        mock_api_client.messages.stream.return_value = mock_stream_ctx

        auth_ctx = _make_auth_context()
        db = mock.AsyncMock()
        chunks = []
        async for chunk in endpoints._stream_response(
            org_id='org-1',
            api_client=mock_api_client,
            trace_id='turn',
            db=db,
            conversation_id='conv-123',
            auth_ctx=auth_ctx,
            api_messages=[
                {'role': 'user', 'content': 'Hello'},
            ],
            system='System prompt',
            model='claude-sonnet-4-20250514',
            max_tokens=4096,
            is_first_exchange=False,
            user_message_content='Hello',
        ):
            chunks.append(chunk)

        self.assertEqual(len(chunks), 1)
        self.assertIn('event: error', chunks[0])


class BuildToolsAndSystemTestCase(unittest.IsolatedAsyncioTestCase):
    """_build_tools_and_system aggregates external MCP tools."""

    def setUp(self) -> None:
        self._original_manager = mcp._manager
        settings._assistant_settings = None

    def tearDown(self) -> None:
        mcp._manager = self._original_manager
        external_mcp._managers.clear()
        settings._assistant_settings = None

    async def test_external_tools_included(self) -> None:
        mcp_manager = _make_mock_mcp_manager()
        ext_manager = _make_mock_external_manager()
        ext_manager.get_tools.return_value = [
            {
                'name': 'mcp_svc_thing',
                'description': 'd',
                'input_schema': {},
            }
        ]
        ext_manager.get_tool_names.return_value = ['mcp_svc_thing']
        mcp._manager = mcp_manager
        external_mcp._managers['org-1'] = ext_manager
        missing = mock.AsyncMock(side_effect=resolve.PromptNotFound('x'))
        with (
            mock.patch.dict('os.environ', {}, clear=True),
            mock.patch.object(resolve, 'resolve', missing),
        ):
            tools, system = await endpoints._build_tools_and_system(
                mock.AsyncMock(), mcp_manager, _make_auth_context(), 'org-1'
            )
        assert tools is not None
        names = [t['name'] for t in tools]
        self.assertIn('mcp_svc_thing', names)
        self.assertIn('mcp_svc_thing', system.text)

    async def test_api_tools_load_through_tool_search(self) -> None:
        mcp_manager = _make_mock_mcp_manager()
        mcp_manager.get_tools.return_value = [{'name': 'list_projects'}]
        mcp_manager.get_tool_names.return_value = ['list_projects']
        mcp._manager = mcp_manager
        external_mcp._managers['org-1'] = _make_mock_external_manager()
        missing = mock.AsyncMock(side_effect=resolve.PromptNotFound('x'))
        with (
            mock.patch.dict('os.environ', {}, clear=True),
            mock.patch.object(resolve, 'resolve', missing),
        ):
            tools, system = await endpoints._build_tools_and_system(
                mock.AsyncMock(), mcp_manager, _make_auth_context(), 'org-1'
            )
        assert tools is not None
        self.assertEqual(mcp.TOOL_SEARCH, tools[0])
        self.assertEqual(
            {'name': 'list_projects', 'defer_loading': True}, tools[-1]
        )
        # Only the API tools are deferred.
        self.assertEqual(
            ['list_projects'],
            [t['name'] for t in tools if t.get('defer_loading')],
        )
        self.assertIn('load on demand', system.text)

    async def test_no_api_tools_adds_no_tool_search(self) -> None:
        mcp_manager = _make_mock_mcp_manager()
        mcp._manager = mcp_manager
        external_mcp._managers['org-1'] = _make_mock_external_manager()
        missing = mock.AsyncMock(side_effect=resolve.PromptNotFound('x'))
        with (
            mock.patch.dict('os.environ', {}, clear=True),
            mock.patch.object(resolve, 'resolve', missing),
        ):
            tools, system = await endpoints._build_tools_and_system(
                mock.AsyncMock(), mcp_manager, _make_auth_context(), 'org-1'
            )
        assert tools is not None
        self.assertNotIn(mcp.TOOL_SEARCH, tools)
        self.assertNotIn('load on demand', system.text)

    async def test_uses_the_manager_of_the_conversations_org(self) -> None:
        mcp_manager = _make_mock_mcp_manager()
        mcp._manager = mcp_manager
        get_manager = mock.AsyncMock(
            return_value=_make_mock_external_manager()
        )
        db = mock.AsyncMock()
        missing = mock.AsyncMock(side_effect=resolve.PromptNotFound('x'))
        with (
            mock.patch.dict('os.environ', {}, clear=True),
            mock.patch.object(resolve, 'resolve', missing),
            mock.patch.object(
                endpoints.external_mcp, 'get_manager', get_manager
            ),
        ):
            await endpoints._build_tools_and_system(
                db, mcp_manager, _make_auth_context(), 'org-2'
            )
        get_manager.assert_awaited_once_with(db, 'org-2')


class DispatchToolUsesTestCase(unittest.IsolatedAsyncioTestCase):
    """_dispatch_tool_uses routes to the external manager."""

    def setUp(self) -> None:
        external_mcp._managers['org-1'] = _make_mock_external_manager()
        settings._assistant_settings = None

    def tearDown(self) -> None:
        external_mcp._managers.clear()
        settings._assistant_settings = None

    async def test_external_tool_routed(self) -> None:
        mcp_manager = _make_mock_mcp_manager()
        ext_manager = _make_mock_external_manager()
        ext_manager.has_tool.return_value = True
        ext_manager.execute_tool = mock.AsyncMock(
            return_value=('{"result": 1}', False),
        )
        tool_results: list = []
        tb = {'id': 't1', 'name': 'mcp_svc_thing', 'input': {'a': 1}}
        chunks = []
        async for chunk in endpoints._dispatch_tool_uses(
            [tb],
            tool_results,
            mcp_manager,
            ext_manager,
            _make_auth_context(),
            auth_token=None,
            rebuild={},
            db=mock.MagicMock(),
            org_id='org-1',
        ):
            chunks.append(chunk)
        ext_manager.execute_tool.assert_awaited_once_with(
            'mcp_svc_thing', {'a': 1}
        )
        # OpenAPI manager not consulted for an external tool.
        mcp_manager.execute_tool.assert_not_called()
        self.assertEqual(len(tool_results), 1)
        self.assertEqual(tool_results[0]['content'], '{"result": 1}')
        self.assertTrue(any('event: tool_result' in c for c in chunks))

    async def test_openapi_fallback(self) -> None:
        mcp_manager = _make_mock_mcp_manager()
        mcp_manager.execute_tool = mock.AsyncMock(return_value=('{}', False))
        ext_manager = _make_mock_external_manager()
        ext_manager.has_tool.return_value = False
        tool_results: list = []
        tb = {'id': 't1', 'name': 'api_tool', 'input': {}}
        async for _ in endpoints._dispatch_tool_uses(
            [tb],
            tool_results,
            mcp_manager,
            ext_manager,
            _make_auth_context(),
            auth_token='tok',
            rebuild={},
            db=mock.MagicMock(),
            org_id='org-1',
        ):
            pass
        mcp_manager.execute_tool.assert_awaited_once_with(
            'api_tool', {}, 'tok'
        )

    @mock.patch(
        'imbi.assistant.endpoints.external_mcp.reinitialize',
        new_callable=mock.AsyncMock,
        return_value=(True, 2),
    )
    async def test_server_refresh_tool_rebuilds(
        self, mock_ext_reinit: mock.AsyncMock
    ) -> None:
        mcp_manager = _make_mock_mcp_manager()
        mcp_manager.reinitialize = mock.AsyncMock(return_value=(True, 3))
        ext_manager = _make_mock_external_manager()
        tool_results: list = []
        rebuild: dict = {}
        tb = {'id': 't1', 'name': mcp.REFRESH_TOOL_NAME, 'input': {}}
        with mock.patch.dict('os.environ', {}, clear=True):
            async for _ in endpoints._dispatch_tool_uses(
                [tb],
                tool_results,
                mcp_manager,
                ext_manager,
                _make_auth_context(),
                auth_token=None,
                rebuild=rebuild,
                db=mock.MagicMock(),
                org_id='org-1',
            ):
                pass
        mcp_manager.reinitialize.assert_awaited_once()
        mock_ext_reinit.assert_awaited_once()
        self.assertIn('tools', rebuild)
        self.assertIn('system', rebuild)
        payload = json.loads(tool_results[0]['content'])
        self.assertTrue(payload['success'])
        # Combined total + nested per-source breakdown.
        self.assertEqual(payload['tool_count'], 5)
        self.assertEqual(
            payload['openapi'], {'success': True, 'tool_count': 3}
        )
        self.assertEqual(
            payload['external_mcp'], {'success': True, 'tool_count': 2}
        )

    @mock.patch(
        'imbi.assistant.endpoints.external_mcp.reinitialize',
        new_callable=mock.AsyncMock,
        return_value=(False, 0),
    )
    async def test_server_refresh_tool_no_rebuild_on_failure(
        self, _mock_ext_reinit: mock.AsyncMock
    ) -> None:
        mcp_manager = _make_mock_mcp_manager()
        mcp_manager.reinitialize = mock.AsyncMock(return_value=(False, 0))
        ext_manager = _make_mock_external_manager()
        tool_results: list = []
        rebuild: dict = {}
        tb = {'id': 't1', 'name': mcp.REFRESH_TOOL_NAME, 'input': {}}
        async for _ in endpoints._dispatch_tool_uses(
            [tb],
            tool_results,
            mcp_manager,
            ext_manager,
            _make_auth_context(),
            auth_token=None,
            rebuild=rebuild,
            db=mock.MagicMock(),
            org_id='org-1',
        ):
            pass
        self.assertNotIn('tools', rebuild)
        # Whole-call success is the AND of both sources.
        payload = json.loads(tool_results[0]['content'])
        self.assertFalse(payload['success'])
        self.assertTrue(tool_results[0]['is_error'])

    @mock.patch(
        'imbi.assistant.endpoints.external_mcp.reinitialize',
        new_callable=mock.AsyncMock,
        return_value=(True, 1),
    )
    async def test_server_refresh_tool_handles_exception(
        self, _mock_ext_reinit: mock.AsyncMock
    ) -> None:
        mcp_manager = _make_mock_mcp_manager()
        mcp_manager.reinitialize = mock.AsyncMock(
            side_effect=RuntimeError('boom')
        )
        ext_manager = _make_mock_external_manager()
        tool_results: list = []
        rebuild: dict = {}
        tb = {'id': 't1', 'name': mcp.REFRESH_TOOL_NAME, 'input': {}}
        chunks = []
        async for chunk in endpoints._dispatch_tool_uses(
            [tb],
            tool_results,
            mcp_manager,
            ext_manager,
            _make_auth_context(),
            auth_token=None,
            rebuild=rebuild,
            db=mock.MagicMock(),
            org_id='org-1',
        ):
            chunks.append(chunk)
        # The stream continues with a tool_result rather than aborting.
        # External MCP refresh still succeeded, so a rebuild still
        # happens; the OpenAPI half is reported as a failure with the
        # exception string preserved.
        self.assertIn('tools', rebuild)
        self.assertEqual(len(tool_results), 1)
        payload = json.loads(tool_results[0]['content'])
        self.assertFalse(payload['success'])
        self.assertEqual(payload['openapi']['error'], 'boom')
        self.assertTrue(payload['external_mcp']['success'])
        self.assertTrue(tool_results[0]['is_error'])
        self.assertTrue(any('event: tool_result' in c for c in chunks))

    @mock.patch(
        'imbi.assistant.endpoints.external_mcp.reinitialize',
        new_callable=mock.AsyncMock,
        side_effect=RuntimeError('graph down'),
    )
    async def test_server_refresh_external_failure_isolated(
        self, _mock_ext_reinit: mock.AsyncMock
    ) -> None:
        """An external-MCP reinit failure must not abort the OpenAPI
        refresh — the LLM should still see the OpenAPI half as healthy
        and the external half as errored with the cause string.
        """
        mcp_manager = _make_mock_mcp_manager()
        mcp_manager.reinitialize = mock.AsyncMock(return_value=(True, 4))
        ext_manager = _make_mock_external_manager()
        tool_results: list = []
        rebuild: dict = {}
        tb = {'id': 't1', 'name': mcp.REFRESH_TOOL_NAME, 'input': {}}
        async for _ in endpoints._dispatch_tool_uses(
            [tb],
            tool_results,
            mcp_manager,
            ext_manager,
            _make_auth_context(),
            auth_token=None,
            rebuild=rebuild,
            db=mock.MagicMock(),
            org_id='org-1',
        ):
            pass
        self.assertIn('tools', rebuild)
        payload = json.loads(tool_results[0]['content'])
        self.assertFalse(payload['success'])
        self.assertTrue(payload['openapi']['success'])
        self.assertEqual(payload['external_mcp']['error'], 'graph down')

    async def test_openapi_tool_failure_sets_is_error(self) -> None:
        """When the OpenAPI tool reports a failure, the tool_result
        block must carry ``is_error: true`` and surface the detail —
        otherwise Claude consumes the error JSON as a successful result
        and loops on the same bad input.
        """
        mcp_manager = _make_mock_mcp_manager()
        detail = (
            "Error calling tool 'patch_project': HTTP error 400: "
            "Bad Request - ci_deploy_status: 'Pass' not allowed"
        )
        payload = json.dumps(
            {'error': 'Tool execution failed: patch_project', 'detail': detail}
        )
        mcp_manager.execute_tool = mock.AsyncMock(return_value=(payload, True))
        ext_manager = _make_mock_external_manager()
        ext_manager.has_tool.return_value = False
        tool_results: list = []
        tb = {'id': 't1', 'name': 'patch_project', 'input': {}}
        async for _ in endpoints._dispatch_tool_uses(
            [tb],
            tool_results,
            mcp_manager,
            ext_manager,
            _make_auth_context(),
            auth_token=None,
            rebuild={},
            db=mock.MagicMock(),
            org_id='org-1',
        ):
            pass
        self.assertEqual(len(tool_results), 1)
        self.assertIs(tool_results[0]['is_error'], True)
        self.assertIn('ci_deploy_status', tool_results[0]['content'])

    async def test_external_tool_failure_sets_is_error(self) -> None:
        """Same flag-propagation guarantee for external MCP tools."""
        mcp_manager = _make_mock_mcp_manager()
        ext_manager = _make_mock_external_manager()
        ext_manager.has_tool.return_value = True
        ext_manager.execute_tool = mock.AsyncMock(
            return_value=('{"error":"down","detail":"boom"}', True)
        )
        tool_results: list = []
        tb = {'id': 't1', 'name': 'mcp_svc_x', 'input': {}}
        async for _ in endpoints._dispatch_tool_uses(
            [tb],
            tool_results,
            mcp_manager,
            ext_manager,
            _make_auth_context(),
            auth_token=None,
            rebuild={},
            db=mock.MagicMock(),
            org_id='org-1',
        ):
            pass
        self.assertEqual(len(tool_results), 1)
        self.assertIs(tool_results[0]['is_error'], True)
        self.assertIn('boom', tool_results[0]['content'])

    async def test_openapi_tool_success_omits_is_error(self) -> None:
        """Successful tool calls must not set ``is_error``."""
        mcp_manager = _make_mock_mcp_manager()
        ext_manager = _make_mock_external_manager()
        ext_manager.has_tool.return_value = False
        tool_results: list = []
        tb = {'id': 't1', 'name': 'list_projects', 'input': {}}
        async for _ in endpoints._dispatch_tool_uses(
            [tb],
            tool_results,
            mcp_manager,
            ext_manager,
            _make_auth_context(),
            auth_token=None,
            rebuild={},
            db=mock.MagicMock(),
            org_id='org-1',
        ):
            pass
        self.assertEqual(len(tool_results), 1)
        self.assertNotIn('is_error', tool_results[0])

    async def test_client_tool_routed(self) -> None:
        mcp_manager = _make_mock_mcp_manager()
        ext_manager = _make_mock_external_manager()
        tool_results: list = []
        tb = {
            'id': 't1',
            'name': client_tools.get_tool_names()[0],
            'input': {'x': 1},
        }
        chunks = []
        async for chunk in endpoints._dispatch_tool_uses(
            [tb],
            tool_results,
            mcp_manager,
            ext_manager,
            _make_auth_context(),
            auth_token=None,
            rebuild={},
            db=mock.MagicMock(),
            org_id='org-1',
        ):
            chunks.append(chunk)
        self.assertTrue(any('event: client_action' in c for c in chunks))
        self.assertEqual(len(tool_results), 1)


class ToolResultTruncationTestCase(unittest.TestCase):
    """A single oversized tool result must not overflow the context
    window: it is truncated with a recovery notice before it enters the
    conversation (and, crucially, before it is persisted).
    """

    def setUp(self) -> None:
        settings._assistant_settings = None

    def tearDown(self) -> None:
        settings._assistant_settings = None

    def _set_limit(self, limit: int) -> None:
        settings._assistant_settings = settings.Assistant(
            _env_file=None,
            max_tool_result_chars=limit,
        )

    def test_result_under_limit_unchanged(self) -> None:
        self._set_limit(100)
        block = endpoints._tool_result_block('t1', 'small', False)
        self.assertEqual(block['content'], 'small')

    def test_result_over_limit_truncated(self) -> None:
        self._set_limit(50)
        content = 'x' * 500
        block = endpoints._tool_result_block('t1', content, False)
        self.assertTrue(block['content'].startswith('x' * 50))
        self.assertIn('truncated', block['content'])
        self.assertIn('slim=true', block['content'])
        # The kept prefix plus a short notice, not the full payload.
        self.assertLess(len(block['content']), len(content))

    def test_error_flag_preserved_when_truncated(self) -> None:
        self._set_limit(50)
        block = endpoints._tool_result_block('t1', 'y' * 500, True)
        self.assertIs(block['is_error'], True)

    def test_limit_disabled_when_non_positive(self) -> None:
        self._set_limit(0)
        content = 'x' * 10_000
        block = endpoints._tool_result_block('t1', content, False)
        self.assertEqual(block['content'], content)


@mock.patch('imbi.common.graph.parse_agtype', side_effect=lambda x: x)
class MemberOrgIdTestCase(unittest.IsolatedAsyncioTestCase):
    async def call(self, rows: list[dict[str, object]]) -> str:
        db = mock.AsyncMock()
        db.execute.return_value = rows
        return await endpoints.member_org_id(
            org_slug='acme', db=db, auth_ctx=_make_auth_context()
        )

    async def test_member_gets_the_id(self, _: object) -> None:
        self.assertEqual(
            await self.call([{'id': 'org-1', 'member': True}]), 'org-1'
        )

    async def test_non_member_is_403(self, _: object) -> None:
        with self.assertRaises(fastapi.HTTPException) as ctx:
            await self.call([{'id': 'org-1', 'member': False}])
        self.assertEqual(ctx.exception.status_code, 403)

    async def test_unknown_or_id_less_organization_is_404(
        self, _: object
    ) -> None:
        for rows in ([], [{'id': None, 'member': True}]):
            with self.assertRaises(fastapi.HTTPException) as ctx:
                await self.call(rows)
            self.assertEqual(ctx.exception.status_code, 404)
