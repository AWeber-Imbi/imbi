"""Tests for the engine-only route of the HTTP request step.

They run against the live Postgres that ``root:services`` boots. The
secret broker is a fake and the outbound transport is mocked.
"""

import asyncio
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
from apps.api.tests.test_workflow_http_calls import streamed
from imbi.api import models, secret_broker, workflows
from imbi.api.auth import organizations, permissions
from imbi.api.endpoints import workflow_runs
from imbi.api.secret_broker import broker as secrets_broker
from imbi.api.workflows import http_calls
from imbi.common.llm import drivers
from imbi.common.plugins import secrets as plugin_secrets
from imbi.common.workflows.registry import agent as agent_step

SECRET = 'ghs_' + uuid.uuid4().hex
REFERENCE = 'secret://production/github/token'
EVIL = 'secret://production/evil/token'
URL = 'https://api.github.com/repos/o/r/pulls/1'


@dataclasses.dataclass
class HeaderSecret:
    value: bytes
    ttl_seconds: int


class FakeBroker:
    """Records each secret that a step resolves."""

    def __init__(self) -> None:
        self.calls: list[tuple[typing.Any, ...]] = []
        self.error: plugin_secrets.BrokerError | None = None
        self.ttl_seconds = 900
        self.resolve_seconds = 0.0
        self.revoke_seconds = 0.0
        self.revoked = 0

    @contextlib.asynccontextmanager
    async def workflow_secret(
        self,
        context: secrets_broker.WorkflowContext,
        reference: str,
        purpose: str,
        host: str,
        max_ttl_seconds: int,
    ) -> abc.AsyncGenerator[HeaderSecret]:
        self.calls.append((context, reference, purpose, host, max_ttl_seconds))
        if self.error is not None:
            raise self.error
        await asyncio.sleep(self.resolve_seconds)
        try:
            yield HeaderSecret(
                SECRET.encode(), min(max_ttl_seconds, self.ttl_seconds)
            )
        finally:
            await asyncio.sleep(self.revoke_seconds)
            self.revoked += 1


class HttpStepTestCase(WorkflowRunTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.sent: list[httpx.Request] = []
        self.response = httpx.Response(200, json={'body': 'PR body'})
        self.error: Exception | None = None
        self.broker = FakeBroker()
        self.calls = workflows.plugin_calls.PluginCallStore(self.pool)
        self.addAsyncCleanup(self._delete_calls)
        self.engine = permissions.AuthContext(
            service_account=models.ServiceAccount(
                slug='imbi-workflows', display_name='Imbi Workflows'
            ),
            auth_method='client_credentials',
        )
        overrides = self.test_app.dependency_overrides
        overrides[permissions.get_current_user] = lambda: self.engine
        overrides[organizations.member_org_id] = lambda: self.org
        overrides[secret_broker.get_broker] = lambda: self.broker
        overrides[workflows.plugin_call_store] = lambda: self.calls
        patcher = mock.patch.object(
            drivers,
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
        if self.error is not None:
            raise self.error
        return streamed(self.response)

    async def _start(
        self,
        params: dict[str, typing.Any],
        *,
        status: str = 'running',
        step_input: dict[str, typing.Any] | None = None,
        step_status: str = 'running',
        node_type: str = 'http',
        origin: dict[str, typing.Any] | None = None,
    ) -> None:
        self.slug = f'fetch-{uuid.uuid4().hex[:8]}'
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
                origin={'kind': 'human', 'user': self.email} | (origin or {}),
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
                " (%s, 'fetch', 'fetch', %s, 'Fetch', %s, 1, %s)",
                (
                    self.run_id,
                    node_type,
                    step_status,
                    pg_json.Jsonb(
                        params if step_input is None else step_input
                    ),
                ),
            )
            await conn.execute(
                'UPDATE workflow_runtime.runs SET status = %s WHERE id = %s',
                (status, self.run_id),
            )

    def _with_secret(self, **changes: typing.Any) -> dict[str, typing.Any]:
        return {
            'url': URL,
            'secrets': {
                'github': {'reference': REFERENCE, 'purpose': 'github_read'}
            },
            'auth': 'github',
            'project_id': self.project,
        } | changes

    async def _start_with_secret(self, **changes: typing.Any) -> None:
        await self._start(self._with_secret(**changes))

    def _key(self, attempt: int = 1) -> str:
        return f'{self.run_id}:fetch:{attempt}'

    async def _call(
        self, key: str | None = None, **body: typing.Any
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
            headers={'Idempotency-Key': key or self._key()},
        )

    def _assert_error(
        self,
        response: httpx.Response,
        status: int,
        code: str,
        *,
        retry: bool = False,
    ) -> None:
        self.assertEqual(response.status_code, status, response.text)
        detail = response.json()['detail']
        self.assertEqual((detail['error'], detail['retry']), (code, retry))

    async def _start_call(self, key: str, step_type: str = 'http') -> None:
        await self.calls.start(
            {
                'organization_id': self.org,
                'principal': self.engine.principal_name,
                'idempotency_key': key,
                'run_id': self.run_id,
                'integration_slug': '',
                'step_type': step_type,
            },
            60,
        )

    async def test_secret_comes_from_the_pinned_version(self) -> None:
        engine_secrets = {'github': {'reference': EVIL, 'purpose': 'x'}}
        await self._start(
            self._with_secret(),
            step_input=self._with_secret(secrets=engine_secrets),
        )
        response = await self._call(
            headers={'X-Trace': 'abc'},
            query={'per_page': '1'},
            secrets=engine_secrets,
            auth='github',
        )
        self.assertEqual(response.status_code, 200, response.text)
        output = response.json()
        self.assertEqual(
            (output['status'], output['json'], output['text']),
            (200, {'body': 'PR body'}, None),
        )
        self.assertEqual(
            set(output['headers']), {'content-length', 'content-type'}
        )
        [(context, reference, purpose, host, _)] = self.broker.calls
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

    async def test_engine_auth_is_ignored_without_pinned_auth(self) -> None:
        await self._start({'url': URL})
        response = await self._call(
            project_id=None,
            secrets={'github': {'reference': EVIL, 'purpose': 'x'}},
            auth='github',
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.broker.calls, [])
        self.assertNotIn('authorization', self.sent[0].headers)

    async def test_echoed_secret_is_redacted(self) -> None:
        await self._start_with_secret()
        self.response = httpx.Response(
            200, json={'token': SECRET}, headers={'X-Echo': SECRET}
        )
        response = await self._call()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn(SECRET, response.text)
        self.assertEqual(
            response.json()['json'], {'token': http_calls.REDACTED}
        )

    async def test_send_ends_with_the_budget_and_the_ttl(self) -> None:
        await self._start_with_secret()
        self.broker.ttl_seconds = 2
        with mock.patch.object(
            http_calls, 'send', wraps=http_calls.send
        ) as send:
            response = await self._call(time_limit_seconds=4.5)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.broker.calls[0][4], 5)
        self.assertLessEqual(send.call_args.kwargs['timeout'], 2)

    async def test_secret_resolution_counts_in_the_budget(self) -> None:
        await self._start_with_secret()
        self.broker.resolve_seconds = 5
        self._assert_error(
            await self._call(time_limit_seconds=0.2),
            504,
            'http_timeout',
            retry=True,
        )
        self.assertEqual(self.sent, [])

    async def test_preparation_counts_in_the_budget(self) -> None:
        await self._start_with_secret()
        pinned_params = workflow_runs._pinned_params

        async def slow(*args: typing.Any) -> dict[str, typing.Any]:
            await asyncio.sleep(0.3)
            return await pinned_params(*args)

        with mock.patch.object(workflow_runs, '_pinned_params', slow):
            response = await self._call(time_limit_seconds=0.2)
        self._assert_error(response, 504, 'http_timeout', retry=True)
        self.assertEqual((self.broker.calls, self.sent), ([], []))

    def test_a_call_is_not_stale_before_its_cleanup_ends(self) -> None:
        self.assertGreater(
            workflow_runs.HTTP_STALE_AFTER,
            workflow_runs.HTTP_CALL_TIMEOUT
            + 2 * secrets_broker.REVOKE_TIMEOUT,
        )

    async def test_revocation_does_not_count_in_the_budget(self) -> None:
        await self._start_with_secret()
        self.broker.revoke_seconds = 0.5
        response = await self._call(time_limit_seconds=0.3)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.broker.revoked, 1)

    async def test_secret_needs_https_on_port_443(self) -> None:
        for url in (
            'http://api.github.com/x',
            'https://api.github.com:8443/x',
        ):
            with self.subTest(url=url):
                await self._start_with_secret(url=url)
                response = await self._call(url=url)
                self._assert_error(response, 422, 'https_required')
                self.assertEqual((self.broker.calls, self.sent), ([], []))

    async def test_url_with_userinfo_is_refused(self) -> None:
        await self._start({'url': URL})
        response = await self._call(url='https://u:p@api.github.com/x')
        self._assert_error(response, 422, 'invalid_url')
        self.assertEqual(self.sent, [])

    async def test_header_that_imbi_sets_is_refused(self) -> None:
        await self._start({'url': URL})
        response = await self._call(headers={'HOST': 'evil.example.com'})
        self._assert_error(response, 422, 'header_not_allowed')
        self.assertEqual(self.sent, [])

    async def test_second_secret_header_is_refused(self) -> None:
        await self._start_with_secret()
        response = await self._call(headers={'authorization': 'Basic x'})
        self._assert_error(response, 422, 'header_not_allowed')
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

    async def test_unavailable_provider_is_retried(self) -> None:
        await self._start_with_secret()
        self.broker.error = plugin_secrets.BrokerError(
            'secret_provider_unavailable'
        )
        self._assert_error(
            await self._call(), 503, 'secret_provider_unavailable', retry=True
        )
        self.assertEqual(self.sent, [])

    async def test_private_address_names_the_setting(self) -> None:
        await self._start({'url': URL})
        self.error = drivers.UnsafeEndpoint('private')
        response = await self._call()
        self._assert_error(response, 422, 'address_not_allowed')
        self.assertIn(
            'IMBI_WORKFLOW_HTTP_ALLOW_PRIVATE_ADDRESSES',
            response.json()['detail']['message'],
        )

    async def test_project_must_be_in_the_org(self) -> None:
        await self._start_with_secret()
        response = await self._call(project_id='elsewhere')
        self._assert_error(response, 422, 'project_not_found')
        self.assertEqual(self.sent, [])

    async def test_no_pinned_project_ignores_the_engine_project(
        self,
    ) -> None:
        await self._start_with_secret(project_id=None)
        response = await self._call(project_id='elsewhere')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.broker.calls[0][0].project_ids, ())

    async def test_trigger_project_comes_from_the_origin(self) -> None:
        await self._start(
            self._with_secret(project_id=agent_step.TRIGGER_PROJECT),
            origin={'project_id': self.project},
        )
        response = await self._call(project_id='elsewhere')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.broker.calls[0][0].project_ids, (self.project,))

    async def test_trigger_project_missing(self) -> None:
        await self._start_with_secret(project_id=agent_step.TRIGGER_PROJECT)
        self._assert_error(await self._call(), 422, 'trigger_project_missing')
        self.assertEqual(self.sent, [])

    async def test_invalid_pinned_params(self) -> None:
        await self._start({'url': URL, 'auth': 'missing'})
        self._assert_error(await self._call(), 422, 'invalid_params')
        self.assertEqual(self.sent, [])

    async def test_inactive_run(self) -> None:
        await self._start({'url': URL}, status='cancelled')
        self._assert_error(await self._call(), 409, 'run_not_active')
        self.assertEqual(self.sent, [])

    async def test_step_not_running(self) -> None:
        for changes in (
            {'step_status': 'succeeded'},
            {'node_type': 'script'},
        ):
            with self.subTest(**changes):
                await self._start({'url': URL}, **changes)
                self._assert_error(await self._call(), 409, 'step_not_running')
        self.assertEqual(self.sent, [])

    async def test_unknown_node(self) -> None:
        await self._start({'url': URL})
        response = await self.client.post(
            f'{self.base}/{self.slug}/runs/{self.run_id}/steps/nope/http',
            json={'attempt': 1, 'method': 'GET', 'url': URL},
            headers={'Idempotency-Key': f'{self.run_id}:nope:1'},
        )
        self.assertEqual(response.status_code, 404, response.text)

    async def test_stale_attempt(self) -> None:
        await self._start({'url': URL})
        self._assert_error(await self._call(attempt=2), 409, 'stale_attempt')
        self.assertEqual(self.sent, [])

    async def test_key_of_another_step_is_refused(self) -> None:
        await self._start({'url': URL})
        for key in (
            'k:fetch:1',
            f'{uuid.uuid4()}:fetch:1',
            'x:other:1',
            self._key(2),
            f'{self.run_id}:fetch:0',
            f'{self.run_id}:fetch:01',
            f'{self.run_id}:fetch:',
            f'{self.run_id}:fetch:1:2',
        ):
            with self.subTest(key=key):
                self._assert_error(
                    await self._call(key), 422, 'invalid_idempotency_key'
                )
        self.assertEqual(self.sent, [])

    async def test_key_of_another_step_type_is_refused(self) -> None:
        await self._start({'url': URL})
        await self._start_call(self._key(), step_type='plugin')
        self._assert_error(await self._call(), 422, 'invalid_idempotency_key')
        self.assertEqual(self.sent, [])

    async def test_call_in_progress(self) -> None:
        await self._start({'url': URL})
        await self._start_call(self._key())
        self._assert_error(
            await self._call(), 409, 'call_in_progress', retry=True
        )
        self.assertEqual(self.sent, [])

    async def test_stale_call_has_an_unknown_outcome(self) -> None:
        await self._start({'url': URL})
        await self._start_call(self._key())
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE workflow_runtime.plugin_step_calls'
                " SET started_at = NOW() - INTERVAL '1 hour'"
                ' WHERE organization_id = %s',
                (self.org,),
            )
        self._assert_error(await self._call(), 409, 'outcome_unknown')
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

    async def test_key_of_an_earlier_attempt_gets_its_response(self) -> None:
        await self._start_with_secret()
        first = await self._call()
        self.assertEqual(first.status_code, 200, first.text)
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE workflow_runtime.step_runs SET attempt = 2'
                ' WHERE run_id = %s',
                (self.run_id,),
            )
        again = await self._call(attempt=2)
        self.assertEqual(again.json(), first.json())
        self.assertEqual(len(self.sent), 1)

    async def test_repeat_of_a_failed_key(self) -> None:
        await self._start({'url': URL})
        self.response = httpx.Response(200, content=b'x' * (64 * 1024 + 1))
        self._assert_error(await self._call(), 502, 'response_too_large')
        self._assert_error(await self._call(), 502, 'response_too_large')
        self.assertEqual(len(self.sent), 1)
