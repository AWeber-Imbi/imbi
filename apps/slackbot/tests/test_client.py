import hashlib
import json
from unittest import mock

import anthropic
import httpx
import posthog

from apps.slackbot.tests import helpers
from imbi.slackbot import client, settings

_ENV: dict[str, str | None] = {
    'ANTHROPIC_API_KEY': None,
    'IMBI_SLACKBOT_API_TOKEN': 'ik_1_secret',
    'IMBI_INTERNAL_API_URL': 'http://imbi-api:8000',
    'IMBI_API_URL': None,
    'SLACK_BOT_TOKEN': 'xoxb',
    'SLACK_APP_TOKEN': 'xapp',
    'IMBI_SLACKBOT_ENABLED': None,
    'POSTHOG_API_KEY': None,
    'POSTHOG_AI_OBSERVABILITY': None,
}


class ClientTests(helpers.TestCase):
    def setUp(self) -> None:
        super().setUp()
        settings._slackbot_settings = None

    async def asyncTearDown(self) -> None:
        await client.aclose()
        settings._slackbot_settings = None
        await super().asyncTearDown()

    async def test_disabled(self) -> None:
        with self.override_environment(
            **{**_ENV, 'IMBI_SLACKBOT_API_TOKEN': None}
        ):
            await client.initialize()
        self.assertFalse(client.is_available())

    async def test_an_api_key_does_not_enable_it(self) -> None:
        # The bot has no provider credential (#1046).
        with self.override_environment(
            **{
                **_ENV,
                'IMBI_SLACKBOT_API_TOKEN': None,
                'ANTHROPIC_API_KEY': 'sk-test',
                'IMBI_SLACKBOT_ENABLED': 'true',
            }
        ):
            await client.initialize()
        self.assertFalse(client.is_available())
        with self.assertRaises(RuntimeError):
            client.client_for('a@b.c', 'acme', None)

    async def test_enabled_with_the_api_token(self) -> None:
        with self.override_environment(**_ENV):
            await client.initialize()
            self.assertTrue(client.is_available())
            await client.aclose()
        self.assertFalse(client.is_available())

    async def test_calls_go_to_imbi_api(self) -> None:
        seen: list[httpx.Request] = []

        def handle(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(
                200,
                json={
                    'id': 'msg_1',
                    'type': 'message',
                    'role': 'assistant',
                    'model': 'claude-x',
                    'content': [{'type': 'text', 'text': 'hi'}],
                    'stop_reason': 'end_turn',
                    'usage': {'input_tokens': 1, 'output_tokens': 1},
                },
            )

        with self.override_environment(**_ENV):
            await client.initialize()
            assert client._clients is not None
            await client._clients.aclose()
            client._clients._http = httpx.AsyncClient(
                transport=httpx.MockTransport(handle)
            )
            api = client.client_for('ada@example.com', 'acme', 'aim-1')
            await api.messages.create(
                model='claude-x',
                max_tokens=5,
                messages=[{'role': 'user', 'content': 'hello'}],
            )
        (request,) = seen
        self.assertEqual(
            str(request.url), 'http://imbi-api:8000/ai/v1/messages'
        )
        self.assertEqual(
            request.headers['authorization'], 'Bearer ik_1_secret'
        )
        self.assertEqual(request.headers['x-imbi-user'], 'ada@example.com')
        self.assertEqual(request.headers['x-imbi-org'], 'acme')
        self.assertEqual(request.headers['x-imbi-ai-model'], 'aim-1')
        self.assertEqual(json.loads(request.content)['model'], 'claude-x')


class ObservabilityTests(helpers.TestCase):
    """AI observability swaps in the PostHog wrapper (POSTHOG_*)."""

    def setUp(self) -> None:
        super().setUp()
        settings._slackbot_settings = None

    async def asyncTearDown(self) -> None:
        await client.aclose()
        posthog.default_client = None  # the wrapper made a global client
        settings._slackbot_settings = None
        await super().asyncTearDown()

    async def test_plain_client_when_switch_off(self) -> None:
        with self.override_environment(**{**_ENV, 'POSTHOG_API_KEY': 'phc_x'}):
            await client.initialize()
        self.assertIs(
            type(client.client_for('a@b.c', 'acme', None)),
            anthropic.AsyncAnthropic,
        )
        self.assertEqual(client.tracking('a@b.c', 'turn', 'thread'), {})

    @mock.patch('imbi.common.posthog.init', return_value=True)
    async def test_wrapper_when_switch_on(self, _init: mock.MagicMock) -> None:
        from posthog.ai.anthropic import AsyncAnthropic

        with self.override_environment(
            **{
                **_ENV,
                'POSTHOG_API_KEY': 'phc_x',
                'POSTHOG_AI_OBSERVABILITY': 'true',
            }
        ):
            await client.initialize()
        self.assertIsInstance(
            client.client_for('a@b.c', 'acme', None), AsyncAnthropic
        )
        self.assertEqual(
            client.tracking('A@B.c', 'turn', 'thread'),
            {
                'posthog_distinct_id': hashlib.sha256(b'a@b.c').hexdigest(),
                'posthog_trace_id': 'turn',
                'posthog_properties': {'$ai_session_id': 'thread'},
            },
        )
