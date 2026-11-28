"""Tests for the AI provider endpoints of an organization."""

import datetime
import json
import typing
from unittest import mock

import fastapi.testclient
import psycopg.errors

from apps.api.tests import support
from imbi.api import models, secret_broker, settings
from imbi.api.auth import organizations, permissions
from imbi.api.endpoints import ai_providers
from imbi.api.llm import tokens
from imbi.api.secret_broker import identity
from imbi.common import graph
from imbi.common import models as common_models
from imbi.common.llm import discovery, generate
from imbi.common.llm import resolve as llm_resolve
from imbi.common.llm import tokens as common_tokens
from imbi.common.prompts import resolve as prompt_resolve

ORG = 'acme'
#: The id that the mocked membership check gives ``ORG``.
ORG_ID = 'org-1'
BASE = f'/organizations/{ORG}/ai-providers'


class QueryRouter:
    """Dispatch ``db.execute`` calls by a substring of the query text.

    The provider endpoints issue several distinct queries per request
    (fetch, counts, uniqueness check, write), so a single
    ``return_value`` cannot express a scenario. Rules are matched in
    order and the first hit wins; an unmatched query returns ``[]``.
    """

    def __init__(self, *rules: tuple[str, typing.Any]) -> None:
        self.rules = list(rules)
        self.calls: list[tuple[str, dict[str, typing.Any]]] = []

    def __call__(
        self,
        query: str,
        params: dict[str, typing.Any] | None = None,
        columns: list[str] | None = None,
        raw: bool = False,
    ) -> list[dict[str, typing.Any]]:
        """Return the rows for ``query``; used as an ``AsyncMock`` side effect.

        Deliberately synchronous: ``AsyncMock`` awaits on the caller's
        behalf and uses a plain side effect's return value as the awaited
        result.
        """
        self.calls.append((query, dict(params or {})))
        for needle, result in self.rules:
            if needle in query:
                return _with_org(result)
        return []

    def params_for(self, needle: str) -> dict[str, typing.Any]:
        """Return the params of the first recorded matching call."""
        for query, params in self.calls:
            if needle in query:
                return params
        raise AssertionError(f'no query matched {needle!r}')


def org_props(**overrides: typing.Any) -> dict[str, typing.Any]:
    """Return a default Organization vertex property dict."""
    return {'id': ORG_ID, 'name': 'Acme', 'slug': ORG, **overrides}


def _with_org(result: typing.Any) -> typing.Any:
    """Give each provider or model row the organization row ``o``.

    The catalog queries return the organization with the node; a test
    that sets ``o`` itself keeps it.
    """
    if not isinstance(result, list):
        return result
    return [
        {'o': org_props(), **row}
        if isinstance(row, dict) and ('p' in row or 'm' in row)
        else row
        for row in typing.cast('list[typing.Any]', result)
    ]


# The read queries are matched by their exact template, because the
# update and delete queries embed the same ``MATCH`` and a substring
# rule would shadow them.
GET_PROVIDER = llm_resolve.PROVIDER_QUERY
LIST_PROVIDERS = ai_providers._LIST_QUERY
SLUG_TAKEN = ai_providers._SLUG_TAKEN_QUERY
COUNTS = ai_providers._COUNTS_QUERY
CONFIGURED = ai_providers._CONFIGURED_QUERY
MODEL_TYPES = ai_providers._MODEL_TYPES_QUERY
SERVICE_PROVIDER = ai_providers._SERVICE_QUERY
CREATE = 'CREATE (p:AIProvider'
UPDATE = 'SET p.'
DELETE = 'DETACH DELETE p'


def provider_props(**overrides: typing.Any) -> dict[str, typing.Any]:
    """Return a default AIProvider vertex property dict."""
    data: dict[str, typing.Any] = {
        'id': 'prv-1',
        'name': 'Anthropic',
        'slug': 'anthropic',
        'description': None,
        'icon': None,
        'driver': 'anthropic',
        'base_url': None,
        'enabled': True,
        'credentials_encrypted': None,
        'credential_hint': None,
        'credential_updated_at': None,
        'region': None,
        'project_id': None,
        'created_at': '2026-09-01T12:00:00Z',
        'updated_at': '2026-09-01T12:00:00Z',
    }
    data.update(overrides)
    return data


class AIProviderTestBase(support.SharedAppTestCase):
    """Shared fixture: admin principal, mocked graph, patched agtype."""

    is_admin = True

    def setUp(self) -> None:
        self.user = models.User(
            email='admin@example.com',
            display_name='Admin User',
            password_hash='$argon2id$hashed',
            is_active=True,
            is_admin=self.is_admin,
            is_service_account=False,
            created_at=datetime.datetime.now(datetime.UTC),
        )
        self.auth_context = permissions.AuthContext(
            user=self.user,
            session_id='test-session',
            auth_method='jwt',
            permissions=set(),
        )

        async def mock_get_current_user() -> permissions.AuthContext:
            return self.auth_context

        self.test_app.dependency_overrides[permissions.get_current_user] = (
            mock_get_current_user
        )
        # Membership and the per-org permissions are tested in
        # OrgScopeTestCase; here the caller is a member of ``ORG``.
        self.test_app.dependency_overrides[organizations.member_org_id] = (
            lambda: ORG_ID
        )
        self.mock_db = mock.AsyncMock(spec=graph.Graph)
        # The organization of a new provider.
        self.mock_db.match.return_value = [
            common_models.Organization.model_validate(org_props())
        ]
        self.test_app.dependency_overrides[graph._inject_graph] = lambda: (
            self.mock_db
        )
        self.mock_store = mock.AsyncMock()
        self.test_app.dependency_overrides[secret_broker._inject_store] = (
            lambda: self.mock_store
        )
        self.client = fastapi.testclient.TestClient(self.test_app)
        patcher = mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        cache = mock.patch.object(tokens, 'CACHE', common_tokens.TokenCache())
        cache.start()
        self.addCleanup(cache.stop)

    def route(self, *rules: tuple[str, typing.Any]) -> QueryRouter:
        """Install a :class:`QueryRouter` as the mocked ``execute``."""
        router = QueryRouter(*rules)
        self.mock_db.execute.side_effect = router
        return router


class DriverCatalogTestCase(AIProviderTestBase):
    """The static driver catalog endpoint."""

    def test_lists_every_driver(self) -> None:
        """Every driver is returned with its capability flags."""
        response = self.client.get('/ai-provider-drivers')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(
            {entry['slug'] for entry in data},
            {
                'anthropic',
                'openai',
                'openai_compatible',
                'bedrock',
                'vertex',
                'typesafe',
            },
        )
        by_slug = {entry['slug']: entry for entry in data}
        self.assertTrue(by_slug['openai_compatible']['requires_base_url'])
        self.assertTrue(by_slug['bedrock']['supports_iam'])
        self.assertTrue(by_slug['bedrock']['supports_discovery'])
        self.assertTrue(by_slug['vertex']['supports_discovery'])
        self.assertEqual(by_slug['anthropic']['model_types'], ['generative'])
        self.assertEqual(by_slug['typesafe']['model_types'], ['decision'])
        self.assertFalse(by_slug['typesafe']['supports_discovery'])
        self.assertEqual(
            by_slug['typesafe']['default_base_url'],
            'https://api.typesafe.ai/v1',
        )


class CreateProviderTestCase(AIProviderTestBase):
    """``POST /ai-providers``."""

    def test_create_encrypts_key_and_never_echoes_it(self) -> None:
        """The plaintext key is encrypted, hinted, and not returned."""
        stored = provider_props(
            credentials_encrypted='enc:sk-test-abcd',
            credential_hint='abcd',
            credential_updated_at='2026-09-01T12:00:00Z',
        )
        router = self.route((CREATE, [{'p': stored}]))
        with mock.patch(
            'imbi.api.endpoints.ai_providers.encrypt_config_value',
            side_effect=lambda v: None if v is None else f'enc:{v}',
        ) as enc:
            response = self.client.post(
                BASE + '/',
                json={
                    'name': 'Anthropic',
                    'driver': 'anthropic',
                    'api_key': 'sk-test-abcd',
                },
            )
        self.assertEqual(response.status_code, 201)
        self.assertNotIn('sk-test-abcd', response.text)
        data = response.json()
        self.assertEqual(data['slug'], 'anthropic')
        self.assertEqual(data['credential_hint'], 'abcd')
        self.assertTrue(data['has_credentials'])
        self.assertEqual(data['auth_kind'], 'api_key')
        self.assertTrue(data['is_builtin_driver'])
        enc.assert_any_call('sk-test-abcd')
        persisted = router.params_for(CREATE)
        self.assertEqual(
            persisted['credentials_encrypted'], 'enc:sk-test-abcd'
        )
        self.assertNotIn('api_key', persisted)

    def test_create_rejects_a_bad_vertex_location(self) -> None:
        """A Vertex region and project ID go into the URL."""
        for field, value in (
            ('region', 'us-central1.evil.example'),
            ('project_id', 'p/../x'),
        ):
            with self.subTest(field=field):
                self.route()
                response = self.client.post(
                    BASE + '/',
                    json={'name': 'V', 'driver': 'vertex', field: value},
                )
                self.assertEqual(response.status_code, 422)

    def test_create_without_key_reports_none(self) -> None:
        """A provider with no key and no IAM support has no auth."""
        self.route((CREATE, [{'p': provider_props()}]))
        response = self.client.post(
            BASE + '/', json={'name': 'Anthropic', 'driver': 'anthropic'}
        )
        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertEqual(data['auth_kind'], 'none')
        self.assertFalse(data['has_credentials'])

    def test_bedrock_reports_iam_only_with_platform_credentials(
        self,
    ) -> None:
        """A bedrock provider uses the AWS credentials of the process
        only with ``use_platform_credentials``."""
        for flag, kind in ((False, 'none'), (True, 'iam')):
            with self.subTest(flag=flag):
                self.route(
                    (
                        CREATE,
                        [
                            {
                                'p': provider_props(
                                    driver='bedrock',
                                    name='Bedrock',
                                    slug='bedrock',
                                    region='us-east-1',
                                    use_platform_credentials=flag,
                                )
                            }
                        ],
                    )
                )
                response = self.client.post(
                    BASE + '/',
                    json={
                        'name': 'Bedrock',
                        'driver': 'bedrock',
                        'region': 'us-east-1',
                        'use_platform_credentials': flag,
                    },
                )
                self.assertEqual(response.status_code, 201, response.text)
                self.assertEqual(response.json()['auth_kind'], kind)

    def test_openai_compatible_requires_base_url(self) -> None:
        """``openai_compatible`` has no default endpoint to fall back on."""
        self.route()
        response = self.client.post(
            BASE + '/', json={'name': 'vLLM', 'driver': 'openai_compatible'}
        )
        self.assertEqual(response.status_code, 422)

    def test_rejects_non_http_base_url(self) -> None:
        """Only http and https are accepted."""
        self.route()
        response = self.client.post(
            BASE + '/',
            json={
                'name': 'vLLM',
                'driver': 'openai_compatible',
                'base_url': 'file:///etc/passwd',
            },
        )
        self.assertEqual(response.status_code, 422)

    def test_rejects_base_url_with_userinfo(self) -> None:
        """A base URL must not smuggle credentials."""
        self.route()
        response = self.client.post(
            BASE + '/',
            json={
                'name': 'vLLM',
                'driver': 'openai_compatible',
                'base_url': 'https://key@vllm.example.com/v1',
            },
        )
        self.assertEqual(response.status_code, 422)

    def test_accepts_valid_base_url(self) -> None:
        """A plain https endpoint is accepted and is not built-in."""
        self.route(
            (
                CREATE,
                [
                    {
                        'p': provider_props(
                            driver='openai_compatible',
                            name='vLLM',
                            slug='vllm',
                            base_url='https://vllm.example.com/v1',
                        )
                    }
                ],
            )
        )
        response = self.client.post(
            BASE + '/',
            json={
                'name': 'vLLM',
                'driver': 'openai_compatible',
                'base_url': 'https://vllm.example.com/v1',
            },
        )
        self.assertEqual(response.status_code, 201)
        self.assertFalse(response.json()['is_builtin_driver'])

    def test_default_base_url_is_stored_as_null(self) -> None:
        """The driver default means "no base_url" (#600)."""
        router = self.route((CREATE, [{'p': provider_props()}]))
        response = self.client.post(
            BASE + '/',
            json={
                'name': 'Anthropic',
                'driver': 'anthropic',
                'base_url': 'https://api.anthropic.com/',
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertIsNone(router.params_for(CREATE)['base_url'])

    def test_duplicate_slug_conflicts(self) -> None:
        """Slugs are unique across the installation."""
        self.route((SLUG_TAKEN, [{'id': 'prv-other'}]))
        response = self.client.post(
            BASE + '/', json={'name': 'Anthropic', 'driver': 'anthropic'}
        )
        self.assertEqual(response.status_code, 409)

    def test_concurrent_duplicate_slug_conflicts(self) -> None:
        """A slug claimed between the check and the write is a 409.

        The pre-check cannot see a concurrent create; the unique graph
        index can, and its violation must map to 409, not 500.
        """
        router = QueryRouter()

        def execute(
            query: str,
            params: dict[str, typing.Any] | None = None,
            columns: list[str] | None = None,
            raw: bool = False,
        ) -> list[dict[str, typing.Any]]:
            if CREATE in query:
                raise psycopg.errors.UniqueViolation('duplicate key')
            return router(query, params, columns, raw)

        self.mock_db.execute.side_effect = execute
        response = self.client.post(
            BASE + '/', json={'name': 'Anthropic', 'driver': 'anthropic'}
        )
        self.assertEqual(response.status_code, 409)


class ReadProviderTestCase(AIProviderTestBase):
    """``GET`` list and detail."""

    def test_list_carries_model_counts(self) -> None:
        """Counts come from the models each provider serves."""
        self.route(
            (LIST_PROVIDERS, [{'p': provider_props()}]),
            (
                COUNTS,
                [
                    {'provider_id': 'prv-1', 'enabled': True},
                    {'provider_id': 'prv-1', 'enabled': False},
                ],
            ),
        )
        response = self.client.get(BASE + '/')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]['model_count'], 2)
        self.assertEqual(data[0]['enabled_model_count'], 1)

    def test_list_is_ordered_by_name(self) -> None:
        """Providers come back alphabetically."""
        self.route(
            (
                LIST_PROVIDERS,
                [
                    {'p': provider_props(id='b', name='Zeta', slug='zeta')},
                    {'p': provider_props(id='a', name='Alpha', slug='alpha')},
                ],
            )
        )
        response = self.client.get(BASE + '/')
        self.assertEqual(
            [entry['name'] for entry in response.json()], ['Alpha', 'Zeta']
        )

    def test_get_returns_provider(self) -> None:
        """A configured provider is returned."""
        self.route((GET_PROVIDER, [{'p': provider_props()}]))
        response = self.client.get(f'{BASE}/prv-1')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['id'], 'prv-1')


class PatchProviderTestCase(AIProviderTestBase):
    """``PATCH`` with RFC 6902 operations."""

    def test_rename(self) -> None:
        """A replace on /name is persisted."""
        router = self.route(
            (GET_PROVIDER, [{'p': provider_props()}]),
            (UPDATE, [{'p': provider_props(name='Claude')}]),
        )
        response = self.client.patch(
            f'{BASE}/prv-1',
            json=[{'op': 'replace', 'path': '/name', 'value': 'Claude'}],
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['name'], 'Claude')
        self.assertEqual(router.params_for(UPDATE)['name'], 'Claude')

    def test_patch_rejects_a_region_that_changes_the_host(self) -> None:
        """A region is part of a host name, so its shape is checked."""
        self.route((GET_PROVIDER, [{'p': provider_props(driver='bedrock')}]))
        response = self.client.patch(
            f'{BASE}/prv-1',
            json=[
                {
                    'op': 'replace',
                    'path': '/region',
                    'value': 'evil.example/x#',
                }
            ],
        )
        self.assertEqual(response.status_code, 422)
        self.assertIn('not a valid AWS region', response.json()['detail'])

    def test_patch_preserves_credentials(self) -> None:
        """An unrelated patch leaves the stored key untouched."""
        existing = provider_props(
            credentials_encrypted='enc:old', credential_hint='9999'
        )
        router = self.route(
            (GET_PROVIDER, [{'p': existing}]),
            (UPDATE, [{'p': existing}]),
        )
        response = self.client.patch(
            f'{BASE}/prv-1',
            json=[{'op': 'replace', 'path': '/enabled', 'value': False}],
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            router.params_for(UPDATE)['credentials_encrypted'], 'enc:old'
        )
        self.assertEqual(response.json()['credential_hint'], '9999')

    def test_patch_rejects_a_credential_path(self) -> None:
        """A patch aimed at credential state is refused, not ignored."""
        for path in (
            '/credentials_encrypted',
            '/credential_hint',
            '/credential_updated_at',
        ):
            with self.subTest(path=path):
                self.route((GET_PROVIDER, [{'p': provider_props()}]))
                response = self.client.patch(
                    f'{BASE}/prv-1',
                    json=[{'op': 'add', 'path': path, 'value': 'x'}],
                )
                self.assertEqual(response.status_code, 400)

    def test_patch_rejects_a_derived_path(self) -> None:
        """Derived response fields are not writable either."""
        self.route((GET_PROVIDER, [{'p': provider_props()}]))
        response = self.client.patch(
            f'{BASE}/prv-1',
            json=[{'op': 'add', 'path': '/model_count', 'value': 99}],
        )
        self.assertEqual(response.status_code, 400)

    def test_patch_slug_collision_conflicts(self) -> None:
        """Renaming onto another provider's slug is a conflict."""
        self.route(
            (GET_PROVIDER, [{'p': provider_props()}]),
            (SLUG_TAKEN, [{'id': 'prv-2'}]),
        )
        response = self.client.patch(
            f'{BASE}/prv-1',
            json=[{'op': 'replace', 'path': '/slug', 'value': 'openai'}],
        )
        self.assertEqual(response.status_code, 409)

    def test_patch_driver_rejects_unserved_model_type(self) -> None:
        """A new driver must serve the type of every served model."""
        self.route(
            (GET_PROVIDER, [{'p': provider_props()}]),
            (MODEL_TYPES, [{'model_type': 'generative'}]),
        )
        response = self.client.patch(
            f'{BASE}/prv-1',
            json=[{'op': 'replace', 'path': '/driver', 'value': 'typesafe'}],
        )
        self.assertEqual(response.status_code, 409)
        self.assertIn("'generative'", response.json()['detail'])

    def test_patch_driver_allows_served_model_types(self) -> None:
        """A driver change is accepted when it serves every model."""
        router = self.route(
            (GET_PROVIDER, [{'p': provider_props()}]),
            (MODEL_TYPES, [{'model_type': 'generative'}]),
            (UPDATE, [{'p': provider_props(driver='openai')}]),
        )
        response = self.client.patch(
            f'{BASE}/prv-1',
            json=[{'op': 'replace', 'path': '/driver', 'value': 'openai'}],
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(router.params_for(MODEL_TYPES)['id'], 'prv-1')

    def test_patch_invalid_base_url_is_422(self) -> None:
        """A patched base URL is validated like a created one."""
        self.route((GET_PROVIDER, [{'p': provider_props()}]))
        response = self.client.patch(
            f'{BASE}/prv-1',
            json=[
                {
                    'op': 'replace',
                    'path': '/base_url',
                    'value': 'ftp://example.com',
                }
            ],
        )
        self.assertEqual(response.status_code, 422)


class DeleteProviderTestCase(AIProviderTestBase):
    """``DELETE`` and its no-cascade rule."""

    def test_delete_without_models(self) -> None:
        """An unreferenced provider is removed."""
        self.route(
            (GET_PROVIDER, [{'p': provider_props()}]),
            (DELETE, [{'p': provider_props()}]),
        )
        response = self.client.delete(f'{BASE}/prv-1')
        self.assertEqual(response.status_code, 204)

    def test_delete_with_models_conflicts(self) -> None:
        """A provider that still serves models cannot be deleted."""
        self.route(
            (GET_PROVIDER, [{'p': provider_props()}]),
            (COUNTS, [{'provider_id': 'prv-1', 'enabled': True}]),
        )
        response = self.client.delete(f'{BASE}/prv-1')
        self.assertEqual(response.status_code, 409)


class CredentialsTestCase(AIProviderTestBase):
    """``PUT`` / ``DELETE`` on the credentials sub-resource."""

    def test_put_sets_ciphertext_hint_and_timestamp(self) -> None:
        """All three credential fields are written together."""
        router = self.route(
            (GET_PROVIDER, [{'p': provider_props()}]),
            (
                UPDATE,
                [
                    {
                        'p': provider_props(
                            credentials_encrypted='enc:sk-live-wxyz',
                            credential_hint='wxyz',
                            credential_updated_at='2026-09-04T00:00:00Z',
                        )
                    }
                ],
            ),
        )
        with mock.patch(
            'imbi.api.endpoints.ai_providers.encrypt_config_value',
            side_effect=lambda v: None if v is None else f'enc:{v}',
        ):
            response = self.client.put(
                f'{BASE}/prv-1/credentials',
                json={'api_key': 'sk-live-wxyz'},
            )
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('sk-live-wxyz', response.text)
        data = response.json()
        self.assertEqual(data['credential_hint'], 'wxyz')
        self.assertTrue(data['has_credentials'])
        persisted = router.params_for(UPDATE)
        self.assertEqual(
            persisted['credentials_encrypted'], 'enc:sk-live-wxyz'
        )
        self.assertEqual(persisted['credential_hint'], 'wxyz')
        self.assertIsNotNone(persisted['credential_updated_at'])

    def test_short_key_stores_no_hint(self) -> None:
        """Four trailing characters of a short key is too much of it."""
        router = self.route(
            (GET_PROVIDER, [{'p': provider_props()}]),
            (UPDATE, [{'p': provider_props()}]),
        )
        with mock.patch(
            'imbi.api.endpoints.ai_providers.encrypt_config_value',
            side_effect=lambda v: None if v is None else f'enc:{v}',
        ):
            response = self.client.put(
                f'{BASE}/prv-1/credentials', json={'api_key': 'sk-123'}
            )
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(router.params_for(UPDATE)['credential_hint'])
        self.assertIsNotNone(
            router.params_for(UPDATE)['credentials_encrypted']
        )

    def test_put_rejects_empty_key(self) -> None:
        """An empty key is a validation error, not a silent clear."""
        self.route((GET_PROVIDER, [{'p': provider_props()}]))
        response = self.client.put(
            f'{BASE}/prv-1/credentials', json={'api_key': ''}
        )
        self.assertEqual(response.status_code, 422)

    def test_delete_clears_all_three_fields(self) -> None:
        """Removing a key clears its ciphertext, hint, and timestamp."""
        router = self.route(
            (
                GET_PROVIDER,
                [
                    {
                        'p': provider_props(
                            credentials_encrypted='enc:old',
                            credential_hint='9999',
                            credential_updated_at='2026-09-01T12:00:00Z',
                        )
                    }
                ],
            ),
            (UPDATE, [{'p': provider_props()}]),
        )
        response = self.client.delete(f'{BASE}/prv-1/credentials')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertFalse(data['has_credentials'])
        self.assertIsNone(data['credential_hint'])
        persisted = router.params_for(UPDATE)
        self.assertIsNone(persisted['credentials_encrypted'])
        self.assertIsNone(persisted['credential_hint'])
        self.assertIsNone(persisted['credential_updated_at'])


class DiscoveryTestCase(AIProviderTestBase):
    """``POST /{id}/discover``."""

    def test_requires_credentials(self) -> None:
        """Discovery needs a stored key to authenticate with."""
        self.route((GET_PROVIDER, [{'p': provider_props()}]))
        response = self.client.post(f'{BASE}/prv-1/discover')
        self.assertEqual(response.status_code, 409)

    def test_rejects_driver_without_discovery(self) -> None:
        """TypeSafe has no list-models support."""
        self.route(
            (
                GET_PROVIDER,
                [
                    {
                        'p': provider_props(
                            driver='typesafe',
                            credentials_encrypted='enc:key',
                        )
                    }
                ],
            )
        )
        response = self.client.post(f'{BASE}/prv-1/discover')
        self.assertEqual(response.status_code, 422)

    def test_bedrock_without_platform_credentials_is_409(self) -> None:
        """Bedrock with no key and no flag never signs with the AWS
        credentials of the process."""
        self.route(
            (
                GET_PROVIDER,
                [{'p': provider_props(driver='bedrock', region='us-east-1')}],
            )
        )
        with mock.patch(
            'imbi.api.llm.generate.sigv4', new_callable=mock.AsyncMock
        ) as sigv4:
            response = self.client.post(f'{BASE}/prv-1/discover')
        self.assertEqual(response.status_code, 409, response.text)
        sigv4.assert_not_awaited()

    def test_bedrock_without_a_key_signs_with_sigv4(self) -> None:
        """Bedrock with no key and ``use_platform_credentials`` uses the
        AWS credentials of the process."""
        self.route(
            (
                GET_PROVIDER,
                [
                    {
                        'p': provider_props(
                            driver='bedrock',
                            region='us-east-1',
                            use_platform_credentials=True,
                        )
                    }
                ],
            ),
            (CONFIGURED, []),
        )
        signer = object()
        with (
            mock.patch(
                'imbi.api.llm.generate.sigv4',
                new_callable=mock.AsyncMock,
                return_value=signer,
            ) as sigv4,
            mock.patch(
                'imbi.common.llm.discovery.list_models',
                new_callable=mock.AsyncMock,
                return_value=[],
            ) as list_models,
        ):
            response = self.client.post(f'{BASE}/prv-1/discover')
        self.assertEqual(response.status_code, 200)
        sigv4.assert_awaited_once_with('us-east-1')
        list_models.assert_awaited_once_with(
            'bedrock', '', None, bearer=False, region='us-east-1', auth=signer
        )

    def test_vertex_refused_key_is_422(self) -> None:
        """An express key that may not list models is a 422."""
        self.route(
            (
                GET_PROVIDER,
                [
                    {
                        'p': provider_props(
                            driver='vertex', credentials_encrypted='enc:key'
                        )
                    }
                ],
            )
        )
        with (
            mock.patch(
                'imbi.api.llm.generate.decrypt_config_value',
                return_value='gk',
            ),
            mock.patch(
                'imbi.common.llm.discovery.list_models',
                new_callable=mock.AsyncMock,
                side_effect=discovery.DiscoveryRefused('refused', 403),
            ),
        ):
            response = self.client.post(f'{BASE}/prv-1/discover')
        self.assertEqual(response.status_code, 422)

    def test_bedrock_without_aws_credentials_is_502(self) -> None:
        """No key and no AWS credentials is a clear failure."""
        self.route(
            (
                GET_PROVIDER,
                [
                    {
                        'p': provider_props(
                            driver='bedrock',
                            region='us-east-1',
                            use_platform_credentials=True,
                        )
                    }
                ],
            )
        )
        with mock.patch(
            'imbi.api.llm.generate.sigv4',
            new_callable=mock.AsyncMock,
            side_effect=generate.GenerateError('provider_misconfigured'),
        ):
            response = self.client.post(f'{BASE}/prv-1/discover')
        self.assertEqual(response.status_code, 502)
        self.assertIn('provider_misconfigured', response.json()['detail'])

    def test_provider_failure_is_502_without_the_key(self) -> None:
        """A failing call surfaces a sanitized message."""
        self.route(
            (
                GET_PROVIDER,
                [{'p': provider_props(credentials_encrypted='enc:key')}],
            )
        )
        with (
            mock.patch(
                'imbi.api.llm.generate.decrypt_config_value',
                return_value='sk-secret-1234',
            ),
            mock.patch(
                'imbi.common.llm.discovery.list_models',
                new_callable=mock.AsyncMock,
                side_effect=discovery.DiscoveryError(
                    'The anthropic endpoint returned HTTP 401'
                ),
            ),
        ):
            response = self.client.post(f'{BASE}/prv-1/discover')
        self.assertEqual(response.status_code, 502)
        self.assertNotIn('sk-secret-1234', response.text)
        self.assertIn('HTTP 401', response.json()['detail'])

    def test_flags_already_configured_models(self) -> None:
        """Models already in the catalog are marked, not filtered out."""
        self.route(
            (
                GET_PROVIDER,
                [{'p': provider_props(credentials_encrypted='enc:key')}],
            ),
            (CONFIGURED, [{'model_id': 'claude-opus-5'}]),
        )
        found = [
            discovery.DiscoveredModel(
                model_id='claude-opus-5',
                display_name='Claude Opus 5',
                context_window=200000,
                max_output_tokens=64000,
            ),
            discovery.DiscoveredModel(
                model_id='claude-haiku-4-5',
                display_name='Claude Haiku 4.5',
            ),
        ]
        with (
            mock.patch(
                'imbi.api.llm.generate.decrypt_config_value',
                return_value='sk-secret-1234',
            ),
            mock.patch(
                'imbi.common.llm.discovery.list_models',
                new_callable=mock.AsyncMock,
                return_value=found,
            ),
        ):
            response = self.client.post(f'{BASE}/prv-1/discover')
        self.assertEqual(response.status_code, 200)
        data = response.json()['models']
        self.assertEqual(
            {entry['model_id']: entry['already_configured'] for entry in data},
            {'claude-opus-5': True, 'claude-haiku-4-5': False},
        )
        self.assertEqual(data[0]['context_window'], 200000)


class ProviderPermissionTestCase(AIProviderTestBase):
    """Permission enforcement for a non-admin principal."""

    is_admin = False

    def test_list_denied(self) -> None:
        """Listing needs ai_model:read."""
        self.route()
        self.assertEqual(self.client.get(BASE + '/').status_code, 403)

    def test_drivers_denied(self) -> None:
        """The driver catalog needs ai_model:read."""
        self.assertEqual(
            self.client.get('/ai-provider-drivers').status_code, 403
        )

    def test_create_denied(self) -> None:
        """Creating needs ai_model:create."""
        self.route()
        response = self.client.post(
            BASE + '/', json={'name': 'Anthropic', 'driver': 'anthropic'}
        )
        self.assertEqual(response.status_code, 403)

    def test_delete_denied(self) -> None:
        """Deleting needs ai_model:delete."""
        self.route()
        self.assertEqual(self.client.delete(f'{BASE}/prv-1').status_code, 403)

    def test_update_does_not_imply_credentials(self) -> None:
        """``ai_model:update`` must not grant key replacement."""
        self.auth_context.permissions = {'ai_model:update', 'ai_model:read'}
        self.route((GET_PROVIDER, [{'p': provider_props()}]))
        response = self.client.put(
            f'{BASE}/prv-1/credentials', json={'api_key': 'sk-1234'}
        )
        self.assertEqual(response.status_code, 403)

    def test_credentials_permission_allows_the_write(self) -> None:
        """``ai_model:credentials`` is what unlocks the route."""
        self.auth_context.permissions = {'ai_model:credentials'}
        self.route(
            (GET_PROVIDER, [{'p': provider_props()}]),
            (UPDATE, [{'p': provider_props(credential_hint='1234')}]),
        )
        with mock.patch(
            'imbi.api.endpoints.ai_providers.encrypt_config_value',
            side_effect=lambda v: None if v is None else f'enc:{v}',
        ):
            response = self.client.put(
                f'{BASE}/prv-1/credentials', json={'api_key': 'sk-1234'}
            )
        self.assertEqual(response.status_code, 200)

    def test_read_permission_allows_listing(self) -> None:
        """``ai_model:read`` is enough to list."""
        self.auth_context.permissions = {'ai_model:read'}
        self.route()
        self.assertEqual(self.client.get(BASE + '/').status_code, 200)

    def test_read_does_not_unlock_discovery(self) -> None:
        """Discovery spends the stored key, so it needs ``ai_model:create``."""
        self.auth_context.permissions = {'ai_model:read'}
        self.route((GET_PROVIDER, [{'p': provider_props()}]))
        response = self.client.post(f'{BASE}/prv-1/discover')
        self.assertEqual(response.status_code, 403)


TARGET = {'service_account_id': 'svc-1'}
WIF = {'organization_id': 'org-1', 'target': TARGET}
SOURCE = {
    'type': 'fake',
    'config': {},
    'updated_at': '2026-11-06T00:00:00Z',
}


class InsecureHttpTestCase(AIProviderTestBase):
    """``allow_insecure_http``: ``openai_compatible`` only, and a change
    needs ``ai_model:credentials`` (ADR 0022 amendment)."""

    is_admin = False

    GATEWAY: typing.ClassVar[dict[str, typing.Any]] = {
        'driver': 'openai_compatible',
        'base_url': 'http://litellm.imbi:4000',
    }

    def create(self, **body: typing.Any) -> typing.Any:
        router = self.route(
            (CREATE, [{'p': provider_props(**self.GATEWAY, **body)}])
        )
        response = self.client.post(
            BASE + '/', json={'name': 'Gateway', **self.GATEWAY, **body}
        )
        return response, router

    def test_create_needs_the_credentials_permission(self) -> None:
        self.auth_context.permissions = {'ai_model:create'}
        response, _ = self.create(allow_insecure_http=True)
        self.assertEqual(response.status_code, 403, response.text)
        # A base_url also controls where the key goes.
        response, _ = self.create()
        self.assertEqual(response.status_code, 403, response.text)
        self.assertIn('base_url', response.json()['detail'])
        self.route(
            (CREATE, [{'p': provider_props(driver='openai', slug='o')}])
        )
        response = self.client.post(
            BASE + '/', json={'name': 'OpenAI', 'driver': 'openai'}
        )
        self.assertEqual(response.status_code, 201, response.text)

    def test_create_with_the_credentials_permission(self) -> None:
        self.auth_context.permissions = {
            'ai_model:create',
            'ai_model:credentials',
        }
        response, router = self.create(allow_insecure_http=True)
        self.assertEqual(response.status_code, 201, response.text)
        self.assertTrue(response.json()['allow_insecure_http'])
        self.assertTrue(router.params_for(CREATE)['allow_insecure_http'])

    def test_other_drivers_are_refused(self) -> None:
        self.auth_context.permissions = {
            'ai_model:create',
            'ai_model:credentials',
        }
        self.route()
        response = self.client.post(
            BASE + '/',
            json={
                'name': 'Anthropic',
                'driver': 'anthropic',
                'allow_insecure_http': True,
            },
        )
        self.assertEqual(response.status_code, 422, response.text)

    def patch(
        self, existing: bool, operations: list[typing.Any]
    ) -> typing.Any:
        stored = provider_props(**self.GATEWAY, allow_insecure_http=existing)
        self.route(
            (GET_PROVIDER, [{'p': stored}]),
            (UPDATE, [{'p': {**stored, 'allow_insecure_http': True}}]),
        )
        return self.client.patch(f'{BASE}/prv-1', json=operations)

    def test_patch_needs_the_credentials_permission(self) -> None:
        turn_on = [
            {'op': 'replace', 'path': '/allow_insecure_http', 'value': True}
        ]
        self.auth_context.permissions = {'ai_model:update'}
        self.assertEqual(self.patch(False, turn_on).status_code, 403)
        # Another field of a provider with the flag needs no more.
        rename = [{'op': 'replace', 'path': '/name', 'value': 'LiteLLM'}]
        self.assertEqual(self.patch(True, rename).status_code, 200)
        self.auth_context.permissions = {
            'ai_model:update',
            'ai_model:credentials',
        }
        self.assertEqual(self.patch(False, turn_on).status_code, 200)

    def test_base_url_and_driver_need_the_credentials_permission(
        self,
    ) -> None:
        """A user without ``ai_model:credentials`` cannot send the
        stored key to another endpoint."""
        stored = provider_props(
            driver='openai', credentials_encrypted='enc:key'
        )
        self.route(
            (GET_PROVIDER, [{'p': stored}]),
            (UPDATE, [{'p': stored}]),
        )
        changes = [
            [
                {
                    'op': 'replace',
                    'path': '/base_url',
                    'value': 'https://attacker.example.com/v1',
                }
            ],
            [
                {
                    'op': 'replace',
                    'path': '/driver',
                    'value': 'openai_compatible',
                },
                {
                    'op': 'replace',
                    'path': '/base_url',
                    'value': 'https://attacker.example.com/v1',
                },
            ],
        ]
        for operations in changes:
            with self.subTest(operations=operations):
                self.auth_context.permissions = {'ai_model:update'}
                response = self.client.patch(f'{BASE}/prv-1', json=operations)
                self.assertEqual(response.status_code, 403, response.text)
                self.auth_context.permissions = {
                    'ai_model:update',
                    'ai_model:credentials',
                }
                response = self.client.patch(f'{BASE}/prv-1', json=operations)
                self.assertEqual(response.status_code, 200, response.text)
        # The driver default is no change.
        self.auth_context.permissions = {'ai_model:update'}
        response = self.client.patch(
            f'{BASE}/prv-1',
            json=[
                {
                    'op': 'replace',
                    'path': '/base_url',
                    'value': 'https://api.openai.com/v1',
                }
            ],
        )
        self.assertEqual(response.status_code, 200, response.text)

    def assert_guarded(self, router: QueryRouter) -> None:
        """The write matched on the ``updated_at`` that was read."""
        update, params = next((q, p) for q, p in router.calls if UPDATE in q)
        self.assertIn('WHERE p.updated_at = {was_updated_at}', update)
        self.assertEqual(params['was_updated_at'], '2026-09-01T12:00:00Z')

    def test_a_concurrent_change_is_409(self) -> None:
        """Another write (here: of base_url) came between the read and
        the write. The guarded write matches nothing, so the stale
        read cannot put back the old value or skip the key target
        check."""
        self.auth_context.permissions = {'ai_model:update'}
        stored = provider_props(**self.GATEWAY, allow_insecure_http=True)
        router = self.route((GET_PROVIDER, [{'p': stored}]))
        rename = [{'op': 'replace', 'path': '/name', 'value': 'LiteLLM'}]
        response = self.client.patch(f'{BASE}/prv-1', json=rename)
        self.assertEqual(response.status_code, 409, response.text)
        self.assert_guarded(router)

    def test_credential_writes_only_while_unchanged(self) -> None:
        self.auth_context.permissions = {'ai_model:credentials'}
        stored = provider_props(**self.GATEWAY, allow_insecure_http=True)
        router = self.route((GET_PROVIDER, [{'p': stored}]))
        response = self.client.delete(f'{BASE}/prv-1/credentials')
        self.assertEqual(response.status_code, 409, response.text)
        self.assert_guarded(router)


class PlatformCredentialsTestCase(AIProviderTestBase):
    """``use_platform_credentials``: only a platform administrator
    (``User.is_admin``) changes it. An organization role with every
    ``ai_model`` permission does not."""

    BEDROCK: typing.ClassVar[dict[str, typing.Any]] = {
        'driver': 'bedrock',
        'region': 'us-east-1',
    }
    ORG_ADMIN: typing.ClassVar[set[str]] = {
        'ai_model:create',
        'ai_model:update',
        'ai_model:credentials',
    }

    def set_platform_admin(self, value: bool) -> None:
        self.user.is_admin = value
        self.auth_context.permissions = set(self.ORG_ADMIN)

    def create(self, flag: bool) -> typing.Any:
        self.route(
            (
                CREATE,
                [
                    {
                        'p': provider_props(
                            **self.BEDROCK, use_platform_credentials=flag
                        )
                    }
                ],
            )
        )
        return self.client.post(
            BASE + '/',
            json={
                'name': 'Bedrock',
                **self.BEDROCK,
                'use_platform_credentials': flag,
            },
        )

    def patch(
        self, stored_flag: bool, operations: list[typing.Any]
    ) -> tuple[typing.Any, QueryRouter]:
        stored = provider_props(
            **self.BEDROCK, use_platform_credentials=stored_flag
        )
        router = self.route(
            (GET_PROVIDER, [{'p': stored}]),
            (UPDATE, [{'p': stored}]),
        )
        return self.client.patch(f'{BASE}/prv-1', json=operations), router

    def test_create(self) -> None:
        self.set_platform_admin(False)
        self.assertEqual(self.create(True).status_code, 403)
        self.assertEqual(self.create(False).status_code, 201)
        self.set_platform_admin(True)
        response = self.create(True)
        self.assertEqual(response.status_code, 201, response.text)
        self.assertTrue(response.json()['use_platform_credentials'])

    def test_patch(self) -> None:
        turn_on = [
            {
                'op': 'replace',
                'path': '/use_platform_credentials',
                'value': True,
            }
        ]
        self.set_platform_admin(False)
        response, _ = self.patch(False, turn_on)
        self.assertEqual(response.status_code, 403, response.text)
        # Another field of a provider with the flag needs no more, and
        # the write keeps the flag only while it is unchanged.
        rename = [{'op': 'replace', 'path': '/name', 'value': 'AWS'}]
        response, router = self.patch(True, rename)
        self.assertEqual(response.status_code, 200, response.text)
        update = next(q for q, _ in router.calls if UPDATE in q)
        self.assertIn('WHERE p.updated_at = {was_updated_at}', update)
        self.set_platform_admin(True)
        response, _ = self.patch(False, turn_on)
        self.assertEqual(response.status_code, 200, response.text)

    def test_other_drivers_are_refused(self) -> None:
        self.set_platform_admin(True)
        self.route()
        response = self.client.post(
            BASE + '/',
            json={
                'name': 'Anthropic',
                'driver': 'anthropic',
                'use_platform_credentials': True,
            },
        )
        self.assertEqual(response.status_code, 422, response.text)


class WorkloadIdentityTestCase(AIProviderTestBase):
    """``PUT`` / ``DELETE`` ``/{id}/workload-identity`` and its effects."""

    def setUp(self) -> None:
        super().setUp()
        self.exchanger = identity.FakeExchanger()
        patcher = mock.patch.dict(
            identity.EXCHANGERS, {'anthropic': self.exchanger}
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def put(self, **body: typing.Any) -> typing.Any:
        return self.client.put(
            f'{BASE}/prv-1/workload-identity',
            json={'target': TARGET, **body},
        )

    def test_put_stores_the_organization_and_target(self) -> None:
        router = self.route(
            (GET_PROVIDER, [{'p': provider_props()}]),
            (
                UPDATE,
                [{'p': provider_props(workload_identity=json.dumps(WIF))}],
            ),
        )
        response = self.put()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['auth_kind'], 'workload_identity')
        self.assertEqual(response.json()['workload_identity'], WIF)
        # The identity is the one of the organization in the path.
        self.assertEqual(router.params_for(UPDATE)['workload_identity'], WIF)
        self.assertEqual(WIF['organization_id'], ORG_ID)

    def test_put_refuses_a_provider_with_a_key(self) -> None:
        self.route(
            (GET_PROVIDER, [{'p': provider_props(credentials_encrypted='e')}])
        )
        self.assertEqual(self.put().status_code, 409)

    def test_put_validates_the_target(self) -> None:
        self.route((GET_PROVIDER, [{'p': provider_props()}]))
        response = self.put(target={'unknown': 'x'})
        self.assertEqual(response.status_code, 422)

    def test_put_refuses_a_driver_without_an_exchanger(self) -> None:
        self.route((GET_PROVIDER, [{'p': provider_props(driver='bedrock')}]))
        self.assertEqual(self.put().status_code, 422)

    def test_put_accepts_a_stored_default_base_url(self) -> None:
        # Providers made before #600 store the driver default.
        props = provider_props(base_url='https://api.anthropic.com')
        router = self.route(
            (GET_PROVIDER, [{'p': props}]),
            (
                UPDATE,
                [{'p': provider_props(workload_identity=json.dumps(WIF))}],
            ),
        )
        response = self.put()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIsNone(router.params_for(UPDATE)['base_url'])

    def test_put_refuses_a_custom_base_url(self) -> None:
        props = provider_props(base_url='https://proxy.example.com')
        self.route((GET_PROVIDER, [{'p': props}]))
        self.assertEqual(self.put().status_code, 422)

    def test_put_needs_secret_provider_write_in_the_organization(
        self,
    ) -> None:
        self.user.is_admin = False
        self.auth_context.permissions = {'ai_model:credentials'}
        self.route((GET_PROVIDER, [{'p': provider_props()}]))
        self.assertEqual(self.put().status_code, 403)

    def test_patch_cannot_set_a_base_url(self) -> None:
        self.route(
            (GET_PROVIDER, [{'p': provider_props(workload_identity=WIF)}])
        )
        response = self.client.patch(
            f'{BASE}/prv-1',
            json=[
                {
                    'op': 'replace',
                    'path': '/base_url',
                    'value': 'https://proxy.example.com',
                }
            ],
        )
        self.assertEqual(response.status_code, 422)

    def test_patch_cannot_change_the_driver(self) -> None:
        self.route(
            (GET_PROVIDER, [{'p': provider_props(workload_identity=WIF)}])
        )
        response = self.client.patch(
            f'{BASE}/prv-1',
            json=[{'op': 'replace', 'path': '/driver', 'value': 'openai'}],
        )
        self.assertEqual(response.status_code, 422)

    def test_key_is_refused_while_workload_identity_is_set(self) -> None:
        self.route(
            (GET_PROVIDER, [{'p': provider_props(workload_identity=WIF)}])
        )
        response = self.client.put(
            f'{BASE}/prv-1/credentials', json={'api_key': 'sk-1234'}
        )
        self.assertEqual(response.status_code, 409)

    def test_delete_clears_it(self) -> None:
        # The graph returns the stored dict as a JSON string.
        stored = provider_props(workload_identity=json.dumps(WIF))
        router = self.route(
            (GET_PROVIDER, [{'p': stored}]),
            (UPDATE, [{'p': provider_props()}]),
        )
        response = self.client.delete(f'{BASE}/prv-1/workload-identity')
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(router.params_for(UPDATE)['workload_identity'])

    def test_discovery_uses_a_token_and_retries_after_a_401(self) -> None:
        self.route(
            (GET_PROVIDER, [{'p': provider_props(workload_identity=WIF)}])
        )
        self.mock_store.identity_source.return_value = SOURCE
        found = [discovery.DiscoveredModel('claude-opus-5', 'Claude Opus 5')]
        with mock.patch(
            'imbi.common.llm.discovery.list_models',
            new_callable=mock.AsyncMock,
            side_effect=[discovery.DiscoveryError('HTTP 401', 401), found],
        ) as list_models:
            response = self.client.post(f'{BASE}/prv-1/discover')
        self.assertEqual(response.status_code, 200, response.text)
        first, second = list_models.await_args_list
        self.assertTrue(first.kwargs['bearer'])
        # The second call has a new token: the first was dropped.
        self.assertNotEqual(first.args[1], second.args[1])
        self.assertEqual(len(self.exchanger.seen), 2)

    def test_discovery_without_an_identity_source_is_502(self) -> None:
        self.route(
            (GET_PROVIDER, [{'p': provider_props(workload_identity=WIF)}])
        )
        self.mock_store.identity_source.return_value = None
        response = self.client.post(f'{BASE}/prv-1/discover')
        self.assertEqual(response.status_code, 502)
        self.assertIn(
            'workload_identity_not_configured', response.json()['detail']
        )


class ServiceTokenTestCase(AIProviderTestBase):
    """``POST /ai-providers/token``: the token of the caller's provider."""

    def setUp(self) -> None:
        super().setUp()
        self.exchanger = identity.FakeExchanger()
        patcher = mock.patch.dict(
            identity.EXCHANGERS, {'anthropic': self.exchanger}
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.auth_context = permissions.AuthContext(
            service_account=models.ServiceAccount(
                slug='imbi-assistant', display_name='Imbi Assistant'
            ),
            auth_method='api_key',
            permissions={'ai_provider:token'},
        )
        configured = mock.patch.object(
            settings,
            'get_ai_providers',
            return_value=settings.AIProviders(assistant='acme/anthropic'),
        )
        configured.start()
        self.addCleanup(configured.stop)
        self.mock_store.identity_source.return_value = SOURCE

    def post(self, failed: str | None = None) -> typing.Any:
        return self.client.post('/ai-providers/token', json={'failed': failed})

    def test_returns_the_token_of_the_provider(self) -> None:
        router = self.route(
            (SERVICE_PROVIDER, [{'p': provider_props(workload_identity=WIF)}])
        )
        response = self.post()
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body['token'])
        self.assertIn('expires_at', body)
        # The setting names the provider by organization and slug.
        self.assertEqual(
            router.params_for(SERVICE_PROVIDER),
            {'org': 'acme', 'slug': 'anthropic'},
        )
        # Cached: a second call mints nothing.
        self.assertEqual(self.post().json()['token'], body['token'])
        self.assertEqual(len(self.exchanger.seen), 1)
        # A failed token that is current is renewed.
        renewed = self.post(failed=body['token']).json()['token']
        self.assertNotEqual(renewed, body['token'])
        self.assertEqual(len(self.exchanger.seen), 2)

    def test_not_in_the_openapi_document(self) -> None:
        paths = self.test_app.openapi()['paths']
        self.assertNotIn('/ai-providers/token', paths)
        self.assertNotIn(f'{BASE}/token', paths)

    def test_a_caller_without_a_provider_is_404(self) -> None:
        for slug in ('imbi-slackbot', 'imbi-gateway'):
            with self.subTest(slug=slug):
                self.auth_context.service_account = models.ServiceAccount(
                    slug=slug, display_name=slug
                )
                self.assertEqual(self.post().status_code, 404)
        # A user (even an admin) is not a service.
        self.auth_context = permissions.AuthContext(
            user=self.user, auth_method='jwt'
        )
        self.assertEqual(self.post().status_code, 404)

    def test_needs_the_permission(self) -> None:
        self.auth_context.permissions = set()
        self.assertEqual(self.post().status_code, 403)

    def test_an_unknown_provider_is_404(self) -> None:
        self.route()
        self.assertEqual(self.post().status_code, 404)

    def test_a_provider_without_workload_identity_is_409(self) -> None:
        self.route((SERVICE_PROVIDER, [{'p': provider_props()}]))
        self.assertEqual(self.post().status_code, 409)

    def test_no_identity_source_is_502(self) -> None:
        self.route(
            (SERVICE_PROVIDER, [{'p': provider_props(workload_identity=WIF)}])
        )
        self.mock_store.identity_source.return_value = None
        self.assertEqual(self.post().status_code, 502)

    def post_for(
        self, user: str | None = 'ada@example.com', org: str | None = None
    ) -> typing.Any:
        return self.client.post(
            '/ai-providers/token',
            json={'provider': 'acme/claude', 'user': user, 'org': org},
        )

    def route_for(self, member_of: list[str], **provider: typing.Any) -> None:
        self.route(
            (
                SERVICE_PROVIDER,
                [{'p': provider_props(workload_identity=WIF, **provider)}],
            ),
            (
                prompt_resolve.MEMBER_ORGS_QUERY,
                [{'id': org} for org in member_of],
            ),
        )

    def test_a_named_provider_of_the_user(self) -> None:
        # A catalog provider, not the provider of the service (ADR 0018).
        self.route_for([ORG_ID])
        response = self.post_for()
        self.assertEqual(response.status_code, 200, response.text)
        router = self.mock_db.execute.side_effect
        self.assertEqual(
            router.params_for(SERVICE_PROVIDER),
            {'org': 'acme', 'slug': 'claude'},
        )
        self.assertEqual(
            router.params_for(prompt_resolve.MEMBER_ORGS_QUERY),
            {'email': 'ada@example.com'},
        )

    def test_the_slackbot_needs_the_organization_of_its_workspace(
        self,
    ) -> None:
        # The slackbot works in its Slack workspace's organization only
        # (#1027). It names that organization, and the provider must be
        # in it and the organization must have a Slack workspace.
        self.auth_context.service_account = models.ServiceAccount(
            slug='imbi-slackbot', display_name='Imbi Slackbot'
        )
        self.route_for([ORG_ID])
        router = self.mock_db.execute.side_effect
        router.rules.insert(
            0, (ai_providers._SLACK_ORG_QUERY, [{'id': ORG_ID}])
        )
        for org, status in (
            (None, 403),
            # Another workspace's organization of the same user.
            ('other-org', 403),
            ('acme', 200),
        ):
            with self.subTest(org=org):
                self.assertEqual(self.post_for(org=org).status_code, status)
        self.assertEqual(
            router.params_for(ai_providers._SLACK_ORG_QUERY),
            {'org_id': ORG_ID},
        )
        # The organization has no Slack workspace.
        router.rules.pop(0)
        self.assertEqual(self.post_for(org='acme').status_code, 403)

    def test_a_provider_of_another_organization_is_403(self) -> None:
        self.route_for(['org-other'])
        self.assertEqual(self.post_for().status_code, 403)
        self.assertEqual(self.exchanger.seen, [])

    def test_a_named_provider_must_be_anthropic(self) -> None:
        self.route_for([ORG_ID], driver='openai')
        self.assertEqual(self.post_for().status_code, 403)

    def test_a_named_provider_needs_the_user(self) -> None:
        self.route_for([ORG_ID])
        self.assertEqual(self.post_for(user=None).status_code, 422)

    def test_an_organization_service_account_is_refused(self) -> None:
        # An automation account of an organization, even with the
        # permission, cannot name a user of another organization.
        self.auth_context.service_account = models.ServiceAccount(
            slug='acme-deploy-bot', display_name='Deploy bot'
        )
        self.route_for([ORG_ID])
        self.assertEqual(self.post_for().status_code, 404)
        self.assertEqual(self.exchanger.seen, [])

    def test_a_named_provider_needs_a_service(self) -> None:
        self.auth_context = permissions.AuthContext(
            user=self.user, auth_method='jwt'
        )
        self.route_for([ORG_ID])
        self.assertEqual(self.post_for().status_code, 404)

    def test_a_named_provider_without_workload_identity_is_409(self) -> None:
        self.route(
            (SERVICE_PROVIDER, [{'p': provider_props()}]),
            (prompt_resolve.MEMBER_ORGS_QUERY, [{'id': ORG_ID}]),
        )
        self.assertEqual(self.post_for().status_code, 409)


class OrgScopeTestCase(AIProviderTestBase):
    """The providers of one organization, with the caller's role there."""

    is_admin = False

    def setUp(self) -> None:
        super().setUp()
        del self.test_app.dependency_overrides[organizations.member_org_id]
        self.auth_context.permissions = {'ai_model:read'}
        # The permissions of the caller's role in each organization.
        grants = mock.patch.object(
            organizations,
            'org_permissions',
            new=mock.AsyncMock(
                side_effect=lambda _db, _auth, org_slug: (
                    {'ai_model:read'} if org_slug == ORG else set()
                )
            ),
        )
        grants.start()
        self.addCleanup(grants.stop)

    def member(self, org_id: str, member: bool = True) -> QueryRouter:
        return self.route(
            (
                'OPTIONAL MATCH (u:User',
                [{'id': org_id, 'member': member}],
            ),
            (LIST_PROVIDERS, [{'p': provider_props()}]),
        )

    def test_reads_use_the_role_in_that_org(self) -> None:
        router = self.member(ORG_ID)
        response = self.client.get(BASE + '/')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(router.params_for(LIST_PROVIDERS), {'org_id': ORG_ID})
        # A member of ``other`` without the permission there.
        self.member('org-2')
        response = self.client.get('/organizations/other/ai-providers/')
        self.assertEqual(response.status_code, 403)

    def test_a_non_member_is_refused(self) -> None:
        self.member(ORG_ID, member=False)
        self.assertEqual(self.client.get(BASE + '/').status_code, 403)

    def test_a_provider_of_another_org_is_404(self) -> None:
        router = self.member(ORG_ID)
        response = self.client.get(f'{BASE}/prv-9')
        self.assertEqual(response.status_code, 404)
        self.assertEqual(
            router.params_for(GET_PROVIDER), {'id': 'prv-9', 'org_id': ORG_ID}
        )


class OrgSlugTestCase(AIProviderTestBase):
    """A slug is unique in the organization only."""

    def test_the_slug_check_and_create_are_in_the_org(self) -> None:
        router = self.route((CREATE, [{'p': provider_props()}]))
        response = self.client.post(
            BASE + '/', json={'name': 'Anthropic', 'driver': 'anthropic'}
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(
            router.params_for(SLUG_TAKEN),
            {'slug': 'anthropic', 'org_id': ORG_ID},
        )
        create = next(q for q, _ in router.calls if CREATE in q)
        self.assertIn('CREATE (p)-[:BELONGS_TO]->(o)', create)
        self.assertEqual(router.params_for(CREATE)['org_id'], ORG_ID)
