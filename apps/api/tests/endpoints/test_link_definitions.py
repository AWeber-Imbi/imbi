"""Tests for link definition CRUD endpoints."""

import datetime
import json
import typing
from unittest import mock

import psycopg.errors
from fastapi.testclient import TestClient

from apps.api.tests import support
from imbi.api import models
from imbi.common import graph


class LinkDefinitionEndpointsTestCase(support.SharedAppTestCase):
    """Test cases for link definition CRUD endpoints."""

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
                'link_definition:create',
                'link_definition:read',
                'link_definition:write',
                'link_definition:delete',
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

        self.client = TestClient(self.test_app)

    def _link_def_data(self, **overrides: typing.Any) -> dict:
        """Return a default link definition record."""
        data: dict[str, typing.Any] = {
            'name': 'GitHub Repository',
            'slug': 'github-repo',
            'description': 'Link to GitHub repo',
            'icon': 'https://github.com/favicon.ico',
            'url_template': 'https://github.com/{org}/{repo}',
            'created_at': '2026-03-17T12:00:00Z',
            'updated_at': '2026-03-17T12:00:00Z',
        }
        data.update(overrides)
        return data

    def _org_data(self) -> dict:
        """Return a default organization record."""
        return {
            'name': 'Engineering',
            'slug': 'engineering',
        }

    # -- Create --------------------------------------------------------

    def test_create_success(self) -> None:
        """Test successful link definition creation."""
        self.mock_db.execute.return_value = [
            {
                'ld': self._link_def_data(),
                'o': self._org_data(),
            },
        ]

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.post(
                '/organizations/engineering/link-definitions/',
                json={
                    'name': 'GitHub Repository',
                    'slug': 'github-repo',
                    'description': 'Link to GitHub repo',
                    'url_template': ('https://github.com/{org}/{repo}'),
                },
            )

        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertEqual(data['slug'], 'github-repo')
        self.assertEqual(data['name'], 'GitHub Repository')
        self.assertIn('relationships', data)
        self.assertEqual(
            data['relationships']['projects']['count'],
            0,
        )

    def test_create_validation_error(self) -> None:
        """Test creating link definition with invalid data."""
        response = self.client.post(
            '/organizations/engineering/link-definitions/',
            json={},
        )

        self.assertEqual(response.status_code, 422)

    def test_create_org_not_found(self) -> None:
        """Test creating link definition when org does not exist."""
        self.mock_db.execute.return_value = []

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.post(
                '/organizations/nonexistent/link-definitions/',
                json={
                    'name': 'GitHub Repository',
                    'slug': 'github-repo',
                },
            )

        self.assertEqual(response.status_code, 404)
        self.assertIn('not found', response.json()['detail'])

    def test_create_slug_conflict(self) -> None:
        """Test creating link definition with duplicate slug."""
        self.mock_db.execute.side_effect = psycopg.errors.UniqueViolation()

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.post(
                '/organizations/engineering/link-definitions/',
                json={
                    'name': 'GitHub Repository',
                    'slug': 'github-repo',
                },
            )

        self.assertEqual(response.status_code, 409)
        self.assertIn(
            'already exists',
            response.json()['detail'],
        )

    # -- List ----------------------------------------------------------

    def test_list_success(self) -> None:
        """Test listing link definitions."""
        self.mock_db.execute.return_value = [
            {
                'ld': self._link_def_data(),
                'o': self._org_data(),
                'project_count': 5,
            },
            {
                'ld': self._link_def_data(
                    name='Grafana Dashboard',
                    slug='grafana',
                ),
                'o': self._org_data(),
                'project_count': 0,
            },
        ]

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.get(
                '/organizations/engineering/link-definitions/',
            )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIsInstance(data, list)
        self.assertEqual(len(data), 2)
        self.assertEqual(data[0]['slug'], 'github-repo')

    # -- Get -----------------------------------------------------------

    def test_get_success(self) -> None:
        """Test retrieving a single link definition."""
        self.mock_db.execute.return_value = [
            {
                'ld': self._link_def_data(),
                'o': self._org_data(),
                'project_count': 3,
            },
        ]

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.get(
                '/organizations/engineering/link-definitions/github-repo',
            )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['slug'], 'github-repo')
        self.assertIn('relationships', data)
        self.assertEqual(data['relationships']['projects']['count'], 3)

    def test_get_not_found(self) -> None:
        """Test retrieving nonexistent link definition."""
        self.mock_db.execute.return_value = []

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.get(
                '/organizations/engineering/link-definitions/nonexistent',
            )

        self.assertEqual(response.status_code, 404)
        self.assertIn('not found', response.json()['detail'])

    # -- Delete --------------------------------------------------------

    def test_delete_success(self) -> None:
        """Test deleting a link definition."""
        self.mock_db.execute.return_value = [{'ld': True}]

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.delete(
                '/organizations/engineering/link-definitions/github-repo',
            )

        self.assertEqual(response.status_code, 204)

    def test_delete_not_found(self) -> None:
        """Test deleting nonexistent link definition."""
        self.mock_db.execute.return_value = []

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.delete(
                '/organizations/engineering/link-definitions/nonexistent',
            )

        self.assertEqual(response.status_code, 404)
        self.assertIn('not found', response.json()['detail'])

    # -- Patch ---------------------------------------------------------

    def test_patch_link_definition_name(self) -> None:
        """Test patching only the link definition name."""
        from imbi.common import models as common_models

        existing_ld = {
            'name': 'Repo',
            'slug': 'repo',
            'description': None,
            'url_template': 'https://github.com/{}',
        }
        self.mock_db.execute.side_effect = [
            [
                {
                    'ld': existing_ld,
                    'o': {
                        'name': 'Engineering',
                        'slug': 'engineering',
                    },
                }
            ],
            [
                {
                    'ld': {
                        'name': 'Repository',
                        'slug': 'repo',
                        'url_template': 'https://github.com/{}',
                    },
                    'o': {
                        'name': 'Engineering',
                        'slug': 'engineering',
                    },
                    'project_count': 2,
                }
            ],
        ]

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            with mock.patch(
                'imbi.common.blueprints.get_model',
                return_value=common_models.LinkDefinition,
            ):
                response = self.client.patch(
                    '/organizations/engineering/link-definitions/repo',
                    json=[
                        {
                            'op': 'replace',
                            'path': '/name',
                            'value': 'Repository',
                        }
                    ],
                )

        self.assertEqual(response.status_code, 200)
        # Renaming tightens no URL rule, so no project link is migrated.
        self.assertEqual(self.mock_db.execute.await_count, 2)

    def test_patch_preserves_string_icon_byte_for_byte(self) -> None:
        """Patching a non-icon field must not mutate a string ``icon``.

        ``icon`` is an ``HttpUrl | str`` union. Under pydantic smart-union
        mode a string value binds to the ``str`` arm and is left untouched,
        so the ``model_dump(mode='json')`` round-trip in the patch path is
        byte-stable. A bare-domain URL (no trailing slash) is the canary:
        if a future pydantic upgrade switched to left-to-right union
        resolution, the string would be coerced to ``HttpUrl`` and gain a
        trailing slash. This guards M11.
        """
        from imbi.common import models as common_models

        bare_icon = 'https://example.com'
        existing_ld = {
            'name': 'Repo',
            'slug': 'repo',
            'description': None,
            'icon': bare_icon,
            'url_template': 'https://github.com/{}',
        }
        self.mock_db.execute.side_effect = [
            [
                {
                    'ld': existing_ld,
                    'o': {'name': 'Engineering', 'slug': 'engineering'},
                }
            ],
            [
                {
                    'ld': {**existing_ld, 'name': 'Repository'},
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
                return_value=common_models.LinkDefinition,
            ),
        ):
            response = self.client.patch(
                '/organizations/engineering/link-definitions/repo',
                json=[
                    {'op': 'replace', 'path': '/name', 'value': 'Repository'}
                ],
            )

        self.assertEqual(response.status_code, 200)
        persist_params = self.mock_db.execute.call_args_list[1].args[1]
        self.assertEqual(persist_params['icon'], bare_icon)

    def test_patch_link_definition_not_found(self) -> None:
        """Test patching non-existent link definition returns 404."""
        from imbi.common import models as common_models

        self.mock_db.execute.return_value = []

        with mock.patch(
            'imbi.common.blueprints.get_model',
            return_value=common_models.LinkDefinition,
        ):
            response = self.client.patch(
                '/organizations/engineering/link-definitions/nonexistent',
                json=[
                    {
                        'op': 'replace',
                        'path': '/name',
                        'value': 'X',
                    }
                ],
            )

        self.assertEqual(response.status_code, 404)

    def test_patch_link_definition_slug_conflict(self) -> None:
        """Renaming slug to a conflicting value returns 409."""
        from imbi.common import models as common_models

        self.mock_db.execute.side_effect = [
            [
                {
                    'ld': self._link_def_data(),
                    'o': self._org_data(),
                },
            ],
            psycopg.errors.UniqueViolation(),
        ]

        with (
            mock.patch(
                'imbi.common.graph.parse_agtype', side_effect=lambda x: x
            ),
            mock.patch(
                'imbi.common.blueprints.get_model',
                return_value=common_models.LinkDefinition,
            ),
        ):
            response = self.client.patch(
                '/organizations/engineering/link-definitions/github-repo',
                json=[{'op': 'replace', 'path': '/slug', 'value': 'taken'}],
            )

        self.assertEqual(response.status_code, 409)

    def test_patch_link_definition_concurrent_delete(self) -> None:
        """Update returning no rows yields 404."""
        from imbi.common import models as common_models

        self.mock_db.execute.side_effect = [
            [
                {
                    'ld': self._link_def_data(),
                    'o': self._org_data(),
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
                return_value=common_models.LinkDefinition,
            ),
        ):
            response = self.client.patch(
                '/organizations/engineering/link-definitions/github-repo',
                json=[{'op': 'replace', 'path': '/name', 'value': 'New'}],
            )

        self.assertEqual(response.status_code, 404)

    # -- URL rules -----------------------------------------------------

    def test_create_defaults_url_rules(self) -> None:
        """A new definition allows queries, requires https, no auth."""
        self.mock_db.execute.return_value = [
            {'ld': self._link_def_data(), 'o': self._org_data()},
        ]

        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.post(
                '/organizations/engineering/link-definitions/',
                json={'name': 'GitHub Repository', 'slug': 'github-repo'},
            )

        self.assertEqual(response.status_code, 201)
        params = self.mock_db.execute.call_args.args[1]
        self.assertIs(params['allow_query_parameters'], True)
        self.assertIs(params['allow_authorization'], False)
        self.assertIs(params['require_https'], True)

    def test_get_existing_definition_is_unrestricted(self) -> None:
        """A definition stored before the rules existed restricts nothing."""
        self.mock_db.execute.return_value = [
            {
                'ld': self._link_def_data(),
                'o': self._org_data(),
                'project_count': 0,
            },
        ]

        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.get(
                '/organizations/engineering/link-definitions/github-repo',
            )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIs(data['allow_query_parameters'], True)
        self.assertIs(data['allow_authorization'], True)
        self.assertIs(data['require_https'], False)

    def test_patch_migrates_project_links(self) -> None:
        """Saving a definition rewrites stored links to its rules."""
        from imbi.common import models as common_models

        existing_ld = self._link_def_data(slug='grafana')
        updated_ld = {
            **existing_ld,
            'allow_query_parameters': False,
            'allow_authorization': False,
            'require_https': True,
        }
        dirty = 'http://u:p@grafana.example.com/d/abc?var-env=testing'
        clean = 'https://grafana.example.com/d/abc'
        self.mock_db.execute.side_effect = [
            [{'ld': existing_ld, 'o': self._org_data()}],
            [
                {
                    'ld': updated_ld,
                    'o': self._org_data(),
                    'project_count': 2,
                }
            ],
            [
                {'id': 'p1', 'links': json.dumps({'grafana': dirty})},
                {'id': 'p2', 'links': json.dumps({'grafana': clean})},
            ],
        ]

        with (
            mock.patch(
                'imbi.common.graph.parse_agtype', side_effect=lambda x: x
            ),
            mock.patch(
                'imbi.common.blueprints.get_model',
                return_value=common_models.LinkDefinition,
            ),
            mock.patch(
                'imbi.api.endpoints.link_definitions.update_project_link',
                return_value=True,
            ) as update_link,
        ):
            response = self.client.patch(
                '/organizations/engineering/link-definitions/grafana',
                json=[
                    {
                        'op': 'add',
                        'path': '/allow_query_parameters',
                        'value': False,
                    },
                    {
                        'op': 'add',
                        'path': '/allow_authorization',
                        'value': False,
                    },
                    {'op': 'add', 'path': '/require_https', 'value': True},
                ],
            )

        self.assertEqual(response.status_code, 200)
        persist_params = self.mock_db.execute.call_args_list[1].args[1]
        self.assertIs(persist_params['allow_query_parameters'], False)
        self.assertIs(persist_params['allow_authorization'], False)
        migrate_params = self.mock_db.execute.call_args_list[2].args[1]
        self.assertEqual(migrate_params['needle'], '"grafana":')
        update_link.assert_awaited_once_with(
            self.mock_db, 'p1', 'grafana', clean, expected=dirty
        )

    def test_patch_migrates_links_under_renamed_slug(self) -> None:
        """A rename plus a tightened rule migrates the new slug's links."""
        from imbi.common import models as common_models

        existing_ld = self._link_def_data(slug='grafana')
        updated_ld = {
            **existing_ld,
            'slug': 'dashboards',
            'allow_query_parameters': False,
        }
        self.mock_db.execute.side_effect = [
            [{'ld': existing_ld, 'o': self._org_data()}],
            [
                {
                    'ld': updated_ld,
                    'o': self._org_data(),
                    'project_count': 0,
                }
            ],
            [],
        ]

        with (
            mock.patch(
                'imbi.common.graph.parse_agtype', side_effect=lambda x: x
            ),
            mock.patch(
                'imbi.common.blueprints.get_model',
                return_value=common_models.LinkDefinition,
            ),
        ):
            response = self.client.patch(
                '/organizations/engineering/link-definitions/grafana',
                json=[
                    {'op': 'replace', 'path': '/slug', 'value': 'dashboards'},
                    {
                        'op': 'add',
                        'path': '/allow_query_parameters',
                        'value': False,
                    },
                ],
            )

        self.assertEqual(response.status_code, 200)
        migrate_params = self.mock_db.execute.call_args_list[2].args[1]
        self.assertEqual(migrate_params['needle'], '"dashboards":')

    def _patch_tightening(
        self,
        *migration: typing.Any,
        update_side_effect: typing.Any = None,
        op: str = 'add',
    ) -> typing.Any:
        """PATCH ``grafana`` to refuse query parameters, with the given
        migration search result (or exception) queued."""
        from imbi.common import models as common_models

        existing_ld = self._link_def_data(slug='grafana')
        self.mock_db.execute.side_effect = [
            [{'ld': existing_ld, 'o': self._org_data()}],
            [
                {
                    'ld': {**existing_ld, 'allow_query_parameters': False},
                    'o': self._org_data(),
                    'project_count': 2,
                }
            ],
            *migration,
        ]
        with (
            mock.patch(
                'imbi.common.graph.parse_agtype', side_effect=lambda x: x
            ),
            mock.patch(
                'imbi.common.blueprints.get_model',
                return_value=common_models.LinkDefinition,
            ),
            mock.patch(
                'imbi.api.endpoints.link_definitions.update_project_link',
                side_effect=update_side_effect,
            ) as update_link,
        ):
            response = self.client.patch(
                '/organizations/engineering/link-definitions/grafana',
                json=[
                    {
                        'op': op,
                        'path': '/allow_query_parameters',
                        'value': False,
                    }
                ],
            )
        return response, update_link

    def test_patch_replaces_rule_of_definition_predating_rules(self) -> None:
        """A ``replace`` of a rule a stored definition lacks succeeds."""
        response, _update_link = self._patch_tightening([], op='replace')

        self.assertEqual(response.status_code, 200)
        persist_params = self.mock_db.execute.call_args_list[1].args[1]
        self.assertIs(persist_params['allow_query_parameters'], False)

    def test_patch_migration_continues_past_an_unparsable_link(self) -> None:
        """A stored link ``urlsplit`` rejects does not stop the rest."""
        bad = json.dumps({'grafana': 'http://[::1/x?x=1'})
        dirty = json.dumps({'grafana': 'https://g.example.com/d/a?x=1'})
        response, update_link = self._patch_tightening(
            [{'id': 'p1', 'links': bad}, {'id': 'p2', 'links': dirty}],
            update_side_effect=[True],
        )

        self.assertEqual(response.status_code, 200)
        update_link.assert_awaited_once_with(
            self.mock_db,
            'p2',
            'grafana',
            'https://g.example.com/d/a',
            expected='https://g.example.com/d/a?x=1',
        )

    def test_patch_migration_continues_past_a_failed_project(self) -> None:
        """One project's failed rewrite neither stops nor fails the rest."""
        dirty = json.dumps({'grafana': 'https://g.example.com/d/a?x=1'})
        response, update_link = self._patch_tightening(
            [{'id': 'p1', 'links': dirty}, {'id': 'p2', 'links': dirty}],
            update_side_effect=[RuntimeError('boom'), True],
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(update_link.await_count, 2)

    def test_patch_succeeds_when_migration_search_fails(self) -> None:
        """The definition is saved even when the link search fails."""
        response, update_link = self._patch_tightening(RuntimeError('boom'))

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['allow_query_parameters'])
        update_link.assert_not_awaited()
