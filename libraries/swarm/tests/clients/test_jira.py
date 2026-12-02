"""Tests for the Jira Cloud client."""

import http
import json

import httpx

from imbi.swarm import broker
from imbi.swarm.clients import jira
from libraries.swarm.tests import base

DOMAIN = 'example.atlassian.net'


def _client(transport: httpx.AsyncBaseTransport) -> jira.Jira:
    return jira.Jira(
        base.configuration(broker=base.StubBroker(transport)), DOMAIN
    )


class TestJiraClient(base.AsyncTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.instance = _client(self.http_client_transport)

    async def test_no_auth_header(self) -> None:
        self.assertNotIn('Authorization', self.instance.http_client.headers)

    async def test_base_url_is_the_broker(self) -> None:
        self.assertEqual(self.instance.base_url, f'{broker.BASE_URL}/jira')

    async def test_browse_url_format(self) -> None:
        self.assertEqual(
            self.instance.browse_url('SEC-42'),
            'https://example.atlassian.net/browse/SEC-42',
        )

    async def test_create_issue_minimal_payload(self) -> None:
        captured: dict[str, httpx.Request] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured['request'] = request
            return httpx.Response(
                http.HTTPStatus.CREATED,
                request=request,
                json={
                    'id': '10001',
                    'key': 'SEC-1',
                    'self': (
                        'https://example.atlassian.net/rest/api/3/issue/10001'
                    ),
                },
            )

        client = _client(httpx.MockTransport(handler))

        issue = await client.create_issue(
            project_key='SEC', summary='Summary here', issue_type='Task'
        )

        self.assertEqual(issue.key, 'SEC-1')
        self.assertEqual(issue.id, '10001')

        request = captured['request']
        self.assertEqual(request.method, 'POST')
        self.assertEqual(request.url.path, '/jira/rest/api/3/issue')
        body = json.loads(request.content)
        self.assertEqual(body['fields']['project']['key'], 'SEC')
        self.assertEqual(body['fields']['summary'], 'Summary here')
        self.assertEqual(body['fields']['issuetype']['name'], 'Task')
        self.assertNotIn('description', body['fields'])
        self.assertNotIn('labels', body['fields'])
        self.assertNotIn('components', body['fields'])

    async def test_create_issue_converts_markdown_description_to_adf(
        self,
    ) -> None:
        captured: dict[str, httpx.Request] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured['request'] = request
            return httpx.Response(
                http.HTTPStatus.CREATED,
                request=request,
                json={
                    'id': '2',
                    'key': 'SEC-2',
                    'self': (
                        'https://example.atlassian.net/rest/api/3/issue/2'
                    ),
                },
            )

        client = _client(httpx.MockTransport(handler))
        await client.create_issue(
            project_key='SEC',
            summary='S',
            description='# Overview\n\nA **bold** thing.',
        )

        body = json.loads(captured['request'].content)
        doc = body['fields']['description']
        self.assertEqual(doc['type'], 'doc')
        self.assertEqual(doc['version'], 1)
        heading, paragraph = doc['content']
        self.assertEqual(heading['type'], 'heading')
        self.assertEqual(heading['attrs'], {'level': 1})
        self.assertEqual(
            heading['content'], [{'type': 'text', 'text': 'Overview'}]
        )
        self.assertEqual(paragraph['type'], 'paragraph')
        self.assertEqual(
            paragraph['content'],
            [
                {'type': 'text', 'text': 'A '},
                {
                    'type': 'text',
                    'text': 'bold',
                    'marks': [{'type': 'strong'}],
                },
                {'type': 'text', 'text': ' thing.'},
            ],
        )

    async def test_create_issue_labels_components_priority(self) -> None:
        captured: dict[str, httpx.Request] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured['request'] = request
            return httpx.Response(
                http.HTTPStatus.CREATED,
                request=request,
                json={
                    'id': '3',
                    'key': 'SEC-3',
                    'self': (
                        'https://example.atlassian.net/rest/api/3/issue/3'
                    ),
                },
            )

        client = _client(httpx.MockTransport(handler))
        await client.create_issue(
            project_key='SEC',
            summary='S',
            labels=['security-review', 'automated'],
            components=['AppSec', 'Platform'],
            priority='High',
        )

        fields = json.loads(captured['request'].content)['fields']
        self.assertEqual(fields['labels'], ['security-review', 'automated'])
        self.assertEqual(
            fields['components'], [{'name': 'AppSec'}, {'name': 'Platform'}]
        )
        self.assertEqual(fields['priority'], {'name': 'High'})

    async def test_create_issue_raises_on_4xx(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                http.HTTPStatus.BAD_REQUEST,
                request=request,
                json={'errorMessages': ['project key invalid']},
            )

        client = _client(httpx.MockTransport(handler))
        with self.assertRaises(httpx.HTTPStatusError):
            await client.create_issue(
                project_key='NOPE', summary='x', issue_type='Task'
            )

    async def test_create_issue_would_write_returns_dry_run_value(
        self,
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                http.HTTPStatus.ACCEPTED,
                request=request,
                headers={broker.WOULD_WRITE_HEADER: 'true'},
            )

        client = _client(httpx.MockTransport(handler))
        self.assertIsInstance(
            await client.create_issue(project_key='SEC', summary='x'),
            broker.DryRunValue,
        )
