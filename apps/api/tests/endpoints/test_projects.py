"""Tests for project CRUD endpoints."""

import asyncio
import datetime
import typing
import unittest
from unittest import mock

import fastapi
import psycopg.errors
from fastapi.testclient import TestClient

from apps.api.tests import support
from imbi.api import models, secret_broker
from imbi.common import graph, iggy

PROJECT_ID = 'abc123nanoid'


class ProjectEndpointsTestCase(support.SharedAppTestCase):
    """Test cases for project CRUD endpoints."""

    def setUp(self) -> None:
        """Set up test app with admin authentication."""
        from imbi.api.auth import permissions

        # The delete of attached documents has its own graph test. The
        # mock runs only the delete of the project on the mock graph.
        async def delete_attached(db, _target, params, query, columns, _key):
            return await db.execute(query, params, columns)

        patcher = mock.patch(
            'imbi.api.endpoints.documents.delete_attached',
            mock.AsyncMock(side_effect=delete_attached),
        )
        self.delete_attached = patcher.start()
        self.addCleanup(patcher.stop)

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
                'project:create',
                'project:read',
                'project:write',
                'project:delete',
            },
        )

        async def mock_get_current_user():
            return self.auth_context

        support.as_org_member(self.test_app)
        self.test_app.dependency_overrides[permissions.get_current_user] = (
            mock_get_current_user
        )

        self.mock_db = mock.AsyncMock(spec=graph.Graph)
        self.test_app.dependency_overrides[graph._inject_graph] = lambda: (
            self.mock_db
        )
        self.secret_store = mock.AsyncMock(
            spec=secret_broker.store.SecretStore
        )
        self.test_app.dependency_overrides[secret_broker._inject_store] = (
            lambda: self.secret_store
        )

        # Stub ``dispatch_lifecycle`` so tests that don't care about
        # plugin fan-out (the bulk of CRUD tests) aren't forced to seed
        # an extra db.execute side-effect for ``resolve_all_plugins``.
        # Tests that want to assert dispatch behaviour override this
        # patch locally (see the archive / unarchive cases).
        self._dispatch_patcher = mock.patch(
            'imbi.api.endpoints.projects.dispatch_lifecycle',
            new=mock.AsyncMock(return_value=[]),
        )
        self._dispatch_patcher.start()
        self.addCleanup(self._dispatch_patcher.stop)

        # ``delete_project`` reads the lifecycle context bundle before
        # the DETACH DELETE; stub it so test fixtures don't need to
        # provide three extra ``db.execute`` side-effects for the
        # lookups.
        self._bundle_patcher = mock.patch(
            'imbi.api.endpoints.projects.build_lifecycle_context_bundle',
            new=mock.AsyncMock(
                return_value=mock.MagicMock(
                    project_slug='my-api',
                    team_slug='platform',
                    project_links={},
                    project_type_slugs=['api-service'],
                ),
            ),
        )
        self._bundle_patcher.start()
        self.addCleanup(self._bundle_patcher.stop)

        # ``delete_project`` resolves the bound lifecycle capabilities
        # before the DETACH DELETE (so they survive the write); stub it
        # so CRUD tests don't need to seed the binding-resolution
        # ``db.execute`` side-effects. Dispatch tests override locally.
        self._resolve_patcher = mock.patch(
            'imbi.api.endpoints.projects.resolve_all_capabilities',
            new=mock.AsyncMock(return_value=[]),
        )
        self._resolve_patcher.start()
        self.addCleanup(self._resolve_patcher.stop)

        # Archive and unarchive ask the lifecycle plugins first; the
        # archive tests override this locally.
        self._access_check = mock.AsyncMock(return_value=None)
        self._access_patcher = mock.patch(
            'imbi.api.endpoints.projects.check_archive_access',
            new=self._access_check,
        )
        self._access_patcher.start()
        self.addCleanup(self._access_patcher.stop)

        # The slim list reads deployment plugin bindings with extra
        # ``db.execute`` calls; stub them so list tests keep one call.
        self._deploy_plugins = mock.AsyncMock(return_value=set())
        self._deploy_patcher = mock.patch(
            'imbi.api.endpoints.projects._deployment_plugin_projects',
            new=self._deploy_plugins,
        )
        self._deploy_patcher.start()
        self.addCleanup(self._deploy_patcher.stop)

        # Same for the caller's starred projects.
        self._starred = mock.AsyncMock(return_value=set())
        self._starred_patcher = mock.patch(
            'imbi.api.endpoints.projects.project_stars.starred_project_ids',
            new=self._starred,
        )
        self._starred_patcher.start()
        self.addCleanup(self._starred_patcher.stop)

        # Same for the release periods behind ``held_environments``.
        self._held_patcher = mock.patch(
            'imbi.api.endpoints.projects._held_inputs',
            new=mock.AsyncMock(return_value=({}, {})),
        )
        self._held_patcher.start()
        self.addCleanup(self._held_patcher.stop)

        self.client = TestClient(self.test_app)

    def _project_data(self, **overrides: typing.Any) -> dict:
        """Return a default project record as returned by the
        graph."""
        data: dict[str, typing.Any] = {
            'id': PROJECT_ID,
            'name': 'My API',
            'slug': 'my-api',
            'description': 'An example API',
            'icon': None,
            'links': {},
            'identifiers': {},
            'created_at': '2026-03-17T12:00:00Z',
            'updated_at': '2026-03-17T12:00:00Z',
            'team': {
                'name': 'Platform',
                'slug': 'platform',
                'organization': {
                    'name': 'Engineering',
                    'slug': 'engineering',
                },
            },
            'project_types': [
                {
                    'name': 'API Service',
                    'slug': 'api-service',
                    'organization': {
                        'name': 'Engineering',
                        'slug': 'engineering',
                    },
                },
            ],
            'environments': [],
        }
        data.update(overrides)
        return data

    # -- Create --------------------------------------------------------

    def test_create_success(self) -> None:
        """Test successful project creation."""
        record = self._project_data()

        # Call 1: pre-validation query (type slugs exist)
        # Call 2: create query
        self.mock_db.execute.side_effect = [
            [{'pt_slug': 'api-service', 'found': True}],
            [
                {
                    'project': record,
                    'outbound_count': 0,
                    'inbound_count': 0,
                },
            ],
        ]

        with (
            mock.patch(
                'imbi.common.blueprints.get_model',
            ) as mock_get_model,
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
            mock.patch(
                'imbi.api.endpoints.projects.nanoid.generate',
                return_value=PROJECT_ID,
            ),
        ):
            mock_get_model.return_value = models.Project

            response = self.client.post(
                '/organizations/engineering/projects/',
                json={
                    'name': 'My API',
                    'slug': 'my-api',
                    'description': 'An example API',
                    'team_slug': 'platform',
                    'project_type_slugs': ['api-service'],
                    # Not a blueprint field: must not reach the node.
                    'environment_slugs': ['production'],
                },
            )

        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertEqual(data['slug'], 'my-api')
        self.assertEqual(data['name'], 'My API')
        self.assertIn('relationships', data)
        create_query, create_params = self.mock_db.execute.call_args.args[:2]
        self.assertNotIn('environment_slugs', create_query)
        self.assertNotIn('environment_slugs', create_params)

    def test_create_with_environments(self) -> None:
        """Test project creation with environment assignments."""
        record = self._project_data(
            environments=[
                {
                    'name': 'Production',
                    'slug': 'production',
                    'organization': {
                        'name': 'Engineering',
                        'slug': 'engineering',
                    },
                },
            ],
        )

        self.mock_db.execute.side_effect = [
            # pt_slug validation
            [{'pt_slug': 'api-service', 'found': True}],
            # env_slug validation
            [
                {
                    'env_slug': 'production',
                    'found': True,
                },
            ],
            # create query
            [
                {
                    'project': record,
                    'outbound_count': 0,
                    'inbound_count': 0,
                },
            ],
        ]

        with (
            mock.patch(
                'imbi.common.blueprints.get_model',
            ) as mock_get_model,
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
            mock.patch(
                'imbi.api.endpoints.projects.nanoid.generate',
                return_value=PROJECT_ID,
            ),
        ):
            mock_get_model.return_value = models.Project

            response = self.client.post(
                '/organizations/engineering/projects/',
                json={
                    'name': 'My API',
                    'slug': 'my-api',
                    'team_slug': 'platform',
                    'project_type_slugs': ['api-service'],
                    'environments': {'production': {}},
                },
            )

        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertEqual(len(data['environments']), 1)
        mock_get_model.assert_awaited_once_with(
            self.mock_db,
            models.Project,
            context={
                'project_type': ['api-service'],
                'environment': ['production'],
            },
        )

    def test_create_validation_error(self) -> None:
        """Test creating project with missing required fields."""
        with mock.patch(
            'imbi.common.blueprints.get_model',
        ) as mock_get_model:
            mock_get_model.return_value = models.Project

            response = self.client.post(
                '/organizations/engineering/projects/',
                json={},
            )

        self.assertEqual(response.status_code, 422)

    def test_create_org_not_found(self) -> None:
        """Test creating project when org/team/type not found."""
        self.mock_db.execute.side_effect = [
            # Pre-validation: no rows (org not found)
            [],
            # Create query: no rows
            [],
        ]

        with (
            mock.patch(
                'imbi.common.blueprints.get_model',
            ) as mock_get_model,
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
            mock.patch(
                'imbi.api.endpoints.projects.nanoid.generate',
                return_value=PROJECT_ID,
            ),
        ):
            mock_get_model.return_value = models.Project

            response = self.client.post(
                '/organizations/nonexistent/projects/',
                json={
                    'name': 'My API',
                    'slug': 'my-api',
                    'team_slug': 'platform',
                    'project_type_slugs': ['api-service'],
                },
            )

        self.assertEqual(response.status_code, 404)
        self.assertIn('not found', response.json()['detail'])

    def test_create_invalid_type_slugs(self) -> None:
        """Test creating project with invalid project type slugs."""
        self.mock_db.execute.side_effect = [
            # Pre-validation: type slug not found
            [{'pt_slug': 'nonexistent', 'found': False}],
        ]

        with (
            mock.patch(
                'imbi.common.blueprints.get_model',
            ) as mock_get_model,
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
            mock.patch(
                'imbi.api.endpoints.projects.nanoid.generate',
                return_value=PROJECT_ID,
            ),
        ):
            mock_get_model.return_value = models.Project

            response = self.client.post(
                '/organizations/engineering/projects/',
                json={
                    'name': 'My API',
                    'slug': 'my-api',
                    'team_slug': 'platform',
                    'project_type_slugs': ['nonexistent'],
                },
            )

        self.assertEqual(response.status_code, 422)
        self.assertIn('not found', response.json()['detail'])

    def test_create_slug_conflict(self) -> None:
        """Test creating project with duplicate ID."""
        self.mock_db.execute.side_effect = [
            # Pre-validation: type slug exists
            [{'pt_slug': 'api-service', 'found': True}],
            # Create query: constraint error
            psycopg.errors.UniqueViolation(
                'Project already exists',
            ),
        ]

        with (
            mock.patch(
                'imbi.common.blueprints.get_model',
            ) as mock_get_model,
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
            mock.patch(
                'imbi.api.endpoints.projects.nanoid.generate',
                return_value=PROJECT_ID,
            ),
        ):
            mock_get_model.return_value = models.Project

            response = self.client.post(
                '/organizations/engineering/projects/',
                json={
                    'name': 'My API',
                    'slug': 'my-api',
                    'team_slug': 'platform',
                    'project_type_slugs': ['api-service'],
                },
            )

        self.assertEqual(response.status_code, 409)
        self.assertIn(
            'already exists',
            response.json()['detail'],
        )

    # -- New project schema --------------------------------------------

    def test_new_project_schema_filters_and_reports_required(self) -> None:
        """The pre-create schema matches the given type and envs."""

        def blueprint(
            slug: str, filter_: dict[str, list[str]] | None
        ) -> models.Blueprint:
            return models.Blueprint(
                name=slug,
                slug=slug,
                type='Project',
                filter=filter_,
                json_schema=models.Schema.model_validate(
                    {
                        'type': 'object',
                        'properties': {
                            'tier': {'type': 'string'},
                            'owner': {'type': 'string', 'default': 'ops'},
                        },
                        'required': ['tier', 'owner'],
                    }
                ),
            )

        self.mock_db.match.side_effect = [
            [
                blueprint('api-fields', {'project_type': ['api-service']}),
                blueprint('prod-fields', {'environment': ['production']}),
                blueprint('lib-fields', {'project_type': ['library']}),
            ],
            [],
        ]

        response = self.client.get(
            '/organizations/engineering/projects/schema',
            params={
                'project_type': 'api-service',
                'environment': 'production',
            },
        )

        self.assertEqual(response.status_code, 200)
        sections = response.json()['sections']
        self.assertEqual(
            [s['slug'] for s in sections], ['api-fields', 'prod-fields']
        )
        self.assertEqual(sections[0]['required'], ['tier', 'owner'])
        self.mock_db.execute.assert_not_called()

    # -- List ----------------------------------------------------------

    def test_list_success(self) -> None:
        """Test listing projects."""
        self.mock_db.execute.return_value = [
            {
                'project': self._project_data(),
                'outbound_count': 3,
                'inbound_count': 0,
            },
            {
                'project': self._project_data(
                    id='def456nanoid',
                    name='My Consumer',
                    slug='my-consumer',
                ),
                'outbound_count': 0,
                'inbound_count': 0,
            },
        ]

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.get(
                '/organizations/engineering/projects/',
            )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIsInstance(data, list)
        self.assertEqual(len(data), 2)
        self.assertEqual(data[0]['slug'], 'my-api')
        rels = data[0]['relationships']
        self.assertEqual(rels['outbound_count'], 3)
        self.assertEqual(rels['inbound_count'], 0)

    def test_list_survives_identity_lookup_failure(self) -> None:
        """A failed GitHub login read gives aggregate PR counts."""
        self.mock_db.execute.return_value = [
            {
                'project': self._project_data(),
                'outbound_count': 0,
                'inbound_count': 0,
            },
        ]
        counts = mock.AsyncMock(return_value={})
        with (
            mock.patch(
                'imbi.common.graph.parse_agtype', side_effect=lambda x: x
            ),
            mock.patch(
                'imbi.api.endpoints.pull_requests.github_login',
                side_effect=RuntimeError('graph down'),
            ),
            mock.patch(
                'imbi.api.endpoints.projects._fetch_pr_counts', new=counts
            ),
        ):
            response = self.client.get(
                '/organizations/engineering/projects/',
            )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIsNone(counts.await_args.kwargs['viewer'])

    def test_list_slim_omits_full_fields(self) -> None:
        """``slim=true`` returns the trimmed shape only.

        The slim response has no ``relationships``, no ``links`` /
        ``identifiers`` on the project, no embedded ``organization``
        on team / project_types / environments, and no
        ``outbound_count`` / ``inbound_count`` rows from the graph.
        """
        # The slim Cypher fragment returns one column (``project``)
        # and the row has only the trimmed keys.
        self.mock_db.execute.return_value = [
            {
                'project': {
                    'id': PROJECT_ID,
                    'name': 'My API',
                    'slug': 'my-api',
                    'description': 'An example API',
                    'archived': False,
                    'score': 88.5,
                    'team': {'name': 'Platform', 'slug': 'platform'},
                    'project_types': [
                        {
                            'slug': 'api-service',
                            'name': 'API Service',
                            'deployable': True,
                        }
                    ],
                    'environments': [
                        {
                            'slug': 'production',
                            'name': 'Production',
                            'label_color': '#00aa00',
                            'sort_order': 10,
                        }
                    ],
                },
            },
        ]

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.get(
                '/organizations/engineering/projects/?slim=true',
            )

        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(len(data), 1)
        item = data[0]
        self.assertEqual(item['slug'], 'my-api')
        self.assertEqual(item['score'], 88.5)
        self.assertEqual(
            item['team'], {'name': 'Platform', 'slug': 'platform'}
        )
        # No embedded organization, links, identifiers, relationships.
        self.assertNotIn('organization', item['team'])
        self.assertNotIn('links', item)
        self.assertNotIn('identifiers', item)
        self.assertNotIn('relationships', item)
        self.assertNotIn('icon', item)
        self.assertNotIn('created_at', item)
        # project_types / environments are trimmed too.
        pt = item['project_types'][0]
        self.assertEqual(
            set(pt.keys()), {'name', 'slug', 'deployable', 'releasable'}
        )
        env = item['environments'][0]
        self.assertEqual(
            set(env.keys()),
            {'name', 'slug', 'label_color', 'sort_order', 'terminal'},
        )
        # PR counts default to 0 when no rows come back from
        # ClickHouse (we don't mock the helpers here).
        self.assertEqual(item['open_pr_count'], 0)
        self.assertEqual(item['current_releases'], {})

    def test_list_slim_handles_empty_collections(self) -> None:
        """Slim mode tolerates empty project_types / environments.

        AGE's ``collect(CASE WHEN node IS NOT NULL THEN ... END)``
        pattern can yield ``[None]`` (a single null) when the
        OPTIONAL MATCH finds nothing.  The slim branch must strip
        those nulls before passing the row to
        ``ProjectListItem.model_validate``, otherwise pydantic
        raises and the endpoint 500s.
        """
        self.mock_db.execute.return_value = [
            {
                'project': {
                    'id': PROJECT_ID,
                    'name': 'Bare Project',
                    'slug': 'bare-project',
                    'description': None,
                    'archived': False,
                    'score': None,
                    'team': {'name': 'Platform', 'slug': 'platform'},
                    # AGE injects ``[None]`` for empty OPTIONAL MATCH.
                    'project_types': [None],
                    'environments': [None],
                },
            },
        ]

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.get(
                '/organizations/engineering/projects/?slim=true',
            )

        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(len(data), 1)
        item = data[0]
        self.assertEqual(item['slug'], 'bare-project')
        self.assertEqual(item['project_types'], [])
        self.assertEqual(item['environments'], [])

    def test_list_slim_has_deployment_plugin(self) -> None:
        """Slim items say which projects have a deployment plugin."""

        def _item(pid: str) -> dict:
            return {
                'project': {
                    'id': pid,
                    'name': pid,
                    'slug': pid,
                    'team': {'name': 'Platform', 'slug': 'platform'},
                    'project_types': [],
                    'environments': [],
                }
            }

        self.mock_db.execute.return_value = [_item('a'), _item('b')]
        self._deploy_plugins.return_value = {'b'}
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.get(
                '/organizations/engineering/projects/?slim=true'
            )
        self.assertEqual(response.status_code, 200, response.text)
        flags = {p['id']: p['has_deployment_plugin'] for p in response.json()}
        self.assertEqual(flags, {'a': False, 'b': True})
        self._deploy_plugins.assert_awaited_once_with(
            self.mock_db, 'engineering', ['a', 'b']
        )

    def test_list_slim_starred(self) -> None:
        """Slim items say which projects the caller starred."""
        self.mock_db.execute.return_value = [
            {
                'project': {
                    'id': pid,
                    'name': pid,
                    'slug': pid,
                    'team': {'name': 'Platform', 'slug': 'platform'},
                }
            }
            for pid in ('a', 'b')
        ]
        self._starred.return_value = {'a'}
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.get(
                '/organizations/engineering/projects/?slim=true'
            )
        self.assertEqual(response.status_code, 200, response.text)
        flags = {p['id']: p['starred'] for p in response.json()}
        self.assertEqual(flags, {'a': True, 'b': False})
        self._starred.assert_awaited_once_with(
            self.mock_db, self.auth_context.principal_name, ['a', 'b']
        )

    def test_list_full_omits_has_deployment_plugin(self) -> None:
        """The full list does not read deployment plugins."""
        self.mock_db.execute.return_value = [
            {
                'project': self._project_data(),
                'outbound_count': 0,
                'inbound_count': 0,
            },
        ]
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.get('/organizations/engineering/projects/')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn('has_deployment_plugin', response.json()[0])
        self._deploy_plugins.assert_not_awaited()
        self._starred.assert_not_awaited()

    # -- Get -----------------------------------------------------------

    def test_get_success(self) -> None:
        """Test retrieving a single project."""
        self.mock_db.execute.return_value = [
            {
                'project': self._project_data(),
                'outbound_count': 5,
                'inbound_count': 2,
            },
        ]

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.get(
                f'/organizations/engineering/projects/{PROJECT_ID}',
            )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['slug'], 'my-api')
        self.assertEqual(data['relationships']['outbound_count'], 5)
        self.assertEqual(data['relationships']['inbound_count'], 2)

    def test_get_not_found(self) -> None:
        """Test retrieving nonexistent project."""
        self.mock_db.execute.return_value = []

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.get(
                '/organizations/engineering/projects/nonexistent',
            )

        self.assertEqual(response.status_code, 404)
        self.assertIn('not found', response.json()['detail'])

    # -- Patch ---------------------------------------------------------

    def test_patch_project_name(self) -> None:
        """Test patching only the project name."""
        existing = self._project_data()
        updated = self._project_data(name='New Name')

        self.mock_db.execute.side_effect = [
            # fetch (get_project / _RETURN_FRAGMENT style)
            [
                {
                    'project': existing,
                    'outbound_count': 0,
                    'inbound_count': 0,
                },
            ],
            # team slug validation (always runs since team_slug is
            # populated from existing project)
            [{'slug': 'platform'}],
            # project type validation (always runs when types present)
            [{'pt_slug': 'api-service', 'found': True}],
            # SET update
            [
                {
                    'project': updated,
                    'outbound_count': 0,
                    'inbound_count': 0,
                },
            ],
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
            mock_get_model.return_value = models.Project

            response = self.client.patch(
                f'/organizations/engineering/projects/{PROJECT_ID}',
                json=[
                    {'op': 'replace', 'path': '/name', 'value': 'New Name'},
                ],
            )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['name'], 'New Name')
        self.assertIn('relationships', data)

    def _bulk_update(
        self,
        dry_run: bool,
        patch: mock.AsyncMock | None = None,
        rows: list[dict[str, str]] | None = None,
        **extra: object,
    ) -> typing.Any:
        self.mock_db.execute.return_value = rows or [
            {'id': 'p1', 'slug': 'one', 'name': 'One'},
            {'id': 'p2', 'slug': 'two', 'name': 'Two'},
        ]
        with (
            mock.patch(
                'imbi.api.endpoints.projects.patch_project',
                patch or mock.AsyncMock(),
            ),
            mock.patch(
                'imbi.common.graph.parse_agtype', side_effect=lambda x: x
            ),
        ):
            return self.client.post(
                '/organizations/engineering/projects/bulk-update',
                json={
                    'project_type': 'api-service',
                    'operations': [
                        {'op': 'replace', 'path': '/icon', 'value': 'x'}
                    ],
                    'dry_run': dry_run,
                    **extra,
                },
            )

    def test_bulk_update_truncates_lists(self) -> None:
        rows = [
            {'id': f'p{i}', 'slug': f's{i}', 'name': f'N{i}'}
            for i in range(150)
        ]
        response = self._bulk_update(
            False,
            mock.AsyncMock(side_effect=fastapi.HTTPException(400, 'bad')),
            rows,
        )
        data = response.json()
        self.assertEqual(
            (data['matched'], data['updated'], data['failed_count']),
            (150, 0, 150),
        )
        self.assertEqual(len(data['projects']), 100)
        self.assertEqual(len(data['failed']), 150)
        self.assertTrue(data['truncated'])

    def test_bulk_update_match_token(self) -> None:
        token = self._bulk_update(True).json()['match_token']
        patch = mock.AsyncMock()
        response = self._bulk_update(False, patch, match_token=token)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(patch.await_count, 2)
        self.assertFalse(response.json()['truncated'])

    def test_bulk_update_match_token_mismatch(self) -> None:
        token = self._bulk_update(True).json()['match_token']
        patch = mock.AsyncMock()
        rows = [
            {'id': 'p1', 'slug': 'one', 'name': 'One'},
            {'id': 'p3', 'slug': 'three', 'name': 'Three'},
        ]
        response = self._bulk_update(False, patch, rows, match_token=token)
        self.assertEqual(response.status_code, 409)
        patch.assert_not_awaited()

    def test_bulk_update_dry_run_patches_nothing(self) -> None:
        patch = mock.AsyncMock()
        response = self._bulk_update(True, patch)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual((data['matched'], data['updated']), (2, 0))
        self.assertEqual([p['id'] for p in data['projects']], ['p1', 'p2'])
        patch.assert_not_awaited()
        query, params, _ = self.mock_db.execute.call_args.args
        self.assertIn('ProjectType', query)
        self.assertEqual(params['project_type'], 'api-service')

    def test_bulk_update_counts_failures(self) -> None:
        async def patch(project_id: str, **_kwargs: object) -> None:
            if project_id == 'p2':
                raise fastapi.HTTPException(400, 'bad value')

        response = self._bulk_update(False, mock.AsyncMock(side_effect=patch))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual((data['matched'], data['updated']), (2, 1))
        self.assertEqual(
            data['failed'],
            [{'id': 'p2', 'slug': 'two', 'name': 'Two', 'error': 'bad value'}],
        )

    def test_count_projects(self) -> None:
        self.mock_db.execute.return_value = [
            {'id': 'p1', 'slug': 'one', 'name': 'One'},
            {'id': 'p2', 'slug': 'two', 'name': 'Two'},
        ]
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.get(
                '/organizations/engineering/projects/count',
                params={'project_type': 'api-service', 'team': 'platform'},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'count': 2})
        _, params, _ = self.mock_db.execute.call_args.args
        self.assertEqual(params['project_type'], 'api-service')
        self.assertEqual(params['teams'], ['platform'])

    def test_bulk_update_apply_needs_operations(self) -> None:
        response = self.client.post(
            '/organizations/engineering/projects/bulk-update',
            json={'dry_run': False},
        )
        self.assertEqual(response.status_code, 422)

    def _patch_field(
        self,
        value: object,
        updated: dict[str, typing.Any] | None = None,
        path: str = '/delivery_mode',
        existing: dict[str, typing.Any] | None = None,
        before: list[dict[str, typing.Any]] | None = None,
    ) -> typing.Any:
        existing = existing or self._project_data()
        self.mock_db.execute.side_effect = [
            [{'project': existing, 'outbound_count': 0, 'inbound_count': 0}],
            [{'slug': 'platform'}],
            [{'pt_slug': 'api-service', 'found': True}],
            [
                {
                    'project': updated or self._project_data(),
                    'outbound_count': 0,
                    'inbound_count': 0,
                }
            ],
        ]
        with (
            mock.patch('imbi.common.blueprints.get_model') as mock_get_model,
            mock.patch(
                'imbi.common.graph.parse_agtype', side_effect=lambda x: x
            ),
        ):
            mock_get_model.return_value = models.Project
            return self.client.patch(
                f'/organizations/engineering/projects/{PROJECT_ID}',
                json=[
                    *(before or []),
                    {'op': 'replace', 'path': path, 'value': value},
                ],
            )

    def test_patch_project_delivery_mode(self) -> None:
        """``delivery_mode`` is a patchable node property."""
        response = self._patch_field(
            'disabled', self._project_data(delivery_mode='disabled')
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['delivery_mode'], 'disabled')
        # The SET statement carries the new value to the graph.
        statements = self.mock_db._execute_batch.call_args.args[0]
        set_statement = next(s for s in statements if 'SET p.' in s.cypher)
        self.assertIn(
            'p.`delivery_mode` = {delivery_mode}', set_statement.cypher
        )
        self.assertEqual(set_statement.params['delivery_mode'], 'disabled')

    def test_patch_project_delivery_mode_defaults(self) -> None:
        """A node written before the property existed reads as
        ``project-type``."""
        response = self._patch_field('project-type')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['delivery_mode'], 'project-type')

    def _patch_link(self, url: str, *rest: list[typing.Any]) -> typing.Any:
        """PATCH the ``grafana`` link of a project whose ``grafana``
        link definition refuses query parameters."""
        self.mock_db.execute.side_effect = [
            [
                {
                    'project': self._project_data(),
                    'outbound_count': 0,
                    'inbound_count': 0,
                }
            ],
            [{'ld': {'slug': 'grafana', 'allow_query_parameters': False}}],
            *rest,
        ]
        with (
            mock.patch('imbi.common.blueprints.get_model') as mock_get_model,
            mock.patch(
                'imbi.common.graph.parse_agtype', side_effect=lambda x: x
            ),
        ):
            mock_get_model.return_value = models.Project
            return self.client.patch(
                f'/organizations/engineering/projects/{PROJECT_ID}',
                json=[{'op': 'add', 'path': '/links/grafana', 'value': url}],
            )

    def test_patch_project_link_rejects_query_parameters(self) -> None:
        response = self._patch_link(
            'https://grafana.example.com/d/abc?var-env=testing'
        )
        self.assertEqual(response.status_code, 400, response.text)
        self.assertIn('grafana', response.json()['detail'])
        self.assertIn('query parameters', response.json()['detail'])

    def test_patch_project_link_accepts_compliant_url(self) -> None:
        response = self._patch_link(
            'https://grafana.example.com/d/abc',
            [{'slug': 'platform'}],
            [{'pt_slug': 'api-service', 'found': True}],
            [
                {
                    'project': self._project_data(),
                    'outbound_count': 0,
                    'inbound_count': 0,
                }
            ],
        )
        self.assertEqual(response.status_code, 200, response.text)

    def test_patch_project_delivery_mode_rejects_unknown(self) -> None:
        response = self._patch_field('sometimes')
        self.assertEqual(response.status_code, 400, response.text)
        self.assertIn('delivery_mode', response.json()['detail'])

    def test_patch_project_tag_formats(self) -> None:
        """``tag_formats`` is a patchable per-project override."""
        formats = [{'label': 'CalVer', 'scheme': 'YYYY.0M.MICRO'}]
        response = self._patch_field(formats, path='/tag_formats')
        self.assertEqual(response.status_code, 200, response.text)
        statements = self.mock_db._execute_batch.call_args.args[0]
        set_statement = next(s for s in statements if 'SET p.' in s.cypher)
        written = set_statement.params['tag_formats']
        self.assertEqual(written[0]['label'], 'CalVer')
        # The pattern is derived from the scheme on write.
        self.assertTrue(written[0]['pattern'].startswith('^'))

    def test_patch_project_tag_formats_rejects_bad_pattern(self) -> None:
        response = self._patch_field(
            [{'label': 'Bad', 'pattern': '('}], path='/tag_formats'
        )
        self.assertEqual(response.status_code, 400, response.text)

    def test_patch_project_tested_tag_formats_not_written(self) -> None:
        """A ``test`` of ``tag_formats`` only reads it, so the edit does
        not write the value back over a concurrent override."""
        formats = [{'label': 'A', 'pattern': 'a'}]
        response = self._patch_field(
            'Renamed',
            path='/name',
            existing=self._project_data(tag_formats=formats),
            before=[{'op': 'test', 'path': '/tag_formats', 'value': formats}],
        )
        self.assertEqual(response.status_code, 200, response.text)
        statements = self.mock_db._execute_batch.call_args.args[0]
        set_statement = next(s for s in statements if 'SET p.' in s.cypher)
        self.assertNotIn('tag_formats', set_statement.cypher)

    def test_patch_project_untouched_tag_formats_not_written(self) -> None:
        """An edit that does not touch ``tag_formats`` does not validate
        or write the stored value, even when it is malformed."""
        response = self._patch_field(
            'Renamed',
            path='/name',
            existing=self._project_data(
                tag_formats=[{'label': 'Bad', 'pattern': '('}]
            ),
        )
        self.assertEqual(response.status_code, 200, response.text)
        statements = self.mock_db._execute_batch.call_args.args[0]
        set_statement = next(s for s in statements if 'SET p.' in s.cypher)
        self.assertNotIn('tag_formats', set_statement.cypher)

    def _patch_with_required_facts(
        self,
        operations: list[dict[str, typing.Any]],
        required: tuple[str, ...] = ('owner', 'tier'),
        **props: typing.Any,
    ) -> typing.Any:
        """PATCH a project whose blueprint requires ``required`` of
        ``owner`` and ``tier`` (an enum); ``props`` are the node's
        current facts."""
        from imbi.common import blueprints

        dynamic_model = blueprints.apply_blueprints(
            models.Project,
            [
                models.Blueprint(
                    name='facts',
                    slug='facts',
                    type='Project',
                    json_schema=models.Schema.model_validate(
                        {
                            'type': 'object',
                            'properties': {
                                'owner': {'type': 'string'},
                                'tier': {
                                    'type': 'string',
                                    'enum': ['gold', 'silver'],
                                },
                            },
                            'required': list(required),
                        }
                    ),
                )
            ],
        )
        existing = self._project_data(**props)
        self.mock_db.execute.side_effect = [
            [{'project': existing, 'outbound_count': 0, 'inbound_count': 0}],
            [{'slug': 'platform'}],
            [{'pt_slug': 'api-service', 'found': True}],
            [{'project': existing, 'outbound_count': 0, 'inbound_count': 0}],
        ]
        with (
            mock.patch(
                'imbi.common.blueprints.get_model',
                return_value=dynamic_model,
            ),
            mock.patch(
                'imbi.common.graph.parse_agtype', side_effect=lambda x: x
            ),
        ):
            return self.client.patch(
                f'/organizations/engineering/projects/{PROJECT_ID}',
                json=operations,
            )

    def test_patch_fact_ignores_unrelated_missing_required(self) -> None:
        """A valid fact write succeeds although another required
        property is missing (#640)."""
        response = self._patch_with_required_facts(
            [{'op': 'add', 'path': '/tier', 'value': 'gold'}]
        )
        self.assertEqual(response.status_code, 200, response.text)
        statements = self.mock_db._execute_batch.call_args.args[0]
        set_statement = next(s for s in statements if 'SET p.' in s.cypher)
        self.assertEqual(set_statement.params['tier'], 'gold')
        self.assertNotIn('owner', set_statement.params)
        self.assertNotIn('p.owner', set_statement.cypher)

    def test_patch_add_ignores_unused_from(self) -> None:
        """``add`` ignores ``from``, so a stray value must not 500."""
        response = self._patch_with_required_facts(
            [{'op': 'add', 'path': '/tier', 'value': 'gold', 'from': 'x'}]
        )
        self.assertEqual(response.status_code, 200, response.text)

    def test_patch_fact_still_validates_patched_value(self) -> None:
        response = self._patch_with_required_facts(
            [{'op': 'add', 'path': '/tier', 'value': 'bronze'}]
        )
        self.assertEqual(response.status_code, 400, response.text)
        self.assertIn('tier', response.json()['detail'])

    def test_patch_fact_refuses_clearing_required(self) -> None:
        response = self._patch_with_required_facts(
            [{'op': 'replace', 'path': '/owner', 'value': None}],
            owner='ops',
            tier='gold',
        )
        self.assertEqual(response.status_code, 400, response.text)
        self.assertIn('owner', response.json()['detail'])

    def test_patch_fact_remove_refuses_required(self) -> None:
        """``remove`` on a required property is refused (#675)."""
        response = self._patch_with_required_facts(
            [{'op': 'remove', 'path': '/owner'}], owner='ops', tier='gold'
        )
        self.assertEqual(response.status_code, 400, response.text)
        self.assertIn('owner', response.json()['detail'])

    def test_patch_fact_remove_clears_optional(self) -> None:
        """``remove`` clears an optional property (#675)."""
        response = self._patch_with_required_facts(
            [{'op': 'remove', 'path': '/owner'}],
            required=('tier',),
            owner='ops',
            tier='gold',
        )
        self.assertEqual(response.status_code, 200, response.text)
        statements = self.mock_db._execute_batch.call_args.args[0]
        set_statement = next(s for s in statements if 'SET p.' in s.cypher)
        self.assertIsNone(set_statement.params['owner'])
        self.assertEqual(set_statement.params['tier'], 'gold')

    def test_patch_remove_refuses_required_base_field(self) -> None:
        response = self._patch_with_required_facts(
            [{'op': 'remove', 'path': '/name'}], owner='ops', tier='gold'
        )
        self.assertEqual(response.status_code, 400, response.text)
        self.assertIn('name', response.json()['detail'])

    def test_patch_remove_clears_optional_base_field(self) -> None:
        response = self._patch_with_required_facts(
            [{'op': 'remove', 'path': '/description'}],
            owner='ops',
            tier='gold',
        )
        self.assertEqual(response.status_code, 200, response.text)
        statements = self.mock_db._execute_batch.call_args.args[0]
        set_statement = next(s for s in statements if 'SET p.' in s.cypher)
        self.assertIsNone(set_statement.params['description'])

    def test_patch_replace_null_refuses_required_base_field(self) -> None:
        response = self._patch_with_required_facts(
            [{'op': 'replace', 'path': '/name', 'value': None}],
            owner='ops',
            tier='gold',
        )
        self.assertEqual(response.status_code, 400, response.text)
        self.assertIn('name', response.json()['detail'])

    def test_patch_replace_null_clears_optional_base_field(self) -> None:
        """``replace`` with null clears a base field (#699)."""
        response = self._patch_with_required_facts(
            [{'op': 'replace', 'path': '/description', 'value': None}],
            owner='ops',
            tier='gold',
        )
        self.assertEqual(response.status_code, 200, response.text)
        statements = self.mock_db._execute_batch.call_args.args[0]
        set_statement = next(s for s in statements if 'SET p.' in s.cypher)
        self.assertIsNone(set_statement.params['description'])

    def test_patch_untouched_base_field_keeps_value(self) -> None:
        response = self._patch_with_required_facts(
            [{'op': 'replace', 'path': '/name', 'value': 'New'}],
            owner='ops',
            tier='gold',
        )
        self.assertEqual(response.status_code, 200, response.text)
        statements = self.mock_db._execute_batch.call_args.args[0]
        set_statement = next(s for s in statements if 'SET p.' in s.cypher)
        self.assertEqual(set_statement.params['description'], 'An example API')

    def test_list_slim_release_summaries_follow_delivery_mode(self) -> None:
        """Release summaries are fetched for projects that *resolve* to
        releasable: a releasable type unless the project overrides it,
        and a deployable type when the project says ``releasable``."""

        def _item(pid: str, mode: str, **flags: bool) -> dict:
            return {
                'project': {
                    'id': pid,
                    'name': pid,
                    'slug': pid,
                    'archived': False,
                    'delivery_mode': mode,
                    'team': {'name': 'Platform', 'slug': 'platform'},
                    'project_types': [
                        {'slug': 'lib', 'name': 'Library', **flags}
                    ],
                    'environments': [],
                }
            }

        from imbi.api.endpoints import projects

        self.mock_db.execute.return_value = [
            _item('by-type', 'project-type', releasable=True),
            _item('disabled', 'disabled', releasable=True),
            _item('forced', 'releasable', deployable=True),
            _item('deploy', 'deployable', releasable=True),
        ]
        with (
            mock.patch(
                'imbi.common.graph.parse_agtype', side_effect=lambda x: x
            ),
            mock.patch.object(
                projects,
                '_fetch_release_summaries',
                mock.AsyncMock(return_value={}),
            ) as summaries,
        ):
            response = self.client.get(
                '/organizations/engineering/projects/?slim=true'
            )
        self.assertEqual(response.status_code, 200, response.text)
        summaries.assert_awaited_once_with(['by-type', 'forced'])
        modes = {p['id']: p['delivery_mode'] for p in response.json()}
        self.assertEqual(modes['disabled'], 'disabled')
        self.assertEqual(modes['by-type'], 'project-type')

    def test_patch_project_enqueues_dependents(self) -> None:
        """A patched attribute re-scores the project's dependents."""
        existing = self._project_data()
        updated = self._project_data(name='New Name')

        self.mock_db.execute.side_effect = [
            [{'project': existing, 'outbound_count': 0, 'inbound_count': 0}],
            [{'slug': 'platform'}],
            [{'pt_slug': 'api-service', 'found': True}],
            [{'project': updated, 'outbound_count': 0, 'inbound_count': 0}],
        ]

        with (
            mock.patch(
                'imbi.common.blueprints.get_model',
            ) as mock_get_model,
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
            mock.patch(
                'imbi.api.endpoints.projects.score_queue.enqueue_dependents',
                mock.AsyncMock(return_value=0),
            ) as enqueue_dependents,
        ):
            mock_get_model.return_value = models.Project
            response = self.client.patch(
                f'/organizations/engineering/projects/{PROJECT_ID}',
                json=[
                    {'op': 'replace', 'path': '/name', 'value': 'New Name'},
                ],
            )

        self.assertEqual(response.status_code, 200)
        enqueue_dependents.assert_awaited_once()
        self.assertEqual(enqueue_dependents.await_args.args[2], PROJECT_ID)

    def test_patch_project_not_found(self) -> None:
        """Test patching non-existent project returns 404."""
        self.mock_db.execute.return_value = []

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.patch(
                '/organizations/engineering/projects/nonexistent',
                json=[
                    {'op': 'replace', 'path': '/name', 'value': 'X'},
                ],
            )

        self.assertEqual(response.status_code, 404)
        self.assertIn('not found', response.json()['detail'])

    def test_patch_project_with_environments(self) -> None:
        """Test patching a project that has existing environments."""
        existing = self._project_data(
            environments=[
                {
                    'slug': 'staging',
                    'name': 'Staging',
                    'id': 'env-1',
                    'created_at': '2026-01-01T00:00:00Z',
                    'updated_at': '2026-01-01T00:00:00Z',
                }
            ]
        )
        updated = self._project_data(name='New Name')

        self.mock_db.execute.side_effect = [
            [{'project': existing, 'outbound_count': 0, 'inbound_count': 0}],
            [{'slug': 'platform'}],
            [{'pt_slug': 'api-service', 'found': True}],
            [{'env_slug': 'staging', 'found': True}],  # env slug validation
            [{'project': updated, 'outbound_count': 0, 'inbound_count': 0}],
        ]

        with (
            mock.patch('imbi.common.blueprints.get_model') as mock_get_model,
            mock.patch(
                'imbi.common.graph.parse_agtype', side_effect=lambda x: x
            ),
        ):
            mock_get_model.return_value = models.Project
            response = self.client.patch(
                f'/organizations/engineering/projects/{PROJECT_ID}',
                json=[{'op': 'replace', 'path': '/name', 'value': 'New Name'}],
            )

        self.assertEqual(response.status_code, 200)
        mock_get_model.assert_awaited_once_with(
            self.mock_db,
            models.Project,
            context={
                'project_type': ['api-service'],
                'environment': ['staging'],
            },
        )

    def test_patch_project_environment_enqueues_rescore(self) -> None:
        """An edge attribute change re-scores the project."""
        self.mock_db.execute.return_value = [{'props': {'url': 'https://x'}}]
        with (
            mock.patch(
                'imbi.common.graph.parse_agtype', side_effect=lambda x: x
            ),
            mock.patch(
                'imbi.api.endpoints.projects.score_queue.enqueue_recompute',
                new=mock.AsyncMock(return_value=True),
            ) as enqueue,
        ):
            response = self.client.patch(
                f'/organizations/engineering/projects/{PROJECT_ID}'
                '/environments/production',
                json={'url': 'https://x'},
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual({'url': 'https://x'}, response.json())
        enqueue.assert_awaited_once()
        self.assertEqual(
            (PROJECT_ID, 'attribute_change'), enqueue.await_args.args[1:]
        )

    def test_patch_project_keeps_set_clause_join_free(self) -> None:
        """No statement mixes a property SET with a join.

        Apache AGE aborts a query whose Cypher SET clause ends up under
        a nested-loop join ("cypher SET clause cannot be rescanned"),
        and the planner's choice of join method depends on table
        statistics -- so a combined statement fails on some databases
        and not others.  The property SET therefore runs alone, and the
        relationship changes and the read-back run as their own
        statements.
        """
        existing = self._project_data(
            environments=[
                {
                    'slug': 'staging',
                    'name': 'Staging',
                    'id': 'env-1',
                    'created_at': '2026-01-01T00:00:00Z',
                    'updated_at': '2026-01-01T00:00:00Z',
                }
            ]
        )
        updated = self._project_data(name='Renamed API')

        self.mock_db.execute.side_effect = [
            [{'project': existing, 'outbound_count': 0, 'inbound_count': 0}],
            [{'slug': 'platform'}],
            [{'pt_slug': 'api-service', 'found': True}],
            [{'env_slug': 'testing', 'found': True}],
            [{'project': updated, 'outbound_count': 0, 'inbound_count': 0}],
        ]

        with (
            mock.patch('imbi.common.blueprints.get_model') as mock_get_model,
            mock.patch(
                'imbi.common.graph.parse_agtype', side_effect=lambda x: x
            ),
        ):
            mock_get_model.return_value = models.Project
            response = self.client.patch(
                f'/organizations/engineering/projects/{PROJECT_ID}',
                json=[
                    {'op': 'replace', 'path': '/name', 'value': 'Renamed API'},
                    {
                        'op': 'add',
                        'path': '/environments',
                        'value': {'testing': {'url': 'postgresql://db'}},
                    },
                ],
            )

        self.assertEqual(response.status_code, 200)

        statements = self.mock_db._execute_batch.call_args.args[0]
        set_statements = [s for s in statements if 'SET p.' in s.cypher]
        self.assertEqual(len(set_statements), 1)
        set_cypher = set_statements[0].cypher
        for join in ('UNWIND', 'OPTIONAL MATCH', 'MERGE', 'DELETE'):
            self.assertNotIn(join, set_cypher)
        self.assertTrue(set_cypher.rstrip().endswith('RETURN p'))

        # The read-back is a plain read -- it must not carry the SET.
        read_query = self.mock_db.execute.call_args.args[0]
        self.assertIn('OPTIONAL MATCH', read_query)
        self.assertNotIn('SET p.', read_query)

    def test_patch_project_environments_uses_inline_create(self) -> None:
        """Env edges are re-created with inline props (not SET r = {map}).

        Some Apache AGE builds silently no-op a full-property
        ``SET r = {map}`` on a relationship, dropping every edge
        attribute. The update path deletes the old DEPLOYED_IN edges
        and re-creates them with inline properties, matching the
        create path, so edge attributes persist reliably.
        """
        existing = self._project_data(
            environments=[
                {
                    'slug': 'staging',
                    'name': 'Staging',
                    'id': 'env-1',
                    'created_at': '2026-01-01T00:00:00Z',
                    'updated_at': '2026-01-01T00:00:00Z',
                }
            ]
        )
        updated = self._project_data(name='Renamed API')

        self.mock_db.execute.side_effect = [
            [{'project': existing, 'outbound_count': 0, 'inbound_count': 0}],
            [{'slug': 'platform'}],
            [{'pt_slug': 'api-service', 'found': True}],
            [{'env_slug': 'staging', 'found': True}],
            [{'project': updated, 'outbound_count': 0, 'inbound_count': 0}],
        ]

        with (
            mock.patch('imbi.common.blueprints.get_model') as mock_get_model,
            mock.patch(
                'imbi.common.graph.parse_agtype', side_effect=lambda x: x
            ),
        ):
            mock_get_model.return_value = models.Project
            response = self.client.patch(
                f'/organizations/engineering/projects/{PROJECT_ID}',
                json=[
                    {'op': 'replace', 'path': '/name', 'value': 'Renamed API'},
                ],
            )

        self.assertEqual(response.status_code, 200)

        # The relationship changes run as their own batched statement,
        # separate from the property SET (AGE cannot rescan a SET that
        # ends up under a nested-loop join).
        statements = self.mock_db._execute_batch.call_args.args[0]
        update_query = next(
            stmt.cypher
            for stmt in statements
            if 'old_env:DEPLOYED_IN' in stmt.cypher
        )
        self.assertIn('CREATE (p)-[:DEPLOYED_IN', update_query)
        self.assertNotIn('MERGE (p)-[r:DEPLOYED_IN]->(e)', update_query)
        self.assertNotIn('SET r =', update_query)
        self.assertNotIn('SET p.', update_query)

    def test_patch_project_team_change(self) -> None:
        """Patch a project to change its team."""
        existing = self._project_data()
        updated = self._project_data(
            team={
                'name': 'Backend',
                'slug': 'backend',
                'organization': {
                    'name': 'Engineering',
                    'slug': 'engineering',
                },
            },
        )

        self.mock_db.execute.side_effect = [
            # fetch existing
            [{'project': existing, 'outbound_count': 0, 'inbound_count': 0}],
            # team_slug validation
            [{'slug': 'backend'}],
            # project type validation
            [{'pt_slug': 'api-service', 'found': True}],
            # SET update
            [{'project': updated, 'outbound_count': 0, 'inbound_count': 0}],
        ]

        with (
            mock.patch('imbi.common.blueprints.get_model') as mock_get_model,
            mock.patch(
                'imbi.common.graph.parse_agtype', side_effect=lambda x: x
            ),
        ):
            mock_get_model.return_value = models.Project

            response = self.client.patch(
                f'/organizations/engineering/projects/{PROJECT_ID}',
                json=[
                    {
                        'op': 'replace',
                        'path': '/team_slug',
                        'value': 'backend',
                    },
                ],
            )

        self.assertEqual(response.status_code, 200)

    def test_patch_project_team_and_type_use_merge(self) -> None:
        """OWNED_BY and TYPE edges use MERGE so retries cannot duplicate."""
        existing = self._project_data()
        updated = self._project_data(name='Renamed API')

        self.mock_db.execute.side_effect = [
            [{'project': existing, 'outbound_count': 0, 'inbound_count': 0}],
            [{'slug': 'backend'}],
            [{'pt_slug': 'worker', 'found': True}],
            [{'project': updated, 'outbound_count': 0, 'inbound_count': 0}],
        ]

        with (
            mock.patch('imbi.common.blueprints.get_model') as mock_get_model,
            mock.patch(
                'imbi.common.graph.parse_agtype', side_effect=lambda x: x
            ),
        ):
            mock_get_model.return_value = models.Project
            response = self.client.patch(
                f'/organizations/engineering/projects/{PROJECT_ID}',
                json=[
                    {
                        'op': 'replace',
                        'path': '/team_slug',
                        'value': 'backend',
                    },
                    {
                        'op': 'replace',
                        'path': '/project_type_slugs',
                        'value': ['worker'],
                    },
                ],
            )

        self.assertEqual(response.status_code, 200)

        statements = self.mock_db._execute_batch.call_args.args[0]
        update_query = next(
            stmt.cypher
            for stmt in statements
            if 'old_own:OWNED_BY' in stmt.cypher
        )
        self.assertIn('MERGE (p)-[:OWNED_BY]->(new_t)', update_query)
        self.assertNotIn('CREATE (p)-[:OWNED_BY]', update_query)
        self.assertIn('MERGE (p)-[:TYPE]->(new_pt)', update_query)
        self.assertNotIn('CREATE (p)-[:TYPE]', update_query)

    def test_patch_project_invalid_team(self) -> None:
        """Patch with a non-existent team slug returns 422."""
        existing = self._project_data()

        self.mock_db.execute.side_effect = [
            [{'project': existing, 'outbound_count': 0, 'inbound_count': 0}],
            # team_slug validation: not found
            [],
        ]

        with (
            mock.patch('imbi.common.blueprints.get_model') as mock_get_model,
            mock.patch(
                'imbi.common.graph.parse_agtype', side_effect=lambda x: x
            ),
        ):
            mock_get_model.return_value = models.Project

            response = self.client.patch(
                f'/organizations/engineering/projects/{PROJECT_ID}',
                json=[
                    {
                        'op': 'replace',
                        'path': '/team_slug',
                        'value': 'nonexistent',
                    },
                ],
            )

        self.assertEqual(response.status_code, 422)
        self.assertIn('not found', response.json()['detail'])

    def test_patch_project_invalid_type_slugs(self) -> None:
        """Patch with invalid project type slugs returns 422."""
        existing = self._project_data()

        self.mock_db.execute.side_effect = [
            [{'project': existing, 'outbound_count': 0, 'inbound_count': 0}],
            # team_slug validation
            [{'slug': 'platform'}],
            # project type validation: slug not found
            [{'pt_slug': 'nonexistent', 'found': False}],
        ]

        with (
            mock.patch('imbi.common.blueprints.get_model') as mock_get_model,
            mock.patch(
                'imbi.common.graph.parse_agtype', side_effect=lambda x: x
            ),
        ):
            mock_get_model.return_value = models.Project

            response = self.client.patch(
                f'/organizations/engineering/projects/{PROJECT_ID}',
                json=[
                    {
                        'op': 'replace',
                        'path': '/project_type_slugs',
                        'value': ['nonexistent'],
                    },
                ],
            )

        self.assertEqual(response.status_code, 422)
        self.assertIn('not found', response.json()['detail'])

    def test_patch_project_slug_conflict(self) -> None:
        """Patch that triggers slug conflict returns 409."""
        existing = self._project_data()

        self.mock_db.execute.side_effect = [
            [{'project': existing, 'outbound_count': 0, 'inbound_count': 0}],
            [{'slug': 'platform'}],
            [{'pt_slug': 'api-service', 'found': True}],
            psycopg.errors.UniqueViolation(
                'Project with slug "conflicting-slug" already exists'
            ),
        ]

        with (
            mock.patch('imbi.common.blueprints.get_model') as mock_get_model,
            mock.patch(
                'imbi.common.graph.parse_agtype', side_effect=lambda x: x
            ),
        ):
            mock_get_model.return_value = models.Project

            response = self.client.patch(
                f'/organizations/engineering/projects/{PROJECT_ID}',
                json=[
                    {
                        'op': 'replace',
                        'path': '/slug',
                        'value': 'conflicting-slug',
                    },
                ],
            )

        self.assertEqual(response.status_code, 409)
        self.assertIn('already exists', response.json()['detail'])

    def test_patch_project_retries_age_entity_update_error(self) -> None:
        """AGE 'Entity failed to be updated' is retried, eventually
        succeeds."""
        existing = self._project_data()
        updated_row = {
            'project': existing,
            'outbound_count': 0,
            'inbound_count': 0,
        }
        self.mock_db.execute.side_effect = [
            [{'project': existing, 'outbound_count': 0, 'inbound_count': 0}],
            [{'slug': 'platform'}],
            [{'pt_slug': 'api-service', 'found': True}],
            psycopg.errors.InternalError('Entity failed to be updated: 3'),
            [updated_row],  # retry succeeds
        ]

        with (
            mock.patch('imbi.api.endpoints.projects.asyncio.sleep'),
            mock.patch('imbi.common.blueprints.get_model') as mock_get_model,
            mock.patch(
                'imbi.common.graph.parse_agtype', side_effect=lambda x: x
            ),
        ):
            mock_get_model.return_value = models.Project

            response = self.client.patch(
                f'/organizations/engineering/projects/{PROJECT_ID}',
                json=[{'op': 'replace', 'path': '/name', 'value': 'Updated'}],
            )

        self.assertEqual(response.status_code, 200)

    def test_patch_project_age_update_error_exhausted(self) -> None:
        """AGE 'Entity failed to be updated' that persists is raised after
        three attempts."""
        existing = self._project_data()
        self.mock_db.execute.side_effect = [
            [{'project': existing, 'outbound_count': 0, 'inbound_count': 0}],
            [{'slug': 'platform'}],
            [{'pt_slug': 'api-service', 'found': True}],
            psycopg.errors.InternalError('Entity failed to be updated: 3'),
            psycopg.errors.InternalError('Entity failed to be updated: 3'),
            psycopg.errors.InternalError('Entity failed to be updated: 3'),
        ]

        mock_sleep = mock.AsyncMock()
        with (
            mock.patch(
                'imbi.api.endpoints.projects.asyncio',
                wraps=asyncio,
                sleep=mock_sleep,
            ),
            mock.patch('imbi.common.blueprints.get_model') as mock_get_model,
            mock.patch(
                'imbi.common.graph.parse_agtype', side_effect=lambda x: x
            ),
            self.assertRaises(psycopg.errors.InternalError),
        ):
            mock_get_model.return_value = models.Project
            self.client.patch(
                f'/organizations/engineering/projects/{PROJECT_ID}',
                json=[{'op': 'replace', 'path': '/name', 'value': 'Updated'}],
            )

        self.assertEqual(self.mock_db.execute.call_count, 6)
        self.assertEqual(mock_sleep.await_count, 2)

    def test_patch_project_other_internal_error_not_retried(self) -> None:
        """Non-AGE InternalError propagates without retry."""
        existing = self._project_data()
        self.mock_db.execute.side_effect = [
            [{'project': existing, 'outbound_count': 0, 'inbound_count': 0}],
            [{'slug': 'platform'}],
            [{'pt_slug': 'api-service', 'found': True}],
            psycopg.errors.InternalError('some other error'),
        ]

        with (
            mock.patch('imbi.common.blueprints.get_model') as mock_get_model,
            mock.patch(
                'imbi.common.graph.parse_agtype', side_effect=lambda x: x
            ),
            self.assertRaises(psycopg.errors.InternalError),
        ):
            mock_get_model.return_value = models.Project
            self.client.patch(
                f'/organizations/engineering/projects/{PROJECT_ID}',
                json=[{'op': 'replace', 'path': '/name', 'value': 'Updated'}],
            )

    def test_patch_project_concurrent_delete(self) -> None:
        """Patch when update query returns empty returns 404."""
        existing = self._project_data()

        self.mock_db.execute.side_effect = [
            [{'project': existing, 'outbound_count': 0, 'inbound_count': 0}],
            [{'slug': 'platform'}],
            [{'pt_slug': 'api-service', 'found': True}],
            [],  # update returns no rows
        ]

        with (
            mock.patch('imbi.common.blueprints.get_model') as mock_get_model,
            mock.patch(
                'imbi.common.graph.parse_agtype', side_effect=lambda x: x
            ),
        ):
            mock_get_model.return_value = models.Project

            response = self.client.patch(
                f'/organizations/engineering/projects/{PROJECT_ID}',
                json=[
                    {'op': 'replace', 'path': '/name', 'value': 'Updated'},
                ],
            )

        self.assertEqual(response.status_code, 404)
        self.assertIn('not found', response.json()['detail'])

    # -- Delete --------------------------------------------------------

    def test_delete_success(self) -> None:
        """Test deleting a project."""
        self.mock_db.execute.return_value = [{'org_id': 'org-1'}]

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.delete(
                f'/organizations/engineering/projects/{PROJECT_ID}',
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'lifecycle_results': []})
        # A deleted project must not linger in search results.
        self.mock_db.delete_node_embeddings.assert_awaited_once_with(
            'Project', PROJECT_ID
        )
        self.secret_store.remove_project.assert_awaited_once_with(
            'org-1', PROJECT_ID, 'admin@example.com'
        )
        self.delete_attached.assert_awaited_once()

    def test_delete_succeeds_when_grant_cleanup_raises(self) -> None:
        """A grant cleanup failure must not turn the delete into a 500."""
        self.mock_db.execute.return_value = [{'org_id': 'org-1'}]
        self.secret_store.remove_project.side_effect = RuntimeError('down')

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.delete(
                f'/organizations/engineering/projects/{PROJECT_ID}',
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'lifecycle_results': []})

    def test_delete_not_found(self) -> None:
        """Test deleting nonexistent project."""
        self.mock_db.execute.return_value = []

        response = self.client.delete(
            '/organizations/engineering/projects/nonexistent',
        )

        self.assertEqual(response.status_code, 404)
        self.assertIn('not found', response.json()['detail'])
        self.mock_db.delete_node_embeddings.assert_not_awaited()
        self.secret_store.remove_project.assert_not_awaited()

    def test_delete_succeeds_when_snapshot_raises(self) -> None:
        """A lifecycle snapshot failure must not abort the delete.

        ``build_lifecycle_context_bundle`` /
        ``resolve_all_capabilities`` run before the ``DETACH DELETE``;
        a transient failure there must be logged, the delete must still
        proceed, and dispatch must be skipped (no complete snapshot).
        """
        self.mock_db.execute.return_value = [{'org_id': 'org-1'}]

        with (
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
            mock.patch(
                'imbi.api.endpoints.projects.build_lifecycle_context_bundle',
                new=mock.AsyncMock(side_effect=RuntimeError('boom')),
            ),
            mock.patch(
                'imbi.api.endpoints.projects.dispatch_lifecycle',
                new=mock.AsyncMock(return_value=[]),
            ) as mock_dispatch,
        ):
            response = self.client.delete(
                f'/organizations/engineering/projects/{PROJECT_ID}',
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'lifecycle_results': []})
        mock_dispatch.assert_not_awaited()

    # -- Archive -------------------------------------------------------

    def _archived_write_params(self) -> dict[str, typing.Any]:
        """Params of the statement that wrote the archived state.

        The write and the read-back are separate statements, so the
        last ``execute`` call is the read.
        """
        return next(
            call.args[1]
            for call in self.mock_db.execute.call_args_list
            if 'SET p.archived' in call.args[0]
        )

    def _seed_archive(self, unlinked: tuple[str, ...] = ()) -> None:
        """Answer the archive statements; *unlinked* are edge sources."""
        archived = self._project_data(
            archived=True,
            archived_at='2026-05-11T20:00:00Z',
        )

        def execute(
            query: str, *_args: typing.Any, **_kwargs: typing.Any
        ) -> list[dict[str, typing.Any]]:
            if 'DELETE r' in query:
                return [{'source_id': s} for s in unlinked]
            return [
                {
                    'project': archived,
                    'outbound_count': 0,
                    'inbound_count': 0,
                },
            ]

        self.mock_db.execute.side_effect = execute

    def test_archive_unlinks_dependencies(self) -> None:
        """Archiving drops every dependency edge and re-scores sources."""
        # Two edges have the archived project as source; one has
        # another project as source.
        self._seed_archive(unlinked=(PROJECT_ID, PROJECT_ID, 'dependent1'))

        with (
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
            mock.patch(
                'imbi.api.endpoints.projects.dispatch_lifecycle',
                new=mock.AsyncMock(return_value=[]),
            ) as mock_dispatch,
            mock.patch(
                'imbi.api.endpoints.projects.score_queue'
                '.condition_policies_exist',
                new=mock.AsyncMock(return_value=True),
            ),
            mock.patch(
                'imbi.api.endpoints.projects.score_queue'
                '.enqueue_recompute_bulk',
                new=mock.AsyncMock(return_value=2),
            ) as mock_enqueue,
        ):
            response = self.client.post(
                f'/organizations/engineering/projects/{PROJECT_ID}/archive',
            )

        self.assertEqual(response.status_code, 200)
        dispatched = [
            (c.args[1], c.args[3]) for c in mock_dispatch.await_args_list
        ]
        self.assertEqual(
            dispatched,
            [
                (PROJECT_ID, 'dependencies_changed'),
                (PROJECT_ID, 'archived'),
            ],
        )
        mock_enqueue.assert_awaited_once()
        self.assertEqual(
            mock_enqueue.await_args.args[1:],
            ([PROJECT_ID, 'dependent1'], 'dependency_change'),
        )

    def test_archive_success(self) -> None:
        """Archiving a project marks it archived and returns it."""
        self._seed_archive()

        with (
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
            mock.patch(
                'imbi.api.endpoints.projects.dispatch_lifecycle',
                new=mock.AsyncMock(return_value=[]),
            ) as mock_dispatch,
        ):
            response = self.client.post(
                f'/organizations/engineering/projects/{PROJECT_ID}/archive',
            )

        self.assertEqual(response.status_code, 200)
        mock_dispatch.assert_awaited_once()
        data = response.json()
        self.assertTrue(data['archived'])
        self.assertEqual(data['archived_at'], '2026-05-11T20:00:00Z')
        self.assertEqual(data['lifecycle_results'], [])
        write_params = self._archived_write_params()
        self.assertIs(write_params['archived'], True)
        self.assertIsNotNone(write_params['archived_at'])

    def test_archive_not_found(self) -> None:
        """Archiving a missing project returns 404."""
        self.mock_db.execute.return_value = []

        response = self.client.post(
            '/organizations/engineering/projects/nonexistent/archive',
        )

        self.assertEqual(response.status_code, 404)
        self.assertIn('not found', response.json()['detail'])
        # A project outside the organization never reaches the plugins.
        self._access_check.assert_not_awaited()

    def test_archive_refused_by_remote_writes_nothing(self) -> None:
        """A remote refusal returns 403 before any graph write."""
        self.mock_db.execute.return_value = [{'id': PROJECT_ID}]
        self._access_check.side_effect = fastapi.HTTPException(
            status_code=403, detail='You need admin access'
        )

        for action in ('archive', 'unarchive'):
            response = self.client.post(
                f'/organizations/engineering/projects/{PROJECT_ID}/{action}',
            )
            self.assertEqual(response.status_code, 403)
            self.assertEqual(
                response.json()['detail'], 'You need admin access'
            )
        self.assertFalse(
            any(
                'SET p.archived' in call.args[0]
                for call in self.mock_db.execute.call_args_list
            )
        )

    def test_archive_succeeds_when_dispatch_raises(self) -> None:
        """Dispatch failure must not poison a committed archive."""
        self._seed_archive()

        with (
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
            mock.patch(
                'imbi.api.endpoints.projects.dispatch_lifecycle',
                new=mock.AsyncMock(side_effect=RuntimeError('boom')),
            ) as mock_dispatch,
        ):
            response = self.client.post(
                f'/organizations/engineering/projects/{PROJECT_ID}/archive',
            )

        self.assertEqual(response.status_code, 200)
        mock_dispatch.assert_awaited_once()
        self.assertEqual(response.json()['lifecycle_results'], [])

    def test_unarchive_success(self) -> None:
        """Unarchiving a project clears archived state."""
        restored = self._project_data(
            archived=False,
            archived_at=None,
        )
        self.mock_db.execute.return_value = [
            {
                'project': restored,
                'outbound_count': 0,
                'inbound_count': 0,
            },
        ]

        with (
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
            mock.patch(
                'imbi.api.endpoints.projects.dispatch_lifecycle',
                new=mock.AsyncMock(return_value=[]),
            ) as mock_dispatch,
        ):
            response = self.client.post(
                f'/organizations/engineering/projects/{PROJECT_ID}/unarchive',
            )

        self.assertEqual(response.status_code, 200)
        mock_dispatch.assert_awaited_once()
        data = response.json()
        self.assertFalse(data['archived'])
        self.assertIsNone(data['archived_at'])
        self.assertEqual(data['lifecycle_results'], [])
        write_params = self._archived_write_params()
        self.assertIs(write_params['archived'], False)
        self.assertIsNone(write_params['archived_at'])
        # Unarchive never touches dependency edges.
        self.assertFalse(
            any(
                'DELETE r' in call.args[0]
                for call in self.mock_db.execute.call_args_list
            )
        )

    def test_unarchive_not_found(self) -> None:
        """Unarchiving a missing project returns 404."""
        self.mock_db.execute.return_value = []

        response = self.client.post(
            '/organizations/engineering/projects/nonexistent/unarchive',
        )

        self.assertEqual(response.status_code, 404)
        self.assertIn('not found', response.json()['detail'])

    def test_unarchive_succeeds_when_dispatch_raises(self) -> None:
        """Dispatch failure must not poison a committed unarchive."""
        restored = self._project_data(
            archived=False,
            archived_at=None,
        )
        self.mock_db.execute.return_value = [
            {
                'project': restored,
                'outbound_count': 0,
                'inbound_count': 0,
            },
        ]

        with (
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
            mock.patch(
                'imbi.api.endpoints.projects.dispatch_lifecycle',
                new=mock.AsyncMock(side_effect=RuntimeError('boom')),
            ) as mock_dispatch,
        ):
            response = self.client.post(
                f'/organizations/engineering/projects/{PROJECT_ID}/unarchive',
            )

        self.assertEqual(response.status_code, 200)
        mock_dispatch.assert_awaited_once()
        self.assertEqual(response.json()['lifecycle_results'], [])

    def test_list_excludes_archived_by_default(self) -> None:
        """List query filters out archived projects by default."""
        self.mock_db.execute.return_value = []

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            self.client.get('/organizations/engineering/projects/')

        query = self.mock_db.execute.call_args.args[0]
        self.assertIn('coalesce(p.archived, false) = false', query)

    def test_list_include_archived(self) -> None:
        """``include_archived=true`` drops the archive filter."""
        self.mock_db.execute.return_value = []

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            self.client.get(
                '/organizations/engineering/projects/?include_archived=true',
            )

        query = self.mock_db.execute.call_args.args[0]
        self.assertNotIn('coalesce(p.archived, false)', query)

    def test_list_by_team(self) -> None:
        """``team`` (repeatable) filters on the owning team's slug."""
        self.mock_db.execute.return_value = []

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            self.client.get(
                '/organizations/engineering/projects/?team=a&team=b',
            )

        query, params = self.mock_db.execute.call_args.args[:2]
        self.assertIn(
            'WHERE coalesce(p.archived, false) = false'
            ' AND owner.slug IN {teams}',
            query,
        )
        self.assertEqual(['a', 'b'], params['teams'])

    def test_list_by_team_with_archived(self) -> None:
        self.mock_db.execute.return_value = []

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            self.client.get(
                '/organizations/engineering/projects/'
                '?team=a&include_archived=true',
            )

        query = self.mock_db.execute.call_args.args[0]
        self.assertIn('WHERE owner.slug IN {teams}', query)

    def test_list_releases_false_skips_current_releases(self) -> None:
        """``releases=false`` skips the slow current-releases read."""
        from imbi.api.endpoints import projects as endpoint

        self.mock_db.execute.return_value = [
            {
                'project': {
                    'id': PROJECT_ID,
                    'name': 'My API',
                    'slug': 'my-api',
                    'archived': False,
                    'team': {'name': 'Platform', 'slug': 'platform'},
                    'project_types': [],
                    'environments': [],
                },
            },
        ]
        current = mock.AsyncMock(
            return_value=endpoint.CurrentReleaseState({}, {})
        )
        with (
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
            mock.patch.object(endpoint, '_fetch_current_releases', current),
        ):
            skipped = self.client.get(
                '/organizations/engineering/projects/?slim=true&releases=false'
            )
            current.assert_not_awaited()
            self.client.get('/organizations/engineering/projects/?slim=true')
            current.assert_awaited_once()

        self.assertEqual(skipped.status_code, 200, skipped.text)
        self.assertEqual({}, skipped.json()[0]['current_releases'])

    # -- EXISTS_IN service filtering -----------------------------------

    def test_list_by_service_returns_matching_projects(self) -> None:
        """``integration_slug`` + ``identifier`` restrict to the
        EXISTS_IN edge carrying that external identifier."""
        self.mock_db.execute.return_value = [
            {
                'project': self._project_data(),
                'outbound_count': 0,
                'inbound_count': 0,
            },
        ]

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.get(
                '/organizations/engineering/projects/'
                '?integration_slug=github&identifier=octo/api',
            )

        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]['slug'], 'my-api')

        # The list query is the first execute call; later calls fetch
        # release/PR data once a project row comes back.
        query = self.mock_db.execute.call_args_list[0].args[0]
        params = self.mock_db.execute.call_args_list[0].args[1]
        self.assertIn('-[ei:EXISTS_IN]->', query)
        self.assertIn('Integration {{slug: {integration_slug}}}', query)
        self.assertIn('-[:BELONGS_TO]->(o)', query)
        self.assertIn('WHERE ei.identifier = {identifier}', query)
        self.assertEqual(params['integration_slug'], 'github')
        self.assertEqual(params['identifier'], 'octo/api')

    def test_list_by_service_slug_only_omits_identifier(self) -> None:
        """``integration_slug`` alone matches every project in
        the service without an identifier predicate."""
        self.mock_db.execute.return_value = []

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.get(
                '/organizations/engineering/projects/?integration_slug=github',
            )

        self.assertEqual(response.status_code, 200)
        query = self.mock_db.execute.call_args.args[0]
        params = self.mock_db.execute.call_args.args[1]
        self.assertIn('-[ei:EXISTS_IN]->', query)
        self.assertNotIn('WHERE ei.identifier', query)
        self.assertEqual(params['integration_slug'], 'github')
        self.assertIsNone(params['identifier'])

    def test_list_by_project_id(self) -> None:
        """``project_id`` narrows the list to one project, so a project
        page reads the list's drift fields (#488)."""
        self.mock_db.execute.return_value = []

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.get(
                '/organizations/engineering/projects/?slim=true&project_id=p1',
            )

        self.assertEqual(response.status_code, 200)
        query = self.mock_db.execute.call_args.args[0]
        params = self.mock_db.execute.call_args.args[1]
        self.assertIn('MATCH (p:Project {{id: {project_id}}})', query)
        self.assertEqual(params['project_id'], 'p1')

    def test_list_identifier_without_service_rejected(self) -> None:
        """``identifier`` is meaningless without a service slug."""
        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.get(
                '/organizations/engineering/projects/?identifier=octo/api',
            )

        self.assertEqual(response.status_code, 422)
        self.assertIn('integration_slug', response.json()['detail'])
        self.mock_db.execute.assert_not_called()

    def test_list_unknown_service_returns_empty(self) -> None:
        """An unknown service slug matches nothing (no 404, no extra
        lookup query)."""
        self.mock_db.execute.return_value = []

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.get(
                '/organizations/engineering/projects/'
                '?integration_slug=does-not-exist',
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [])
        self.assertEqual(self.mock_db.execute.call_count, 1)

    # -- Attribute filtering -------------------------------------------

    def _framework_blueprint(self) -> models.Blueprint:
        return models.Blueprint(
            name='API Facts',
            slug='apis-facts',
            type='Project',
            json_schema=models.Schema.model_validate(
                {
                    'type': 'object',
                    'properties': {
                        'framework': {
                            'type': 'string',
                            'enum': ['FastAPI', 'http-service-lib'],
                        },
                        'deprecated': {'type': 'boolean'},
                        'coverage': {'type': 'number'},
                        'replica_count': {'type': 'integer'},
                    },
                }
            ),
        )

    def _list_with_filter(self, query_string: str) -> typing.Any:
        self.mock_db.match.return_value = [self._framework_blueprint()]
        self.mock_db.execute.return_value = []
        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            return self.client.get(
                f'/organizations/engineering/projects/?{query_string}',
            )

    def test_filter_ne_excludes_unset(self) -> None:
        """``ne`` builds a plain inequality (unset rows excluded)."""
        response = self._list_with_filter(
            'filter=framework:ne:http-service-lib'
        )
        self.assertEqual(response.status_code, 200)
        query = self.mock_db.execute.call_args.args[0]
        params = self.mock_db.execute.call_args.args[1]
        self.assertIn('p.framework <> {f0_0}', query)
        self.assertNotIn('IS NULL', query)
        self.assertEqual(params['f0_0'], 'http-service-lib')

    def test_filter_eq_builds_equality(self) -> None:
        response = self._list_with_filter('filter=framework:eq:FastAPI')
        self.assertEqual(response.status_code, 200)
        query = self.mock_db.execute.call_args.args[0]
        self.assertIn('p.framework = {f0_0}', query)

    def test_filter_exists(self) -> None:
        response = self._list_with_filter('filter=framework:exists')
        self.assertEqual(response.status_code, 200)
        query = self.mock_db.execute.call_args.args[0]
        self.assertIn('p.framework IS NOT NULL', query)

    def test_filter_not_in_uses_and_of_inequalities(self) -> None:
        response = self._list_with_filter(
            'filter=framework:not_in:FastAPI,http-service-lib'
        )
        self.assertEqual(response.status_code, 200)
        query = self.mock_db.execute.call_args.args[0]
        self.assertIn(
            '(p.framework <> {f0_0} AND p.framework <> {f0_1})', query
        )

    def test_filter_core_fields(self) -> None:
        """``slug`` and ``name`` are filterable without a blueprint."""
        response = self._list_with_filter(
            'filter=slug:eq:my-api&filter=name:in:My API,Other'
        )
        self.assertEqual(response.status_code, 200)
        query = self.mock_db.execute.call_args.args[0]
        params = self.mock_db.execute.call_args.args[1]
        self.assertIn('p.slug = {f0_0}', query)
        self.assertIn('(p.name = {f1_0} OR p.name = {f1_1})', query)
        self.assertEqual(params['f0_0'], 'my-api')
        self.assertEqual(params['f1_1'], 'Other')

    def test_filter_blueprint_type_kept_for_core_field(self) -> None:
        """A blueprint type for ``name`` is not replaced by the core one."""
        blueprint = self._framework_blueprint()
        blueprint.json_schema.properties['name'] = (
            models.Schema.model_validate({'type': 'boolean'})
        )
        self.mock_db.match.return_value = [blueprint]
        self.mock_db.execute.return_value = []
        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.get(
                '/organizations/engineering/projects/?filter=name:eq:maybe',
            )
        self.assertEqual(response.status_code, 400)

    def test_filter_unknown_field_rejected(self) -> None:
        response = self._list_with_filter('filter=bogus:eq:x')
        self.assertEqual(response.status_code, 400)
        self.assertIn('not filterable', response.json()['detail'])

    def test_filter_unknown_operator_rejected(self) -> None:
        response = self._list_with_filter('filter=framework:like:x')
        self.assertEqual(response.status_code, 400)
        self.assertIn('Unknown filter operator', response.json()['detail'])

    def test_filter_malformed_rejected(self) -> None:
        response = self._list_with_filter('filter=framework')
        self.assertEqual(response.status_code, 400)

    def test_filter_exists_with_value_rejected(self) -> None:
        response = self._list_with_filter('filter=framework:exists:x')
        self.assertEqual(response.status_code, 400)
        self.assertIn('does not accept a value', response.json()['detail'])

    def test_filter_eq_without_value_rejected(self) -> None:
        response = self._list_with_filter('filter=framework:eq')
        self.assertEqual(response.status_code, 400)
        self.assertIn('requires a value', response.json()['detail'])

    def test_filter_ne_without_value_rejected(self) -> None:
        response = self._list_with_filter('filter=framework:ne')
        self.assertEqual(response.status_code, 400)
        self.assertIn('requires a value', response.json()['detail'])

    def test_filter_boolean_value_bound_as_boolean(self) -> None:
        """Boolean attributes bind ``true``/``false``, not strings."""
        response = self._list_with_filter('filter=deprecated:eq:true')
        self.assertEqual(response.status_code, 200)
        params = self.mock_db.execute.call_args.args[1]
        self.assertIs(params['f0_0'], True)

        response = self._list_with_filter('filter=deprecated:ne:false')
        self.assertEqual(response.status_code, 200)
        params = self.mock_db.execute.call_args.args[1]
        self.assertIs(params['f0_0'], False)

    def test_filter_boolean_invalid_value_rejected(self) -> None:
        response = self._list_with_filter('filter=deprecated:eq:maybe')
        self.assertEqual(response.status_code, 400)
        self.assertIn('true/false', response.json()['detail'])

    def test_filter_number_value_bound_as_number(self) -> None:
        """Number attributes bind ints/floats, not strings."""
        response = self._list_with_filter('filter=coverage:eq:97.5')
        self.assertEqual(response.status_code, 200)
        params = self.mock_db.execute.call_args.args[1]
        self.assertEqual(params['f0_0'], 97.5)
        self.assertIsInstance(params['f0_0'], float)

        response = self._list_with_filter('filter=coverage:eq:100')
        self.assertEqual(response.status_code, 200)
        params = self.mock_db.execute.call_args.args[1]
        self.assertEqual(params['f0_0'], 100)
        self.assertIsInstance(params['f0_0'], int)

    def test_filter_integer_in_values_coerced(self) -> None:
        """Each value in an ``in`` list is coerced independently."""
        response = self._list_with_filter('filter=replica_count:in:1,2,3')
        self.assertEqual(response.status_code, 200)
        params = self.mock_db.execute.call_args.args[1]
        self.assertEqual(
            [params['f0_0'], params['f0_1'], params['f0_2']], [1, 2, 3]
        )

    def test_filter_number_invalid_value_rejected(self) -> None:
        response = self._list_with_filter('filter=coverage:eq:lots')
        self.assertEqual(response.status_code, 400)
        self.assertIn('numeric', response.json()['detail'])

    def test_filter_integer_fractional_value_rejected(self) -> None:
        response = self._list_with_filter('filter=replica_count:eq:1.5')
        self.assertEqual(response.status_code, 400)
        self.assertIn('integer', response.json()['detail'])

    def test_filter_number_non_finite_values_rejected(self) -> None:
        """agtype has no NaN/Infinity literal, so reject them."""
        for value in ('nan', 'inf', '-inf', 'Infinity'):
            with self.subTest(value=value):
                response = self._list_with_filter(
                    f'filter=coverage:eq:{value}'
                )
                self.assertEqual(response.status_code, 400)
                self.assertIn('finite', response.json()['detail'])

    def test_filter_string_value_unchanged(self) -> None:
        """String attributes still bind the raw string."""
        response = self._list_with_filter('filter=framework:eq:FastAPI')
        self.assertEqual(response.status_code, 200)
        params = self.mock_db.execute.call_args.args[1]
        self.assertEqual(params['f0_0'], 'FastAPI')

    # -- Lifecycle dispatch wiring ------------------------------------

    def test_create_dispatches_lifecycle_created(self) -> None:
        """``create_project`` fans out a ``created`` lifecycle event."""
        record = self._project_data()
        self.mock_db.execute.side_effect = [
            [{'pt_slug': 'api-service', 'found': True}],
            [
                {
                    'project': record,
                    'outbound_count': 0,
                    'inbound_count': 0,
                },
            ],
        ]
        # The setUp patcher is registered via addCleanup; nest a new
        # ``mock.patch`` on the same target so its return value wins for
        # the duration of this test without double-stopping the cleanup.
        with (
            mock.patch(
                'imbi.common.blueprints.get_model',
            ) as mock_get_model,
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
            mock.patch(
                'imbi.api.endpoints.projects.nanoid.generate',
                return_value=PROJECT_ID,
            ),
            mock.patch(
                'imbi.api.endpoints.projects.dispatch_lifecycle',
                new=mock.AsyncMock(return_value=[]),
            ) as mock_dispatch,
        ):
            mock_get_model.return_value = models.Project
            response = self.client.post(
                '/organizations/engineering/projects/',
                json={
                    'name': 'My API',
                    'slug': 'my-api',
                    'description': 'An example API',
                    'team_slug': 'platform',
                    'project_type_slugs': ['api-service'],
                },
            )

        self.assertEqual(response.status_code, 201)
        mock_dispatch.assert_awaited_once()
        call = mock_dispatch.await_args
        self.assertEqual(call.args[3], 'created')
        self.assertEqual(call.kwargs['project_name'], 'My API')
        self.assertEqual(call.kwargs['project_description'], 'An example API')

    def test_patch_dispatches_lifecycle_on_slug_change(self) -> None:
        """Slug change passes ``previous_project_slug`` to dispatch."""
        existing = self._project_data()
        updated = self._project_data(slug='my-api-v2')
        self.mock_db.execute.side_effect = [
            [
                {
                    'project': existing,
                    'outbound_count': 0,
                    'inbound_count': 0,
                },
            ],
            [{'slug': 'platform'}],
            [{'pt_slug': 'api-service', 'found': True}],
            [
                {
                    'project': updated,
                    'outbound_count': 0,
                    'inbound_count': 0,
                },
            ],
        ]
        # Nest a fresh ``dispatch_lifecycle`` patch over the setUp one --
        # the inner mock.patch wins for the duration of the with-block
        # and addCleanup handles teardown of the outer patcher.
        with (
            mock.patch(
                'imbi.common.blueprints.get_model',
            ) as mock_get_model,
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
            mock.patch(
                'imbi.api.endpoints.projects.dispatch_lifecycle',
                new=mock.AsyncMock(return_value=[]),
            ) as mock_dispatch,
        ):
            mock_get_model.return_value = models.Project
            response = self.client.patch(
                f'/organizations/engineering/projects/{PROJECT_ID}',
                json=[
                    {
                        'op': 'replace',
                        'path': '/slug',
                        'value': 'my-api-v2',
                    },
                ],
            )

        self.assertEqual(response.status_code, 200)
        mock_dispatch.assert_awaited_once()
        call = mock_dispatch.await_args
        self.assertEqual(call.args[3], 'updated')
        self.assertEqual(call.kwargs['previous_project_slug'], 'my-api')

    def test_patch_dispatches_relocated_when_transfer_repository_set(
        self,
    ) -> None:
        """``?transfer_repository=true`` + type change → relocate dispatch.

        Asserts the dispatcher is called with ``event='relocated'`` and
        the previous types are carried through so plugins can decide
        between transfer and no-op.  The ``updated`` dispatch path is
        not exercised here (slug/description are unchanged), so the
        single dispatch await is the relocate call.
        """
        existing = self._project_data()
        updated = self._project_data(
            project_types=[
                {
                    'name': 'Worker',
                    'slug': 'worker',
                    'organization': {
                        'name': 'Engineering',
                        'slug': 'engineering',
                    },
                },
            ],
        )
        self.mock_db.execute.side_effect = [
            [{'project': existing, 'outbound_count': 0, 'inbound_count': 0}],
            [{'slug': 'platform'}],
            [{'pt_slug': 'worker', 'found': True}],
            [{'project': updated, 'outbound_count': 0, 'inbound_count': 0}],
        ]
        self._dispatch_patcher.stop()
        with (
            mock.patch('imbi.common.blueprints.get_model') as mock_get_model,
            mock.patch(
                'imbi.common.graph.parse_agtype', side_effect=lambda x: x
            ),
            mock.patch(
                'imbi.api.endpoints.projects.dispatch_lifecycle',
                new=mock.AsyncMock(return_value=[]),
            ) as mock_dispatch,
        ):
            mock_get_model.return_value = models.Project
            response = self.client.patch(
                f'/organizations/engineering/projects/{PROJECT_ID}'
                '?transfer_repository=true',
                json=[
                    {
                        'op': 'replace',
                        'path': '/project_type_slugs',
                        'value': ['worker'],
                    },
                ],
            )

        self.assertEqual(response.status_code, 200)
        mock_dispatch.assert_awaited_once()
        call = mock_dispatch.await_args
        self.assertEqual(call.args[3], 'relocated')
        self.assertEqual(
            call.kwargs['previous_project_type_slugs'], ['api-service']
        )

    def test_patch_skips_relocate_without_transfer_repository_flag(
        self,
    ) -> None:
        """Default behaviour: type change alone never relocates.

        Without ``?transfer_repository=true`` a project-type swap is
        considered metadata-only -- plugins do not get a relocate
        event.  Guards against accidentally moving repos when an
        operator just retags a project.
        """
        existing = self._project_data()
        updated = self._project_data(
            project_types=[
                {
                    'name': 'Worker',
                    'slug': 'worker',
                    'organization': {
                        'name': 'Engineering',
                        'slug': 'engineering',
                    },
                },
            ],
        )
        self.mock_db.execute.side_effect = [
            [{'project': existing, 'outbound_count': 0, 'inbound_count': 0}],
            [{'slug': 'platform'}],
            [{'pt_slug': 'worker', 'found': True}],
            [{'project': updated, 'outbound_count': 0, 'inbound_count': 0}],
        ]
        self._dispatch_patcher.stop()
        with (
            mock.patch('imbi.common.blueprints.get_model') as mock_get_model,
            mock.patch(
                'imbi.common.graph.parse_agtype', side_effect=lambda x: x
            ),
            mock.patch(
                'imbi.api.endpoints.projects.dispatch_lifecycle',
                new=mock.AsyncMock(return_value=[]),
            ) as mock_dispatch,
        ):
            mock_get_model.return_value = models.Project
            response = self.client.patch(
                f'/organizations/engineering/projects/{PROJECT_ID}',
                json=[
                    {
                        'op': 'replace',
                        'path': '/project_type_slugs',
                        'value': ['worker'],
                    },
                ],
            )

        self.assertEqual(response.status_code, 200)
        mock_dispatch.assert_not_awaited()

    def test_patch_dispatches_relocated_on_team_change(self) -> None:
        """A team reassignment relocates, with no transfer flag needed.

        Team-keyed lifecycle plugins (e.g. PagerDuty) repoint on an
        owning-team change, so a bare ``/team_slug`` patch dispatches
        ``relocated`` carrying ``previous_team_slug`` -- and does so
        without ``?transfer_repository=true`` and without a type change.
        """
        existing = self._project_data()
        updated = self._project_data(
            team={
                'name': 'Backend',
                'slug': 'backend',
                'organization': {
                    'name': 'Engineering',
                    'slug': 'engineering',
                },
            },
        )
        self.mock_db.execute.side_effect = [
            [{'project': existing, 'outbound_count': 0, 'inbound_count': 0}],
            [{'slug': 'backend'}],
            [{'pt_slug': 'api-service', 'found': True}],
            [{'project': updated, 'outbound_count': 0, 'inbound_count': 0}],
        ]
        self._dispatch_patcher.stop()
        with (
            mock.patch('imbi.common.blueprints.get_model') as mock_get_model,
            mock.patch(
                'imbi.common.graph.parse_agtype', side_effect=lambda x: x
            ),
            mock.patch(
                'imbi.api.endpoints.projects.dispatch_lifecycle',
                new=mock.AsyncMock(return_value=[]),
            ) as mock_dispatch,
        ):
            mock_get_model.return_value = models.Project
            response = self.client.patch(
                f'/organizations/engineering/projects/{PROJECT_ID}',
                json=[
                    {
                        'op': 'replace',
                        'path': '/team_slug',
                        'value': 'backend',
                    },
                ],
            )

        self.assertEqual(response.status_code, 200)
        mock_dispatch.assert_awaited_once()
        call = mock_dispatch.await_args
        self.assertEqual(call.args[3], 'relocated')
        self.assertEqual(call.kwargs['previous_team_slug'], 'platform')

    def test_delete_with_delete_repository_false_skips_dispatch(
        self,
    ) -> None:
        """``delete_repository=false`` short-circuits the dispatch."""
        self.mock_db.execute.return_value = [{'org_id': 'org-1'}]
        # Nest fresh patches over the setUp ones -- the inner mock.patch
        # wins for the duration of the with-block; addCleanup handles
        # teardown of the outer patchers without a double-stop.
        with (
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
            mock.patch(
                'imbi.api.endpoints.projects.dispatch_lifecycle',
                new=mock.AsyncMock(return_value=[]),
            ) as mock_dispatch,
            mock.patch(
                'imbi.api.endpoints.projects.build_lifecycle_context_bundle',
                new=mock.AsyncMock(),
            ) as mock_bundle,
        ):
            response = self.client.delete(
                f'/organizations/engineering/projects/{PROJECT_ID}'
                '?delete_repository=false',
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'lifecycle_results': []})
        mock_dispatch.assert_not_awaited()
        mock_bundle.assert_not_awaited()

    def test_delete_resolves_bindings_before_delete(self) -> None:
        """Lifecycle bindings resolve *before* the DETACH DELETE.

        Regression for IMBI-3T: resolving the project's plugin bindings
        after the node was deleted raised ``LookupError`` -> a spurious
        "Project not found" logged from the dispatcher. The endpoint must
        resolve them first and hand the snapshot to ``dispatch_lifecycle``
        so no post-delete lookup happens.
        """
        from imbi.api.plugins.resolution import ResolvedCapability

        resolved = ResolvedCapability(
            integration_id='p-a',
            integration_slug='gh-a',
            plugin_slug='gh-a',
            kind='lifecycle',
            entry=mock.MagicMock(),
            capability_cls=lambda: mock.AsyncMock(),  # type: ignore[arg-type]
            integration={},
            integration_options={},
            capability_options={},
            encrypted_credentials={},
        )

        order: list[str] = []

        async def _resolve(
            *_a: typing.Any, **_k: typing.Any
        ) -> list[ResolvedCapability]:
            order.append('resolve')
            return [resolved]

        async def _delete(*_a: typing.Any, **_k: typing.Any) -> list[dict]:
            order.append('delete')
            return [{'org_id': 'org-1'}]

        self.mock_db.execute.side_effect = _delete

        with (
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
            mock.patch(
                'imbi.api.endpoints.projects.resolve_all_capabilities',
                new=mock.AsyncMock(side_effect=_resolve),
            ),
            mock.patch(
                'imbi.api.endpoints.projects.dispatch_lifecycle',
                new=mock.AsyncMock(return_value=[]),
            ) as mock_dispatch,
        ):
            response = self.client.delete(
                f'/organizations/engineering/projects/{PROJECT_ID}',
            )

        self.assertEqual(response.status_code, 200)
        # Bindings resolved before the DETACH DELETE ran.
        self.assertEqual(order, ['resolve', 'delete'])
        # ...and the pre-delete snapshot was handed to the dispatcher so
        # it never re-resolves against the deleted node.
        mock_dispatch.assert_awaited_once()
        self.assertEqual(
            mock_dispatch.await_args.kwargs['resolved_list'], [resolved]
        )

    def test_preview_returns_would_relocate_per_plugin(self) -> None:
        """``GET /lifecycle/preview`` fans out per plugin and flags diffs.

        Stubs ``resolve_all_capabilities`` with two capabilities whose
        handlers return different ``resolve_relocation_target`` outputs
        for the current vs hypothetical type set, and asserts the
        preview rows carry the expected ``would_relocate`` flags.
        """
        from imbi.api.plugins.resolution import ResolvedCapability
        from imbi.common.plugins.base import RelocationTarget

        self._bundle_patcher.stop()
        bundle_value = mock.MagicMock(
            project_slug='my-api',
            team_slug='platform',
            project_links={},
            project_type_slugs=['api-service'],
        )

        plugin_a_handler = mock.AsyncMock()
        plugin_a_handler.resolve_relocation_target.side_effect = [
            RelocationTarget(
                link_key='github-repository', identifier='apis/my-api'
            ),
            RelocationTarget(
                link_key='github-repository', identifier='workers/my-api'
            ),
        ]
        plugin_b_handler = mock.AsyncMock()
        plugin_b_handler.resolve_relocation_target.side_effect = [
            None,
            None,
        ]

        plugin_a = ResolvedCapability(
            integration_id='p-a',
            integration_slug='gh-a',
            plugin_slug='gh-a',
            kind='lifecycle',
            entry=mock.MagicMock(),
            capability_cls=lambda: plugin_a_handler,  # type: ignore[arg-type]
            integration={},
            integration_options={},
            capability_options={},
            encrypted_credentials={},
        )
        plugin_b = ResolvedCapability(
            integration_id='p-b',
            integration_slug='gh-b',
            plugin_slug='gh-b',
            kind='lifecycle',
            entry=mock.MagicMock(),
            capability_cls=lambda: plugin_b_handler,  # type: ignore[arg-type]
            integration={},
            integration_options={},
            capability_options={},
            encrypted_credentials={},
        )

        self.mock_db.execute.side_effect = [[{'id': PROJECT_ID}]]
        with (
            mock.patch(
                'imbi.api.endpoints.projects.build_lifecycle_context_bundle',
                new=mock.AsyncMock(return_value=bundle_value),
            ),
            mock.patch(
                'imbi.api.endpoints.projects.resolve_all_capabilities',
                new=mock.AsyncMock(return_value=[plugin_a, plugin_b]),
            ),
        ):
            response = self.client.get(
                f'/organizations/engineering/projects/{PROJECT_ID}'
                '/lifecycle/preview?project_type_slugs=worker',
            )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(len(body['previews']), 2)

        rows_by_plugin = {row['plugin_slug']: row for row in body['previews']}
        row_a = rows_by_plugin['gh-a']
        self.assertTrue(row_a['would_relocate'])
        self.assertEqual(row_a['current_target']['identifier'], 'apis/my-api')
        self.assertEqual(row_a['next_target']['identifier'], 'workers/my-api')
        row_b = rows_by_plugin['gh-b']
        self.assertFalse(row_b['would_relocate'])
        self.assertIsNone(row_b['current_target'])
        self.assertIsNone(row_b['next_target'])

    def test_preview_returns_empty_when_no_lifecycle_plugins(self) -> None:
        """No assigned lifecycle plugins → empty previews list."""
        self._bundle_patcher.stop()
        self.mock_db.execute.side_effect = [[{'id': PROJECT_ID}]]
        with (
            mock.patch(
                'imbi.api.endpoints.projects.build_lifecycle_context_bundle',
                new=mock.AsyncMock(
                    return_value=mock.MagicMock(
                        project_slug='my-api',
                        team_slug='platform',
                        project_links={},
                        project_type_slugs=['api-service'],
                    ),
                ),
            ),
            mock.patch(
                'imbi.api.endpoints.projects.resolve_all_capabilities',
                new=mock.AsyncMock(return_value=[]),
            ),
        ):
            response = self.client.get(
                f'/organizations/engineering/projects/{PROJECT_ID}'
                '/lifecycle/preview?project_type_slugs=worker',
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'previews': []})

    def test_preview_returns_404_when_project_missing(self) -> None:
        """Missing project → 404 instead of silently empty previews."""
        self._bundle_patcher.stop()
        self.mock_db.execute.side_effect = [[]]
        with (
            mock.patch(
                'imbi.api.endpoints.projects.build_lifecycle_context_bundle',
                new=mock.AsyncMock(),
            ) as mock_bundle,
            mock.patch(
                'imbi.api.endpoints.projects.resolve_all_capabilities',
                new=mock.AsyncMock(return_value=[]),
            ) as mock_resolve,
        ):
            response = self.client.get(
                f'/organizations/engineering/projects/{PROJECT_ID}'
                '/lifecycle/preview?project_type_slugs=worker',
            )

        self.assertEqual(response.status_code, 404)
        mock_bundle.assert_not_awaited()
        mock_resolve.assert_not_awaited()


class _RelationshipsTestBase(support.SharedAppTestCase):
    """Shared setup for relationship endpoint tests."""

    _permissions: typing.ClassVar[set[str]] = set()

    def setUp(self) -> None:
        from imbi.api.auth import permissions

        self.test_user = models.User(
            email='user@example.com',
            display_name='Test User',
            password_hash='$argon2id$hashed',
            is_active=True,
            is_admin=False,
            is_service_account=False,
            created_at=datetime.datetime.now(datetime.UTC),
        )
        self.auth_context = permissions.AuthContext(
            user=self.test_user,
            session_id='test-session',
            auth_method='jwt',
            permissions=self._permissions,
        )

        async def mock_get_current_user():
            return self.auth_context

        support.as_org_member(self.test_app)
        self.test_app.dependency_overrides[permissions.get_current_user] = (
            mock_get_current_user
        )

        self.mock_db = mock.AsyncMock(spec=graph.Graph)
        self.test_app.dependency_overrides[graph._inject_graph] = lambda: (
            self.mock_db
        )
        self.client = TestClient(self.test_app)
        dispatch = mock.patch(
            'imbi.api.endpoints.projects.dispatch_lifecycle',
            mock.AsyncMock(return_value=[]),
        )
        self.mock_dispatch = dispatch.start()
        self.addCleanup(dispatch.stop)

    def _url(self, pid: str = PROJECT_ID) -> str:
        return f'/organizations/engineering/projects/{pid}/relationships'

    def _summary(self, **overrides: typing.Any) -> dict:
        data = {
            'id': 'dep1',
            'name': 'Dep One',
            'slug': 'dep-one',
            'namespace': 'engineering',
            'project_type': 'api-service',
            'project_type_icon': 'aws-lambda',
        }
        data.update(overrides)
        return data


class ProjectRelationshipsEndpointTestCase(_RelationshipsTestBase):
    """Tests for GET /projects/{id}/relationships."""

    _permissions: typing.ClassVar[set[str]] = {'project:read'}

    def test_empty(self) -> None:
        """Returns an empty list when the project has no edges."""
        self.mock_db.execute.side_effect = [
            [{'direction': None, 'other': None}],
        ]

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.get(
                f'/organizations/engineering/projects/{PROJECT_ID}'
                '/relationships'
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'relationships': []})

    def test_mixed_directions(self) -> None:
        """Returns inbound and outbound rows, inbound sorted first."""
        self.mock_db.execute.side_effect = [
            [
                {
                    'direction': 'inbound',
                    'other': self._summary(id='in1', name='Inbound A'),
                },
                {
                    'direction': 'inbound',
                    'other': self._summary(id='in2', name='Inbound B'),
                },
                {
                    'direction': 'outbound',
                    'other': self._summary(id='out1', name='Outbound A'),
                },
            ],
        ]

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.get(
                f'/organizations/engineering/projects/{PROJECT_ID}'
                '/relationships'
            )

        self.assertEqual(response.status_code, 200)
        rels = response.json()['relationships']
        self.assertEqual(len(rels), 3)
        self.assertEqual(rels[0]['direction'], 'inbound')
        self.assertEqual(rels[0]['project']['id'], 'in1')
        self.assertEqual(rels[1]['direction'], 'inbound')
        self.assertEqual(rels[1]['project']['id'], 'in2')
        self.assertEqual(rels[2]['direction'], 'outbound')
        self.assertEqual(rels[2]['project']['id'], 'out1')
        for entry in rels:
            self.assertEqual(entry['type'], 'depends_on')
            self.assertEqual(entry['project']['project_type'], 'api-service')
            self.assertEqual(entry['project']['namespace'], 'engineering')

        self.assertEqual(
            rels[0]['project']['project_type_icon'],
            'aws-lambda',
        )

    def test_order_by_has_stable_tiebreaker(self) -> None:
        """ORDER BY must include a unique tie-breaker after other.name so
        sibling projects that share a name across namespaces sort
        deterministically across repeated requests.
        """
        self.mock_db.execute.side_effect = [
            [{'direction': None, 'other': None}],
        ]

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.get(
                f'/organizations/engineering/projects/{PROJECT_ID}'
                '/relationships'
            )

        self.assertEqual(response.status_code, 200)
        # Fetch query is the second call (first is exists check)
        query = self.mock_db.execute.call_args_list[0].args[0]
        normalized = ' '.join(query.split())
        self.assertIn(
            'ORDER BY CASE direction',
            normalized,
            'expected relationships query to sort by direction first',
        )
        self.assertIn(
            'other.name, other.id',
            normalized,
            'expected other.id tie-breaker after other.name in ORDER BY '
            'so ordering is stable when multiple related projects share a '
            'name across namespaces',
        )


class CreateProjectRelationshipTestCase(_RelationshipsTestBase):
    """Tests for POST /projects/{id}/relationships/{target_id}."""

    _permissions: typing.ClassVar[set[str]] = {'project:write'}

    def _target_url(self, target_id: str, pid: str = PROJECT_ID) -> str:
        return (
            f'/organizations/engineering/projects/{pid}'
            f'/relationships/{target_id}'
        )

    def test_create_edge(self) -> None:
        """Creates a DEPENDS_ON edge and returns 204."""
        self.mock_db.execute.return_value = [{'source_id': PROJECT_ID}]

        with (
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
            mock.patch(
                'imbi.api.endpoints.projects.score_queue'
                '.condition_policies_exist',
                mock.AsyncMock(return_value=False),
            ),
        ):
            response = self.client.post(self._target_url('target1'))

        self.assertEqual(response.status_code, 204)
        self.assertEqual(self.mock_db.execute.call_count, 1)
        query = self.mock_db.execute.call_args.args[0]
        self.assertIn('MERGE', query)
        self.assertIn('DEPENDS_ON', query)
        self.mock_dispatch.assert_awaited_once_with(
            self.mock_db,
            PROJECT_ID,
            'engineering',
            'dependencies_changed',
            self.auth_context,
        )

    def test_create_is_idempotent(self) -> None:
        """MERGE makes repeated calls safe; still returns 204."""
        self.mock_db.execute.return_value = [{'source_id': PROJECT_ID}]

        with (
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
            mock.patch(
                'imbi.api.endpoints.projects.score_queue'
                '.condition_policies_exist',
                mock.AsyncMock(return_value=False),
            ),
        ):
            first = self.client.post(self._target_url('target1'))
            second = self.client.post(self._target_url('target1'))

        self.assertEqual(first.status_code, 204)
        self.assertEqual(second.status_code, 204)
        self.assertEqual(self.mock_db.execute.call_count, 2)
        for call in self.mock_db.execute.call_args_list:
            query = call.args[0]
            self.assertIn('MERGE', query)
            self.assertIn('DEPENDS_ON', query)

    def test_source_not_found(self) -> None:
        """Returns 404 when source project is missing."""
        self.mock_db.execute.return_value = []

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.post(
                self._target_url('target1', pid='missing'),
            )

        self.assertEqual(response.status_code, 404)
        self.assertIn('not found', response.json()['detail'])

    def test_target_not_found(self) -> None:
        """Returns 404 when target project is missing."""
        self.mock_db.execute.return_value = []

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.post(self._target_url('missing-target'))

        self.assertEqual(response.status_code, 404)
        self.assertIn('not found', response.json()['detail'])

    def test_self_reference_rejected(self) -> None:
        """Returns 400 when source and target are the same project."""
        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.post(self._target_url(PROJECT_ID))

        self.assertEqual(response.status_code, 400)
        self.assertIn('itself', response.json()['detail'])
        self.mock_db.execute.assert_not_called()

    def test_create_enqueues_source_recompute(self) -> None:
        """Adding a dependency re-scores the source project."""
        self.mock_db.execute.return_value = [{'source_id': PROJECT_ID}]

        with (
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
            mock.patch(
                'imbi.api.endpoints.projects.score_queue'
                '.condition_policies_exist',
                mock.AsyncMock(return_value=True),
            ),
            mock.patch(
                'imbi.api.endpoints.projects.score_queue.enqueue_recompute',
                mock.AsyncMock(return_value=True),
            ) as enqueue,
        ):
            response = self.client.post(self._target_url('target1'))

        self.assertEqual(response.status_code, 204)
        enqueue.assert_awaited_once()
        self.assertEqual(enqueue.await_args.args[1], PROJECT_ID)
        self.assertEqual(enqueue.await_args.args[2], 'dependency_change')

    def test_create_skips_recompute_without_condition_policy(self) -> None:
        """No re-score is enqueued when no condition policy exists."""
        self.mock_db.execute.return_value = [{'source_id': PROJECT_ID}]

        with (
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
            mock.patch(
                'imbi.api.endpoints.projects.score_queue'
                '.condition_policies_exist',
                mock.AsyncMock(return_value=False),
            ),
            mock.patch(
                'imbi.api.endpoints.projects.score_queue.enqueue_recompute',
                mock.AsyncMock(return_value=True),
            ) as enqueue,
        ):
            response = self.client.post(self._target_url('target1'))

        self.assertEqual(response.status_code, 204)
        enqueue.assert_not_awaited()


class DeleteProjectRelationshipTestCase(_RelationshipsTestBase):
    """Tests for DELETE /projects/{id}/relationships/{target_id}."""

    _permissions: typing.ClassVar[set[str]] = {'project:write'}

    def _target_url(self, target_id: str, pid: str = PROJECT_ID) -> str:
        return (
            f'/organizations/engineering/projects/{pid}'
            f'/relationships/{target_id}'
        )

    def test_delete_edge(self) -> None:
        """Removes a DEPENDS_ON edge and returns 204."""
        self.mock_db.execute.return_value = [{'source_id': PROJECT_ID}]

        with (
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
            mock.patch(
                'imbi.api.endpoints.projects.score_queue'
                '.condition_policies_exist',
                mock.AsyncMock(return_value=False),
            ),
        ):
            response = self.client.delete(self._target_url('target1'))

        self.assertEqual(response.status_code, 204)
        query = self.mock_db.execute.call_args.args[0]
        self.assertIn('DELETE r', query)
        self.assertIn('DEPENDS_ON', query)
        self.mock_dispatch.assert_awaited_once_with(
            self.mock_db,
            PROJECT_ID,
            'engineering',
            'dependencies_changed',
            self.auth_context,
        )

    def test_dispatch_failure_does_not_fail_the_request(self) -> None:
        """A lifecycle dispatch error never undoes the edge change."""
        self.mock_db.execute.return_value = [{'source_id': PROJECT_ID}]
        self.mock_dispatch.side_effect = RuntimeError('boom')

        with (
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
            mock.patch(
                'imbi.api.endpoints.projects.score_queue'
                '.condition_policies_exist',
                mock.AsyncMock(return_value=False),
            ),
        ):
            response = self.client.delete(self._target_url('target1'))

        self.assertEqual(response.status_code, 204)

    def test_delete_enqueues_source_recompute(self) -> None:
        """Removing a dependency re-scores the source project."""
        self.mock_db.execute.return_value = [{'source_id': PROJECT_ID}]

        with (
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
            mock.patch(
                'imbi.api.endpoints.projects.score_queue'
                '.condition_policies_exist',
                mock.AsyncMock(return_value=True),
            ),
            mock.patch(
                'imbi.api.endpoints.projects.score_queue.enqueue_recompute',
                mock.AsyncMock(return_value=True),
            ) as enqueue,
        ):
            response = self.client.delete(self._target_url('target1'))

        self.assertEqual(response.status_code, 204)
        enqueue.assert_awaited_once()
        self.assertEqual(enqueue.await_args.args[1], PROJECT_ID)
        self.assertEqual(enqueue.await_args.args[2], 'dependency_change')

    def test_delete_skips_recompute_without_condition_policy(self) -> None:
        """No re-score is enqueued when no condition policy exists."""
        self.mock_db.execute.return_value = [{'source_id': PROJECT_ID}]

        with (
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
            mock.patch(
                'imbi.api.endpoints.projects.score_queue'
                '.condition_policies_exist',
                mock.AsyncMock(return_value=False),
            ),
            mock.patch(
                'imbi.api.endpoints.projects.score_queue.enqueue_recompute',
                mock.AsyncMock(return_value=True),
            ) as enqueue,
        ):
            response = self.client.delete(self._target_url('target1'))

        self.assertEqual(response.status_code, 204)
        enqueue.assert_not_awaited()

    def test_edge_missing(self) -> None:
        """Returns 404 when the edge does not exist."""
        self.mock_db.execute.return_value = []

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.delete(self._target_url('target1'))

        self.assertEqual(response.status_code, 404)
        self.assertIn('not found', response.json()['detail'])


class EmitChangeEventsTestCase(unittest.IsolatedAsyncioTestCase):
    """Tests for the project-change events emitter."""

    def setUp(self) -> None:
        super().setUp()
        self.publish = self.enterContext(
            mock.patch.object(
                iggy, 'publish_rows', new_callable=mock.AsyncMock
            )
        )

    async def test_no_changes_skips_publish(self) -> None:
        from imbi.api.endpoints import projects

        await projects._emit_change_events(
            'p1', 'alice', {'name': 'A'}, {'name': 'A'}, organization_id='o1'
        )
        self.publish.assert_not_called()

    async def test_emits_one_row_per_changed_field(self) -> None:
        from imbi.api.endpoints import projects

        await projects._emit_change_events(
            'p1',
            'alice',
            {'name': 'A', 'description': 'old', 'id': 'p1'},
            {'name': 'B', 'description': 'new', 'id': 'p1'},
            organization_id='o1',
        )
        self.publish.assert_awaited_once()
        stream, topic, rows = self.publish.await_args.args
        self.assertEqual(('events', 'projects'), (stream, topic))
        self.assertEqual(len(rows), 2)
        # `id` was in skip-list so it should not appear
        fields = {row['payload']['field'] for row in rows}
        self.assertEqual(fields, {'name', 'description'})
        self.assertEqual({'project-change'}, {row['type'] for row in rows})
        self.assertEqual({'o1'}, {row['organization_id'] for row in rows})

    async def test_skip_list_excludes_score_and_relationships(self) -> None:
        from imbi.api.endpoints import projects

        await projects._emit_change_events(
            'p1',
            'alice',
            {'score': 10, 'relationships': []},
            {'score': 20, 'relationships': [{'a': 1}]},
            organization_id='o1',
        )
        # All changes filtered out — nothing published
        self.publish.assert_not_awaited()

    async def test_publish_failure_is_logged_not_raised(self) -> None:
        from imbi.api.endpoints import projects

        self.publish.side_effect = RuntimeError('boom')
        with self.assertLogs('imbi.api.endpoints.projects', level='ERROR'):
            # Must not raise even when the publish fails
            await projects._emit_change_events(
                'p1',
                'alice',
                {'name': 'A'},
                {'name': 'B'},
                organization_id='o1',
            )


class ReleaseSummaryTimestampTestCase(unittest.IsolatedAsyncioTestCase):
    """The projects-list release summary must emit offset-bearing times.

    ``_fetch_release_summaries`` reads ``tagged_at``/``recorded_at`` from
    the ClickHouse ``tags`` table and ``authored_at`` from ``commits``.
    DateTime64 columns come back naive, so passing them straight into
    ``ReleaseSummary`` serialized them without an offset and the browser
    read them in its own zone — head-commit and latest-tag dates on the
    projects list drifted by that zone's offset.
    """

    # Naive on purpose: ClickHouse returns naive DateTime64 values.
    NAIVE = datetime.datetime(2026, 1, 1, 12, 0, 0)  # noqa: DTZ001

    async def _summaries(
        self, tag_row: dict[str, typing.Any] | None
    ) -> typing.Any:
        from imbi.api.endpoints import projects

        tag_rows = [tag_row] if tag_row else []
        head_rows = [
            {
                'project_id': 'p1',
                'sha': 'a' * 40,
                'short_sha': 'aaaaaaa',
                'author_name': 'Alice',
                'author_user': 'alice',
                'authored_at': self.NAIVE,
            }
        ]
        # Four queries: tags, head commit, authored times for the tagged
        # commits, then the commit counts since the tag.
        with mock.patch(
            'imbi.api.endpoints.projects.clickhouse.query',
            mock.AsyncMock(side_effect=[tag_rows, head_rows, [], []]),
        ):
            result = await projects._fetch_release_summaries(['p1'])
        return result['p1']

    def _assert_utc(self, value: datetime.datetime | None) -> None:
        self.assertIsNotNone(value)
        assert value is not None
        self.assertEqual(value.utcoffset(), datetime.timedelta(0))
        self.assertEqual(value, self.NAIVE.replace(tzinfo=datetime.UTC))

    async def test_head_authored_at_carries_utc_offset(self) -> None:
        summary = await self._summaries(None)
        self._assert_utc(summary.head_authored_at)

    async def test_latest_tag_at_carries_utc_offset(self) -> None:
        summary = await self._summaries(
            {
                'project_id': 'p1',
                'name': 'v1.0.0',
                'sha': 'b' * 40,
                'tagged_at': self.NAIVE,
                'recorded_at': None,
                'tagger_name': 'Rel Bot',
            }
        )
        self._assert_utc(summary.latest_tag_at)

    async def test_latest_tag_at_falls_back_to_recorded_at(self) -> None:
        summary = await self._summaries(
            {
                'project_id': 'p1',
                'name': 'v1.0.0',
                'sha': 'b' * 40,
                'tagged_at': None,
                'recorded_at': self.NAIVE,
                'tagger_name': '',
            }
        )
        self._assert_utc(summary.latest_tag_at)

    async def test_latest_tag_at_is_none_when_undated(self) -> None:
        summary = await self._summaries(
            {
                'project_id': 'p1',
                'name': 'v1.0.0',
                'sha': 'b' * 40,
                'tagged_at': None,
                'recorded_at': None,
                'tagger_name': '',
            }
        )
        self.assertIsNone(summary.latest_tag_at)


class ReleaseSummaryRankingTestCase(unittest.IsolatedAsyncioTestCase):
    """The projects list must name the same release as the Releases tab.

    Both rank the ClickHouse ``tags`` rows with
    ``versioning.latest_release_tag``, keyed on the tagged commit's
    authored time.  While this endpoint carried its own highest-semver
    copy of that logic, a stray high-numbered tag from an abandoned
    versioning scheme won here and lost there, so one project reported
    two different current releases (#279).
    """

    def _tags(self) -> list[dict[str, typing.Any]]:
        # Trimmed from the mcp-grafana tag set in #279: 1.0.0 is a
        # leftover on the oldest commit, 0.17.0-2 is on HEAD.
        return [
            {
                'project_id': 'p1',
                'name': '1.0.0',
                'sha': 'b' * 40,
                'tagged_at': datetime.datetime(2025, 6, 4),  # noqa: DTZ001
                'recorded_at': None,
                'tagger_name': '',
            },
            {
                'project_id': 'p1',
                'name': '0.17.0-2',
                'sha': 'c' * 40,
                'tagged_at': datetime.datetime(2026, 8, 21),  # noqa: DTZ001
                'recorded_at': None,
                'tagger_name': 'Rel Bot',
            },
        ]

    async def _latest_tag(
        self, authored_rows: list[dict[str, typing.Any]]
    ) -> typing.Any:
        from imbi.api.endpoints import projects

        head_rows = [
            {
                'project_id': 'p1',
                'sha': 'c' * 40,
                'short_sha': 'c' * 7,
                'author_name': 'Alice',
                'author_user': 'alice',
                'authored_at': datetime.datetime(2026, 8, 19),  # noqa: DTZ001
            }
        ]
        with mock.patch(
            'imbi.api.endpoints.projects.clickhouse.query',
            mock.AsyncMock(
                side_effect=[self._tags(), head_rows, authored_rows, []]
            ),
        ):
            result = await projects._fetch_release_summaries(['p1'])
        return result['p1']

    async def test_tag_on_newest_commit_wins(self) -> None:
        summary = await self._latest_tag(
            [
                {
                    'project_id': 'p1',
                    'sha': 'b' * 40,
                    'authored_at': datetime.datetime(2025, 6, 4),  # noqa: DTZ001
                },
                {
                    'project_id': 'p1',
                    'sha': 'c' * 40,
                    'authored_at': datetime.datetime(2026, 8, 19),  # noqa: DTZ001
                },
            ]
        )
        self.assertEqual(summary.latest_tag, '0.17.0-2')
        self.assertEqual(summary.latest_tag_sha, 'c' * 40)

    async def test_falls_back_to_version_order_without_commits(self) -> None:
        # The commits query answering nothing must not drop the summary;
        # it degrades to highest-version ordering.
        summary = await self._latest_tag([])
        self.assertEqual(summary.latest_tag, '1.0.0')

    async def test_commit_query_failure_is_swallowed(self) -> None:
        from imbi.api.endpoints import projects

        head_rows: list[dict[str, typing.Any]] = []
        with (
            mock.patch(
                'imbi.api.endpoints.projects.clickhouse.query',
                mock.AsyncMock(
                    side_effect=[
                        self._tags(),
                        head_rows,
                        RuntimeError('clickhouse down'),
                        [],
                    ]
                ),
            ),
            self.assertLogs('imbi.api.endpoints.projects', level='WARNING'),
        ):
            result = await projects._fetch_release_summaries(['p1'])
        # Still a summary, ranked without commit context.
        self.assertEqual(result['p1'].latest_tag, '1.0.0')

    async def test_count_query_failure_drops_summaries(self) -> None:
        from imbi.api.endpoints import projects

        with (
            mock.patch(
                'imbi.api.endpoints.projects.clickhouse.query',
                mock.AsyncMock(
                    side_effect=[
                        self._tags(),
                        [],
                        [],
                        RuntimeError('clickhouse down'),
                    ]
                ),
            ),
            self.assertLogs('imbi.api.endpoints.projects', level='WARNING'),
        ):
            result = await projects._fetch_release_summaries(['p1'])
        # A summary without counts would show 0 unreleased commits.
        self.assertEqual(result, {})

    async def _with_counts(
        self, count_row: dict[str, typing.Any]
    ) -> typing.Any:
        from imbi.api.endpoints import projects

        head_rows = [
            {
                'project_id': 'p1',
                'sha': 'd' * 40,
                'short_sha': 'd' * 7,
                'author_name': 'Alice',
                'author_user': 'alice',
                'authored_at': datetime.datetime(2026, 9, 1),  # noqa: DTZ001
            }
        ]
        with mock.patch(
            'imbi.api.endpoints.projects.clickhouse.query',
            mock.AsyncMock(
                side_effect=[self._tags(), head_rows, [], [count_row]]
            ),
        ):
            result = await projects._fetch_release_summaries(['p1'])
        return result['p1']

    async def test_oldest_actionable_commit_is_reported(self) -> None:
        summary = await self._with_counts(
            {
                'project_id': 'p1',
                'c': 3,
                'drifted': 1,
                'answered': 2,
                'actionable': 2,
                'oldest_actionable_at': datetime.datetime(2026, 8, 25),  # noqa: DTZ001
            }
        )
        self.assertTrue(summary.drift_detected)
        self.assertEqual(
            summary.oldest_actionable_at,
            datetime.datetime(2026, 8, 25, tzinfo=datetime.UTC),
        )

    async def test_no_actionable_commit_has_no_oldest(self) -> None:
        # minIf over no matching rows gives the epoch, not NULL.
        summary = await self._with_counts(
            {
                'project_id': 'p1',
                'c': 2,
                'drifted': 0,
                'answered': 2,
                'actionable': 0,
                'oldest_actionable_at': datetime.datetime(1970, 1, 1),  # noqa: DTZ001
            }
        )
        self.assertFalse(summary.drift_detected)
        self.assertIsNone(summary.oldest_actionable_at)


class ReleaseSummaryOrgScaleAuthoredTestCase(unittest.IsolatedAsyncioTestCase):
    """Org-scale authored times rank in one query, and fail loudly."""

    def setUp(self) -> None:
        self.authored_calls: dict[str, int] = {'n': 0}

    def _tags(self, count: int) -> list[dict[str, typing.Any]]:
        # Every project carries the #279 shape: a leftover high 1.0.0 on
        # an old commit, and the real release on the newest commit.
        rows: list[dict[str, typing.Any]] = []
        for pid in range(count):
            rows.append(
                {
                    'project_id': f'p{pid:03d}',
                    'name': '1.0.0',
                    'sha': f'{pid:03d}old'.ljust(40, 'a'),
                    'tagged_at': datetime.datetime(2025, 6, 4),  # noqa: DTZ001
                    'recorded_at': None,
                    'tagger_name': '',
                }
            )
            rows.append(
                {
                    'project_id': f'p{pid:03d}',
                    'name': '0.17.0-2',
                    'sha': f'{pid:03d}new'.ljust(40, 'b'),
                    'tagged_at': (
                        datetime.datetime(2026, 8, 21)  # noqa: DTZ001
                    ),
                    'recorded_at': None,
                    'tagger_name': 'Rel Bot',
                }
            )
        return rows

    #: Enough tagged shas (~2000 x 2 x 43 bytes) to exceed the 131072
    #: byte form-field limit as a bound array -- the same shape as the
    #: 4710 shas production carries.
    SCALE = 2000

    def _query(
        self, tag_rows: list[dict[str, typing.Any]], fail_after: int | None
    ) -> mock.AsyncMock:
        authored_calls = self.authored_calls

        async def dispatch(
            sql: str,
            params: dict[str, typing.Any] | None = None,
            project_ids: typing.Any = None,
            columns: typing.Any = None,
        ) -> list[dict[str, typing.Any]]:
            if 'FROM tags FINAL' in sql:
                return tag_rows
            if 'SELECT project_id, sha, authored_at' in sql:
                authored_calls['n'] += 1
                if fail_after is not None and authored_calls['n'] > fail_after:
                    raise RuntimeError('Field value too long')
                wanted = set(project_ids or [])
                return [
                    {
                        'project_id': row['project_id'],
                        'sha': row['sha'],
                        'authored_at': (
                            datetime.datetime(2025, 6, 4)  # noqa: DTZ001
                            if row['name'] == '1.0.0'
                            else datetime.datetime(2026, 8, 19)  # noqa: DTZ001
                        ),
                    }
                    for row in tag_rows
                    if (row['project_id'], row['sha']) in wanted
                ]
            return []

        return mock.AsyncMock(side_effect=dispatch)

    async def test_ranking_survives_org_scale(self) -> None:
        from imbi.api.endpoints import projects

        tag_rows = self._tags(self.SCALE)
        pids = sorted({str(row['project_id']) for row in tag_rows})
        with mock.patch(
            'imbi.api.endpoints.projects.clickhouse.query',
            self._query(tag_rows, fail_after=None),
        ):
            result = await projects._fetch_release_summaries(pids)
        self.assertEqual(self.authored_calls['n'], 1)
        # Before #281 this returned 1.0.0 for every project, because the
        # one oversized query failed and the map came back empty.
        self.assertEqual(len(result), self.SCALE)
        for pid in pids:
            self.assertEqual(result[pid].latest_tag, '0.17.0-2')

    async def test_failed_query_falls_back_and_logs(self) -> None:
        from imbi.api.endpoints import projects

        tag_rows = self._tags(self.SCALE)
        pids = sorted({str(row['project_id']) for row in tag_rows})
        with (
            mock.patch(
                'imbi.api.endpoints.projects.clickhouse.query',
                self._query(tag_rows, fail_after=0),
            ),
            self.assertLogs(
                'imbi.api.endpoints.projects', level='ERROR'
            ) as logs,
        ):
            result = await projects._fetch_release_summaries(pids)
        ranked = {s.latest_tag for s in result.values()}
        self.assertEqual(ranked, {'1.0.0'})
        self.assertIn('fall back to highest-version', logs.output[0])


class ReleaseSummaryDelayedTagTestCase(unittest.IsolatedAsyncioTestCase):
    """A tag cut after its commit must not hide the commits between.

    ``latest_release_tag`` picks the tag by its commit's authored time,
    so the unreleased range has to start there too -- release-drift
    bounds its own range with exactly that value.  Measuring from
    ``tagged_at`` instead dropped every commit authored between the
    tagged commit and the moment the tag was pushed, so the projects
    list reported fewer unreleased commits, and a cleaner
    ``drift_detected``, than the same project's Releases tab (#279).
    """

    TAG_SHA = 'b' * 40
    # The tag names a January commit but was not pushed until February.
    COMMIT_AUTHORED = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
    TAG_PUSHED = datetime.datetime(2026, 2, 1)  # noqa: DTZ001

    async def _count_params(
        self, authored_rows: list[dict[str, typing.Any]]
    ) -> list[tuple[str, str, str]]:
        from imbi.api.endpoints import projects

        tag_rows = [
            {
                'project_id': 'p1',
                'name': '1.0.0',
                'sha': self.TAG_SHA,
                'tagged_at': self.TAG_PUSHED,
                'recorded_at': None,
                'tagger_name': 'Rel Bot',
            }
        ]
        # tags, head commit, authored times, then the counts query whose
        # bound params carry the range boundary under test.
        query = mock.AsyncMock(side_effect=[tag_rows, [], authored_rows, []])
        with mock.patch('imbi.api.endpoints.projects.clickhouse.query', query):
            await projects._fetch_release_summaries(['p1'])
        return query.await_args_list[-1].kwargs['project_ids']

    async def test_cutoff_is_the_tagged_commits_authored_time(self) -> None:
        params = await self._count_params(
            [
                {
                    'project_id': 'p1',
                    'sha': self.TAG_SHA,
                    'authored_at': self.COMMIT_AUTHORED,
                }
            ]
        )
        # Mode 1 compares ``authored_at``, the column release-drift
        # filters on, so both views bound the range identically.
        self.assertEqual(params, [('p1', '2026-01-01 00:00:00.000', '1')])

    async def test_cutoff_falls_back_when_tagged_commit_unsynced(self) -> None:
        # No authored time to measure from, so the tag timestamp stands
        # in and mode 0 keeps the committer-date comparison.
        params = await self._count_params([])
        self.assertEqual(params, [('p1', '2026-02-01 00:00:00.000', '0')])
