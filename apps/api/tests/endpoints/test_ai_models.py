"""Tests for the AI model catalog endpoints of an organization."""

import decimal
import typing
from unittest import mock

import psycopg.errors

from apps.api.tests.endpoints import test_ai_providers as provider_tests
from imbi.api import teams as org_teams
from imbi.api import workflows
from imbi.api.endpoints import ai_models
from imbi.common.llm import discovery
from imbi.common.llm import resolve as llm_resolve

BASE = f'/organizations/{provider_tests.ORG}/ai-models'
IMPORT_BASE = f'/organizations/{provider_tests.ORG}/ai-providers'

# Matched by exact template where a substring rule would be shadowed by
# the write queries that embed the same ``MATCH``.
GET_MODEL = ai_models._GET_QUERY
LIST_MODELS = ai_models._LIST_QUERY
SLUG_TAKEN = ai_models._SLUG_TAKEN_QUERY
MODEL_ID_TAKEN = ai_models._MODEL_ID_TAKEN_QUERY
TEAM = org_teams._BY_ID_QUERY
EXISTING_IDS = ai_models._EXISTING_IDS_QUERY
TAKEN_SLUGS = ai_models._TAKEN_SLUGS_QUERY
GET_PROVIDER = llm_resolve.PROVIDER_QUERY
CREATE = 'CREATE (m:AIModel'
UPDATE = 'SET m.'
DELETE = 'DETACH DELETE m'
CLEAR_TEAMS = ai_models._CLEAR_TEAMS_QUERY
ADD_TEAM = ai_models._ADD_TEAM_QUERY
PRICE_ROWS = ai_models._PRICE_SYNC_QUERY
SLUG_OF = ai_models._SLUG_QUERY


def model_props(**overrides: typing.Any) -> dict[str, typing.Any]:
    """Return a default AIModel vertex property dict."""
    data: dict[str, typing.Any] = {
        'id': 'mdl-1',
        'name': 'Default Chat',
        'slug': 'default-chat',
        'description': None,
        'icon': None,
        'model_id': 'claude-opus-5',
        'kind': 'chat',
        'enabled': True,
        'access_scope': 'organization',
        'context_window': 200000,
        'max_output_tokens': 64000,
        'input_cost_per_million': '3',
        'output_cost_per_million': '15',
        'default_temperature': None,
        'default_top_p': None,
        'monthly_spend_cap': None,
        'created_at': '2026-09-01T12:00:00Z',
        'updated_at': '2026-09-01T12:00:00Z',
    }
    data.update(overrides)
    return data


def team_props(
    id: str = 'tm-1', name: str = 'Platform', slug: str = 'platform'
) -> dict[str, typing.Any]:
    """Return a Team vertex property dict."""
    return {'id': id, 'name': name, 'slug': slug}


#: Already reduced to per-million prices, as ``prices.fetch`` returns it.
PRICE_TABLE: dict[str, typing.Any] = {
    'claude-opus-5': {
        'input_cost_per_million': decimal.Decimal(5),
        'output_cost_per_million': decimal.Decimal(25),
        'cache_read_cost_per_million': decimal.Decimal('0.5'),
        'cache_write_cost_per_million': decimal.Decimal('6.25'),
    },
    'claude-haiku-4-5': {
        'input_cost_per_million': decimal.Decimal(1),
        'output_cost_per_million': decimal.Decimal(5),
        'cache_read_cost_per_million': None,
        'cache_write_cost_per_million': None,
    },
}


class AIModelTestBase(provider_tests.AIProviderTestBase):
    """Reuses the provider fixture: same app, principal, and mocks.

    The LiteLLM price file is never downloaded.
    """

    def setUp(self) -> None:
        super().setUp()
        self.fetch_prices = mock.AsyncMock(return_value=PRICE_TABLE)
        patcher = mock.patch('imbi.common.llm.prices.fetch', self.fetch_prices)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.mock_db.pool = mock.MagicMock()
        self.month_spend = mock.AsyncMock(
            return_value={'mdl-1': decimal.Decimal('1.5')}
        )
        patcher = mock.patch.object(
            llm_resolve, 'month_spend', self.month_spend
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.workflow_store = mock.AsyncMock()
        self.workflow_store.model_references.return_value = []
        self.test_app.dependency_overrides[workflows._inject_store] = (
            lambda: self.workflow_store
        )


class ReadModelTestCase(AIModelTestBase):
    """``GET`` list and detail."""

    def test_list_folds_team_rows_into_one_model(self) -> None:
        """Three ALLOWED_FOR rows collapse into one model."""
        self.route(
            (
                LIST_MODELS,
                [
                    {
                        'm': model_props(access_scope='restricted'),
                        'p': provider_tests.provider_props(),
                        't': team_props(),
                    },
                    {
                        'm': model_props(access_scope='restricted'),
                        'p': provider_tests.provider_props(),
                        't': team_props('tm-2', 'Apps', 'apps'),
                    },
                ],
            )
        )
        response = self.client.get(BASE + '/')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(len(data), 1)
        self.assertEqual(
            [team['slug'] for team in data[0]['allowed_teams']],
            ['apps', 'platform'],
        )
        self.assertEqual(data[0]['provider_id'], 'prv-1')
        self.assertEqual(data[0]['provider_name'], 'Anthropic')
        self.assertEqual(data[0]['month_to_date_spend'], '1.5')
        self.month_spend.assert_awaited_once_with(mock.ANY, ['mdl-1'])

    def test_list_handles_a_model_with_no_teams(self) -> None:
        """A null ``t`` from the OPTIONAL MATCH yields an empty list."""
        self.route(
            (
                LIST_MODELS,
                [
                    {
                        'm': model_props(),
                        'p': provider_tests.provider_props(),
                        't': None,
                    }
                ],
            )
        )
        response = self.client.get(BASE + '/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()[0]['allowed_teams'], [])

    def test_get_returns_model(self) -> None:
        """A configured model is returned with its costs."""
        self.route(
            (
                GET_MODEL,
                [
                    {
                        'm': model_props(),
                        'p': provider_tests.provider_props(),
                        't': None,
                    }
                ],
            )
        )
        response = self.client.get(f'{BASE}/mdl-1')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['id'], 'mdl-1')
        self.assertEqual(data['model_id'], 'claude-opus-5')
        self.assertEqual(data['input_cost_per_million'], '3')


class CreateModelTestCase(AIModelTestBase):
    """``POST /ai-models``."""

    def _body(self, **overrides: typing.Any) -> dict[str, typing.Any]:
        body: dict[str, typing.Any] = {
            'provider_id': 'prv-1',
            'name': 'Default Chat',
            'model_id': 'claude-opus-5',
        }
        body.update(overrides)
        return body

    def test_create_derives_slug_from_name(self) -> None:
        """An omitted slug is slugified from the name."""
        router = self.route(
            (GET_PROVIDER, [{'p': provider_tests.provider_props()}]),
            (CREATE, [{'m': model_props()}]),
        )
        response = self.client.post(BASE + '/', json=self._body())
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()['slug'], 'default-chat')
        self.assertEqual(router.params_for(CREATE)['slug'], 'default-chat')

    def test_create_defaults_model_type_from_driver(self) -> None:
        """A generative driver yields a generative model by default."""
        router = self.route(
            (GET_PROVIDER, [{'p': provider_tests.provider_props()}]),
            (CREATE, [{'m': model_props()}]),
        )
        response = self.client.post(BASE + '/', json=self._body())
        self.assertEqual(response.status_code, 201)
        self.assertEqual(router.params_for(CREATE)['model_type'], 'generative')

    def test_create_decision_model_on_typesafe(self) -> None:
        """A TypeSafe model is a decision model without saying so."""
        provider = provider_tests.provider_props(
            driver='typesafe', name='TypeSafe', slug='typesafe'
        )
        router = self.route(
            (GET_PROVIDER, [{'p': provider}]),
            (
                CREATE,
                [
                    {
                        'm': model_props(
                            model_id='jev-latest', model_type='decision'
                        )
                    }
                ],
            ),
        )
        response = self.client.post(
            BASE + '/', json=self._body(name='Jev', model_id='jev-latest')
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(router.params_for(CREATE)['model_type'], 'decision')
        self.assertEqual(response.json()['model_type'], 'decision')

    def test_generative_model_on_typesafe_is_422(self) -> None:
        """TypeSafe serves only decision models."""
        provider = provider_tests.provider_props(
            driver='typesafe', name='TypeSafe', slug='typesafe'
        )
        self.route((GET_PROVIDER, [{'p': provider}]))
        response = self.client.post(
            BASE + '/', json=self._body(model_type='generative')
        )
        self.assertEqual(response.status_code, 422)
        self.assertIn('decision', response.json()['detail'])

    def test_decision_model_on_anthropic_is_422(self) -> None:
        """Anthropic serves only generative models."""
        self.route((GET_PROVIDER, [{'p': provider_tests.provider_props()}]))
        response = self.client.post(
            BASE + '/', json=self._body(model_type='decision')
        )
        self.assertEqual(response.status_code, 422)

    def test_decision_model_with_temperature_is_422(self) -> None:
        """Sampling defaults do not apply to a decision model."""
        provider = provider_tests.provider_props(
            driver='typesafe', name='TypeSafe', slug='typesafe'
        )
        self.route((GET_PROVIDER, [{'p': provider}]))
        response = self.client.post(
            BASE + '/', json=self._body(default_temperature=0.5)
        )
        self.assertEqual(response.status_code, 422)
        self.assertIn('generative', response.json()['detail'])

    def test_create_attaches_allowed_teams(self) -> None:
        """Restricted access writes one ALLOWED_FOR edge per team."""
        router = self.route(
            (GET_PROVIDER, [{'p': provider_tests.provider_props()}]),
            (TEAM, [team_props()]),
            (
                CREATE,
                [{'m': model_props(access_scope='restricted')}],
            ),
        )
        response = self.client.post(
            BASE + '/',
            json=self._body(
                access_scope='restricted', allowed_team_ids=['tm-1']
            ),
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(
            [team['slug'] for team in response.json()['allowed_teams']],
            ['platform'],
        )
        self.assertEqual(router.params_for(ADD_TEAM)['team_id'], 'tm-1')

    def test_create_under_an_openai_compatible_provider(self) -> None:
        """A provider whose validator needs base_url still round-trips.

        The response is rebuilt by re-validating the provider, and
        ``AIProvider`` rejects ``openai_compatible`` without a
        ``base_url`` -- so a partial provider dict 500s the create.
        """
        provider = provider_tests.provider_props(
            driver='openai_compatible',
            name='vLLM',
            slug='vllm',
            base_url='https://vllm.example.com/v1',
        )
        self.route(
            (GET_PROVIDER, [{'p': provider}]),
            (CREATE, [{'m': model_props()}]),
        )
        response = self.client.post(BASE + '/', json=self._body())
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()['provider_name'], 'vLLM')

    def test_organization_scope_writes_no_team_edges(self) -> None:
        """Team ids sent with org-wide access are validated, then dropped."""
        router = self.route(
            (GET_PROVIDER, [{'p': provider_tests.provider_props()}]),
            (TEAM, [team_props()]),
            (CREATE, [{'m': model_props()}]),
        )
        response = self.client.post(
            BASE + '/',
            json=self._body(
                access_scope='organization', allowed_team_ids=['tm-1']
            ),
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()['allowed_teams'], [])
        self.assertNotIn(ADD_TEAM, [query for query, _ in router.calls])

    def test_create_skips_the_clear_teams_round_trip(self) -> None:
        """A node created moments ago has no edges to clear."""
        router = self.route(
            (GET_PROVIDER, [{'p': provider_tests.provider_props()}]),
            (CREATE, [{'m': model_props()}]),
        )
        self.client.post(BASE + '/', json=self._body())
        self.assertNotIn(CLEAR_TEAMS, [query for query, _ in router.calls])

    def test_restricted_without_teams_is_422(self) -> None:
        """Restricted access with nobody allowed is rejected."""
        self.route((GET_PROVIDER, [{'p': provider_tests.provider_props()}]))
        response = self.client.post(
            BASE + '/', json=self._body(access_scope='restricted')
        )
        self.assertEqual(response.status_code, 422)

    def test_unknown_team_is_422(self) -> None:
        """A team that does not exist cannot be granted access."""
        self.route((GET_PROVIDER, [{'p': provider_tests.provider_props()}]))
        response = self.client.post(
            BASE + '/',
            json=self._body(
                access_scope='restricted', allowed_team_ids=['tm-other']
            ),
        )
        self.assertEqual(response.status_code, 422)

    def test_unknown_provider_is_404(self) -> None:
        """The provider must exist."""
        self.route()
        response = self.client.post(BASE + '/', json=self._body())
        self.assertEqual(response.status_code, 404)

    def test_duplicate_slug_conflicts(self) -> None:
        """Model slugs are unique across the installation."""
        self.route(
            (GET_PROVIDER, [{'p': provider_tests.provider_props()}]),
            (SLUG_TAKEN, [{'id': 'mdl-other'}]),
        )
        response = self.client.post(BASE + '/', json=self._body())
        self.assertEqual(response.status_code, 409)

    def test_concurrent_duplicate_slug_conflicts(self) -> None:
        """A slug claimed between the check and the write is a 409."""
        router = provider_tests.QueryRouter(
            (GET_PROVIDER, [{'p': provider_tests.provider_props()}])
        )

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
        response = self.client.post(BASE + '/', json=self._body())
        self.assertEqual(response.status_code, 409)

    def test_duplicate_model_id_on_provider_conflicts(self) -> None:
        """A provider cannot serve the same vendor model twice."""
        self.route(
            (GET_PROVIDER, [{'p': provider_tests.provider_props()}]),
            (MODEL_ID_TAKEN, [{'id': 'mdl-other'}]),
        )
        response = self.client.post(BASE + '/', json=self._body())
        self.assertEqual(response.status_code, 409)

    def test_rejects_out_of_range_temperature(self) -> None:
        """Sampling parameters are bounded."""
        self.route((GET_PROVIDER, [{'p': provider_tests.provider_props()}]))
        response = self.client.post(
            BASE + '/', json=self._body(default_temperature=9)
        )
        self.assertEqual(response.status_code, 422)

    def test_rejects_negative_cost(self) -> None:
        """Costs cannot be negative; zero means self-hosted."""
        self.route((GET_PROVIDER, [{'p': provider_tests.provider_props()}]))
        response = self.client.post(
            BASE + '/', json=self._body(input_cost_per_million='-1')
        )
        self.assertEqual(response.status_code, 422)

    def test_create_stores_cache_prices(self) -> None:
        """Cache read and write prices are stored and returned."""
        router = self.route(
            (GET_PROVIDER, [{'p': provider_tests.provider_props()}]),
            (
                CREATE,
                [
                    {
                        'm': model_props(
                            cache_read_cost_per_million='0.3',
                            cache_write_cost_per_million='3.75',
                        )
                    }
                ],
            ),
        )
        response = self.client.post(
            BASE + '/',
            json=self._body(
                cache_read_cost_per_million='0.3',
                cache_write_cost_per_million='3.75',
            ),
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()['cache_read_cost_per_million'], '0.3')
        self.assertEqual(
            response.json()['cache_write_cost_per_million'], '3.75'
        )
        params = router.params_for(CREATE)
        self.assertEqual(params['cache_read_cost_per_million'], '0.3')
        self.assertEqual(params['cache_write_cost_per_million'], '3.75')
        response = self.client.post(
            BASE + '/', json=self._body(cache_read_cost_per_million='-1')
        )
        self.assertEqual(response.status_code, 422)

    def test_create_stores_structured_output_flag(self) -> None:
        """The structured output flag is stored and returned."""
        router = self.route(
            (GET_PROVIDER, [{'p': provider_tests.provider_props()}]),
            (CREATE, [{'m': model_props(supports_structured_output=True)}]),
        )
        response = self.client.post(
            BASE + '/', json=self._body(supports_structured_output=True)
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertTrue(response.json()['supports_structured_output'])
        self.assertTrue(
            router.params_for(CREATE)['supports_structured_output']
        )


class PatchModelTestCase(AIModelTestBase):
    """``PATCH`` with RFC 6902 operations."""

    def _installed(self, **overrides: typing.Any) -> None:
        self.route(
            (
                GET_MODEL,
                [
                    {
                        'm': model_props(**overrides),
                        'p': provider_tests.provider_props(),
                        't': None,
                    }
                ],
            ),
            (GET_PROVIDER, [{'p': provider_tests.provider_props()}]),
            (UPDATE, [{'m': model_props(**overrides)}]),
        )

    def test_toggle_enabled(self) -> None:
        """A replace on /enabled is persisted."""
        self._installed()
        router = typing.cast('typing.Any', self.mock_db.execute.side_effect)
        response = self.client.patch(
            f'{BASE}/mdl-1',
            json=[{'op': 'replace', 'path': '/enabled', 'value': False}],
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['enabled'])
        self.assertFalse(router.params_for(UPDATE)['enabled'])

    def test_patch_structured_output_flag(self) -> None:
        """A replace on /supports_structured_output is persisted."""
        self._installed()
        router = typing.cast('typing.Any', self.mock_db.execute.side_effect)
        response = self.client.patch(
            f'{BASE}/mdl-1',
            json=[
                {
                    'op': 'replace',
                    'path': '/supports_structured_output',
                    'value': True,
                }
            ],
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()['supports_structured_output'])
        self.assertTrue(
            router.params_for(UPDATE)['supports_structured_output']
        )

    def test_patch_forced_tool_choice_flag(self) -> None:
        """A replace on /supports_forced_tool_choice is persisted."""
        self._installed()
        router = typing.cast('typing.Any', self.mock_db.execute.side_effect)
        response = self.client.patch(
            f'{BASE}/mdl-1',
            json=[
                {
                    'op': 'replace',
                    'path': '/supports_forced_tool_choice',
                    'value': False,
                }
            ],
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(response.json()['supports_forced_tool_choice'])
        self.assertFalse(
            router.params_for(UPDATE)['supports_forced_tool_choice']
        )

    def test_patch_cache_price(self) -> None:
        """A replace on a cache price is persisted."""
        self._installed()
        router = typing.cast('typing.Any', self.mock_db.execute.side_effect)
        response = self.client.patch(
            f'{BASE}/mdl-1',
            json=[
                {
                    'op': 'add',
                    'path': '/cache_read_cost_per_million',
                    'value': '0.5',
                }
            ],
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['cache_read_cost_per_million'], '0.5')
        self.assertEqual(
            router.params_for(UPDATE)['cache_read_cost_per_million'], '0.5'
        )

    def test_teams_are_replaced_as_a_set(self) -> None:
        """Patching the team list clears the old edges first."""
        self.route(
            (
                GET_MODEL,
                [
                    {
                        'm': model_props(access_scope='restricted'),
                        'p': provider_tests.provider_props(),
                        't': team_props(),
                    }
                ],
            ),
            (GET_PROVIDER, [{'p': provider_tests.provider_props()}]),
            (TEAM, [team_props('tm-2', 'Apps', 'apps')]),
            (UPDATE, [{'m': model_props(access_scope='restricted')}]),
        )
        router = typing.cast('typing.Any', self.mock_db.execute.side_effect)
        response = self.client.patch(
            f'{BASE}/mdl-1',
            json=[
                {
                    'op': 'replace',
                    'path': '/allowed_team_ids',
                    'value': ['tm-2'],
                }
            ],
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [team['id'] for team in response.json()['allowed_teams']],
            ['tm-2'],
        )
        self.assertEqual(router.params_for(CLEAR_TEAMS)['id'], 'mdl-1')
        self.assertEqual(router.params_for(ADD_TEAM)['team_id'], 'tm-2')

    def test_patch_to_organization_clears_the_teams(self) -> None:
        """Widening access drops every ALLOWED_FOR edge."""
        self.route(
            (
                GET_MODEL,
                [
                    {
                        'm': model_props(access_scope='restricted'),
                        'p': provider_tests.provider_props(),
                        't': team_props(),
                    }
                ],
            ),
            (GET_PROVIDER, [{'p': provider_tests.provider_props()}]),
            (TEAM, [team_props()]),
            (UPDATE, [{'m': model_props()}]),
        )
        router = typing.cast('typing.Any', self.mock_db.execute.side_effect)
        response = self.client.patch(
            f'{BASE}/mdl-1',
            json=[
                {
                    'op': 'replace',
                    'path': '/access_scope',
                    'value': 'organization',
                }
            ],
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['allowed_teams'], [])
        self.assertEqual(router.params_for(CLEAR_TEAMS)['id'], 'mdl-1')
        self.assertNotIn(ADD_TEAM, [query for query, _ in router.calls])

    def test_patch_rejects_a_derived_path(self) -> None:
        """Edge-derived response fields are refused, not ignored."""
        for path in ('/allowed_teams', '/provider_name', '/provider'):
            with self.subTest(path=path):
                self._installed()
                response = self.client.patch(
                    f'{BASE}/mdl-1',
                    json=[{'op': 'add', 'path': path, 'value': 'x'}],
                )
                self.assertEqual(response.status_code, 400)

    def test_patch_to_restricted_without_teams_is_422(self) -> None:
        """Narrowing access with nobody allowed is rejected."""
        self._installed()
        response = self.client.patch(
            f'{BASE}/mdl-1',
            json=[
                {
                    'op': 'replace',
                    'path': '/access_scope',
                    'value': 'restricted',
                }
            ],
        )
        self.assertEqual(response.status_code, 422)

    def test_patch_unknown_team_is_422(self) -> None:
        """A team that does not exist cannot be granted access."""
        self.route(
            (
                GET_MODEL,
                [
                    {
                        'm': model_props(),
                        'p': provider_tests.provider_props(),
                        't': None,
                    }
                ],
            ),
            (GET_PROVIDER, [{'p': provider_tests.provider_props()}]),
        )
        response = self.client.patch(
            f'{BASE}/mdl-1',
            json=[
                {
                    'op': 'replace',
                    'path': '/allowed_team_ids',
                    'value': ['tm-other'],
                }
            ],
        )
        self.assertEqual(response.status_code, 422)

    def test_patch_slug_collision_conflicts(self) -> None:
        """Renaming onto another model's slug is a conflict."""
        self.route(
            (
                GET_MODEL,
                [
                    {
                        'm': model_props(),
                        'p': provider_tests.provider_props(),
                        't': None,
                    }
                ],
            ),
            (GET_PROVIDER, [{'p': provider_tests.provider_props()}]),
            (SLUG_TAKEN, [{'id': 'mdl-2'}]),
        )
        response = self.client.patch(
            f'{BASE}/mdl-1',
            json=[{'op': 'replace', 'path': '/slug', 'value': 'taken'}],
        )
        self.assertEqual(response.status_code, 409)


class DeleteModelTestCase(AIModelTestBase):
    """``DELETE``."""

    def test_delete(self) -> None:
        """A model is removed with its edges."""
        self.route(
            (SLUG_OF, [{'slug': 'default-chat'}]),
            (DELETE, [{'m': model_props()}]),
        )
        response = self.client.delete(f'{BASE}/mdl-1')
        self.assertEqual(response.status_code, 204)
        self.workflow_store.model_references.assert_awaited_once_with(
            provider_tests.ORG_ID, ['mdl-1', 'default-chat']
        )

    def test_missing_model_is_404(self) -> None:
        """A model that is not in the org is not found."""
        router = self.route((DELETE, [{'m': model_props()}]))
        response = self.client.delete(f'{BASE}/mdl-1')
        self.assertEqual(response.status_code, 404)
        self.assertFalse(any(DELETE in q for q, _ in router.calls))

    def test_model_used_by_workflows_is_409(self) -> None:
        """A model that a model decision step names stays."""
        self.workflow_store.model_references.return_value = [
            'deploy-guard',
            'triage',
        ]
        router = self.route(
            (SLUG_OF, [{'slug': 'default-chat'}]),
            (DELETE, [{'m': model_props()}]),
        )
        response = self.client.delete(f'{BASE}/mdl-1')
        self.assertEqual(response.status_code, 409)
        detail = response.json()['detail']
        self.assertIn('deploy-guard, triage', detail)
        self.assertIn("'default-chat'", detail)
        self.assertFalse(any(DELETE in q for q, _ in router.calls))

    def test_default_model_is_409(self) -> None:
        """A default model of an organization or a team stays."""
        router = self.route(
            (SLUG_OF, [{'slug': 'default-chat'}]),
            (
                ai_models._DEFAULT_OF_QUERY,
                [{'slug': 'platform'}, {'slug': 'acme'}],
            ),
            (DELETE, [{'m': model_props()}]),
        )
        response = self.client.delete(f'{BASE}/mdl-1')
        self.assertEqual(response.status_code, 409)
        self.assertIn('acme, platform', response.json()['detail'])
        self.assertFalse(any(DELETE in q for q, _ in router.calls))


class ImportModelsTestCase(AIModelTestBase):
    """``POST /ai-providers/{id}/import-models``."""

    def test_creates_new_and_skips_existing(self) -> None:
        """A model id the provider already serves is skipped, not an error.

        The created model takes the LiteLLM prices it has.
        """
        router = self.route(
            (GET_PROVIDER, [{'p': provider_tests.provider_props()}]),
            (EXISTING_IDS, [{'model_id': 'claude-opus-5'}]),
            (TAKEN_SLUGS, [{'slug': 'claude-haiku-4-5'}]),
            (
                CREATE,
                [
                    {
                        'm': model_props(
                            id='mdl-2',
                            name='Claude Haiku 4.5',
                            slug='claude-haiku-4-5-2',
                            model_id='claude-haiku-4-5',
                        )
                    }
                ],
            ),
        )
        response = self.client.post(
            f'{IMPORT_BASE}/prv-1/import-models',
            json={
                'models': [
                    {
                        'model_id': 'claude-opus-5',
                        'display_name': 'Claude Opus 5',
                    },
                    {
                        'model_id': 'claude-haiku-4-5',
                        'display_name': 'Claude Haiku 4.5',
                    },
                ]
            },
        )
        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertEqual(data['skipped'], ['claude-opus-5'])
        self.assertEqual(len(data['created']), 1)
        self.assertEqual(data['created'][0]['slug'], 'claude-haiku-4-5-2')
        params = router.params_for(CREATE)
        self.assertEqual(params['input_cost_per_million'], '1')
        self.assertEqual(params['output_cost_per_million'], '5')
        self.assertIsNone(params['cache_read_cost_per_million'])

    def test_price_file_failure_imports_without_prices(self) -> None:
        """LiteLLM being down never fails an import."""
        self.fetch_prices.side_effect = discovery.DiscoveryError('down')
        router = self.route(
            (GET_PROVIDER, [{'p': provider_tests.provider_props()}]),
            (CREATE, [{'m': model_props()}]),
        )
        response = self.client.post(
            f'{IMPORT_BASE}/prv-1/import-models',
            json={'models': [{'model_id': 'claude-opus-5'}]},
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertIsNone(router.params_for(CREATE)['input_cost_per_million'])

    def test_all_skipped_is_200_not_201(self) -> None:
        """Nothing was created, so nothing was created."""
        self.route(
            (GET_PROVIDER, [{'p': provider_tests.provider_props()}]),
            (EXISTING_IDS, [{'model_id': 'claude-opus-5'}]),
        )
        response = self.client.post(
            f'{IMPORT_BASE}/prv-1/import-models',
            json={'models': [{'model_id': 'claude-opus-5'}]},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['created'], [])
        self.assertEqual(response.json()['skipped'], ['claude-opus-5'])


class PriceSyncTestCase(AIModelTestBase):
    """``POST /ai-models/price-sync/preview`` and ``/apply``."""

    def _rows(self, *, written: bool = True) -> typing.Any:
        return self.route(
            (
                PRICE_ROWS,
                [
                    {
                        'm': model_props(),
                        'p': provider_tests.provider_props(),
                    },
                    {
                        'm': model_props(
                            id='mdl-2',
                            name='Haiku',
                            slug='haiku',
                            model_id='claude-haiku-4-5',
                            input_cost_per_million='1',
                            output_cost_per_million='5',
                        ),
                        'p': provider_tests.provider_props(),
                    },
                    {
                        'm': model_props(
                            id='mdl-3', name='Local', model_id='llama'
                        ),
                        'p': provider_tests.provider_props(),
                    },
                ],
            ),
            (UPDATE, [{'m': model_props()}] if written else []),
        )

    def test_preview(self) -> None:
        """Only differing prices are sent; the rest are counted."""
        self._rows()
        response = self.client.post(BASE + '/price-sync/preview')
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(data['unmatched'], ['Local'])
        self.assertEqual(data['up_to_date'], 1)
        [model] = data['models']
        self.assertEqual(model['id'], 'mdl-1')
        self.assertEqual(model['litellm_key'], 'claude-opus-5')
        self.assertEqual(
            model['fields'],
            [
                {
                    'field': 'input_cost_per_million',
                    'current': '3',
                    'litellm': '5',
                },
                {
                    'field': 'output_cost_per_million',
                    'current': '15',
                    'litellm': '25',
                },
                {
                    'field': 'cache_read_cost_per_million',
                    'current': None,
                    'litellm': '0.5',
                },
                {
                    'field': 'cache_write_cost_per_million',
                    'current': None,
                    'litellm': '6.25',
                },
            ],
        )

    def test_apply_fills_missing_prices_only(self) -> None:
        """Set prices are kept unless the model allows overwrite."""
        router = self._rows()
        response = self.client.post(
            BASE + '/price-sync/apply', json={'models': [{'id': 'mdl-1'}]}
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json(), {'updated': ['mdl-1'], 'skipped': []}
        )
        params = router.params_for(UPDATE)
        self.assertEqual(params['id'], 'mdl-1')
        self.assertEqual(params['cache_read_cost_per_million'], '0.5')
        self.assertEqual(params['cache_write_cost_per_million'], '6.25')
        self.assertEqual(params['input_cost_per_million'], '3')
        self.assertEqual(params['output_cost_per_million'], '15')
        self.assertIsNotNone(params['updated_at'])

    def test_apply_overwrite(self) -> None:
        """``overwrite`` lets a set price change."""
        router = self._rows()
        response = self.client.post(
            BASE + '/price-sync/apply',
            json={'models': [{'id': 'mdl-1', 'overwrite': True}]},
        )
        self.assertEqual(response.status_code, 200, response.text)
        params = router.params_for(UPDATE)
        self.assertEqual(params['input_cost_per_million'], '5')
        self.assertEqual(params['output_cost_per_million'], '25')

    def test_apply_skips_unmatched_unknown_and_unchanged(self) -> None:
        """Nothing is written when there is nothing to change."""
        router = self._rows()
        response = self.client.post(
            BASE + '/price-sync/apply',
            json={
                'models': [{'id': 'mdl-2'}, {'id': 'mdl-3'}, {'id': 'gone'}]
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json(),
            {'updated': [], 'skipped': ['mdl-2', 'mdl-3', 'gone']},
        )
        self.assertFalse(any(UPDATE in q for q, _ in router.calls))

    def test_apply_model_gone_is_404(self) -> None:
        """The shared write path reports a model deleted mid-sync."""
        self._rows(written=False)
        response = self.client.post(
            BASE + '/price-sync/apply', json={'models': [{'id': 'mdl-1'}]}
        )
        self.assertEqual(response.status_code, 404)

    def test_download_failure_is_502(self) -> None:
        """A failed download is a sanitized 502."""
        self._rows()
        self.fetch_prices.side_effect = discovery.DiscoveryError(
            'LiteLLM is down'
        )
        response = self.client.post(BASE + '/price-sync/preview')
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()['detail'], 'LiteLLM is down')


class ModelPermissionTestCase(AIModelTestBase):
    """Permission enforcement for a non-admin principal."""

    is_admin = False

    def test_list_denied(self) -> None:
        """Listing needs ai_model:read."""
        self.route()
        self.assertEqual(self.client.get(BASE + '/').status_code, 403)

    def test_create_denied(self) -> None:
        """Creating needs ai_model:create."""
        self.route()
        response = self.client.post(
            BASE + '/',
            json={
                'provider_id': 'prv-1',
                'name': 'Default Chat',
                'model_id': 'claude-opus-5',
            },
        )
        self.assertEqual(response.status_code, 403)

    def test_patch_denied(self) -> None:
        """Updating needs ai_model:update."""
        self.route()
        response = self.client.patch(
            f'{BASE}/mdl-1',
            json=[{'op': 'replace', 'path': '/enabled', 'value': False}],
        )
        self.assertEqual(response.status_code, 403)

    def test_delete_denied(self) -> None:
        """Deleting needs ai_model:delete."""
        self.route()
        self.assertEqual(self.client.delete(f'{BASE}/mdl-1').status_code, 403)

    def test_import_denied(self) -> None:
        """Importing needs ai_model:create."""
        self.route()
        response = self.client.post(
            f'{IMPORT_BASE}/prv-1/import-models',
            json={'models': [{'model_id': 'claude-opus-5'}]},
        )
        self.assertEqual(response.status_code, 403)

    def test_price_sync_denied(self) -> None:
        """Price sync needs ai_model:update."""
        self.auth_context.permissions = {'ai_model:read'}
        self.route()
        self.assertEqual(
            self.client.post(BASE + '/price-sync/preview').status_code, 403
        )
        response = self.client.post(
            BASE + '/price-sync/apply', json={'models': [{'id': 'mdl-1'}]}
        )
        self.assertEqual(response.status_code, 403)

    def test_read_permission_allows_listing(self) -> None:
        """``ai_model:read`` is enough to list."""
        self.auth_context.permissions = {'ai_model:read'}
        self.route()
        self.assertEqual(self.client.get(BASE + '/').status_code, 200)


class OrgScopeTestCase(AIModelTestBase):
    """Each read and check is in the organization of the path."""

    ORG_ID = provider_tests.ORG_ID

    def test_create_is_in_the_org(self) -> None:
        router = self.route(
            (GET_PROVIDER, [{'p': provider_tests.provider_props()}]),
            (TEAM, [team_props()]),
            (CREATE, [{'m': model_props(access_scope='restricted')}]),
        )
        response = self.client.post(
            BASE + '/',
            json={
                'provider_id': 'prv-1',
                'name': 'Default Chat',
                'model_id': 'claude-opus-5',
                'access_scope': 'restricted',
                'allowed_team_ids': ['tm-1'],
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(
            router.params_for(GET_PROVIDER), {'id': 'prv-1', 'org_id': 'org-1'}
        )
        self.assertEqual(
            router.params_for(SLUG_TAKEN),
            {'slug': 'default-chat', 'org_id': self.ORG_ID},
        )
        self.assertEqual(
            router.params_for(TEAM), {'ids': ['tm-1'], 'org_id': self.ORG_ID}
        )
        self.assertEqual(router.params_for(CREATE)['org_id'], self.ORG_ID)
        create = next(q for q, _ in router.calls if CREATE in q)
        self.assertIn('CREATE (m)-[:BELONGS_TO]->(o)', create)

    def test_a_provider_of_another_org_is_404(self) -> None:
        self.route()
        response = self.client.post(
            BASE + '/',
            json={'provider_id': 'prv-9', 'name': 'X', 'model_id': 'x'},
        )
        self.assertEqual(response.status_code, 404)

    def test_a_team_of_another_org_is_422(self) -> None:
        self.route((GET_PROVIDER, [{'p': provider_tests.provider_props()}]))
        response = self.client.post(
            BASE + '/',
            json={
                'provider_id': 'prv-1',
                'name': 'X',
                'model_id': 'x',
                'access_scope': 'restricted',
                'allowed_team_ids': ['tm-9'],
            },
        )
        self.assertEqual(response.status_code, 422)

    def test_reads_are_in_the_org(self) -> None:
        router = self.route()
        self.assertEqual(self.client.get(BASE + '/').json(), [])
        self.assertEqual(
            router.params_for(LIST_MODELS), {'org_id': self.ORG_ID}
        )
        self.assertEqual(self.client.get(f'{BASE}/mdl-9').status_code, 404)
        self.assertEqual(
            router.params_for(GET_MODEL),
            {'id': 'mdl-9', 'org_id': self.ORG_ID},
        )
        self.assertEqual(self.client.delete(f'{BASE}/mdl-9').status_code, 404)
        self.assertEqual(
            router.params_for(SLUG_OF), {'id': 'mdl-9', 'org_id': self.ORG_ID}
        )
