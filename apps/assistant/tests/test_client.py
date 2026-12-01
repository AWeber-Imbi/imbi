"""Tests for assistant client module."""

import hashlib
import json
import os
import unittest
from unittest import mock

import anthropic
import httpx
import posthog

from imbi.assistant import client, settings

_ENV = {
    'IMBI_ASSISTANT_API_TOKEN': 'ik_1_secret',
    'IMBI_INTERNAL_API_URL': 'http://imbi-api:8000',
}

_MESSAGE = {
    'id': 'msg_1',
    'type': 'message',
    'role': 'assistant',
    'model': 'claude-x',
    'content': [{'type': 'text', 'text': 'hi'}],
    'stop_reason': 'end_turn',
    'usage': {'input_tokens': 1, 'output_tokens': 1},
}


class ClientTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await client.aclose()
        settings._assistant_settings = None

    async def asyncTearDown(self) -> None:
        await client.aclose()
        settings._assistant_settings = None
        await super().asyncTearDown()

    @mock.patch.dict(os.environ, {}, clear=True)
    async def test_initialize_disabled(self) -> None:
        await client.initialize()
        self.assertFalse(client.is_available())

    @mock.patch.dict(
        os.environ,
        {'IMBI_ASSISTANT_ENABLED': 'true', 'ANTHROPIC_API_KEY': 'sk-x'},
        clear=True,
    )
    async def test_an_api_key_does_not_enable_it(self) -> None:
        # The assistant has no provider credential (#1046).
        await client.initialize()
        self.assertFalse(client.is_available())
        with self.assertRaises(RuntimeError) as ctx:
            client.client_for('a@b.c', 'acme', None)
        self.assertIn('IMBI_ASSISTANT_API_TOKEN', str(ctx.exception))

    @mock.patch.dict(os.environ, _ENV, clear=True)
    async def test_aclose(self) -> None:
        await client.initialize()
        self.assertTrue(client.is_available())
        await client.aclose()
        self.assertFalse(client.is_available())
        await client.aclose()  # Does not raise

    @mock.patch.dict(
        os.environ,
        {
            **_ENV,
            'IMBI_API_URL': 'https://imbi.example.com/api',
            'ANTHROPIC_API_KEY': 'sk-not-sent',
        },
        clear=True,
    )
    async def test_calls_go_to_imbi_api(self) -> None:
        seen: list[httpx.Request] = []

        def handle(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json=_MESSAGE)

        await client.initialize()
        assert client._clients is not None
        await client._clients.aclose()
        client._clients._http = httpx.AsyncClient(
            transport=httpx.MockTransport(handle)
        )
        for ai_model_id in ('aim-1', None):
            with self.subTest(ai_model_id=ai_model_id):
                seen.clear()
                api = client.client_for('ada@example.com', 'acme', ai_model_id)
                await api.messages.create(
                    model='claude-x',
                    max_tokens=5,
                    messages=[{'role': 'user', 'content': 'hello'}],
                )
                (request,) = seen
                self.assertEqual(
                    str(request.url),
                    'http://imbi-api:8000/api/ai/v1/messages',
                )
                headers = request.headers
                self.assertEqual(
                    headers['authorization'], 'Bearer ik_1_secret'
                )
                # The key of the environment is never sent.
                self.assertNotIn('x-api-key', headers)
                self.assertEqual(headers['x-imbi-user'], 'ada@example.com')
                self.assertEqual(headers['x-imbi-org'], 'acme')
                self.assertEqual(headers.get('x-imbi-ai-model'), ai_model_id)
                self.assertEqual(
                    json.loads(request.content)['model'], 'claude-x'
                )


class ObservabilityTestCase(unittest.IsolatedAsyncioTestCase):
    """AI observability swaps in the PostHog wrapper (POSTHOG_*)."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        settings._assistant_settings = None

    async def asyncTearDown(self) -> None:
        await client.aclose()
        posthog.default_client = None  # the wrapper made a global client
        settings._assistant_settings = None
        await super().asyncTearDown()

    @mock.patch.dict(
        os.environ, {**_ENV, 'POSTHOG_API_KEY': 'phc_x'}, clear=True
    )
    async def test_plain_client_when_switch_off(self) -> None:
        await client.initialize()
        self.assertIs(
            type(client.client_for('a@b.c', 'acme', None)),
            anthropic.AsyncAnthropic,
        )
        self.assertEqual(client.tracking('a@b.c', 'turn', 'conv'), {})

    @mock.patch('imbi.common.posthog.init', return_value=True)
    @mock.patch.dict(
        os.environ,
        {
            **_ENV,
            'POSTHOG_API_KEY': 'phc_x',
            'POSTHOG_AI_OBSERVABILITY': 'true',
        },
        clear=True,
    )
    async def test_wrapper_when_switch_on(self, _init: mock.MagicMock) -> None:
        from posthog.ai.anthropic import AsyncAnthropic

        await client.initialize()
        self.assertIsInstance(
            client.client_for('a@b.c', 'acme', None), AsyncAnthropic
        )
        self.assertEqual(
            client.tracking('A@B.c', 'turn', 'conv'),
            {
                'posthog_distinct_id': hashlib.sha256(b'a@b.c').hexdigest(),
                'posthog_trace_id': 'turn',
                'posthog_properties': {'$ai_session_id': 'conv'},
            },
        )
