"""Tests for environment CRUD endpoints."""

import datetime
from unittest import mock

import psycopg.errors
from fastapi import testclient

from apps.api.tests import support
from imbi.api import models
from imbi.common import graph


class EnvironmentEndpointsTestCase(support.SharedAppTestCase):
    """Test cases for environment CRUD endpoints."""

    def setUp(self) -> None:
        """Set up test app with admin authentication."""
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
                'environment:create',
                'environment:read',
                'environment:update',
                'environment:delete',
            },
        )

        async def mock_get_current_user():
            return self.auth_context

        support.as_org_member(self.test_app)
        self.test_app.dependency_overrides[permissions.get_current_user] = (
            mock_get_current_user
        )

        self.mock_db = mock.AsyncMock(spec=graph.Graph)
        self.test_app.dependency_overrides[graph._inject_graph] = (
            lambda: self.mock_db
        )

        self.client = testclient.TestClient(self.test_app)

    def test_create_environment_success(self) -> None:
        """Test successful environment creation."""
        self.mock_db.execute.return_value = [
            {
                'e': {
                    'name': 'Production',
                    'slug': 'production',
                    'description': 'Production environment',
                },
                'o': {
                    'name': 'Engineering',
                    'slug': 'engineering',
                },
            }
        ]

        with (
            mock.patch(
                'imbi.common.blueprints.get_model',
            ) as mock_get_model,
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
        ):
            mock_get_model.return_value = models.Environment

            response = self.client.post(
                '/organizations/engineering/environments/',
                json={
                    'name': 'Production',
                    'slug': 'production',
                    'description': 'Production environment',
                },
            )

        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertEqual(data['slug'], 'production')
        self.assertEqual(data['name'], 'Production')
        self.assertIn('relationships', data)
        rels = data['relationships']
        self.assertEqual(
            rels['projects']['count'],
            0,
        )

    def test_create_environment_org_not_found_in_url(self) -> None:
        """Test creating environment with nonexistent org in URL."""
        self.mock_db.execute.return_value = []

        with (
            mock.patch(
                'imbi.common.blueprints.get_model',
            ) as mock_get_model,
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
        ):
            mock_get_model.return_value = models.Environment

            response = self.client.post(
                '/organizations/nonexistent/environments/',
                json={
                    'name': 'Production',
                    'slug': 'production',
                },
            )

        self.assertEqual(response.status_code, 404)
        self.assertIn('not found', response.json()['detail'])

    def test_create_environment_org_not_found(self) -> None:
        """Test creating environment with nonexistent org."""
        self.mock_db.execute.return_value = []

        with (
            mock.patch(
                'imbi.common.blueprints.get_model',
            ) as mock_get_model,
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
        ):
            mock_get_model.return_value = models.Environment

            response = self.client.post(
                '/organizations/nonexistent/environments/',
                json={
                    'name': 'Production',
                    'slug': 'production',
                },
            )

        self.assertEqual(response.status_code, 404)
        self.assertIn('not found', response.json()['detail'])

    def test_create_environment_validation_error(self) -> None:
        """Test creating environment with invalid data."""
        with mock.patch(
            'imbi.common.blueprints.get_model',
        ) as mock_get_model:
            mock_get_model.return_value = models.Environment

            response = self.client.post(
                '/organizations/engineering/environments/',
                json={},
            )

        self.assertEqual(response.status_code, 400)
        self.assertIn(
            'Validation error',
            response.json()['detail'],
        )

    def test_create_environment_slug_conflict(self) -> None:
        """Test creating environment with duplicate slug."""
        self.mock_db.execute.side_effect = psycopg.errors.UniqueViolation()

        with (
            mock.patch(
                'imbi.common.blueprints.get_model',
            ) as mock_get_model,
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
        ):
            mock_get_model.return_value = models.Environment

            response = self.client.post(
                '/organizations/engineering/environments/',
                json={
                    'name': 'Production',
                    'slug': 'production',
                },
            )

        self.assertEqual(response.status_code, 409)
        self.assertIn(
            'already exists',
            response.json()['detail'],
        )

    def test_list_environments(self) -> None:
        """Test listing all environments with relationships."""
        self.mock_db.execute.return_value = [
            {
                'e': {
                    'name': 'Production',
                    'slug': 'production',
                },
                'o': {
                    'name': 'Engineering',
                    'slug': 'engineering',
                },
                'project_count': 20,
            },
            {
                'e': {
                    'name': 'Staging',
                    'slug': 'staging',
                },
                'o': {
                    'name': 'Engineering',
                    'slug': 'engineering',
                },
                'project_count': 15,
            },
        ]

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.get(
                '/organizations/engineering/environments/'
            )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIsInstance(data, list)
        self.assertEqual(len(data), 2)
        self.assertEqual(data[0]['slug'], 'production')
        rels = data[0]['relationships']
        self.assertEqual(
            rels['projects']['count'],
            20,
        )

    def test_get_environment(self) -> None:
        """Test retrieving a single environment."""
        self.mock_db.execute.return_value = [
            {
                'e': {
                    'name': 'Production',
                    'slug': 'production',
                    'description': 'Production environment',
                },
                'o': {
                    'name': 'Engineering',
                    'slug': 'engineering',
                },
                'project_count': 30,
            }
        ]

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.get(
                '/organizations/engineering/environments/production',
            )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['slug'], 'production')
        self.assertEqual(data['name'], 'Production')
        rels = data['relationships']
        self.assertEqual(
            rels['projects']['count'],
            30,
        )

    def test_get_environment_not_found(self) -> None:
        """Test retrieving nonexistent environment."""
        self.mock_db.execute.return_value = []

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.get(
                '/organizations/engineering/environments/nonexistent',
            )

        self.assertEqual(response.status_code, 404)
        self.assertIn('not found', response.json()['detail'])

    def test_patch_environment_name(self) -> None:
        """Test patching only the environment name."""
        from imbi.common import models as common_models

        existing_env = {
            'name': 'Production',
            'slug': 'production',
            'description': None,
            'sort_order': 0,
        }
        self.mock_db.execute.side_effect = [
            [
                {
                    'e': existing_env,
                    'o': {'name': 'Engineering', 'slug': 'engineering'},
                }
            ],
            [
                {
                    'e': {
                        'name': 'Production Env',
                        'slug': 'production',
                        'sort_order': 0,
                    },
                    'o': {'name': 'Engineering', 'slug': 'engineering'},
                    'project_count': 5,
                }
            ],
        ]

        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            with mock.patch(
                'imbi.common.blueprints.get_model',
                return_value=common_models.Environment,
            ):
                response = self.client.patch(
                    '/organizations/engineering/environments/production',
                    json=[
                        {
                            'op': 'replace',
                            'path': '/name',
                            'value': 'Production Env',
                        }
                    ],
                )

        self.assertEqual(response.status_code, 200)

    def test_patch_environment_not_found(self) -> None:
        """Test patching non-existent environment returns 404."""
        from imbi.common import models as common_models

        self.mock_db.execute.return_value = []

        with mock.patch(
            'imbi.common.blueprints.get_model',
            return_value=common_models.Environment,
        ):
            response = self.client.patch(
                '/organizations/engineering/environments/nonexistent',
                json=[{'op': 'replace', 'path': '/name', 'value': 'X'}],
            )

        self.assertEqual(response.status_code, 404)

    def test_patch_can_promote_on_pre_migration_env(self) -> None:
        """Replace can_promote when node lacks the field (pre-migration)."""
        from imbi.common import models as common_models

        existing_env = {
            'name': 'Production',
            'slug': 'production',
            'description': None,
            'sort_order': 0,
        }
        self.mock_db.execute.side_effect = [
            [
                {
                    'e': existing_env,
                    'o': {'name': 'Engineering', 'slug': 'engineering'},
                }
            ],
            [
                {
                    'e': {
                        'name': 'Production',
                        'slug': 'production',
                        'sort_order': 0,
                        'can_deploy': True,
                        'can_promote': True,
                    },
                    'o': {'name': 'Engineering', 'slug': 'engineering'},
                    'project_count': 0,
                }
            ],
        ]

        with (
            mock.patch(
                'imbi.common.graph.parse_agtype', side_effect=lambda x: x
            ),
            mock.patch(
                'imbi.common.blueprints.get_model',
                return_value=common_models.Environment,
            ),
        ):
            response = self.client.patch(
                '/organizations/engineering/environments/production',
                json=[
                    {'op': 'replace', 'path': '/can_promote', 'value': True}
                ],
            )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['can_promote'])

    def test_patch_keeps_can_deploy_on_pre_migration_env(self) -> None:
        """Patch of an unrelated field keeps can_deploy (pre-migration)."""
        from imbi.common import models as common_models

        existing_env = {
            'name': 'Production',
            'slug': 'production',
            'description': None,
            'sort_order': 0,
        }
        self.mock_db.execute.side_effect = [
            [
                {
                    'e': existing_env,
                    'o': {'name': 'Engineering', 'slug': 'engineering'},
                }
            ],
            [
                {
                    'e': {
                        'name': 'Production Env',
                        'slug': 'production',
                        'sort_order': 0,
                        'can_deploy': True,
                        'can_promote': False,
                    },
                    'o': {'name': 'Engineering', 'slug': 'engineering'},
                    'project_count': 0,
                }
            ],
        ]

        with (
            mock.patch(
                'imbi.common.graph.parse_agtype', side_effect=lambda x: x
            ),
            mock.patch(
                'imbi.common.blueprints.get_model',
                return_value=common_models.Environment,
            ),
        ):
            response = self.client.patch(
                '/organizations/engineering/environments/production',
                json=[
                    {
                        'op': 'replace',
                        'path': '/name',
                        'value': 'Production Env',
                    }
                ],
            )

        self.assertEqual(response.status_code, 200)
        update_params = self.mock_db.execute.call_args_list[1].args[1]
        self.assertTrue(update_params['can_deploy'])

    def test_patch_seeds_terminal_false_on_pre_migration_env(self) -> None:
        """Patch of an unrelated field persists terminal=false."""
        from imbi.common import models as common_models

        existing_env = {
            'name': 'Production',
            'slug': 'production',
            'description': None,
            'sort_order': 0,
        }
        self.mock_db.execute.side_effect = [
            [
                {
                    'e': existing_env,
                    'o': {'name': 'Engineering', 'slug': 'engineering'},
                }
            ],
            [
                {
                    'e': {
                        'name': 'Production Env',
                        'slug': 'production',
                        'sort_order': 0,
                        'can_deploy': True,
                        'can_promote': False,
                        'terminal': False,
                    },
                    'o': {'name': 'Engineering', 'slug': 'engineering'},
                    'project_count': 0,
                }
            ],
        ]

        with (
            mock.patch(
                'imbi.common.graph.parse_agtype', side_effect=lambda x: x
            ),
            mock.patch(
                'imbi.common.blueprints.get_model',
                return_value=common_models.Environment,
            ),
        ):
            response = self.client.patch(
                '/organizations/engineering/environments/production',
                json=[
                    {
                        'op': 'replace',
                        'path': '/name',
                        'value': 'Production Env',
                    }
                ],
            )

        self.assertEqual(response.status_code, 200)
        update_params = self.mock_db.execute.call_args_list[1].args[1]
        self.assertFalse(update_params['terminal'])

    def test_patch_terminal_on_pre_migration_env(self) -> None:
        """Replace terminal when the node lacks the field."""
        from imbi.common import models as common_models

        existing_env = {
            'name': 'Infrastructure',
            'slug': 'infrastructure',
            'description': None,
            'sort_order': 0,
        }
        self.mock_db.execute.side_effect = [
            [
                {
                    'e': existing_env,
                    'o': {'name': 'Engineering', 'slug': 'engineering'},
                }
            ],
            [
                {
                    'e': {
                        'name': 'Infrastructure',
                        'slug': 'infrastructure',
                        'sort_order': 0,
                        'can_deploy': True,
                        'can_promote': False,
                        'terminal': True,
                    },
                    'o': {'name': 'Engineering', 'slug': 'engineering'},
                    'project_count': 0,
                }
            ],
        ]

        with (
            mock.patch(
                'imbi.common.graph.parse_agtype', side_effect=lambda x: x
            ),
            mock.patch(
                'imbi.common.blueprints.get_model',
                return_value=common_models.Environment,
            ),
        ):
            response = self.client.patch(
                '/organizations/engineering/environments/infrastructure',
                json=[{'op': 'replace', 'path': '/terminal', 'value': True}],
            )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['terminal'])
        update_params = self.mock_db.execute.call_args_list[1].args[1]
        self.assertTrue(update_params['terminal'])

    def test_patch_seeds_allow_autonomous_false_on_pre_migration_env(
        self,
    ) -> None:
        """An env predating the flag stays closed to autonomous callers.

        Opt-in means the absent value has to persist as ``false``, not
        as "unset and therefore whatever the next reader assumes".
        """
        from imbi.common import models as common_models

        existing_env = {
            'name': 'Production',
            'slug': 'production',
            'description': None,
            'sort_order': 0,
        }
        self.mock_db.execute.side_effect = [
            [
                {
                    'e': existing_env,
                    'o': {'name': 'Engineering', 'slug': 'engineering'},
                }
            ],
            [
                {
                    'e': {
                        'name': 'Production Env',
                        'slug': 'production',
                        'sort_order': 0,
                        'can_deploy': True,
                        'can_promote': False,
                        'terminal': False,
                        'allow_autonomous': False,
                    },
                    'o': {'name': 'Engineering', 'slug': 'engineering'},
                    'project_count': 0,
                }
            ],
        ]

        with (
            mock.patch(
                'imbi.common.graph.parse_agtype', side_effect=lambda x: x
            ),
            mock.patch(
                'imbi.common.blueprints.get_model',
                return_value=common_models.Environment,
            ),
        ):
            response = self.client.patch(
                '/organizations/engineering/environments/production',
                json=[
                    {
                        'op': 'replace',
                        'path': '/name',
                        'value': 'Production Env',
                    }
                ],
            )

        self.assertEqual(response.status_code, 200)
        update_params = self.mock_db.execute.call_args_list[1].args[1]
        self.assertFalse(update_params['allow_autonomous'])

    def test_patch_allow_autonomous_on_pre_migration_env(self) -> None:
        """An operator opts an environment in."""
        from imbi.common import models as common_models

        existing_env = {
            'name': 'Staging',
            'slug': 'staging',
            'description': None,
            'sort_order': 0,
        }
        self.mock_db.execute.side_effect = [
            [
                {
                    'e': existing_env,
                    'o': {'name': 'Engineering', 'slug': 'engineering'},
                }
            ],
            [
                {
                    'e': {
                        'name': 'Staging',
                        'slug': 'staging',
                        'sort_order': 0,
                        'can_deploy': True,
                        'can_promote': False,
                        'terminal': False,
                        'allow_autonomous': True,
                    },
                    'o': {'name': 'Engineering', 'slug': 'engineering'},
                    'project_count': 0,
                }
            ],
        ]

        with (
            mock.patch(
                'imbi.common.graph.parse_agtype', side_effect=lambda x: x
            ),
            mock.patch(
                'imbi.common.blueprints.get_model',
                return_value=common_models.Environment,
            ),
        ):
            response = self.client.patch(
                '/organizations/engineering/environments/staging',
                json=[
                    {
                        'op': 'replace',
                        'path': '/allow_autonomous',
                        'value': True,
                    }
                ],
            )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['allow_autonomous'])
        update_params = self.mock_db.execute.call_args_list[1].args[1]
        self.assertTrue(update_params['allow_autonomous'])

    def test_patch_environment_slug_conflict(self) -> None:
        """Patch that renames slug to an existing one returns 409."""
        from imbi.common import models as common_models

        existing = {
            'name': 'Production',
            'slug': 'production',
            'sort_order': 0,
        }
        self.mock_db.execute.side_effect = [
            [
                {
                    'e': existing,
                    'o': {'name': 'Engineering', 'slug': 'engineering'},
                },
            ],
            # The release periods of the org: none hold the slug.
            [{'o': {'id': 'org-1', 'slug': 'engineering'}, 'periods': []}],
            psycopg.errors.UniqueViolation(),
        ]

        with (
            mock.patch(
                'imbi.common.graph.parse_agtype', side_effect=lambda x: x
            ),
            mock.patch(
                'imbi.common.blueprints.get_model',
                return_value=common_models.Environment,
            ),
        ):
            response = self.client.patch(
                '/organizations/engineering/environments/production',
                json=[{'op': 'replace', 'path': '/slug', 'value': 'existing'}],
            )

        self.assertEqual(response.status_code, 409)

    def test_patch_environment_concurrent_delete(self) -> None:
        """Update returning no rows yields 404."""
        from imbi.common import models as common_models

        existing = {
            'name': 'Production',
            'slug': 'production',
            'sort_order': 0,
        }
        self.mock_db.execute.side_effect = [
            [
                {
                    'e': existing,
                    'o': {'name': 'Engineering', 'slug': 'engineering'},
                },
            ],
            [],
        ]

        with (
            mock.patch(
                'imbi.common.graph.parse_agtype', side_effect=lambda x: x
            ),
            mock.patch(
                'imbi.common.blueprints.get_model',
                return_value=common_models.Environment,
            ),
        ):
            response = self.client.patch(
                '/organizations/engineering/environments/production',
                json=[{'op': 'replace', 'path': '/name', 'value': 'P2'}],
            )

        self.assertEqual(response.status_code, 404)

    def test_delete_environment(self) -> None:
        """Test deleting an environment."""
        self.mock_db.execute.return_value = [{'e': True}]

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.delete(
                '/organizations/engineering/environments/production',
            )

        self.assertEqual(response.status_code, 204)

    def test_delete_environment_not_found(self) -> None:
        """Test deleting nonexistent environment."""
        self.mock_db.execute.return_value = []

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.delete(
                '/organizations/engineering/environments/nonexistent',
            )

        self.assertEqual(response.status_code, 404)
        self.assertIn('not found', response.json()['detail'])
