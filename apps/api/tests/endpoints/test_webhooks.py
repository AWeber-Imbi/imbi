"""Tests for webhook and project services endpoints."""

import copy
import datetime
import json
import types
import typing
from unittest import mock

import psycopg.errors
from fastapi import testclient

from apps.api.tests import support
from imbi.api import models
from imbi.common import graph
from imbi.common.plugins.errors import PluginNotFoundError


class _WebhookDetails(typing.TypedDict):
    id: str
    name: str
    slug: str
    description: typing.NotRequired[str]
    icon: typing.NotRequired[str | None]
    notification_path: str
    secret: typing.NotRequired[str]


class _WebhookRule(typing.TypedDict):
    filter_expression: str
    handler: str
    handler_config: str


class _WebhookRecord(typing.TypedDict):
    webhook: _WebhookDetails
    tps: typing.NotRequired[dict[str, str] | None]
    identifier_selector: typing.NotRequired[str | None]
    user_subject_selector: typing.NotRequired[str | None]
    user_type_selector: typing.NotRequired[str | None]
    identity_integration_slug: typing.NotRequired[str | None]
    event_type_selector: typing.NotRequired[str | None]
    rules: list[_WebhookRule | None]


class WebhookEndpointsTestCase(support.SharedAppTestCase):
    """Test cases for Webhook CRUD endpoints."""

    def setUp(self) -> None:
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
                'webhook:create',
                'webhook:read',
                'webhook:update',
                'webhook:delete',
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

        self.client = testclient.TestClient(self.test_app)

        self.webhook_record: _WebhookRecord = {
            'webhook': {
                'id': 'abc123def4',
                'name': 'GitHub Events',
                'slug': 'github-events',
                'description': 'Receives GitHub webhooks',
                'icon': None,
                'notification_path': '/abc123def4',
                'secret': 'enc:my-secret',
            },
            'tps': None,
            'identifier_selector': None,
            'rules': [],
        }

        # Create payload no longer includes slug or notification_path
        self.webhook_create_json: dict[str, object] = {
            'name': 'GitHub Events',
        }

        self.mock_encryptor = mock.MagicMock()
        self.mock_encryptor.encrypt.side_effect = lambda v: f'enc:{v}'
        self.mock_encryptor.decrypt.side_effect = lambda v: v.removeprefix(
            'enc:'
        )

    def _patch_encryption(self):
        return mock.patch(
            'imbi.common.auth.encryption.TokenEncryption.get_instance',
            return_value=self.mock_encryptor,
        )

    # -- Create --

    def test_create_success(self) -> None:
        self.mock_db.execute.return_value = [self.webhook_record]
        with (
            self._patch_encryption(),
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
        ):
            response = self.client.post(
                '/organizations/engineering/webhooks/',
                json=self.webhook_create_json,
            )

        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertEqual(data['slug'], 'github-events')
        self.assertEqual(data['name'], 'GitHub Events')
        self.assertEqual(data['id'], 'abc123def4')
        self.assertEqual(data['notification_path'], '/abc123def4')

    def _written_by(self) -> list[object]:
        """Return each ``created_by`` that a graph write was given."""
        return [
            call.args[1]['created_by']
            for call in self.mock_db.execute.call_args_list
            if 'created_by' in call.args[1]
        ]

    def test_create_records_who_set_the_rules(self) -> None:
        """The creator owns the agent tasks that the rules make."""
        self.mock_db.execute.return_value = [self.webhook_record]
        with (
            self._patch_encryption(),
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
        ):
            response = self.client.post(
                '/organizations/engineering/webhooks/',
                json=self.webhook_create_json,
            )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(self._written_by(), ['admin@example.com'])

    def test_create_slug_auto_generated_from_name(self) -> None:
        """Slug is derived from the webhook name, not provided by caller."""
        record = copy.deepcopy(self.webhook_record)
        record['webhook']['slug'] = 'github-push-events'
        record['webhook']['name'] = 'GitHub Push Events'

        self.mock_db.execute.return_value = [record]
        with (
            self._patch_encryption(),
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
            mock.patch(
                'imbi.api.endpoints.webhooks._generate_id',
                return_value='abc123def4',
            ),
            mock.patch(
                'imbi.api.endpoints.webhooks._compute_webhook_slug',
                return_value='github-push-events',
            ),
        ):
            response = self.client.post(
                '/organizations/engineering/webhooks/',
                json={'name': 'GitHub Push Events'},
            )

        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertEqual(data['slug'], 'github-push-events')

    def test_create_with_service_slug_is_prefixed(self) -> None:
        """Slug is prefixed with the service slug when a service is linked."""
        record = copy.deepcopy(self.webhook_record)
        record['webhook']['slug'] = 'github-events'
        record['tps'] = {'name': 'GitHub', 'slug': 'github'}
        record['identifier_selector'] = '$.repository.full_name'

        self.mock_db.execute.return_value = [record]
        with (
            self._patch_encryption(),
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
        ):
            payload = {
                'name': 'Events',
                'integration_slug': 'github',
                'identifier_selector': '$.repository.full_name',
            }
            response = self.client.post(
                '/organizations/engineering/webhooks/',
                json=payload,
            )

        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertIsNotNone(data['integration'])
        self.assertEqual(data['integration']['slug'], 'github')

    def test_create_with_rules(self) -> None:
        record = copy.deepcopy(self.webhook_record)
        record['rules'] = [
            {
                'filter_expression': '$.action == "opened"',
                'handler': 'gateway-actions#update_project',
                'handler_config': '{"key": "value"}',
            },
        ]

        self.mock_db.execute.return_value = [record]
        with (
            self._patch_encryption(),
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
        ):
            payload = dict(self.webhook_create_json)
            payload['rules'] = [
                {
                    'filter_expression': '$.action == "opened"',
                    'handler': 'gateway-actions#update_project',
                    'handler_config': {'key': 'value'},
                },
            ]
            response = self.client.post(
                '/organizations/engineering/webhooks/',
                json=payload,
            )

        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertEqual(len(data['rules']), 1)
        self.assertEqual(
            data['rules'][0]['handler'], 'gateway-actions#update_project'
        )

    def _post_rule(self, handler: str, actions: list[str]) -> int:
        """POST one rule with a stubbed ``webhook-actions`` registry."""
        capability = mock.MagicMock()
        capability.actions.return_value = [
            types.SimpleNamespace(name=n) for n in actions
        ]
        self.mock_db.execute.return_value = [self.webhook_record]
        with (
            self._patch_encryption(),
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
            mock.patch(
                'imbi.api.endpoints.webhooks.plugin_registry.get_capability',
                side_effect=(None if actions else PluginNotFoundError('stub')),
                return_value=capability,
            ),
        ):
            payload = dict(self.webhook_create_json)
            payload['rules'] = [
                {'filter_expression': 'true', 'handler': handler},
            ]
            response = self.client.post(
                '/organizations/engineering/webhooks/',
                json=payload,
            )
        return response.status_code

    def test_create_rule_with_registered_action(self) -> None:
        self.assertEqual(201, self._post_rule('stub#do_thing', ['do_thing']))

    def test_create_rule_with_unknown_action_rejected(self) -> None:
        self.assertEqual(422, self._post_rule('stub#missing', ['do_thing']))

    def test_create_rule_with_unknown_plugin_rejected(self) -> None:
        self.assertEqual(422, self._post_rule('stub#do_thing', []))

    def test_create_rule_with_dotted_handler_rejected(self) -> None:
        self.assertEqual(
            422, self._post_rule('imbi_gateway.handlers.sync', ['sync'])
        )

    def test_create_slug_collision_returns_409(self) -> None:
        self.mock_db.execute.side_effect = psycopg.errors.UniqueViolation()
        with (
            self._patch_encryption(),
            mock.patch(
                'imbi.api.endpoints.webhooks._check_identifier_collision',
                new=mock.AsyncMock(),
            ),
        ):
            response = self.client.post(
                '/organizations/engineering/webhooks/',
                json=self.webhook_create_json,
            )

        self.assertEqual(response.status_code, 409)
        self.assertIn('already exists', response.json()['detail'])

    def test_create_org_not_found(self) -> None:
        self.mock_db.execute.return_value = []
        with (
            self._patch_encryption(),
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
        ):
            response = self.client.post(
                '/organizations/nonexistent/webhooks/',
                json=self.webhook_create_json,
            )

        self.assertEqual(response.status_code, 404)
        self.assertIn('not found', response.json()['detail'])

    def test_create_integration_not_found(self) -> None:
        self.mock_db.execute.return_value = []
        with (
            self._patch_encryption(),
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
        ):
            payload = dict(self.webhook_create_json)
            payload['integration_slug'] = 'nonexistent'
            payload['identifier_selector'] = '$.repository.full_name'
            response = self.client.post(
                '/organizations/engineering/webhooks/',
                json=payload,
            )

        self.assertEqual(response.status_code, 404)
        detail = response.json()['detail']
        self.assertIn('not found', detail)
        self.assertIn('nonexistent', detail)

    def test_create_missing_name(self) -> None:
        response = self.client.post(
            '/organizations/engineering/webhooks/',
            json={},
        )
        self.assertEqual(response.status_code, 422)

    def test_create_identifier_selector_without_service(self) -> None:
        response = self.client.post(
            '/organizations/engineering/webhooks/',
            json={
                'name': 'Test',
                'identifier_selector': '$.foo',
            },
        )
        self.assertEqual(response.status_code, 422)

    def test_create_service_without_identifier_selector(self) -> None:
        # The gateway cannot match a delivery to a project without one.
        response = self.client.post(
            '/organizations/engineering/webhooks/',
            json={'name': 'Test', 'integration_slug': 'github'},
        )
        self.assertEqual(response.status_code, 422)
        self.assertIn(
            'integration_slug requires identifier_selector', response.text
        )

    def test_create_org_webhook_stores_signature(self) -> None:
        signature = {
            'header': 'x-front-signature',
            'prefix': '',
            'scheme': 'hmac-hex',
            'algorithm': 'sha1',
            'encoding': 'base64',
            'secret': 'webhook',
        }
        record = copy.deepcopy(self.webhook_record)
        record['webhook'] = {
            **record['webhook'],
            'signature': json.dumps(signature),
            'delivery_id_selector': '/id',
        }
        self.mock_db.execute.return_value = [record]
        # The real parse_agtype decodes the stored signature JSON.
        with self._patch_encryption():
            response = self.client.post(
                '/organizations/engineering/webhooks/',
                json={
                    'name': 'Front',
                    'secret': 's',
                    'signature': signature,
                    'delivery_id_selector': '/id',
                },
            )
        self.assertEqual(response.status_code, 201, response.text)
        write_params = self.mock_db.execute.await_args_list[-2].args[1]
        self.assertEqual(signature, write_params['signature'])
        self.assertEqual('/id', write_params['delivery_id_selector'])
        self.assertEqual(signature, response.json()['signature'])
        self.assertEqual('/id', response.json()['delivery_id_selector'])

    def test_create_with_identity_fields(self) -> None:
        """user_subject_selector and identity_integration_slug round-trip."""
        record = copy.deepcopy(self.webhook_record)
        record['tps'] = {'name': 'GitHub', 'slug': 'github'}
        record['identifier_selector'] = '/repository/full_name'
        record['user_subject_selector'] = '/deployment/creator/id'
        record['identity_integration_slug'] = 'github'

        self.mock_db.execute.return_value = [record]
        with (
            self._patch_encryption(),
            mock.patch(
                'imbi.common.graph.parse_agtype', side_effect=lambda x: x
            ),
        ):
            payload = {
                'name': 'GitHub Events',
                'integration_slug': 'github',
                'identifier_selector': '/repository/full_name',
                'user_subject_selector': '/deployment/creator/id',
                'identity_integration_slug': 'github',
            }
            response = self.client.post(
                '/organizations/engineering/webhooks/',
                json=payload,
            )

        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertEqual(
            data['user_subject_selector'], '/deployment/creator/id'
        )
        self.assertEqual(data['identity_integration_slug'], 'github')

    def test_create_user_subject_selector_without_service(self) -> None:
        """user_subject_selector requires a third-party service."""
        response = self.client.post(
            '/organizations/engineering/webhooks/',
            json={
                'name': 'Test',
                'user_subject_selector': '/foo',
            },
        )
        self.assertEqual(response.status_code, 422)

    def test_create_identity_integration_slug_without_service(self) -> None:
        """identity_integration_slug requires a third-party service."""
        response = self.client.post(
            '/organizations/engineering/webhooks/',
            json={
                'name': 'Test',
                'identity_integration_slug': 'github',
            },
        )
        self.assertEqual(response.status_code, 422)

    def test_create_with_event_type_selector(self) -> None:
        """event_type_selector round-trips through CREATE/GET."""
        record = copy.deepcopy(self.webhook_record)
        record['tps'] = {'name': 'GitHub', 'slug': 'github'}
        record['identifier_selector'] = '/repository/full_name'
        record['event_type_selector'] = 'x-github-event'

        self.mock_db.execute.return_value = [record]
        with (
            self._patch_encryption(),
            mock.patch(
                'imbi.common.graph.parse_agtype', side_effect=lambda x: x
            ),
        ):
            payload = {
                'name': 'GitHub Events',
                'integration_slug': 'github',
                'identifier_selector': '/repository/full_name',
                'event_type_selector': 'x-github-event',
            }
            response = self.client.post(
                '/organizations/engineering/webhooks/',
                json=payload,
            )

        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertEqual(data['event_type_selector'], 'x-github-event')

    def test_create_event_type_selector_without_service(self) -> None:
        """event_type_selector requires a third-party service."""
        response = self.client.post(
            '/organizations/engineering/webhooks/',
            json={
                'name': 'Test',
                'event_type_selector': 'x-github-event',
            },
        )
        self.assertEqual(response.status_code, 422)

    def test_create_with_user_type_selector(self) -> None:
        """user_type_selector round-trips through CREATE/GET."""
        record = copy.deepcopy(self.webhook_record)
        record['tps'] = {'name': 'GitHub', 'slug': 'github'}
        record['identifier_selector'] = '/repository/full_name'
        record['user_type_selector'] = '/sender/type'

        self.mock_db.execute.return_value = [record]
        with (
            self._patch_encryption(),
            mock.patch(
                'imbi.common.graph.parse_agtype', side_effect=lambda x: x
            ),
        ):
            payload = {
                'name': 'GitHub Events',
                'integration_slug': 'github',
                'identifier_selector': '/repository/full_name',
                'user_type_selector': '/sender/type',
            }
            response = self.client.post(
                '/organizations/engineering/webhooks/',
                json=payload,
            )

        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertEqual(data['user_type_selector'], '/sender/type')

        write_params = [
            call.args[1]
            for call in self.mock_db.execute.call_args_list
            if len(call.args) > 1
            and isinstance(call.args[1], dict)
            and 'user_type_selector' in call.args[1]
        ]
        self.assertTrue(
            any(
                params['user_type_selector'] == '/sender/type'
                for params in write_params
            ),
            'CREATE write must pass user_type_selector to the query',
        )

    def test_create_user_type_selector_without_service(self) -> None:
        """user_type_selector requires a third-party service."""
        response = self.client.post(
            '/organizations/engineering/webhooks/',
            json={
                'name': 'Test',
                'user_type_selector': '/sender/type',
            },
        )
        self.assertEqual(response.status_code, 422)

    # -- List --

    def test_list_webhooks(self) -> None:
        self.mock_db.execute.return_value = [self.webhook_record]
        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.get(
                '/organizations/engineering/webhooks/',
            )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIsInstance(data, list)
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]['slug'], 'github-events')
        self.assertEqual(data[0]['id'], 'abc123def4')

    def test_list_webhooks_orders_rules_by_ordinal(self) -> None:
        """AGE can collect() rules out of order when listing an org."""
        record = copy.deepcopy(self.webhook_record)
        record['rules'] = [
            {
                'filter_expression': 'true',
                'handler': 'gateway-actions#h_third',
                'handler_config': '{}',
                'ordinal': 2,
            },
            {
                'filter_expression': 'true',
                'handler': 'gateway-actions#h_first',
                'handler_config': '{}',
                'ordinal': 0,
            },
            {
                'filter_expression': 'true',
                'handler': 'gateway-actions#h_second',
                'handler_config': '{}',
                'ordinal': 1,
            },
        ]
        self.mock_db.execute.return_value = [record]
        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.get(
                '/organizations/engineering/webhooks/',
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [rule['handler'] for rule in response.json()[0]['rules']],
            [
                'gateway-actions#h_first',
                'gateway-actions#h_second',
                'gateway-actions#h_third',
            ],
        )

    def test_list_webhooks_empty(self) -> None:
        self.mock_db.execute.return_value = []
        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.get(
                '/organizations/engineering/webhooks/',
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [])

    # -- Get --

    def test_get_webhook_by_slug(self) -> None:
        self.mock_db.execute.return_value = [self.webhook_record]
        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.get(
                '/organizations/engineering/webhooks/github-events',
            )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['slug'], 'github-events')
        self.assertEqual(data['id'], 'abc123def4')
        self.assertEqual(data['notification_path'], '/abc123def4')

    def test_get_webhook_by_id(self) -> None:
        self.mock_db.execute.return_value = [self.webhook_record]
        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.get(
                '/organizations/engineering/webhooks/abc123def4',
            )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['slug'], 'github-events')

    def test_get_webhook_not_found(self) -> None:
        self.mock_db.execute.return_value = []
        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.get(
                '/organizations/engineering/webhooks/nonexistent',
            )

        self.assertEqual(response.status_code, 404)
        self.assertIn('not found', response.json()['detail'])

    # -- Patch --

    def test_patch_webhook_description(self) -> None:
        existing_record = {
            'webhook': {
                'id': 'abc123def4',
                'name': 'Deploy Hook',
                'slug': 'deploy',
                'description': 'Old',
                'notification_path': '/abc123def4',
                'secret': None,
            },
            'tps': None,
            'identifier_selector': None,
            'rules': [],
        }
        updated_record = {
            'webhook': {
                'id': 'abc123def4',
                'name': 'Deploy Hook',
                'slug': 'deploy',
                'description': 'New desc',
                'notification_path': '/abc123def4',
                'secret': None,
            },
            'tps': None,
            'identifier_selector': None,
            'rules': [],
        }
        self.mock_db.execute.side_effect = [
            [existing_record],
            [updated_record],
            [updated_record],
        ]

        with (
            self._patch_encryption(),
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
        ):
            response = self.client.patch(
                '/organizations/engineering/webhooks/deploy',
                json=[
                    {
                        'op': 'replace',
                        'path': '/description',
                        'value': 'New desc',
                    }
                ],
            )

        self.assertEqual(response.status_code, 200)

    def test_patch_notification_path_rejected(self) -> None:
        """Patching notification_path returns 400."""
        response = self.client.patch(
            '/organizations/engineering/webhooks/deploy',
            json=[
                {
                    'op': 'replace',
                    'path': '/notification_path',
                    'value': '/new-path',
                }
            ],
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('read-only', response.json()['detail'])

    def test_patch_id_rejected(self) -> None:
        """Patching id returns 400."""
        response = self.client.patch(
            '/organizations/engineering/webhooks/deploy',
            json=[
                {
                    'op': 'replace',
                    'path': '/id',
                    'value': 'new-id',
                }
            ],
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('read-only', response.json()['detail'])

    def test_patch_service_change_regenerates_slug(self) -> None:
        """Changing integration_slug auto-regenerates the slug."""
        existing_record = {
            'webhook': {
                'id': 'abc123def4',
                'name': 'Events',
                'slug': 'github-events',
                'description': None,
                'notification_path': '/abc123def4',
                'secret': None,
            },
            'tps': {'slug': 'github', 'name': 'GitHub'},
            'identifier_selector': '/repository/id',
            'rules': [],
        }
        updated_record = {
            'webhook': {
                'id': 'abc123def4',
                'name': 'Events',
                'slug': 'gitlab-events',
                'description': None,
                'notification_path': '/abc123def4',
                'secret': None,
            },
            'tps': {'slug': 'gitlab', 'name': 'GitLab'},
            'identifier_selector': '/repository/id',
            'rules': [],
        }

        self.mock_db.execute.side_effect = [
            [existing_record],
            [{'n': 0}],  # collision check
            [updated_record],
            [updated_record],
        ]

        with (
            self._patch_encryption(),
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
        ):
            response = self.client.patch(
                '/organizations/engineering/webhooks/github-events',
                json=[
                    {
                        'op': 'replace',
                        'path': '/integration_slug',
                        'value': 'gitlab',
                    }
                ],
            )

        self.assertEqual(response.status_code, 200)
        # Verify the write query used the regenerated slug
        write_call_args = self.mock_db.execute.call_args_list[2]
        write_params = write_call_args[0][1]
        self.assertEqual(write_params['slug'], 'gitlab-events')

    def test_patch_explicit_slug_with_service_change(self) -> None:
        """Explicit /slug in same patch takes precedence over auto-regen."""
        existing_record = {
            'webhook': {
                'id': 'abc123def4',
                'name': 'Events',
                'slug': 'github-events',
                'description': None,
                'notification_path': '/abc123def4',
                'secret': None,
            },
            'tps': {'slug': 'github', 'name': 'GitHub'},
            'identifier_selector': '/repository/id',
            'rules': [],
        }
        updated_record = {
            'webhook': {
                'id': 'abc123def4',
                'name': 'Events',
                'slug': 'my-custom-slug',
                'description': None,
                'notification_path': '/abc123def4',
                'secret': None,
            },
            'tps': {'slug': 'gitlab', 'name': 'GitLab'},
            'identifier_selector': '/repository/id',
            'rules': [],
        }

        self.mock_db.execute.side_effect = [
            [existing_record],
            [{'n': 0}],  # collision check
            [updated_record],
            [updated_record],
        ]

        with (
            self._patch_encryption(),
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
        ):
            response = self.client.patch(
                '/organizations/engineering/webhooks/github-events',
                json=[
                    {
                        'op': 'replace',
                        'path': '/integration_slug',
                        'value': 'gitlab',
                    },
                    {
                        'op': 'replace',
                        'path': '/slug',
                        'value': 'my-custom-slug',
                    },
                ],
            )

        self.assertEqual(response.status_code, 200)
        write_call_args = self.mock_db.execute.call_args_list[2]
        write_params = write_call_args[0][1]
        self.assertEqual(write_params['slug'], 'my-custom-slug')

    def test_patch_webhook_not_found(self) -> None:
        self.mock_db.execute.return_value = []

        response = self.client.patch(
            '/organizations/engineering/webhooks/nonexistent',
            json=[{'op': 'replace', 'path': '/description', 'value': 'X'}],
        )

        self.assertEqual(response.status_code, 404)

    def test_patch_webhook_with_tps(self) -> None:
        existing_record = {
            'webhook': {
                'id': 'abc123def4',
                'name': 'GitHub Hook',
                'slug': 'github-hook',
                'description': 'Old desc',
                'notification_path': '/abc123def4',
                'secret': None,
            },
            'tps': {'slug': 'github', 'name': 'GitHub'},
            'identifier_selector': '$.repo',
            'rules': [],
        }
        updated_record = {
            'webhook': {
                'id': 'abc123def4',
                'name': 'GitHub Hook',
                'slug': 'github-hook',
                'description': 'New desc',
                'notification_path': '/abc123def4',
                'secret': None,
            },
            'tps': {'slug': 'github', 'name': 'GitHub'},
            'identifier_selector': '$.repo',
            'rules': [],
        }

        self.mock_db.execute.side_effect = [
            [existing_record],
            [updated_record],
            [updated_record],
        ]

        with (
            self._patch_encryption(),
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
        ):
            response = self.client.patch(
                '/organizations/engineering/webhooks/github-hook',
                json=[
                    {
                        'op': 'replace',
                        'path': '/description',
                        'value': 'New desc',
                    }
                ],
            )

        self.assertEqual(response.status_code, 200)

    def test_patch_identity_fields(self) -> None:
        """Patching identity-related selectors round-trips through the edge."""
        existing_record = {
            'webhook': {
                'id': 'abc123def4',
                'name': 'GitHub Hook',
                'slug': 'github-hook',
                'description': None,
                'notification_path': '/abc123def4',
                'secret': None,
            },
            'tps': {'slug': 'github', 'name': 'GitHub'},
            'identifier_selector': '/repository/full_name',
            'user_subject_selector': None,
            'identity_integration_slug': None,
            'rules': [],
        }
        updated_record = copy.deepcopy(existing_record)
        updated_record['user_subject_selector'] = '/deployment/creator/id'
        updated_record['identity_integration_slug'] = 'github'

        self.mock_db.execute.side_effect = [
            [existing_record],
            [updated_record],
            [updated_record],
        ]

        with (
            self._patch_encryption(),
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
        ):
            response = self.client.patch(
                '/organizations/engineering/webhooks/github-hook',
                json=[
                    {
                        'op': 'replace',
                        'path': '/user_subject_selector',
                        'value': '/deployment/creator/id',
                    },
                    {
                        'op': 'replace',
                        'path': '/identity_integration_slug',
                        'value': 'github',
                    },
                ],
            )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(
            data['user_subject_selector'], '/deployment/creator/id'
        )
        self.assertEqual(data['identity_integration_slug'], 'github')

    def test_patch_event_type_selector(self) -> None:
        """Patching event_type_selector round-trips through the edge."""
        existing_record = {
            'webhook': {
                'id': 'abc123def4',
                'name': 'GitHub Hook',
                'slug': 'github-hook',
                'description': None,
                'notification_path': '/abc123def4',
                'secret': None,
            },
            'tps': {'slug': 'github', 'name': 'GitHub'},
            'identifier_selector': '/repository/full_name',
            'user_subject_selector': None,
            'identity_integration_slug': None,
            'event_type_selector': None,
            'rules': [],
        }
        updated_record = copy.deepcopy(existing_record)
        updated_record['event_type_selector'] = 'x-github-event'

        self.mock_db.execute.side_effect = [
            [existing_record],
            [updated_record],
            [updated_record],
        ]

        with (
            self._patch_encryption(),
            mock.patch(
                'imbi.common.graph.parse_agtype', side_effect=lambda x: x
            ),
        ):
            response = self.client.patch(
                '/organizations/engineering/webhooks/github-hook',
                json=[
                    {
                        'op': 'replace',
                        'path': '/event_type_selector',
                        'value': 'x-github-event',
                    },
                ],
            )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['event_type_selector'], 'x-github-event')

    def test_patch_identity_fields_rejected_without_tps(self) -> None:
        """Setting identity selectors on a TPS-less webhook is a 400.

        WebhookUpdate runs the model-level validator on the patched
        document, so adding ``user_subject_selector`` /
        ``identity_integration_slug`` to a webhook that isn't linked to a
        third-party service must be rejected, the same way the create
        path rejects it. Suggested-by: coderabbitai
        """
        existing_record = {
            'webhook': {
                'id': 'abc123def4',
                'name': 'Solo Hook',
                'slug': 'solo-hook',
                'description': None,
                'notification_path': '/abc123def4',
                'secret': None,
            },
            'tps': None,
            'identifier_selector': None,
            'user_subject_selector': None,
            'identity_integration_slug': None,
            'rules': [],
        }
        self.mock_db.execute.side_effect = [[existing_record]]

        with (
            self._patch_encryption(),
            mock.patch(
                'imbi.common.graph.parse_agtype', side_effect=lambda x: x
            ),
        ):
            response = self.client.patch(
                '/organizations/engineering/webhooks/solo-hook',
                json=[
                    {
                        'op': 'replace',
                        'path': '/user_subject_selector',
                        'value': '/deployment/creator/id',
                    }
                ],
            )

        self.assertEqual(response.status_code, 400)
        self.assertIn('integration_slug', response.json()['detail'])

    def test_patch_identity_integration_slug_rejected_without_tps(
        self,
    ) -> None:
        """Cover the second validator branch on PATCH.

        ``test_patch_identity_fields_rejected_without_tps`` exercises the
        ``user_subject_selector`` branch of ``WebhookUpdate``'s validator;
        this sibling case locks down the same behavior for
        ``identity_integration_slug`` so a regression on either field would
        fail. Suggested-by: coderabbitai
        """
        existing_record = {
            'webhook': {
                'id': 'abc123def4',
                'name': 'Solo Hook',
                'slug': 'solo-hook',
                'description': None,
                'notification_path': '/abc123def4',
                'secret': None,
            },
            'tps': None,
            'identifier_selector': None,
            'user_subject_selector': None,
            'identity_integration_slug': None,
            'rules': [],
        }
        self.mock_db.execute.side_effect = [[existing_record]]

        with (
            self._patch_encryption(),
            mock.patch(
                'imbi.common.graph.parse_agtype', side_effect=lambda x: x
            ),
        ):
            response = self.client.patch(
                '/organizations/engineering/webhooks/solo-hook',
                json=[
                    {
                        'op': 'replace',
                        'path': '/identity_integration_slug',
                        'value': 'github',
                    }
                ],
            )

        self.assertEqual(response.status_code, 400)
        self.assertIn('integration_slug', response.json()['detail'])

    def test_patch_event_type_selector_rejected_without_tps(self) -> None:
        """Setting event_type_selector on a TPS-less webhook is a 400."""
        existing_record = {
            'webhook': {
                'id': 'abc123def4',
                'name': 'Solo Hook',
                'slug': 'solo-hook',
                'description': None,
                'notification_path': '/abc123def4',
                'secret': None,
            },
            'tps': None,
            'identifier_selector': None,
            'user_subject_selector': None,
            'identity_integration_slug': None,
            'event_type_selector': None,
            'rules': [],
        }
        self.mock_db.execute.side_effect = [[existing_record]]

        with (
            self._patch_encryption(),
            mock.patch(
                'imbi.common.graph.parse_agtype', side_effect=lambda x: x
            ),
        ):
            response = self.client.patch(
                '/organizations/engineering/webhooks/solo-hook',
                json=[
                    {
                        'op': 'replace',
                        'path': '/event_type_selector',
                        'value': 'x-github-event',
                    }
                ],
            )

        self.assertEqual(response.status_code, 400)
        self.assertIn('integration_slug', response.json()['detail'])

    def test_patch_webhook_slug_collision_returns_409(self) -> None:
        existing_record = {
            'webhook': {
                'id': 'abc123def4',
                'name': 'Deploy Hook',
                'slug': 'deploy',
                'description': None,
                'notification_path': '/abc123def4',
                'secret': None,
            },
            'tps': None,
            'identifier_selector': None,
            'rules': [],
        }

        self.mock_db.execute.side_effect = [
            [existing_record],
            [{'n': 0}],  # collision check (no cross-id collision)
            psycopg.errors.UniqueViolation(),
        ]

        with (
            self._patch_encryption(),
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
        ):
            response = self.client.patch(
                '/organizations/engineering/webhooks/deploy',
                json=[
                    {
                        'op': 'replace',
                        'path': '/slug',
                        'value': 'other-existing-slug',
                    }
                ],
            )

        self.assertEqual(response.status_code, 409)
        self.assertIn('already exists', response.json()['detail'])

    def test_patch_webhook_encrypt_new_secret(self) -> None:
        existing_record = {
            'webhook': {
                'id': 'abc123def4',
                'name': 'Deploy Hook',
                'slug': 'deploy',
                'description': 'A hook',
                'notification_path': '/abc123def4',
                'secret': None,
            },
            # A secret with no signature needs an integration.
            'tps': {'name': 'GitHub', 'slug': 'github'},
            'identifier_selector': '/repository/id',
            'rules': [],
        }
        updated_record = dict(existing_record)

        self.mock_db.execute.side_effect = [
            [existing_record],
            [updated_record],
            [updated_record],
        ]

        with (
            self._patch_encryption(),
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
        ):
            response = self.client.patch(
                '/organizations/engineering/webhooks/deploy',
                json=[
                    {'op': 'replace', 'path': '/secret', 'value': 'my-secret'}
                ],
            )

        self.assertEqual(response.status_code, 200)
        self.mock_encryptor.encrypt.assert_called_once_with('my-secret')
        # Every patch rewrites the rules, so the patcher owns them now.
        self.assertEqual(self._written_by(), ['admin@example.com'])

    def test_patch_webhook_keeps_secret_when_untouched(self) -> None:
        existing_record = {
            'webhook': {
                'id': 'abc123def4',
                'name': 'Deploy Hook',
                'slug': 'deploy',
                'description': 'A hook',
                'notification_path': '/abc123def4',
                'secret': 'enc:old-secret',
            },
            # A secret with no signature needs an integration.
            'tps': {'name': 'GitHub', 'slug': 'github'},
            'identifier_selector': '/repository/id',
            'rules': [],
        }
        updated_record = dict(existing_record)

        self.mock_db.execute.side_effect = [
            [existing_record],
            [updated_record],
            [updated_record],
        ]

        with (
            self._patch_encryption(),
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
        ):
            response = self.client.patch(
                '/organizations/engineering/webhooks/deploy',
                json=[{'op': 'replace', 'path': '/name', 'value': 'Renamed'}],
            )

        self.assertEqual(response.status_code, 200)
        self.mock_encryptor.encrypt.assert_not_called()
        write_params = self.mock_db.execute.call_args_list[1].args[1]
        self.assertEqual(write_params['secret'], 'enc:old-secret')

    def test_patch_webhook_clear_secret(self) -> None:
        existing_record = {
            'webhook': {
                'id': 'abc123def4',
                'name': 'Deploy Hook',
                'slug': 'deploy',
                'description': 'A hook',
                'notification_path': '/abc123def4',
                'secret': 'enc:old-secret',
            },
            'tps': None,
            'identifier_selector': None,
            'rules': [],
        }
        updated_record = {
            'webhook': {
                'id': 'abc123def4',
                'name': 'Deploy Hook',
                'slug': 'deploy',
                'description': 'A hook',
                'notification_path': '/abc123def4',
                'secret': None,
            },
            'tps': None,
            'identifier_selector': None,
            'rules': [],
        }

        self.mock_db.execute.side_effect = [
            [existing_record],
            [updated_record],
            [updated_record],
        ]

        with (
            self._patch_encryption(),
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
        ):
            response = self.client.patch(
                '/organizations/engineering/webhooks/deploy',
                json=[{'op': 'replace', 'path': '/secret', 'value': None}],
            )

        self.assertEqual(response.status_code, 200)
        self.mock_encryptor.encrypt.assert_not_called()

    def test_patch_org_webhook_signature_needs_secret(self) -> None:
        existing_record = {
            'webhook': {
                'id': 'abc123def4',
                'name': 'Front',
                'slug': 'front',
                'notification_path': '/abc123def4',
                'secret': 'enc:old-secret',
                'signature': {
                    'header': 'x-front-signature',
                    'prefix': '',
                    'secret': 'webhook',
                },
            },
            'tps': None,
            'identifier_selector': None,
            'rules': [],
        }
        for op in (
            {'op': 'replace', 'path': '/secret', 'value': None},
            {'op': 'replace', 'path': '/signature', 'value': None},
        ):
            self.mock_db.execute.side_effect = [[existing_record]]
            with (
                self.subTest(path=op['path']),
                self._patch_encryption(),
                mock.patch(
                    'imbi.common.graph.parse_agtype',
                    side_effect=lambda x: x,
                ),
            ):
                response = self.client.patch(
                    '/organizations/engineering/webhooks/front', json=[op]
                )
                self.assertEqual(response.status_code, 400, response.text)
                self.assertIn('set together', response.text)

    def test_patch_webhook_with_rules(self) -> None:
        existing_record = {
            'webhook': {
                'id': 'abc123def4',
                'name': 'Deploy Hook',
                'slug': 'deploy',
                'description': 'Old',
                'notification_path': '/abc123def4',
                'secret': None,
            },
            'tps': None,
            'identifier_selector': None,
            'rules': json.dumps(
                [
                    {
                        'filter_expression': '$.action == "push"',
                        'handler': 'gateway-actions#update_project',
                        'handler_config': '{}',
                    }
                ]
            ),
        }
        updated_record = {
            'webhook': {
                'id': 'abc123def4',
                'name': 'Deploy Hook',
                'slug': 'deploy',
                'description': 'New',
                'notification_path': '/abc123def4',
                'secret': None,
            },
            'tps': None,
            'identifier_selector': None,
            'rules': [],
        }

        self.mock_db.execute.side_effect = [
            [existing_record],
            [updated_record],
            [updated_record],
        ]

        with (
            self._patch_encryption(),
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
        ):
            response = self.client.patch(
                '/organizations/engineering/webhooks/deploy',
                json=[
                    {'op': 'replace', 'path': '/description', 'value': 'New'}
                ],
            )

        self.assertEqual(response.status_code, 200)

    def test_patch_renumbers_ordinals_from_sorted_rules(self) -> None:
        """A patch rewrites every rule, so a scrambled read would stick.

        The rules the read returns become the JSON-Patch document, and
        the write re-numbers ``ordinal`` from that document's order. If
        the document is not sorted first, patching an unrelated field
        silently reorders handler dispatch.
        """
        existing_record = {
            'webhook': {
                'id': 'abc123def4',
                'name': 'Deploy Hook',
                'slug': 'deploy',
                'description': 'Old',
                'notification_path': '/abc123def4',
                'secret': None,
            },
            'tps': None,
            'identifier_selector': None,
            'rules': json.dumps(
                [
                    {
                        'filter_expression': 'true',
                        'handler': 'gateway-actions#h_second',
                        'handler_config': '{}',
                        'ordinal': 1,
                    },
                    {
                        'filter_expression': 'true',
                        'handler': 'gateway-actions#h_first',
                        'handler_config': '{}',
                        'ordinal': 0,
                    },
                ]
            ),
        }
        updated_record = copy.deepcopy(existing_record)
        updated_record['rules'] = []

        self.mock_db.execute.side_effect = [
            [existing_record],
            [{'id': 'abc123def4'}],
            [updated_record],
        ]

        with (
            self._patch_encryption(),
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
        ):
            response = self.client.patch(
                '/organizations/engineering/webhooks/deploy',
                json=[
                    {'op': 'replace', 'path': '/description', 'value': 'New'}
                ],
            )

        self.assertEqual(response.status_code, 200)
        write_params = self.mock_db.execute.call_args_list[1][0][1]
        self.assertEqual(
            write_params['rule_0_handler'], 'gateway-actions#h_first'
        )
        self.assertEqual(write_params['rule_0_ord'], 0)
        self.assertEqual(
            write_params['rule_1_handler'], 'gateway-actions#h_second'
        )
        self.assertEqual(write_params['rule_1_ord'], 1)

    # -- Delete --

    def test_delete_webhook_by_slug(self) -> None:
        self.mock_db.execute.return_value = [{'deleted': 1}]
        response = self.client.delete(
            '/organizations/engineering/webhooks/github-events',
        )

        self.assertEqual(response.status_code, 204)

    def test_delete_webhook_by_id(self) -> None:
        self.mock_db.execute.return_value = [{'deleted': 1}]
        response = self.client.delete(
            '/organizations/engineering/webhooks/abc123def4',
        )

        self.assertEqual(response.status_code, 204)

    def test_delete_webhook_not_found(self) -> None:
        self.mock_db.execute.return_value = [{'deleted': 0}]
        response = self.client.delete(
            '/organizations/engineering/webhooks/nonexistent',
        )

        self.assertEqual(response.status_code, 404)
        self.assertIn('not found', response.json()['detail'])

    # -- Response building edge cases --

    def test_rules_with_malformed_handler_config(self) -> None:
        record = copy.deepcopy(self.webhook_record)
        record['rules'] = [
            {
                'filter_expression': '$.action',
                'handler': 'gateway-actions#update_project',
                'handler_config': '{not valid json',
            },
        ]

        self.mock_db.execute.return_value = [record]
        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.get(
                '/organizations/engineering/webhooks/github-events',
            )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(len(data['rules']), 1)
        self.assertEqual(data['rules'][0]['handler_config'], {})

    def test_rules_with_null_entries_filtered(self) -> None:
        record = copy.deepcopy(self.webhook_record)
        record['rules'] = [None]

        self.mock_db.execute.return_value = [record]
        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.get(
                '/organizations/engineering/webhooks/github-events',
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['rules'], [])

    def test_rules_with_list_handler_config(self) -> None:
        record = copy.deepcopy(self.webhook_record)
        record['rules'] = [
            {
                'filter_expression': '$.action',
                'handler': 'gateway-actions#update_project',
                'handler_config': json.dumps(['step1', 'step2']),
            },
        ]

        self.mock_db.execute.return_value = [record]
        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.get(
                '/organizations/engineering/webhooks/github-events',
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()['rules'][0]['handler_config'],
            ['step1', 'step2'],
        )

    # -- Identifier collision --

    def test_create_identifier_collision_returns_409(self) -> None:
        """Slug matching an existing webhook id returns 409."""
        self.mock_db.execute.return_value = [{'n': 1}]
        with (
            self._patch_encryption(),
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
        ):
            response = self.client.post(
                '/organizations/engineering/webhooks/',
                json=self.webhook_create_json,
            )

        self.assertEqual(response.status_code, 409)
        self.assertIn('collide', response.json()['detail'])

    def test_patch_identifier_collision_returns_409(self) -> None:
        """Changing slug to one matching an existing webhook id returns 409."""
        existing_record = {
            'webhook': {
                'id': 'abc123def4',
                'name': 'Deploy Hook',
                'slug': 'deploy',
                'description': None,
                'notification_path': '/abc123def4',
                'secret': None,
            },
            'tps': None,
            'identifier_selector': None,
            'rules': [],
        }
        self.mock_db.execute.side_effect = [
            [existing_record],
            [{'n': 1}],  # collision check finds a conflicting id
        ]
        with (
            self._patch_encryption(),
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
        ):
            response = self.client.patch(
                '/organizations/engineering/webhooks/deploy',
                json=[
                    {
                        'op': 'replace',
                        'path': '/slug',
                        'value': 'some-nanoid-value',
                    }
                ],
            )

        self.assertEqual(response.status_code, 409)
        self.assertIn('collide', response.json()['detail'])

    # -- Slug / id generation helpers --

    def test_slugify_basic(self) -> None:
        from imbi.api.endpoints.webhooks import _slugify

        self.assertEqual(_slugify('GitHub Push Events'), 'github-push-events')
        self.assertEqual(_slugify('hello world'), 'hello-world')
        self.assertEqual(_slugify('  spaces  '), 'spaces')
        self.assertEqual(_slugify(''), 'hook')
        self.assertEqual(_slugify('x'), 'x0')

    def test_compute_webhook_slug_with_service(self) -> None:
        from imbi.api.endpoints.webhooks import _compute_webhook_slug

        result = _compute_webhook_slug('github', 'Push Events')
        self.assertEqual(result, 'github-push-events')

    def test_compute_webhook_slug_without_service(self) -> None:
        from imbi.api.endpoints.webhooks import _compute_webhook_slug

        result = _compute_webhook_slug(None, 'Deploy Hook')
        self.assertEqual(result, 'deploy-hook')

    def test_generate_id_is_nanoid(self) -> None:
        from imbi.api.endpoints.webhooks import _generate_id

        generated = _generate_id()
        self.assertEqual(len(generated), 21)
        valid_chars = set(
            '_-0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ'
        )
        self.assertTrue(all(c in valid_chars for c in generated))


class ProjectServicesEndpointsTestCase(support.SharedAppTestCase):
    """Test cases for Project EXISTS_IN service endpoints."""

    def setUp(self) -> None:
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
                'project:read',
                'project:write',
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

        async def locked(_key: str, work: typing.Any) -> typing.Any:
            return await work(self.mock_db.execute)

        self.mock_db.locked.side_effect = locked

        self.client = testclient.TestClient(self.test_app)

        self.service_record: dict[str, str | None] = {
            'service_slug': 'github',
            'service_name': 'GitHub',
            'identifier': 'org/repo',
            'canonical_url': 'https://github.com/org/repo',
        }

    # -- List --

    def test_list_project_services(self) -> None:
        self.mock_db.execute.return_value = [
            self.service_record,
        ]
        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.get(
                '/organizations/engineering/projects/my-project/services/',
            )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIsInstance(data, list)
        self.assertEqual(len(data), 1)
        self.assertEqual(
            data[0]['integration_slug'],
            'github',
        )
        self.assertEqual(data[0]['identifier'], 'org/repo')

    def test_list_project_services_empty(self) -> None:
        self.mock_db.execute.return_value = []
        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.get(
                '/organizations/engineering/projects/my-project/services/',
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [])

    def test_list_without_canonical_url(self) -> None:
        record = copy.deepcopy(self.service_record)
        record['canonical_url'] = None

        self.mock_db.execute.return_value = [record]
        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.get(
                '/organizations/engineering/projects/my-project/services/',
            )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIsNone(data[0]['canonical_url'])

    # -- Create --

    def test_create_project_service(self) -> None:
        self.mock_db.execute.return_value = [
            self.service_record,
        ]
        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.post(
                '/organizations/engineering/projects/my-project/services/',
                json={
                    'integration_slug': 'github',
                    'identifier': 'org/repo',
                    'canonical_url': ('https://github.com/org/repo'),
                },
            )

        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertEqual(
            data['integration_slug'],
            'github',
        )
        self.assertEqual(data['identifier'], 'org/repo')

    def test_create_project_service_not_found(self) -> None:
        self.mock_db.execute.return_value = []
        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.post(
                '/organizations/engineering/projects/my-project/services/',
                json={
                    'integration_slug': 'nonexistent',
                    'identifier': 'org/repo',
                },
            )

        self.assertEqual(response.status_code, 404)
        self.assertIn('not found', response.json()['detail'])

    def test_create_missing_identifier(self) -> None:
        response = self.client.post(
            '/organizations/engineering/projects/my-project/services/',
            json={
                'integration_slug': 'github',
            },
        )
        self.assertEqual(response.status_code, 422)

    def test_create_empty_identifier_rejected(self) -> None:
        response = self.client.post(
            '/organizations/engineering/projects/my-project/services/',
            json={
                'integration_slug': 'github',
                'identifier': '',
            },
        )
        self.assertEqual(response.status_code, 422)

    # -- Delete --

    def test_delete_project_service(self) -> None:
        self.mock_db.execute.return_value = [{'deleted': 1}]
        response = self.client.delete(
            '/organizations/engineering/projects/my-project/services/github',
        )

        self.assertEqual(response.status_code, 204)

    def test_delete_project_service_not_found(self) -> None:
        self.mock_db.execute.return_value = [{'deleted': 0}]
        response = self.client.delete(
            '/organizations/engineering'
            '/projects/my-project/services/nonexistent',
        )

        self.assertEqual(response.status_code, 404)
        self.assertIn('not found', response.json()['detail'])

    # -- Update --

    def test_update_project_service(self) -> None:
        self.mock_db.execute.return_value = [self.service_record]
        merge = mock.AsyncMock(return_value=True)
        with (
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
            mock.patch(
                'imbi.api.endpoints.webhooks.merge_project_links',
                new=merge,
            ),
        ):
            response = self.client.put(
                '/organizations/engineering/projects/my-project/services/github',
                json={
                    'integration_slug': 'github',
                    'identifier': 'org/repo',
                    'canonical_url': 'https://github.com/org/repo',
                    'dashboard_url': 'https://aweber.ghe.com/o/r',
                },
            )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['identifier'], 'org/repo')
        self.assertEqual(data['dashboard_url'], 'https://aweber.ghe.com/o/r')
        merge.assert_awaited_once_with(
            self.mock_db,
            'my-project',
            add={'github': 'https://aweber.ghe.com/o/r'},
        )

    def test_update_project_service_clears_dashboard(self) -> None:
        self.mock_db.execute.return_value = [self.service_record]
        merge = mock.AsyncMock(return_value=True)
        with (
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
            mock.patch(
                'imbi.api.endpoints.webhooks.merge_project_links',
                new=merge,
            ),
        ):
            response = self.client.put(
                '/organizations/engineering/projects/my-project/services/github',
                json={
                    'integration_slug': 'github',
                    'identifier': 'org/repo',
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()['dashboard_url'])
        merge.assert_awaited_once_with(
            self.mock_db, 'my-project', remove=['github']
        )

    def test_update_project_service_not_found(self) -> None:
        self.mock_db.execute.return_value = []
        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.put(
                '/organizations/engineering'
                '/projects/my-project/services/nonexistent',
                json={
                    'integration_slug': 'nonexistent',
                    'identifier': 'org/repo',
                },
            )

        self.assertEqual(response.status_code, 404)
        self.assertIn('not found', response.json()['detail'])

    # -- Dashboard URL folding --

    def test_list_includes_dashboard_url_from_links(self) -> None:
        self.mock_db.execute.return_value = [self.service_record]
        with (
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
            mock.patch(
                'imbi.api.endpoints.webhooks.lookup_project_links',
                new=mock.AsyncMock(
                    return_value={'github': 'https://aweber.ghe.com/o/r'}
                ),
            ),
        ):
            response = self.client.get(
                '/organizations/engineering/projects/my-project/services/',
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()[0]['dashboard_url'],
            'https://aweber.ghe.com/o/r',
        )

    def test_create_with_dashboard_url_writes_link(self) -> None:
        self.mock_db.execute.return_value = [self.service_record]
        with (
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda x: x,
            ),
            mock.patch(
                'imbi.api.endpoints.webhooks.merge_project_links',
                new=mock.AsyncMock(return_value=True),
            ) as merge_links,
        ):
            response = self.client.post(
                '/organizations/engineering/projects/my-project/services/',
                json={
                    'integration_slug': 'github',
                    'identifier': 'org/repo',
                    'canonical_url': 'https://api.github.com/repositories/1',
                    'dashboard_url': 'https://github.com/org/repo',
                },
            )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(
            response.json()['dashboard_url'],
            'https://github.com/org/repo',
        )
        merge_links.assert_awaited_once()
        self.assertEqual(
            merge_links.await_args.kwargs['add'],
            {'github': 'https://github.com/org/repo'},
        )

    def test_delete_clears_dashboard_link(self) -> None:
        self.mock_db.execute.return_value = [{'deleted': 1}]
        with mock.patch(
            'imbi.api.endpoints.webhooks.merge_project_links',
            new=mock.AsyncMock(return_value=True),
        ) as merge_links:
            response = self.client.delete(
                '/organizations/engineering/projects/my-project/services/github',
            )
        self.assertEqual(response.status_code, 204)
        merge_links.assert_awaited_once()
        self.assertEqual(
            list(merge_links.await_args.kwargs['remove']),
            ['github'],
        )


class WorkflowRuleGuardTestCase(support.SharedAppTestCase):
    """Only imbi-workflows writes start_workflow rules (ADR 0021)."""

    setUp = WebhookEndpointsTestCase.setUp
    _patch_encryption = WebhookEndpointsTestCase._patch_encryption

    rule: typing.ClassVar[dict[str, object]] = {
        'filter_expression': 'true',
        'handler': 'gateway-actions#start_workflow',
        'handler_config': {
            'workflow_slug': 'nightly',
            'trigger': 'hook',
            'binding': 'b-1',
        },
    }

    def _existing(self) -> dict[str, object]:
        return {
            'webhook': {
                'id': 'abc123def4',
                'name': 'Deploy Hook',
                'slug': 'deploy',
                'description': 'Old',
                'notification_path': '/abc123def4',
                'secret': None,
            },
            'tps': None,
            'identifier_selector': None,
            'rules': json.dumps(
                [
                    {
                        **self.rule,
                        'handler_config': json.dumps(
                            self.rule['handler_config']
                        ),
                        'ordinal': 0,
                    }
                ]
            ),
        }

    def _patch(self, operations: list[dict[str, object]]) -> typing.Any:
        updated = {**self._existing(), 'rules': []}
        self.mock_db.execute.side_effect = [
            [self._existing()],
            [updated],
            [updated],
        ]
        with (
            self._patch_encryption(),
            mock.patch(
                'imbi.common.graph.parse_agtype', side_effect=lambda x: x
            ),
        ):
            return self.client.patch(
                '/organizations/engineering/webhooks/deploy', json=operations
            )

    def test_person_cannot_create_a_workflow_rule(self) -> None:
        with self._patch_encryption():
            response = self.client.post(
                '/organizations/engineering/webhooks/',
                json={**self.webhook_create_json, 'rules': [self.rule]},
            )
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'workflow_rule_forbidden'
        )
        self.mock_db.execute.assert_not_called()

    def test_person_cannot_edit_or_copy_a_workflow_rule(self) -> None:
        for operations in (
            [
                {
                    'op': 'replace',
                    'path': '/rules/0/filter_expression',
                    'value': 'false',
                }
            ],
            [{'op': 'add', 'path': '/rules/-', 'value': self.rule}],
            [{'op': 'remove', 'path': '/rules/0'}],
        ):
            with self.subTest(operations=operations):
                self.mock_db.reset_mock()
                response = self._patch(operations)
                self.assertEqual(response.status_code, 403, response.text)
                # Only the read of the webhook; nothing was written.
                self.assertEqual(self.mock_db.execute.call_count, 1)

    def test_other_edits_keep_the_workflow_rule(self) -> None:
        response = self._patch(
            [{'op': 'replace', 'path': '/description', 'value': 'New'}]
        )
        self.assertEqual(response.status_code, 200, response.text)

    def test_imbi_workflows_can_write_a_workflow_rule(self) -> None:
        from imbi.api.auth import permissions

        self.auth_context = permissions.AuthContext(
            service_account=models.ServiceAccount(
                slug='imbi-workflows', display_name='Imbi Workflows'
            ),
            auth_method='client_credentials',
            permissions={'webhook:update'},
        )
        response = self._patch(
            [
                {
                    'op': 'replace',
                    'path': '/rules/0/filter_expression',
                    'value': 'false',
                }
            ]
        )
        self.assertEqual(response.status_code, 200, response.text)
