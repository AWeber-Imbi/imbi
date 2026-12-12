"""Tests for the shared Anthropic client wrapper."""

import hashlib
import os
import typing
import unittest
import unittest.mock
from collections import abc

import anthropic
import pydantic
from posthog.ai import anthropic as ph_anthropic

from imbi.common.llm import (
    AnthropicClient,
    AnthropicSettings,
    CompletionResult,
    _extract_json,
)


class _ReleaseNotes(pydantic.BaseModel):
    bump: str
    version: str
    reasoning: str
    notes_markdown: str


def _fallback() -> _ReleaseNotes:
    return _ReleaseNotes(
        bump='patch',
        version='0.0.0',
        reasoning='fallback',
        notes_markdown='_AI unavailable._',
    )


def _stream(**final_message: typing.Any) -> unittest.mock.MagicMock:
    """A fake ``messages.stream``; ``final_message`` configures the
    ``AsyncMock`` for ``get_final_message``."""
    stream = unittest.mock.MagicMock()
    stream.return_value.__aenter__.return_value.get_final_message = (
        unittest.mock.AsyncMock(**final_message)
    )
    return stream


class ExtractJsonTestCase(unittest.TestCase):
    def test_pulls_first_object(self) -> None:
        payload = 'preamble {"a": 1, "b": "two"} trailing'
        self.assertEqual(_extract_json(payload), {'a': 1, 'b': 'two'})

    def test_handles_nested_object(self) -> None:
        payload = '{"a": {"b": 1}, "c": 2}'
        self.assertEqual(_extract_json(payload), {'a': {'b': 1}, 'c': 2})

    def test_returns_none_when_missing(self) -> None:
        self.assertIsNone(_extract_json('no json here'))

    def test_returns_none_when_invalid_json(self) -> None:
        self.assertIsNone(_extract_json('{"oops":}'))


class SettingsTestCase(unittest.TestCase):
    def test_defaults(self) -> None:
        with unittest.mock.patch.dict('os.environ', {}, clear=True):
            settings = AnthropicSettings(_env_file=None)  # type: ignore[call-arg]
        self.assertEqual(settings.default_model, 'claude-haiku-5-5')
        self.assertEqual(settings.timeout, 30.0)
        self.assertIsNone(settings.api_key)

    def test_picks_up_env_api_key(self) -> None:
        with unittest.mock.patch.dict(
            'os.environ', {'ANTHROPIC_API_KEY': 'sk-test'}, clear=True
        ):
            settings = AnthropicSettings(_env_file=None)  # type: ignore[call-arg]
        self.assertIsNotNone(settings.api_key)
        assert settings.api_key is not None
        self.assertEqual(settings.api_key.get_secret_value(), 'sk-test')


class CompleteJsonTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_returns_fallback_when_unavailable(self) -> None:
        with unittest.mock.patch.dict('os.environ', {}, clear=True):
            client = AnthropicClient(
                settings=AnthropicSettings(_env_file=None),  # type: ignore[call-arg]
            )
        self.assertFalse(client.available)
        result = await client.complete_json(
            'prompt',
            schema=_ReleaseNotes,
            fallback=_fallback(),
        )
        self.assertTrue(result.degraded)
        self.assertEqual(result.data.version, '0.0.0')

    async def test_happy_path_returns_parsed_payload(self) -> None:
        fake = unittest.mock.MagicMock()
        fake.messages.stream = _stream(
            return_value=unittest.mock.MagicMock(
                content=[
                    unittest.mock.MagicMock(
                        type='text',
                        text=(
                            'thinking…\n'
                            '{"bump": "minor", "version": "1.1.0", '
                            '"reasoning": "added foo", '
                            '"notes_markdown": "## Foo"}'
                        ),
                    )
                ]
            )
        )
        client = AnthropicClient(
            settings=AnthropicSettings(_env_file=None),  # type: ignore[call-arg]
            client=fake,
        )
        self.assertTrue(client.available)
        result = await client.complete_json(
            'draft notes',
            schema=_ReleaseNotes,
            fallback=_fallback(),
            system='You are a release-notes writer.',
            cache_system_prompt=True,
        )
        self.assertFalse(result.degraded)
        self.assertIsNone(result.degraded_reason)
        self.assertEqual(result.data.bump, 'minor')
        self.assertEqual(result.data.version, '1.1.0')
        kwargs = fake.messages.stream.call_args.kwargs
        self.assertEqual(kwargs['model'], 'claude-haiku-5-5')
        # A 1024-token default cut off release-note drafts for ~90 commits.
        self.assertEqual(kwargs['max_tokens'], 128_000)
        # cache_system_prompt converts the string into a cache-control block.
        self.assertIsInstance(kwargs['system'], list)
        self.assertEqual(
            kwargs['system'][0]['cache_control'], {'type': 'ephemeral'}
        )

    async def test_returns_fallback_when_response_has_no_json(self) -> None:
        fake = unittest.mock.MagicMock()
        fake.messages.stream = _stream(
            return_value=unittest.mock.MagicMock(
                content=[unittest.mock.MagicMock(type='text', text='hello')]
            )
        )
        client = AnthropicClient(
            settings=AnthropicSettings(_env_file=None),  # type: ignore[call-arg]
            client=fake,
        )
        result = await client.complete_json(
            'p', schema=_ReleaseNotes, fallback=_fallback()
        )
        self.assertTrue(result.degraded)

    async def test_returns_fallback_when_truncated(self) -> None:
        fake = unittest.mock.MagicMock()
        fake.messages.stream = _stream(
            return_value=unittest.mock.MagicMock(
                stop_reason='max_tokens',
                content=[
                    unittest.mock.MagicMock(
                        type='text',
                        text='{"bump": "minor", "notes_markdown": "## Fo',
                    )
                ],
            )
        )
        client = AnthropicClient(
            settings=AnthropicSettings(_env_file=None),  # type: ignore[call-arg]
            client=fake,
        )
        with self.assertLogs('imbi.common.llm', 'WARNING') as logs:
            result = await client.complete_json(
                'p', schema=_ReleaseNotes, fallback=_fallback(), max_tokens=50
            )
        self.assertTrue(result.degraded)
        self.assertEqual(result.degraded_reason, 'truncated')
        self.assertEqual(result.data, _fallback())
        self.assertIn('max_tokens=50', logs.output[0])
        self.assertEqual(
            logs.records[0].funcName, 'test_returns_fallback_when_truncated'
        )

    async def test_returns_fallback_on_validation_error(self) -> None:
        fake = unittest.mock.MagicMock()
        fake.messages.stream = _stream(
            return_value=unittest.mock.MagicMock(
                content=[
                    unittest.mock.MagicMock(
                        type='text',
                        text='{"bump": "minor"}',
                    )
                ]
            )
        )
        client = AnthropicClient(
            settings=AnthropicSettings(_env_file=None),  # type: ignore[call-arg]
            client=fake,
        )
        result = await client.complete_json(
            'p', schema=_ReleaseNotes, fallback=_fallback()
        )
        self.assertTrue(result.degraded)

    async def test_returns_fallback_on_api_exception(self) -> None:
        fake = unittest.mock.MagicMock()
        fake.messages.stream = _stream(side_effect=RuntimeError('boom'))
        client = AnthropicClient(
            settings=AnthropicSettings(_env_file=None),  # type: ignore[call-arg]
            client=fake,
        )
        result = await client.complete_json(
            'p', schema=_ReleaseNotes, fallback=_fallback()
        )
        self.assertTrue(result.degraded)

    async def test_aclose_closes_underlying_client(self) -> None:
        fake = unittest.mock.MagicMock()
        fake.close = unittest.mock.AsyncMock()
        client = AnthropicClient(
            settings=AnthropicSettings(_env_file=None),  # type: ignore[call-arg]
            client=fake,
        )
        await client.aclose()
        fake.close.assert_awaited_once()
        self.assertFalse(client.available)


class ObservabilityTestCase(unittest.IsolatedAsyncioTestCase):
    """With ``POSTHOG_AI_OBSERVABILITY``, calls go through the PostHog
    wrapper with the principal and one trace each (#1179)."""

    def _client(self) -> AnthropicClient:
        return AnthropicClient(
            settings=AnthropicSettings(
                _env_file=None, ANTHROPIC_API_KEY='sk-x'
            ),  # type: ignore[call-arg]
        )

    async def _call(
        self, client: AnthropicClient
    ) -> abc.Mapping[str, typing.Any]:
        stream = _stream(return_value=unittest.mock.MagicMock(content=[]))
        with unittest.mock.patch.object(
            client._client.messages,  # type: ignore[union-attr]
            'stream',
            stream,
        ):
            await client.complete_json(
                'p',
                schema=_ReleaseNotes,
                fallback=_fallback(),
                subject='A@B.c',
            )
        return stream.call_args.kwargs

    @unittest.mock.patch('imbi.common.posthog.init', return_value=True)
    @unittest.mock.patch.dict(
        os.environ,
        {'POSTHOG_API_KEY': 'phc_x', 'POSTHOG_AI_OBSERVABILITY': 'true'},
        clear=True,
    )
    async def test_wrapper_gets_the_principal(
        self, _init: unittest.mock.MagicMock
    ) -> None:
        client = self._client()
        self.assertIsInstance(client._client, ph_anthropic.AsyncAnthropic)
        kwargs = await self._call(client)
        self.assertEqual(
            kwargs['posthog_distinct_id'], hashlib.sha256(b'a@b.c').hexdigest()
        )
        self.assertTrue(kwargs['posthog_trace_id'])
        self.assertEqual(
            kwargs['posthog_properties'], {'$ai_session_id': None}
        )

    @unittest.mock.patch.dict(
        os.environ, {'POSTHOG_API_KEY': 'phc_x'}, clear=True
    )
    async def test_plain_client_gets_no_posthog_arguments(self) -> None:
        client = self._client()
        self.assertIs(type(client._client), anthropic.AsyncAnthropic)
        kwargs = await self._call(client)
        self.assertFalse([k for k in kwargs if k.startswith('posthog_')])


class CompletionResultTestCase(unittest.TestCase):
    def test_default_not_degraded(self) -> None:
        result: CompletionResult[_ReleaseNotes] = CompletionResult(
            data=_fallback()
        )
        self.assertFalse(result.degraded)
