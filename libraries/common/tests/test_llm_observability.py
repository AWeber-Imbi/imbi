import hashlib
import os
import typing
import unittest
from unittest import mock

import anthropic
from posthog.ai import anthropic as ph_anthropic

from imbi.common.llm import observability


class ObservabilityTestCase(unittest.TestCase):
    @mock.patch.dict(os.environ, {'POSTHOG_API_KEY': 'phc_x'}, clear=True)
    def test_plain_client_when_switch_off(self) -> None:
        self.assertIs(observability.client_class(), anthropic.AsyncAnthropic)

    @mock.patch('imbi.common.posthog.init', return_value=True)
    @mock.patch.dict(
        os.environ,
        {'POSTHOG_API_KEY': 'phc_x', 'POSTHOG_AI_OBSERVABILITY': 'true'},
        clear=True,
    )
    def test_wrapper_when_switch_on(self, _init: mock.MagicMock) -> None:
        self.assertIs(
            observability.client_class(), ph_anthropic.AsyncAnthropic
        )

    def test_tracking(self) -> None:
        self.assertEqual(
            observability.tracking('A@B.c', 'trace', 'session'),
            {
                'posthog_distinct_id': hashlib.sha256(b'a@b.c').hexdigest(),
                'posthog_trace_id': 'trace',
                'posthog_properties': {'$ai_session_id': 'session'},
            },
        )


class CaptureGenerationTestCase(unittest.TestCase):
    def _capture(self, **kwargs: typing.Any) -> None:
        observability.capture_generation(
            'A@B.c',
            'call-1',
            'run-1',
            span_name='p/x@1',
            provider='anthropic',
            model='claude',
            latency=1.5,
            system='Be brief.',
            messages=[{'role': 'user', 'content': 'hi'}],
            text='hello',
            input_tokens=10,
            **kwargs,
        )

    @mock.patch.dict(os.environ, {'POSTHOG_API_KEY': 'phc_x'}, clear=True)
    @mock.patch('posthog.capture_ai')
    def test_nothing_when_switch_off(self, capture: mock.MagicMock) -> None:
        self._capture()
        capture.assert_not_called()

    @mock.patch('imbi.common.posthog.init', return_value=True)
    @mock.patch.dict(
        os.environ,
        {'POSTHOG_API_KEY': 'phc_x', 'POSTHOG_AI_OBSERVABILITY': 'true'},
        clear=True,
    )
    @mock.patch('posthog.capture_ai')
    def test_event(self, capture: mock.MagicMock, _init: mock.Mock) -> None:
        for privacy in (True, False):
            with mock.patch('posthog.privacy_mode', privacy):
                self._capture(error='rate_limited')
            args, kwargs = capture.call_args
            self.assertEqual(args, ('$ai_generation',))
            self.assertEqual(
                kwargs['distinct_id'], hashlib.sha256(b'a@b.c').hexdigest()
            )
            props = kwargs['properties']
            self.assertEqual(props['$ai_trace_id'], 'call-1')
            self.assertEqual(props['$ai_session_id'], 'run-1')
            self.assertEqual(props['$ai_input_tokens'], 10)
            self.assertNotIn('$ai_output_tokens', props)
            self.assertNotIn('$ai_cache_reporting_exclusive', props)
            self.assertTrue(props['$ai_is_error'])
            self.assertEqual(props['$ai_error'], 'rate_limited')
            self.assertEqual(
                props.get('$ai_input'),
                None
                if privacy
                else [
                    {'role': 'system', 'content': 'Be brief.'},
                    {'role': 'user', 'content': 'hi'},
                ],
            )
            self.assertEqual('$ai_output_choices' in props, not privacy)

    @mock.patch('imbi.common.posthog.init', return_value=True)
    @mock.patch.dict(
        os.environ,
        {'POSTHOG_API_KEY': 'phc_x', 'POSTHOG_AI_OBSERVABILITY': 'true'},
        clear=True,
    )
    @mock.patch('posthog.capture_ai')
    def test_cache_reads_are_exclusive(
        self, capture: mock.MagicMock, _init: mock.Mock
    ) -> None:
        self._capture(cache_read_tokens=5)
        props = capture.call_args.kwargs['properties']
        self.assertEqual(props['$ai_cache_read_input_tokens'], 5)
        self.assertIs(props['$ai_cache_reporting_exclusive'], True)
