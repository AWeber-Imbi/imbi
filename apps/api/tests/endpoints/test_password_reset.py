"""POST /auth/password-reset/confirm, on the real graph."""

import datetime
import uuid
from unittest import mock

import httpx

from apps.api.tests import support
from imbi.api import email
from imbi.api.auth import password
from imbi.api.middleware import rate_limit
from imbi.common import graph

_GOOD = 'N3w-Passw0rd!x'


class PasswordResetConfirmTestCase(support.SharedAppAsyncTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        s = uuid.uuid4().hex[:10]
        self.email = f'reset-{s}@example.com'
        self.token = f'tok-{s}'
        self.old = f'old-{s}'
        await graph.initialize()
        self.graph = graph.Graph()
        await self.graph.open()
        self.addAsyncCleanup(self._cleanup)
        now = datetime.datetime.now(datetime.UTC)
        await self.graph.execute(
            """
            CREATE (:User {{id: {email}, email: {email},
                            display_name: 'R', is_active: true}})
            CREATE (:PasswordResetToken {{token: {token}, email: {email},
                    username: {email}, used: false, expires_at: {soon}}})
            CREATE (:PasswordResetToken {{token: {old}, email: {email},
                    username: {email}, used: false, expires_at: {past}}})
            RETURN 1 AS ok
            """,
            {
                'email': self.email,
                'token': password.reset_token_hash(self.token),
                'old': password.reset_token_hash(self.old),
                'soon': (now + datetime.timedelta(hours=1)).isoformat(),
                'past': (now - datetime.timedelta(hours=1)).isoformat(),
            },
            ['ok'],
        )
        self.test_app.dependency_overrides[graph._inject_graph] = lambda: (
            self.graph
        )
        rate_limit.limiter.reset()
        self.addCleanup(rate_limit.limiter.reset)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.test_app),
            base_url='http://test',
        )

    async def _cleanup(self) -> None:
        await self.client.aclose()
        await self.graph.execute(
            'MATCH (n) WHERE n.email = {email} DETACH DELETE n RETURN 1 AS ok',
            {'email': self.email},
            ['ok'],
        )
        await self.graph.close()

    async def _confirm(self, token: str, pw: str = _GOOD) -> httpx.Response:
        return await self.client.post(
            '/auth/password-reset/confirm',
            json={'token': token, 'password': pw},
        )

    async def _hash(self) -> str | None:
        records = await self.graph.execute(
            'MATCH (u:User {{email: {email}}}) RETURN u.password_hash AS h',
            {'email': self.email},
            ['h'],
        )
        return graph.parse_agtype(records[0]['h'])

    async def test_valid_token_sets_password_once(self) -> None:
        response = await self._confirm(self.token)
        self.assertEqual(response.status_code, 204, response.text)
        stored = await self._hash()
        assert stored is not None
        self.assertTrue(password.verify_password(_GOOD, stored))
        response = await self._confirm(self.token, 'An0ther-Passw0rd!')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(await self._hash(), stored)

    async def test_expired_and_unknown_tokens_are_refused(self) -> None:
        expired = await self._confirm(self.old)
        unknown = await self._confirm('no-such-token')
        self.assertEqual(expired.status_code, 400)
        self.assertEqual(unknown.status_code, 400)
        self.assertEqual(expired.json(), unknown.json())
        self.assertIsNone(await self._hash())

    async def test_password_policy(self) -> None:
        response = await self._confirm(self.token, 'short')
        self.assertEqual(response.status_code, 422)
        self.assertIsNone(await self._hash())
        # The token was not used.
        response = await self._confirm(self.token)
        self.assertEqual(response.status_code, 204, response.text)

    async def test_plaintext_token_in_graph_does_not_work(self) -> None:
        """A token stored before the hash (no consumer then) fails."""
        raw = f'plain-{self.token}'
        await self.graph.execute(
            'CREATE (:PasswordResetToken {{token: {raw}, email: {email},'
            ' username: {email}, used: false, expires_at: {soon}}})'
            ' RETURN 1 AS ok',
            {
                'raw': raw,
                'email': self.email,
                'soon': (
                    datetime.datetime.now(datetime.UTC)
                    + datetime.timedelta(hours=1)
                ).isoformat(),
            },
            ['ok'],
        )
        response = await self._confirm(raw)
        self.assertEqual(response.status_code, 400)

    async def test_token_from_send_password_reset(self) -> None:
        """The reset email stores only the hash, and its link token
        works here."""
        templates = mock.Mock()
        client = mock.Mock()
        client.send_email = mock.AsyncMock(
            return_value=mock.Mock(status='sent')
        )
        with mock.patch.object(email, '_save_audit', mock.AsyncMock()):
            token, _ = await email.send_password_reset(
                client,
                templates,
                self.graph,
                username=self.email,
                email=self.email,
                display_name='R',
                reset_url_base='https://imbi.test/reset-password',
            )
        url = templates.render_email.call_args.args[1]['reset_url']
        self.assertIn(f'token={token.token}', url)
        stored = await self.graph.execute(
            'MATCH (t:PasswordResetToken {{token: {raw}}}) RETURN 1 AS ok',
            {'raw': token.token},
            ['ok'],
        )
        self.assertEqual(stored, [])
        response = await self._confirm(token.token)
        self.assertEqual(response.status_code, 204, response.text)
