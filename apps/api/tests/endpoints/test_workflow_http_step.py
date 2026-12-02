"""Tests for the engine-only route of the HTTP request step.

They run against the live Postgres that ``root:services`` boots. The
secret broker is a fake and the outbound transport is mocked.
"""

import contextlib
import dataclasses
import typing
import uuid
from collections import abc
from unittest import mock

import httpx
from psycopg.types import json as pg_json

from apps.api.tests.endpoints.test_workflow_runs import (
    WorkflowRunTestCase,
    _node,
)
from imbi.api import models, secret_broker, workflows
from imbi.api.auth import organizations, permissions
from imbi.api.secret_broker import broker as secrets_broker
from imbi.api.workflows import http_calls
from imbi.common.plugins import secrets as plugin_secrets

SECRET = 'ghs_' + uuid.uuid4().hex
REFERENCE = 'secret://production/github/token'
URL = 'https://api.github.com/repos/o/r/pulls/1'


@dataclasses.dataclass
class Material:
    value: bytes


class FakeBroker:
    """Records each secret that a step resolves."""

    def __init__(self) -> None:
        self.calls: list[tuple[typing.Any, ...]] = []
        self.error: plugin_secrets.BrokerError | None = None

    @contextlib.asynccontextmanager
    async def workflow_secret(
        self,
        context: secrets_broker.WorkflowContext,
        reference: str,
        purpose: str,
        host: str,
        ttl_seconds: int,
    ) -> abc.AsyncGenerator[Material]:
        self.calls.append((context, reference, purpose, host))
        if self.error is not None:
            raise self.error
        yield Material(SECRET.encode())


class HttpStepTestCase(WorkflowRunTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.slug = f'fetch-{uuid.uuid4().hex[:8]}'
        self.sent: list[httpx.Request] = []
        self.response = httpx.Response(200, json={'body': 'PR body'})
        self.broker = FakeBroker()
        self.calls = workflows.plugin_calls.PluginCallStore(self.pool)
        self.addAsyncCleanup(self._delete_calls)
        engine = permissions.AuthContext(
            service_account=models.ServiceAccount(
                slug='imbi-workflows', display_name='Imbi Workflows'
            ),
            auth_method='client_credentials',
        )
        overrides = self.test_app.dependency_overrides
        overrides[permissions.get_current_user] = lambda: engine
        overrides[organizations.member_org_id] = lambda: self.org
        overrides[secret_broker.get_broker] = lambda: self.broker
        overrides[workflows.plugin_call_store] = lambda: self.calls
        patcher = mock.patch.object(
            http_calls.drivers,
            'pinned_transport',
            return_value=httpx.MockTransport(self._handler),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    async def _delete_calls(self) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                'DELETE FROM workflow_runtime.plugin_step_calls'
                ' WHERE organization_id = %s',
                (self.org,),
            )

    def _handler(self, request: httpx.Request) -> httpx.Response:
        self.sent.append(request)
        return self.response

    async def _start(
        self, params: dict[str, typing.Any], *, status: str = 'running'
    ) -> None:
        await self.store.create(
            self.org,
            self.slug,
            workflows.Definition(
                name=self.slug,
                description='',
                owner_team_id=self.team,
                graph={
                    'nodes': [
                        _node('start', 'manual'),
                        _node('fetch', 'http', params),
                    ],
                    'edges': [],
                },
                settings={},
                validation={'issues': []},
                author=self.email,
            ),
        )
        await self.store.activate(self.org, self.slug, 1, self.email, [])
        workflow = await self.store.get(self.org, self.slug)
        assert workflow is not None
        self.workflow_id = str(workflow['id'])
        run, _ = await self.runs.create(
            workflows.NewRun(
                organization_id=self.org,
                workflow_id=workflow['id'],
                version=1,
                trigger_node_id='start',
                origin_kind='human',
                origin_id=self.email,
                origin={'kind': 'human', 'user': self.email},
                idempotency_key=None,
                payload={},
                concurrency_key=None,
                activated_by=self.email,
            )
        )
        self.run_id = str(run['id'])
        async with self.pool.connection() as conn:
            await conn.execute(
                'INSERT INTO workflow_runtime.step_runs (run_id, node_id,'
                ' node_key, node_type, title, status, attempt, input) VALUES'
                " (%s, 'fetch', 'fetch', 'http', 'Fetch', 'running', 1, %s)",
                (self.run_id, pg_json.Jsonb(params)),
            )
            await conn.execute(
                'UPDATE workflow_runtime.runs SET status = %s WHERE id = %s',
                (status, self.run_id),
            )

    async def _start_with_secret(self, **changes: typing.Any) -> None:
        await self._start(
            {
                'url': URL,
                'secrets': {
                    'github': {
                        'reference': REFERENCE,
                        'purpose': 'github_read',
                    }
                },
                'auth': 'github',
                'project_id': self.project,
            }
            | changes
        )

    async def _call(
        self, key: str = 'k:fetch:1', **body: typing.Any
    ) -> httpx.Response:
        return await self.client.post(
            f'{self.base}/{self.slug}/runs/{self.run_id}/steps/fetch/http',
            json={
                'attempt': 1,
                'method': 'GET',
                'url': URL,
                'project_id': self.project,
            }
            | body,
            headers={'Idempotency-Key': key},
        )

    def _assert_error(
        self, response: httpx.Response, status: int, code: str
    ) -> None:
        self.assertEqual(response.status_code, status, response.text)
        self.assertEqual(response.json()['detail']['error'], code)

    async def test_secret_comes_from_the_pinned_version(self) -> None:
        await self._start_with_secret()
        response = await self._call(
            headers={'X-Trace': 'abc'}, query={'per_page': '1'}
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json(),
            {
                'status': 200,
                'headers': {
                    'content-length': '18',
                    'content-type': 'application/json',
                },
                'json': {'body': 'PR body'},
                'text': None,
            },
        )
        [(context, reference, purpose, host)] = self.broker.calls
        self.assertEqual(
            (reference, purpose, host),
            (REFERENCE, 'github_read', 'api.github.com'),
        )
        self.assertEqual(
            (
                context.workflow_id,
                str(context.run_id),
                context.node_key,
                context.project_ids,
            ),
            (self.workflow_id, self.run_id, 'fetch', (self.project,)),
        )
        [sent] = self.sent
        self.assertEqual(sent.headers['authorization'], f'Bearer {SECRET}')
        self.assertEqual(sent.headers['x-trace'], 'abc')
        self.assertEqual(sent.url.params['per_page'], '1')

    async def test_no_secret_without_pinned_auth(self) -> None:
        await self._start({'url': URL})
        response = await self._call(project_id=None)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.broker.calls, [])
        self.assertNotIn('authorization', self.sent[0].headers)

    async def test_secret_needs_https(self) -> None:
        await self._start_with_secret(url='http://api.github.com/x')
        response = await self._call(url='http://api.github.com/x')
        self._assert_error(response, 422, 'https_required')
        self.assertEqual((self.broker.calls, self.sent), ([], []))

    async def test_refused_secret_sends_nothing(self) -> None:
        await self._start_with_secret()
        self.broker.error = plugin_secrets.BrokerError(
            'delivery_mode_not_allowed', 'target_not_allowed'
        )
        response = await self._call(url='https://evil.example.com/x')
        self._assert_error(response, 422, 'delivery_mode_not_allowed')
        self.assertEqual(self.broker.calls[0][3], 'evil.example.com')
        self.assertEqual(self.sent, [])

    async def test_project_must_be_in_the_org(self) -> None:
        await self._start_with_secret()
        response = await self._call(project_id='elsewhere')
        self._assert_error(response, 422, 'project_not_found')
        self.assertEqual(self.sent, [])

    async def test_inactive_run(self) -> None:
        await self._start({'url': URL}, status='cancelled')
        self._assert_error(await self._call(), 409, 'run_not_active')
        self.assertEqual(self.sent, [])

    async def test_stale_attempt(self) -> None:
        await self._start({'url': URL})
        self._assert_error(await self._call(attempt=2), 409, 'stale_attempt')
        self.assertEqual(self.sent, [])

    async def test_repeat_of_a_key_sends_nothing(self) -> None:
        await self._start_with_secret()
        first = await self._call()
        self.assertEqual(first.status_code, 200, first.text)
        self.response = httpx.Response(500)
        again = await self._call()
        self.assertEqual(again.json(), first.json())
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(len(self.broker.calls), 1)
        await self._call('k:fetch:2')
        self.assertEqual(len(self.sent), 2)

    async def test_repeat_of_a_failed_key(self) -> None:
        await self._start({'url': URL})
        self.response = httpx.Response(200, content=b'x' * (64 * 1024 + 1))
        self._assert_error(await self._call(), 502, 'response_too_large')
        self._assert_error(await self._call(), 502, 'response_too_large')
        self.assertEqual(len(self.sent), 1)
