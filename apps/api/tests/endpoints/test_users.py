"""Tests for user CRUD endpoints"""

import datetime
import typing
import unittest
from unittest import mock

from fastapi import testclient

from apps.api.tests import support
from imbi.api import models
from imbi.common import graph


class UserEndpointsTestCase(support.SharedAppTestCase):
    """Test cases for user CRUD endpoints."""

    def setUp(self) -> None:
        """Set up test app with admin authentication context."""
        from imbi.api.auth import permissions

        # Create an admin user for authentication
        self.admin_user = models.User(
            email='admin@example.com',
            display_name='Admin User',
            password_hash='$argon2id$hashed',
            is_active=True,
            is_admin=True,
            is_service_account=False,
            created_at=datetime.datetime.now(datetime.UTC),
        )

        self.auth_context = permissions.AuthContext(
            user=self.admin_user,
            session_id='test-session',
            auth_method='jwt',
            permissions={
                'user:create',
                'user:read',
                'user:update',
                'user:delete',
            },
        )

        # Override the get_current_user dependency
        async def mock_get_current_user():
            return self.auth_context

        self.test_app.dependency_overrides[permissions.get_current_user] = (
            mock_get_current_user
        )

        self.mock_db = mock.AsyncMock(spec=graph.Graph)
        self.test_app.dependency_overrides[graph._inject_graph] = lambda: (
            self.mock_db
        )

        # The user delete: Cypher goes to mock_db.execute.
        async def locked_with_connection(
            _key: str, work: typing.Any
        ) -> typing.Any:
            return await work(self.mock_db.execute, mock.AsyncMock())

        self.mock_db.locked_with_connection.side_effect = (
            locked_with_connection
        )

        self.client = testclient.TestClient(self.test_app)

        self.test_user = models.User(
            email='test@example.com',
            display_name='Test User',
            password_hash='$argon2id$hashed',
            is_active=True,
            is_admin=False,
            is_service_account=False,
            created_at=datetime.datetime.now(datetime.UTC),
        )

    def test_create_user_success_with_password(self) -> None:
        """Test successful user creation with password."""
        self.mock_db.match.return_value = []
        self.mock_db.create.return_value = mock.AsyncMock()
        self.mock_db.execute.return_value = [
            {
                'org_name': 'Default',
                'org_slug': 'default',
                'role': 'developer',
            },
        ]

        with mock.patch(
            'imbi.api.auth.password.hash_password',
        ) as mock_hash:
            mock_hash.return_value = '$argon2id$hashed'

            with mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ):
                response = self.client.post(
                    '/users/',
                    json={
                        'email': 'new@example.com',
                        'display_name': 'New User',
                        'password': 'SecurePass123!@#',
                        'is_active': True,
                        'is_admin': False,
                        'is_service_account': False,
                        'organization_slug': 'default',
                        'role_slug': 'developer',
                    },
                )

            self.assertEqual(response.status_code, 201)
            data = response.json()
            self.assertEqual(data['email'], 'new@example.com')
            self.assertNotIn('password_hash', data)
            self.assertEqual(len(data['organizations']), 1)
            self.assertEqual(
                data['organizations'][0]['organization_slug'],
                'default',
            )
            mock_hash.assert_called_once_with('SecurePass123!@#')

    def test_create_user_oauth_only(self) -> None:
        """Test creating user without password (OAuth-only)."""
        self.mock_db.match.return_value = []
        self.mock_db.create.return_value = mock.AsyncMock()
        self.mock_db.execute.return_value = [
            {
                'org_name': 'Default',
                'org_slug': 'default',
                'role': 'developer',
            },
        ]

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.post(
                '/users/',
                json={
                    'email': 'oauth@example.com',
                    'display_name': 'OAuth User',
                    'password': None,
                    'organization_slug': 'default',
                    'role_slug': 'developer',
                },
            )

        self.assertEqual(response.status_code, 201)

    def test_create_user_duplicate_username(self) -> None:
        """Test creating user with duplicate username."""
        self.mock_db.match.return_value = [self.test_user]

        response = self.client.post(
            '/users/',
            json={
                'email': 'dup@example.com',
                'display_name': 'Duplicate User',
                'organization_slug': 'default',
                'role_slug': 'developer',
            },
        )

        self.assertEqual(response.status_code, 409)
        self.assertIn('already exists', response.json()['detail'])

    def test_create_user_missing_org_slug(self) -> None:
        """Test creating user without organization_slug."""
        response = self.client.post(
            '/users/',
            json={
                'email': 'new@example.com',
                'display_name': 'New User',
                'role_slug': 'developer',
            },
        )

        self.assertEqual(response.status_code, 422)

    def test_create_user_missing_role_slug(self) -> None:
        """Test creating user without role_slug returns 422."""
        response = self.client.post(
            '/users/',
            json={
                'email': 'new@example.com',
                'display_name': 'New User',
                'organization_slug': 'default',
            },
        )

        self.assertEqual(response.status_code, 422)

    def test_create_user_invalid_org_rollback(self) -> None:
        """Test user is deleted when org/role not found."""
        self.mock_db.match.return_value = []
        self.mock_db.create.return_value = mock.AsyncMock()
        self.mock_db.execute.return_value = []
        self.mock_db.delete.return_value = None

        response = self.client.post(
            '/users/',
            json={
                'email': 'new@example.com',
                'display_name': 'New User',
                'organization_slug': 'nonexistent',
                'role_slug': 'developer',
            },
        )

        self.assertEqual(response.status_code, 404)
        self.assertIn('not found', response.json()['detail'])
        # Verify: match (existence), create, execute (membership),
        # delete (rollback)
        self.mock_db.match.assert_called_once()
        self.mock_db.create.assert_called_once()
        self.mock_db.execute.assert_called_once()
        self.mock_db.delete.assert_called_once()

    def test_list_users(self) -> None:
        """Test listing all users."""
        mock_users = [
            models.User(
                email=f'user{i}@example.com',
                display_name=f'User {i}',
                is_active=True,
                is_admin=False,
                is_service_account=False,
                created_at=datetime.datetime.now(datetime.UTC),
            )
            for i in range(3)
        ]
        self.mock_db.match.return_value = mock_users

        response = self.client.get('/users/')

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(len(data), 3)
        self.assertNotIn('password_hash', data[0])

    def test_list_users_filters_on_membership_ids(self) -> None:
        """A non-admin sees the users of their orgs, matched on the ids
        of the memberships. A match on slugs could reach an org that
        took a renamed slug (#1306)."""
        from imbi.api.auth import permissions

        self.admin_user.is_admin = False
        self.mock_db.execute.return_value = []
        with mock.patch.object(
            permissions,
            'member_organizations',
            mock.AsyncMock(return_value={'eng': 'org-1'}),
        ):
            response = self.client.get('/users/')
        self.assertEqual(response.status_code, 200)
        query, params = self.mock_db.execute.call_args.args[:2]
        self.assertIn('o.id IN {org_ids}', query)
        self.assertEqual(['org-1'], params['org_ids'])

    def test_list_users_filtered_active(self) -> None:
        """Test listing users filtered by active status."""
        mock_users = [
            models.User(
                email='active@example.com',
                display_name='Active User',
                is_active=True,
                is_admin=False,
                is_service_account=False,
                created_at=datetime.datetime.now(datetime.UTC),
            )
        ]
        self.mock_db.match.return_value = mock_users

        response = self.client.get(
            '/users/?is_active=true',
        )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(len(data), 1)
        self.assertTrue(data[0]['is_active'])

    def test_list_users_filtered_admin(self) -> None:
        """Test listing users filtered by admin status."""
        mock_users = [
            models.User(
                email='admin2@example.com',
                display_name='Admin User 2',
                is_active=True,
                is_admin=True,
                is_service_account=False,
                created_at=datetime.datetime.now(datetime.UTC),
            )
        ]
        self.mock_db.match.return_value = mock_users

        response = self.client.get('/users/?is_admin=true')

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(len(data), 1)
        self.assertTrue(data[0]['is_admin'])

    def test_get_user_success(self) -> None:
        """Test retrieving a single user with memberships."""
        mock_user = models.User(
            email='test@example.com',
            display_name='Test User',
            is_active=True,
            is_admin=False,
            is_service_account=False,
            created_at=datetime.datetime.now(datetime.UTC),
        )
        self.mock_db.match.return_value = [mock_user]
        self.mock_db.execute.return_value = [
            {
                'org_name': 'Default',
                'org_slug': 'default',
                'role': 'developer',
            },
        ]

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.get(
                '/users/test@example.com',
            )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertNotIn('password_hash', data)
        self.assertEqual(len(data['organizations']), 1)
        self.assertEqual(
            data['organizations'][0]['organization_slug'],
            'default',
        )
        self.assertEqual(
            data['organizations'][0]['role'],
            'developer',
        )

    def test_get_current_user_profile_success(self) -> None:
        """GET /users/me returns the caller's profile and permissions."""
        from imbi.api.auth import permissions

        member_user = models.User(
            email='member@example.com',
            display_name='Member User',
            is_active=True,
            is_admin=False,
            is_service_account=False,
            created_at=datetime.datetime.now(datetime.UTC),
        )

        async def mock_get_current_user():
            return permissions.AuthContext(
                user=member_user,
                session_id='test-session',
                auth_method='jwt',
                permissions={'scoring_policy:rescore', 'project:read'},
            )

        self.test_app.dependency_overrides[permissions.get_current_user] = (
            mock_get_current_user
        )
        # Two queries fire in order: org memberships, then team
        # memberships.
        self.mock_db.execute.side_effect = [
            [
                {
                    'org_name': 'Default',
                    'org_slug': 'default',
                    'role': 'developer',
                },
                {
                    'org_name': 'Other',
                    'org_slug': 'other',
                    'role': 'readonly',
                },
            ],
            [
                {
                    'team_name': 'Platform',
                    'team_slug': 'platform',
                    'org_slug': 'default',
                },
            ],
        ]

        org_permissions = {
            'default': {'project:read', 'scoring_policy:rescore'},
            'other': {'project:read'},
        }

        async def mock_org_permissions(db, auth, org_slug):
            return org_permissions[org_slug]

        with (
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
            mock.patch(
                'imbi.api.auth.organizations.org_permissions',
                mock_org_permissions,
            ),
        ):
            response = self.client.get('/users/me')

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['email'], 'member@example.com')
        self.assertFalse(data['is_admin'])
        # Permissions are carried through and returned sorted.
        self.assertEqual(
            data['permissions'],
            ['project:read', 'scoring_policy:rescore'],
        )
        # Each membership carries the permissions of the caller's role
        # in that organization.
        self.assertEqual(
            [
                (o['organization_slug'], o['permissions'])
                for o in data['organizations']
            ],
            [
                ('default', ['project:read', 'scoring_policy:rescore']),
                ('other', ['project:read']),
            ],
        )
        self.assertEqual(
            data['teams'],
            [
                {
                    'team_name': 'Platform',
                    'team_slug': 'platform',
                    'organization_slug': 'default',
                },
            ],
        )

    def test_get_current_user_profile_rejects_service_account(self) -> None:
        """GET /users/me requires a human user, not a service account."""
        from imbi.api.auth import permissions

        service_account = models.ServiceAccount(
            slug='ci-bot',
            display_name='CI Bot',
            is_active=True,
        )

        async def mock_get_current_user():
            return permissions.AuthContext(
                service_account=service_account,
                session_id='test-session',
                auth_method='client_credentials',
                permissions={'project:read'},
            )

        self.test_app.dependency_overrides[permissions.get_current_user] = (
            mock_get_current_user
        )

        response = self.client.get('/users/me')

        self.assertEqual(response.status_code, 403)

    def test_patch_current_user_display_name(self) -> None:
        """PATCH /users/me sets the caller's own display name."""
        response = self.client.patch(
            '/users/me',
            json=[
                {'op': 'replace', 'path': '/display_name', 'value': ' Ann '}
            ],
        )

        self.assertEqual(response.status_code, 204)
        self.mock_db.execute.assert_awaited_once()
        self.assertEqual(
            self.mock_db.execute.await_args.args[1],
            {'email': 'admin@example.com', 'name': 'Ann'},
        )

    def test_patch_current_user_rejects_other_paths(self) -> None:
        """PATCH /users/me cannot change any field but display_name."""
        for op in (
            {'op': 'add', 'path': '/is_admin', 'value': True},
            {'op': 'replace', 'path': '/display_name', 'value': '  '},
            {'op': 'remove', 'path': '/display_name'},
        ):
            response = self.client.patch('/users/me', json=[op])
            self.assertEqual(response.status_code, 400, op)
        # Each operation is checked, not only the result.
        for ops in (
            [
                {'op': 'add', 'path': '/is_admin', 'value': True},
                {'op': 'remove', 'path': '/is_admin'},
                {'op': 'replace', 'path': '/display_name', 'value': 'Ann'},
            ],
            [
                {'op': 'add', 'path': '/is_admin', 'value': 'Ann'},
                {'op': 'move', 'from': '/is_admin', 'path': '/display_name'},
            ],
        ):
            response = self.client.patch('/users/me', json=ops)
            self.assertEqual(response.status_code, 400, ops)
        self.mock_db.execute.assert_not_awaited()

    def test_get_user_not_found(self) -> None:
        """Test retrieving non-existent user."""
        self.mock_db.match.return_value = []

        response = self.client.get(
            '/users/nonexistent@example.com',
        )

        self.assertEqual(response.status_code, 404)
        self.assertIn('not found', response.json()['detail'])

    def test_get_user_by_identity_success(self) -> None:
        """Test resolving a user from an integration subject."""
        mock_user = models.User(
            id='user-nano-id',
            email='gh@example.com',
            display_name='GH User',
            is_active=True,
            is_admin=False,
            is_service_account=False,
            created_at=datetime.datetime.now(datetime.UTC),
        )
        self.mock_db.match.return_value = [mock_user]
        # find_user_by_integration_slug + _load_user_memberships call execute
        self.mock_db.execute.side_effect = [
            [{'user_ids': ['user-nano-id']}],
            [{'org_name': 'Default', 'org_slug': 'default', 'role': 'dev'}],
        ]

        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.get(
                '/users/by-identity',
                params={
                    'integration_slug': 'github',
                    'subject': '12345',
                    'org_id': 'org-1',
                },
            )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['email'], 'gh@example.com')
        self.assertEqual(len(data['organizations']), 1)

    def test_get_user_by_identity_not_found(self) -> None:
        """Test 404 when no active IdentityConnection matches."""
        self.mock_db.execute.return_value = []

        response = self.client.get(
            '/users/by-identity',
            params={
                'integration_slug': 'github',
                'subject': '99999',
                'org_id': 'org-1',
            },
        )

        self.assertEqual(response.status_code, 404)

    def test_get_user_by_identity_user_node_missing(self) -> None:
        """find_user_by_integration_slug hits but the User node was deleted."""
        self.mock_db.execute.return_value = [{'user_ids': ['orphan-id']}]
        self.mock_db.match.return_value = []

        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.get(
                '/users/by-identity',
                params={
                    'integration_slug': 'github',
                    'subject': '12345',
                    'org_id': 'org-1',
                },
            )

        self.assertEqual(response.status_code, 404)

    def test_get_user_by_identity_requires_query_params(self) -> None:
        """Both integration_slug and subject are required."""
        response = self.client.get(
            '/users/by-identity',
            params={'integration_slug': 'github'},
        )
        self.assertEqual(response.status_code, 422)

    def test_delete_user_success(self) -> None:
        """Test deleting a user."""
        self.mock_db.execute.return_value = [{'n': 'true'}]

        response = self.client.delete(
            '/users/test@example.com',
        )

        self.assertEqual(response.status_code, 204)

    def test_delete_user_cannot_delete_self(self) -> None:
        """Test user cannot delete their own account."""
        self.auth_context.user.email = 'test@example.com'

        response = self.client.delete(
            '/users/test@example.com',
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('delete', response.json()['detail'])

        self.auth_context.user.email = 'admin@example.com'

    def test_delete_user_not_found(self) -> None:
        """Test deleting non-existent user."""
        self.mock_db.execute.return_value = []

        response = self.client.delete(
            '/users/nonexistent@example.com',
        )

        self.assertEqual(response.status_code, 404)

    def test_change_password_self_success(self) -> None:
        """Test user changing their own password."""
        self.auth_context.user.email = 'test@example.com'
        self.auth_context.user.is_admin = False

        mock_user = models.User(
            email='test@example.com',
            display_name='Test',
            password_hash='$argon2id$hashed',
            is_active=True,
            is_admin=False,
            is_service_account=False,
            created_at=datetime.datetime.now(datetime.UTC),
        )
        self.mock_db.match.return_value = [mock_user]
        self.mock_db.merge.return_value = None

        with (
            mock.patch(
                'imbi.api.auth.password.verify_password',
                return_value=True,
            ),
            mock.patch(
                'imbi.api.auth.password.hash_password',
            ) as mock_hash,
        ):
            mock_hash.return_value = '$argon2id$newhash'

            response = self.client.post(
                '/users/test@example.com/password',
                json={
                    'current_password': 'OldPass123!@#',
                    'new_password': 'NewSecure123!@#',
                },
            )

            self.assertEqual(response.status_code, 204)
            mock_hash.assert_called_once_with('NewSecure123!@#')
            self.mock_db.merge.assert_not_called()
            query, params = self.mock_db.execute.await_args.args
            self.assertIn('WHERE u.password_hash = {old}', query)
            self.assertEqual(
                params,
                {
                    'email': 'test@example.com',
                    'old': '$argon2id$hashed',
                    'hash': '$argon2id$newhash',
                },
            )

            # A reset after the check leaves no row to match: 409.
            self.mock_db.execute.return_value = []
            response = self.client.post(
                '/users/test@example.com/password',
                json={
                    'current_password': 'OldPass123!@#',
                    'new_password': 'NewSecure123!@#',
                },
            )
            self.assertEqual(response.status_code, 409)

        self.auth_context.user.email = 'admin@example.com'
        self.auth_context.user.is_admin = True

    def test_change_password_admin_force_change(
        self,
    ) -> None:
        """Test admin changing another user's password."""
        mock_user = models.User(
            email='other@example.com',
            display_name='Other',
            password_hash='$argon2id$hashed',
            is_active=True,
            is_admin=False,
            is_service_account=False,
            created_at=datetime.datetime.now(datetime.UTC),
        )
        self.mock_db.match.return_value = [mock_user]
        self.mock_db.merge.return_value = None

        with mock.patch(
            'imbi.api.auth.password.hash_password',
        ) as mock_hash:
            mock_hash.return_value = '$argon2id$newhash'

            response = self.client.post(
                '/users/otheruser/password',
                json={
                    'new_password': 'AdminForced123!@#',
                },
            )

            self.assertEqual(response.status_code, 204)
            mock_hash.assert_called_once_with('AdminForced123!@#')

    def test_change_password_wrong_current(self) -> None:
        """Test password change with incorrect current."""
        self.auth_context.user.email = 'test@example.com'
        self.auth_context.user.is_admin = False

        mock_user = models.User(
            email='test@example.com',
            display_name='Test',
            password_hash='$argon2id$hashed',
            is_active=True,
            is_admin=False,
            is_service_account=False,
            created_at=datetime.datetime.now(datetime.UTC),
        )
        self.mock_db.match.return_value = [mock_user]

        with mock.patch(
            'imbi.api.auth.password.verify_password',
            return_value=False,
        ):
            response = self.client.post(
                '/users/test@example.com/password',
                json={
                    'current_password': 'WrongPass123!@#',
                    'new_password': 'NewSecure123!@#',
                },
            )

            self.assertEqual(response.status_code, 401)
            self.assertIn(
                'incorrect',
                response.json()['detail'].lower(),
            )

        self.auth_context.user.email = 'admin@example.com'
        self.auth_context.user.is_admin = True

    def test_change_password_user_not_found(self) -> None:
        """Test password change when user does not exist."""
        self.mock_db.match.return_value = []

        response = self.client.post(
            '/users/nobody@example.com/password',
            json={'new_password': 'NewSecure123!@#'},
        )

        self.assertEqual(response.status_code, 404)
        self.assertIn('not found', response.json()['detail'])

    def test_change_password_no_current_password_provided(self) -> None:
        """Changing own password without current_password returns 400."""
        self.auth_context.user.email = 'test@example.com'
        self.auth_context.user.is_admin = False

        mock_user = models.User(
            email='test@example.com',
            display_name='Test',
            password_hash='$argon2id$hashed',
            is_active=True,
            is_admin=False,
            is_service_account=False,
            created_at=datetime.datetime.now(datetime.UTC),
        )
        self.mock_db.match.return_value = [mock_user]

        response = self.client.post(
            '/users/test@example.com/password',
            json={'new_password': 'NewSecure123!@#'},
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('required', response.json()['detail'])

        self.auth_context.user.email = 'admin@example.com'
        self.auth_context.user.is_admin = True

    def test_change_password_not_self_or_admin(self) -> None:
        """Test non-admin cannot change another password."""
        self.auth_context.user.is_admin = False
        self.auth_context.permissions = set()

        response = self.client.post(
            '/users/otheruser/password',
            json={'new_password': 'NewSecure123!@#'},
        )

        self.assertEqual(response.status_code, 403)

        self.auth_context.user.is_admin = True
        self.auth_context.permissions = {
            'user:create',
            'user:read',
            'user:update',
            'user:delete',
        }

    def test_create_user_non_admin_cannot_create_admin(self) -> None:
        """Non-admin users cannot create admin accounts."""
        self.auth_context.user.is_admin = False

        response = self.client.post(
            '/users/',
            json={
                'email': 'new@example.com',
                'display_name': 'New Admin',
                'is_admin': True,
                'organization_slug': 'default',
                'role_slug': 'developer',
            },
        )

        self.assertEqual(response.status_code, 403)
        self.assertIn('admins', response.json()['detail'])
        self.auth_context.user.is_admin = True

    def test_create_user_unique_violation(self) -> None:
        """Test creating user that hits UniqueViolation at DB level."""
        import psycopg.errors

        self.mock_db.match.return_value = []
        self.mock_db.create.side_effect = psycopg.errors.UniqueViolation()

        response = self.client.post(
            '/users/',
            json={
                'email': 'dup@example.com',
                'display_name': 'Dup User',
                'organization_slug': 'default',
                'role_slug': 'developer',
            },
        )

        self.assertEqual(response.status_code, 409)
        self.assertIn('already exists', response.json()['detail'])

    def test_patch_user_display_name(self) -> None:
        """Test patching only the user's display name."""
        existing_user = models.User(
            email='dev@example.com',
            display_name='Old Name',
            is_active=True,
            is_admin=False,
            is_service_account=False,
            created_at=datetime.datetime(2024, 1, 1, tzinfo=datetime.UTC),
        )
        stored_user = existing_user.model_copy(
            update={'display_name': 'New Name'}
        )
        # The first match is the read; the second is the re-read after
        # the write, which the response is built from.
        self.mock_db.match.side_effect = [[existing_user], [stored_user]]
        self.mock_db.merge.return_value = None

        response = self.client.patch(
            '/users/dev%40example.com',
            json=[
                {
                    'op': 'replace',
                    'path': '/display_name',
                    'value': 'New Name',
                }
            ],
        )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['display_name'], 'New Name')

    def test_patch_user_not_found(self) -> None:
        """Test patching non-existent user returns 404."""
        self.mock_db.match.return_value = []

        response = self.client.patch(
            '/users/nobody%40example.com',
            json=[
                {
                    'op': 'replace',
                    'path': '/display_name',
                    'value': 'X',
                }
            ],
        )

        self.assertEqual(response.status_code, 404)

    def test_patch_user_non_admin_cannot_grant_admin(
        self,
    ) -> None:
        """Test that non-admin cannot patch is_admin to True."""
        self.auth_context.user.is_admin = False

        existing_user = models.User(
            email='dev@example.com',
            display_name='Dev',
            is_active=True,
            is_admin=False,
            is_service_account=False,
            created_at=datetime.datetime(2024, 1, 1, tzinfo=datetime.UTC),
        )
        self.mock_db.match.return_value = [existing_user]

        response = self.client.patch(
            '/users/dev%40example.com',
            json=[
                {
                    'op': 'replace',
                    'path': '/is_admin',
                    'value': True,
                }
            ],
        )

        self.assertEqual(response.status_code, 403)

        self.auth_context.user.is_admin = True

    def test_patch_user_non_admin_cannot_modify_admin(self) -> None:
        """Non-admins cannot patch admin users."""
        self.auth_context.user.is_admin = False

        admin_user = models.User(
            email='admin@example.com',
            display_name='Admin',
            is_active=True,
            is_admin=True,
            is_service_account=False,
            created_at=datetime.datetime(2024, 1, 1, tzinfo=datetime.UTC),
        )
        self.mock_db.match.return_value = [admin_user]

        response = self.client.patch(
            '/users/admin%40example.com',
            json=[
                {
                    'op': 'replace',
                    'path': '/display_name',
                    'value': 'Renamed',
                },
            ],
        )

        self.assertEqual(response.status_code, 403)

        self.auth_context.user.is_admin = True

    def test_patch_user_cannot_deactivate_self(self) -> None:
        """Users cannot deactivate themselves via PATCH."""
        self.auth_context.user.email = 'test@example.com'

        existing_user = models.User(
            email='test@example.com',
            display_name='Test',
            is_active=True,
            is_admin=False,
            is_service_account=False,
            created_at=datetime.datetime.now(datetime.UTC),
        )
        self.mock_db.match.return_value = [existing_user]

        response = self.client.patch(
            '/users/test%40example.com',
            json=[
                {
                    'op': 'replace',
                    'path': '/is_active',
                    'value': False,
                },
            ],
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('deactivate', response.json()['detail'])

        self.auth_context.user.email = 'admin@example.com'

    def test_patch_user_service_account_cannot_be_admin(self) -> None:
        """Setting is_service_account + is_admin on a user returns 400."""
        existing_user = models.User(
            email='u@example.com',
            display_name='U',
            is_active=True,
            is_admin=True,
            is_service_account=False,
            created_at=datetime.datetime.now(datetime.UTC),
        )
        self.mock_db.match.return_value = [existing_user]

        response = self.client.patch(
            '/users/u%40example.com',
            json=[
                {
                    'op': 'replace',
                    'path': '/is_service_account',
                    'value': True,
                },
            ],
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('admins', response.json()['detail'])

    def test_patch_user_organizations_reconciled(self) -> None:
        """Patching organizations field reconciles memberships."""
        existing_user = models.User(
            email='dev@example.com',
            display_name='Dev',
            is_active=True,
            is_admin=False,
            is_service_account=False,
            created_at=datetime.datetime(2024, 1, 1, tzinfo=datetime.UTC),
        )
        self.mock_db.match.return_value = [existing_user]
        self.mock_db.merge.return_value = None

        # execute calls: load existing orgs (empty), org validation,
        # role validation, CREATE edge, load final orgs (empty)
        self.mock_db.execute.side_effect = [
            [],  # _load_user_memberships (existing)
            [{'found': ['org1']}],  # org validation in _reconcile
            [{'found': ['dev']}],  # role validation in _reconcile
            [],  # CREATE edge
            [],  # _load_user_memberships (final)
        ]

        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.patch(
                '/users/dev%40example.com',
                json=[
                    {
                        'op': 'add',
                        'path': '/organizations/0',
                        'value': {
                            'organization_slug': 'org1',
                            'role': 'dev',
                        },
                    }
                ],
            )

        self.assertEqual(response.status_code, 200)

    def test_patch_user_invalid_organizations_returns_400(self) -> None:
        """Patching organizations with a non-list value returns 400."""
        existing_user = models.User(
            email='dev@example.com',
            display_name='Dev',
            is_active=True,
            is_admin=False,
            is_service_account=False,
            created_at=datetime.datetime(2024, 1, 1, tzinfo=datetime.UTC),
        )
        self.mock_db.match.return_value = [existing_user]
        self.mock_db.execute.return_value = []

        response = self.client.patch(
            '/users/dev%40example.com',
            json=[
                {
                    'op': 'replace',
                    'path': '/organizations',
                    'value': 'not-a-list',
                }
            ],
        )

        self.assertEqual(response.status_code, 400)

    def test_patch_user_service_account_clears_password(self) -> None:
        """Becoming a service account clears the password hash."""
        existing_user = models.User(
            email='svc@example.com',
            display_name='Svc',
            password_hash='$argon2id$hashed',
            is_active=True,
            is_admin=False,
            is_service_account=False,
            created_at=datetime.datetime.now(datetime.UTC),
        )
        self.mock_db.match.return_value = [existing_user]
        self.mock_db.merge.return_value = None

        response = self.client.patch(
            '/users/svc%40example.com',
            json=[
                {
                    'op': 'replace',
                    'path': '/is_service_account',
                    'value': True,
                },
            ],
        )

        self.assertEqual(response.status_code, 200)
        self.mock_db.merge.assert_not_called()
        query, params = self.mock_db.execute.await_args_list[1].args
        self.assertIn('u.password_hash = null', query)
        # An admin grant made after the read must not stay.
        self.assertIn('u.is_admin = false', query)
        self.assertEqual(
            params, {'email': 'svc@example.com', 'is_service_account': True}
        )

    def test_patch_user_admin_grant_refused_on_new_service_account(
        self,
    ) -> None:
        """An admin grant does not go on a user that became a service
        account after the read."""
        existing_user = models.User(
            email='u@example.com',
            display_name='U',
            password_hash='$argon2id$hashed',
            is_active=True,
            is_admin=False,
            is_service_account=False,
            created_at=datetime.datetime.now(datetime.UTC),
        )
        self.mock_db.match.return_value = [existing_user]
        # Membership read, then the guarded SET that matches no row.
        self.mock_db.execute.side_effect = [[], []]

        response = self.client.patch(
            '/users/u%40example.com',
            json=[{'op': 'replace', 'path': '/is_admin', 'value': True}],
        )

        self.assertEqual(response.status_code, 409)
        query, _params = self.mock_db.execute.await_args_list[1].args
        self.assertIn('WHERE NOT coalesce(u.is_service_account, false)', query)

    def test_reset_mfa_success(self) -> None:
        """Admin reset deletes the user's TOTP secret."""
        self.mock_db.match.return_value = [self.test_user]
        self.mock_db.execute.return_value = []

        response = self.client.delete('/users/test%40example.com/mfa')

        self.assertEqual(response.status_code, 204)
        query, params = self.mock_db.execute.call_args.args
        self.assertIn('TOTPSecret', query)
        self.assertIn('DETACH DELETE', query)
        self.assertEqual(params, {'email': 'test@example.com'})

    def test_reset_mfa_user_not_found(self) -> None:
        """Admin reset of an unknown user returns 404."""
        self.mock_db.match.return_value = []

        response = self.client.delete('/users/missing@example.com/mfa')

        self.assertEqual(response.status_code, 404)
        self.mock_db.execute.assert_not_called()

    def test_reset_mfa_requires_user_update(self) -> None:
        """Without user:update, the reset is forbidden."""
        self.auth_context.user.is_admin = False
        self.auth_context.permissions = {'user:read'}

        response = self.client.delete('/users/test@example.com/mfa')

        self.assertEqual(response.status_code, 403)
        self.mock_db.execute.assert_not_called()

    def test_reset_mfa_refuses_own_account(self) -> None:
        """The caller turns off their own MFA through /mfa/disable."""
        response = self.client.delete('/users/admin%40example.com/mfa')

        self.assertEqual(response.status_code, 400)
        self.mock_db.execute.assert_not_called()

    def test_reset_mfa_non_admin_cannot_reset_admin(self) -> None:
        """user:update alone cannot remove a platform admin's MFA."""
        self.auth_context.user.is_admin = False
        self.auth_context.permissions = {'user:update'}
        self.test_user.is_admin = True
        self.mock_db.match.return_value = [self.test_user]

        response = self.client.delete('/users/test%40example.com/mfa')

        self.assertEqual(response.status_code, 403)
        self.mock_db.execute.assert_not_called()

    def test_change_password_non_admin_cannot_set_admin_password(
        self,
    ) -> None:
        """user:update alone cannot set a platform admin's password."""
        self.auth_context.user.is_admin = False
        self.auth_context.permissions = {'user:update'}
        self.test_user.is_admin = True
        self.mock_db.match.return_value = [self.test_user]

        response = self.client.post(
            '/users/test%40example.com/password',
            json={'new_password': 'NewP@ssw0rd!Long'},
        )

        self.assertEqual(response.status_code, 403)
        self.mock_db.merge.assert_not_called()


class OrgMembershipEndpointsTestCase(support.SharedAppTestCase):
    """Test org membership endpoints on users."""

    def setUp(self) -> None:
        """Set up test app with admin authentication context."""
        from imbi.api.auth import permissions

        self.admin_user = models.User(
            email='admin@example.com',
            display_name='Admin User',
            is_active=True,
            is_admin=True,
            is_service_account=False,
            created_at=datetime.datetime.now(datetime.UTC),
        )

        self.auth_context = permissions.AuthContext(
            user=self.admin_user,
            session_id='test-session',
            auth_method='jwt',
            permissions={'user:update'},
        )

        async def mock_get_current_user():
            return self.auth_context

        self.test_app.dependency_overrides[permissions.get_current_user] = (
            mock_get_current_user
        )

        self.mock_db = mock.AsyncMock(spec=graph.Graph)
        self.test_app.dependency_overrides[graph._inject_graph] = lambda: (
            self.mock_db
        )

        self.client = testclient.TestClient(self.test_app)

    def test_add_to_organization_success(self) -> None:
        """Test adding a user to an organization."""
        self.mock_db.execute.return_value = [
            {'u': {}, 'o': {}, 'r': {}},
        ]

        response = self.client.post(
            '/users/test@example.com/organizations',
            json={
                'organization_slug': 'default',
                'role_slug': 'developer',
            },
        )

        self.assertEqual(response.status_code, 204)

    def test_add_to_organization_missing_fields(
        self,
    ) -> None:
        """Test adding to org with missing required fields."""
        response = self.client.post(
            '/users/test@example.com/organizations',
            json={'organization_slug': 'default'},
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('required', response.json()['detail'])

    def test_add_to_organization_not_found(self) -> None:
        """Test adding to non-existent org/user/role."""
        self.mock_db.execute.return_value = []

        response = self.client.post(
            '/users/test@example.com/organizations',
            json={
                'organization_slug': 'nonexistent',
                'role_slug': 'developer',
            },
        )

        self.assertEqual(response.status_code, 404)

    def test_remove_from_organization_success(self) -> None:
        """Test removing a user from an organization."""
        self.mock_db.execute.return_value = [{'m': 'true'}]

        response = self.client.delete(
            '/users/test@example.com/organizations/default'
        )

        self.assertEqual(response.status_code, 204)

    def test_remove_from_organization_not_member(
        self,
    ) -> None:
        """Test removing user from org they're not in."""
        self.mock_db.execute.return_value = []

        response = self.client.delete(
            '/users/test@example.com/organizations/other-org'
        )

        self.assertEqual(response.status_code, 404)
        self.assertIn(
            'not a member',
            response.json()['detail'],
        )

    def test_update_organization_role_success(self) -> None:
        """PATCH updates the membership role."""
        self.mock_db.execute.side_effect = [
            [{'slug': 'admin'}],
            [{'role': 'admin'}],
        ]

        response = self.client.patch(
            '/users/test@example.com/organizations/default',
            json=[
                {
                    'op': 'replace',
                    'path': '/role_slug',
                    'value': 'admin',
                },
            ],
        )

        self.assertEqual(response.status_code, 204)
        self.assertEqual(self.mock_db.execute.call_count, 2)

    def test_update_organization_role_missing_role(self) -> None:
        """PATCH returns 404 when the target role does not exist."""
        self.mock_db.execute.side_effect = [[]]

        response = self.client.patch(
            '/users/test@example.com/organizations/default',
            json=[
                {
                    'op': 'replace',
                    'path': '/role_slug',
                    'value': 'ghost',
                },
            ],
        )

        self.assertEqual(response.status_code, 404)
        self.assertIn('Role', response.json()['detail'])

    def test_update_organization_role_missing_membership(
        self,
    ) -> None:
        """PATCH returns 404 when the user is not a member."""
        self.mock_db.execute.side_effect = [
            [{'slug': 'admin'}],
            [],
        ]

        response = self.client.patch(
            '/users/test@example.com/organizations/other-org',
            json=[
                {
                    'op': 'replace',
                    'path': '/role_slug',
                    'value': 'admin',
                },
            ],
        )

        self.assertEqual(response.status_code, 404)
        self.assertIn('not a member', response.json()['detail'])

    def test_update_organization_role_malformed_patch(self) -> None:
        """PATCH with wrong path returns 400 without touching graph."""
        response = self.client.patch(
            '/users/test@example.com/organizations/default',
            json=[
                {
                    'op': 'replace',
                    'path': '/display_name',
                    'value': 'nope',
                },
            ],
        )

        self.assertEqual(response.status_code, 400)
        self.mock_db.execute.assert_not_awaited()


class NormalizeMembershipInputTestCase(unittest.TestCase):
    """Unit tests for _normalize_membership_input."""

    def test_not_a_list_raises(self) -> None:
        import fastapi

        from imbi.api.endpoints.users import _normalize_membership_input

        with self.assertRaises(fastapi.HTTPException) as ctx:
            _normalize_membership_input('not-a-list')
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn('array', ctx.exception.detail)

    def test_entry_not_dict_raises(self) -> None:
        import fastapi

        from imbi.api.endpoints.users import _normalize_membership_input

        with self.assertRaises(fastapi.HTTPException) as ctx:
            _normalize_membership_input(['not-a-dict'])
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn('objects', ctx.exception.detail)

    def test_missing_org_slug_raises(self) -> None:
        import fastapi

        from imbi.api.endpoints.users import _normalize_membership_input

        with self.assertRaises(fastapi.HTTPException) as ctx:
            _normalize_membership_input([{'role': 'developer'}])
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn('organization_slug', ctx.exception.detail)

    def test_empty_org_slug_raises(self) -> None:
        import fastapi

        from imbi.api.endpoints.users import _normalize_membership_input

        with self.assertRaises(fastapi.HTTPException) as ctx:
            _normalize_membership_input(
                [{'organization_slug': '', 'role': 'developer'}]
            )
        self.assertEqual(ctx.exception.status_code, 400)

    def test_missing_role_raises(self) -> None:
        import fastapi

        from imbi.api.endpoints.users import _normalize_membership_input

        with self.assertRaises(fastapi.HTTPException) as ctx:
            _normalize_membership_input([{'organization_slug': 'org1'}])
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn('role', ctx.exception.detail)

    def test_empty_role_raises(self) -> None:
        import fastapi

        from imbi.api.endpoints.users import _normalize_membership_input

        with self.assertRaises(fastapi.HTTPException) as ctx:
            _normalize_membership_input(
                [{'organization_slug': 'org1', 'role': ''}]
            )
        self.assertEqual(ctx.exception.status_code, 400)

    def test_duplicate_slug_raises(self) -> None:
        import fastapi

        from imbi.api.endpoints.users import _normalize_membership_input

        with self.assertRaises(fastapi.HTTPException) as ctx:
            _normalize_membership_input(
                [
                    {'organization_slug': 'org1', 'role': 'developer'},
                    {'organization_slug': 'org1', 'role': 'admin'},
                ]
            )
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn('Duplicate', ctx.exception.detail)

    def test_valid_input_returns_normalized(self) -> None:
        from imbi.api.endpoints.users import _normalize_membership_input

        result = _normalize_membership_input(
            [{'organization_slug': 'org1', 'role': 'developer'}]
        )
        self.assertEqual(
            result, [{'organization_slug': 'org1', 'role': 'developer'}]
        )

    def test_empty_list_returns_empty(self) -> None:
        from imbi.api.endpoints.users import _normalize_membership_input

        result = _normalize_membership_input([])
        self.assertEqual(result, [])


class ReconcileMembershipsTestCase(unittest.IsolatedAsyncioTestCase):
    """Unit tests for _reconcile_user_memberships."""

    async def test_adds_new_membership(self) -> None:
        from unittest import mock

        from imbi.api.endpoints.users import _reconcile_user_memberships
        from imbi.common import graph

        db = mock.AsyncMock(spec=graph.Graph)
        # Org validation returns both found
        # Role validation returns found
        db.execute = mock.AsyncMock(
            side_effect=[
                [{'found': ['org1']}],  # org validation
                [{'found': ['dev']}],  # role validation
                [],  # CREATE membership
            ]
        )
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            await _reconcile_user_memberships(
                db,
                'u@example.com',
                [],
                [{'organization_slug': 'org1', 'role': 'dev'}],
            )
        self.assertEqual(db.execute.call_count, 3)

    async def test_removes_old_membership(self) -> None:
        from unittest import mock

        from imbi.api.endpoints.users import _reconcile_user_memberships
        from imbi.common import graph

        db = mock.AsyncMock(spec=graph.Graph)
        db.execute = mock.AsyncMock(return_value=[])
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            await _reconcile_user_memberships(
                db,
                'u@example.com',
                [{'organization_slug': 'org1', 'role': 'dev'}],
                [],
            )
        # No org/role validation needed; only the DELETE query
        self.assertEqual(db.execute.call_count, 1)

    async def test_updates_role_when_changed(self) -> None:
        from unittest import mock

        from imbi.api.endpoints.users import _reconcile_user_memberships
        from imbi.common import graph

        db = mock.AsyncMock(spec=graph.Graph)
        db.execute = mock.AsyncMock(
            side_effect=[
                [{'found': ['org1']}],
                [{'found': ['admin']}],
                [],
            ]
        )
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            await _reconcile_user_memberships(
                db,
                'u@example.com',
                [{'organization_slug': 'org1', 'role': 'dev'}],
                [{'organization_slug': 'org1', 'role': 'admin'}],
            )
        # org validation + role validation + SET update
        self.assertEqual(db.execute.call_count, 3)

    async def test_no_change_when_role_same(self) -> None:
        from unittest import mock

        from imbi.api.endpoints.users import _reconcile_user_memberships
        from imbi.common import graph

        db = mock.AsyncMock(spec=graph.Graph)
        db.execute = mock.AsyncMock(
            side_effect=[
                [{'found': ['org1']}],
                [{'found': ['dev']}],
            ]
        )
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            await _reconcile_user_memberships(
                db,
                'u@example.com',
                [{'organization_slug': 'org1', 'role': 'dev'}],
                [{'organization_slug': 'org1', 'role': 'dev'}],
            )
        # org validation + role validation only (no edge mutation needed)
        self.assertEqual(db.execute.call_count, 2)

    async def test_unknown_org_raises(self) -> None:
        from unittest import mock

        import fastapi

        from imbi.api.endpoints.users import _reconcile_user_memberships
        from imbi.common import graph

        db = mock.AsyncMock(spec=graph.Graph)
        db.execute = mock.AsyncMock(return_value=[{'found': []}])
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            with self.assertRaises(fastapi.HTTPException) as ctx:
                await _reconcile_user_memberships(
                    db,
                    'u@example.com',
                    [],
                    [{'organization_slug': 'ghost', 'role': 'dev'}],
                )
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn('Unknown organization', ctx.exception.detail)

    async def test_unknown_role_raises(self) -> None:
        from unittest import mock

        import fastapi

        from imbi.api.endpoints.users import _reconcile_user_memberships
        from imbi.common import graph

        db = mock.AsyncMock(spec=graph.Graph)
        db.execute = mock.AsyncMock(
            side_effect=[
                [{'found': ['org1']}],
                [{'found': []}],
            ]
        )
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            with self.assertRaises(fastapi.HTTPException) as ctx:
                await _reconcile_user_memberships(
                    db,
                    'u@example.com',
                    [],
                    [{'organization_slug': 'org1', 'role': 'ghost'}],
                )
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn('Unknown role', ctx.exception.detail)

    async def test_empty_desired_no_queries(self) -> None:
        from unittest import mock

        from imbi.api.endpoints.users import _reconcile_user_memberships
        from imbi.common import graph

        db = mock.AsyncMock(spec=graph.Graph)
        db.execute = mock.AsyncMock(return_value=[])
        await _reconcile_user_memberships(db, 'u@example.com', [], [])
        db.execute.assert_not_called()


class ServiceAccountGuardRailsTestCase(support.SharedAppTestCase):
    """Test guardrails for invalid service account operations."""

    def setUp(self) -> None:
        """Set up test app with admin authentication context."""
        from imbi.api.auth import permissions

        self.admin_user = models.User(
            email='admin@example.com',
            display_name='Admin User',
            password_hash='$argon2id$hashed',
            is_active=True,
            is_admin=True,
            is_service_account=False,
            created_at=datetime.datetime.now(datetime.UTC),
        )

        self.auth_context = permissions.AuthContext(
            user=self.admin_user,
            session_id='test-session',
            auth_method='jwt',
            permissions={
                'user:create',
                'user:read',
                'user:update',
                'user:delete',
            },
        )

        async def mock_get_current_user():
            return self.auth_context

        self.test_app.dependency_overrides[permissions.get_current_user] = (
            mock_get_current_user
        )

        self.mock_db = mock.AsyncMock(spec=graph.Graph)
        self.test_app.dependency_overrides[graph._inject_graph] = lambda: (
            self.mock_db
        )

        self.client = testclient.TestClient(self.test_app)

    def test_create_service_account_with_password_blocked(
        self,
    ) -> None:
        """POST /users with is_service_account+password = 400."""
        response = self.client.post(
            '/users/',
            json={
                'email': 'sa@example.com',
                'display_name': 'SA With Password',
                'password': 'SecurePass123!@#',
                'is_active': True,
                'is_admin': False,
                'is_service_account': True,
                'organization_slug': 'default',
                'role_slug': 'developer',
            },
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn(
            'Service accounts cannot have passwords',
            response.json()['detail'],
        )

    def test_create_service_account_as_admin_blocked(
        self,
    ) -> None:
        """POST /users with is_service_account+is_admin = 400."""
        response = self.client.post(
            '/users/',
            json={
                'email': 'sa-admin@example.com',
                'display_name': 'SA Admin',
                'is_active': True,
                'is_admin': True,
                'is_service_account': True,
                'organization_slug': 'default',
                'role_slug': 'developer',
            },
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn(
            'Service accounts cannot be admins',
            response.json()['detail'],
        )

    def test_change_password_for_service_account_blocked(
        self,
    ) -> None:
        """POST /users/{email}/password for SA returns 400."""
        sa_user = models.User(
            email='sa@example.com',
            display_name='SA User',
            is_active=True,
            is_admin=False,
            is_service_account=True,
            created_at=datetime.datetime.now(datetime.UTC),
        )
        self.mock_db.match.return_value = [sa_user]

        response = self.client.post(
            '/users/sa@example.com/password',
            json={
                'new_password': 'NewSecure123!@#',
            },
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn(
            'Service accounts cannot have passwords',
            response.json()['detail'],
        )
