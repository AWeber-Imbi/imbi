"""Tests for MFA endpoints."""

import base64
import datetime
import typing
from unittest import mock

import pyotp
from fastapi import testclient

from apps.api.tests import support
from imbi.api import models, settings
from imbi.api.auth import password, permissions
from imbi.api.middleware import rate_limit
from imbi.common import graph


class MFAEndpointsTestCase(support.SharedAppTestCase):
    """Test MFA endpoint functionality."""

    def setUp(self) -> None:
        """Set up test fixtures."""
        # Reset the slowapi limiter so the new /mfa/verify 5/min cap
        # doesn't bleed across tests in this suite (TestClient reuses
        # 127.0.0.1, which is the limiter key).
        rate_limit.limiter.reset()

        # Create test user
        self.test_user = models.User(
            email='test@example.com',
            display_name='Test User',
            is_active=True,
            password_hash=password.hash_password('testpassword123'),
            created_at=datetime.datetime.now(datetime.UTC),
        )

        self.auth_settings = settings.Auth(
            jwt_secret='test-secret-key-min-32-chars-long',
            mfa_issuer_name='TestApp',
            mfa_totp_period=30,
            mfa_totp_digits=6,
        )

        # Set up auth context
        self.auth_context = permissions.AuthContext(
            user=self.test_user,
            session_id='test-session',
            auth_method='jwt',
            permissions=set(),
        )

        async def mock_get_current_user():
            return self.auth_context

        self.test_app.dependency_overrides[permissions.get_current_user] = (
            mock_get_current_user
        )

        # Set up mock graph database
        self.mock_db = mock.AsyncMock(spec=graph.Graph)
        self.test_app.dependency_overrides[graph._inject_graph] = lambda: (
            self.mock_db
        )

        self.client = testclient.TestClient(self.test_app)

        # Mock encryption for MFA tests (plaintext secrets)
        from imbi.common.auth.encryption import TokenEncryption

        mock_encryptor = mock.Mock()
        mock_encryptor.decrypt = mock.Mock(
            side_effect=lambda x: x,
        )
        mock_encryptor.encrypt = mock.Mock(
            side_effect=lambda x: x,
        )

        self.encryption_patcher = mock.patch.object(
            TokenEncryption,
            'get_instance',
            return_value=mock_encryptor,
        )
        self.encryption_patcher.start()

    def tearDown(self) -> None:
        """Clean up test fixtures."""
        self.encryption_patcher.stop()

    def test_get_mfa_status_not_setup(self) -> None:
        """Test MFA status when not setup."""
        self.mock_db.execute.return_value = []

        with (
            mock.patch(
                'imbi.api.settings.get_auth_settings',
            ) as mock_settings,
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
        ):
            mock_settings.return_value = self.auth_settings

            response = self.client.get('/mfa/status')

            self.assertEqual(response.status_code, 200)
            data = response.json()
            self.assertEqual(data['enabled'], False)
            self.assertEqual(
                data['backup_codes_remaining'],
                0,
            )
            self.assertTrue(data['has_password'])

    def test_get_mfa_status_oauth_only_user(self) -> None:
        """has_password is false for a user without a password."""
        self.test_user.password_hash = None
        self.mock_db.execute.return_value = []

        response = self.client.get('/mfa/status')

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['has_password'])

    def test_get_mfa_status_enabled(self) -> None:
        """Test MFA status when enabled."""
        totp_data = {
            'secret': 'JBSWY3DPEHPK3PXP',
            'enabled': True,
            'backup_codes': ['abc123', 'def456', 'ghi789'],
            'created_at': datetime.datetime.now(
                datetime.UTC,
            ),
        }

        self.mock_db.execute.return_value = [
            {'n': totp_data},
        ]

        with (
            mock.patch(
                'imbi.api.settings.get_auth_settings',
            ) as mock_settings,
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
        ):
            mock_settings.return_value = self.auth_settings

            response = self.client.get('/mfa/status')

            self.assertEqual(response.status_code, 200)
            data = response.json()
            self.assertEqual(data['enabled'], True)
            self.assertEqual(
                data['backup_codes_remaining'],
                3,
            )
            self.assertTrue(data['has_password'])

    def test_get_mfa_status_not_enabled(self) -> None:
        """Test MFA status when setup but not enabled."""
        totp_data = {
            'secret': 'JBSWY3DPEHPK3PXP',
            'enabled': False,
            'backup_codes': [],
            'created_at': datetime.datetime.now(
                datetime.UTC,
            ),
        }

        self.mock_db.execute.return_value = [
            {'n': totp_data},
        ]

        with (
            mock.patch(
                'imbi.api.settings.get_auth_settings',
            ) as mock_settings,
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
        ):
            mock_settings.return_value = self.auth_settings

            response = self.client.get('/mfa/status')

            self.assertEqual(response.status_code, 200)
            data = response.json()
            self.assertEqual(data['enabled'], False)
            self.assertEqual(
                data['backup_codes_remaining'],
                0,
            )

    def test_setup_mfa_success(self) -> None:
        """Test successful MFA setup."""
        # No TOTP secret stays after the delete of pending secrets
        self.mock_db.execute.return_value = []
        support.lock_on_execute(self.mock_db)

        # Mock QR code generation
        mock_qr = mock.Mock()
        mock_img = mock.Mock()
        mock_qr.make_image.return_value = mock_img

        def mock_save(buffer, format):
            buffer.write(b'fake-qr-code-png-data')

        mock_img.save = mock_save

        with (
            mock.patch(
                'imbi.api.settings.get_auth_settings',
            ) as mock_settings,
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
            mock.patch(
                'qrcode.QRCode',
                return_value=mock_qr,
            ),
        ):
            mock_settings.return_value = self.auth_settings

            response = self.client.post('/mfa/setup')

            self.assertEqual(response.status_code, 200)
            data = response.json()

            # Verify response structure
            self.assertIn('secret', data)
            self.assertIn('provisioning_uri', data)
            self.assertIn('backup_codes', data)
            self.assertIn('qr_code', data)

            # Verify secret format (base32)
            self.assertTrue(data['secret'].isalnum())
            self.assertTrue(data['secret'].isupper())

            # Verify provisioning URI format
            self.assertTrue(
                data['provisioning_uri'].startswith('otpauth://totp/')
            )
            self.assertIn(
                'TestApp',
                data['provisioning_uri'],
            )

            # Verify backup codes (10 codes, 8-char hex)
            self.assertEqual(len(data['backup_codes']), 10)
            for code in data['backup_codes']:
                self.assertEqual(len(code), 8)
                self.assertTrue(all(c in '0123456789abcdef' for c in code))

            # Verify QR code (base64-encoded PNG)
            try:
                base64.b64decode(data['qr_code'])
            except (
                ValueError,
                TypeError,
                base64.binascii.Error,
            ) as err:
                self.fail(f'QR code is not valid base64: {err}')

    def test_verify_mfa_valid_code(self) -> None:
        """Test MFA verification with valid code."""
        secret = 'JBSWY3DPEHPK3PXP'
        totp = pyotp.TOTP(secret)
        valid_code = totp.now()

        totp_data = {
            'secret': secret,
            'enabled': False,
            'backup_codes': [],
            'created_at': datetime.datetime.now(
                datetime.UTC,
            ),
        }

        self.mock_db.execute.return_value = [
            {'n': totp_data},
        ]

        with (
            mock.patch(
                'imbi.api.settings.get_auth_settings',
            ) as mock_settings,
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
        ):
            mock_settings.return_value = self.auth_settings

            response = self.client.post(
                '/mfa/verify',
                json={'code': valid_code},
            )

            self.assertEqual(response.status_code, 204)

    def test_verify_mfa_invalid_code(self) -> None:
        """Test MFA verification with invalid code."""
        totp_data = {
            'secret': 'JBSWY3DPEHPK3PXP',
            'enabled': False,
            'backup_codes': [],
            'created_at': datetime.datetime.now(
                datetime.UTC,
            ),
        }

        self.mock_db.execute.return_value = [
            {'n': totp_data},
        ]

        with (
            mock.patch(
                'imbi.api.settings.get_auth_settings',
            ) as mock_settings,
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
        ):
            mock_settings.return_value = self.auth_settings

            response = self.client.post(
                '/mfa/verify',
                json={'code': '000000'},
            )

            self.assertEqual(response.status_code, 401)
            self.assertEqual(
                response.json()['detail'],
                'Invalid MFA code',
            )

    def test_verify_mfa_already_enabled_does_not_claim_code(self) -> None:
        """Verify with MFA on gives 409 and does not use up the code."""
        self.mock_db.execute.return_value = [
            {
                'n': {
                    'id': 'secret-1',
                    'secret': 'JBSWY3DPEHPK3PXP',
                    'enabled': True,
                    'backup_codes': [],
                }
            },
        ]

        with (
            mock.patch(
                'imbi.api.settings.get_auth_settings',
                return_value=self.auth_settings,
            ),
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
            mock.patch(
                'imbi.api.endpoints.mfa.claim_totp_step',
            ) as claim,
        ):
            response = self.client.post('/mfa/verify', json={'code': '123456'})

        self.assertEqual(response.status_code, 409)
        claim.assert_not_called()
        self.assertEqual(self.mock_db.execute.await_count, 1)

    def test_verify_mfa_not_setup(self) -> None:
        """Test MFA verification when not setup."""
        self.mock_db.execute.return_value = []

        with (
            mock.patch(
                'imbi.api.settings.get_auth_settings',
            ) as mock_settings,
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
        ):
            mock_settings.return_value = self.auth_settings

            response = self.client.post(
                '/mfa/verify',
                json={'code': '123456'},
            )

            self.assertEqual(response.status_code, 404)
            self.assertEqual(
                response.json()['detail'],
                'MFA not setup for this user',
            )

    def test_disable_mfa_success(self) -> None:
        """Test MFA disable with valid password."""
        self.mock_db.execute.return_value = [
            {'n': {'secret': 'x', 'enabled': True, 'backup_codes': []}},
        ]

        with (
            mock.patch(
                'imbi.api.settings.get_auth_settings',
            ) as mock_settings,
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
        ):
            mock_settings.return_value = self.auth_settings

            response = self.client.request(
                'DELETE',
                '/mfa/disable',
                json={'current_password': 'testpassword123'},
            )

            self.assertEqual(response.status_code, 204)

    def test_disable_mfa_invalid_password(self) -> None:
        """Test MFA disable with invalid password."""
        self.mock_db.execute.return_value = [
            {'n': {'secret': 'x', 'enabled': True, 'backup_codes': []}},
        ]

        with (
            mock.patch(
                'imbi.api.settings.get_auth_settings',
            ) as mock_settings,
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
        ):
            mock_settings.return_value = self.auth_settings

            response = self.client.request(
                'DELETE',
                '/mfa/disable',
                json={'current_password': 'wrongpassword'},
            )

            self.assertEqual(response.status_code, 401)
            self.assertEqual(
                response.json()['detail'],
                'Invalid password',
            )

    def test_disable_mfa_no_password_hash(self) -> None:
        """Test MFA disable when user has no password."""
        # User without password (OAuth-only)
        oauth_user = models.User(
            email='oauth@example.com',
            display_name='OAuth User',
            is_active=True,
            password_hash=None,
            created_at=datetime.datetime.now(datetime.UTC),
        )

        self.auth_context = permissions.AuthContext(
            user=oauth_user,
            session_id='test-session',
            auth_method='jwt',
            permissions=set(),
        )

        async def mock_get_current_user():
            return self.auth_context

        self.test_app.dependency_overrides[permissions.get_current_user] = (
            mock_get_current_user
        )

        self.mock_db.execute.return_value = [
            {'n': {'secret': 'x', 'enabled': True, 'backup_codes': []}},
        ]

        with (
            mock.patch(
                'imbi.api.settings.get_auth_settings',
            ) as mock_settings,
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
        ):
            mock_settings.return_value = self.auth_settings

            response = self.client.request(
                'DELETE',
                '/mfa/disable',
                json={'current_password': 'anything'},
            )

            self.assertEqual(response.status_code, 401)
            self.assertEqual(
                response.json()['detail'],
                'MFA code required to disable MFA (OAuth-only account)',
            )

    def test_disable_mfa_password_user_not_enabled(self) -> None:
        """Password user gets 404 when MFA was never enabled.

        Mirrors the OAuth-only path: a pending (or absent) TOTPSecret
        cannot be disabled even with a valid password.
        """
        self.mock_db.execute.return_value = []

        with (
            mock.patch(
                'imbi.api.settings.get_auth_settings',
            ) as mock_settings,
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
        ):
            mock_settings.return_value = self.auth_settings

            response = self.client.request(
                'DELETE',
                '/mfa/disable',
                json={'current_password': 'testpassword123'},
            )

            self.assertEqual(response.status_code, 404)
            self.assertEqual(response.json()['detail'], 'MFA not enabled')

    def test_verify_mfa_decryption_failure(self) -> None:
        """Test MFA verification when decryption fails."""
        totp_data = {
            'secret': 'encrypted-secret-here',
            'enabled': False,
            'backup_codes': [],
            'created_at': datetime.datetime.now(
                datetime.UTC,
            ),
        }

        self.mock_db.execute.return_value = [
            {'n': totp_data},
        ]

        # Mock encryptor that fails to decrypt
        mock_encryptor = mock.Mock()
        mock_encryptor.decrypt = mock.Mock(
            side_effect=ValueError('Decryption failed'),
        )

        with (
            mock.patch(
                'imbi.api.settings.get_auth_settings',
            ) as mock_settings,
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
            mock.patch(
                'imbi.common.auth.encryption.TokenEncryption.get_instance',
                return_value=mock_encryptor,
            ),
        ):
            mock_settings.return_value = self.auth_settings

            response = self.client.post(
                '/mfa/verify',
                json={'code': '123456'},
            )

            self.assertEqual(response.status_code, 500)
            self.assertIn(
                'Failed to decrypt MFA secret',
                response.json()['detail'],
            )

    def test_verify_mfa_decryption_returns_none(self) -> None:
        """Test MFA verification when decryption returns None."""
        totp_data = {
            'secret': 'encrypted-secret-here',
            'enabled': False,
            'backup_codes': [],
            'created_at': datetime.datetime.now(
                datetime.UTC,
            ),
        }

        self.mock_db.execute.return_value = [
            {'n': totp_data},
        ]

        # Mock encryptor that returns None
        mock_encryptor = mock.Mock()
        mock_encryptor.decrypt = mock.Mock(return_value=None)

        with (
            mock.patch(
                'imbi.api.settings.get_auth_settings',
            ) as mock_settings,
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
            mock.patch(
                'imbi.common.auth.encryption.TokenEncryption.get_instance',
                return_value=mock_encryptor,
            ),
        ):
            mock_settings.return_value = self.auth_settings

            response = self.client.post(
                '/mfa/verify',
                json={'code': '123456'},
            )

            self.assertEqual(response.status_code, 500)
            self.assertIn(
                'Failed to decrypt MFA secret',
                response.json()['detail'],
            )

    def test_verify_mfa_with_backup_code(self) -> None:
        """Test MFA verification with backup code."""
        secret = 'JBSWY3DPEHPK3PXP'
        backup_code_plain = 'backup12'
        backup_code_hash = password.hash_password(
            backup_code_plain,
        )

        totp_data = {
            'secret': secret,
            'enabled': False,
            'backup_codes': [backup_code_hash, 'other_hash'],
            'created_at': datetime.datetime.now(
                datetime.UTC,
            ),
        }

        self.mock_db.execute.return_value = [
            {'n': totp_data},
        ]

        with (
            mock.patch(
                'imbi.api.settings.get_auth_settings',
            ) as mock_settings,
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
        ):
            mock_settings.return_value = self.auth_settings

            response = self.client.post(
                '/mfa/verify',
                json={'code': backup_code_plain},
            )

            self.assertEqual(response.status_code, 204)

    def test_verify_mfa_with_backup_code_race_returns_401(self) -> None:
        """The atomic SET reports zero rows when another verifier won.

        Simulates the H6 race during ``POST /mfa/verify``: the in-memory
        Argon2 loop matches one of the stored hashes, but by the time
        the ``WHERE {used_hash} IN t.backup_codes`` SET fires the row
        has already had its codes rewritten by a parallel verify.
        """
        secret = 'JBSWY3DPEHPK3PXP'
        backup_code_plain = 'racybk12'
        backup_code_hash = password.hash_password(backup_code_plain)
        totp_data = {
            'secret': secret,
            'enabled': False,
            'backup_codes': [backup_code_hash],
            'created_at': datetime.datetime.now(datetime.UTC),
        }
        # First execute() = TOTP read (returns the row); second = the
        # atomic update (returns no rows = race lost).
        self.mock_db.execute.side_effect = [
            [{'n': totp_data}],
            [],
        ]

        with (
            mock.patch(
                'imbi.api.settings.get_auth_settings',
            ) as mock_settings,
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
        ):
            mock_settings.return_value = self.auth_settings
            response = self.client.post(
                '/mfa/verify',
                json={'code': backup_code_plain},
            )

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()['detail'], 'Invalid MFA code')

    def _verify_after_lost_claim(
        self, current: dict[str, typing.Any] | None
    ) -> typing.Any:
        """POST /mfa/verify with a TOTP code whose step claim fails.

        execute() calls: TOTP read, step claim (no row), TOTP read
        again (``current``).
        """
        secret = 'JBSWY3DPEHPK3PXP'
        totp_data = {
            'id': 'secret-a',
            'secret': secret,
            'enabled': False,
            'backup_codes': [],
        }
        self.mock_db.execute.side_effect = [
            [{'n': totp_data}],
            [],
            [{'n': current}] if current else [],
        ]
        with (
            mock.patch(
                'imbi.api.settings.get_auth_settings',
            ) as mock_settings,
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
        ):
            mock_settings.return_value = self.auth_settings
            response = self.client.post(
                '/mfa/verify',
                json={'code': pyotp.TOTP(secret).now()},
            )
        claim_query, claim_params = self.mock_db.execute.await_args_list[
            1
        ].args
        self.assertIn('coalesce(t.id', claim_query)
        self.assertEqual(claim_params['id'], 'secret-a')
        return response

    def test_verify_mfa_replayed_code_returns_401(self) -> None:
        """A step already used on the same secret is a replay."""
        response = self._verify_after_lost_claim({'id': 'secret-a'})
        self.assertEqual(response.status_code, 401)

    def test_verify_mfa_replaced_secret_returns_409(self) -> None:
        """A new setup that replaced the secret is a conflict."""
        response = self._verify_after_lost_claim({'id': 'secret-b'})
        self.assertEqual(response.status_code, 409)

    def test_disable_mfa_password_required(self) -> None:
        """Test MFA disable requires password."""
        with (
            mock.patch(
                'imbi.api.settings.get_auth_settings',
            ) as mock_settings,
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
        ):
            mock_settings.return_value = self.auth_settings

            # No password provided
            response = self.client.request(
                'DELETE',
                '/mfa/disable',
                json={},
            )

            self.assertEqual(response.status_code, 401)
            self.assertEqual(
                response.json()['detail'],
                'Password required to disable MFA',
            )

    def test_disable_mfa_oauth_user_with_valid_mfa_code(
        self,
    ) -> None:
        """Test OAuth user can disable MFA with valid code."""
        oauth_user = models.User(
            email='oauth@example.com',
            display_name='OAuth User',
            is_active=True,
            password_hash=None,
            created_at=datetime.datetime.now(datetime.UTC),
        )

        self.auth_context = permissions.AuthContext(
            user=oauth_user,
            session_id='test-session',
            auth_method='jwt',
            permissions=set(),
        )

        async def mock_get_current_user():
            return self.auth_context

        self.test_app.dependency_overrides[permissions.get_current_user] = (
            mock_get_current_user
        )

        secret = 'JBSWY3DPEHPK3PXP'
        totp = pyotp.TOTP(secret)
        valid_code = totp.now()

        totp_data = {
            'secret': secret,
            'enabled': True,
            'backup_codes': [],
            'created_at': datetime.datetime.now(
                datetime.UTC,
            ),
        }

        self.mock_db.execute.return_value = [
            {'n': totp_data},
        ]

        with (
            mock.patch(
                'imbi.api.settings.get_auth_settings',
            ) as mock_settings,
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
        ):
            mock_settings.return_value = self.auth_settings

            response = self.client.request(
                'DELETE',
                '/mfa/disable',
                json={'mfa_code': valid_code},
            )

            self.assertEqual(response.status_code, 204)

    def test_disable_mfa_oauth_user_with_backup_code(
        self,
    ) -> None:
        """Test OAuth user can disable MFA with backup code."""
        oauth_user = models.User(
            email='oauth@example.com',
            display_name='OAuth User',
            is_active=True,
            password_hash=None,
            created_at=datetime.datetime.now(datetime.UTC),
        )

        self.auth_context = permissions.AuthContext(
            user=oauth_user,
            session_id='test-session',
            auth_method='jwt',
            permissions=set(),
        )

        async def mock_get_current_user():
            return self.auth_context

        self.test_app.dependency_overrides[permissions.get_current_user] = (
            mock_get_current_user
        )

        secret = 'JBSWY3DPEHPK3PXP'
        backup_code_plain = 'backup99'
        backup_code_hash = password.hash_password(
            backup_code_plain,
        )

        totp_data = {
            'secret': secret,
            'enabled': True,
            'backup_codes': [backup_code_hash],
            'created_at': datetime.datetime.now(
                datetime.UTC,
            ),
        }

        self.mock_db.execute.return_value = [
            {'n': totp_data},
        ]

        with (
            mock.patch(
                'imbi.api.settings.get_auth_settings',
            ) as mock_settings,
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
        ):
            mock_settings.return_value = self.auth_settings

            response = self.client.request(
                'DELETE',
                '/mfa/disable',
                json={'mfa_code': backup_code_plain},
            )

            self.assertEqual(response.status_code, 204)

    def test_disable_mfa_oauth_user_with_invalid_mfa_code(
        self,
    ) -> None:
        """Test OAuth user cannot disable MFA with bad code."""
        oauth_user = models.User(
            email='oauth@example.com',
            display_name='OAuth User',
            is_active=True,
            password_hash=None,
            created_at=datetime.datetime.now(datetime.UTC),
        )

        self.auth_context = permissions.AuthContext(
            user=oauth_user,
            session_id='test-session',
            auth_method='jwt',
            permissions=set(),
        )

        async def mock_get_current_user():
            return self.auth_context

        self.test_app.dependency_overrides[permissions.get_current_user] = (
            mock_get_current_user
        )

        secret = 'JBSWY3DPEHPK3PXP'

        totp_data = {
            'secret': secret,
            'enabled': True,
            'backup_codes': [],
            'created_at': datetime.datetime.now(
                datetime.UTC,
            ),
        }

        self.mock_db.execute.return_value = [
            {'n': totp_data},
        ]

        with (
            mock.patch(
                'imbi.api.settings.get_auth_settings',
            ) as mock_settings,
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
        ):
            mock_settings.return_value = self.auth_settings

            response = self.client.request(
                'DELETE',
                '/mfa/disable',
                json={'mfa_code': '000000'},
            )

            self.assertEqual(response.status_code, 401)
            self.assertEqual(
                response.json()['detail'],
                'Invalid MFA code',
            )

    def test_disable_mfa_oauth_user_mfa_not_enabled(
        self,
    ) -> None:
        """Test OAuth user cannot disable MFA when off."""
        oauth_user = models.User(
            email='oauth@example.com',
            display_name='OAuth User',
            is_active=True,
            password_hash=None,
            created_at=datetime.datetime.now(datetime.UTC),
        )

        self.auth_context = permissions.AuthContext(
            user=oauth_user,
            session_id='test-session',
            auth_method='jwt',
            permissions=set(),
        )

        async def mock_get_current_user():
            return self.auth_context

        self.test_app.dependency_overrides[permissions.get_current_user] = (
            mock_get_current_user
        )

        self.mock_db.execute.return_value = []

        with (
            mock.patch(
                'imbi.api.settings.get_auth_settings',
            ) as mock_settings,
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
        ):
            mock_settings.return_value = self.auth_settings

            response = self.client.request(
                'DELETE',
                '/mfa/disable',
                json={'mfa_code': '123456'},
            )

            self.assertEqual(response.status_code, 404)
            self.assertEqual(
                response.json()['detail'],
                'MFA not enabled',
            )

    def test_disable_mfa_oauth_user_decryption_failure(
        self,
    ) -> None:
        """Test OAuth user MFA disable when decrypt fails."""
        oauth_user = models.User(
            email='oauth@example.com',
            display_name='OAuth User',
            is_active=True,
            password_hash=None,
            created_at=datetime.datetime.now(datetime.UTC),
        )

        self.auth_context = permissions.AuthContext(
            user=oauth_user,
            session_id='test-session',
            auth_method='jwt',
            permissions=set(),
        )

        async def mock_get_current_user():
            return self.auth_context

        self.test_app.dependency_overrides[permissions.get_current_user] = (
            mock_get_current_user
        )

        totp_data = {
            'secret': 'encrypted-secret',
            'enabled': True,
            'backup_codes': [],
            'created_at': datetime.datetime.now(
                datetime.UTC,
            ),
        }

        self.mock_db.execute.return_value = [
            {'n': totp_data},
        ]

        # Mock encryptor that fails to decrypt
        mock_encryptor = mock.Mock()
        mock_encryptor.decrypt = mock.Mock(
            side_effect=TypeError('Decryption type error'),
        )

        with (
            mock.patch(
                'imbi.api.settings.get_auth_settings',
            ) as mock_settings,
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
            mock.patch(
                'imbi.common.auth.encryption.TokenEncryption.get_instance',
                return_value=mock_encryptor,
            ),
        ):
            mock_settings.return_value = self.auth_settings

            response = self.client.request(
                'DELETE',
                '/mfa/disable',
                json={'mfa_code': '123456'},
            )

            self.assertEqual(response.status_code, 500)
            self.assertIn(
                'Failed to decrypt MFA secret',
                response.json()['detail'],
            )

    def test_disable_mfa_oauth_user_pending_setup_not_enabled(
        self,
    ) -> None:
        """OAuth user cannot disable via a pending (enabled=False) setup."""
        oauth_user = models.User(
            email='oauth@example.com',
            display_name='OAuth User',
            is_active=True,
            password_hash=None,
            created_at=datetime.datetime.now(datetime.UTC),
        )

        self.auth_context = permissions.AuthContext(
            user=oauth_user,
            session_id='test-session',
            auth_method='jwt',
            permissions=set(),
        )

        async def mock_get_current_user():
            return self.auth_context

        self.test_app.dependency_overrides[permissions.get_current_user] = (
            mock_get_current_user
        )

        secret = 'JBSWY3DPEHPK3PXP'
        totp = pyotp.TOTP(secret)
        valid_code = totp.now()

        totp_data = {
            'secret': secret,
            'enabled': False,
            'backup_codes': [],
            'created_at': datetime.datetime.now(
                datetime.UTC,
            ),
        }

        self.mock_db.execute.return_value = [
            {'n': totp_data},
        ]

        with (
            mock.patch(
                'imbi.api.settings.get_auth_settings',
            ) as mock_settings,
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
        ):
            mock_settings.return_value = self.auth_settings

            response = self.client.request(
                'DELETE',
                '/mfa/disable',
                json={'mfa_code': valid_code},
            )

            self.assertEqual(response.status_code, 404)
            self.assertEqual(
                response.json()['detail'],
                'MFA not enabled',
            )
