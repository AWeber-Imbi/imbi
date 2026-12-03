"""Tests for blueprint CRUD endpoints"""

import datetime
from unittest import mock

import psycopg.errors
from fastapi import testclient

from apps.api.tests import support
from imbi.api import models
from imbi.common import graph


class BlueprintEndpointsTestCase(support.SharedAppTestCase):
    """Test cases for blueprint CRUD endpoints."""

    def setUp(self) -> None:
        """Prepare the test fixture.

        Creates a FastAPI app, an authenticated admin context,
        a mock Graph instance, a TestClient, and a sample
        Blueprint model.
        """
        from imbi.api.auth import permissions

        # Create an admin user for authentication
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
            permissions=set(),
        )

        async def mock_get_current_user():
            return self.auth_context

        self.test_app.dependency_overrides[permissions.get_current_user] = (
            mock_get_current_user
        )

        self.mock_db = mock.AsyncMock(spec=graph.Graph)
        self.test_app.dependency_overrides[graph._inject_graph] = (
            lambda: self.mock_db
        )

        self.client = testclient.TestClient(self.test_app)
        self.test_blueprint = models.Blueprint(
            name='Test Blueprint',
            slug='test-blueprint',
            type='Project',
            description='A test blueprint',
            json_schema=models.Schema.model_validate(
                {'type': 'object', 'properties': {}}
            ),
        )

    def test_create_blueprint_success(self) -> None:
        """Test successful blueprint creation."""
        created = models.Blueprint(
            name='New Blueprint',
            slug='new-blueprint',
            type='Environment',
            description=None,
            enabled=True,
            priority=0,
            json_schema=models.Schema.model_validate(
                {'type': 'object', 'properties': {}}
            ),
            version=0,
        )
        self.mock_db.merge.return_value = created

        response = self.client.post(
            '/blueprints/',
            json={
                'name': 'New Blueprint',
                'type': 'Environment',
                'json_schema': {
                    'type': 'object',
                    'properties': {},
                },
            },
        )

        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertEqual(data['name'], 'New Blueprint')
        self.assertEqual(data['type'], 'Environment')
        self.assertEqual(data['slug'], 'new-blueprint')
        self.mock_db.merge.assert_called_once()
        self.assertEqual(
            self.mock_db.merge.call_args.kwargs['match_on'],
            ['slug', 'type'],
        )

    def test_create_relationship_blueprint_uses_kind_match(self) -> None:
        """Relationship blueprints must merge on ``slug`` + ``kind``."""
        response = self.client.post(
            '/blueprints/',
            json={
                'name': 'Rel Blueprint',
                'kind': 'relationship',
                'source': 'Project',
                'target': 'Environment',
                'edge': 'DEPLOYED_IN',
                'json_schema': {
                    'type': 'object',
                    'properties': {},
                },
            },
        )

        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertEqual(data['kind'], 'relationship')
        self.assertIsNone(data['type'])
        self.mock_db.merge.assert_called_once()
        self.assertEqual(
            self.mock_db.merge.call_args.kwargs['match_on'],
            ['slug', 'kind'],
        )

    def test_create_blueprint_duplicate(self) -> None:
        """Test creating duplicate blueprint returns 409."""
        self.mock_db.merge.side_effect = psycopg.errors.UniqueViolation(
            'Constraint violation'
        )

        response = self.client.post(
            '/blueprints/',
            json={
                'name': 'Duplicate',
                'type': 'Project',
                'json_schema': {
                    'type': 'object',
                    'properties': {},
                },
            },
        )

        self.assertEqual(response.status_code, 409)
        self.assertIn('already exists', response.json()['detail'])

    def test_create_blueprint_invalid_data(self) -> None:
        """Test creating blueprint with invalid data returns 422."""
        response = self.client.post(
            '/blueprints/',
            json={
                'name': 'Invalid',
                # Missing required fields
            },
        )

        self.assertEqual(response.status_code, 422)

    def test_create_blueprint_string_schema_bad_pattern(self) -> None:
        """A schema sent as a JSON string gets the pattern check."""
        response = self.client.post(
            '/blueprints/',
            json={
                'name': 'Bad',
                'type': 'Project',
                'json_schema': (
                    '{"type": "object", "properties": '
                    '{"v": {"type": "string", "pattern": "(?=a)"}}}'
                ),
            },
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('v: pattern', response.json()['detail'])
        self.mock_db.merge.assert_not_called()

    def test_list_blueprints_empty(self) -> None:
        """Test listing blueprints when none exist."""
        self.mock_db.match.return_value = []

        response = self.client.get('/blueprints/')

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data, [])

    def test_list_blueprints_with_data(self) -> None:
        """Test listing blueprints returns data."""
        self.mock_db.match.return_value = [
            self.test_blueprint,
        ]

        response = self.client.get('/blueprints/')

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]['name'], 'Test Blueprint')
        self.assertEqual(data[0]['slug'], 'test-blueprint')

    def test_list_blueprints_with_enabled_filter(self) -> None:
        """Test listing blueprints with enabled filter."""
        self.mock_db.match.return_value = [
            self.test_blueprint,
        ]

        response = self.client.get(
            '/blueprints/?enabled=true',
        )

        self.assertEqual(response.status_code, 200)
        # Verify filter was passed to db.match
        call_args = self.mock_db.match.call_args
        self.assertIn('enabled', call_args[0][1])
        self.assertTrue(call_args[0][1]['enabled'])

    def test_list_blueprints_by_type(self) -> None:
        """Test listing blueprints filtered by type."""
        self.mock_db.match.return_value = [
            self.test_blueprint,
        ]

        response = self.client.get('/blueprints/Project')

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]['type'], 'Project')

        # Verify type filter was passed
        call_args = self.mock_db.match.call_args
        self.assertEqual(call_args[0][1]['type'], 'Project')

    def test_list_blueprints_by_type_with_enabled_filter(
        self,
    ) -> None:
        """Test listing blueprints by type with enabled filter."""
        self.mock_db.match.return_value = [
            self.test_blueprint,
        ]

        response = self.client.get(
            '/blueprints/Project?enabled=false',
        )

        self.assertEqual(response.status_code, 200)
        # Verify both filters were passed
        call_args = self.mock_db.match.call_args
        parameters = call_args[0][1]
        self.assertEqual(parameters['type'], 'Project')
        self.assertFalse(parameters['enabled'])

    def test_get_blueprint_success(self) -> None:
        """Test getting a specific blueprint."""
        self.mock_db.match.return_value = [
            self.test_blueprint,
        ]

        response = self.client.get(
            '/blueprints/Project/test-blueprint',
        )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['name'], 'Test Blueprint')
        self.assertEqual(data['slug'], 'test-blueprint')
        self.assertEqual(data['type'], 'Project')

    def test_get_blueprint_not_found(self) -> None:
        """Test getting non-existent blueprint returns 404."""
        self.mock_db.match.return_value = []

        response = self.client.get(
            '/blueprints/Project/nonexistent-slug',
        )

        self.assertEqual(response.status_code, 404)
        self.assertIn('not found', response.json()['detail'])

    def test_delete_blueprint_success(self) -> None:
        """Test deleting a blueprint."""
        self.mock_db.execute.return_value = [{'n': 'true'}]

        response = self.client.delete(
            '/blueprints/Project/test-blueprint',
        )

        self.assertEqual(response.status_code, 204)
        self.assertEqual(response.content, b'')

    def test_delete_blueprint_not_found(self) -> None:
        """Test deleting non-existent blueprint returns 404."""
        self.mock_db.execute.return_value = []

        response = self.client.delete(
            '/blueprints/Project/nonexistent-slug',
        )

        self.assertEqual(response.status_code, 404)
        self.assertIn('not found', response.json()['detail'])

    def test_patch_blueprint_enabled(self) -> None:
        """Test patching a blueprint's enabled flag."""
        from imbi.common import models as common_models

        existing = common_models.Blueprint(
            name='Extra Field',
            slug='extra-field',
            type='Project',
            json_schema=common_models.Schema.model_validate(
                {'type': 'object', 'properties': {'extra': {'type': 'string'}}}
            ),
            enabled=True,
        )
        self.mock_db.match.side_effect = [
            [existing],  # fetch
        ]
        self.mock_db.merge.return_value = None

        with mock.patch(
            'imbi.api.endpoints.blueprints.openapi.refresh_blueprint_models',
        ) as mock_refresh:
            mock_refresh.return_value = None
            response = self.client.patch(
                '/blueprints/Project/extra-field',
                json=[{'op': 'replace', 'path': '/enabled', 'value': False}],
            )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertFalse(data['enabled'])
        self.mock_db.merge.assert_called_once()

    def test_patch_blueprint_not_found(self) -> None:
        """Test patching a non-existent blueprint returns 404."""
        self.mock_db.match.return_value = []

        response = self.client.patch(
            '/blueprints/Project/nonexistent',
            json=[{'op': 'replace', 'path': '/enabled', 'value': False}],
        )

        self.assertEqual(response.status_code, 404)

    def test_patch_blueprint_slug_mismatch_raises_400(self) -> None:
        """Test that patching slug to a different value raises 400."""
        from imbi.common import models as common_models

        existing = common_models.Blueprint(
            name='Extra Field',
            slug='extra-field',
            type='Project',
            json_schema=common_models.Schema.model_validate(
                {'type': 'object'}
            ),
            enabled=True,
        )
        self.mock_db.match.return_value = [existing]

        response = self.client.patch(
            '/blueprints/Project/extra-field',
            json=[
                {'op': 'replace', 'path': '/slug', 'value': 'different-slug'}
            ],
        )

        self.assertEqual(response.status_code, 400)

    def _match_stage_blueprint(self) -> None:
        """Have match() return a blueprint with a stage enum."""
        from imbi.common import models as common_models

        existing = common_models.Blueprint(
            name='Stage',
            slug='stage',
            type='Project',
            json_schema=common_models.Schema.model_validate(
                {
                    'type': 'object',
                    'properties': {
                        'stage': {'type': 'string', 'enum': ['a', 'b']}
                    },
                }
            ),
        )
        self.mock_db.match.return_value = [existing]
        self.mock_db.merge.return_value = None

    def test_patch_blueprint_json_schema_subpath(self) -> None:
        """A patch path inside json_schema applies to the schema."""
        self._match_stage_blueprint()

        with mock.patch(
            'imbi.api.endpoints.blueprints.openapi.refresh_blueprint_models',
        ):
            response = self.client.patch(
                '/blueprints/Project/stage',
                json=[
                    {
                        'op': 'replace',
                        'path': '/json_schema/properties/stage/enum',
                        'value': ['a', 'b', 'c'],
                    },
                    {
                        'op': 'add',
                        'path': '/json_schema/properties/owner',
                        'value': {'type': 'string'},
                    },
                ],
            )

        self.assertEqual(response.status_code, 200, response.text)
        merged = self.mock_db.merge.call_args.args[0]
        schema = merged.json_schema.model_dump(
            by_alias=True, exclude_none=True
        )
        self.assertEqual(
            schema['properties']['stage']['enum'], ['a', 'b', 'c']
        )
        self.assertEqual(schema['properties']['owner'], {'type': 'string'})

    def test_patch_blueprint_json_schema_subpath_bad_pattern(self) -> None:
        """A pattern added inside json_schema still gets the check."""
        self._match_stage_blueprint()

        response = self.client.patch(
            '/blueprints/Project/stage',
            json=[
                {
                    'op': 'add',
                    'path': '/json_schema/properties/stage/pattern',
                    'value': '(?=a)',
                }
            ],
        )

        self.assertEqual(response.status_code, 400)
        self.mock_db.merge.assert_not_called()

    def test_patch_blueprint_json_schema_missing_path_400(self) -> None:
        """A path inside json_schema that does not exist is a 400."""
        self._match_stage_blueprint()

        response = self.client.patch(
            '/blueprints/Project/stage',
            json=[
                {
                    'op': 'remove',
                    'path': '/json_schema/properties/missing/enum',
                }
            ],
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('Invalid patch', response.json()['detail'])

    def test_patch_blueprint_path_into_string_400(self) -> None:
        """A path that walks into a string field is a 400, not a 500."""
        self._match_stage_blueprint()

        response = self.client.patch(
            '/blueprints/Project/stage',
            json=[{'op': 'remove', 'path': '/name/0'}],
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('Invalid patch', response.json()['detail'])

    def test_patch_blueprint_stored_bad_pattern_untouched(self) -> None:
        """A stored schema with a bad pattern does not block a patch to
        another field."""
        from imbi.common import models as common_models

        existing = common_models.Blueprint.model_validate(
            {
                'name': 'Legacy',
                'slug': 'legacy',
                'type': 'Project',
                'json_schema': (
                    '{"type": "object", "properties": '
                    '{"v": {"type": "string", "pattern": "(?=a)"}}}'
                ),
            }
        )
        self.mock_db.match.return_value = [existing]
        self.mock_db.merge.return_value = None

        with mock.patch(
            'imbi.api.endpoints.blueprints.openapi.refresh_blueprint_models',
        ):
            response = self.client.patch(
                '/blueprints/Project/legacy',
                json=[{'op': 'replace', 'path': '/enabled', 'value': False}],
            )

        self.assertEqual(response.status_code, 200, response.text)

    def test_patch_blueprint_json_schema_string_test_op(self) -> None:
        """A test op on /json_schema with the returned string passes."""
        self._match_stage_blueprint()
        stored = self.mock_db.match.return_value[0]
        schema_string = stored.model_dump(mode='json')['json_schema']

        with mock.patch(
            'imbi.api.endpoints.blueprints.openapi.refresh_blueprint_models',
        ):
            response = self.client.patch(
                '/blueprints/Project/stage',
                json=[
                    {
                        'op': 'test',
                        'path': '/json_schema',
                        'value': schema_string,
                    },
                    {'op': 'replace', 'path': '/enabled', 'value': False},
                ],
            )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(response.json()['enabled'])

    def test_patch_blueprint_json_schema_number_to_bool(self) -> None:
        """Swapping 1 for true in the schema is a change, not a no-op."""
        from imbi.common import models as common_models

        existing = common_models.Blueprint(
            name='Flag',
            slug='flag',
            type='Project',
            json_schema=common_models.Schema.model_validate(
                {'type': 'object', 'properties': {'flag': {'default': 1}}}
            ),
        )
        self.mock_db.match.return_value = [existing]
        self.mock_db.merge.return_value = None

        with mock.patch(
            'imbi.api.endpoints.blueprints.openapi.refresh_blueprint_models',
        ):
            response = self.client.patch(
                '/blueprints/Project/flag',
                json=[
                    {
                        'op': 'replace',
                        'path': '/json_schema/properties/flag/default',
                        'value': True,
                    }
                ],
            )

        self.assertEqual(response.status_code, 200, response.text)
        merged = self.mock_db.merge.call_args.args[0]
        schema = merged.json_schema.model_dump(
            by_alias=True, exclude_none=True
        )
        self.assertIs(schema['properties']['flag']['default'], True)

    def test_blueprint_requires_authentication(self) -> None:
        """Verify blueprint endpoints reject unauthenticated."""
        from imbi.api.auth import permissions

        # Remove auth override only; keep graph DI override
        del self.test_app.dependency_overrides[permissions.get_current_user]

        client_no_auth = testclient.TestClient(self.test_app)

        response = client_no_auth.get('/blueprints/')
        self.assertEqual(response.status_code, 401)

        response = client_no_auth.post(
            '/blueprints/',
            json={
                'name': 'Test',
                'type': 'Project',
                'json_schema': {'type': 'object'},
            },
        )
        self.assertEqual(response.status_code, 401)

        # Restore the overrides for other tests
        async def mock_get_current_user():
            return self.auth_context

        self.test_app.dependency_overrides[permissions.get_current_user] = (
            mock_get_current_user
        )
        self.test_app.dependency_overrides[graph._inject_graph] = (
            lambda: self.mock_db
        )
