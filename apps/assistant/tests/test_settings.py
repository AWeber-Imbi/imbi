"""Tests for assistant settings module."""

import os
import unittest
from unittest import mock

from imbi.assistant import settings


class AssistantSettingsTestCase(unittest.TestCase):
    """Test cases for Assistant settings model."""

    def setUp(self) -> None:
        settings._assistant_settings = None

    def tearDown(self) -> None:
        settings._assistant_settings = None

    @mock.patch.dict(os.environ, {}, clear=True)
    def test_default_settings(self) -> None:
        """Test default settings values."""
        s = settings.Assistant(
            _env_file=None,
        )
        self.assertFalse(s.enabled)
        self.assertEqual(s.api_token, '')
        self.assertEqual(s.model, 'claude-sonnet-4-6')
        self.assertEqual(s.max_tokens, 16384)
        self.assertEqual(s.max_conversation_turns, 100)
        self.assertIsNone(s.system_prompt)
        self.assertEqual(s.api_url, 'http://localhost:8000')
        self.assertEqual(s.max_tool_rounds, 10)
        self.assertEqual(s.max_tool_result_chars, 120_000)

    @mock.patch.dict(
        os.environ,
        {'IMBI_ASSISTANT_API_TOKEN': 'ik_1_secret'},
        clear=True,
    )
    def test_auto_enable_with_api_token(self) -> None:
        """The API token of the service account enables it."""
        s = settings.Assistant(
            _env_file=None,
        )
        self.assertTrue(s.enabled)

    @mock.patch.dict(
        os.environ, {'ANTHROPIC_API_KEY': 'sk-test-123'}, clear=True
    )
    def test_an_api_key_does_not_enable_it(self) -> None:
        """The assistant calls models through imbi-api (#1046)."""
        s = settings.Assistant(
            _env_file=None,
        )
        self.assertFalse(s.enabled)

    @mock.patch.dict(
        os.environ,
        {
            'IMBI_ASSISTANT_API_TOKEN': 'ik_1_secret',
            'IMBI_ASSISTANT_ENABLED': 'true',
        },
        clear=True,
    )
    def test_explicit_enable(self) -> None:
        """Test explicit enable with the API token."""
        s = settings.Assistant(
            _env_file=None,
        )
        self.assertTrue(s.enabled)

    @mock.patch.dict(os.environ, {}, clear=True)
    def test_get_assistant_settings_singleton(self) -> None:
        """Test singleton pattern for get_assistant_settings."""
        with (
            mock.patch.object(
                settings.Assistant,
                '__init__',
                return_value=None,
            ),
            mock.patch.object(
                settings.Assistant,
                'model_post_init',
                return_value=None,
            ),
        ):
            s1 = settings.get_assistant_settings()
            s2 = settings.get_assistant_settings()
            self.assertIs(s1, s2)

    @mock.patch.dict(
        os.environ,
        {'IMBI_ASSISTANT_MODEL': 'claude-opus-4-20250514'},
        clear=True,
    )
    def test_custom_model(self) -> None:
        """Test custom model configuration."""
        s = settings.Assistant(
            _env_file=None,
        )
        self.assertEqual(s.model, 'claude-opus-4-20250514')

    @mock.patch.dict(os.environ, {}, clear=True)
    def test_api_prefix_empty_when_url_unset(self) -> None:
        """Test api_prefix is empty when URL is not set."""
        s = settings.Assistant(_env_file=None)
        self.assertEqual(s.api_prefix, '')

    @mock.patch.dict(
        os.environ,
        {'IMBI_ASSISTANT_URL': 'https://imbi.example.com/assistant'},
        clear=True,
    )
    def test_api_prefix_from_full_url(self) -> None:
        """Test api_prefix derived from a full URL with path."""
        s = settings.Assistant(_env_file=None)
        self.assertEqual(s.api_prefix, '/assistant')

    @mock.patch.dict(
        os.environ,
        {'IMBI_ASSISTANT_URL': 'https://imbi.example.com'},
        clear=True,
    )
    def test_api_prefix_empty_for_url_without_path(self) -> None:
        """Test api_prefix is empty when URL has no path component."""
        s = settings.Assistant(_env_file=None)
        self.assertEqual(s.api_prefix, '')

    @mock.patch.dict(
        os.environ,
        {'IMBI_ASSISTANT_URL': '/assistant'},
        clear=True,
    )
    def test_api_prefix_from_absolute_path(self) -> None:
        """Test api_prefix accepts an absolute path."""
        s = settings.Assistant(_env_file=None)
        self.assertEqual(s.api_prefix, '/assistant')

    @mock.patch.dict(
        os.environ,
        {'IMBI_ASSISTANT_URL': 'assistant'},
        clear=True,
    )
    def test_api_prefix_rejects_relative_path(self) -> None:
        """Test api_prefix raises when URL has no scheme or leading slash."""
        s = settings.Assistant(_env_file=None)
        with self.assertRaises(ValueError) as ctx:
            _ = s.api_prefix
        self.assertIn('IMBI_ASSISTANT_URL', str(ctx.exception))
