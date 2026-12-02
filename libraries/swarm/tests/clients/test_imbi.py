"""Tests for the Imbi API client."""

import http
import json
import typing
import unittest

import httpx

from imbi.swarm import broker, errors, models
from imbi.swarm.clients import http as ia_http
from imbi.swarm.clients import imbi
from libraries.swarm.tests import base, factories

BASE = f'{broker.BASE_URL}/imbi'
ORG = 'test-org'
ORG_BASE = f'{BASE}/api/organizations/{ORG}'


def project_payload(
    project_id: str = 'proj_abc',
    *,
    slug: str = 'test-project',
    name: str = 'Test Project',
    team_slug: str = 'platform',
    project_type_slugs: list[str] | None = None,
    environments: list[str] | None = None,
    links: dict[str, str] | None = None,
    extras: dict[str, typing.Any] | None = None,
    description: str | None = None,
) -> dict[str, typing.Any]:
    """Build a v2 ProjectResponse-shaped dict."""
    if project_type_slugs is None:
        project_type_slugs = ['api']
    payload: dict[str, typing.Any] = {
        'id': project_id,
        'name': name,
        'slug': slug,
        'description': description,
        'team': {
            'id': 'team_xyz',
            'name': team_slug.title(),
            'slug': team_slug,
        },
        'project_types': [
            {'id': f'pt_{slug}', 'name': slug.title(), 'slug': slug}
            for slug in project_type_slugs
        ],
        'environments': [
            {'id': f'env_{slug}', 'name': slug.title(), 'slug': slug}
            for slug in (environments or [])
        ],
        'links': links or {},
    }
    if extras:
        payload.update(extras)
    return payload


class _Recorder:
    """httpx mock that records each request and returns canned responses."""

    def __init__(self, responses: list[httpx.Response]) -> None:
        self._responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if not self._responses:
            raise AssertionError(
                f'unexpected request: {request.method} {request.url}'
            )
        return self._responses.pop(0)


def _resp(
    status: int, *, json_body: typing.Any = None, text: str | None = None
) -> httpx.Response:
    if json_body is None and text is None:
        return httpx.Response(status)
    if json_body is not None:
        return httpx.Response(status, json=json_body)
    return httpx.Response(status, text=text or '')


class ImbiClientReadsTestCase(base.AsyncTestCase):
    """Reads: environments, project types, link defs, projects, schema."""

    def setUp(self) -> None:
        super().setUp()
        self.config = models.ImbiConfiguration(organization=ORG)

    def _client(
        self, responses: list[httpx.Response]
    ) -> tuple[imbi.Imbi, _Recorder]:
        recorder = _Recorder(responses)
        transport = httpx.MockTransport(recorder)
        return imbi.Imbi(
            base.configuration(
                imbi=self.config, broker=base.StubBroker(transport)
            )
        ), recorder

    async def test_get_environments(self) -> None:
        client, recorder = self._client(
            [
                _resp(
                    http.HTTPStatus.OK,
                    json_body=factories.load_imbi_fixture('environments.json'),
                )
            ]
        )
        envs = await client.get_environments()
        self.assertEqual([e.slug for e in envs], ['production', 'staging'])
        self.assertEqual(
            str(recorder.requests[0].url), f'{ORG_BASE}/environments/'
        )

    async def test_request_json_org_scoped_with_params(self) -> None:
        client, recorder = self._client(
            [_resp(http.HTTPStatus.OK, json_body=[{'slug': 'runbook'}])]
        )
        result = await client.request_json(
            'GET', 'document-templates/', params={'project_type': 'api'}
        )
        self.assertEqual(result, [{'slug': 'runbook'}])
        self.assertEqual(
            str(recorder.requests[0].url),
            f'{ORG_BASE}/document-templates/?project_type=api',
        )

    async def test_request_json_204_returns_none(self) -> None:
        client, _ = self._client([_resp(http.HTTPStatus.NO_CONTENT)])
        result = await client.request_json(
            'DELETE', 'document-templates/runbook'
        )
        self.assertIsNone(result)

    async def test_request_json_rejects_absolute_url(self) -> None:
        client, recorder = self._client([])
        for url in ('http://evil.example.com/steal', 'https://evil/steal'):
            with self.assertRaisesRegex(ValueError, 'Imbi-relative paths'):
                await client.request_json('GET', url)
        self.assertEqual(len(recorder.requests), 0)

    async def test_get_project_types(self) -> None:
        client, _ = self._client(
            [
                _resp(
                    http.HTTPStatus.OK,
                    json_body=factories.load_imbi_fixture(
                        'project_types.json'
                    ),
                )
            ]
        )
        types = await client.get_project_types()
        self.assertEqual({t.slug for t in types}, {'api', 'consumer'})

    async def test_get_link_definitions(self) -> None:
        client, _ = self._client(
            [
                _resp(
                    http.HTTPStatus.OK,
                    json_body=factories.load_imbi_fixture(
                        'link_definitions.json'
                    ),
                )
            ]
        )
        defs = await client.get_link_definitions()
        self.assertEqual(defs[0].slug, 'github-repository')

    async def test_get_project_returns_typed_model(self) -> None:
        payload = project_payload(
            project_id='proj_x', extras={'programming_language': 'Python 3.12'}
        )
        client, _ = self._client(
            [_resp(http.HTTPStatus.OK, json_body=payload)]
        )
        project = await client.get_project('proj_x')
        self.assertIsNotNone(project)
        self.assertEqual(project.id, 'proj_x')
        self.assertEqual(project.team.slug, 'platform')
        self.assertEqual([pt.slug for pt in project.project_types], ['api'])
        self.assertEqual(
            project.model_extra.get('programming_language'), 'Python 3.12'
        )

    async def test_get_project_404_returns_none(self) -> None:
        client, _ = self._client(
            [_resp(http.HTTPStatus.NOT_FOUND, text='nope')]
        )
        self.assertIsNone(await client.get_project('proj_missing'))

    async def test_get_projects_sorts_by_slug(self) -> None:
        client, recorder = self._client(
            [
                _resp(
                    http.HTTPStatus.OK,
                    json_body=[
                        project_payload(project_id='2', slug='z-svc'),
                        project_payload(project_id='1', slug='a-svc'),
                    ],
                )
            ]
        )
        projects = await client.get_projects()
        self.assertEqual([p.slug for p in projects], ['a-svc', 'z-svc'])
        self.assertEqual(
            str(recorder.requests[0].url), f'{ORG_BASE}/projects/'
        )

    async def test_get_projects_by_type_passes_filter(self) -> None:
        client, recorder = self._client(
            [_resp(http.HTTPStatus.OK, json_body=[])]
        )
        await client.get_projects_by_type('api')
        url = recorder.requests[0].url
        self.assertEqual(
            str(url.path), f'/imbi/api/organizations/{ORG}/projects/'
        )
        self.assertEqual(url.params.get('project_type'), 'api')
        self.assertIsNone(url.params.get('include_archived'))

    async def test_get_projects_include_archived(self) -> None:
        client, recorder = self._client(
            [
                _resp(http.HTTPStatus.OK, json_body=[]),
                _resp(http.HTTPStatus.OK, json_body=[]),
            ]
        )
        await client.get_projects(include_archived=True)
        await client.get_projects_by_type('api', include_archived=True)
        for request in recorder.requests:
            self.assertEqual(
                request.url.params.get('include_archived'), 'true'
            )

    async def test_search_projects_by_github_url_filters_client_side(
        self,
    ) -> None:
        client, _ = self._client(
            [
                _resp(
                    http.HTTPStatus.OK,
                    json_body=[
                        project_payload(
                            project_id='1',
                            slug='match',
                            links={
                                'github-repository': (
                                    'https://github.com/org/match'
                                )
                            },
                        ),
                        project_payload(
                            project_id='2',
                            slug='no-match',
                            links={
                                'github-repository': (
                                    'https://github.com/org/other'
                                )
                            },
                        ),
                    ],
                )
            ]
        )
        result = await client.search_projects_by_github_url(
            'https://github.com/org/match'
        )
        self.assertEqual([p.slug for p in result], ['match'])

    async def test_search_projects_by_github_url_normalizes(self) -> None:
        client, _ = self._client(
            [
                _resp(
                    http.HTTPStatus.OK,
                    json_body=[
                        project_payload(
                            project_id='1',
                            slug='match',
                            links={
                                'github-repository': (
                                    'https://github.com/Org/Match.GIT'
                                )
                            },
                        )
                    ],
                )
            ]
        )
        result = await client.search_projects_by_github_url(
            'http://github.com/org/match/'
        )
        self.assertEqual([p.slug for p in result], ['match'])

    async def test_search_projects_by_github_url_ignores_other_links(
        self,
    ) -> None:
        client, _ = self._client(
            [
                _resp(
                    http.HTTPStatus.OK,
                    json_body=[
                        project_payload(
                            project_id='1',
                            slug='docs',
                            links={'docs': 'https://github.com/org/match'},
                        )
                    ],
                )
            ]
        )
        result = await client.search_projects_by_github_url(
            'https://github.com/org/match'
        )
        self.assertEqual(result, [])

    async def test_search_projects_by_github_url_include_archived(
        self,
    ) -> None:
        client, recorder = self._client(
            [_resp(http.HTTPStatus.OK, json_body=[])]
        )
        await client.search_projects_by_github_url(
            'https://github.com/org/match', include_archived=True
        )
        self.assertEqual(
            recorder.requests[0].url.params.get('include_archived'), 'true'
        )

    async def test_get_project_schema(self) -> None:
        client, recorder = self._client(
            [
                _resp(
                    http.HTTPStatus.OK,
                    json_body=factories.load_imbi_fixture(
                        'project_schema.json'
                    ),
                )
            ]
        )
        schema = await client.get_project_schema('proj_x')
        self.assertEqual(schema.property_keys(), {'programming_language'})
        self.assertEqual(
            str(recorder.requests[0].url), f'{ORG_BASE}/projects/proj_x/schema'
        )


class ImbiClientPatchesTestCase(base.AsyncTestCase):
    """JSON Patch shapes for attribute / link / identifier / type / env."""

    def setUp(self) -> None:
        super().setUp()
        self.config = models.ImbiConfiguration(organization=ORG)

    def _client(
        self, responses: list[httpx.Response]
    ) -> tuple[imbi.Imbi, _Recorder]:
        recorder = _Recorder(responses)
        transport = httpx.MockTransport(recorder)
        return imbi.Imbi(
            base.configuration(
                imbi=self.config, broker=base.StubBroker(transport)
            )
        ), recorder

    def _patch_ops(
        self, request: httpx.Request
    ) -> list[dict[str, typing.Any]]:
        self.assertEqual(request.method, 'PATCH')
        return json.loads(request.content)

    async def test_set_project_attribute_replaces_existing_value(self) -> None:
        project = project_payload(
            project_id='proj_x', extras={'programming_language': 'Python 3.11'}
        )
        updated = project_payload(
            project_id='proj_x', extras={'programming_language': 'Python 3.12'}
        )
        client, recorder = self._client(
            [
                _resp(http.HTTPStatus.OK, json_body=project),  # GET
                _resp(http.HTTPStatus.OK, json_body=updated),  # PATCH
            ]
        )
        changed = await client.set_project_attribute(
            'proj_x', 'programming_language', 'Python 3.12'
        )
        self.assertTrue(changed)
        ops = self._patch_ops(recorder.requests[1])
        self.assertEqual(
            ops,
            [
                {
                    'op': 'replace',
                    'path': '/programming_language',
                    'value': 'Python 3.12',
                }
            ],
        )

    async def test_set_project_attribute_skips_when_unchanged(self) -> None:
        project = project_payload(
            project_id='proj_x', extras={'programming_language': 'Python 3.12'}
        )
        client, recorder = self._client(
            [_resp(http.HTTPStatus.OK, json_body=project)]
        )
        changed = await client.set_project_attribute(
            'proj_x', 'programming_language', 'Python 3.12'
        )
        self.assertFalse(changed)
        self.assertEqual(len(recorder.requests), 1)  # no PATCH

    async def test_set_project_attribute_remove_when_value_is_none(
        self,
    ) -> None:
        project = project_payload(
            project_id='proj_x', extras={'programming_language': 'Python 3.12'}
        )
        client, recorder = self._client(
            [
                _resp(http.HTTPStatus.OK, json_body=project),
                _resp(
                    http.HTTPStatus.OK,
                    json_body=project_payload(project_id='proj_x'),
                ),
            ]
        )
        changed = await client.set_project_attribute(
            'proj_x', 'programming_language', None
        )
        self.assertTrue(changed)
        ops = self._patch_ops(recorder.requests[1])
        self.assertEqual(
            ops, [{'op': 'remove', 'path': '/programming_language'}]
        )

    async def test_delete_project_attribute_rejects_reserved_path(
        self,
    ) -> None:
        client, recorder = self._client([])
        with self.assertRaises(ValueError):
            await client.delete_project_attribute('proj_x', 'team')
        # No HTTP traffic — guard short-circuits before GET/PATCH.
        self.assertEqual(recorder.requests, [])

    async def test_add_project_link_uses_link_definition_slug(self) -> None:
        project = project_payload(project_id='proj_x')
        defs = factories.load_imbi_fixture('link_definitions.json')
        client, recorder = self._client(
            [
                _resp(http.HTTPStatus.OK, json_body=defs),  # link definitions
                _resp(http.HTTPStatus.OK, json_body=project),  # GET project
                _resp(http.HTTPStatus.OK, json_body=project),  # PATCH response
            ]
        )
        changed = await client.add_project_link(
            'proj_x', 'github-repository', 'https://github.com/org/repo'
        )
        self.assertTrue(changed)
        ops = self._patch_ops(recorder.requests[2])
        self.assertEqual(
            ops,
            [
                {
                    'op': 'add',
                    'path': '/links/github-repository',
                    'value': 'https://github.com/org/repo',
                }
            ],
        )

    async def test_add_project_link_rejects_unknown_slug(self) -> None:
        client, _ = self._client([_resp(http.HTTPStatus.OK, json_body=[])])
        with self.assertRaises(ValueError):
            await client.add_project_link('proj_x', 'unknown', 'https://x')

    async def test_set_project_types_replaces_full_list(self) -> None:
        project = project_payload(
            project_id='proj_x', project_type_slugs=['api']
        )
        client, recorder = self._client(
            [
                _resp(http.HTTPStatus.OK, json_body=project),
                _resp(http.HTTPStatus.OK, json_body=project),
            ]
        )
        await client.set_project_types('proj_x', ['api', 'cli'])
        ops = self._patch_ops(recorder.requests[1])
        self.assertEqual(
            ops,
            [
                {
                    'op': 'replace',
                    'path': '/project_type_slugs',
                    'value': ['api', 'cli'],
                }
            ],
        )

    async def test_set_project_types_skips_when_unchanged(self) -> None:
        project = project_payload(
            project_id='proj_x', project_type_slugs=['api', 'cli']
        )
        client, recorder = self._client(
            [_resp(http.HTTPStatus.OK, json_body=project)]
        )
        changed = await client.set_project_types('proj_x', ['api', 'cli'])
        self.assertFalse(changed)
        self.assertEqual(len(recorder.requests), 1)

    async def test_set_project_environments_emits_add_and_remove(self) -> None:
        project = project_payload(
            project_id='proj_x', environments=['production', 'staging']
        )
        client, recorder = self._client(
            [
                _resp(http.HTTPStatus.OK, json_body=project),
                _resp(http.HTTPStatus.OK, json_body=project),
            ]
        )
        changed = await client.set_project_environments(
            'proj_x', ['production', 'testing']
        )
        self.assertTrue(changed)
        ops = self._patch_ops(recorder.requests[1])
        self.assertEqual(
            ops,
            [
                {'op': 'add', 'path': '/environments/testing', 'value': {}},
                {'op': 'remove', 'path': '/environments/staging'},
            ],
        )

    async def test_add_project_document(self) -> None:
        client, recorder = self._client(
            [
                _resp(
                    http.HTTPStatus.CREATED,
                    json_body=factories.load_imbi_fixture(
                        'document_created.json'
                    ),
                )
            ]
        )
        document = await client.add_project_document(
            'proj_x', 'Release Notes', 'body', tags=['release']
        )
        self.assertEqual(document.id, 'doc_x')
        request = recorder.requests[0]
        self.assertEqual(request.method, 'POST')
        self.assertEqual(
            str(request.url), f'{ORG_BASE}/projects/proj_x/documents/'
        )
        body = json.loads(request.content)
        self.assertEqual(body['title'], 'Release Notes')
        self.assertEqual(body['content'], 'body')
        self.assertEqual(body['tags'], ['release'])

    async def test_request_json_would_write_returns_dry_run_value(
        self,
    ) -> None:
        client, _recorder = self._client(
            [
                httpx.Response(
                    http.HTTPStatus.ACCEPTED,
                    headers={broker.WOULD_WRITE_HEADER: 'true'},
                )
            ]
        )
        value = await client.request_json('POST', 'projects/', json={})
        self.assertIsInstance(value, broker.DryRunValue)
        with self.assertRaises(errors.SkippedInDryRun):
            str(value)

    async def test_add_project_document_would_write_returns_dry_run_value(
        self,
    ) -> None:
        client, _recorder = self._client(
            [
                httpx.Response(
                    http.HTTPStatus.ACCEPTED,
                    headers={broker.WOULD_WRITE_HEADER: 'true'},
                )
            ]
        )
        self.assertIsInstance(
            await client.add_project_document('proj_x', 'Title', 'body'),
            broker.DryRunValue,
        )


class ImbiClientInheritanceTestCase(base.AsyncTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.config = models.ImbiConfiguration(organization=ORG)

    def test_imbi_inherits_from_base_url_client(self) -> None:
        client = imbi.Imbi(base.configuration(imbi=self.config))
        self.assertIsInstance(client, ia_http.BaseURLHTTPClient)


if __name__ == '__main__':
    unittest.main()
