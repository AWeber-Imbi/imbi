"""Tests for the prompt CMS endpoints."""

import asyncio
import json
import typing
from unittest import mock

import psycopg.errors

from apps.api.tests.endpoints import test_ai_providers as provider_tests
from imbi.api import model_calls, workflows
from imbi.api.endpoints import projects, prompts
from imbi.common import graph

ORG = provider_tests.ORG
BASE = '/prompts'
#: Rendering stays org-scoped: ``project()`` reads organization data.
RENDER_URL = f'/organizations/{ORG}/prompts/render'

GET_PROMPT = prompts._PROMPT_QUERY
LIST_PROMPTS = prompts._LIST_QUERY
LIST_NAMESPACE = prompts._LIST_NAMESPACE_QUERY
GET_VERSION = prompts._VERSION_QUERY
LIST_VERSIONS = prompts._VERSIONS_QUERY
MODEL = prompts._MODEL_QUERY
SET_LABELS = prompts._SET_LABELS_QUERY
SET_EVAL = prompts._SET_EVAL_QUERY
CREATE_PROMPT = 'CREATE (p:Prompt'
CREATE_VERSION = 'CREATE (v:PromptVersion'
UPDATE = 'SET p.'
DELETE_VERSIONS = prompts._DELETE_VERSIONS_QUERY
DELETE_PROMPT = prompts._DELETE_PROMPT_QUERY

STAMP = '2026-10-01T12:00:00Z'

#: An agent prompt of the ``engineering`` organization.
AGENT_PROMPT = {'namespace': 'agents', 'slug': 'engineering.core'}


class Router(provider_tests.QueryRouter):
    """A :class:`QueryRouter` whose results may depend on the params.

    A callable result is called with the query params; it may raise,
    to stand in for a database error.
    """

    def __call__(
        self,
        query: str,
        params: dict[str, typing.Any] | None = None,
        columns: list[str] | None = None,
        raw: bool = False,
    ) -> list[dict[str, typing.Any]]:
        result = super().__call__(query, params, columns, raw)
        if callable(result):
            return typing.cast(
                'list[dict[str, typing.Any]]', result(dict(params or {}))
            )
        return result


def label(name: str = 'stable', version: int = 1) -> dict[str, typing.Any]:
    return {
        'name': name,
        'version': version,
        'updated_by': 'admin@example.com',
        'updated_at': STAMP,
    }


def prompt_props(**overrides: typing.Any) -> dict[str, typing.Any]:
    """Return a Prompt vertex property dict, as AGE stores it."""
    data: dict[str, typing.Any] = {
        'id': 'prm-1',
        'name': 'Mender core',
        'slug': 'core',
        'namespace': 'mender',
        'description': None,
        'icon': None,
        'type': 'core_system',
        'default_label': 'stable',
        'labels': json.dumps([label()]),
        'created_at': STAMP,
        'updated_at': STAMP,
    }
    data.update(overrides)
    return data


def version_props(
    n: int = 1, **overrides: typing.Any
) -> dict[str, typing.Any]:
    """Return a PromptVersion vertex property dict, as AGE stores it."""
    data: dict[str, typing.Any] = {
        'id': f'ver-{n}',
        'prompt_id': 'prm-1',
        'n': n,
        'summary': 'First pass',
        'system': 'You triage {{ project_slug }}.',
        'messages': json.dumps([]),
        'tools': json.dumps([]),
        'model': 'default-chat',
        'model_id': 'claude-opus-5',
        'params': json.dumps({'max_tokens': 4096, 'temperature': 1.0}),
        'variable_schema': json.dumps(
            {'project_slug': {'type': 'str', 'required': True}}
        ),
        'content_sha256': 'abc',
        'eval_summary': None,
        'created_by': 'admin@example.com',
        'created_at': STAMP,
    }
    data.update(overrides)
    return data


def prompt_row(latest: int = 1, **overrides: typing.Any) -> list[dict]:
    return [{'p': prompt_props(**overrides), 'latest': latest}]


def version_row(n: int = 1, **overrides: typing.Any) -> list[dict]:
    return [{'v': version_props(n, **overrides)}]


MODEL_ROW = [{'model_id': 'claude-opus-5', 'enabled': True}]


class PromptTestBase(provider_tests.AIProviderTestBase):
    """Admin principal, a mocked graph, and a mocked call record."""

    def setUp(self) -> None:
        super().setUp()
        self.calls = mock.AsyncMock()
        self.calls.repeat.return_value = None
        self.test_app.dependency_overrides[model_calls._inject_store] = (
            lambda: self.calls
        )
        self.workflow_store = mock.AsyncMock()
        self.test_app.dependency_overrides[workflows._inject_store] = (
            lambda: self.workflow_store
        )
        # The org routes (render, run) read the id of the route's org.
        member = mock.patch.object(
            prompts.organizations,
            'check_member',
            mock.AsyncMock(return_value='org-1'),
        )
        member.start()
        self.addCleanup(member.stop)

    def route(self, *rules: tuple[str, typing.Any]) -> Router:
        # Every organization a test names exists, unless a rule says
        # otherwise first.
        router = Router(*rules, (prompts._ORG_ID_QUERY, [{'id': 'org-1'}]))
        self.mock_db.execute.side_effect = router
        return router

    def as_principal(self, *grants: str) -> None:
        """Act as a non-admin holding only ``grants``."""
        self.user.is_admin = False
        self.auth_context.permissions = set(grants)

    def in_orgs(self, *orgs: str) -> None:
        """Make the caller a member of ``orgs`` only."""
        patcher = mock.patch.object(
            prompts,
            'caller_org_slugs',
            mock.AsyncMock(return_value=set(orgs)),
        )
        patcher.start()
        self.addCleanup(patcher.stop)


class ReadPromptTestCase(PromptTestBase):
    def test_list_sorts_and_parses_labels(self) -> None:
        self.route(
            (
                LIST_PROMPTS,
                [
                    {'p': prompt_props(), 'latest': 14},
                    {
                        'p': prompt_props(
                            id='prm-2', namespace='imbi-assistant'
                        ),
                        'latest': None,
                    },
                ],
            )
        )
        response = self.client.get(BASE + '/')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(
            [row['ref'] for row in data],
            ['imbi-assistant/core', 'mender/core'],
        )
        self.assertEqual(data[1]['latest_version'], 14)
        self.assertEqual(data[0]['latest_version'], 0)
        self.assertEqual(data[1]['labels'][0]['name'], 'stable')

    def test_list_filters_by_namespace(self) -> None:
        router = self.route((LIST_NAMESPACE, prompt_row()))
        response = self.client.get(BASE + '/?namespace=mender')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            router.params_for(LIST_NAMESPACE)['namespace'], 'mender'
        )

    def test_list_versions_newest_first_with_labels(self) -> None:
        self.route(
            (GET_PROMPT, prompt_row(2)),
            (
                LIST_VERSIONS,
                [{'v': version_props(1)}, {'v': version_props(2)}],
            ),
        )
        response = self.client.get(BASE + '/mender/core/versions')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual([v['n'] for v in data], [2, 1])
        self.assertEqual(data[1]['labels'], ['stable'])
        self.assertEqual(data[1]['ref'], 'mender/core@1')
        self.assertEqual(data[1]['params']['max_tokens'], 4096)

    def test_permission_required(self) -> None:
        self.as_principal()
        response = self.client.get(BASE + '/')
        self.assertEqual(response.status_code, 403)


class CreatePromptTestCase(PromptTestBase):
    def _body(self, **version: typing.Any) -> dict[str, typing.Any]:
        return {
            'namespace': 'mender',
            'name': 'Core',
            'type': 'core_system',
            'version': {
                'system': 'Hello {{ name }}',
                'model': 'default-chat',
                'params': {'max_tokens': 1024},
                'variable_schema': {'name': {'type': 'str'}},
                **version,
            },
        }

    def test_create_writes_prompt_and_first_version(self) -> None:
        router = self.route(
            (MODEL, MODEL_ROW), (CREATE_PROMPT, [{'p': prompt_props()}])
        )
        response = self.client.post(BASE + '/', json=self._body())
        self.assertEqual(response.status_code, 201, response.text)
        data = response.json()
        self.assertEqual(data['ref'], 'mender/core')
        self.assertEqual(data['latest_version'], 1)
        self.assertEqual(data['labels'][0]['version'], 1)
        params = router.params_for(CREATE_PROMPT)
        self.assertIn(CREATE_VERSION, router.calls[-1][0])
        self.assertEqual(params['v_n'], 1)
        self.assertEqual(params['v_model_id'], 'claude-opus-5')
        self.assertEqual(json.loads(params['labels'])[0]['name'], 'stable')
        self.assertEqual(len(params['v_content_sha256']), 64)
        # A global prompt can name a model of any organization.
        self.assertIsNone(router.params_for(MODEL)['org'])

    def test_create_without_promote_sets_no_label(self) -> None:
        # A developer may create a prompt, but pointing a label at a
        # version changes what consumers run, which needs promote.
        self.as_principal('prompt:create', 'prompt:update')
        self.in_orgs('engineering')
        router = self.route(
            (MODEL, MODEL_ROW), (CREATE_PROMPT, [{'p': prompt_props()}])
        )
        response = self.client.post(
            BASE + '/', json={**self._body(), **AGENT_PROMPT}
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()['labels'], [])
        self.assertEqual(response.json()['default_label'], 'stable')
        params = router.params_for(CREATE_PROMPT)
        self.assertEqual(json.loads(params['labels']), [])

    def test_create_org_agent_prompt_with_agent_write_labels_it(
        self,
    ) -> None:
        # An organization's agent prompt is part of the agent, so
        # agent:write may label it without prompt:promote.
        self.as_principal('prompt:create', 'agent:write')
        self.route(
            (MODEL, MODEL_ROW), (CREATE_PROMPT, [{'p': prompt_props()}])
        )
        body = {
            **self._body(),
            'namespace': 'agents',
            'slug': 'engineering.triage',
        }
        with mock.patch.object(
            prompts,
            'caller_org_slugs',
            mock.AsyncMock(return_value={'engineering'}),
        ):
            response = self.client.post(BASE + '/', json=body)
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(
            [(lb['name'], lb['version']) for lb in response.json()['labels']],
            [('stable', 1)],
        )

    def test_create_with_promote_labels_version_one(self) -> None:
        self.as_principal('prompt:create', 'prompt:promote')
        self.in_orgs('engineering')
        self.route(
            (MODEL, MODEL_ROW), (CREATE_PROMPT, [{'p': prompt_props()}])
        )
        response = self.client.post(
            BASE + '/', json={**self._body(), **AGENT_PROMPT}
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(
            [(lb['name'], lb['version']) for lb in response.json()['labels']],
            [('stable', 1)],
        )

    def test_create_links_an_org_prompt_to_its_org(self) -> None:
        router = self.route(
            (MODEL, MODEL_ROW), (CREATE_PROMPT, [{'p': prompt_props()}])
        )
        response = self.client.post(
            BASE + '/', json={**self._body(), **AGENT_PROMPT}
        )
        self.assertEqual(response.status_code, 201, response.text)
        query, params = router.calls[-1]
        self.assertIn('MATCH (o:Organization', query)
        self.assertIn('CREATE (p)-[:BELONGS_TO]->(o)', query)
        self.assertEqual(params['org_slug'], 'engineering')
        # The write matches the organization that the checks read.
        self.assertIn('{id: {org_id}, slug: {org_slug}}', query)
        self.assertEqual(params['org_id'], 'org-1')

    def test_create_when_org_changes_after_lookup_is_409(self) -> None:
        # The organization was deleted or renamed after the lookup, so
        # the create statement matches nothing.
        self.route((MODEL, MODEL_ROW), (CREATE_PROMPT, []))
        response = self.client.post(
            BASE + '/', json={**self._body(), **AGENT_PROMPT}
        )
        self.assertEqual(response.status_code, 409, response.text)

    def test_create_in_a_missing_org_is_422(self) -> None:
        router = self.route(
            (MODEL, MODEL_ROW),
            (prompts._ORG_ID_QUERY, []),
            (CREATE_PROMPT, [{'p': prompt_props()}]),
        )
        response = self.client.post(
            BASE + '/', json={**self._body(), **AGENT_PROMPT}
        )
        self.assertEqual(response.status_code, 422, response.text)
        self.assertFalse(
            any(CREATE_PROMPT in query for query, _ in router.calls)
        )

    def test_create_default_prompt_has_no_org(self) -> None:
        router = self.route(
            (MODEL, MODEL_ROW), (CREATE_PROMPT, [{'p': prompt_props()}])
        )
        response = self.client.post(BASE + '/', json=self._body())
        self.assertEqual(response.status_code, 201, response.text)
        self.assertNotIn('Organization', router.calls[-1][0])

    def test_unlabelled_prompt_does_not_resolve(self) -> None:
        self.route((GET_PROMPT, prompt_row(1, labels=json.dumps([]))))
        response = self.client.get(
            BASE + '/resolve', params={'ref': 'mender/core@stable'}
        )
        self.assertEqual(response.status_code, 404)

    def test_duplicate_is_409(self) -> None:
        self.route((MODEL, MODEL_ROW), (GET_PROMPT, prompt_row()))
        response = self.client.post(BASE + '/', json=self._body())
        self.assertEqual(response.status_code, 409)

    def test_concurrent_duplicate_is_409(self) -> None:
        """A ref claimed between the check and the write is a 409."""

        def collide(_params: dict[str, typing.Any]) -> list[dict]:
            raise psycopg.errors.UniqueViolation('duplicate key')

        self.route((MODEL, MODEL_ROW), (CREATE_PROMPT, collide))
        response = self.client.post(BASE + '/', json=self._body())
        self.assertEqual(response.status_code, 409)

    def test_unknown_model_is_422(self) -> None:
        self.route()
        response = self.client.post(BASE + '/', json=self._body())
        self.assertEqual(response.status_code, 422)
        self.assertIn('not in the catalog', response.json()['detail'])

    def test_disabled_model_is_422(self) -> None:
        self.route((MODEL, [{'model_id': 'x', 'enabled': False}]))
        response = self.client.post(BASE + '/', json=self._body())
        self.assertEqual(response.status_code, 422)

    def test_no_model_is_allowed(self) -> None:
        self.route((CREATE_PROMPT, [{'p': prompt_props()}]))
        response = self.client.post(BASE + '/', json=self._body(model=None))
        self.assertEqual(response.status_code, 201, response.text)

    def test_decision_model_is_422(self) -> None:
        self.route(
            (
                MODEL,
                [
                    {
                        'model_id': 'jev-latest',
                        'enabled': True,
                        'model_type': 'decision',
                    }
                ],
            )
        )
        response = self.client.post(BASE + '/', json=self._body())
        self.assertEqual(response.status_code, 422)
        self.assertIn('needs a generative model', response.json()['detail'])

    def test_template_syntax_error_is_422(self) -> None:
        self.route((MODEL, MODEL_ROW))
        response = self.client.post(
            BASE + '/', json=self._body(system='Hello {{ name ')
        )
        self.assertEqual(response.status_code, 422)
        self.assertIn('system: line 1', response.json()['detail'])

    def test_variable_named_like_a_provider_is_422(self) -> None:
        self.route((MODEL, MODEL_ROW))
        response = self.client.post(
            BASE + '/',
            json=self._body(variable_schema={'project': {'type': 'int'}}),
        )
        self.assertEqual(response.status_code, 422)

    def test_undeclared_variable_is_422(self) -> None:
        self.route((MODEL, MODEL_ROW))
        response = self.client.post(
            BASE + '/', json=self._body(system='Task {{ task }}.')
        )
        self.assertEqual(response.status_code, 422)
        self.assertIn(
            'system: undeclared variables: task', response.json()['detail']
        )

    def test_unknown_filter_is_422(self) -> None:
        self.route((MODEL, MODEL_ROW))
        response = self.client.post(
            BASE + '/', json=self._body(system='Hello {{ name | nope }}')
        )
        self.assertEqual(response.status_code, 422)
        self.assertIn("No filter named 'nope'", response.json()['detail'])

    def test_invalid_namespace_is_422(self) -> None:
        body = self._body()
        body['namespace'] = 'Not Valid'
        response = self.client.post(BASE + '/', json=body)
        self.assertEqual(response.status_code, 422)

    def test_digit_only_default_label_is_422(self) -> None:
        body = self._body()
        body['default_label'] = '2026'
        response = self.client.post(BASE + '/', json=body)
        self.assertEqual(response.status_code, 422)


class CreateVersionTestCase(PromptTestBase):
    URL = BASE + '/mender/core/versions'
    BODY: typing.ClassVar[dict[str, typing.Any]] = {
        'system': 'You triage {{ project_slug }}.',
        'model': 'default-chat',
        'params': {'max_tokens': 4096, 'temperature': 1.0},
        'variable_schema': {'project_slug': {'type': 'str', 'required': True}},
    }

    def test_cuts_next_version(self) -> None:
        router = self.route(
            (GET_PROMPT, prompt_row(3)),
            (GET_VERSION, version_row(3)),
            (MODEL, MODEL_ROW),
            (CREATE_VERSION, [{'v': version_props(4)}]),
        )
        response = self.client.post(
            self.URL, json={**self.BODY, 'summary': 'Tighten rules'}
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()['n'], 4)
        self.assertEqual(response.json()['summary'], 'Tighten rules')
        params = router.params_for(CREATE_VERSION)
        self.assertEqual(params['n'], 4)

    def test_same_content_is_a_no_op(self) -> None:
        sha = prompts.content_sha256(
            prompts.PromptVersionContent.model_validate(self.BODY)
        )
        router = self.route(
            (GET_PROMPT, prompt_row(3)),
            (GET_VERSION, version_row(3, content_sha256=sha)),
        )
        response = self.client.post(
            self.URL, json={**self.BODY, 'summary': 'ignored'}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['n'], 3)
        self.assertFalse(
            any(CREATE_VERSION in query for query, _ in router.calls)
        )

    def test_concurrent_save_is_409(self) -> None:
        def collide(_params: dict[str, typing.Any]) -> list[dict]:
            raise psycopg.errors.UniqueViolation('duplicate key')

        self.route(
            (GET_PROMPT, prompt_row(3)),
            (GET_VERSION, version_row(3)),
            (MODEL, MODEL_ROW),
            (CREATE_VERSION, collide),
        )
        response = self.client.post(self.URL, json=self.BODY)
        self.assertEqual(response.status_code, 409)

    def test_prompt_moved_during_save_is_409(self) -> None:
        # A rename moved the prompt after the read, so the match on the
        # authorized reference finds nothing and no version is saved.
        router = self.route(
            (GET_PROMPT, prompt_row(3)),
            (GET_VERSION, version_row(3)),
            (MODEL, MODEL_ROW),
            (CREATE_VERSION, []),
        )
        response = self.client.post(self.URL, json=self.BODY)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(
            response.json()['detail'], prompts.PROMPT_CHANGED_DETAIL
        )
        params = router.params_for(CREATE_VERSION)
        self.assertEqual(
            (params['read_namespace'], params['read_slug']),
            ('mender', 'core'),
        )

    def test_requires_update_permission(self) -> None:
        self.as_principal('prompt:read')
        response = self.client.post(self.URL, json=self.BODY)
        self.assertEqual(response.status_code, 403)

    def test_update_permission_is_enough(self) -> None:
        self.as_principal('prompt:update')
        self.in_orgs('engineering')
        self.route(
            (GET_PROMPT, prompt_row(0, **AGENT_PROMPT)),
            (MODEL, MODEL_ROW),
            (CREATE_VERSION, [{'v': version_props(1)}]),
        )
        response = self.client.post(
            BASE + '/agents/engineering.core/versions', json=self.BODY
        )
        self.assertEqual(response.status_code, 201, response.text)


class LabelTestCase(PromptTestBase):
    def test_promote_moves_label(self) -> None:
        moved = [label('stable', 1), label('canary', 2)]
        router = self.route(
            (GET_PROMPT, prompt_row(2)),
            (GET_VERSION, version_row(2)),
            (
                SET_LABELS,
                [{'p': prompt_props(labels=json.dumps(moved))}],
            ),
        )
        response = self.client.put(
            BASE + '/mender/core/labels/canary', json={'version': 2}
        )
        self.assertEqual(response.status_code, 200, response.text)
        params = router.params_for(SET_LABELS)
        self.assertEqual(params['expected_updated_at'], STAMP)
        written = {
            item['name']: item['version']
            for item in json.loads(params['labels'])
        }
        self.assertEqual(written, {'stable': 1, 'canary': 2})
        self.assertEqual(
            {item['name'] for item in response.json()['labels']},
            {'stable', 'canary'},
        )

    def test_concurrent_label_write_is_409(self) -> None:
        self.route((GET_PROMPT, prompt_row(2)), (GET_VERSION, version_row(2)))
        response = self.client.put(
            BASE + '/mender/core/labels/canary', json={'version': 2}
        )
        self.assertEqual(response.status_code, 409)

    def test_promote_to_missing_version_is_404(self) -> None:
        self.route((GET_PROMPT, prompt_row(2)))
        response = self.client.put(
            BASE + '/mender/core/labels/canary', json={'version': 9}
        )
        self.assertEqual(response.status_code, 404)

    def test_digit_only_label_is_422(self) -> None:
        self.route((GET_PROMPT, prompt_row(2)), (GET_VERSION, version_row(2)))
        response = self.client.put(
            BASE + '/mender/core/labels/2026', json={'version': 2}
        )
        self.assertEqual(response.status_code, 422)

    def test_promote_needs_promote_permission(self) -> None:
        self.as_principal('prompt:read', 'prompt:update', 'agent:write')
        router = self.route((GET_PROMPT, prompt_row(2)))
        response = self.client.put(
            BASE + '/mender/core/labels/stable', json={'version': 1}
        )
        self.assertEqual(response.status_code, 403)
        # 403 comes before the read, so it does not confirm the prompt.
        self.assertEqual(router.calls, [])

    def test_agent_write_moves_label_of_org_agent_prompt(self) -> None:
        self.as_principal('prompt:update', 'agent:write')
        agent_prompt = {'namespace': 'agents', 'slug': 'engineering.triage'}
        router = self.route(
            (GET_PROMPT, prompt_row(2, **agent_prompt)),
            (GET_VERSION, version_row(2)),
            (SET_LABELS, [{'p': prompt_props(**agent_prompt)}]),
        )
        with mock.patch.object(
            prompts,
            'caller_org_slugs',
            mock.AsyncMock(return_value={'engineering'}),
        ):
            response = self.client.put(
                BASE + '/agents/engineering.triage/labels/stable',
                json={'version': 2},
            )
        self.assertEqual(response.status_code, 200, response.text)
        (written,) = json.loads(router.params_for(SET_LABELS)['labels'])
        self.assertEqual((written['name'], written['version']), ('stable', 2))

    def test_agent_write_needs_membership_of_the_prompt_org(self) -> None:
        self.as_principal('prompt:update', 'agent:write')
        with mock.patch.object(
            prompts,
            'caller_org_slugs',
            mock.AsyncMock(return_value={'marketing'}),
        ):
            response = self.client.put(
                BASE + '/agents/engineering.triage/labels/stable',
                json={'version': 2},
            )
        self.assertEqual(response.status_code, 404)

    def test_delete_default_label_is_409(self) -> None:
        self.route((GET_PROMPT, prompt_row()))
        response = self.client.delete(BASE + '/mender/core/labels/stable')
        self.assertEqual(response.status_code, 409)

    def test_delete_unknown_label_is_404(self) -> None:
        self.route((GET_PROMPT, prompt_row()))
        response = self.client.delete(BASE + '/mender/core/labels/nope')
        self.assertEqual(response.status_code, 404)

    def test_default_label_must_exist(self) -> None:
        self.route((GET_PROMPT, prompt_row()))
        response = self.client.put(
            BASE + '/mender/core/default-label', json={'label': 'canary'}
        )
        self.assertEqual(response.status_code, 422)

    def test_set_default_label(self) -> None:
        labels = json.dumps([label('stable', 1), label('canary', 2)])
        router = self.route(
            (GET_PROMPT, prompt_row(2, labels=labels)),
            (
                SET_LABELS,
                [{'p': prompt_props(labels=labels, default_label='canary')}],
            ),
        )
        response = self.client.put(
            BASE + '/mender/core/default-label', json={'label': 'canary'}
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['default_label'], 'canary')
        self.assertEqual(
            router.params_for(SET_LABELS)['default_label'], 'canary'
        )


class PatchPromptTestCase(PromptTestBase):
    URL = BASE + '/mender/core'

    def test_update_can_change_name(self) -> None:
        self.as_principal('prompt:update')
        self.in_orgs('engineering')
        row = prompt_row(**AGENT_PROMPT)
        router = self.route((GET_PROMPT, row), (UPDATE, row))
        response = self.client.patch(
            BASE + '/agents/engineering.core',
            json=[{'op': 'replace', 'path': '/name', 'value': 'X'}],
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['name'], 'X')
        params = router.params_for(UPDATE)
        self.assertEqual(
            (params['read_namespace'], params['read_slug']),
            ('agents', 'engineering.core'),
        )

    def test_org_promoter_cannot_rename_into_a_default_prompt(self) -> None:
        self.as_principal('prompt:update', 'prompt:promote')
        self.in_orgs('engineering')
        self.route((GET_PROMPT, prompt_row(**AGENT_PROMPT)))
        response = self.client.patch(
            BASE + '/agents/engineering.core',
            json=[
                {'op': 'replace', 'path': '/namespace', 'value': 'mender'},
                {'op': 'replace', 'path': '/slug', 'value': 'core'},
            ],
        )
        self.assertEqual(response.status_code, 403, response.text)

    def test_update_after_a_move_is_409(self) -> None:
        # #780: the prompt moved (an organization rename) after the
        # read, so the match on the read slug finds nothing.
        self.route((GET_PROMPT, prompt_row()), (UPDATE, []))
        response = self.client.patch(
            self.URL, json=[{'op': 'replace', 'path': '/name', 'value': 'X'}]
        )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(
            response.json()['detail'], prompts.PROMPT_CHANGED_DETAIL
        )

    def _rename_into_org(self) -> typing.Any:
        self.route(
            (GET_PROMPT, prompt_row()),
            (prompts._ORG_ID_QUERY, [{'id': 'org-1'}]),
        )
        return self.client.patch(
            self.URL,
            json=[
                {'op': 'replace', 'path': '/namespace', 'value': 'agents'},
                {'op': 'replace', 'path': '/slug', 'value': 'eng.core'},
            ],
        )

    def test_rename_into_org_prefix_holds_org_lock(self) -> None:
        response = self._rename_into_org()
        self.assertEqual(response.status_code, 200, response.text)
        call = self.mock_db._execute_batch.await_args
        guard, write = call.args[0]
        self.assertEqual(guard.params, {'org_id': 'org-1', 'org_slug': 'eng'})
        self.assertTrue(guard.expect_rows)
        self.assertTrue(write.expect_rows)
        self.assertEqual(
            (write.params['namespace'], write.params['slug']),
            ('agents', 'eng.core'),
        )
        self.assertEqual(
            call.kwargs['shared_lock'], 'organization-delete:org-1'
        )

    def test_rename_into_org_prefix_links_the_org(self) -> None:
        self._rename_into_org()
        _guard, write = self.mock_db._execute_batch.await_args.args[0]
        self.assertIn('CREATE (p)-[:BELONGS_TO]->(o)', write.cypher)
        self.assertEqual(write.params['dest_org_id'], 'org-1')

    def test_rename_into_a_missing_org_is_422(self) -> None:
        self.route((GET_PROMPT, prompt_row()), (prompts._ORG_ID_QUERY, []))
        response = self.client.patch(
            self.URL,
            json=[
                {'op': 'replace', 'path': '/namespace', 'value': 'agents'},
                {'op': 'replace', 'path': '/slug', 'value': 'gone.core'},
            ],
        )
        self.assertEqual(response.status_code, 422, response.text)

    def test_rename_out_of_an_org_unlinks_it(self) -> None:
        row = prompt_row(**AGENT_PROMPT, org_id='org-1')
        router = self.route((GET_PROMPT, row), (UPDATE, row))
        response = self.client.patch(
            BASE + '/agents/engineering.core',
            json=[
                {'op': 'replace', 'path': '/namespace', 'value': 'mender'},
                {'op': 'replace', 'path': '/slug', 'value': 'core'},
            ],
        )
        self.assertEqual(response.status_code, 200, response.text)
        (query,) = [q for q, _ in router.calls if UPDATE in q]
        self.assertIn('DELETE e REMOVE p.org_id', query)
        # The response reports the committed owner.
        self.assertEqual(response.json()['scope'], 'default')

    def test_rename_in_the_same_org_keeps_the_link(self) -> None:
        row = prompt_row(**AGENT_PROMPT, org_id='org-1')
        self.route(
            (
                GET_PROMPT,
                lambda params: row
                if params['slug'] == 'engineering.core'
                else [],
            ),
            (prompts._ORG_ID_QUERY, [{'id': 'org-1'}]),
        )
        response = self.client.patch(
            BASE + '/agents/engineering.core',
            json=[
                {
                    'op': 'replace',
                    'path': '/slug',
                    'value': 'engineering.other',
                }
            ],
        )
        self.assertEqual(response.status_code, 200, response.text)
        _guard, write = self.mock_db._execute_batch.await_args.args[0]
        self.assertNotIn('BELONGS_TO', write.cypher)
        self.assertEqual(response.json()['scope'], 'org')

    def test_rename_into_renamed_org_is_409(self) -> None:
        # The destination organization was renamed after the read, so
        # the guard matches nothing and the batch rolls back.
        self.mock_db._execute_batch.side_effect = (
            graph.StatementMatchedNothing(prompts._ORG_GUARD_QUERY)
        )
        response = self._rename_into_org()
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(
            response.json()['detail'], prompts.PROMPT_CHANGED_DETAIL
        )

    def test_rename_needs_promote(self) -> None:
        self.as_principal('prompt:update')
        self.route((GET_PROMPT, prompt_row()))
        response = self.client.patch(
            self.URL,
            json=[{'op': 'replace', 'path': '/slug', 'value': 'other'}],
        )
        self.assertEqual(response.status_code, 403)

    def test_rename_to_taken_ref_is_409(self) -> None:
        self.route(
            (
                GET_PROMPT,
                lambda params: prompt_row(
                    id='prm-1' if params['slug'] == 'core' else 'prm-2'
                ),
            )
        )
        response = self.client.patch(
            self.URL,
            json=[{'op': 'replace', 'path': '/slug', 'value': 'other'}],
        )
        self.assertEqual(response.status_code, 409)

    def test_rename_to_invalid_slug_is_422(self) -> None:
        self.route((GET_PROMPT, prompt_row()))
        for value in ('Core', 'a/b'):
            response = self.client.patch(
                self.URL,
                json=[{'op': 'replace', 'path': '/slug', 'value': value}],
            )
            self.assertEqual(response.status_code, 422, value)

    def test_labels_are_read_only(self) -> None:
        self.route((GET_PROMPT, prompt_row()))
        response = self.client.patch(
            self.URL, json=[{'op': 'replace', 'path': '/labels', 'value': []}]
        )
        self.assertEqual(response.status_code, 400)


class ResolveTestCase(PromptTestBase):
    def _route(self) -> Router:
        labels = json.dumps([label('stable', 1), label('canary', 2)])
        return self.route(
            (GET_PROMPT, prompt_row(2, labels=labels)),
            (
                GET_VERSION,
                lambda params: version_row(params['n']),
            ),
        )

    def resolve(self, ref: str) -> typing.Any:
        return self.client.get(BASE + '/resolve', params={'ref': ref})

    def test_resolves_label(self) -> None:
        self._route()
        response = self.resolve('mender/core@canary')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['label'], 'canary')
        self.assertEqual(response.json()['version']['n'], 2)

    def test_resolves_version_number(self) -> None:
        self._route()
        response = self.resolve('mender/core@1')
        self.assertEqual(response.json()['label'], None)
        self.assertEqual(response.json()['version']['n'], 1)

    def test_unknown_label_falls_back_to_default(self) -> None:
        self._route()
        response = self.resolve('mender/core@testing')
        self.assertEqual(response.json()['label'], 'stable')
        self.assertEqual(response.json()['version']['n'], 1)

    def test_no_label_uses_default(self) -> None:
        self._route()
        self.assertEqual(self.resolve('mender/core').json()['label'], 'stable')

    def test_invalid_ref_is_422(self) -> None:
        self.route()
        self.assertEqual(self.resolve('no-slash').status_code, 422)


class RenderTestCase(PromptTestBase):
    def _route(self, **version: typing.Any) -> Router:
        return self.route(
            (GET_PROMPT, prompt_row()),
            (GET_VERSION, version_row(1, **version)),
        )

    def render(self, **variables: typing.Any) -> typing.Any:
        return self.client.post(
            RENDER_URL,
            json={'ref': 'mender/core@stable', 'variables': variables},
        )

    def test_renders_system_and_messages(self) -> None:
        self._route(
            messages=json.dumps(
                [{'role': 'user', 'content': 'Fix {{ project_slug }}'}]
            )
        )
        response = self.render(project_slug='billing')
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(data['system'], 'You triage billing.')
        self.assertEqual(data['messages'][0]['content'], 'Fix billing')
        self.assertEqual(data['ref'], 'mender/core@1')
        self.assertEqual(data['label'], 'stable')
        self.assertEqual(data['model_id'], 'claude-opus-5')

    def test_missing_variable_is_422(self) -> None:
        self._route()
        response = self.render()
        self.assertEqual(response.status_code, 422)
        self.assertIn('project_slug', response.json()['detail'])

    def test_unknown_variable_is_422(self) -> None:
        self._route()
        response = self.render(project_slug='x', other=1)
        self.assertEqual(response.status_code, 422)

    def test_project_provider(self) -> None:
        self._route(
            system='Team: {{ project(project_id).name }}',
            variable_schema=json.dumps(
                {'project_id': {'type': 'str', 'required': True}}
            ),
        )
        found = mock.Mock()
        found.model_dump.return_value = {'name': 'Billing'}
        with mock.patch.object(
            projects, 'fetch_project', mock.AsyncMock(return_value=found)
        ) as fetch:
            response = self.render(project_id='p-1')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['system'], 'Team: Billing')
        self.assertEqual(fetch.await_args.args[1:3], (ORG, 'p-1'))

    def test_agent_prompt_of_another_org_is_422(self) -> None:
        """#1044: an org-scoped token cannot read the agent prompt of
        another organization of its user through its own org path."""
        self.route(
            (GET_PROMPT, prompt_row(namespace='agents', slug='other.triage')),
            (GET_VERSION, version_row(1)),
        )
        response = self.client.post(
            RENDER_URL,
            json={'ref': 'agents/other.triage@1', 'variables': {}},
        )
        self.assertEqual(response.status_code, 422, response.text)
        self.assertIn('belongs to organization', response.json()['detail'])

    def test_agent_prompt_without_org_prefix_renders(self) -> None:
        self.route(
            (GET_PROMPT, prompt_row(namespace='agents', slug='triage')),
            (GET_VERSION, version_row(1)),
        )
        response = self.client.post(
            RENDER_URL,
            json={
                'ref': 'agents/triage@1',
                'variables': {'project_slug': 'x'},
            },
        )
        self.assertEqual(response.status_code, 200, response.text)

    def test_project_provider_needs_project_read(self) -> None:
        self.as_principal('prompt:read')
        self._route(
            system='{{ project(project_id).name }}',
            variable_schema=json.dumps({'project_id': {'type': 'str'}}),
        )
        response = self.render(project_id='p-1')
        self.assertEqual(response.status_code, 403)


class EvaluationAndDeleteTestCase(PromptTestBase):
    def test_records_evaluation(self) -> None:
        router = self.route(
            (GET_PROMPT, prompt_row()), (GET_VERSION, version_row(1))
        )
        response = self.client.put(
            BASE + '/mender/core/versions/1/evaluation',
            json={
                'verdict': 'pass',
                'run_id': 'eval-7d4f2a',
                'metrics': [{'label': 'Accepted', 'value': '78%'}],
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        stored = json.loads(router.params_for(SET_EVAL)['eval_summary'])
        self.assertEqual(stored['verdict'], 'pass')
        self.assertEqual(
            response.json()['eval_summary']['run_id'], 'eval-7d4f2a'
        )

    def test_delete_removes_versions_then_prompt(self) -> None:
        self.route((GET_PROMPT, prompt_row()))
        response = self.client.delete(BASE + '/mender/core')
        self.assertEqual(response.status_code, 204)
        versions, prompt = self.mock_db._execute_batch.await_args.args[0]
        self.assertEqual(
            (versions.cypher, prompt.cypher), (DELETE_VERSIONS, DELETE_PROMPT)
        )
        self.assertTrue(prompt.expect_rows)
        self.assertEqual(
            (prompt.params['namespace'], prompt.params['slug']),
            ('mender', 'core'),
        )

    def test_delete_after_rename_is_409(self) -> None:
        # A rename after the read moves the prompt, so the prompt delete
        # matches nothing and the batch rolls back.
        self.mock_db._execute_batch.side_effect = (
            graph.StatementMatchedNothing(DELETE_PROMPT)
        )
        self.route((GET_PROMPT, prompt_row()))
        response = self.client.delete(BASE + '/mender/core')
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(
            response.json()['detail'], prompts.PROMPT_CHANGED_DETAIL
        )


class ByNameOrgPromptTestCase(PromptTestBase):
    """A route with no organization finds a prompt by name; when that
    is an organization's prompt that the slug does not name (an older
    agent prompt), only its members see it."""

    def test_non_member_gets_404(self) -> None:
        self.as_principal('prompt:read')
        row = prompt_row(namespace='agents', slug='triage', org_id='org-9')
        for orgs, status in ((['org-1'], 404), (['org-9'], 200)):
            with (
                self.subTest(orgs=orgs),
                mock.patch.object(
                    prompts,
                    'caller_org_ids',
                    mock.AsyncMock(return_value=orgs),
                ),
            ):
                self.route((GET_PROMPT, row))
                response = self.client.get(BASE + '/agents/triage')
                self.assertEqual(response.status_code, status, response.text)


class DefaultPromptTestCase(PromptTestBase):
    """Every organization uses a default prompt, so only an installation
    admin changes it: a role in one organization is not enough."""

    WRITES: typing.ClassVar[list[tuple[str, str, typing.Any]]] = [
        ('post', '/versions', {'system': 'x', 'model': 'default-chat'}),
        ('patch', '', [{'op': 'replace', 'path': '/name', 'value': 'X'}]),
        ('delete', '', None),
        ('put', '/labels/stable', {'version': 1}),
        ('delete', '/labels/canary', None),
        ('put', '/default-label', {'label': 'stable'}),
        ('put', '/versions/1/evaluation', {'verdict': 'pass'}),
    ]

    def test_org_admin_cannot_change_a_default_prompt(self) -> None:
        self.as_principal(
            'prompt:create',
            'prompt:read',
            'prompt:update',
            'prompt:promote',
            'prompt:delete',
            'prompt:evaluate',
        )
        url = BASE + '/imbi-assistant/system'
        for method, path, body in self.WRITES:
            with self.subTest(method=method, path=path):
                router = self.route((GET_PROMPT, prompt_row()))
                response = self.client.request(method, url + path, json=body)
                self.assertEqual(response.status_code, 403, response.text)
                # 403 comes before the read.
                self.assertEqual(router.calls, [])
        response = self.client.post(
            BASE + '/',
            json={
                'namespace': 'imbi-assistant',
                'slug': 'other',
                'name': 'Other',
                'version': {'system': 'x', 'model': 'default-chat'},
            },
        )
        self.assertEqual(response.status_code, 403, response.text)

    def test_org_admin_can_read_a_default_prompt(self) -> None:
        self.as_principal('prompt:read', 'prompt:update')
        self.route((GET_PROMPT, prompt_row()))
        response = self.client.get(BASE + '/imbi-assistant/system')
        self.assertEqual(response.status_code, 200, response.text)

    def test_org_prompt_uses_the_role_in_its_org_only(self) -> None:
        # The caller has prompt:update from a role in another
        # organization, and no role in the organization of the prompt.
        self.as_principal('prompt:update')
        self.in_orgs('engineering')
        with mock.patch.object(
            prompts.organizations,
            'org_permissions',
            mock.AsyncMock(return_value=set()),
        ):
            response = self.client.post(
                BASE + '/agents/engineering.core/versions',
                json={'system': 'x', 'model': 'default-chat'},
            )
        self.assertEqual(response.status_code, 403, response.text)


class WorkflowPromptTestCase(PromptTestBase):
    """``workflows/<org>.<workflow>.<node>``: owned by ``workflow:write``,
    never deleted or renamed, no tools, and archived with its node."""

    SLUG = f'{ORG}.deploy.summary'
    URL = f'{BASE}/workflows/{SLUG}'
    WF: typing.ClassVar[dict[str, str]] = {
        'namespace': 'workflows',
        'slug': SLUG,
    }
    BODY: typing.ClassVar[dict[str, typing.Any]] = {
        'system': 'Summarize {{ diff }}.',
        'model': 'default-chat',
        'variable_schema': {'diff': {'type': 'str', 'required': True}},
    }

    def setUp(self) -> None:
        super().setUp()
        members = mock.patch.object(
            prompts,
            'caller_org_slugs',
            mock.AsyncMock(return_value={ORG}),
        )
        members.start()
        self.addCleanup(members.stop)

    def _create(self, **body: typing.Any) -> typing.Any:
        return self.client.post(
            BASE + '/',
            json={
                **self.WF,
                'name': 'Deploy summary',
                'version': self.BODY,
                **body,
            },
        )

    def test_workflow_write_creates_and_versions(self) -> None:
        self.as_principal('prompt:read', 'workflow:write')
        self.route(
            (MODEL, MODEL_ROW),
            (CREATE_PROMPT, [{'p': prompt_props(**self.WF)}]),
        )
        response = self._create()
        self.assertEqual(response.status_code, 201, response.text)
        # workflow:write may also label it, like agent:write.
        self.assertEqual(response.json()['labels'][0]['version'], 1)
        self.route(
            (GET_PROMPT, prompt_row(1, **self.WF)),
            (GET_VERSION, version_row(1)),
            (MODEL, MODEL_ROW),
            (CREATE_VERSION, [{'v': version_props(2)}]),
        )
        response = self.client.post(self.URL + '/versions', json=self.BODY)
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()['n'], 2)

    def test_workflow_prompt_must_be_generative(self) -> None:
        self.as_principal('prompt:read', 'workflow:write')
        self.route()
        response = self._create(kind='decision', version={})
        self.assertEqual(response.status_code, 422, response.text)
        self.assertIn('must be generative', response.text)

    def test_workflow_read_reads(self) -> None:
        # The step editor loads the pinned version of the node.
        self.as_principal('workflow:read')
        self.route(
            (GET_PROMPT, prompt_row(1, **self.WF)),
            (GET_VERSION, version_row(1)),
            (LIST_VERSIONS, version_row(1)),
        )
        for url in (
            self.URL,
            self.URL + '/versions',
            self.URL + '/versions/1',
            f'{BASE}/resolve?ref=workflows/{self.SLUG}@1',
        ):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200, url)
        response = self.client.get(BASE + '/mender/core')
        self.assertEqual(response.status_code, 403)

    def test_workflow_write_is_not_enough_elsewhere(self) -> None:
        self.as_principal('prompt:read', 'workflow:write')
        self.route((GET_PROMPT, prompt_row(1)))
        response = self.client.post(
            BASE + '/mender/core/versions', json=self.BODY
        )
        self.assertEqual(response.status_code, 403)
        response = self._create(namespace='agents')
        self.assertEqual(response.status_code, 403)

    def test_other_org_prefix_is_refused(self) -> None:
        # The caller is a member of ORG only: the prompt of another
        # organization is not found, so its name is not confirmed.
        self.as_principal('prompt:read', 'workflow:write')
        response = self._create(slug='other.deploy.summary')
        self.assertEqual(response.status_code, 404)
        response = self.client.post(
            BASE + '/workflows/other.deploy.summary/versions', json=self.BODY
        )
        self.assertEqual(response.status_code, 404)

    def test_needs_workflow_write(self) -> None:
        self.as_principal('prompt:read', 'agent:write')
        self.assertEqual(self._create().status_code, 403)
        response = self.client.post(self.URL + '/versions', json=self.BODY)
        self.assertEqual(response.status_code, 403)

    def test_slug_needs_org_prefix(self) -> None:
        response = self._create(slug='summary')
        self.assertEqual(response.status_code, 422)

    def test_render_in_another_org_is_422(self) -> None:
        self.route(
            (GET_PROMPT, prompt_row(1, **self.WF)),
            (GET_VERSION, version_row(1)),
        )
        response = self.client.post(
            '/organizations/other/prompts/render',
            json={'ref': f'workflows/{self.SLUG}@1', 'variables': {}},
        )
        self.assertEqual(response.status_code, 422)
        self.assertIn('belongs to organization', response.json()['detail'])

    def test_delete_is_409(self) -> None:
        router = self.route((GET_PROMPT, prompt_row(**self.WF)))
        response = self.client.delete(self.URL)
        self.assertEqual(response.status_code, 409)
        self.assertIn('cannot be deleted', response.json()['detail'])
        self.assertNotIn(DELETE_VERSIONS, [q for q, _ in router.calls])

    def test_rename_is_409(self) -> None:
        row = prompt_row(**self.WF)
        self.route((GET_PROMPT, row), (UPDATE, row))
        for path, value in (('/slug', f'{ORG}.x.y'), ('/namespace', 'x')):
            response = self.client.patch(
                self.URL,
                json=[{'op': 'replace', 'path': path, 'value': value}],
            )
            self.assertEqual(response.status_code, 409, path)
        response = self.client.patch(
            self.URL, json=[{'op': 'replace', 'path': '/name', 'value': 'X'}]
        )
        self.assertEqual(response.status_code, 200, response.text)

    def test_rename_into_workflows_is_409(self) -> None:
        self.route((GET_PROMPT, prompt_row()))
        response = self.client.patch(
            BASE + '/mender/core',
            json=[
                {'op': 'replace', 'path': '/namespace', 'value': 'workflows'}
            ],
        )
        self.assertEqual(response.status_code, 409)

    def test_tools_are_422(self) -> None:
        tools = [{'name': 'search', 'input_schema': {}}]
        self.route((MODEL, MODEL_ROW))
        response = self._create(version={**self.BODY, 'tools': tools})
        self.assertEqual(response.status_code, 422)
        self.route((GET_PROMPT, prompt_row(1, **self.WF)))
        response = self.client.post(
            self.URL + '/versions', json={**self.BODY, 'tools': tools}
        )
        self.assertEqual(response.status_code, 422)
        self.assertIn('tools', response.json()['detail'])


class ArchiveTestCase(PromptTestBase):
    ARCHIVED: typing.ClassVar[dict[str, str]] = {'archived_at': STAMP}

    def test_archive_sets_archived_at_once(self) -> None:
        router = self.route()
        asyncio.run(
            prompts.archive_prompts_except(
                self.mock_db.execute, 'workflows', 'acme.a.', ['acme.a.b']
            )
        )
        self.assertIn('WHERE p.archived_at IS NULL', prompts._ARCHIVE_QUERY)
        params = router.params_for(prompts._ARCHIVE_QUERY)
        self.assertEqual(
            (params['namespace'], params['prefix'], params['keep']),
            ('workflows', 'acme.a.', ['acme.a.b']),
        )

    def test_archived_is_not_listed(self) -> None:
        for query in (LIST_PROMPTS, LIST_NAMESPACE):
            self.assertIn('WHERE p.archived_at IS NULL', query)

    def test_archived_is_still_readable(self) -> None:
        self.route((GET_PROMPT, prompt_row(**self.ARCHIVED)))
        response = self.client.get(BASE + '/mender/core')
        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(response.json()['archived_at'])

    def test_archived_refuses_versions_and_labels(self) -> None:
        router = self.route(
            (GET_PROMPT, prompt_row(1, **self.ARCHIVED)),
            (GET_VERSION, version_row(1)),
        )
        response = self.client.post(
            BASE + '/mender/core/versions',
            json=CreateVersionTestCase.BODY,
        )
        self.assertEqual(response.status_code, 409)
        self.assertIn('archived', response.json()['detail'])
        response = self.client.put(
            BASE + '/mender/core/labels/canary', json={'version': 1}
        )
        self.assertEqual(response.status_code, 409)
        response = self.client.put(
            BASE + '/mender/core/default-label', json={'label': 'stable'}
        )
        self.assertEqual(response.status_code, 409)
        self.assertFalse(
            any(
                CREATE_VERSION in q or SET_LABELS in q for q, _ in router.calls
            )
        )

    def test_new_version_unarchives_a_workflows_prompt(self) -> None:
        # A deleted step key that is added again gets its prompt back.
        wf = WorkflowPromptTestCase.WF
        self.as_principal('prompt:read', 'workflow:write')
        router = self.route(
            (GET_PROMPT, prompt_row(1, **wf, **self.ARCHIVED)),
            (GET_VERSION, version_row(1)),
            (MODEL, MODEL_ROW),
            (CREATE_VERSION, [{'v': version_props(2)}]),
        )
        with mock.patch.object(
            prompts, 'caller_org_slugs', mock.AsyncMock(return_value={ORG})
        ):
            response = self.client.post(
                WorkflowPromptTestCase.URL + '/versions',
                json=WorkflowPromptTestCase.BODY,
            )
        self.assertEqual(response.status_code, 201, response.text)
        # One statement un-archives and writes the version.
        create = next(q for q, _ in router.calls if CREATE_VERSION in q)
        self.assertIn('SET p.archived_at = NULL', create)
        self.assertIn('now', router.params_for(CREATE_VERSION))
        self.assertFalse(
            any(prompts._UNARCHIVE_QUERY in q for q, _ in router.calls)
        )

    def test_failed_version_keeps_workflows_prompt_archived(self) -> None:
        wf = WorkflowPromptTestCase.WF
        self.as_principal('prompt:read', 'workflow:write')
        router = self.route(
            (GET_PROMPT, prompt_row(1, **wf, **self.ARCHIVED)),
            (GET_VERSION, version_row(1)),
        )
        with mock.patch.object(
            prompts, 'caller_org_slugs', mock.AsyncMock(return_value={ORG})
        ):
            response = self.client.post(
                WorkflowPromptTestCase.URL + '/versions',
                json=WorkflowPromptTestCase.BODY,
            )
        self.assertEqual(response.status_code, 422, response.text)
        self.assertFalse(
            any(
                prompts._UNARCHIVE_QUERY in q or CREATE_VERSION in q
                for q, _ in router.calls
            )
        )

    def test_unchanged_version_unarchives_a_workflows_prompt(self) -> None:
        wf = WorkflowPromptTestCase.WF
        self.as_principal('prompt:read', 'workflow:write')
        body = WorkflowPromptTestCase.BODY
        sha = prompts.content_sha256(prompts.PromptVersionCreate(**body))
        router = self.route(
            (GET_PROMPT, prompt_row(1, **wf, **self.ARCHIVED)),
            (GET_VERSION, version_row(1, content_sha256=sha)),
        )
        with mock.patch.object(
            prompts, 'caller_org_slugs', mock.AsyncMock(return_value={ORG})
        ):
            response = self.client.post(
                WorkflowPromptTestCase.URL + '/versions', json=body
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            router.params_for(prompts._UNARCHIVE_QUERY)['id'], 'prm-1'
        )

    def test_archived_pinned_ref_resolves(self) -> None:
        self.route(
            (GET_PROMPT, prompt_row(2, **self.ARCHIVED)),
            (GET_VERSION, lambda params: version_row(params['n'])),
        )
        response = self.client.get(
            BASE + '/resolve', params={'ref': 'mender/core@2'}
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['version']['n'], 2)


ORG_BASE = f'/organizations/{ORG}/prompts'


def org_row(pid: str, org_id: str | None, latest: int = 1, **kw: typing.Any):
    return {
        'p': prompt_props(
            id=pid,
            namespace='imbi-assistant',
            slug='system',
            org_id=org_id,
            **kw,
        ),
        'latest': latest,
    }


class OrgPromptRoutesTestCase(PromptTestBase):
    """ADR 0035: /organizations/{org_slug}/prompts."""

    URL = ORG_BASE + '/imbi-assistant/system'

    def test_list_shows_the_override_in_place_of_the_default(self) -> None:
        self.route(
            (
                LIST_PROMPTS,
                [
                    org_row('default', None, latest=4),
                    org_row('mine', 'org-1', based_on_version=2),
                    org_row('theirs', 'org-2', based_on_version=1),
                    {'p': prompt_props(id='skill', slug='z'), 'latest': 1},
                    {
                        'p': prompt_props(
                            id='beta-agent', namespace='agents', slug='beta.x'
                        ),
                        'latest': 1,
                    },
                ],
            )
        )
        response = self.client.get(ORG_BASE + '/')
        self.assertEqual(response.status_code, 200, response.text)
        rows = {r['id']: r for r in response.json()}
        self.assertEqual(set(rows), {'mine', 'skill'})
        self.assertEqual(rows['mine']['scope'], 'override')
        self.assertEqual(rows['mine']['based_on_version'], 2)
        self.assertEqual(rows['mine']['default_version'], 4)
        self.assertEqual(rows['skill']['scope'], 'default')

    def test_read_uses_the_override(self) -> None:
        self.route(
            (
                GET_PROMPT,
                [org_row('default', None), org_row('mine', 'org-1')],
            )
        )
        response = self.client.get(self.URL)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['id'], 'mine')

    def test_write_never_changes_the_default(self) -> None:
        self.route((GET_PROMPT, [org_row('default', None)]))
        response = self.client.put(
            self.URL + '/labels/stable', json={'version': 1}
        )
        self.assertEqual(response.status_code, 404, response.text)
        self.assertIn('create an override first', response.text)

    def test_write_on_the_override_uses_the_org_role(self) -> None:
        # prompt:update in this organization is enough for the
        # override; for the default prompt it is not (P1).
        self.as_principal('prompt:read', 'prompt:update')
        self.route(
            (GET_PROMPT, [org_row('mine', 'org-1')]),
            (MODEL, MODEL_ROW),
            (CREATE_VERSION, [{'v': version_props(2)}]),
            (GET_VERSION, version_row(1, system='old')),
        )
        response = self.client.post(
            self.URL + '/versions',
            json={'system': 'new', 'model': 'default-chat'},
        )
        self.assertEqual(response.status_code, 201, response.text)

    def test_draft_run_of_the_override_uses_the_org_role(self) -> None:
        # prompt:update in this organization lets a member run a draft
        # of its override; the default prompt gives only read and run.
        self.as_principal('prompt:read', 'prompt:run', 'prompt:update')
        prompt = typing.cast(
            'typing.Any',
            mock.Mock(namespace='imbi-assistant', slug='system'),
        )
        draft = typing.cast('typing.Any', mock.Mock(ref=None))
        with mock.patch.object(
            prompts.organizations,
            'org_permissions',
            mock.AsyncMock(return_value={'prompt:update'}),
        ):
            asyncio.run(
                prompts._check_run_permission(
                    self.mock_db, self.auth_context, draft, prompt, ORG
                )
            )
            with self.assertRaises(prompts.fastapi.HTTPException) as ctx:
                asyncio.run(
                    prompts._check_run_permission(
                        self.mock_db, self.auth_context, draft, prompt
                    )
                )
        self.assertEqual(ctx.exception.status_code, 403)

    def test_org_role_is_needed(self) -> None:
        self.as_principal('prompt:update')
        with mock.patch.object(
            prompts.organizations,
            'org_permissions',
            mock.AsyncMock(return_value=set()),
        ):
            response = self.client.post(
                self.URL + '/versions',
                json={'system': 'new', 'model': 'default-chat'},
            )
        self.assertEqual(response.status_code, 403, response.text)

    def test_create_override_copies_the_default_version(self) -> None:
        router = self.route(
            (GET_PROMPT, [org_row('default', None, latest=3)]),
            (GET_VERSION, version_row(1, system='Be brief.')),
            (MODEL, MODEL_ROW),
            (CREATE_PROMPT, [{'p': prompt_props()}]),
        )
        response = self.client.post(self.URL + '/override', json={})
        self.assertEqual(response.status_code, 201, response.text)
        data = response.json()
        self.assertEqual(data['scope'], 'override')
        self.assertEqual(data['based_on_version'], 1)
        query, params = router.calls[-1]
        self.assertIn('CREATE (p)-[:BELONGS_TO]->(o)', query)
        self.assertEqual(params['org_slug'], ORG)
        self.assertEqual(params['org_id'], 'org-1')
        self.assertEqual(params['v_system'], 'Be brief.')

    def test_create_override_can_set_the_model(self) -> None:
        # The default names a model that this organization does not
        # have, so the caller picks one of its own.
        router = self.route(
            (GET_PROMPT, [org_row('default', None, latest=3)]),
            (GET_VERSION, version_row(1, model='other-org-model')),
            (MODEL, MODEL_ROW),
            (CREATE_PROMPT, [{'p': prompt_props()}]),
        )
        response = self.client.post(
            self.URL + '/override', json={'model': 'default-chat'}
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(router.params_for(MODEL)['slug'], 'default-chat')
        _query, params = router.calls[-1]
        self.assertEqual(params['v_model'], 'default-chat')

    def test_override_needs_a_default(self) -> None:
        self.route((GET_PROMPT, [org_row('theirs', 'org-2')]))
        response = self.client.post(self.URL + '/override', json={})
        self.assertEqual(response.status_code, 404, response.text)
        response = self.client.post(ORG_BASE + '/agents/x/override', json={})
        self.assertEqual(response.status_code, 422, response.text)

    def test_second_override_is_409(self) -> None:
        self.route(
            (
                GET_PROMPT,
                [org_row('default', None), org_row('mine', 'org-1')],
            ),
            (GET_VERSION, version_row(1)),
            (MODEL, MODEL_ROW),
        )
        response = self.client.post(self.URL + '/override', json={})
        self.assertEqual(response.status_code, 409, response.text)

    def test_delete_reverts_to_the_default(self) -> None:
        self.route((GET_PROMPT, [org_row('mine', 'org-1')]))
        response = self.client.delete(self.URL)
        self.assertEqual(response.status_code, 204, response.text)
        _versions, prompt = self.mock_db._execute_batch.await_args.args[0]
        self.assertEqual(prompt.params['id'], 'mine')

    def test_openapi_declares_org_slug(self) -> None:
        schema = self.client.get('/openapi.json').json()
        operation = schema['paths'][
            '/organizations/{org_slug}/prompts/{namespace}/{slug}/override'
        ]['post']
        self.assertIn('org_slug', [p['name'] for p in operation['parameters']])


class OrgRoutePrefixTestCase(PromptTestBase):
    """An org route never serves or makes a prompt whose slug names
    another organization, or an agent prompt with no prefix."""

    def test_other_org_prefix_is_404(self) -> None:
        self.route((GET_PROMPT, prompt_row(namespace='agents', slug='beta.x')))
        response = self.client.get(ORG_BASE + '/agents/beta.x')
        self.assertEqual(response.status_code, 404, response.text)

    def test_agent_prompt_needs_the_org_prefix(self) -> None:
        self.route((MODEL, MODEL_ROW))
        body = {
            'namespace': 'agents',
            'name': 'X',
            'version': {'system': 'x', 'model': 'default-chat'},
        }
        for slug in ('x', 'beta.x'):
            with self.subTest(slug=slug):
                response = self.client.post(
                    ORG_BASE + '/', json={**body, 'slug': slug}
                )
                self.assertEqual(response.status_code, 422, response.text)
