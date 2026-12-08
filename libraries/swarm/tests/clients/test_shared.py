"""Tests for the shared HTTP layer: write reports, answers, retry, cache."""

import http
import typing
from unittest import mock

import httpx

from imbi.swarm import broker, clients, errors, hooks, models
from libraries.swarm.tests import base, factories
from libraries.swarm.tests import test_workflow_engine_execution as tee

WOULD_WRITE = {broker.WOULD_WRITE_HEADER: 'true'}


class SharedHTTPTestCase(base.AsyncTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.responses: list[httpx.Response] = []
        self.requests: list[httpx.Request] = []
        self.events: list[models.ProjectEvent] = []
        self.config = base.configuration(
            broker=base.StubBroker(httpx.MockTransport(self._handle))
        )
        token = hooks.session.set(hooks.Session(self._reporter))
        self.addCleanup(hooks.session.reset, token)
        patcher = mock.patch('asyncio.sleep')
        self.sleep = patcher.start()
        self.addCleanup(patcher.stop)

    async def asyncTearDown(self) -> None:
        await clients.HTTPClient.aclose()
        await super().asyncTearDown()

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.responses.pop(0)

    async def _reporter(self, event: models.ProjectEvent) -> None:
        self.events.append(event)

    def _writes(self) -> list[str]:
        return [
            event.data['method']
            for event in self.events
            if event.kind == models.ProjectEventKind.external_write
        ]

    async def test_write_reports(self) -> None:
        imbi = clients.Imbi.get_instance(config=self.config)
        cases: tuple[tuple[str, httpx.Response, list[str]], ...] = (
            ('GET', httpx.Response(200, json={}), []),
            ('POST', httpx.Response(201, json={}), ['POST']),
            ('POST', httpx.Response(202, headers=WOULD_WRITE), ['POST']),
            ('PATCH', httpx.Response(500), ['PATCH']),
            ('POST', httpx.Response(409), []),
        )
        for method, response, expected in cases:
            with self.subTest(method=method, status=response.status_code):
                self.events.clear()
                self.responses.append(response)
                await imbi._request(method, 'things')
                self.assertEqual(self._writes(), expected)

    async def test_retried_rate_limit_is_one_write(self) -> None:
        self.responses += [
            httpx.Response(http.HTTPStatus.TOO_MANY_REQUESTS),
            httpx.Response(201, json={'id': 1}),
        ]
        imbi = clients.Imbi.get_instance(config=self.config)
        self.assertEqual(
            await imbi.request_json('POST', 'things', json={}), {'id': 1}
        )
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self._writes(), ['POST'])
        self.sleep.assert_awaited_once()

    async def test_imbi_retries_request_errors(self) -> None:
        imbi = clients.Imbi.get_instance(config=self.config)
        answers: list[typing.Any] = [
            httpx.ConnectError('down'),
            httpx.Response(200, json=[]),
        ]

        def handle(request: httpx.Request) -> httpx.Response:
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        self.config.broker._transport = httpx.MockTransport(handle)
        await clients.HTTPClient.aclose()
        imbi = clients.Imbi.get_instance(config=self.config)
        self.assertEqual(await imbi.get_environments(), [])

    async def test_answers(self) -> None:
        self.responses += [
            httpx.Response(202, headers=WOULD_WRITE),
            httpx.Response(204),
            httpx.Response(200, json={'a': 1}),
        ]
        imbi = clients.Imbi.get_instance(config=self.config)
        value = await imbi.request_json('POST', 'things')
        self.assertIsInstance(value, broker.DryRunValue)
        self.assertIn('POST /imbi/api/organizations/test/things', repr(value))
        self.assertIsNone(await imbi.request_json('DELETE', 'things/1'))
        self.assertEqual(await imbi.request_json('GET', 'things'), {'a': 1})

    async def test_github_write_answer_in_dry_run(self) -> None:
        self.responses.append(httpx.Response(202, headers=WOULD_WRITE))
        github = clients.GitHub.get_instance(config=self.config)
        context = mock.Mock(
            github_repository=tee.create_mock_github_repository()
        )
        with self.assertRaises(errors.SkippedInDryRun):
            await github.create_pull_request(
                context=context,
                title='t',
                body='b',
                head_branch='h',
                base_branch='main',
            )

    async def test_reads_are_cached_for_the_run(self) -> None:
        self.responses += [
            httpx.Response(200, json=[]),
            httpx.Response(
                200,
                json=tee.create_mock_github_repository().model_dump(
                    mode='json'
                ),
            ),
        ]
        imbi = clients.Imbi.get_instance(config=self.config)
        github = clients.GitHub.get_instance(config=self.config)
        project = factories.make_project(
            services=[factories.make_service('456')],
            links={'github-repository': 'https://github.com/org/test-repo'},
        )
        for _ in range(2):
            self.assertEqual(await imbi.get_environments(), [])
            repository = await github.get_repository(project)
            self.assertIsNotNone(repository)
        self.assertEqual(len(self.requests), 2)
