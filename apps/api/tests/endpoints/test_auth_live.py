"""Login and user writes against the live graph.

A user write that read the user first must not undo a change that came
after the read (SEC-2). A TOTP code works for one login only (SEC-6).
"""

import asyncio
import contextlib
import datetime
import inspect
import threading
import typing
import unittest
import uuid
from unittest import mock

import fastapi
import pyotp

from imbi.api import models, settings
from imbi.api.auth import local_auth, tokens, totp
from imbi.api.auth import password as password_auth
from imbi.api.domain import models as domain_models
from imbi.api.endpoints import auth as auth_endpoints
from imbi.api.endpoints import mfa as mfa_endpoints
from imbi.api.endpoints import service_accounts as sa_endpoints
from imbi.api.endpoints import users as users_endpoints
from imbi.common import graph
from imbi.common import patch as json_patch
from imbi.common.auth import encryption, permissions


class _Gate:
    """Hold a function that runs in a worker thread until released."""

    def __init__(self, result: typing.Any) -> None:
        self.result = result
        self.entered = threading.Event()
        self.release = threading.Event()

    def __call__(self, *_args: typing.Any) -> typing.Any:
        self.entered.set()
        self.release.wait(10)
        return self.result

    async def wait_entered(self) -> None:
        if not await asyncio.to_thread(self.entered.wait, 10):
            raise TimeoutError('the gated call did not start')


class _LiveUserTestCase(unittest.IsolatedAsyncioTestCase):
    """One user in the live graph, and a direct call of login."""

    async def asyncSetUp(self) -> None:
        settings._auth_settings = None
        self.addCleanup(setattr, settings, '_auth_settings', None)
        await graph.initialize()
        self.graph = graph.Graph()
        await self.graph.open()
        self.addAsyncCleanup(self.graph.close)
        self.email = f'stale-{uuid.uuid4().hex[:8]}@example.com'
        await self.graph.execute(
            """
            CREATE (:User {{id: {id}, email: {email},
                            display_name: 'Stale', is_active: true,
                            is_admin: false, is_service_account: false,
                            email_notifications: true,
                            password_hash: 'old-hash',
                            created_at: {now}}})
            """,
            {
                'id': uuid.uuid4().hex,
                'email': self.email,
                'now': datetime.datetime.now(datetime.UTC).isoformat(),
            },
        )
        self.addAsyncCleanup(self._cleanup)
        patcher = mock.patch.object(
            local_auth,
            'get_config',
            mock.AsyncMock(
                return_value=domain_models.LocalAuthConfig(enabled=True)
            ),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    async def _cleanup(self) -> None:
        await self.graph.execute(
            'MATCH (u:User {{email: {email}}})<-[:ISSUED_TO]-(t) '
            'DETACH DELETE t',
            {'email': self.email},
        )
        await self.graph.execute(
            'MATCH (u:User {{email: {email}}}) DETACH DELETE u',
            {'email': self.email},
        )

    async def _set(self, assignment: typing.LiteralString) -> None:
        await self.graph.execute(
            'MATCH (u:User {{email: {email}}}) SET ' + assignment,
            {'email': self.email},
        )

    async def _user(self) -> dict[str, typing.Any]:
        rows = await self.graph.execute(
            'MATCH (u:User {{email: {email}}}) RETURN u AS u',
            {'email': self.email},
            ['u'],
        )
        return typing.cast(
            'dict[str, typing.Any]', graph.parse_agtype(rows[0]['u'])
        )

    async def _login(
        self, gate: _Gate, *, rehash: bool, mfa_code: str | None = None
    ) -> None:
        with (
            mock.patch.object(password_auth, 'verify_password', new=gate),
            mock.patch.object(
                password_auth, 'needs_rehash', return_value=rehash
            ),
            mock.patch.object(
                password_auth, 'hash_password', return_value='rehashed'
            ),
        ):
            await self._call_login(mfa_code)

    async def _call_login(self, mfa_code: str | None) -> None:
        """Call login with no patches: the caller sets them."""
        await inspect.unwrap(auth_endpoints.login)(
            request=mock.MagicMock(spec=fastapi.Request),
            response=fastapi.Response(),
            db=self.graph,
            email=self.email,
            password='secret',
            mfa_code=mfa_code,
        )


class StaleUserWriteTestCase(_LiveUserTestCase):
    async def test_deactivation_during_login_stands(self) -> None:
        gate = _Gate(True)
        login = asyncio.create_task(self._login(gate, rehash=False))
        await gate.wait_entered()
        await self._set('u.is_active = false, u.is_admin = false')
        gate.release.set()
        await login
        user = await self._user()
        self.assertFalse(user['is_active'])
        self.assertIsNotNone(user.get('last_login'))

    async def test_password_reset_during_login_rehash_stands(self) -> None:
        gate = _Gate(True)
        login = asyncio.create_task(self._login(gate, rehash=True))
        await gate.wait_entered()
        await self._set("u.password_hash = 'reset-hash'")
        gate.release.set()
        await login
        user = await self._user()
        self.assertEqual(user['password_hash'], 'reset-hash')

    async def test_deactivation_during_password_change_stands(self) -> None:
        gate = _Gate('new-hash')
        admin = models.User(
            email='admin@example.com',
            display_name='Admin',
            is_admin=True,
            created_at=datetime.datetime.now(datetime.UTC),
        )
        with mock.patch.object(password_auth, 'hash_password', new=gate):
            change = asyncio.create_task(
                users_endpoints.change_password(
                    self.email,
                    domain_models.PasswordChangeRequest(
                        new_password='N3w-Passw0rd!x'
                    ),
                    self.graph,
                    permissions.AuthContext(user=admin, auth_method='jwt'),
                )
            )
            await gate.wait_entered()
            await self._set('u.is_active = false')
            gate.release.set()
            await change
        user = await self._user()
        self.assertFalse(user['is_active'])
        self.assertEqual(user['password_hash'], 'new-hash')

    async def test_admin_reset_refused_after_to_service_account(self) -> None:
        gate = _Gate('new-hash')
        admin = models.User(
            email='admin@example.com',
            display_name='Admin',
            is_admin=True,
            created_at=datetime.datetime.now(datetime.UTC),
        )
        with mock.patch.object(password_auth, 'hash_password', new=gate):
            change = asyncio.create_task(
                users_endpoints.change_password(
                    self.email,
                    domain_models.PasswordChangeRequest(
                        new_password='N3w-Passw0rd!x'
                    ),
                    self.graph,
                    permissions.AuthContext(user=admin, auth_method='jwt'),
                )
            )
            await gate.wait_entered()
            await self._set('u.is_service_account = true')
            gate.release.set()
            with self.assertRaises(fastapi.HTTPException) as ctx:
                await change
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual((await self._user())['password_hash'], 'old-hash')

    async def test_non_admin_reset_refused_after_admin_grant(self) -> None:
        gate = _Gate('new-hash')
        operator = models.User(
            email='operator@example.com',
            display_name='Operator',
            created_at=datetime.datetime.now(datetime.UTC),
        )
        with mock.patch.object(password_auth, 'hash_password', new=gate):
            change = asyncio.create_task(
                users_endpoints.change_password(
                    self.email,
                    domain_models.PasswordChangeRequest(
                        new_password='N3w-Passw0rd!x'
                    ),
                    self.graph,
                    permissions.AuthContext(
                        user=operator,
                        auth_method='jwt',
                        permissions={'user:update'},
                    ),
                )
            )
            await gate.wait_entered()
            await self._set('u.is_admin = true')
            gate.release.set()
            with self.assertRaises(fastapi.HTTPException) as ctx:
                await change
        self.assertEqual(ctx.exception.status_code, 403)
        self.assertEqual((await self._user())['password_hash'], 'old-hash')

    async def test_password_reset_during_self_change_stands(self) -> None:
        gate = _Gate('new-hash')
        user = models.User(
            email=self.email,
            display_name='Stale',
            created_at=datetime.datetime.now(datetime.UTC),
        )
        with (
            mock.patch.object(
                password_auth, 'verify_password', return_value=True
            ),
            mock.patch.object(password_auth, 'hash_password', new=gate),
        ):
            change = asyncio.create_task(
                users_endpoints.change_password(
                    self.email,
                    domain_models.PasswordChangeRequest(
                        current_password='old',
                        new_password='N3w-Passw0rd!x',
                    ),
                    self.graph,
                    permissions.AuthContext(user=user, auth_method='jwt'),
                )
            )
            await gate.wait_entered()
            # An admin resets the password after the current one was
            # checked.
            await self._set("u.password_hash = 'reset-hash'")
            gate.release.set()
            with self.assertRaises(fastapi.HTTPException) as ctx:
                await change
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual((await self._user())['password_hash'], 'reset-hash')

    async def _patch_during(
        self,
        op: json_patch.PatchOperation,
        concurrent: typing.LiteralString,
    ) -> models.UserResponse:
        """Patch the user; run ``concurrent`` after the patch read."""
        admin = models.User(
            email='admin@example.com',
            display_name='Admin',
            is_admin=True,
            created_at=datetime.datetime.now(datetime.UTC),
        )
        entered = asyncio.Event()
        release = asyncio.Event()
        load = users_endpoints._load_user_memberships

        async def gated_load(
            db: graph.Graph, email: str
        ) -> list[dict[str, typing.Any]]:
            if not entered.is_set():
                entered.set()
                await release.wait()
            return await load(db, email)

        with mock.patch.object(
            users_endpoints, '_load_user_memberships', new=gated_load
        ):
            patch = asyncio.create_task(
                users_endpoints.patch_user(
                    self.email,
                    [op],
                    self.graph,
                    permissions.AuthContext(user=admin, auth_method='jwt'),
                )
            )
            # Bound the wait, and always release and await the patch, so
            # that a patch that fails early shows its error and does not
            # hang the test.
            try:
                await asyncio.wait_for(entered.wait(), 10)
                await self._set(concurrent)
            finally:
                release.set()
                result = await patch
        return result

    async def test_to_service_account_after_admin_grant(self) -> None:
        await self._patch_during(
            json_patch.PatchOperation(
                op='replace', path='/is_service_account', value=True
            ),
            'u.is_admin = true',
        )
        user = await self._user()
        self.assertTrue(user['is_service_account'])
        self.assertFalse(user['is_admin'])

    async def test_admin_grant_after_to_service_account(self) -> None:
        with self.assertRaises(fastapi.HTTPException) as ctx:
            await self._patch_during(
                json_patch.PatchOperation(
                    op='replace', path='/is_admin', value=True
                ),
                'u.is_service_account = true',
            )
        self.assertEqual(ctx.exception.status_code, 409)
        user = await self._user()
        self.assertTrue(user['is_service_account'])
        self.assertFalse(user['is_admin'])

    async def test_patch_user_does_not_undo_other_changes(self) -> None:
        # Another admin deactivates the user; a reset sets a new password.
        response = await self._patch_during(
            json_patch.PatchOperation(
                op='replace', path='/display_name', value='Renamed'
            ),
            "u.password_hash = 'reset-hash', u.is_active = false",
        )
        user = await self._user()
        self.assertEqual(user['display_name'], 'Renamed')
        self.assertEqual(user['password_hash'], 'reset-hash')
        self.assertFalse(user['is_active'])
        # The response shows the stored row, not the values read first.
        self.assertEqual(response.display_name, 'Renamed')
        self.assertFalse(response.is_active)

    async def test_patch_to_service_account_removes_password(self) -> None:
        admin = models.User(
            email='admin@example.com',
            display_name='Admin',
            is_admin=True,
            created_at=datetime.datetime.now(datetime.UTC),
        )
        await users_endpoints.patch_user(
            self.email,
            [
                json_patch.PatchOperation(
                    op='replace', path='/is_service_account', value=True
                )
            ],
            self.graph,
            permissions.AuthContext(user=admin, auth_method='jwt'),
        )
        user = await self._user()
        self.assertTrue(user['is_service_account'])
        self.assertIsNone(user.get('password_hash'))


class TotpReplayTestCase(_LiveUserTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.secret = pyotp.random_base32()
        await self.graph.execute(
            """
            MATCH (u:User {{email: {email}}})
            CREATE (:TOTPSecret {{secret: {secret}, enabled: true,
                                  backup_codes: []}})-[:MFA_FOR]->(u)
            """,
            {
                'email': self.email,
                'secret': encryption.TokenEncryption.get_instance().encrypt(
                    self.secret
                ),
            },
        )
        self.addAsyncCleanup(
            self.graph.execute,
            'MATCH (t:TOTPSecret)-[:MFA_FOR]->(:User {{email: {email}}}) '
            'DETACH DELETE t',
            {'email': self.email},
        )

    async def test_totp_code_works_once(self) -> None:
        auth = settings.get_auth_settings()
        code = pyotp.TOTP(
            self.secret,
            interval=auth.mfa_totp_period,
            digits=auth.mfa_totp_digits,
        ).now()
        gate = _Gate(True)
        gate.release.set()
        await self._login(gate, rehash=False, mfa_code=code)
        with self.assertRaises(fastapi.HTTPException) as ctx:
            await self._login(gate, rehash=False, mfa_code=code)
        self.assertEqual(ctx.exception.status_code, 401)
        self.assertEqual(ctx.exception.detail, 'Invalid MFA code')

    async def test_totp_code_works_once_when_concurrent(self) -> None:
        """Two logins with the same code at the same time: one only
        gets in (SEC-6)."""
        auth = settings.get_auth_settings()
        code = pyotp.TOTP(
            self.secret,
            interval=auth.mfa_totp_period,
            digits=auth.mfa_totp_digits,
        ).now()
        barrier = asyncio.Barrier(2)
        real_claim = auth_endpoints.claim_totp_step

        async def synced_claim(*args: typing.Any) -> bool:
            # Both logins have read the secret and checked the code;
            # release them together into the real claim.
            await asyncio.wait_for(barrier.wait(), 10)
            return await real_claim(*args)

        # One patch around both logins: two patch blocks that exit out
        # of order could leave a patch in place.
        with (
            mock.patch.object(
                password_auth, 'verify_password', return_value=True
            ),
            mock.patch.object(
                password_auth, 'needs_rehash', return_value=False
            ),
            mock.patch.object(
                auth_endpoints, 'claim_totp_step', new=synced_claim
            ),
        ):
            results = await asyncio.gather(
                *(self._call_login(code) for _ in range(2)),
                return_exceptions=True,
            )
        failures = [r for r in results if isinstance(r, BaseException)]
        self.assertEqual(len(failures), 1, results)
        failure = failures[0]
        assert isinstance(failure, fastapi.HTTPException), failure
        self.assertEqual(failure.status_code, 401)
        self.assertEqual(failure.detail, 'Invalid MFA code')

    async def test_login_code_cannot_disable_mfa(self) -> None:
        auth = settings.get_auth_settings()
        code = pyotp.TOTP(
            self.secret,
            interval=auth.mfa_totp_period,
            digits=auth.mfa_totp_digits,
        ).now()
        gate = _Gate(True)
        gate.release.set()
        await self._login(gate, rehash=False, mfa_code=code)
        # An SSO-only user proves identity with an MFA code.
        user = models.User(
            email=self.email,
            display_name='Stale',
            created_at=datetime.datetime.now(datetime.UTC),
        )
        with self.assertRaises(fastapi.HTTPException) as ctx:
            await mfa_endpoints.disable_mfa(
                db=self.graph,
                auth=permissions.AuthContext(user=user, auth_method='jwt'),
                current_password=None,
                mfa_code=code,
            )
        self.assertEqual(ctx.exception.status_code, 401)


class RefreshRotationTestCase(_LiveUserTestCase):
    """A logout of all sessions during a rotation leaves no live token
    (SEC-5)."""

    async def _live_tokens(self) -> int:
        rows = await self.graph.execute(
            'MATCH (u:User {{email: {email}}})<-[:ISSUED_TO]-(t) '
            'WHERE t.revoked = false RETURN count(t) AS n',
            {'email': self.email},
            ['n'],
        )
        return int(graph.parse_agtype(rows[0]['n']))

    async def _rotate_with_logout(self, *, before_mint: bool) -> None:
        auth = settings.get_auth_settings()
        _, refresh, _ = await tokens.issue_token_pair(
            self.graph,
            principal_type='user',
            principal_id=self.email,
            auth_settings=auth,
        )
        user = models.User(
            email=self.email,
            display_name='Stale',
            created_at=datetime.datetime.now(datetime.UTC),
        )

        async def logout_all() -> None:
            await inspect.unwrap(auth_endpoints.logout)(
                request=mock.MagicMock(spec=fastapi.Request),
                response=fastapi.Response(),
                db=self.graph,
                auth=permissions.AuthContext(
                    user=user, session_id='none', auth_method='jwt'
                ),
                revoke_all_sessions=True,
            )

        issue = tokens.issue_token_pair

        async def issue_around_logout(
            *args: typing.Any, **kwargs: typing.Any
        ) -> tuple[str, str, dict[str, typing.Any]]:
            if before_mint:
                await logout_all()
            result = await issue(*args, **kwargs)
            if not before_mint:
                await logout_all()
            return result

        with (
            mock.patch.object(
                tokens, 'issue_token_pair', new=issue_around_logout
            ),
            contextlib.suppress(fastapi.HTTPException),
        ):
            await auth_endpoints._rotate_refresh_token(
                self.graph, refresh, auth
            )
        self.assertEqual(await self._live_tokens(), 0)

    async def test_two_tab_race_is_not_an_error(self) -> None:
        auth = settings.get_auth_settings()
        _, refresh, _ = await tokens.issue_token_pair(
            self.graph,
            principal_type='user',
            principal_id=self.email,
            auth_settings=auth,
        )
        issue = tokens.issue_token_pair
        calls = 0

        async def other_tab_first(
            *args: typing.Any, **kwargs: typing.Any
        ) -> tuple[str, str, dict[str, typing.Any]]:
            nonlocal calls
            calls += 1
            if calls == 1:
                # The second tab rotates the same token to the end.
                await auth_endpoints._rotate_refresh_token(
                    self.graph, refresh, auth
                )
            return await issue(*args, **kwargs)

        with (
            mock.patch.object(tokens, 'issue_token_pair', new=other_tab_first),
            self.assertLogs(auth_endpoints.LOGGER, 'WARNING') as logs,
            self.assertRaises(fastapi.HTTPException),
        ):
            await auth_endpoints._rotate_refresh_token(
                self.graph, refresh, auth
            )
        reuse = [r for r in logs.records if 'reuse detected' in r.msg]
        self.assertEqual([r.levelname for r in reuse], ['WARNING'])

    async def test_logout_before_successor_is_created(self) -> None:
        await self._rotate_with_logout(before_mint=True)

    async def test_logout_after_successor_is_created(self) -> None:
        await self._rotate_with_logout(before_mint=False)


class MfaVerifyRaceTestCase(_LiveUserTestCase):
    """Verify enables only the secret that it checked the code against
    (SEC-6 related)."""

    async def _create_secret(self, secret_id: str, secret: str) -> None:
        await self.graph.execute(
            """
            MATCH (u:User {{email: {email}}})
            CREATE (:TOTPSecret {{id: {id}, secret: {secret},
                                  enabled: false, backup_codes: []}})
                   -[:MFA_FOR]->(u)
            """,
            {
                'email': self.email,
                'id': secret_id,
                'secret': encryption.TokenEncryption.get_instance().encrypt(
                    secret
                ),
            },
        )

    async def test_setup_during_verify_is_not_enabled(self) -> None:
        old_secret = pyotp.random_base32()
        await self._create_secret(f'old-{self.email}', old_secret)
        self.addAsyncCleanup(
            self.graph.execute,
            'MATCH (t:TOTPSecret)-[:MFA_FOR]->(:User {{email: {email}}}) '
            'DETACH DELETE t',
            {'email': self.email},
        )
        auth = settings.get_auth_settings()
        code = pyotp.TOTP(
            old_secret,
            interval=auth.mfa_totp_period,
            digits=auth.mfa_totp_digits,
        ).now()
        check = totp.verify_totp_code

        async def check_then_setup(
            *args: typing.Any, **kwargs: typing.Any
        ) -> tuple[int | None, str | None]:
            result = await check(*args, **kwargs)
            # A new setup replaces the pending secret after the check.
            await self.graph.execute(
                'MATCH (t:TOTPSecret {{id: {id}}}) DETACH DELETE t',
                {'id': f'old-{self.email}'},
            )
            await self._create_secret(
                f'new-{self.email}', pyotp.random_base32()
            )
            return result

        user = models.User(
            email=self.email,
            display_name='Stale',
            created_at=datetime.datetime.now(datetime.UTC),
        )
        with (
            mock.patch(
                'imbi.api.endpoints.mfa.verify_totp_code',
                new=check_then_setup,
            ),
            self.assertRaises(fastapi.HTTPException) as ctx,
        ):
            await inspect.unwrap(mfa_endpoints.verify_and_enable_mfa)(
                request=mock.MagicMock(spec=fastapi.Request),
                verify_request=mfa_endpoints.MFAVerifyRequest(code=code),
                db=self.graph,
                auth=permissions.AuthContext(user=user, auth_method='jwt'),
            )
        self.assertEqual(ctx.exception.status_code, 409)
        rows = await self.graph.execute(
            'MATCH (t:TOTPSecret {{id: {id}}}) '
            'RETURN t.enabled AS e, t.last_used_step AS s',
            {'id': f'new-{self.email}'},
            ['e', 's'],
        )
        self.assertFalse(graph.parse_agtype(rows[0]['e']))
        # The step of the old secret's code is not put on the new one.
        self.assertIsNone(graph.parse_agtype(rows[0]['s']))


class ServiceAccountPatchTestCase(unittest.IsolatedAsyncioTestCase):
    """A PATCH does not undo a deactivation made after its read
    (SEC-2)."""

    async def asyncSetUp(self) -> None:
        await graph.initialize()
        self.graph = graph.Graph()
        await self.graph.open()
        self.addAsyncCleanup(self.graph.close)
        self.slug = f'sa-{uuid.uuid4().hex[:8]}'
        await self.graph.execute(
            'CREATE (:ServiceAccount {{id: {slug}, slug: {slug}, '
            "display_name: 'Bot', is_active: true, created_at: {now}}})",
            {
                'slug': self.slug,
                'now': datetime.datetime.now(datetime.UTC).isoformat(),
            },
        )
        self.addAsyncCleanup(
            self.graph.execute,
            'MATCH (s:ServiceAccount {{slug: {slug}}}) DETACH DELETE s',
            {'slug': self.slug},
        )

    async def test_patch_does_not_reactivate(self) -> None:
        match = self.graph.match

        async def match_then_deactivate(
            *args: typing.Any, **kwargs: typing.Any
        ) -> typing.Any:
            result = await match(*args, **kwargs)
            await self.graph.execute(
                'MATCH (s:ServiceAccount {{slug: {slug}}}) '
                'SET s.is_active = false',
                {'slug': self.slug},
            )
            return result

        with mock.patch.object(self.graph, 'match', new=match_then_deactivate):
            await sa_endpoints.patch_service_account(
                self.slug,
                [
                    json_patch.PatchOperation(
                        op='replace', path='/display_name', value='Renamed'
                    )
                ],
                self.graph,
                permissions.AuthContext(
                    user=models.User(
                        email='admin@example.com',
                        display_name='Admin',
                        is_admin=True,
                        created_at=datetime.datetime.now(datetime.UTC),
                    ),
                    auth_method='jwt',
                ),
            )
        rows = await self.graph.execute(
            'MATCH (s:ServiceAccount {{slug: {slug}}}) '
            'RETURN s.is_active AS a, s.display_name AS d',
            {'slug': self.slug},
            ['a', 'd'],
        )
        self.assertFalse(graph.parse_agtype(rows[0]['a']))
        self.assertEqual(graph.parse_agtype(rows[0]['d']), 'Renamed')
