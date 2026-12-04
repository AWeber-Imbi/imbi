import hashlib
import json
import time
import typing
import unittest
from unittest import mock

import fastapi
import posthog as posthog_sdk
from fastapi import testclient
from posthog.integrations import asgi

from imbi.common import posthog

_ENV = {'POSTHOG_API_KEY': 'phc_test', 'SERVICE': 'imbi-test'}


class PostHogTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.events: list[dict[str, typing.Any]] = []
        # An earlier test on the same worker can leave the module started.
        self._reset()
        self.addCleanup(self._reset)

    @staticmethod
    def _reset() -> None:
        if posthog_sdk.default_client is not None:
            posthog_sdk.default_client.disabled = True
        posthog_sdk.default_client = None
        posthog._started = False
        posthog_sdk.api_key = None
        posthog_sdk.before_send = None
        posthog_sdk.super_properties = None

    def _record(self) -> None:
        """Keep each event after Imbi's scrubber, and send none."""
        # Module-level calls copy this setting onto the client each time.
        scrub = posthog_sdk.before_send
        assert scrub is not None

        def keep(message: dict[str, typing.Any]) -> None:
            self.events.append(scrub(message))

        posthog_sdk.before_send = keep
        posthog_sdk.setup()

    def _app(self) -> fastapi.FastAPI:
        app = fastapi.FastAPI()

        @app.get('/boom')
        async def boom() -> None:
            # Built at run time: the source context lines PostHog sends
            # must not contain it, only a frame variable could.
            handle = 'imh_' + 'secret'  # noqa: F841 - must not be sent
            raise RuntimeError('boom')

        posthog.install(app)
        return app

    def test_off_without_key(self) -> None:
        with mock.patch.dict('os.environ', {}, clear=True):
            app = self._app()
            self.assertFalse(posthog.init())
            posthog.capture_exception(RuntimeError('x'))
        self.assertIsNone(posthog_sdk.default_client)
        self.assertNotIn(
            asgi.PosthogASGIMiddleware,
            [m.cls for m in app.user_middleware],
        )

    def test_error_tracking_switch_off(self) -> None:
        env = {**_ENV, 'POSTHOG_ERROR_TRACKING': 'false'}
        with mock.patch.dict('os.environ', env, clear=True):
            app = self._app()
        self.assertNotIn(
            asgi.PosthogASGIMiddleware,
            [m.cls for m in app.user_middleware],
        )

    def test_unhandled_error_gives_one_scrubbed_event(self) -> None:
        with mock.patch.dict('os.environ', _ENV, clear=True):
            app = self._app()
            self._record()
            client = testclient.TestClient(app, raise_server_exceptions=False)
            response = client.get(
                '/boom?token=secret',
                headers={
                    'authorization': 'Bearer secret',
                    'cookie': 'session=secret',
                    'x-forwarded-for': '203.0.113.9',
                },
            )
        self.assertEqual(response.status_code, 500)
        exceptions = [e for e in self.events if e['event'] == '$exception']
        self.assertEqual(len(exceptions), 1)
        properties = exceptions[0]['properties']
        self.assertEqual(properties['service'], 'imbi-test')
        self.assertEqual(properties['$request_path'], '/boom')
        self.assertNotIn('$ip', properties)
        body = json.dumps(exceptions[0], default=str)
        for secret in ('token=secret', 'Bearer', 'session=', 'imh_secret'):
            self.assertNotIn(secret, body)

    def test_capture_exception(self) -> None:
        with mock.patch.dict('os.environ', _ENV, clear=True):
            posthog.init()
            self._record()
            posthog.capture_exception(RuntimeError('handled'))
        self.assertEqual([e['event'] for e in self.events], ['$exception'])

    def test_distinct_id_hashes_the_subject(self) -> None:
        self.assertEqual(
            posthog.distinct_id(' A@B.c '),
            hashlib.sha256(b'a@b.c').hexdigest(),
        )

    def test_switches(self) -> None:
        env = {
            **_ENV,
            'POSTHOG_MCP_ANALYTICS': 'true',
            'POSTHOG_AI_OBSERVABILITY': '1',
        }
        with mock.patch.dict('os.environ', env, clear=True):
            self.assertTrue(posthog.mcp_analytics())
            self.assertTrue(posthog.ai_observability())
        with mock.patch.dict('os.environ', _ENV, clear=True):
            self.assertFalse(posthog.mcp_analytics())
            self.assertFalse(posthog.ai_observability())
        with mock.patch.dict('os.environ', {}, clear=True):
            self.assertFalse(posthog.error_tracking())

    def test_scrub_drops_ip_and_mcp_payloads(self) -> None:
        message = {
            'event': '$mcp_tool_call',
            'properties': {
                '$ip': '203.0.113.9',
                '$mcp_tool_name': 'list_projects',
                '$mcp_parameters': {'token': 'secret'},
                '$mcp_response': 'secret',
                '$mcp_error_message': 'HTTP 404: token=abc123 not found',
                '$mcp_intent': 'List the team projects',
            },
        }
        self.assertEqual(
            posthog._scrub(message)['properties'],
            {
                '$mcp_tool_name': 'list_projects',
                '$mcp_error_message': 'HTTP 404: token= [redacted]',
                '$mcp_intent': 'List the team projects',
            },
        )

    def test_scrub_redacts_credentials_and_numbers_in_intent(self) -> None:
        cases = {
            'Call with Authorization: Basic dXNlcjpwYXNz now': (
                'Call with Authorization: [redacted]'
            ),
            '{"authorization": "basic dXNlcjpwdw==", "reason": "gone"}': (
                '{"authorization": [redacted]'
            ),
            'Authorization: Bearer x': 'Authorization: [redacted]',
            'Use bearer abc.def for the call': 'Use bearer [redacted]',
            'Send Basic dXNlcjpwdw== now': 'Send Basic [redacted]',
            # Two credentials on one line.
            'Retry with api_key=s3cr3t and password: hunter2': (
                'Retry with api_key= [redacted]'
            ),
            'Retry with {"password": "x"}': (
                'Retry with {"password": [redacted]'
            ),
            # Escaped quotes.
            '{"password":"s3\\"cr3t", "reason": "gone"}': (
                '{"password": [redacted]'
            ),
            'Use bearer "to\\"k" now': 'Use bearer [redacted]',
            'Use password="C:\\" token="xyz" now': 'Use password= [redacted]',
            # A key inside a quoted value does not end the redaction.
            'Use password="a token=b c"': 'Use password= [redacted]',
            # The redaction stops at the end of the line.
            'Use password=hunter2\nthen list the projects': (
                'Use password= [redacted]\nthen list the projects'
            ),
            'password=abc\nnext line': 'password= [redacted]\nnext line',
            # A quote after an unquoted value hides the rest of the text.
            'Bearer abc password="alpha\nbravo"': 'Bearer [redacted]',
            'token=abc password="alpha\nbravo"': 'token= [redacted]',
            # A later key at the end of the line redacts the next line.
            'token=abc password=\nhunter2\nnext line': (
                'token= [redacted]\nnext line'
            ),
            # A value on the line after the key is redacted.
            'password:\n  hunter2\nnext line': (
                'password: [redacted]\nnext line'
            ),
            'Authorization:\nBearer x\nnext line': (
                'Authorization: [redacted]\nnext line'
            ),
            'Use Bearer\nx\nnext line': 'Use Bearer [redacted]\nnext line',
            # A quoted value is redacted to the end of the text.
            'password="alpha\nbravo" next': 'password= [redacted]',
            "password='alpha\nbravo' next": 'password= [redacted]',
            'password:\n  "alpha\nbravo" next': 'password: [redacted]',
            '{"password": "x"}\nline2': '{"password": [redacted]',
            'Authorization: Bearer "alpha\nbravo" next': (
                'Authorization: [redacted]'
            ),
            'Authorization: "alpha\nbravo" next': 'Authorization: [redacted]',
            'Use Bearer "alpha\nbravo" next': 'Use Bearer [redacted]',
            'Send Basic "alpha\nbravo" next': 'Send Basic [redacted]',
            # A key that starts with "bearer" is a credential key.
            'bearer_token="alpha\nbravo"': 'bearer_token= [redacted]',
            'bearer_token: "a\nb"': 'bearer_token: [redacted]',
            'BearerToken="a\nb"': 'BearerToken= [redacted]',
            'Bearer xyz': 'Bearer [redacted]',
            'bearerAuth: x': 'bearerAuth: [redacted]',
            'bearer_auth="a\nb"': 'bearer_auth= [redacted]',
            'Look up the owner of 4155550123': (
                'Look up the owner of [number]'
            ),
            'Find basic facts about project 42': (
                'Find basic facts about project 42'
            ),
            'Show the token count for the run': (
                'Show the token count for the run'
            ),
            'Why did authorization failed for the user': (
                'Why did authorization failed for the user'
            ),
        }
        for intent, expected in cases.items():
            message = {'properties': {'$mcp_intent': intent}}
            self.assertEqual(
                posthog._scrub(message)['properties']['$mcp_intent'],
                expected,
                intent,
            )

    def test_scrub_never_leaks_a_credential_value(self) -> None:
        values = (
            'SECRET1',
            '"SECRET1"',
            "'SECRET1'",
            '"a\nSECRET1"',
            "'a\nSECRET1'",
            '"a\\"SECRET1"',
            '\nSECRET1',
        )
        keys = (
            'password',
            'passwd',
            'secret',
            'token',
            'api_key',
            'api-key',
            'bearer',
            'bearer_token',
            'BearerToken',
            'bearerAuth',
            'x_password',
            'Authorization',
        )
        prefixes = [
            key + separator
            for key in keys
            for separator in ('=', ':', ': ', '" : ', "': ")
        ]
        prefixes += ['Authorization: Bearer ', 'Authorization: Basic ']
        prefixes.append('Bearer ')
        # An unquoted credential before the case on the same line.
        leaders = ('', 'token=abc ', 'Bearer abc ', 'password=abc ')
        for leader in leaders:
            for prefix in prefixes:
                for value in values:
                    intent = leader + prefix + value
                    with self.subTest(intent=intent):
                        message = {'properties': {'$mcp_intent': intent}}
                        scrubbed = posthog._scrub(message)['properties']
                        self.assertNotIn('SECRET1', scrubbed['$mcp_intent'])

    def test_scrub_truncates_long_text_before_redaction(self) -> None:
        hostile = 'password: "' + ('\\"' + '-' * 20) * 930
        self.assertGreater(len(hostile), 20_000)
        started = time.monotonic()
        scrubbed = posthog._scrub({'properties': {'$mcp_intent': hostile}})
        self.assertLess(time.monotonic() - started, 1.0)
        intent = scrubbed['properties']['$mcp_intent']
        self.assertEqual(intent, 'password: [redacted]')
        message = {'properties': {'$mcp_error_message': 'x' * 5000}}
        self.assertEqual(
            posthog._scrub(message)['properties']['$mcp_error_message'],
            'x' * 2048,
        )

    def test_scrub_redacts_value_that_truncation_cut(self) -> None:
        padding = 'x ' * 1000
        for prefix, expected in (
            ('Authorization: Bearer ', 'Authorization: [redacted]'),
            ('{"password": ', '{"password": [redacted]'),
            ("{'password': ", "{'password': [redacted]"),
        ):
            for quote in ('"', "'"):
                # The cut lands inside a value with escaped quotes.
                value = quote + ('ab\\' + quote + 'cd ') * 20
                intent = padding + prefix + value
                self.assertGreater(len(intent), 2048)
                message = {'properties': {'$mcp_intent': intent}}
                self.assertEqual(
                    posthog._scrub(message)['properties']['$mcp_intent'],
                    padding + expected,
                    intent,
                )
                # The cut lands on the backslash of an escape.
                head = padding + prefix + quote + 'ab\\' + quote
                head += 's' * (2047 - len(head))
                intent = head + '\\more' + quote
                message = {'properties': {'$mcp_intent': intent}}
                self.assertEqual(
                    posthog._scrub(message)['properties']['$mcp_intent'],
                    padding + expected,
                    intent,
                )

    def test_scrub_redacts_emails_in_paths(self) -> None:
        message = {
            'event': '$exception',
            'properties': {
                '$request_path': '/api/users/a.b@example.com/tokens',
                '$current_url': 'http://imbi/api/users/a%40example.com',
            },
        }
        self.assertEqual(
            posthog._scrub(message)['properties'],
            {
                '$request_path': '/api/users/[email]/tokens',
                '$current_url': 'http://imbi/api/users/[email]',
            },
        )
