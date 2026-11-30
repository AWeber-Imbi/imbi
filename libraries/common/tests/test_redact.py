import unittest

from imbi.common import redact


class ScrubTests(unittest.TestCase):
    def test_redacts_bearer_tokens(self) -> None:
        scrubbed = redact.scrub('Authorization: Bearer abc123.def-456')
        self.assertNotIn('abc123', scrubbed)
        self.assertIn('Bearer [redacted]', scrubbed)

    def test_redacts_basic_credentials(self) -> None:
        self.assertIn(
            'Basic [redacted]', redact.scrub('Basic dXNlcjpwYXNzd29yZA==')
        )

    def test_redacts_api_keys(self) -> None:
        scrubbed = redact.scrub('key=ik_abcdefgh12345678 rest')
        self.assertNotIn('ik_abcdefgh', scrubbed)
        self.assertIn('rest', scrubbed)

    def test_redacts_jwts(self) -> None:
        token = 'eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJhIn0.c2lnbmF0dXJl'
        self.assertNotIn('eyJhbGciOi', redact.scrub(f'token {token}'))

    def test_redacts_secret_json_fields(self) -> None:
        scrubbed = redact.scrub('{"client_secret": "hunter2", "keep": "me"}')
        self.assertNotIn('hunter2', scrubbed)
        self.assertIn('"keep": "me"', scrubbed)

    def test_redacts_oauth_style_token_fields(self) -> None:
        # The keyword can sit anywhere in the key. Requiring the key to *be*
        # `token` let an OAuth-shaped response body persist its credentials
        # into `response_excerpt` verbatim.
        for key in (
            'access_token',
            'refresh_token',
            'id_token',
            'api_key_id',
            'client_secret_new',
            'my_password_field',
        ):
            with self.subTest(key=key):
                scrubbed = redact.scrub(f'{{"{key}": "opaque-credential"}}')
                self.assertNotIn('opaque-credential', scrubbed)
                self.assertIn(key, scrubbed)

    def test_leaves_ordinary_text_alone(self) -> None:
        body = '{"queued": 42, "reason": "scheduled_recompute"}'
        self.assertEqual(body, redact.scrub(body))

    def test_the_widened_key_pattern_spares_unrelated_fields(self) -> None:
        body = '{"project": "imbi", "count": "42", "status": "ok"}'
        self.assertEqual(body, redact.scrub(body))

    def test_redacts_github_tokens(self) -> None:
        token = 'ghp_' + 'a1' * 18
        self.assertNotIn(token, redact.scrub(f'push failed with {token}'))

    def test_redacts_url_query_secrets(self) -> None:
        scrubbed = redact.scrub(
            'GET https://x.test/a?page=2&access_token=abc123&b=1 failed'
        )
        self.assertNotIn('abc123', scrubbed)
        self.assertIn('page=2', scrubbed)
        self.assertIn('&b=1', scrubbed)

    def test_redacts_url_passwords(self) -> None:
        scrubbed = redact.scrub('clone https://user:hunter2@git.test/r.git')
        self.assertNotIn('hunter2', scrubbed)
        self.assertIn('https://user:[redacted]@git.test/r.git', scrubbed)

    def test_redacts_single_quoted_dict_reprs(self) -> None:
        scrubbed = redact.scrub("payload {'api_key': 'hunter2', 'keep': 'me'}")
        self.assertNotIn('hunter2', scrubbed)
        self.assertIn("'api_key': '[redacted]'", scrubbed)
        self.assertIn("'keep': 'me'", scrubbed)

    def test_redacts_values_with_escaped_quotes(self) -> None:
        for body, kept in (
            (
                r'{"password": "abc\"remaining-secret", "keep": "me"}',
                '"keep": "me"',
            ),
            (r'{"password": "abc\\", "keep": "me"}', '"keep": "me"'),
            (
                r"{'password': 'abc\'remaining-secret', 'keep': 'me'}",
                "'keep': 'me'",
            ),
        ):
            with self.subTest(body=body):
                scrubbed = redact.scrub(body)
                self.assertNotIn('remaining-secret', scrubbed)
                self.assertIn('[redacted]', scrubbed)
                self.assertIn(kept, scrubbed)

    def test_redacts_the_token_scheme(self) -> None:
        scrubbed = redact.scrub('Authorization: token ' + 'f' * 40)
        self.assertEqual('Authorization: token [redacted]', scrubbed)
        self.assertEqual('token expired', redact.scrub('token expired'))
