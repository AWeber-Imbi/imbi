"""Tests for the OAuth2 Authorization Server endpoints.

Covers AS metadata, dynamic client registration, the authorization
endpoint (PKCE + cookie-based user identity), and the
authorization_code token grant.
"""

import base64
import hashlib
import json
from unittest import mock

from fastapi import testclient

from apps.api.tests import support
from imbi.api import models, scoring, settings
from imbi.api.auth import authorization_codes
from imbi.api.middleware import rate_limit
from imbi.common import graph
from imbi.common.auth import core

_VERIFIER = 'dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk'


def _challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode('ascii')).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b'=').decode('ascii')


class OAuthServerTestCase(support.SharedAppTestCase):
    """Authorization Server endpoint behavior."""

    def setUp(self) -> None:
        rate_limit.limiter.reset()
        self.auth_settings = settings.Auth(
            jwt_secret='test-secret-key-min-32-chars-long-xxxx',
        )
        self.mock_db = mock.AsyncMock(spec=graph.Graph)
        self.test_app.dependency_overrides[graph._inject_graph] = lambda: (
            self.mock_db
        )
        self.mock_valkey = mock.AsyncMock()
        self.test_app.dependency_overrides[scoring._inject_optional_client] = (
            lambda: self.mock_valkey
        )
        self.client = testclient.TestClient(self.test_app)

        self._settings_patch = mock.patch(
            'imbi.api.settings.get_auth_settings',
            return_value=self.auth_settings,
        )
        self._settings_patch.start()
        self.addCleanup(self._settings_patch.stop)

    def _client_node(self) -> models.OAuthClient:
        return models.OAuthClient(
            client_id='mcp_test',
            redirect_uris=['https://app.example/cb'],
        )

    # -- metadata ---------------------------------------------------------

    def test_metadata(self) -> None:
        resp = self.client.get('/.well-known/oauth-authorization-server')
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertIn('issuer', body)
        self.assertTrue(
            body['authorization_endpoint'].endswith('/auth/authorize')
        )
        self.assertTrue(body['token_endpoint'].endswith('/auth/token'))
        self.assertTrue(
            body['registration_endpoint'].endswith('/auth/register')
        )
        self.assertEqual(body['code_challenge_methods_supported'], ['S256'])
        self.assertIn('authorization_code', body['grant_types_supported'])
        # DCR is public-only; advertising client_secret_post would lure
        # clients into confidential registration that /auth/register rejects.
        self.assertEqual(
            body['token_endpoint_auth_methods_supported'], ['none']
        )

    def test_metadata_reflects_trusted_request_host(self) -> None:
        """Issuer/endpoints name the trusted host the client reached.

        A multi-host deployment fronts the MCP login on a separate public
        host; the discovery document must advertise that host (not the
        internal ``IMBI_API_URL``) or the client's issuer check fails.
        """
        cfg = mock.MagicMock()
        cfg.public_base_url = 'https://imbi.internal/api'
        cfg.cors_allowed_origins = ['https://imbi-public.test']
        cfg.api_prefix = '/api'
        with mock.patch(
            'imbi.api.settings.get_server_config', return_value=cfg
        ):
            client = testclient.TestClient(
                self.test_app, base_url='https://imbi-public.test'
            )
            resp = client.get('/.well-known/oauth-authorization-server')
        body = resp.json()
        self.assertEqual(body['issuer'], 'https://imbi-public.test')
        self.assertEqual(
            body['authorization_endpoint'],
            'https://imbi-public.test/api/auth/authorize',
        )

    def test_metadata_ignores_untrusted_request_host(self) -> None:
        """A spoofed Host falls back to the configured public base URL."""
        cfg = mock.MagicMock()
        cfg.public_base_url = 'https://imbi.internal/api'
        cfg.cors_allowed_origins = []
        cfg.api_prefix = '/api'
        with mock.patch(
            'imbi.api.settings.get_server_config', return_value=cfg
        ):
            client = testclient.TestClient(
                self.test_app, base_url='https://evil.example'
            )
            resp = client.get('/.well-known/oauth-authorization-server')
        self.assertEqual(resp.json()['issuer'], 'https://imbi.internal')

    # -- registration (DCR) ----------------------------------------------

    def test_register_success(self) -> None:
        self.mock_db.create.return_value = None
        resp = self.client.post(
            '/auth/register',
            json={
                'redirect_uris': ['https://app.example/cb'],
                'client_name': 'Test Client',
            },
        )
        self.assertEqual(resp.status_code, 201)
        body = resp.json()
        self.assertTrue(body['client_id'].startswith('mcp_'))
        self.assertEqual(body['token_endpoint_auth_method'], 'none')
        self.mock_db.create.assert_awaited_once()

    def test_register_rejects_non_loopback_http(self) -> None:
        resp = self.client.post(
            '/auth/register',
            json={'redirect_uris': ['http://evil.example/cb']},
        )
        self.assertEqual(resp.status_code, 400)
        self.mock_db.create.assert_not_called()

    def test_register_allows_loopback(self) -> None:
        self.mock_db.create.return_value = None
        resp = self.client.post(
            '/auth/register',
            json={'redirect_uris': ['http://127.0.0.1:8765/callback']},
        )
        self.assertEqual(resp.status_code, 201)

    def test_register_disabled(self) -> None:
        self.auth_settings.dcr_enabled = False
        resp = self.client.post(
            '/auth/register',
            json={'redirect_uris': ['https://app.example/cb']},
        )
        self.assertEqual(resp.status_code, 403)

    def test_register_rejects_fragment_redirect(self) -> None:
        resp = self.client.post(
            '/auth/register',
            json={'redirect_uris': ['https://app.example/cb#frag']},
        )
        self.assertEqual(resp.status_code, 400)
        self.mock_db.create.assert_not_called()

    def test_register_rejects_userinfo_redirect(self) -> None:
        resp = self.client.post(
            '/auth/register',
            json={
                'redirect_uris': ['https://trusted.example@evil.example/cb']
            },
        )
        self.assertEqual(resp.status_code, 400)
        self.mock_db.create.assert_not_called()

    def test_register_rejects_invalid_port_redirect(self) -> None:
        resp = self.client.post(
            '/auth/register',
            json={'redirect_uris': ['https://app.example:invalid/cb']},
        )
        self.assertEqual(resp.status_code, 400)
        self.mock_db.create.assert_not_called()

    def test_display_host_ignores_userinfo_and_default_port(self) -> None:
        from imbi.api.auth import oauth_clients

        self.assertEqual(
            oauth_clients.display_host('https://a.example@b.example:443/cb'),
            'b.example',
        )
        self.assertEqual(
            oauth_clients.display_host('http://127.0.0.1:8123/cb'),
            '127.0.0.1:8123',
        )

    def test_register_rejects_unsupported_grant_types(self) -> None:
        resp = self.client.post(
            '/auth/register',
            json={
                'redirect_uris': ['https://app.example/cb'],
                'grant_types': ['client_credentials'],
            },
        )
        self.assertEqual(resp.status_code, 400)
        self.mock_db.create.assert_not_called()

    def test_register_rejects_unsupported_response_types(self) -> None:
        resp = self.client.post(
            '/auth/register',
            json={
                'redirect_uris': ['https://app.example/cb'],
                'response_types': ['token'],
            },
        )
        self.assertEqual(resp.status_code, 400)
        self.mock_db.create.assert_not_called()

    def test_register_accepts_authorization_code_only(self) -> None:
        # RFC 7591 clients need not request refresh_token. Public MCP
        # clients (e.g. Claude's connector) may register the
        # authorization_code grant on its own.
        self.mock_db.create.return_value = None
        resp = self.client.post(
            '/auth/register',
            json={
                'redirect_uris': ['https://app.example/cb'],
                'grant_types': ['authorization_code'],
            },
        )
        self.assertEqual(resp.status_code, 201)
        self.mock_db.create.assert_awaited_once()

    def test_register_rejects_extra_grant_alongside_supported(self) -> None:
        resp = self.client.post(
            '/auth/register',
            json={
                'redirect_uris': ['https://app.example/cb'],
                'grant_types': ['authorization_code', 'client_credentials'],
            },
        )
        self.assertEqual(resp.status_code, 400)
        self.mock_db.create.assert_not_called()

    # -- authorize --------------------------------------------------------

    def _authorize(self, **overrides: str) -> object:
        params = {
            'response_type': 'code',
            'client_id': 'mcp_test',
            'redirect_uri': 'https://app.example/cb',
            'code_challenge': _challenge(_VERIFIER),
            'code_challenge_method': 'S256',
            'state': 'xyz',
        }
        params.update(overrides)
        return self.client.get(
            '/auth/authorize', params=params, follow_redirects=False
        )

    def test_authorize_unknown_client(self) -> None:
        self.mock_db.match.return_value = []
        resp = self._authorize()
        self.assertEqual(resp.status_code, 400)

    def test_authorize_unregistered_redirect(self) -> None:
        self.mock_db.match.return_value = [self._client_node()]
        resp = self._authorize(redirect_uri='https://attacker.example/cb')
        self.assertEqual(resp.status_code, 400)

    def test_authorize_anonymous_redirects_to_login(self) -> None:
        self.mock_db.match.return_value = [self._client_node()]
        resp = self._authorize()
        self.assertEqual(resp.status_code, 302)
        self.assertIn('/login?return_to=', resp.headers['location'])

    def test_org_bound_token_is_not_a_user_session(self) -> None:
        # An OAuth token bound to one organization cannot approve a
        # client, so it cannot get a code for another organization.
        self.mock_db.match.return_value = [self._client_node()]
        token = core.create_access_token(
            'user@example.com',
            extra_claims={'org_slug': 'acme'},
            auth_settings=self.auth_settings,
        )
        resp = self.client.get(
            '/auth/authorize',
            params={
                'response_type': 'code',
                'client_id': 'mcp_test',
                'redirect_uri': 'https://app.example/cb',
                'code_challenge': _challenge(_VERIFIER),
                'code_challenge_method': 'S256',
                'state': 'xyz',
            },
            headers={'Authorization': f'Bearer {token}'},
            follow_redirects=False,
        )
        self.assertEqual(resp.status_code, 302)
        self.assertIn('/login?return_to=', resp.headers['location'])
        self.mock_valkey.set.assert_not_called()

    def _oauth_token_without_org(self) -> str:
        # The code grant for a user in no organization: no org_slug.
        return core.create_access_token(
            'user@example.com',
            extra_claims={'auth_method': 'oauth'},
            auth_settings=self.auth_settings,
        )

    def test_unscoped_oauth_token_is_not_a_user_session(self) -> None:
        self.mock_db.match.return_value = [self._client_node()]
        resp = self.client.get(
            '/auth/authorize',
            params={
                'response_type': 'code',
                'client_id': 'mcp_test',
                'redirect_uri': 'https://app.example/cb',
                'code_challenge': _challenge(_VERIFIER),
                'code_challenge_method': 'S256',
                'state': 'xyz',
            },
            headers={
                'Authorization': f'Bearer {self._oauth_token_without_org()}'
            },
            follow_redirects=False,
        )
        self.assertEqual(resp.status_code, 302)
        self.assertIn('/login?return_to=', resp.headers['location'])
        self.mock_valkey.set.assert_not_called()

    def test_unscoped_oauth_token_cannot_approve_without_org(self) -> None:
        # A user in no organization, empty org_slug: the client token
        # must not approve consent for the user.
        self.mock_valkey.getdel.return_value = self._pending()
        self.mock_db.execute.return_value = []
        resp = self.client.post(
            '/auth/authorize',
            data={'consent_token': 'tok', 'decision': 'approve'},
            headers={
                'Authorization': f'Bearer {self._oauth_token_without_org()}'
            },
            follow_redirects=False,
        )
        self.assertEqual(resp.status_code, 400)
        self.mock_valkey.set.assert_not_called()

    def _sign_in(self, email: str = 'user@example.com') -> None:
        token = core.create_access_token(
            email, auth_settings=self.auth_settings
        )
        self.client.cookies.set('imbi_access_token', token)

    def _pending(self, **overrides: object) -> str:
        pending: dict[str, object] = {
            'client_id': 'mcp_test',
            'redirect_uri': 'https://app.example/cb',
            'code_challenge': _challenge(_VERIFIER),
            'principal_id': 'user@example.com',
            'scope': None,
            'state': 'xyz',
        }
        pending.update(overrides)
        return json.dumps(pending)

    def _consent(self, decision: str, token: str = 'tok') -> object:
        return self.client.post(
            '/auth/authorize',
            data={'consent_token': token, 'decision': decision},
            follow_redirects=False,
        )

    def test_authorize_without_consent_shows_page(self) -> None:
        self.mock_db.match.return_value = [self._client_node()]
        self.mock_valkey.exists.return_value = 0
        self.mock_valkey.set.return_value = True
        self._sign_in()
        resp = self._authorize()
        self.assertEqual(resp.status_code, 200)
        self.assertIn('app.example', resp.text)
        self.assertIn('Not verified', resp.text)
        self.assertEqual(resp.headers['x-frame-options'], 'DENY')
        self.assertIn(
            "frame-ancestors 'none'", resp.headers['content-security-policy']
        )
        # Only the consent token is stored; no authorization code.
        self.mock_valkey.set.assert_awaited_once()
        key = self.mock_valkey.set.await_args.args[0]
        self.assertTrue(key.startswith('oauth:consent-token:'))
        self.assertIn(key.removeprefix('oauth:consent-token:'), resp.text)
        stored = json.loads(self.mock_valkey.set.await_args.args[1])
        self.assertEqual(stored['principal_id'], 'user@example.com')
        self.assertEqual(stored['code_challenge'], _challenge(_VERIFIER))

    def test_authorize_escapes_client_name(self) -> None:
        client = self._client_node()
        client.client_name = '<script>x</script>'
        self.mock_db.match.return_value = [client]
        self.mock_valkey.exists.return_value = 0
        self._sign_in()
        resp = self._authorize()
        self.assertNotIn('<script>', resp.text)
        self.assertIn('&lt;script&gt;', resp.text)

    def test_authorize_remembered_consent_issues_code(self) -> None:
        self.mock_db.match.return_value = [self._client_node()]
        self.mock_valkey.get.return_value = b'acme'
        self.mock_db.execute.return_value = [
            {'org_slug': 'acme', 'org_name': 'Acme', 'role': 'admin'}
        ]
        self._sign_in()
        resp = self._authorize()
        self.assertEqual(resp.status_code, 302)
        location = resp.headers['location']
        self.assertTrue(location.startswith('https://app.example/cb?'))
        self.assertIn('code=', location)
        self.assertIn('state=xyz', location)
        self.mock_valkey.get.assert_awaited_once_with(
            'oauth:consent-grant:v2:mcp_test:user@example.com:'
            'https://app.example/cb'
        )
        key = self.mock_valkey.set.await_args.args[0]
        self.assertTrue(key.startswith('oauth:authcode:'))

    def test_consent_approve_issues_code(self) -> None:
        self.mock_valkey.getdel.return_value = self._pending()
        self.mock_db.execute.return_value = [
            {'org_slug': 'acme', 'org_name': 'Acme', 'role': 'admin'}
        ]
        self._sign_in()
        resp = self.client.post(
            '/auth/authorize',
            data={
                'consent_token': 'tok',
                'decision': 'approve',
                'org_slug': 'acme',
            },
            follow_redirects=False,
        )
        self.assertEqual(resp.status_code, 302)
        location = resp.headers['location']
        self.assertTrue(location.startswith('https://app.example/cb?code='))
        self.assertIn('state=xyz', location)
        self.mock_valkey.getdel.assert_awaited_once_with(
            'oauth:consent-token:tok'
        )
        keys = [c.args[0] for c in self.mock_valkey.set.await_args_list]
        self.assertEqual(
            keys[0],
            'oauth:consent-grant:v2:mcp_test:user@example.com:'
            'https://app.example/cb',
        )
        self.assertTrue(keys[1].startswith('oauth:authcode:'))
        code_payload = json.loads(
            self.mock_valkey.set.await_args_list[1].args[1]
        )
        self.assertEqual(code_payload['principal_id'], 'user@example.com')

    def test_consent_deny_redirects_access_denied(self) -> None:
        self.mock_valkey.getdel.return_value = self._pending()
        self._sign_in()
        resp = self._consent('deny')
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(
            resp.headers['location'],
            'https://app.example/cb?error=access_denied&state=xyz',
        )
        self.mock_valkey.set.assert_not_called()

    def test_consent_reused_token_rejected(self) -> None:
        self.mock_valkey.getdel.return_value = None  # already consumed
        self._sign_in()
        resp = self._consent('approve')
        self.assertEqual(resp.status_code, 400)
        self.mock_valkey.set.assert_not_called()

    def test_consent_token_for_other_user_rejected(self) -> None:
        self.mock_valkey.getdel.return_value = self._pending()
        self._sign_in('attacker@example.com')
        resp = self._consent('approve')
        self.assertEqual(resp.status_code, 400)
        self.mock_valkey.set.assert_not_called()

    def test_consent_without_session_rejected(self) -> None:
        """A cross-site POST carries no SameSite=Strict cookie."""
        self.mock_valkey.getdel.return_value = self._pending()
        resp = self._consent('approve')
        self.assertEqual(resp.status_code, 400)
        self.mock_valkey.set.assert_not_called()

    def test_consent_without_token_rejected(self) -> None:
        self._sign_in()
        resp = self.client.post(
            '/auth/authorize',
            data={'decision': 'approve'},
            follow_redirects=False,
        )
        self.assertEqual(resp.status_code, 400)
        self.mock_valkey.getdel.assert_not_called()
        self.mock_valkey.set.assert_not_called()

    def test_authorize_rejects_plain_pkce(self) -> None:
        self.mock_db.match.return_value = [self._client_node()]
        resp = self._authorize(code_challenge_method='plain')
        # redirect_uri is valid, so the protocol error redirects to it
        self.assertEqual(resp.status_code, 302)
        self.assertIn('error=invalid_request', resp.headers['location'])

    # -- token (authorization_code grant) --------------------------------

    def _payload(self) -> str:
        return json.dumps(
            {
                'client_id': 'mcp_test',
                'redirect_uri': 'https://app.example/cb',
                'code_challenge': _challenge(_VERIFIER),
                'principal_id': 'user@example.com',
                'scope': None,
            }
        )

    def test_token_code_success(self) -> None:
        self.mock_db.match.return_value = [self._client_node()]
        self.mock_valkey.getdel.return_value = self._payload()
        with mock.patch(
            'imbi.api.auth.tokens.issue_token_pair',
            new=mock.AsyncMock(return_value=('access-tok', 'refresh-tok', {})),
        ):
            resp = self.client.post(
                '/auth/token',
                data={
                    'grant_type': 'authorization_code',
                    'code': 'thecode',
                    'redirect_uri': 'https://app.example/cb',
                    'client_id': 'mcp_test',
                    'code_verifier': _VERIFIER,
                },
            )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body['access_token'], 'access-tok')
        self.assertEqual(body['refresh_token'], 'refresh-tok')

    def test_token_code_pkce_mismatch(self) -> None:
        self.mock_db.match.return_value = [self._client_node()]
        self.mock_valkey.getdel.return_value = self._payload()
        resp = self.client.post(
            '/auth/token',
            data={
                'grant_type': 'authorization_code',
                'code': 'thecode',
                'redirect_uri': 'https://app.example/cb',
                'client_id': 'mcp_test',
                'code_verifier': 'wrong-verifier',
            },
        )
        self.assertEqual(resp.status_code, 400)

    def test_token_code_already_used(self) -> None:
        self.mock_db.match.return_value = [self._client_node()]
        self.mock_valkey.getdel.return_value = None  # consumed
        resp = self.client.post(
            '/auth/token',
            data={
                'grant_type': 'authorization_code',
                'code': 'thecode',
                'redirect_uri': 'https://app.example/cb',
                'client_id': 'mcp_test',
                'code_verifier': _VERIFIER,
            },
        )
        self.assertEqual(resp.status_code, 400)

    def test_token_unsupported_grant(self) -> None:
        resp = self.client.post('/auth/token', data={'grant_type': 'password'})
        self.assertEqual(resp.status_code, 400)

    def test_verify_pkce_non_ascii_verifier(self) -> None:
        """A non-ASCII verifier is a mismatch, not a 500."""
        self.assertFalse(
            authorization_codes.verify_pkce('verifiér', _challenge(_VERIFIER))
        )


ORGS = [
    {'org_slug': 'acme', 'org_name': 'Acme', 'role': 'admin'},
    {'org_slug': 'beta', 'org_name': 'Beta', 'role': 'admin'},
]


class OAuthOrgTestCase(OAuthServerTestCase):
    """ADR 0035: an OAuth token works in the organization that the user
    picks on the consent page."""

    def _orgs(self, rows: list[dict[str, str]]) -> None:
        self.mock_db.execute.return_value = rows

    def test_consent_page_picks_among_the_users_orgs(self) -> None:
        self.mock_db.match.return_value = [self._client_node()]
        self.mock_valkey.get.return_value = None
        self._orgs(ORGS)
        self._sign_in()
        resp = self._authorize()
        self.assertEqual(resp.status_code, 200)
        self.assertIn('<select id="org_slug" name="org_slug">', resp.text)
        self.assertIn('<option value="beta">Beta</option>', resp.text)

    def test_one_org_is_fixed(self) -> None:
        self.mock_db.match.return_value = [self._client_node()]
        self.mock_valkey.get.return_value = None
        self._orgs(ORGS[:1])
        self._sign_in()
        resp = self._authorize()
        self.assertIn(
            '<input type="hidden" name="org_slug" value="acme">', resp.text
        )
        self.assertIn('<strong>Acme</strong> organization', resp.text)

    def test_approve_binds_the_code_to_the_org(self) -> None:
        self.mock_valkey.getdel.return_value = self._pending()
        self._orgs(ORGS)
        self._sign_in()
        resp = self.client.post(
            '/auth/authorize',
            data={
                'consent_token': 'tok',
                'decision': 'approve',
                'org_slug': 'beta',
            },
            follow_redirects=False,
        )
        self.assertEqual(resp.status_code, 302, resp.text)
        grant, code = self.mock_valkey.set.await_args_list
        self.assertEqual(grant.args[1], 'beta')
        self.assertEqual(json.loads(code.args[1])['org_slug'], 'beta')

    def test_approve_refuses_another_org(self) -> None:
        for orgs, picked in ((ORGS, 'gamma'), (ORGS, ''), ([], 'acme')):
            with self.subTest(picked=picked):
                self.mock_valkey.getdel.return_value = self._pending()
                self._orgs(orgs)
                self._sign_in()
                resp = self.client.post(
                    '/auth/authorize',
                    data={
                        'consent_token': 'tok',
                        'decision': 'approve',
                        'org_slug': picked,
                    },
                    follow_redirects=False,
                )
                self.assertEqual(resp.status_code, 400, resp.text)

    def test_remembered_org_must_still_be_the_users(self) -> None:
        self.mock_db.match.return_value = [self._client_node()]
        self.mock_valkey.get.return_value = b'gamma'
        self._orgs(ORGS)
        self._sign_in()
        resp = self._authorize()
        self.assertEqual(resp.status_code, 200)
        self.assertIn('name="org_slug"', resp.text)

    def test_token_carries_the_org(self) -> None:
        self.mock_db.match.return_value = [self._client_node()]
        payload = json.loads(self._payload()) | {'org_slug': 'beta'}
        self.mock_valkey.getdel.return_value = json.dumps(payload)
        issue = mock.AsyncMock(return_value=('access-tok', 'refresh-tok', {}))
        with mock.patch('imbi.api.auth.tokens.issue_token_pair', new=issue):
            resp = self.client.post(
                '/auth/token',
                data={
                    'grant_type': 'authorization_code',
                    'code': 'thecode',
                    'redirect_uri': 'https://app.example/cb',
                    'client_id': 'mcp_test',
                    'code_verifier': _VERIFIER,
                },
            )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(
            issue.await_args.kwargs['extra_claims'],
            {'auth_method': 'oauth', 'org_slug': 'beta'},
        )
